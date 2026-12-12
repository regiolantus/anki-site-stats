"""Tests for the Anki add-on that pushes review counts to POST /api/anki.

Anki's own modules (aqt) and requests are replaced with stubs, and the review
log is a real SQLite table, so the add-on's query runs as it does in Anki.

Run from the repository root:  npm run test:addon
(or: python -m unittest discover -s anki-addon/tests -t anki-addon)
"""

from __future__ import annotations

import importlib
import sqlite3
import sys
import types
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

DAY_S = 86_400
DAY_MS = DAY_S * 1000
# the API refuses pushes with more days than this (src/types/anki.ts).
MAX_PUSH_DAYS = 800


def _install_stubs() -> types.SimpleNamespace:
    """Fake aqt, aqt.qt, aqt.utils and requests modules, before the add-on imports them."""
    hooks = types.SimpleNamespace(
        reviewer_did_answer_card=[],
        sync_did_finish=[],
        profile_will_close=[],
    )
    menu = mock.Mock()
    mw = types.SimpleNamespace(
        col=None,
        addonManager=mock.Mock(),
        taskman=mock.Mock(),
        form=types.SimpleNamespace(menuTools=menu),
    )
    aqt = types.ModuleType("aqt")
    aqt.gui_hooks = hooks
    aqt.mw = mw
    qt = types.ModuleType("aqt.qt")
    qt.QAction = mock.Mock(name="QAction")
    utils = types.ModuleType("aqt.utils")
    utils.tooltip = mock.Mock(name="tooltip")
    requests = types.ModuleType("requests")
    requests.post = mock.Mock(name="requests.post")

    sys.modules.update({"aqt": aqt, "aqt.qt": qt, "aqt.utils": utils, "requests": requests})
    return types.SimpleNamespace(hooks=hooks, mw=mw, qt=qt, utils=utils, requests=requests, menu=menu)


class Collection:
    """Just enough of an Anki collection: a revlog table and the scheduler's day cutoff."""

    def __init__(self, day_cutoff: int):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE revlog (id INTEGER PRIMARY KEY, ease INTEGER, time INTEGER)")
        self.sched = types.SimpleNamespace(day_cutoff=day_cutoff)
        self.db = types.SimpleNamespace(all=lambda sql, *args: self.conn.execute(sql, args).fetchall())
        self._next = 0

    def review(self, at_ms: int, *, ease: int = 3, time_ms: int = 5000) -> None:
        # revlog ids are epoch ms and unique; nudge duplicates apart.
        self._next += 1
        self.conn.execute("INSERT INTO revlog VALUES (?, ?, ?)", (at_ms + self._next, ease, time_ms))


class Response:
    def __init__(self, status: int, body=None, reason: str = "OK"):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.reason = reason
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class AddonTestCase(unittest.TestCase):
    def setUp(self):
        self.stubs = _install_stubs()
        sys.modules.pop("site_stats", None)
        self.addon = importlib.import_module("site_stats")
        # 4am rollover: the cutoff is tomorrow 04:00 local.
        cutoff = datetime(2026, 6, 16, 4, 0, 0)
        self.cutoff_s = int(cutoff.timestamp())
        self.col = Collection(self.cutoff_s)
        self.stubs.mw.col = self.col
        self.config = {"endpoint": "https://site.test", "token": "tok", "days": 400}
        self.stubs.mw.addonManager.getConfig.return_value = self.config
        self.today = date.fromtimestamp(self.cutoff_s - DAY_S)

    def tearDown(self):
        self.col.conn.close()
        for name in ("aqt", "aqt.qt", "aqt.utils", "requests", "site_stats"):
            sys.modules.pop(name, None)

    def at(self, days_ago: int, hours_after_rollover: float = 1) -> int:
        """Epoch ms `days_ago` anki days back, some hours after that day's rollover."""
        start_s = self.cutoff_s - (days_ago + 1) * DAY_S
        return int((start_s + hours_after_rollover * 3600) * 1000)


class EndpointTest(AddonTestCase):
    def test_bare_site_url_gets_the_route(self):
        self.assertEqual(self.addon._endpoint("https://site.test"), "https://site.test/api/anki")
        self.assertEqual(self.addon._endpoint("https://site.test/"), "https://site.test/api/anki")

    def test_full_url_is_kept(self):
        self.assertEqual(self.addon._endpoint("https://site.test/api/anki"), "https://site.test/api/anki")
        self.assertEqual(self.addon._endpoint("http://localhost:4321/custom"), "http://localhost:4321/custom")

    def test_whitespace_is_trimmed(self):
        self.assertEqual(self.addon._endpoint("  https://site.test  "), "https://site.test/api/anki")

    def test_blank_is_blank(self):
        self.assertEqual(self.addon._endpoint(""), "")
        self.assertEqual(self.addon._endpoint("   "), "")


class PayloadTest(AddonTestCase):
    def test_counts_reviews_and_seconds_per_anki_day(self):
        self.col.review(self.at(0), time_ms=4000)
        self.col.review(self.at(0, 10), time_ms=6600)
        self.col.review(self.at(2), time_ms=1000)
        payload = self.addon._payload(7)
        self.assertEqual(payload["from"], (self.today - timedelta(days=6)).isoformat())
        self.assertEqual(
            payload["days"],
            [
                {"date": (self.today - timedelta(days=2)).isoformat(), "reviews": 1, "seconds": 1},
                {"date": self.today.isoformat(), "reviews": 2, "seconds": 11},
            ],
        )

    def test_reviews_before_the_rollover_count_for_the_previous_day(self):
        # 3am is before the 4am rollover, so it still belongs to yesterday's anki day.
        self.col.review(self.at(0, -1))
        self.col.review(self.at(0, 0))  # exactly at rollover: today.
        days = self.addon._payload(3)["days"]
        self.assertEqual(
            [(d["date"], d["reviews"]) for d in days],
            [((self.today - timedelta(days=1)).isoformat(), 1), (self.today.isoformat(), 1)],
        )

    def test_manual_reschedules_are_not_reviews(self):
        self.col.review(self.at(0), ease=0)
        self.col.review(self.at(0), ease=1)
        self.assertEqual(self.addon._payload(1)["days"][0]["reviews"], 1)

    def test_only_the_requested_days_are_read(self):
        self.col.review(self.at(5))
        self.col.review(self.at(4))
        days = self.addon._payload(5)["days"]
        self.assertEqual([d["date"] for d in days], [(self.today - timedelta(days=4)).isoformat()])

    def test_reviews_after_the_cutoff_are_ignored(self):
        self.col.review(self.cutoff_s * 1000 + 1000)
        self.assertEqual(self.addon._payload(3)["days"], [])

    def test_null_review_time_counts_zero_seconds(self):
        self.col.conn.execute("INSERT INTO revlog VALUES (?, 3, NULL)", (self.at(0),))
        self.assertEqual(self.addon._payload(1)["days"][0]["seconds"], 0)

    def test_empty_collection_still_names_the_range(self):
        payload = self.addon._payload(10)
        self.assertEqual(payload, {"from": (self.today - timedelta(days=9)).isoformat(), "days": []})

    def test_payload_meets_the_api_contract(self):
        for n in range(0, 800, 3):
            self.col.review(self.at(n), time_ms=n * 37)
        payload = self.addon._payload(MAX_PUSH_DAYS)
        dates = [d["date"] for d in payload["days"]]
        self.assertLessEqual(len(dates), MAX_PUSH_DAYS)
        self.assertEqual(len(dates), len(set(dates)), "dates must be unique")
        self.assertEqual(dates, sorted(dates))
        for d in payload["days"]:
            date.fromisoformat(d["date"])
            self.assertGreaterEqual(d["date"], payload["from"])
            self.assertIsInstance(d["reviews"], int)
            self.assertIsInstance(d["seconds"], int)
            self.assertGreater(d["reviews"], 0)
            self.assertGreaterEqual(d["seconds"], 0)


class SendTest(AddonTestCase):
    def test_posts_json_with_bearer_token(self):
        self.stubs.requests.post.return_value = Response(200, {"stored": 3})
        stored = self.addon._send({"from": "2026-06-15", "days": []}, "https://site.test/api/anki", "tok", 15)
        self.assertEqual(stored, 3)
        self.stubs.requests.post.assert_called_once_with(
            "https://site.test/api/anki",
            json={"from": "2026-06-15", "days": []},
            headers={"Authorization": "Bearer tok", "User-Agent": "anki-site-stats/1.0"},
            timeout=15,
        )

    def test_raises_with_the_server_reason(self):
        self.stubs.requests.post.return_value = Response(401, {"error": "Unauthorized"}, "Unauthorized")
        with self.assertRaisesRegex(RuntimeError, "^401 Unauthorized$"):
            self.addon._send({}, "u", "t", 1)

    def test_raises_with_the_http_reason_for_a_non_json_error(self):
        self.stubs.requests.post.return_value = Response(502, ValueError("not json"), "Bad Gateway")
        with self.assertRaisesRegex(RuntimeError, "^502 Bad Gateway$"):
            self.addon._send({}, "u", "t", 1)


class PushTest(AddonTestCase):
    def run_background(self):
        """Runs what push() handed the task manager, as Anki would."""
        task, done = self.stubs.mw.taskman.run_in_background.call_args.args
        future = mock.Mock()
        try:
            value = task()
            future.result.return_value = value
        except Exception as err:  # noqa: BLE001
            future.result.side_effect = err
        done(future)

    def test_does_nothing_without_a_collection(self):
        self.stubs.mw.col = None
        self.addon.push()
        self.stubs.requests.post.assert_not_called()
        self.stubs.mw.taskman.run_in_background.assert_not_called()

    def test_asks_for_config_when_announced_and_unset(self):
        self.config.update(endpoint="", token="")
        self.addon.push(announce=True)
        self.stubs.utils.tooltip.assert_called_once()
        self.assertIn("set endpoint and token", self.stubs.utils.tooltip.call_args.args[0])
        self.stubs.mw.taskman.run_in_background.assert_not_called()

    def test_stays_quiet_when_unset_and_not_announced(self):
        self.config.update(token="  ")
        self.addon.push()
        self.stubs.utils.tooltip.assert_not_called()

    def test_sends_in_the_background_and_announces_the_count(self):
        self.col.review(self.at(0))
        self.stubs.requests.post.return_value = Response(200, {"stored": 1})
        self.addon.push(announce=True)
        self.stubs.requests.post.assert_not_called()
        self.run_background()
        url = self.stubs.requests.post.call_args.args[0]
        self.assertEqual(url, "https://site.test/api/anki")
        self.assertEqual(self.stubs.requests.post.call_args.kwargs["timeout"], self.addon.TIMEOUT)
        self.stubs.utils.tooltip.assert_called_once_with("Site stats: pushed 1 days")

    def test_reads_the_configured_number_of_days(self):
        self.stubs.requests.post.return_value = Response(200, {"stored": 0})
        for configured, expected in ((30, 30), (5000, MAX_PUSH_DAYS), (0, 400), (None, 400), (-5, 1)):
            self.config["days"] = configured
            with mock.patch.object(self.addon, "_payload", wraps=self.addon._payload) as payload:
                self.addon.push()
            payload.assert_called_once_with(expected)

    def test_a_failed_push_is_retried_on_close(self):
        self.stubs.requests.post.return_value = Response(500, {"error": "Internal error"}, "Server Error")
        self.addon.push()
        self.run_background()
        self.assertTrue(self.addon._dirty)
        self.assertIn("push failed (500 Internal error)", self.stubs.utils.tooltip.call_args.args[0])

        self.stubs.requests.post.reset_mock()
        self.stubs.requests.post.return_value = Response(200, {"stored": 0})
        self.addon._on_close()
        self.stubs.requests.post.assert_called_once()
        self.assertEqual(self.stubs.requests.post.call_args.kwargs["timeout"], self.addon.CLOSE_TIMEOUT)

    def test_close_without_answers_sends_nothing(self):
        self.addon._on_close()
        self.stubs.requests.post.assert_not_called()

    def test_answering_a_card_marks_a_push_due_on_close(self):
        self.stubs.requests.post.return_value = Response(200, {"stored": 0})
        self.addon._on_answer(object(), object(), 3)
        self.addon._on_close()
        self.stubs.requests.post.assert_called_once()
        self.assertFalse(self.addon._dirty)

    def test_a_failure_on_close_never_raises(self):
        self.stubs.requests.post.side_effect = ConnectionError("offline")
        self.addon._on_answer()
        with mock.patch("builtins.print") as printed:
            self.addon._on_close()
        self.assertIn("push failed", printed.call_args.args[0])


class HooksTest(AddonTestCase):
    def test_registers_its_hooks_and_menu_item(self):
        self.assertIn(self.addon._on_answer, self.stubs.hooks.reviewer_did_answer_card)
        self.assertIn(self.addon.push, self.stubs.hooks.sync_did_finish)
        self.assertIn(self.addon._on_close, self.stubs.hooks.profile_will_close)
        self.stubs.qt.QAction.assert_called_once_with("Push reviews to site", self.stubs.mw)
        self.stubs.menu.addAction.assert_called_once()


if __name__ == "__main__":
    unittest.main()
