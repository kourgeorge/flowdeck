from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
import sys
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models.db_models import ChatMessage, ChatSession, ChatTurn, Execution, Report, Usage, User
from services.token_service import llm_tokens_to_platform_tokens, update_usage_with_llm_data
from routers.tokens import UsageOperationItem
from services.cost_facts import unknown_call_count
from services.report_service import aggregate_llm_usage_from_reports
from services.usage_service import get_user_usage_history


class TestTokenUsageService(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        self.SessionLocal = sessionmaker(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.db.add(User(id=1, email="usage@example.com", hashed_password="x", token_balance=1000))
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_usage_history_combines_analysis_chat_and_digest(self) -> None:
        now = datetime.utcnow()

        analysis_execution = Execution(
            id=101,
            execution_type="ticker",
            subject_type="ticker",
            subject_id="AAPL",
            creator_id=1,
            status="completed",
            created_at=now - timedelta(days=3),
        )
        digest_execution = Execution(
            id=102,
            execution_type="daily_digest",
            subject_type="user_date",
            subject_id="1:w:2026-04-05",
            creator_id=1,
            status="completed",
            created_at=now - timedelta(days=2),
        )
        self.db.add_all([analysis_execution, digest_execution])
        self.db.flush()

        self.db.add_all(
            [
                Report(
                    execution_id=101,
                    report_type="final_trade_decision",
                    metadata_json=json.dumps(
                        {
                            "input_tokens": 900,
                            "output_tokens": 100,
                            "total_tokens": 1000,
                            "cost_usd": 1.25,
                        }
                    ),
                ),
                Report(
                    execution_id=102,
                    report_type="daily_digest",
                    metadata_json=json.dumps(
                        {
                            "input_tokens": 300,
                            "output_tokens": 50,
                            "total_tokens": 350,
                            "cost_usd": 0.42,
                        }
                    ),
                ),
            ]
        )

        self.db.add_all(
            [
                Usage(
                    user_id=1,
                    amount=-200,
                    balance_after=800,
                    transaction_type="analysis_cost",
                    related_entity_type="execution",
                    related_entity_id=101,
                    created_at=now - timedelta(days=3),
                ),
                Usage(
                    user_id=1,
                    amount=-20,
                    balance_after=780,
                    transaction_type="digest_cost",
                    related_entity_type="execution",
                    related_entity_id=102,
                    created_at=now - timedelta(days=2),
                ),
            ]
        )

        session = ChatSession(
            id=201,
            user_id=1,
            title="Should I buy NVDA now?",
            created_at=now - timedelta(days=1),
            updated_at=now - timedelta(days=1),
        )
        self.db.add(session)
        self.db.flush()

        assistant_message = ChatMessage(
            id=301,
            session_id=201,
            role="assistant",
            content="Here is the setup.",
            sort_order=1,
            tools_called=2,
            model_metadata_json=json.dumps(
                {
                    "input_tokens": 12000,
                    "output_tokens": 345,
                    "total_tokens": 12345,
                    "cost_usd": 0.18,
                }
            ),
            created_at=now - timedelta(days=1),
        )
        self.db.add(assistant_message)
        self.db.flush()

        platform_chat_tokens = llm_tokens_to_platform_tokens(12345)
        self.db.add(
            ChatTurn(
                id=401,
                session_id=201,
                user_id=1,
                status="completed",
                assistant_message_id=301,
                created_at=now - timedelta(days=1),
                updated_at=now - timedelta(days=1),
            )
        )
        self.db.add(
            Usage(
                user_id=1,
                amount=-platform_chat_tokens,
                llm_tokens=12345,
                balance_after=780 - platform_chat_tokens,
                transaction_type="chat_cost",
                related_entity_type="chat_message",
                related_entity_id=301,
                created_at=now - timedelta(days=1),
            )
        )
        self.db.commit()

        payload = get_user_usage_history(self.db, 1, days=30, limit=10)

        self.assertEqual(payload["summary"]["analysis_count"], 1)
        self.assertEqual(payload["summary"]["digest_count"], 1)
        self.assertEqual(payload["summary"]["chat_count"], 1)
        self.assertEqual(payload["summary"]["analysis_platform_tokens"], 200)
        self.assertEqual(payload["summary"]["digest_platform_tokens"], 20)
        self.assertEqual(payload["summary"]["chat_platform_tokens"], platform_chat_tokens)
        self.assertEqual(payload["summary"]["analysis_llm_tokens"], 1000)
        self.assertEqual(payload["summary"]["digest_llm_tokens"], 350)
        self.assertEqual(payload["summary"]["chat_llm_tokens"], 12345)
        self.assertEqual(
            payload["summary"]["total_platform_tokens"],
            220 + platform_chat_tokens,
        )
        self.assertEqual(payload["returned_operations"], 3)

        self.assertEqual(payload["items"][0]["kind"], "chat")
        self.assertIsNone(payload["items"][0]["chat_turn_id"])
        self.assertEqual(payload["items"][0]["chat_session_id"], 201)
        self.assertEqual(payload["items"][0]["chat_turn_count"], 1)
        self.assertEqual(payload["items"][0]["platform_tokens"], platform_chat_tokens)
        self.assertEqual(payload["items"][1]["kind"], "digest")
        self.assertEqual(payload["items"][1]["subject_label"], "2026-04-05")
        self.assertEqual(payload["items"][2]["kind"], "analysis")
        self.assertEqual(payload["items"][2]["subject_label"], "AAPL")

    def test_chat_operation_is_hidden_without_linked_usage_transaction(self) -> None:
        now = datetime.utcnow()

        session = ChatSession(
            id=501,
            user_id=1,
            title="Explain AMZN",
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(hours=2),
        )
        message = ChatMessage(
            id=601,
            session_id=501,
            role="assistant",
            content="Analysis",
            sort_order=1,
            model_metadata_json=json.dumps(
                {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "total_tokens": 125,
                }
            ),
            created_at=now - timedelta(hours=2),
        )
        turn = ChatTurn(
            id=701,
            session_id=501,
            user_id=1,
            status="completed",
            assistant_message_id=601,
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(hours=2),
        )
        self.db.add_all([session, message, turn])
        self.db.commit()

        payload = get_user_usage_history(self.db, 1, days=30, limit=10)

        self.assertEqual(payload["returned_operations"], 0)
        self.assertEqual(payload["summary"]["chat_count"], 0)

    def _add_analysis(self, execution_id: int, metas: list[dict]) -> None:
        now = datetime.utcnow()
        self.db.add(Execution(id=execution_id, execution_type="ticker", subject_type="ticker",
                              subject_id="MSFT", creator_id=1, status="completed",
                              created_at=now - timedelta(hours=1)))
        self.db.flush()
        for i, meta in enumerate(metas):
            self.db.add(Report(execution_id=execution_id, report_type=f"report_{i}",
                               metadata_json=json.dumps(meta)))
        self.db.add(Usage(user_id=1, amount=-100, balance_after=900,
                          transaction_type="analysis_cost", related_entity_type="execution",
                          related_entity_id=execution_id, created_at=now - timedelta(hours=1)))
        self.db.commit()

    def test_analysis_with_unpriced_report_is_unknown_not_partial(self) -> None:
        self._add_analysis(801, [
            {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "cost_usd": 0.4},
            {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "cost_usd": None},
        ])
        item = get_user_usage_history(self.db, 1, days=30, limit=10)["items"][0]
        self.assertIsNone(item["cost_usd"])
        self.assertAlmostEqual(item["known_cost_usd"], 0.4)
        self.assertEqual(item["unknown_cost_calls"], 1)
        UsageOperationItem(**item)  # the response model accepts the new fields

    def test_fully_priced_analysis_keeps_its_cost(self) -> None:
        self._add_analysis(802, [{"total_tokens": 10, "cost_usd": 0.4}, {"total_tokens": 10, "cost_usd": 0.1}])
        item = get_user_usage_history(self.db, 1, days=30, limit=10)["items"][0]
        self.assertAlmostEqual(item["cost_usd"], 0.5)
        self.assertIsNone(item["known_cost_usd"])
        self.assertIsNone(item["unknown_cost_calls"])

    def test_chat_session_with_unpriced_turn_is_unknown(self) -> None:
        now = datetime.utcnow()
        self.db.add(ChatSession(id=901, user_id=1, title="Two turns",
                                created_at=now - timedelta(hours=1), updated_at=now))
        self.db.flush()
        for i, cost in enumerate((0.4, None)):
            msg_id, turn_id = 910 + i, 920 + i
            self.db.add(ChatMessage(id=msg_id, session_id=901, role="assistant", content="x",
                                    sort_order=i, created_at=now - timedelta(minutes=10 - i),
                                    model_metadata_json=json.dumps({"total_tokens": 50, "cost_usd": cost})))
            self.db.flush()
            self.db.add(ChatTurn(id=turn_id, session_id=901, user_id=1, status="completed",
                                 assistant_message_id=msg_id, created_at=now - timedelta(minutes=10 - i),
                                 updated_at=now))
            self.db.add(Usage(user_id=1, amount=-1, balance_after=999, transaction_type="chat_cost",
                              related_entity_type="chat_message", related_entity_id=msg_id,
                              created_at=now - timedelta(minutes=10 - i)))
        self.db.commit()
        item = get_user_usage_history(self.db, 1, days=30, limit=10)["items"][0]
        self.assertEqual(item["chat_turn_count"], 2)
        self.assertIsNone(item["cost_usd"])
        self.assertAlmostEqual(item["known_cost_usd"], 0.4)
        self.assertEqual(item["unknown_cost_calls"], 1)

    def test_aggregate_llm_usage_from_reports_keeps_unknown(self) -> None:
        self._add_analysis(803, [
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.4},
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": None},
        ])
        usage = aggregate_llm_usage_from_reports(803, self.db)
        self.assertIsNone(usage["cost_usd"])
        self.assertAlmostEqual(usage["known_cost_usd"], 0.4)
        self.assertEqual(usage["unknown_cost_calls"], 1)
        self.assertEqual(usage["total_tokens"], 220)

    def test_aggregate_llm_usage_from_reports_survives_bad_unknown_count(self) -> None:
        self._add_analysis(804, [
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.4},
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": None,
             "known_cost_usd": 0.1, "unknown_cost_calls": "x"},
        ])
        usage = aggregate_llm_usage_from_reports(804, self.db)
        self.assertIsNone(usage["cost_usd"])
        self.assertAlmostEqual(usage["known_cost_usd"], 0.5)
        self.assertEqual(usage["unknown_cost_calls"], 1)


    def _store_aggregate(self, execution_id: int) -> dict:
        usage = aggregate_llm_usage_from_reports(execution_id, self.db)
        ok = update_usage_with_llm_data(
            execution_id=execution_id, db=self.db, llm_tokens=usage["total_tokens"],
            input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
            cost_usd=usage["cost_usd"], known_cost_usd=usage.get("known_cost_usd"),
            unknown_cost_calls=usage.get("unknown_cost_calls"), models_used=usage["models_used"],
        )
        self.assertTrue(ok)
        row = self.db.query(Usage).filter(Usage.related_entity_id == execution_id).one()
        return json.loads(row.metadata_json)

    def test_usage_row_keeps_unknown_cost_mark(self) -> None:
        self._add_analysis(805, [
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.4},
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": None},
        ])
        meta = self._store_aggregate(805)
        self.assertIn("cost_usd", meta)
        self.assertIsNone(meta["cost_usd"])
        self.assertAlmostEqual(meta["known_cost_usd"], 0.4)
        self.assertEqual(meta["unknown_cost_calls"], 1)

    def test_usage_row_stores_priced_cost_as_before(self) -> None:
        self._add_analysis(806, [
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.4},
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.1},
        ])
        meta = self._store_aggregate(806)
        self.assertAlmostEqual(meta["cost_usd"], 0.5)
        self.assertNotIn("known_cost_usd", meta)
        self.assertNotIn("unknown_cost_calls", meta)

    def test_unknown_call_count(self) -> None:
        self.assertEqual(unknown_call_count({"cost_usd": 0.4}), 0)
        self.assertEqual(unknown_call_count({}), 0)
        self.assertEqual(unknown_call_count({"cost_usd": None}), 1)
        for stored in (None, "x", -3):
            self.assertEqual(unknown_call_count({"cost_usd": None, "unknown_cost_calls": stored}), 1)
        self.assertEqual(unknown_call_count({"unknown_cost_calls": -3}), 1)
        self.assertEqual(unknown_call_count({"cost_usd": None, "unknown_cost_calls": 4}), 4)

    def test_negative_unknown_count_does_not_cancel_other_unpriced_reports(self) -> None:
        self._add_analysis(807, [
            {"total_tokens": 10, "cost_usd": None, "unknown_cost_calls": -3},
            {"total_tokens": 10, "cost_usd": None},
            {"total_tokens": 10, "cost_usd": None, "unknown_cost_calls": 2},
        ])
        item = get_user_usage_history(self.db, 1, days=30, limit=10)["items"][0]
        self.assertIsNone(item["cost_usd"])
        self.assertEqual(item["unknown_cost_calls"], 4)
        self.assertEqual(aggregate_llm_usage_from_reports(807, self.db)["unknown_cost_calls"], 4)

if __name__ == "__main__":
    unittest.main()
