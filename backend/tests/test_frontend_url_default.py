"""FRONTEND_URL fallback must match the Vite dev port (frontend/vite.config.ts: 3003).

The fallback used to be 5173 in four places, so local share links, OAuth
redirects and PayPal returns pointed at a port nothing listens on.
"""

from cryptography.fernet import Fernet

from services import share_service


def test_share_link_uses_dev_port_when_frontend_url_unset(monkeypatch):
    monkeypatch.setenv("SHARE_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("FRONTEND_URL", raising=False)

    url = share_service.get_share_url(42)

    assert url is not None
    assert url.startswith("http://localhost:3003/r/")


def test_share_link_uses_frontend_url_when_set(monkeypatch):
    monkeypatch.setenv("SHARE_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.com/")

    url = share_service.get_share_url(42)

    assert url is not None
    assert url.startswith("https://app.example.com/r/")
