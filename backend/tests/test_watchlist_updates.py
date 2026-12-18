"""Isolated morning notification checks; no real mail, market data, or model calls."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models.db_models import Subscription, User, UserSchedule, WatchlistUpdate
from services import watchlist_update_service as service


def history(change=7, session_day="2026-10-05"):
    previous_day = (date.fromisoformat(session_day) - timedelta(days=1)).isoformat()
    return {"data": [{"date": previous_day, "close": 100},
                     {"date": session_day, "close": 100 + change}]}


ARTICLE = {"headline": "What changed", "introduction": "A sourced introduction.",
           "sections": [{"heading": "The evidence", "body": "The cause remains uncertain."}],
           "watch_next": "Watch the next filing.",
           "sources": [{"title": "Company filing", "url": "https://example.com/filing",
                        "publisher": "Example", "published_time": "2026-10-05"}]}


class TestMovementThreshold(unittest.TestCase):
    def test_strict_six_percent_boundary_in_both_directions(self):
        for change, eligible in [(6, False), (-6, False), (6.001, True), (-6.001, True), (0, False)]:
            with self.subTest(change=change):
                self.assertEqual(service.latest_move("TEST", history(change), date(2026, 10, 6)) is not None, eligible)

    def test_forming_candle_is_not_a_completed_move(self):
        data = history(1)
        data["data"].append({"date": "2026-10-06", "close": 130})
        self.assertIsNone(service.latest_move("TEST", data, date(2026, 10, 6)))

    def test_stale_or_invalid_data_does_not_trigger(self):
        for payload in ({"data": []}, history(10, "2026-09-25"), history(float("nan")), history(float("inf"))):
            self.assertIsNone(service.latest_move("TEST", payload, date(2026, 10, 6)))

    def test_adjusted_closes_avoid_a_split_alert(self):
        data = {"data": [{"date": "2026-10-04", "close": 100, "adj_close": 50},
                         {"date": "2026-10-05", "close": 51, "adj_close": 51}]}
        self.assertIsNone(service.latest_move("TEST", data, date(2026, 10, 6)))


class TestWatchlistUpdates(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.db.add_all([User(id=1, email="one@example.invalid"), User(id=2, email="two@example.invalid")])
        self.db.add(Subscription(user_id=1, ticker="TEST", email_updates=True))
        self.db.commit()
        self.now = datetime(2026, 10, 6, 8, 5, tzinfo=timezone.utc)
        self.gateway = Mock()
        self.gateway.get_historical.return_value = history()
        self.researcher = Mock(return_value=ARTICLE)
        self.sender = Mock(return_value=True)
        self.score = patch("processing.get_ticker_event_summary", return_value=SimpleNamespace(event_score=12, events=[]))
        self.score_mock = self.score.start()
        self.environment = patch.dict("os.environ", {"DIGEST_DEFAULT_TIMEZONE": "UTC"})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.score.stop()
        self.db.close()
        self.engine.dispose()

    def run_updates(self, now=None):
        return service.run_watchlist_updates(self.db, now=now or self.now, gateway=self.gateway,
                                            researcher=self.researcher, sender=self.sender)

    def test_default_enabled_and_combined_article(self):
        self.db.add(Subscription(user_id=1, ticker="SECOND", email_updates=True))
        self.db.commit()
        self.assertTrue(service.get_preferences(self.db, 1)["enabled"])
        result = self.run_updates()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.researcher.call_count, 1)
        self.assertEqual({m["ticker"] for m in self.sender.call_args.args[2]}, {"TEST", "SECOND"})
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "sent")

    def test_small_move_never_calls_event_engine_llm_or_mail(self):
        self.gateway.get_historical.return_value = history(6)
        self.run_updates()
        self.score_mock.assert_not_called()
        self.researcher.assert_not_called()
        self.sender.assert_not_called()

    def test_large_move_with_low_event_score_never_calls_llm_or_mail(self):
        self.score_mock.return_value.event_score = service.MIN_EVENT_SCORE - .01
        self.run_updates()
        self.researcher.assert_not_called()
        self.sender.assert_not_called()

    def test_event_score_boundary_is_inclusive(self):
        self.score_mock.return_value.event_score = service.MIN_EVENT_SCORE
        self.assertEqual(self.run_updates()["sent"], 1)

    def test_user_opt_out_and_per_ticker_opt_out(self):
        service.set_preferences(self.db, 1, enabled=False, timezone_name="UTC")
        self.run_updates()
        self.gateway.get_historical.assert_not_called()
        service.set_preferences(self.db, 1, enabled=True, timezone_name="UTC")
        self.db.query(Subscription).update({"email_updates": False})
        self.db.commit()
        self.run_updates()
        self.sender.assert_not_called()

    def test_users_are_isolated_and_opt_out_is_persistent(self):
        self.db.add(Subscription(user_id=2, ticker="TEST", email_updates=True))
        self.db.commit()
        service.set_preferences(self.db, 1, enabled=False, timezone_name="UTC")
        self.run_updates()
        self.assertEqual(self.sender.call_args.args[0], "two@example.invalid")
        self.assertEqual(self.sender.call_count, 1)
        self.assertFalse(service.get_preferences(self.db, 1)["enabled"])

    def test_repeated_ticks_and_next_morning_do_not_repeat_same_session(self):
        self.run_updates()
        self.run_updates(self.now + timedelta(minutes=15))
        self.run_updates(self.now + timedelta(days=1))
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.researcher.call_count, 1)

    def test_new_session_can_send_next_day(self):
        self.run_updates()
        self.gateway.get_historical.return_value = history(-8, "2026-10-06")
        self.run_updates(self.now + timedelta(days=1))
        self.assertEqual(self.sender.call_count, 2)

    def test_saved_timezone_and_morning_window(self):
        service.set_preferences(self.db, 1, enabled=True, timezone_name="America/New_York")
        self.run_updates()  # 04:05 local
        self.sender.assert_not_called()
        self.run_updates(datetime(2026, 10, 6, 12, 5, tzinfo=timezone.utc))
        self.assertEqual(self.sender.call_count, 1)

    def test_inherits_saved_digest_timezone_and_rejects_invalid_zone(self):
        self.db.add(UserSchedule(user_id=1, schedule_type="daily_digest", cron_expression="0 8 * * *",
                                 timezone="Asia/Jerusalem"))
        self.db.commit()
        self.assertEqual(service.get_preferences(self.db, 1)["timezone"], "Asia/Jerusalem")
        with self.assertRaises(ValueError):
            service.set_preferences(self.db, 1, enabled=False, timezone_name="Not/AZone")

    def test_old_saved_folder_or_overlong_zone_falls_back_to_utc(self):
        # Digest schedules saved 2026-03-16..2026-11-16 skipped the zone check, so
        # rows like "America" (IsADirectoryError) or very long names (OSError) exist.
        for bad in ("America", "A" * 300):
            with self.subTest(zone=bad[:10]):
                self.db.query(WatchlistUpdate).delete()
                self.db.query(UserSchedule).delete()
                self.db.add(UserSchedule(user_id=1, schedule_type="daily_digest", cron_expression="0 8 * * *",
                                         timezone=bad))
                self.db.commit()
                self.assertEqual(service.get_preferences(self.db, 1)["timezone"], "UTC")
                self.assertEqual(self.run_updates()["sent"], 1)
                result = service.set_preferences(self.db, 1, enabled=False, timezone_name=None)
                self.assertEqual(result, {"enabled": False, "timezone": "UTC", "hour": service.MORNING_HOUR})

    def test_bad_default_timezone_env_falls_back_to_utc(self):
        with patch.dict("os.environ", {"DIGEST_DEFAULT_TIMEZONE": "America"}):
            self.assertEqual(service.get_preferences(self.db, 1)["timezone"], "UTC")

    def test_research_failure_retries_with_limit_and_no_mail(self):
        self.researcher.side_effect = RuntimeError("model unavailable")
        for minutes in (0, 1, 15, 30, 45):
            self.run_updates(self.now + timedelta(minutes=minutes))
        self.assertEqual(self.researcher.call_count, 3)
        self.sender.assert_not_called()

    def test_opt_out_during_research_prevents_send(self):
        def opt_out(*args):
            service.set_preferences(self.db, 1, enabled=False, timezone_name="UTC")
            return ARTICLE
        self.researcher.side_effect = opt_out
        self.run_updates()
        self.sender.assert_not_called()

    def test_unfollow_during_research_prevents_send(self):
        def unfollow(*args):
            self.db.query(Subscription).delete()
            self.db.commit()
            return ARTICLE
        self.researcher.side_effect = unfollow
        self.run_updates()
        self.sender.assert_not_called()

    def test_unknown_delivery_is_not_retried_automatically(self):
        self.sender.return_value = False
        self.run_updates()
        self.run_updates(self.now + timedelta(minutes=15))
        self.run_updates(self.now + timedelta(days=1))
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.db.query(WatchlistUpdate).order_by(WatchlistUpdate.id).first().status, "delivery_unknown")

    def test_unknown_outcome_is_not_retried_automatically(self):
        self.sender.return_value = "unknown"
        self.run_updates()
        self.run_updates(self.now + timedelta(minutes=15))
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "delivery_unknown")

    def test_failed_outcome_is_retried_and_later_sent(self):
        # A rotated SMTP password used to end as "delivery_unknown", so nobody got
        # that day's email and nothing retried.
        self.sender.return_value = "failed"
        result = self.run_updates()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "failed")
        self.sender.return_value = "sent"
        result = self.run_updates(self.now + timedelta(minutes=15))
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.sender.call_args.args[2][0]["ticker"], "TEST")
        row = self.db.query(WatchlistUpdate).one()
        self.assertEqual(row.status, "sent")
        self.assertIsNotNone(row.sent_at)

    def test_sent_outcome_ends_sent(self):
        self.sender.return_value = "sent"
        self.assertEqual(self.run_updates()["sent"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "sent")

    def test_default_sender_reports_each_outcome(self):
        from services import email_service
        for outcome in ("sent", "unknown", "failed"):
            summary = {"sent": [], "unknown": [], "failed": []}
            summary[outcome] = ["test@example.invalid"]
            with patch.object(email_service, "_deliver", return_value=summary):
                self.assertEqual(email_service.deliver_watchlist_update_email(
                    "test@example.invalid", ARTICLE, [], "2026-10-06"), outcome)

    def test_active_claim_is_not_claimed_twice(self):
        now = self.now.replace(tzinfo=None)
        self.assertIsNotNone(service._claim(self.db, 1, self.now.date(), now))
        self.assertIsNone(service._claim(self.db, 1, self.now.date(), now))

    def test_expired_worker_cannot_send_after_lease_is_reclaimed(self):
        now = self.now.replace(tzinfo=None)
        first = service._claim(self.db, 1, self.now.date(), now)
        row_id, first_attempt = first.id, first.attempts
        second = service._claim(self.db, 1, self.now.date(), now + timedelta(hours=2, minutes=1))
        self.assertEqual(second.attempts, 2)
        self.assertFalse(service._finish_phase(self.db, row_id, first_attempt, {"status": "sending"}))
        self.db.refresh(second)
        self.assertEqual(second.status, "researching")

    def test_api_only_changes_current_user_and_validates_timezone(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from auth import get_current_user
        from database import get_db
        from routers.schedule import router
        # Use route functions directly so the in-memory SQLite session stays in its owning thread.
        from routers.schedule import get_watchlist_notifications, update_watchlist_notifications, WatchlistUpdatePreference
        user = self.db.query(User).filter_by(id=1).one()
        self.assertTrue(get_watchlist_notifications(current_user=user, db=self.db)["enabled"])
        result = update_watchlist_notifications(WatchlistUpdatePreference(enabled=False, timezone="UTC"),
                                               current_user=user, db=self.db)
        self.assertFalse(result["enabled"])
        self.assertTrue(service.get_preferences(self.db, 2)["enabled"])
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: None
        # No auth override: the actual dependency must reject unauthenticated requests.
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/watchlist/notifications").status_code, 401)
            self.assertEqual(client.put("/api/watchlist/notifications", json={"enabled": False}).status_code, 401)

    def test_no_silent_twenty_five_ticker_limit(self):
        self.db.add_all([Subscription(user_id=1, ticker=f"T{i:02}", email_updates=True) for i in range(26)])
        self.db.commit()
        self.gateway.get_historical.side_effect = lambda ticker, **_: history(7 if ticker == "T25" else 0)
        self.run_updates()
        self.assertEqual(self.gateway.get_historical.call_count, 27)
        self.assertEqual(self.sender.call_args.args[2][0]["ticker"], "T25")

    def _with_dead_ticker(self, test_history=None):
        """Add GONE (a delisted name whose history comes back as an error) next to TEST."""
        self.db.add(Subscription(user_id=1, ticker="GONE", email_updates=True))
        self.db.commit()
        test_history = test_history or history()
        self.gateway.get_historical.side_effect = (
            lambda ticker, **_: {"error": "No data found, symbol may be delisted"} if ticker == "GONE" else test_history)

    def test_one_ticker_without_history_does_not_block_others(self):
        self._with_dead_ticker()
        result = self.run_updates()
        self.assertEqual(result["sent"], 1)
        self.assertEqual([m["ticker"] for m in self.sender.call_args.args[2]], ["TEST"])
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "sent")

    def test_all_tickers_without_history_still_retries(self):
        self.db.add(Subscription(user_id=1, ticker="GONE", email_updates=True))
        self.db.commit()
        self.gateway.get_historical.side_effect = None
        self.gateway.get_historical.return_value = {"error": "upstream down"}
        result = self.run_updates()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "failed")
        self.researcher.assert_not_called()
        self.sender.assert_not_called()

    def test_dead_ticker_and_no_move_is_skipped(self):
        self._with_dead_ticker(history(1))
        result = self.run_updates()
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "skipped")
        self.researcher.assert_not_called()
        self.sender.assert_not_called()

    def test_unavailable_event_score_fails_and_later_run_sends(self):
        # A real 7% move whose score couldn't be loaded is unknown, not "too low".
        self.score_mock.return_value = SimpleNamespace(event_score=None, available=False, events=[])
        result = self.run_updates()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "failed")
        self.sender.assert_not_called()
        self.score_mock.return_value = SimpleNamespace(event_score=12, available=True, events=[])
        result = self.run_updates(self.now + timedelta(hours=3))
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "sent")

    def test_real_low_event_score_is_still_skipped(self):
        self.score_mock.return_value = SimpleNamespace(
            event_score=service.MIN_EVENT_SCORE - .01, available=True, events=[])
        result = self.run_updates()
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "skipped")

    def test_one_ticker_without_event_score_does_not_block_others(self):
        self.db.add(Subscription(user_id=1, ticker="NOSCORE", email_updates=True))
        self.db.commit()
        self.score_mock.side_effect = lambda gateway, ticker, **_: (
            SimpleNamespace(event_score=None, available=False, events=[]) if ticker == "NOSCORE"
            else SimpleNamespace(event_score=12, available=True, events=[]))
        result = self.run_updates()
        self.assertEqual(result["sent"], 1)
        self.assertEqual([m["ticker"] for m in self.sender.call_args.args[2]], ["TEST"])
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "sent")

    def test_dead_ticker_history_is_fetched_once_for_all_followers(self):
        self._with_dead_ticker()
        self.db.add_all([Subscription(user_id=2, ticker="GONE", email_updates=True),
                         Subscription(user_id=2, ticker="TEST", email_updates=True)])
        self.db.commit()
        result = self.run_updates()
        self.assertEqual(result["sent"], 2)
        gone_calls = [c for c in self.gateway.get_historical.call_args_list if c.args[0] == "GONE"]
        self.assertEqual(len(gone_calls), 1)

    def _run_with_real_research(self, get_news):
        """AAPL and SMLL both move; only AAPL has news. Uses the real research_article."""
        self.db.query(Subscription).delete()
        self.db.add_all([Subscription(user_id=1, ticker="AAPL", email_updates=True),
                         Subscription(user_id=1, ticker="SMLL", email_updates=True)])
        self.db.commit()
        self.gateway.get_news.side_effect = get_news
        model = Mock()
        model.invoke.return_value = SimpleNamespace(content="Research notes.")
        model.with_structured_output.return_value.invoke.return_value = service.WatchlistArticle.model_validate(ARTICLE)
        with patch("ai_engine.llm_provider.get_llm", return_value=model), \
             patch("ai_engine.tradingagents.agents.utils.article_fetcher.enrich_articles_with_content"):
            result = service.run_watchlist_updates(self.db, now=self.now, gateway=self.gateway,
                                                  researcher=service.research_article, sender=self.sender)
        return result, model

    def _assert_only_aapl_covered(self, result, model):
        self.assertEqual(result["sent"], 1)
        model.invoke.assert_called_once()
        prompt = model.invoke.call_args.args[0][1].content
        context = json.loads(prompt[prompt.index("{"):])
        self.assertEqual([e["move"]["ticker"] for e in context["evidence"]], ["AAPL"])
        article = self.sender.call_args.args[1]
        self.assertEqual([s["url"] for s in article["sources"]], ["https://example.com/aapl"])
        self.assertEqual(article["covered_tickers"], ["AAPL"])
        self.assertEqual([m["ticker"] for m in self.sender.call_args.args[2]], ["AAPL"])
        row = self.db.query(WatchlistUpdate).one()
        self.assertEqual(row.status, "sent")
        self.assertEqual([m["ticker"] for m in json.loads(row.moves_json)], ["AAPL"])

    AAPL_NEWS = {"articles": [{"title": "Apple update", "summary": "Apple said something.",
                               "link": "https://example.com/aapl"}]}

    def test_one_ticker_without_news_does_not_block_others(self):
        result, model = self._run_with_real_research(
            lambda ticker, **_: self.AAPL_NEWS if ticker == "AAPL" else {"articles": []})
        self._assert_only_aapl_covered(result, model)

    def test_news_error_for_one_ticker_does_not_block_others(self):
        def get_news(ticker, **_):
            if ticker == "SMLL":
                raise ConnectionError("news feed timed out")
            return self.AAPL_NEWS
        result, model = self._run_with_real_research(get_news)
        self._assert_only_aapl_covered(result, model)

    def test_no_news_for_any_ticker_fails_and_retries(self):
        result, model = self._run_with_real_research(lambda ticker, **_: {"articles": []})
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.db.query(WatchlistUpdate).one().status, "failed")
        model.invoke.assert_not_called()
        self.sender.assert_not_called()


class TestResearchAndEmail(unittest.TestCase):
    def test_two_pass_analysis_reads_articles_and_keeps_verified_sources(self):
        gateway = Mock()
        gateway.get_news.return_value = {"articles": [
            {"title": "A filing", "summary": "A company update.", "link": "https://example.com/filing"}]}
        model = Mock()
        model.invoke.return_value = SimpleNamespace(content="Evidence and alternative explanations.")
        model.with_structured_output.return_value.invoke.return_value = service.WatchlistArticle.model_validate(ARTICLE)
        with patch("ai_engine.llm_provider.get_llm", return_value=model), \
             patch("ai_engine.tradingagents.agents.utils.article_fetcher.enrich_articles_with_content") as enrich:
            result = service.research_article(gateway, [{"ticker": "TEST"}], ["TEST"])
        enrich.assert_called_once()
        model.invoke.assert_called_once()
        model.with_structured_output.return_value.invoke.assert_called_once()
        self.assertEqual(result["sources"][0]["url"], "https://example.com/filing")

    def test_empty_news_does_not_produce_an_article(self):
        gateway = Mock()
        gateway.get_news.return_value = {"articles": []}
        with patch("ai_engine.llm_provider.get_llm") as model:
            with self.assertRaises(RuntimeError):
                service.research_article(gateway, [{"ticker": "TEST"}], ["TEST"])
            model.assert_not_called()

    def test_email_escapes_model_html_and_has_opt_out_link(self):
        from services import email_service
        article = {**ARTICLE, "headline": "<script>bad()</script>"}
        moves = [{"ticker": "TEST", "change_percent": -7, "session_date": "2026-10-05", "price_basis": "close"}]
        with patch.object(email_service, "_deliver", return_value={"sent": ["test@example.invalid"]}) as send:
            self.assertEqual(
                email_service.deliver_watchlist_update_email("test@example.invalid", article, moves, "2026-10-06"),
                email_service.SENT,
            )
        html = send.call_args.args[3]
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("Turn off morning watchlist updates", html)
        self.assertIn("-7.00%", html)


if __name__ == "__main__":
    unittest.main()
