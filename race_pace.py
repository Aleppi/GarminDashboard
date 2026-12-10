"""The slowest average a race allows: the pace (or speed) needed to finish
inside its cutoff, plus the pace a target finish time asks for.

How it's expressed depends on the race:
  - bike races: average speed in km/h;
  - road runs: pace per km;
  - trail runs: grade-adjusted pace (GAP) per km, i.e. the flat-ground pace
    that is the same effort. Uses the same Minetti energy-cost curve as the
    dashboard's Aerobic Efficiency (aerobic_metrics.minetti_run_cost). With
    a course attached the cost is summed over its elevation profile;
    without one the stated climb is assumed to come at an average 10%
    grade up and down;
  - swims: pace per 100 m; anything else: km/h.

All of it is total elapsed time, so aid-station stops are inside the
figure, and intermediate time barriers aren't known here.
"""

from __future__ import annotations

import re
from typing import Optional

CUTOFF_TEXT_RE = (
    # "8 h cutoff", "60h cut-off", "8.5 hours cutoff", "8 h 30 cutoff"
    re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:h|hrs?|hours?)\s*(?:(\d{1,2})\s*(?:m|min)?\s*)?(?:overall\s+)?cut-?\s?off", re.I),
    # "cutoff 8 h", "cut-off of 8:30", "cutoff time 60 hours", "time limit 8 h"
    re.compile(r"(?:cut-?\s?off|time\s+limit)(?:\s+(?:time|of|is|at))*[\s:]*(\d+(?::\d{2}){1,2}|\d+(?:[.,]\d+)?\s*(?:h|hrs?|hours?))", re.I),
)
ASSUMED_TRAIL_GRADE = 0.16  # fitted to Garmin GAP on real hilly trail runs (Dec 2026); 0.10 underestimated
TRAIL_GAIN_PER_KM = 15  # a "running" race with more climb per km than this is paced as a trail race


def parse_duration_text(text: Optional[str], *, prefer_hours: bool = True) -> Optional[int]:
    """"8 h", "8h30", "8:30" (h:mm), "8:30:00", "60 hours", "1.5h" -> seconds."""
    t = (text or "").strip().lower().replace(",", ".")
    if not t:
        return None
    m = re.search(r"(\d{1,3}):(\d{2}):(\d{2})", t)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m = re.search(r"(\d{1,3}):(\d{2})", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return a * 3600 + b * 60 if prefer_hours else a * 60 + b
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hrs?|hours?)\s*(?:(\d{1,2})\s*(?:m|min|mins|minutes)?)?\b", t)
    if m:
        return int(round(float(m.group(1)) * 3600 + (int(m.group(2)) * 60 if m.group(2) else 0)))
    m = re.search(r"(\d+)\s*(?:m|min|mins|minutes)\b", t)
    if m:
        return int(m.group(1)) * 60
    return None


def cutoff_seconds(race: dict) -> tuple[Optional[int], Optional[str]]:
    """(seconds, where it came from): the race's own `cutoff` field, else a
    cutoff mentioned in its notes ("8 h cutoff with intermediate barriers")."""
    s = parse_duration_text(race.get("cutoff"))
    if s:
        return s, "cutoff"
    notes = race.get("notes") or ""
    for rx in CUTOFF_TEXT_RE:
        m = rx.search(notes)
        if not m:
            continue
        if rx is CUTOFF_TEXT_RE[0]:
            hours = float(m.group(1).replace(",", "."))
            secs = int(round(hours * 3600 + (int(m.group(2)) * 60 if m.group(2) else 0)))
        else:
            secs = parse_duration_text(m.group(1))
        if secs:
            return secs, "notes"
    return None, None


def target_seconds(race: dict, distance_km: Optional[float]) -> Optional[int]:
    """The target finish time: `target_time`, else a time in `goal` ("Sub
    4:30", "53:00"). A two-part time is h:mm or mm:ss, whichever gives a
    believable pace for the distance."""
    for text in (race.get("target_time"), race.get("goal"), race.get("plan_goal")):
        if not text or not re.search(r"\d{1,3}:\d{2}", text):
            continue
        if re.search(r"\d{1,3}:\d{2}:\d{2}", text):
            return parse_duration_text(text)
        hm = parse_duration_text(text, prefer_hours=True)
        ms = parse_duration_text(text, prefer_hours=False)
        if not distance_km:
            return ms if ms and ms >= 600 else hm
        # 1:30 to 20:00 per km covers everything from a bike race to a mountain ultra.
        plausible = lambda s: 90 <= s / distance_km <= 1200  # noqa: E731
        if plausible(ms) and not plausible(hm):
            return ms
        return hm
    return None


def parse_km(text: Optional[str]) -> Optional[float]:
    t = (text or "").lower().replace(",", "")
    if not t:
        return None
    if "half marathon" in t or "half-marathon" in t:
        return 21.0975
    if "marathon" in t:
        return 42.195
    m = re.search(r"(\d+(?:\.\d+)?)\s*(km|k\b|mi|miles?|m\b)", t)
    if not m:
        m2 = re.search(r"(\d+(?:\.\d+)?)", t)
        return float(m2.group(1)) if m2 else None
    v, unit = float(m.group(1)), m.group(2)
    if unit.startswith("mi"):
        return v * 1.609344
    if unit == "m":
        return v / 1000
    return v


def parse_climb(text: Optional[str]) -> tuple[Optional[float], Optional[float]]:
    """(gain, loss) in metres from "2,000 m D+", "±11,600 m", "1500m up / 1200m down"."""
    t = (text or "").replace(",", "").replace(" ", "").replace(" ", " ")
    if not t:
        return None, None
    nums = [float(n) for n in re.findall(r"(\d+(?:\.\d+)?)\s*m\b", t)] or [float(n) for n in re.findall(r"\d+(?:\.\d+)?", t)]
    if not nums:
        return None, None
    gain = nums[0]
    loss = nums[1] if len(nums) > 1 and ("down" in t.lower() or "d-" in t.lower()) else gain
    return gain, loss


def race_mode(race: dict, distance_km: Optional[float], gain_m: Optional[float]) -> str:
    s = (race.get("sport") or "").lower()
    if any(k in s for k in ("tri", "multi", "duathlon")):
        return "speed"  # a single average across disciplines doesn't mean much; km/h at least adds up
    if any(k in s for k in ("cycl", "bik", "ride", "gravel", "mtb")):
        return "bike"
    if "swim" in s:
        return "swim"
    if "trail" in s or "ultra" in s or "sky" in s or "mountain" in s:
        return "trail"
    if "run" in s:
        if gain_m and distance_km and gain_m / distance_km >= TRAIL_GAIN_PER_KM:
            return "trail"
        return "run"
    return "speed"


def flat_equivalent_km(distance_km: float, course: Optional[dict], gain_m: Optional[float],
                       loss_m: Optional[float]) -> tuple[float, str]:
    """Distance on flat ground that costs the same energy to run, and how it
    was worked out."""
    from aerobic_metrics import RUN_COST_FLAT, minetti_run_cost

    profile = (course or {}).get("profile") or []
    if len(profile) >= 2:
        cost = 0.0
        for (d0, e0), (d1, e1) in zip(profile, profile[1:]):
            run = d1 - d0
            if run <= 0:
                continue
            cost += run * minetti_run_cost((e1 - e0) / run)
        flat_m = cost / RUN_COST_FLAT
        # The profile is down-sampled, which smooths out short steep bits:
        # scale so its total length matches the course.
        span = profile[-1][0] - profile[0][0]
        if span > 0:
            flat_m *= distance_km * 1000 / span
        return flat_m / 1000, "profile"
    gain = gain_m or 0.0
    loss = loss_m if loss_m is not None else gain
    if not gain and not loss:
        return distance_km, "flat"
    grade = ASSUMED_TRAIL_GRADE
    if (gain + loss) / grade > distance_km * 1000:
        grade = (gain + loss) / (distance_km * 1000)
    up_m, down_m = gain / grade, loss / grade
    flat_m = max(0.0, distance_km * 1000 - up_m - down_m)
    cost = up_m * minetti_run_cost(grade) + down_m * minetti_run_cost(-grade) + flat_m * RUN_COST_FLAT
    return cost / RUN_COST_FLAT / 1000, "assumed"


def _pace(seconds: int, distance_km: float, flat_km: float, mode: str) -> dict:
    out: dict = {"seconds": seconds}
    if mode == "bike" or mode == "speed":
        out["kmh"] = round(distance_km / (seconds / 3600), 1)
    elif mode == "swim":
        out["s_per_100m"] = round(seconds / (distance_km * 10))
    else:
        out["s_per_km"] = round(seconds / distance_km)
        if mode == "trail":
            out["gap_s_per_km"] = round(seconds / flat_km)
    return out


def required_pace(race: dict, course: Optional[dict] = None) -> Optional[dict]:
    """None unless the race has a distance and at least a cutoff or a target time."""
    if race.get("kind") == "goal":
        return None
    distance_km = (course or {}).get("distance_m") and course["distance_m"] / 1000 or parse_km(race.get("distance"))
    if not distance_km or distance_km <= 0:
        return None
    gain, loss = parse_climb(race.get("elevation"))
    if course and course.get("gain_m") is not None:
        gain, loss = course.get("gain_m"), course.get("loss_m")
    mode = race_mode(race, distance_km, gain)
    flat_km, basis = (flat_equivalent_km(distance_km, course, gain, loss) if mode == "trail" else (distance_km, "flat"))

    cut, cut_source = cutoff_seconds(race)
    tgt = target_seconds(race, distance_km)
    if not cut and not tgt:
        return None
    return {
        "mode": mode,
        "distance_km": round(distance_km, 2),
        "gain_m": round(gain) if gain else None,
        "flat_equivalent_km": round(flat_km, 1) if mode == "trail" else None,
        "basis": basis if mode == "trail" else None,
        "cutoff": {**_pace(cut, distance_km, flat_km, mode), "source": cut_source} if cut else None,
        "target": _pace(tgt, distance_km, flat_km, mode) if tgt else None,
    }
