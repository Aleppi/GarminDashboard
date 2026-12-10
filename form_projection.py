"""Project Garmin's chronic/acute load (CTL/ATL) forward to a race day.

Garmin doesn't publish its load model, so this uses one fitted to its own
numbers: each day's acute and chronic load decay exponentially and then
take that day's training load (the sum of `activityTrainingLoad` over the
day's activities):

    ATL[d] = ATL[d-1] * exp(-1/ATL_TAU) + ATL_GAIN * load[d]
    CTL[d] = CTL[d-1] * exp(-1/CTL_TAU) + CTL_GAIN * load[d]

Both gains are set so a steady daily load L settles at 7·L, the scale
Garmin reports in. The time constants were fitted (least squares, Jul-Dec
2026) to 160 days of one athlete's Garmin values and activity loads:
ATL_TAU 4.5 d and CTL_TAU 19.5 d, RMS error about 9% when run freely over
months, and much less when anchored to today's real value as it is here.

Future days take their load from:
  - the stored training plan, while it has sessions: each planned session
    is turned into a load from its stated duration (or distance) and the
    athlete's own recent load per hour for that sport;
  - after the plan ends (or with no plan): a ramp from the plan's final
    level (no plan: the last 4 weeks' average) back to the usual load
    (last 90 days' average) over 3 weeks, then a 10-day taper. A second
    "hold" projection keeps the plan's final level instead, so the panel
    shows a range rather than one confident line.
Race day itself gets no load: the projection is for race morning.
"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from statistics import median
from typing import Any, Optional

ATL_TAU = 4.5
CTL_TAU = 19.5
ATL_DECAY = math.exp(-1 / ATL_TAU)
CTL_DECAY = math.exp(-1 / CTL_TAU)
STEADY_STATE_DAYS = 7  # a steady daily load L settles at 7·L on both lines
ATL_GAIN = STEADY_STATE_DAYS * (1 - ATL_DECAY)
CTL_GAIN = STEADY_STATE_DAYS * (1 - CTL_DECAY)

RATE_HISTORY_DAYS = 90       # load-per-hour per sport is learned from this far back
FILLER_DAYS = 28             # "keep training as you have been" = this window's daily average
MAX_PROJECTION_DAYS = 365
DEFAULT_SESSION_S = 45 * 60
PLAN_LEVEL_DAYS = 14         # the plan's "final level" = its last two weeks' average daily load
RAMP_DAYS = 21               # after the plan: back to your usual load over three weeks
TAPER_DAYS = 10              # ... then taper the last ten days before the race
TAPER_FACTOR = 0.6           # at 60% of that load

# Effort words in a planned session's text, as a multiple of that sport's
# average load per hour (which already mixes easy and hard sessions).
_INTENSITY_WORDS = (
    (("race", "time trial", "ftp", "ramp test", "vo2", "interval", "threshold", "tempo", "hill rep"), 1.3),
    (("recovery", "walk-run", "walk run", "mobility", "stretch", "yoga", "rehab"), 0.6),
    (("easy", "z1", "z2", "zone 2", "aerobic", "base"), 0.85),
)
_REST_WORDS = ("rest day", "day off", "off day", "full rest", "travel day", "no training", "no structured training")

_DURATION_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?)\s*)?(h|hr|hrs|hours?|min|mins|minutes?)\b", re.IGNORECASE)
_KM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?)\s*)?km\b", re.IGNORECASE)
_REPS_GROUP_RE = re.compile(r"(\d+)\s*[x×]\s*\(([^)]*)\)", re.IGNORECASE)
_REPS_RE = re.compile(r"(\d+)\s*[x×]\s*$", re.IGNORECASE)


def _kind_of_activity(activity: dict) -> str:
    t = ((activity.get("activityType") or {}).get("typeKey") or "").lower()
    if "run" in t:
        return "running"
    if any(h in t for h in ("cycl", "bik", "ride")):
        return "cycling"
    if "swim" in t:
        return "swimming"
    if "strength" in t:
        return "strength"
    return "other"


_KIND_ALIASES = {
    "run": "running", "running": "running", "jog": "running",
    "bike": "cycling", "biking": "cycling", "cycling": "cycling", "ride": "cycling",
    "swim": "swimming", "swimming": "swimming",
    "strength": "strength", "gym": "strength", "strength_training": "strength",
}


def _kind_of_session(entry: dict) -> str:
    raw = (entry.get("activity_type") or "running").strip().lower()
    return _KIND_ALIASES.get(raw, "other")


def _durations_s(text: str) -> float:
    """Total time a planned session's text adds up to: "15 min warm-up,
    5x3 min ..., 10 min cool-down" -> 15+15+10 min; "10 × (1 min run / 1 min
    walk)" -> 20 min; "2-2.5h" -> 2.25 h. 0 when it names no time."""
    t = (text or "").replace("–", "-").replace("—", " ")
    total = 0.0

    def one(m: re.Match) -> float:
        lo = float(m.group(1))
        hi = float(m.group(2)) if m.group(2) else lo
        mid = (lo + hi) / 2
        return mid * 3600 if m.group(3).lower().startswith("h") else mid * 60

    for g in _REPS_GROUP_RE.finditer(t):
        reps = int(g.group(1))
        total += reps * sum(one(m) for m in _DURATION_RE.finditer(g.group(2)))
    t = _REPS_GROUP_RE.sub(" ", t)
    for m in _DURATION_RE.finditer(t):
        rep = _REPS_RE.search(t[: m.start()])
        total += one(m) * (int(rep.group(1)) if rep else 1)
    return total


def _distance_m(text: str) -> Optional[float]:
    t = (text or "").replace("–", "-")
    for m in _KM_RE.finditer(t):
        if _REPS_RE.search(t[: m.start()]):
            continue
        lo = float(m.group(1))
        hi = float(m.group(2)) if m.group(2) else lo
        return (lo + hi) / 2 * 1000
    return None


def _intensity(text: str) -> float:
    t = (text or "").lower()
    for words, factor in _INTENSITY_WORDS:
        if any(w in t for w in words):
            return factor
    return 1.0


def _activity_day(a: dict) -> Optional[str]:
    s = a.get("startTimeLocal") or ""
    return s[:10] if len(s) >= 10 else None


def learn_rates(activities: list[dict], today: date) -> dict:
    """Per sport, from the athlete's own recent history: load per hour,
    typical session length and average speed — what a planned session's
    text gets converted with."""
    since = (today - timedelta(days=RATE_HISTORY_DAYS)).isoformat()
    by_kind: dict[str, list[dict]] = {}
    for a in activities:
        day = _activity_day(a)
        load, dur = a.get("activityTrainingLoad"), a.get("duration")
        if not day or day < since or not isinstance(load, (int, float)) or not isinstance(dur, (int, float)) or dur <= 0:
            continue
        by_kind.setdefault(_kind_of_activity(a), []).append(a)

    rates: dict[str, dict] = {}
    all_load = sum(a["activityTrainingLoad"] for rows in by_kind.values() for a in rows)
    all_hours = sum(a["duration"] for rows in by_kind.values() for a in rows) / 3600
    overall = all_load / all_hours if all_hours else 60.0
    for kind, rows in by_kind.items():
        hours = sum(a["duration"] for a in rows) / 3600
        dist = sum(a.get("distance") or 0 for a in rows)
        rates[kind] = {
            "load_per_hour": sum(a["activityTrainingLoad"] for a in rows) / hours if hours else overall,
            "median_s": median(a["duration"] for a in rows),
            "speed_mps": dist / (hours * 3600) if dist and hours else None,
            "n": len(rows),
        }
    rates["_overall"] = {"load_per_hour": overall, "median_s": DEFAULT_SESSION_S, "speed_mps": None, "n": 0}
    return rates


def estimate_session_load(entry: dict, rates: dict) -> float:
    text = entry.get("session") or ""
    low = text.lower()
    if any(w in low for w in _REST_WORDS) or low.strip().startswith("rest"):
        return 0.0
    kind = _kind_of_session(entry)
    r = rates.get(kind) or rates["_overall"]
    seconds = _durations_s(text)
    if not seconds:
        dist = _distance_m(text)
        if dist and r.get("speed_mps"):
            seconds = dist / r["speed_mps"]
    if not seconds:
        seconds = r.get("median_s") or DEFAULT_SESSION_S
    load = r["load_per_hour"] * seconds / 3600 * _intensity(text)
    if "optional" in low or low.startswith("rest or"):
        load *= 0.5  # done about half the time
    return load


def daily_loads(activities: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for a in activities:
        day, load = _activity_day(a), a.get("activityTrainingLoad")
        if day and isinstance(load, (int, float)):
            out[day] = out.get(day, 0.0) + load
    return out


def _avg_daily(loads: dict[str, float], start: date, end: date) -> float:
    days = (end - start).days + 1
    return sum(v for d, v in loads.items() if start.isoformat() <= d <= end.isoformat()) / days if days > 0 else 0.0


def project(
    ctl: float,
    atl: float,
    today: date,
    race_day: date,
    activities: list[dict],
    plan_sessions: Optional[list[dict]] = None,
    scenario: str = "build",
) -> dict:
    """Day-by-day CTL/ATL/TSB from tomorrow to race morning. `ctl`/`atl`
    are Garmin's values for today (which already include today's
    activities).

    Planned days use the plan. Days after the plan ends (or every day,
    with no plan) depend on `scenario`:
      - "build": from the plan's final level (no plan: the last 4 weeks'
        average) back up to your usual load (last 90 days' average) over
        RAMP_DAYS, then a TAPER_DAYS taper at TAPER_FACTOR of that load;
      - "hold": stay at the plan's final level, no taper."""
    rates = learn_rates(activities, today)
    loads = daily_loads(activities)
    recent = _avg_daily(loads, today - timedelta(days=FILLER_DAYS - 1), today)
    first_day = min((date.fromisoformat(d) for d in loads), default=today)
    usual = _avg_daily(loads, max(first_day, today - timedelta(days=RATE_HISTORY_DAYS - 1)), today)

    planned: dict[str, list[dict]] = {}
    for s in plan_sessions or []:
        d = s.get("date")
        if isinstance(d, str) and d > today.isoformat():
            planned.setdefault(d, []).append(s)
    plan_until = max(planned) if planned else None

    def plan_load(ds: str) -> float:
        return sum(estimate_session_load(s, rates) for s in planned.get(ds, []))

    if plan_until:
        end = date.fromisoformat(plan_until)
        span = [end - timedelta(days=k) for k in range(PLAN_LEVEL_DAYS) if end - timedelta(days=k) > today]
        start_level = sum(plan_load(d.isoformat()) for d in span) / len(span) if span else recent
        gap_start = end + timedelta(days=1)
    else:
        start_level = recent
        gap_start = today + timedelta(days=1)

    series = []
    c, a = float(ctl), float(atl)
    days = min((race_day - today).days, MAX_PROJECTION_DAYS)
    for i in range(1, days + 1):
        d = today + timedelta(days=i)
        ds = d.isoformat()
        to_race = (race_day - d).days
        if d >= race_day:
            load, source = 0.0, "race"
        elif plan_until and ds <= plan_until:
            load, source = plan_load(ds), "plan"
        elif scenario == "hold":
            load, source = start_level, "hold"
        else:
            k = (d - gap_start).days + 1
            frac = min(1.0, k / RAMP_DAYS)
            load = start_level + (usual - start_level) * frac
            source = "ramp" if frac < 1 else "usual"
            if to_race <= TAPER_DAYS:
                load *= TAPER_FACTOR
                source = "taper"
        c = c * CTL_DECAY + CTL_GAIN * load
        a = a * ATL_DECAY + ATL_GAIN * load
        series.append({"date": ds, "ctl": round(c), "atl": round(a), "tsb": round(c - a),
                       "load": round(load), "source": source})

    return {
        "series": series,
        "plan_until": min(plan_until, (race_day - timedelta(days=1)).isoformat()) if plan_until else None,
        "start_daily_load": round(start_level),
        "usual_daily_load": round(usual),
        "uses_plan": bool(plan_until),
        "after_plan": any(p["source"] not in ("plan", "race") for p in series),
    }


def form_verdict(ctl: Optional[float], atl: Optional[float]) -> Optional[dict]:
    """Read race-morning form as the acute:chronic ratio — the same ratio
    Garmin and the Training Load panel already show as ACWR."""
    if not ctl or atl is None:
        return None
    ratio = atl / ctl
    if ratio < 0.7:
        key, text = "detrained", "Very fresh: so rested that fitness is starting to slip"
    elif ratio <= 0.95:
        key, text = "fresh", "Fresh: race-ready"
    elif ratio <= 1.15:
        key, text = "neutral", "Neutral: not much fresher than in training"
    else:
        key, text = "fatigued", "Carrying fatigue into the race"
    return {"key": key, "text": text, "acwr": round(ratio, 2)}


def build_race_form(
    ctl: Optional[float],
    atl: Optional[float],
    today: date,
    race: Optional[dict],
    activities: list[dict],
    plan: Optional[dict],
) -> Optional[dict]:
    """The dashboard's "Race-day form" block for the next race (not goals,
    not a race today)."""
    if not race or ctl is None or atl is None:
        return None
    try:
        race_day = date.fromisoformat(race["date"])
    except (KeyError, ValueError):
        return None
    if race_day <= today:
        return None
    sessions = (plan or {}).get("sessions") or []
    proj = project(ctl, atl, today, race_day, activities, sessions)
    if not proj["series"]:
        return None
    morning = proj["series"][-1]
    # Second line: only when there's a plan that stops before the race,
    # i.e. what happens if you just keep doing what the plan ends with.
    hold = None
    if proj["uses_plan"] and proj["after_plan"]:
        h = project(ctl, atl, today, race_day, activities, sessions, scenario="hold")
        hm = h["series"][-1]
        hold = {"series": [{k: p[k] for k in ("date", "ctl", "atl", "tsb")} for p in h["series"]],
                "race_morning": {k: hm[k] for k in ("ctl", "atl", "tsb")},
                "verdict": form_verdict(hm["ctl"], hm["atl"])}
    return {
        "race_name": race.get("name") or "Next race",
        "race_date": race["date"],
        "date_approx": bool(race.get("date_approx")),
        "days_to_go": (race_day - today).days,
        "today": {"ctl": round(ctl), "atl": round(atl), "tsb": round(ctl - atl)},
        "race_morning": {k: morning[k] for k in ("ctl", "atl", "tsb")},
        "verdict": form_verdict(morning["ctl"], morning["atl"]),
        "hold": hold,
        **proj,
    }
