"""The public share route must not block the event loop (T-332).

Building a shared ticker report calls get_company_info, which on a cache miss
makes up to two Yahoo calls with a 30 s timeout, and an outage is not cached
(T-275), so every view retries. The backend runs one uvicorn process: if the
route did that inline, every other request would wait on Yahoo.
"""

import asyncio
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from models.db_models import Execution, User
from routers import share
from services.share_service import encode_share_token


class _SlowGateway:
    def __init__(self, delay=1.0, info_error=None):
        self.delay = delay
        self.info_error = info_error
        self.info_started = threading.Event()

    def get_reports_with_scores(self, execution_id, execution_type=None):
        return {"final_trade_decision": {"content": "BUY AAPL", "cost_usd": 0.12}}

    def get_company_info(self, ticker):
        self.info_started.set()
        time.sleep(self.delay)
        if self.info_error:
            raise self.info_error
        return {"name": "Apple Inc."}


def _app(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("SHARE_SECRET_KEY", Fernet.generate_key().decode())
    engine = create_engine(f"sqlite:///{tmp_path / 'share.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(share, "SessionLocal", sessions)
    monkeypatch.setattr(share, "get_data_gateway", lambda: gateway)

    db = sessions()
    alice = User(email="alice@example.com")
    db.add(alice)
    db.flush()
    db.add(Execution(id=1, execution_type="ticker", subject_type="ticker", subject_id="aapl",
                     creator_id=alice.id, status="completed", created_at=datetime(2026, 11, 10, 9, 30)))
    db.commit()
    db.close()

    app = FastAPI()
    app.include_router(share.router)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return app


def _run_with_ping(app, gateway):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            slow = asyncio.create_task(client.get(f"/api/share/{encode_share_token(1)}"))
            deadline = time.monotonic() + 5
            while not gateway.info_started.is_set() and not slow.done():
                assert time.monotonic() < deadline, "share request never reached the company lookup"
                await asyncio.sleep(0.01)
            # If the route ran the lookup inline, the loop was frozen for the
            # whole sleep and the share request is already finished here.
            assert not slow.done(), "share route blocked the event loop"
            start = time.monotonic()
            ping = await client.get("/ping")
            ping_elapsed = time.monotonic() - start
            slow_resp = await slow
        return ping, ping_elapsed, slow_resp

    return asyncio.run(run())


def test_slow_company_lookup_does_not_block_other_requests(tmp_path, monkeypatch):
    gateway = _SlowGateway()
    app = _app(tmp_path, monkeypatch, gateway)

    ping, ping_elapsed, slow_resp = _run_with_ping(app, gateway)

    assert ping.status_code == 200
    assert ping_elapsed < 0.5
    assert slow_resp.status_code == 200
    assert slow_resp.json() == {
        "type": "ticker",
        "ticker": "AAPL",
        "company_name": "Apple Inc.",
        "execution_id": 1,
        "report_date": "2026-11-10",
        "reports": {"final_trade_decision": {"content": "BUY AAPL"}},
    }


def test_failed_company_lookup_off_loop_still_leaves_name_empty(tmp_path, monkeypatch):
    gateway = _SlowGateway(delay=0.3, info_error=RuntimeError("yahoo timed out"))
    app = _app(tmp_path, monkeypatch, gateway)

    ping, ping_elapsed, slow_resp = _run_with_ping(app, gateway)

    assert ping.status_code == 200
    assert slow_resp.status_code == 200
    assert slow_resp.json()["company_name"] is None
    assert slow_resp.json()["ticker"] == "AAPL"
