"""Morning push: one short notification a day with readiness, HRV, sleep,
today's planned session(s) and a call on whether to train as planned.

Delivered through ntfy (https://ntfy.sh): the Pi POSTs to a topic and the
ntfy phone app shows it. Opt-in per account from the dashboard footer
("Morning push"), which stores the topic and send time here. Anyone who
knows a topic name on the public ntfy.sh server can read it, so topics are
long random strings; a self-hosted ntfy server works too.

Run by trainstate-morning.timer every 10 minutes:

    .venv/bin/python morning_summary.py            # send to everyone due now
    .venv/bin/python morning_summary.py --user aleppi --force   # send now, print it
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("trainstate.morning")

DEFAULT_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
DEFAULT_TIME = "07:00"
SEND_WINDOW_H = 3   # a Pi that was off at send time still sends up to 3 h late, not at noon
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
TIMEOUT_S = 15


# ------------------------------------------------------------------ store --

def db_path() -> str:
    return str(Path(os.getenv("NOTIFY_DB", "./data/notify.db")).expanduser())


def _connect() -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS morning_push (
            username TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            server TEXT NOT NULL,
            topic TEXT NOT NULL,
            send_time TEXT NOT NULL,
            last_sent_day TEXT,
            last_error TEXT
        )
        """
    )
    return conn


def suggested_topic() -> str:
    return "trainstate-" + secrets.token_urlsafe(12).replace("_", "x").replace("-", "y")


def get_settings(username: str) -> dict:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM morning_push WHERE username = ?", (username,)).fetchone()
    if not row:
        return {"enabled": False, "server": DEFAULT_SERVER, "topic": suggested_topic(), "send_time": DEFAULT_TIME,
                "last_sent_day": None, "last_error": None, "saved": False}
    out = dict(row)
    out.pop("username", None)
    out["enabled"] = bool(out["enabled"])
    out["saved"] = True
    return out


def validate(server: str, topic: str, send_time: str) -> Optional[str]:
    if not re.match(r"^https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._/-]*)?$", server or ""):
        return "server must be an https:// address"
    if not TOPIC_RE.match(topic or ""):
        return "topic must be 8-64 letters, digits, - or _"
    if not TIME_RE.match(send_time or ""):
        return "time must look like 07:00"
    return None


def save_settings(username: str, enabled: bool, server: str, topic: str, send_time: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO morning_push (username, enabled, server, topic, send_time)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET enabled = excluded.enabled, server = excluded.server,
                topic = excluded.topic, send_time = excluded.send_time
            """,
            (username, int(bool(enabled)), server.rstrip("/"), topic, send_time),
        )
        conn.commit()


def _mark(username: str, day: Optional[str], error: Optional[str]) -> None:
    with _connect() as conn:
        if day:
            conn.execute("UPDATE morning_push SET last_sent_day = ?, last_error = NULL WHERE username = ?", (day, username))
        else:
            conn.execute("UPDATE morning_push SET last_error = ? WHERE username = ?", (error, username))
        conn.commit()


def due_usernames(now: datetime) -> list[str]:
    today = now.date().isoformat()
    out = []
    with _connect() as conn:
        rows = conn.execute("SELECT username, send_time, last_sent_day FROM morning_push WHERE enabled = 1").fetchall()
    for r in rows:
        if r["last_sent_day"] == today:
            continue
        h, m = (int(x) for x in r["send_time"].split(":"))
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if at <= now < at + timedelta(hours=SEND_WINDOW_H):
            out.append(r["username"])
    return out


# ---------------------------------------------------------------- content --

def recommendation(readiness: Optional[int], hrv_status: Optional[str], recovery_h: Optional[float],
                   sleep_score: Optional[int]) -> tuple[str, str]:
    """(short call, why). Deliberately conservative: any one clear red flag
    makes the day easy."""
    reasons = []
    level = 2  # 2 = as planned, 1 = keep it easy, 0 = rest / very easy
    hrv = (hrv_status or "").lower()
    if readiness is not None:
        if readiness < 25:
            level = min(level, 0)
            reasons.append(f"readiness {readiness}")
        elif readiness < 50:
            level = min(level, 1)
            reasons.append(f"readiness {readiness}")
    if hrv in ("low", "poor"):
        level = min(level, 0 if hrv == "poor" else 1)
        reasons.append(f"HRV {hrv}")
    elif hrv == "unbalanced":
        level = min(level, 1)
        reasons.append("HRV unbalanced")
    if recovery_h is not None and recovery_h >= 36:
        level = min(level, 1)
        reasons.append(f"{round(recovery_h)} h recovery left")
    if sleep_score is not None and sleep_score < 50:
        level = min(level, 1)
        reasons.append(f"sleep score {sleep_score}")
    call = ("Rest or very easy today", "Keep it easy: swap anything hard for easy", "Go as planned")[level]
    return call, ", ".join(reasons)


def today_sessions(username: str, today: str) -> list[str]:
    import race_plan

    plan = race_plan.get_plan(username)
    return [s.get("session") or "" for s in (plan or {}).get("sessions") or [] if s.get("date") == today]


def next_race(username: str, today: str) -> Optional[str]:
    import race_days

    ahead = [r for r in race_days.get_race_days(username) if r.get("kind") == "race" and r["date"] >= today]
    if not ahead:
        return None
    r = ahead[0]
    days = (date.fromisoformat(r["date"]) - date.fromisoformat(today)).days
    when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
    return f"{r.get('name') or 'Race'} {when}"


def build_message(username: str, client) -> tuple[str, str, str]:
    """(title, body, ntfy tags)."""
    import dashboard_data as dd
    from garmin_client import safe_call

    today = date.today().isoformat()
    entries = safe_call(client.get_training_readiness, today, default=[]) or []
    if isinstance(entries, dict):
        entries = [entries]
    hero = dd.build_hero(entries)
    latest = sorted(entries, key=lambda e: e.get("timestampLocal") or "")[-1] if entries else None
    hrv = dd.build_hrv(client, today) or {}
    sleep = dd.build_last_sleep(client) or {}
    rhr = dd.build_resting_hr(client, today) or {}
    battery = dd.build_body_battery(client, today) or {}
    rec_min = dd.recovery_remaining_minutes(latest)

    readiness = hero.get("readiness_now")
    call, why = recommendation(readiness, hrv.get("status"), rec_min / 60 if rec_min else None, sleep.get("score"))

    lines = []
    vit = []
    if readiness is not None:
        vit.append(f"Readiness {readiness}" + (f" ({hero.get('readiness_label')})" if hero.get("readiness_label") else ""))
    if hrv.get("last_night") is not None:
        vit.append(f"HRV {hrv['last_night']} ms" + (f", {hrv['status'].lower()}" if hrv.get("status") else ""))
    if vit:
        lines.append(" · ".join(vit))
    vit = []
    if sleep.get("duration"):
        m = re.match(r"^(\d+):(\d{2})(?::\d{2})?$", sleep["duration"])
        vit.append(f"Sleep {int(m.group(1))}h{m.group(2)}" if m else f"Sleep {sleep['duration']}")
        vit[-1] += ((f", score {sleep['score']}" if sleep.get("score") is not None else ""))
    if rhr.get("fresh") is not None:
        vit.append(f"RHR {rhr['fresh']}")
    if battery.get("current") is not None:
        vit.append(f"Body Battery {battery['current']}")
    if vit:
        lines.append(" · ".join(vit))
    if rec_min and rec_min > 60:
        lines.append(f"Recovery: {round(rec_min / 60)} h left")

    sessions = [s for s in today_sessions(username, today) if s]
    lines.append("")
    if sessions:
        lines.append("Today: " + "; ".join(sessions))
    else:
        lines.append("Nothing planned today.")
    lines.append(call + (f" ({why})." if why else "."))
    race = next_race(username, today)
    if race:
        lines.append(race + ".")

    tag = {"Go as planned": "green_circle", "Rest or very easy today": "red_circle"}.get(call, "yellow_circle")
    title = "Morning check" + (f": readiness {readiness}" if readiness is not None else "")
    return title, "\n".join(lines).strip(), tag


def send(server: str, topic: str, title: str, body: str, tags: str = "", click: Optional[str] = None) -> None:
    """JSON publishing (POST to the server root), so the title can carry
    non-Latin-1 text, which HTTP headers can't."""
    payload = {"topic": topic, "title": title, "message": body, "tags": [t for t in tags.split(",") if t]}
    if click:
        payload["click"] = click
    req = urllib.request.Request(
        server.rstrip("/"), data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"ntfy answered {resp.status}")


def send_for(username: str, *, mark: bool = True, test: bool = False) -> tuple[str, str]:
    import garmin_client

    settings = get_settings(username)
    if not settings["saved"]:
        raise ValueError("morning push isn't set up for this account")
    client = garmin_client.get_client(username)
    title, body, tags = build_message(username, client)
    if test:
        title = "[Test] " + title
    send(settings["server"], settings["topic"], title, body, tags, click=os.getenv("DASHBOARD_URL") or None)
    if mark:
        _mark(username, date.today().isoformat(), None)
    return title, body


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--user", action="append", help="account id (repeatable); default: everyone due now")
    parser.add_argument("--force", action="store_true", help="send now even if not due / already sent")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    names = args.user if (args.user and args.force) else due_usernames(datetime.now())
    if args.user and not args.force:
        names = [n for n in names if n in args.user]
    for username in names:
        try:
            title, body = send_for(username)
            logger.info("morning: sent to %s", username)
            if args.force:
                print(title + "\n" + body)
        except Exception as exc:  # noqa: BLE001 - one account's failure mustn't stop the rest
            logger.warning("morning: %s failed: %s", username, exc)
            _mark(username, None, str(exc)[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
