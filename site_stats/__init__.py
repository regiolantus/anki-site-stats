"""Pushes daily Anki review counts to a web endpoint (POST /api/anki by default).

Pushes after every AnkiWeb sync, on closing the profile if cards were answered
since the last push, and from Tools > Push reviews to site. Configure the
endpoint and token in Tools > Add-ons > Config (see config.md).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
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
    """Reviews per Anki day for the last `days` days, today included.

    Anki days start at the rollover hour (default 4am local), so they are
    counted back from the scheduler's next day cutoff rather than midnight.
    """
    cutoff_ms = mw.col.sched.day_cutoff * 1000
    since_ms = cutoff_ms - days * DAY_MS
    # ease 0 marks manual reschedules, not reviews. revlog.time is in ms.
    rows = mw.col.db.all(
        """
        SELECT (? - 1 - id) / ?, count(), sum(time)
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
                }
                for ago, count, time_ms in rows
            ),
            key=lambda d: d["date"],
        ),
    }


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

    payload = _payload(max(1, min(int(config.get("days") or 400), 800)))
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
            tooltip(f"Site stats: pushed {stored} days")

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
