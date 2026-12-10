"""Power and pace curves: the best average output each activity held for a
set of durations (5 s ... 4 h), so the dashboard can draw "best you've
done for X minutes" over any window.

  - bike: average power (W) for rides with a power meter, indoor and out;
  - run: average speed for runs: grade-adjusted (Minetti, as in Aerobic
    Efficiency) outdoors, belt/footpod speed on a treadmill.

Computed from the same 1 Hz activity streams the aerobic sync downloads
(aerobic_sync.process_activity hands its stream over, so new activities
cost nothing extra); activities the aerobic cache saw before this existed
are fetched once by sync_user's backfill. Only each duration's best value is
kept per activity.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

import aerobic_metrics as am

logger = logging.getLogger("trainstate.efforts")

VERSION = 1
BIKE_DURATIONS = (5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 5400, 7200, 10800, 14400)
RUN_DURATIONS = (60, 120, 300, 600, 1200, 1800, 3600, 5400, 7200, 10800, 14400)
BACKFILL_DAYS = int(os.getenv("EFFORTS_BACKFILL_DAYS", "365"))
MAX_POWER_W = 2000.0         # anything above is a power-meter spike
MAX_RUN_SPEED_MPS = 7.0      # 2:23/km: anything faster is a GPS jump
REQUEST_PAUSE_S = float(os.getenv("AEROBIC_REQUEST_PAUSE_S", "1.0"))
WINDOWS = (("90d", 90), ("365d", 365))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS efforts (
    username TEXT NOT NULL, activity_id TEXT NOT NULL, day TEXT NOT NULL, metric TEXT NOT NULL,
    duration_s INTEGER NOT NULL, value REAL NOT NULL, name TEXT, type_key TEXT,
    PRIMARY KEY (username, activity_id, metric, duration_s)
);
CREATE INDEX IF NOT EXISTS efforts_by_metric ON efforts (username, metric, day);
CREATE TABLE IF NOT EXISTS efforts_processed (
    username TEXT NOT NULL, activity_id TEXT NOT NULL, day TEXT, status TEXT NOT NULL,
    version INTEGER NOT NULL, processed_at REAL,
    PRIMARY KEY (username, activity_id)
);
CREATE TABLE IF NOT EXISTS efforts_state (
    username TEXT PRIMARY KEY, backfilled INTEGER NOT NULL DEFAULT 0, last_sync REAL
);
"""


def db_path() -> str:
    return str(Path(os.getenv("EFFORTS_DB", "./data/best_efforts.db")).expanduser())


_schema_ready: set[str] = set()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Commit on success and always close: the sync timer and a manual run
    can overlap, and a connection left open for the garbage collector can
    keep the other process waiting on the lock."""
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        if path not in _schema_ready:
            conn.executescript(_SCHEMA)
            _schema_ready.add(path)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- compute --

def metric_for(type_key: str) -> Optional[str]:
    t = (type_key or "").lower()
    if t in am.CYCLING_OUTDOOR_TYPES or t in am.CYCLING_INDOOR_TYPES:
        return "bike_power"
    if t in am.RUN_OUTDOOR_TYPES:
        return "run_gap"
    if t in am.RUN_INDOOR_TYPES:
        return "run_speed"
    return None


def best_means(values: list[float], durations: Iterable[int]) -> dict[int, float]:
    """Highest mean over any `d` consecutive 1 Hz samples, per duration."""
    n = len(values)
    prefix = [0.0] * (n + 1)
    for i, v in enumerate(values):
        prefix[i + 1] = prefix[i] + v
    out = {}
    for d in durations:
        if d > n:
            break
        best = max(prefix[i + d] - prefix[i] for i in range(n - d + 1))
        out[d] = best / d
    return out


def signal(grid: am.Grid, metric: str) -> Optional[list[float]]:
    """Per-second output: W for bikes, m/s for runs. Missing samples count
    as 0 (coasting, a dropout), the way power curves usually treat them."""
    if metric == "bike_power":
        if not am.has_power_stream(grid):
            return None
        return [min(p, MAX_POWER_W) if p is not None else 0.0 for p in grid.power]
    if metric == "run_speed":
        return [min(s, MAX_RUN_SPEED_MPS) if s is not None else 0.0 for s in grid.speed]
    if metric == "run_gap":
        if not any(s for s in grid.speed):
            return None
        gap = am.output_signal(grid, "run_outdoor")  # m/min, grade-adjusted
        return [min(g / 60, MAX_RUN_SPEED_MPS) if g is not None else 0.0 for g in gap]
    return None


def compute(details: dict, type_key: str) -> dict[str, dict[int, float]]:
    metric = metric_for(type_key)
    if not metric:
        return {}
    grid = am.resample_1hz(am.samples_from_garmin_details(details))
    values = signal(grid, metric) if len(grid) else None
    if not values:
        return {}
    durations = BIKE_DURATIONS if metric == "bike_power" else RUN_DURATIONS
    best = {d: v for d, v in best_means(values, durations).items() if v > 0}
    return {metric: best} if best else {}


# ------------------------------------------------------------------ store --

def processed_ids(username: str) -> set[str]:
    with _connect() as conn:
        return {r["activity_id"] for r in conn.execute(
            "SELECT activity_id FROM efforts_processed WHERE username = ? AND version >= ?", (username, VERSION))}


def save(username: str, activity: dict, efforts: dict[str, dict[int, float]], status: str) -> None:
    aid = str(activity.get("activityId"))
    day = (activity.get("startTimeLocal") or "")[:10]
    type_key = (activity.get("activityType") or {}).get("typeKey", "")
    with _connect() as conn:
        conn.execute("DELETE FROM efforts WHERE username = ? AND activity_id = ?", (username, aid))
        conn.executemany(
            "INSERT INTO efforts (username, activity_id, day, metric, duration_s, value, name, type_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(username, aid, day, metric, d, round(v, 3), activity.get("activityName") or "", type_key)
             for metric, best in efforts.items() for d, v in best.items()])
        conn.execute(
            "INSERT OR REPLACE INTO efforts_processed (username, activity_id, day, status, version, processed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (username, aid, day, status, VERSION, time.time()))
        conn.commit()


def process_details(username: str, activity: dict, details: Optional[dict]) -> str:
    """Called with a stream that was already downloaded (aerobic sync)."""
    try:
        efforts = compute(details or {}, (activity.get("activityType") or {}).get("typeKey", ""))
    except Exception as exc:  # noqa: BLE001 - one odd stream mustn't stop a sync
        logger.warning("efforts: %s activity %s failed: %s", username, activity.get("activityId"), exc)
        return "failed"
    save(username, activity, efforts, "used" if efforts else "empty")
    return "used" if efforts else "empty"


def wants(activity: dict) -> bool:
    """Worth a stream download: runs, and rides that recorded power."""
    metric = metric_for((activity.get("activityType") or {}).get("typeKey", ""))
    if metric == "bike_power":
        return bool(activity.get("avgPower"))
    return metric is not None


def _backfilled(username: str) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT backfilled FROM efforts_state WHERE username = ?", (username,)).fetchone()
    return bool(row and row["backfilled"])


def _mark_synced(username: str, backfilled: bool) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO efforts_state (username, backfilled, last_sync) VALUES (?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET backfilled = MAX(backfilled, excluded.backfilled), "
            "last_sync = excluded.last_sync", (username, int(backfilled), time.time()))
        conn.commit()


def sync_user(username: str, client, activities: list[dict], details_max_chart: int) -> dict:
    """Fill in every run/ride in `activities` (plus, the first time, the
    last BACKFILL_DAYS) that has no efforts yet."""
    counts = {"used": 0, "empty": 0, "failed": 0, "cached": 0}
    backfill = not _backfilled(username)
    if backfill:
        start = (date.today() - timedelta(days=BACKFILL_DAYS)).isoformat()
        listed = client.get_activities_by_date(start, date.today().isoformat()) or []
        seen = {str(a.get("activityId")) for a in activities}
        activities = list(activities) + [a for a in listed if str(a.get("activityId")) not in seen]
    done = processed_ids(username)
    for activity in sorted(activities, key=lambda a: a.get("startTimeGMT") or "", reverse=True):
        aid = str(activity.get("activityId"))
        if aid in done:
            counts["cached"] += 1
            continue
        if not wants(activity):
            try:
                save(username, activity, {}, "skipped")
            except sqlite3.OperationalError:
                pass  # recorded next run
            continue
        details = client.get_activity_details(aid, maxchart=details_max_chart)
        if not details:
            counts["failed"] += 1
            continue  # retried next run
        try:
            counts[process_details(username, activity, details)] += 1
        except sqlite3.OperationalError as exc:  # e.g. locked by an overlapping run: retried next time
            logger.warning("efforts: %s activity %s not saved: %s", username, aid, exc)
            counts["failed"] += 1
        time.sleep(REQUEST_PAUSE_S)
    _mark_synced(username, backfill or _backfilled(username))
    return counts


# ------------------------------------------------------------------- read --

def curves(username: str, today: Optional[date] = None) -> dict:
    """{metric: {"durations": [...], "windows": {"90d": [point|None, ...],
    "365d": [...]}}}, each point the best effort at that duration in the
    window: {value, activity_id, day, name}."""
    today = today or date.today()
    since = (today - timedelta(days=max(d for _, d in WINDOWS))).isoformat()
    with _connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT activity_id, day, metric, duration_s, value, name, type_key FROM efforts "
            "WHERE username = ? AND day >= ?", (username, since))]
    out: dict[str, Any] = {}
    groups = {"bike": ("bike_power",), "run": ("run_gap", "run_speed")}
    for group, metrics in groups.items():
        durations = list(BIKE_DURATIONS if group == "bike" else RUN_DURATIONS)
        g_rows = [r for r in rows if r["metric"] in metrics]
        if not g_rows:
            continue
        windows = {}
        for label, days in WINDOWS:
            cut = (today - timedelta(days=days)).isoformat()
            best: dict[int, dict] = {}
            for r in g_rows:
                if r["day"] < cut:
                    continue
                cur = best.get(r["duration_s"])
                if cur is None or r["value"] > cur["value"]:
                    best[r["duration_s"]] = r
            windows[label] = [
                {"value": best[d]["value"], "activity_id": best[d]["activity_id"], "day": best[d]["day"],
                 "name": best[d]["name"], "indoor": best[d]["metric"] == "run_speed"
                 or (best[d]["type_key"] or "") in am.CYCLING_INDOOR_TYPES} if d in best else None
                for d in durations]
        out[group] = {"durations": durations, "windows": windows,
                      "activities": len({r["activity_id"] for r in g_rows})}
    return out
