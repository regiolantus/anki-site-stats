"""Pushes daily Anki review counts and study stats to a web endpoint (POST /api/anki by default).

Pushes after every AnkiWeb sync, on closing the profile if cards were answered
since the last push, and from Tools > Push reviews to site. Configure the
endpoint and token in Tools > Add-ons > Config (see config.md).
"""

from __future__ import annotations

import html
import re
from datetime import date, timedelta
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

import requests
from aqt import gui_hooks, mw
from aqt.qt import QAction
from aqt.utils import tooltip

DAY_MS = 86_400_000
USER_AGENT = "anki-site-stats/1.0"
API_PATH = "/api/anki"
# seconds to wait for the site; shorter on close, where it holds Anki open.
TIMEOUT = 15
CLOSE_TIMEOUT = 5
# anki calls a card mature once its interval reaches this many days.
MATURE_DAYS = 21
# days of answers the retention covers.
RETENTION_DAYS = 365
# days the pace through a deck is taken from.
PACE_DAYS = 30
# words sent in each list, and the longest text sent for each of their fields.
MAX_WORDS = 10
# words sent for each day.
MAX_DAY_WORDS = 3
MAX_TEXT = 100
# intervals in days that take a started kanji from level 1 to 2, 3 and 4. level 3 is mature.
KANJI_LEVEL_DAYS = (7, MATURE_DAYS, 90)
# most kanji sent; japanese has 2136 in everyday use.
MAX_KANJI = 3000
# tags that end a line on the card.
_BREAK = re.compile(r"<br\b[^>]*>|</?(?:div|p|li|ul|ol|hr)\b[^>]*>", re.I)
# a reading kept in the same field as the meaning, marked as class="reading".
_READING = re.compile(r'<(\w+)\b[^>]*\bclass="(?:[^"]*\s)?reading(?:\s[^"]*)?"[^>]*>(.*?)</\1>', re.I | re.S)
_KANJI = re.compile("[\u3400-\u4dbf\u4e00-\u9fff]")

# answered cards since the last push.
_dirty = False


def _config() -> dict[str, Any]:
    return mw.addonManager.getConfig(__name__) or {}


def _endpoint(value: str) -> str:
    """The configured URL; a bare site URL gets the route's path, since POST to / is 405."""
    value = value.strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.path in ("", "/"):
        return urlunsplit(parts._replace(path=API_PATH))
    return value


def _payload(days: int) -> dict[str, Any]:
    """Reviews per Anki day for the last `days` days, today included, and how many were remembered.

    Anki days start at the rollover hour (default 4am local), so they are
    counted back from the scheduler's next day cutoff rather than midnight.
    """
    cutoff_ms = mw.col.sched.day_cutoff * 1000
    since_ms = cutoff_ms - days * DAY_MS
    # ease 0 marks manual reschedules, not reviews. revlog.time is in ms.
    rows = mw.col.db.all(
        """
        SELECT (? - 1 - id) / ?, count(), sum(time),
               sum(type = 1), sum(type = 1 AND ease > 1), sum(ease > 1)
          FROM revlog
         WHERE id >= ? AND id < ? AND ease > 0
         GROUP BY 1
        """,
        cutoff_ms,
        DAY_MS,
        since_ms,
        cutoff_ms,
    )
    # the current anki day began a day before the cutoff, in local time.
    today = date.fromtimestamp(mw.col.sched.day_cutoff - 86_400)
    return {
        "from": (today - timedelta(days=days - 1)).isoformat(),
        "days": sorted(
            (
                {
                    "date": (today - timedelta(days=ago)).isoformat(),
                    "reviews": count,
                    "seconds": round((time_ms or 0) / 1000),
                    # cards due for review, like the retention in _stats; a day that
                    # had none goes by all its answers, so every day has a number.
                    "remembered": round(100 * passed / due) if due else round(100 * right / count),
                }
                for ago, count, time_ms, due, passed, right in rows
            ),
            key=lambda d: d["date"],
        ),
    }


def _day_words(days: int, deck_names: list[str], word_fields: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
    """Date -> the words to show for that day, for the last `days` days.

    `started` has the words first answered that day; a day without any has `missed`
    instead, the words answered "Again" most. Days with neither are left out. Words come
    only from the decks and note types in the config, as in `_stats`.
    """
    columns = _word_columns(word_fields)
    deck_ids = {i for name in deck_names for i in _deck_ids(name)}
    if not deck_ids or not columns:
        return {}
    cutoff_ms = mw.col.sched.day_cutoff * 1000
    since_ms = cutoff_ms - days * DAY_MS
    today = date.fromtimestamp(mw.col.sched.day_cutoff - 86_400)
    in_config = f"{_IN_DECKS.format(_id_list(deck_ids))} AND n.mid IN ({_id_list(columns)})"

    # every start, not just the window's: a word met earlier in another deck isn't new.
    starts = mw.col.db.all(
        f"""
        SELECT (? - 1 - min(r.first)) / ? AS ago, n.mid, n.flds
          FROM cards c
          JOIN notes n ON n.id = c.nid
          JOIN ({_FIRST_ANSWERS}) r ON r.cid = c.id
         WHERE {in_config} AND c.type != 0 AND r.first < ?
         GROUP BY n.id
         ORDER BY min(r.first)
        """,
        cutoff_ms,
        DAY_MS,
        cutoff_ms,
    )
    started: dict[int, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for ago, mid, flds in starts:
        word, _reading, meaning = _word_texts(flds, columns[mid])
        if not word or word in seen:
            continue
        seen.add(word)
        if ago < days:
            started.setdefault(ago, []).append({"word": word, "meaning": meaning})

    slips = mw.col.db.all(
        f"""
        SELECT (? - 1 - r.id) / ? AS ago, n.mid, n.flds, count() AS times
          FROM revlog r
          JOIN cards c ON c.id = r.cid
          JOIN notes n ON n.id = c.nid
         WHERE {in_config} AND r.ease = 1 AND r.id >= ? AND r.id < ?
         GROUP BY ago, n.id
         ORDER BY times DESC, min(r.id)
        """,
        cutoff_ms,
        DAY_MS,
        since_ms,
        cutoff_ms,
    )
    missed: dict[int, dict[str, dict[str, Any]]] = {}
    for ago, mid, flds, times in slips:
        word, _reading, meaning = _word_texts(flds, columns[mid])
        on_day = missed.setdefault(ago, {})
        if word and ago not in started and len(on_day) < MAX_DAY_WORDS:
            on_day.setdefault(word, {"word": word, "meaning": meaning, "times": times})

    def day(ago: int) -> str:
        return (today - timedelta(days=ago)).isoformat()

    return {
        **{day(ago): {"missed": list(words.values())} for ago, words in missed.items() if words},
        **{day(ago): {"started": {"count": len(words), "words": words[:MAX_DAY_WORDS]}} for ago, words in started.items()},
    }


def _stats(deck_names: list[str], word_fields: dict[str, list[str]]) -> dict[str, Any]:
    """Totals over the whole review log, and progress through the decks named in the config.

    Deck names, words and kanji leave Anki only for the decks in `deck_names`, and words
    only from the note types in `word_fields`; with neither set, only totals are sent.
    """
    db = mw.col.db
    cutoff_ms = mw.col.sched.day_cutoff * 1000
    today = date.fromtimestamp(mw.col.sched.day_cutoff - 86_400)

    def day(ago: int) -> str:
        return (today - timedelta(days=ago)).isoformat()

    # one row per anki day, oldest first.
    days = db.all(
        """
        SELECT (? - 1 - id) / ? AS ago, count(), sum(time)
          FROM revlog
         WHERE id < ? AND ease > 0
         GROUP BY ago
         ORDER BY ago DESC
        """,
        cutoff_ms,
        DAY_MS,
        cutoff_ms,
    )
    busiest = max(days, key=lambda d: d[1], default=None)

    # type 1 is an answer to a card due for review, so learning steps don't count.
    # ease 1 is "Again".
    reviews, passed = db.all(
        """
        SELECT count(), coalesce(sum(ease > 1), 0)
          FROM revlog
         WHERE type = 1 AND ease > 0 AND id >= ? AND id < ?
        """,
        cutoff_ms - RETENTION_DAYS * DAY_MS,
        cutoff_ms,
    )[0]

    decks = []
    deck_ids: set[int] = set()
    for name in deck_names:
        ids = _deck_ids(name)
        if not ids:
            continue
        deck_ids.update(ids)
        # type 0 is a new card.
        total, started, mature = db.all(
            f"""
            SELECT count(),
                   coalesce(sum(type != 0), 0),
                   coalesce(sum(type != 0 AND ivl >= ?), 0)
              FROM cards c
             WHERE {_IN_DECKS.format(_id_list(ids))}
            """,
            MATURE_DAYS,
        )[0]
        # cards first answered lately; one reset to new since doesn't count.
        recent = db.all(
            f"""
            SELECT count()
              FROM cards c JOIN ({_FIRST_ANSWERS}) r ON r.cid = c.id
             WHERE {_IN_DECKS.format(_id_list(ids))}
               AND c.type != 0 AND r.first >= ? AND r.first < ?
            """,
            cutoff_ms - PACE_DAYS * DAY_MS,
            cutoff_ms,
        )[0][0]
        decks.append({"name": name, "total": total, "started": started, "mature": mature, "recent": recent})

    return {
        "reviews": sum(d[1] for d in days),
        "seconds": round(sum(d[2] or 0 for d in days) / 1000),
        "days": len(days),
        "since": day(days[0][0]) if days else None,
        "busiest": {"date": day(busiest[0]), "reviews": busiest[1]} if busiest else None,
        "retention": {"reviews": reviews, "passed": passed},
        "decks": decks,
        **_vocabulary(deck_ids, word_fields),
    }


# a card sitting in a filtered deck still belongs to its home deck, odid.
_IN_DECKS = "(CASE c.odid WHEN 0 THEN c.did ELSE c.odid END) IN ({})"

# when each card was first answered, in ms.
_FIRST_ANSWERS = "SELECT cid, min(id) AS first FROM revlog WHERE ease > 0 GROUP BY cid"


def _word_columns(word_fields: dict[str, list[str]]) -> dict[int, list[int | None]]:
    """Note type id -> where its word, reading and meaning are among the fields."""
    columns: dict[int, list[int | None]] = {}
    for name, fields in word_fields.items():
        notetype = mw.col.models.by_name(name)
        if notetype is None:
            continue
        names = mw.col.models.field_names(notetype)
        columns[notetype["id"]] = [names.index(f) if f in names else None for f in fields[:3]]
    return columns


def _word_texts(flds: str, columns: list[int | None]) -> tuple[str, str, str]:
    """A note's word, reading and meaning as plain text; "" for a field it doesn't have.

    Only the first line of each: cards often carry example sentences or a source below.
    One field may hold both reading and meaning when the reading is marked class="reading".
    """
    values = flds.split("\x1f")
    word_at, reading_at, meaning_at = (columns + [None, None, None])[:3]
    word, reading, meaning = (values[i] if i is not None else "" for i in (word_at, reading_at, meaning_at))
    marked = _READING.search(reading)
    if marked:
        reading = _plain(marked[2]).strip("()（） ")
    else:
        reading = "" if reading_at == meaning_at else _first_line(reading)
    return _first_line(word), reading, _first_line(_READING.sub("", meaning))


def _vocabulary(deck_ids: set[int], word_fields: dict[str, list[str]]) -> dict[str, Any]:
    """What the decks' notes say about the words in them: three short lists, and every kanji.

    A word is mature once all its started cards are, so a forgotten word moves from
    `words` to `stuck` when it finally holds.
    """
    columns = _word_columns(word_fields)
    if not deck_ids or not columns:
        return {"words": [], "stuck": [], "newest": [], "kanji": {"chars": "", "levels": ""}}

    # a note's cards that are no longer new say how well it is known; none, and
    # `known` is null. the first answer is when it was started.
    rows = mw.col.db.all(
        f"""
        SELECT n.mid, n.flds,
               coalesce(sum(CASE WHEN c.type != 0 THEN c.lapses END), 0) AS lapses,
               min(CASE WHEN c.type != 0 THEN c.ivl END) AS known,
               min(CASE WHEN c.type != 0 THEN r.first END) AS first
          FROM cards c
          JOIN notes n ON n.id = c.nid
          LEFT JOIN ({_FIRST_ANSWERS}) r ON r.cid = c.id
         WHERE {_IN_DECKS.format(_id_list(deck_ids))}
           AND n.mid IN ({_id_list(columns)})
         GROUP BY n.id
         ORDER BY n.id
        """
    )
    notes = []
    for mid, flds, lapses, known, first in rows:
        word, reading, meaning = _word_texts(flds, columns[mid])
        if word:
            sent = {"word": word, "reading": reading, "meaning": meaning, "lapses": lapses}
            notes.append((sent, known, first))

    forgotten = sorted((n for n in notes if n[0]["lapses"] > 0), key=lambda n: -n[0]["lapses"])
    # started cards with no answer in the log (it can be trimmed) have no place in time.
    started = sorted((n for n in notes if n[2] is not None), key=lambda n: n[2])
    return {
        "words": _top_words(n[0] for n in forgotten if n[1] < MATURE_DAYS),
        "stuck": _top_words(n[0] for n in forgotten if n[1] >= MATURE_DAYS),
        "newest": _top_words(n[0] for n in reversed(started)),
        "kanji": _kanji(started + [n for n in notes if n[2] is None]),
    }


def _top_words(words: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first MAX_WORDS, each word once: decks can share one."""
    top: dict[str, dict[str, Any]] = {}
    for word in words:
        if len(top) == MAX_WORDS:
            break
        top.setdefault(word["word"], word)
    return list(top.values())


def _kanji(notes: Iterable[tuple[dict[str, Any], int | None, int | None]]) -> dict[str, str]:
    """Every kanji in the notes' words, in their order, with a digit each for how well it is known.

    A kanji is known as well as the best known word it is in: 0 for not started,
    then one more for each of KANJI_LEVEL_DAYS its interval reaches, from 1.
    """
    levels: dict[str, int] = {}
    for word, known, _first in notes:
        level = 0 if known is None else 1 + sum(known >= days for days in KANJI_LEVEL_DAYS)
        for char in _KANJI.findall(word["word"]):
            levels[char] = max(level, levels.get(char, 0))
    kept = list(levels.items())[:MAX_KANJI]
    return {"chars": "".join(c for c, _ in kept), "levels": "".join(str(n) for _, n in kept)}


def _deck_ids(name: str) -> list[int]:
    """The deck's id and its subdecks'; empty when there is no such deck."""
    deck_id = mw.col.decks.id_for_name(name)
    return list(mw.col.decks.deck_and_child_ids(deck_id)) if deck_id else []


def _id_list(ids: Iterable[int]) -> str:
    return ",".join(str(int(i)) for i in ids)


def _plain(field: str) -> str:
    """A field's text without html or sound tags, on one line, cut to MAX_TEXT."""
    text = re.sub(r"<[^>]*>|\[sound:[^\]]*\]", " ", field)
    return " ".join(html.unescape(text).split())[:MAX_TEXT]


def _first_line(field: str) -> str:
    """The first line with any text in it, as `_plain` text."""
    return next((text for text in map(_plain, _BREAK.split(field)) if text), "")


def _send(payload: dict[str, Any], endpoint: str, token: str, timeout: float) -> int:
    res = requests.post(
        endpoint,
        json=payload,
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        timeout=timeout,
    )
    if not res.ok:
        try:
            reason = res.json().get("error", res.reason)
        except ValueError:
            reason = res.reason
        raise RuntimeError(f"{res.status_code} {reason}")
    return int(res.json().get("stored", 0))


def push(*, background: bool = True, announce: bool = False) -> None:
    """Reads the collection now, on the main thread, and sends it."""
    global _dirty
    if mw.col is None:
        return
    config = _config()
    endpoint = _endpoint(str(config.get("endpoint") or ""))
    token = str(config.get("token") or "").strip()
    if not endpoint or not token:
        if announce:
            tooltip("Site stats: set endpoint and token in the add-on config first.")
        return

    deck_names = list(config.get("decks") or [])
    word_fields = dict(config.get("words") or {})
    days = max(1, min(int(config.get("days") or 400), 800))
    payload = _payload(days)
    day_words = _day_words(days, deck_names, word_fields)
    for day in payload["days"]:
        day.update(day_words.get(day["date"], {}))
    payload["stats"] = _stats(deck_names, word_fields)
    # a renamed deck would otherwise drop off the site without a word.
    missing = [name for name in deck_names if not _deck_ids(name)]
    _dirty = False

    if not background:
        try:
            _send(payload, endpoint, token, CLOSE_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - closing; nowhere to report.
            print(f"site_stats: push failed: {err}")
        return

    def done(future) -> None:
        global _dirty
        try:
            stored = future.result()
        except Exception as err:  # noqa: BLE001 - any failure is shown the same way.
            _dirty = True
            tooltip(f"Site stats: push failed ({err})", period=5000)
            return
        if announce:
            note = f"; no deck named {', '.join(missing)}" if missing else ""
            tooltip(f"Site stats: pushed {stored} days{note}")

    mw.taskman.run_in_background(
        lambda: _send(payload, endpoint, token, TIMEOUT), done
    )


def _on_answer(*_args) -> None:
    global _dirty
    _dirty = True


def _on_close() -> None:
    if _dirty:
        push(background=False)


def _add_menu_item() -> None:
    action = QAction("Push reviews to site", mw)
    action.triggered.connect(lambda: push(announce=True))
    mw.form.menuTools.addAction(action)


gui_hooks.reviewer_did_answer_card.append(_on_answer)
gui_hooks.sync_did_finish.append(push)
gui_hooks.profile_will_close.append(_on_close)
_add_menu_item()
