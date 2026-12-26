"""Tests for the Anki add-on that pushes review counts to POST /api/anki.

Anki's own modules (aqt) and requests are replaced with stubs, and the review
log is a real SQLite table, so the add-on's query runs as it does in Anki.

Run from the repository root:  python -m unittest discover -s tests -t .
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
# most days the add-on sends in one push (README: server contract).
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
    """Just enough of an Anki collection: its tables, decks, note types and the scheduler's day cutoff."""

    def __init__(self, day_cutoff: int):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            """
            CREATE TABLE revlog (id INTEGER PRIMARY KEY, cid INTEGER, ease INTEGER, time INTEGER, type INTEGER);
            CREATE TABLE notes (id INTEGER PRIMARY KEY, mid INTEGER, flds TEXT);
            CREATE TABLE cards (id INTEGER PRIMARY KEY, nid INTEGER, did INTEGER, odid INTEGER,
                                type INTEGER, ivl INTEGER, lapses INTEGER);
            """
        )
        # deck name -> id, and note type name -> (id, field names).
        self.deck_ids: dict[str, int] = {}
        self.notetypes: dict[str, tuple[int, list[str]]] = {}
        self.decks = types.SimpleNamespace(
            id_for_name=self.deck_ids.get,
            deck_and_child_ids=lambda did: [
                i for n, i in self.deck_ids.items() if i == did or n.startswith(self._deck_name(did) + "::")
            ],
        )
        self.models = types.SimpleNamespace(
            by_name=lambda name: {"id": self.notetypes[name][0], "name": name} if name in self.notetypes else None,
            field_names=lambda notetype: self.notetypes[notetype["name"]][1],
        )
        self.sched = types.SimpleNamespace(day_cutoff=day_cutoff)
        self.db = types.SimpleNamespace(all=lambda sql, *args: self.conn.execute(sql, args).fetchall())
        self._next = 0

    def _deck_name(self, did: int) -> str:
        return next(n for n, i in self.deck_ids.items() if i == did)

    def card(self, deck: str, *, fields=("w",), notetype="jlpt", type=2, ivl=1, lapses=0, home: str | None = None) -> int:
        """A note with one card in `deck`; `home` is its own deck when `deck` is a filtered one. Its card's id."""
        self._next += 1
        mid = self.notetypes[notetype][0] if notetype in self.notetypes else 0
        self.conn.execute("INSERT INTO notes VALUES (?, ?, ?)", (self._next, mid, "\x1f".join((*fields, "", ""))))
        self.conn.execute(
            "INSERT INTO cards VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self._next, self._next, self.deck_ids[deck], self.deck_ids[home] if home else 0, type, ivl, lapses),
        )
        return self._next

    def review(self, at_ms: int, *, ease: int = 3, time_ms: int = 5000, type: int = 1, card: int = 0) -> None:
        # revlog ids are epoch ms and unique; nudge duplicates apart.
        self._next += 1
        self.conn.execute("INSERT INTO revlog VALUES (?, ?, ?, ?, ?)", (at_ms + self._next, card, ease, time_ms, type))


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
                {"date": (self.today - timedelta(days=2)).isoformat(), "reviews": 1, "seconds": 1, "remembered": 100},
                {"date": self.today.isoformat(), "reviews": 2, "seconds": 11, "remembered": 100},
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

    def test_remembered_is_the_share_of_due_cards_not_answered_again(self):
        for ease in (1, 2, 3):
            self.col.review(self.at(0), ease=ease)
        self.col.review(self.at(0), ease=1, type=0)  # a learning step
        self.assertEqual(self.addon._payload(1)["days"][0]["remembered"], 67)

    def test_a_day_with_no_due_cards_goes_by_all_its_answers(self):
        self.col.review(self.at(0), ease=1, type=0)
        self.col.review(self.at(0), ease=3, type=0)
        self.col.review(self.at(0), ease=0, type=4)  # a reschedule is no answer
        self.assertEqual(self.addon._payload(1)["days"][0]["remembered"], 50)

    def test_only_the_requested_days_are_read(self):
        self.col.review(self.at(5))
        self.col.review(self.at(4))
        days = self.addon._payload(5)["days"]
        self.assertEqual([d["date"] for d in days], [(self.today - timedelta(days=4)).isoformat()])

    def test_reviews_after_the_cutoff_are_ignored(self):
        self.col.review(self.cutoff_s * 1000 + 1000)
        self.assertEqual(self.addon._payload(3)["days"], [])

    def test_null_review_time_counts_zero_seconds(self):
        self.col.conn.execute("INSERT INTO revlog VALUES (?, 0, 3, NULL, 1)", (self.at(0),))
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


class StatsTest(AddonTestCase):
    FIELDS = {"jlpt": ["Expression", "Reading", "Meaning"]}

    def setUp(self):
        super().setUp()
        self.col.deck_ids.update({"N3": 1, "Anime": 2, "Anime::K-On": 3, "Private": 4, "Cram": 5})
        self.col.notetypes.update({"jlpt": (10, ["Expression", "Reading", "Meaning"]), "basic": (11, ["Front", "Back"])})

    def words(self, decks=("N3",), fields=None):
        return self.addon._stats(list(decks), self.FIELDS if fields is None else fields)["words"]

    def test_totals_cover_the_whole_log(self):
        self.col.review(self.at(900), time_ms=1500)
        self.col.review(self.at(900), time_ms=1500)
        self.col.review(self.at(0), time_ms=4000)
        self.col.review(self.at(0), ease=0)
        stats = self.addon._stats([], {})
        self.assertEqual((stats["reviews"], stats["seconds"], stats["days"]), (3, 7, 2))
        first = (self.today - timedelta(days=900)).isoformat()
        self.assertEqual(stats["since"], first)
        self.assertEqual(stats["busiest"], {"date": first, "reviews": 2})

    def test_an_empty_collection_has_no_dates(self):
        self.assertEqual(
            self.addon._stats([], {}),
            {
                "reviews": 0,
                "seconds": 0,
                "days": 0,
                "since": None,
                "busiest": None,
                "retention": {"reviews": 0, "passed": 0},
                "decks": [],
                "words": [],
                "stuck": [],
                "newest": [],
                "kanji": {"chars": "", "levels": ""},
            },
        )

    def test_retention_counts_due_reviews_of_the_last_year(self):
        self.col.review(self.at(0), ease=3)
        self.col.review(self.at(364), ease=2)
        self.col.review(self.at(1), ease=1)
        self.col.review(self.at(1), ease=1, type=0)  # a learning step
        self.col.review(self.at(365), ease=1)  # too old
        self.assertEqual(self.addon._stats([], {})["retention"], {"reviews": 3, "passed": 2})

    def test_deck_progress_counts_subdecks(self):
        self.col.card("Anime", type=0, ivl=0)
        self.col.card("Anime::K-On", ivl=20)
        self.col.card("Anime::K-On", ivl=21)
        self.col.card("N3")
        self.assertEqual(
            self.addon._stats(["Anime"], {})["decks"],
            [{"name": "Anime", "total": 3, "started": 2, "mature": 1, "recent": 0}],
        )

    def test_a_card_in_a_filtered_deck_counts_for_its_own(self):
        self.col.card("Cram", home="N3", ivl=30)
        self.assertEqual(self.addon._stats(["N3"], {})["decks"][0]["mature"], 1)

    def test_only_listed_decks_are_sent_in_config_order(self):
        self.col.card("Private", fields=("secret",), lapses=9)
        stats = self.addon._stats(["N3", "gone", "Anime"], self.FIELDS)
        self.assertEqual([d["name"] for d in stats["decks"]], ["N3", "Anime"])
        self.assertEqual(stats["words"], [])

    def test_words_are_the_most_forgotten_first(self):
        self.col.card("N3", fields=("a", "ra", "ma"), lapses=2)
        self.col.card("N3", fields=("b", "rb", "mb"), lapses=5)
        self.col.card("N3", fields=("never", "", ""), lapses=0)
        self.assertEqual(
            self.words(),
            [
                {"word": "b", "reading": "rb", "meaning": "mb", "lapses": 5},
                {"word": "a", "reading": "ra", "meaning": "ma", "lapses": 2},
            ],
        )

    def test_words_stop_at_the_limit(self):
        for n in range(self.addon.MAX_WORDS + 3):
            self.col.card("N3", fields=(f"w{n}", "r", "m"), lapses=1)
        self.assertEqual(len(self.words()), self.addon.MAX_WORDS)

    def test_a_word_in_two_decks_is_sent_once(self):
        self.col.card("N3", fields=("猫",), lapses=1)
        self.col.card("Anime", fields=("猫",), lapses=4)
        self.assertEqual([w["lapses"] for w in self.words(["N3", "Anime"])], [4])

    def test_a_forgotten_word_that_matures_moves_to_stuck(self):
        self.col.card("N3", fields=("slips",), ivl=20, lapses=3)
        self.col.card("N3", fields=("holds",), ivl=21, lapses=2)
        self.col.card("N3", fields=("never forgotten",), ivl=99)
        stats = self.addon._stats(["N3"], self.FIELDS)
        self.assertEqual([w["word"] for w in stats["words"]], ["slips"])
        self.assertEqual([w["word"] for w in stats["stuck"]], ["holds"])

    def test_newest_words_are_the_last_started_first(self):
        for word, ago in (("old", 40), ("new", 1), ("middle", 9)):
            self.col.review(self.at(ago), card=self.col.card("N3", fields=(word,)))
            self.col.review(self.at(0), card=self.col._next - 1)  # a later answer changes nothing
        self.col.card("N3", fields=("waiting",), type=0, ivl=0)
        self.assertEqual([w["word"] for w in self.addon._stats(["N3"], self.FIELDS)["newest"]], ["new", "middle", "old"])

    def test_the_pace_counts_cards_started_in_the_last_30_days(self):
        self.col.review(self.at(29), card=self.col.card("N3"))
        self.col.review(self.at(3), card=self.col.card("N3"))
        early = self.col.card("N3")
        self.col.review(self.at(30), card=early)
        self.col.review(self.at(1), card=early)
        self.col.review(self.at(2), card=self.col.card("N3", type=0, ivl=0))  # reset to new
        self.col.review(self.at(2), card=self.col.card("Anime"))
        self.assertEqual(self.addon._stats(["N3"], {})["decks"][0]["recent"], 2)

    def test_kanji_come_in_the_order_started_then_the_rest(self):
        self.col.card("N3", fields=("未知",), type=0, ivl=0)
        self.col.review(self.at(1), card=self.col.card("N3", fields=("食べ物",), ivl=1))
        self.col.review(self.at(5), card=self.col.card("N3", fields=("動物",), ivl=90))
        self.assertEqual(
            self.addon._stats(["N3"], self.FIELDS)["kanji"],
            # 物 is known as well as 動物, the better known of its two words.
            {"chars": "動物食未知", "levels": "44100"},
        )

    def test_kanji_levels_follow_the_interval(self):
        for char, ivl in (("一", 6), ("二", 7), ("三", 20), ("四", 21), ("五", 89), ("六", 90)):
            self.col.review(self.at(1), card=self.col.card("N3", fields=(char,), ivl=ivl))
        self.assertEqual(self.addon._stats(["N3"], self.FIELDS)["kanji"], {"chars": "一二三四五六", "levels": "122334"})

    def test_kanji_and_lists_come_only_from_listed_decks_and_note_types(self):
        self.col.review(self.at(1), card=self.col.card("Private", fields=("秘密",), lapses=3, ivl=50))
        self.col.review(self.at(1), card=self.col.card("N3", notetype="basic", fields=("別",), lapses=3, ivl=50))
        stats = self.addon._stats(["N3"], self.FIELDS)
        self.assertEqual((stats["words"], stats["stuck"], stats["newest"]), ([], [], []))
        self.assertEqual(stats["kanji"], {"chars": "", "levels": ""})

    def test_words_come_only_from_listed_note_types(self):
        self.col.card("N3", notetype="basic", fields=("front", "back"), lapses=4)
        self.assertEqual(self.words(), [])
        self.assertEqual(self.words(fields={}), [])
        self.assertEqual(self.words(fields={"no such type": ["Front"]}), [])

    def test_a_missing_field_is_sent_empty(self):
        self.col.card("N3", notetype="basic", fields=("front", "back"), lapses=4)
        self.assertEqual(
            self.words(fields={"basic": ["Front", "Nope"]}),
            [{"word": "front", "reading": "", "meaning": "", "lapses": 4}],
        )

    def test_fields_are_sent_as_short_plain_text(self):
        self.col.card("N3", fields=("<b>猫</b>[sound:neko.mp3]", "ねこ&nbsp;", "x" * 500), lapses=1)
        word = self.words()[0]
        self.assertEqual((word["word"], word["reading"]), ("猫", "ねこ"))
        self.assertEqual(len(word["meaning"]), self.addon.MAX_TEXT)


class WordTextsTest(AddonTestCase):
    def texts(self, *fields, columns=(0, 1, 1)):
        return self.addon._word_texts("\x1f".join(fields), list(columns))

    def test_reading_and_meaning_can_share_a_field(self):
        back = '\n<div class="reading">かんねん</div>idea<br><br><span class="meta">episode 8<br>198</span><br>梓 練習しよう'
        self.assertEqual(self.texts("観念", back), ("観念", "かんねん", "idea"))
        back = '<div class="reading">(にどね)</div>going back to sleep<br><br>episode 6'
        self.assertEqual(self.texts("二度寝", back), ("二度寝", "にどね", "going back to sleep"))

    def test_a_shared_field_without_a_marked_reading_is_all_meaning(self):
        self.assertEqual(self.texts("ショートコント", "skit<br><br>episode 7"), ("ショートコント", "", "skit"))

    def test_only_the_first_line_of_a_word_is_sent(self):
        front = '<div>特権</div><div style="margin-top:0.6em">若者の<b>特権</b>よ。</div><div class="meta">Episode 19</div>'
        back = '<div class="reading">とっけん</div><div style="margin-top:0.4em">privilege</div>'
        self.assertEqual(self.texts(front, back), ("特権", "とっけん", "privilege"))

    def test_separate_fields_and_missing_ones(self):
        self.assertEqual(self.texts("猫", "ねこ", "cat", columns=(0, 1, 2)), ("猫", "ねこ", "cat"))
        self.assertEqual(self.texts("猫", "ねこ", columns=(0,)), ("猫", "", ""))
        self.assertEqual(self.texts("猫", "cat", columns=(0, None, 1)), ("猫", "", "cat"))


class DayWordsTest(AddonTestCase):
    FIELDS = {"jlpt": ["Expression", "Reading", "Meaning"]}

    def setUp(self):
        super().setUp()
        self.col.deck_ids.update({"N3": 1, "Anime": 2, "Private": 3})
        self.col.notetypes.update({"jlpt": (10, ["Expression", "Reading", "Meaning"]), "basic": (11, ["Front"])})

    def day(self, ago: int) -> str:
        return (self.today - timedelta(days=ago)).isoformat()

    def words(self, decks=("N3", "Anime"), fields=None, days=30):
        return self.addon._day_words(days, list(decks), self.FIELDS if fields is None else fields)

    def add(self, word: str, *answers: tuple[int, int], deck="N3", **kwargs) -> int:
        """A card for `word`, answered (days ago, ease) times over."""
        card = self.col.card(deck, fields=(word, "r", f"m-{word}"), **kwargs)
        for ago, ease in answers:
            self.col.review(self.at(ago), ease=ease, card=card)
        return card

    def test_new_words_belong_to_the_day_first_answered(self):
        self.add("a", (3, 3), (1, 3))
        self.add("waiting", type=0)
        self.assertEqual(self.words(), {self.day(3): {"started": {"count": 1, "words": [{"word": "a", "meaning": "m-a"}]}}})

    def test_lists_the_first_few_new_words_and_counts_them_all(self):
        for n in range(5):
            self.add(f"w{n}", (2, 3))
        started = self.words()[self.day(2)]["started"]
        self.assertEqual(started["count"], 5)
        self.assertEqual([w["word"] for w in started["words"]], ["w0", "w1", "w2"])

    def test_a_word_met_before_in_another_deck_is_not_new(self):
        self.add("猫", (40, 3))  # before the window
        self.add("猫", (2, 3), deck="Anime")
        self.assertEqual(self.words(), {})

    def test_a_day_without_new_words_has_the_most_missed(self):
        self.add("once", (40, 3), (1, 1))
        self.add("twice", (40, 3), (1, 1), (1, 1), (1, 3))
        self.add("fine", (40, 3), (1, 3))
        self.assertEqual(
            self.words(),
            {self.day(1): {"missed": [
                {"word": "twice", "meaning": "m-twice", "times": 2},
                {"word": "once", "meaning": "m-once", "times": 1},
            ]}},
        )

    def test_missed_words_stop_at_the_limit(self):
        for n in range(5):
            self.add(f"w{n}", (40, 3), (1, 1))
        self.assertEqual(len(self.words()[self.day(1)]["missed"]), self.addon.MAX_DAY_WORDS)

    def test_a_day_with_new_words_has_no_missed_ones(self):
        self.add("old", (40, 3), (1, 1))
        self.add("new", (1, 1))
        self.assertEqual(list(self.words()[self.day(1)]), ["started"])

    def test_words_come_only_from_listed_decks_and_note_types(self):
        self.add("secret", (1, 3), deck="Private")
        self.add("secret too", (40, 3), (2, 1), deck="Private")
        self.add("other type", (1, 3), notetype="basic")
        self.assertEqual(self.words(), {})
        self.assertEqual(self.words(decks=(), fields={}), {})
        self.assertEqual(self.words(decks=("Private",), fields={}), {})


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

    def test_sends_the_configured_decks_and_words(self):
        self.col.deck_ids["N3"] = 1
        self.col.notetypes["jlpt"] = (10, ["Expression"])
        self.col.card("N3", fields=("猫",), lapses=1)
        self.config.update(decks=["N3", "Renamed"], words={"jlpt": ["Expression"]})
        self.stubs.requests.post.return_value = Response(200, {"stored": 0})
        self.addon.push(announce=True)
        self.run_background()
        stats = self.stubs.requests.post.call_args.kwargs["json"]["stats"]
        self.assertEqual([d["name"] for d in stats["decks"]], ["N3"])
        self.assertEqual([w["word"] for w in stats["words"]], ["猫"])
        self.stubs.utils.tooltip.assert_called_once_with("Site stats: pushed 0 days; no deck named Renamed")

    def test_sends_each_days_words_with_its_counts(self):
        self.col.deck_ids["N3"] = 1
        self.col.notetypes["jlpt"] = (10, ["Expression"])
        self.col.review(self.at(0), card=self.col.card("N3", fields=("猫",)))
        self.config.update(decks=["N3"], words={"jlpt": ["Expression"]})
        self.stubs.requests.post.return_value = Response(200, {"stored": 1})
        self.addon.push()
        self.run_background()
        self.assertEqual(
            self.stubs.requests.post.call_args.kwargs["json"]["days"],
            [{
                "date": self.today.isoformat(), "reviews": 1, "seconds": 5, "remembered": 100,
                "started": {"count": 1, "words": [{"word": "猫", "meaning": ""}]},
            }],
        )

    def test_sends_no_deck_or_word_unless_configured(self):
        self.col.deck_ids["N3"] = 1
        self.col.card("N3", lapses=1)
        self.stubs.requests.post.return_value = Response(200, {"stored": 0})
        self.addon.push()
        self.run_background()
        stats = self.stubs.requests.post.call_args.kwargs["json"]["stats"]
        self.assertEqual((stats["decks"], stats["words"]), ([], []))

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
