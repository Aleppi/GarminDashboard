"""Tests for race-day form projection, required race pace, best efforts,
zone distribution and the morning push call.
Run: .venv/bin/python -m unittest discover tests"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import best_efforts  # noqa: E402
import dashboard_data  # noqa: E402
import form_projection as fp  # noqa: E402
import morning_summary  # noqa: E402
import race_pace  # noqa: E402

TODAY = date(2026, 12, 10)


def act(day: date, kind: str = "running", load: float = 60, dur: float = 3600, dist: float = 10000, zones=None):
    a = {"activityId": f"{day}-{kind}-{load}", "startTimeLocal": f"{day.isoformat()} 07:00:00",
         "activityType": {"typeKey": kind}, "activityTrainingLoad": load, "duration": dur, "distance": dist}
    for i, z in enumerate(zones or [], start=1):
        a[f"hrTimeInZone_{i}"] = z
    return a


class FormProjectionTests(unittest.TestCase):
    def test_steady_load_settles_at_seven_times_daily(self):
        c = a = 0.0
        for _ in range(400):
            c = c * fp.CTL_DECAY + fp.CTL_GAIN * 50
            a = a * fp.ATL_DECAY + fp.ATL_GAIN * 50
        self.assertAlmostEqual(c, 350, delta=1)
        self.assertAlmostEqual(a, 350, delta=1)

    def test_session_durations(self):
        self.assertEqual(fp._durations_s("Interval run — 15 min warm-up, 5x3 min @ 5:00, 10 min cool-down"), 40 * 60)
        self.assertEqual(fp._durations_s("Easy walk-run — 10 × (1 min run / 1 min walk)"), 20 * 60)
        self.assertEqual(fp._durations_s("Z2 ride, 2-2.5h"), 2.25 * 3600)
        self.assertEqual(fp._durations_s("Easy day — bike 30–60 min easy"), 45 * 60)
        self.assertEqual(fp._durations_s("Calf work"), 0)

    def test_rest_day_has_no_load(self):
        rates = fp.learn_rates([act(TODAY - timedelta(days=3))], TODAY)
        self.assertEqual(fp.estimate_session_load({"session": "Rest day", "activity_type": "other"}, rates), 0)
        self.assertGreater(fp.estimate_session_load({"session": "Easy run 40 min", "activity_type": "running"}, rates), 0)

    def test_taper_makes_race_morning_fresh(self):
        acts = [act(TODAY - timedelta(days=i), load=100) for i in range(60)]
        race_day = TODAY + timedelta(days=14)
        plan = [{"date": (TODAY + timedelta(days=i)).isoformat(), "session": "Easy run 20 min", "activity_type": "running"}
                for i in range(1, 14)]
        out = fp.build_race_form(700, 700, TODAY, {"name": "R", "date": race_day.isoformat()}, acts, {"sessions": plan})
        m = out["race_morning"]
        self.assertGreater(m["tsb"], 0)
        self.assertLess(m["atl"], m["ctl"])
        self.assertEqual(out["series"][-1]["source"], "race")
        self.assertIn(out["verdict"]["key"], ("fresh", "detrained"))

    def test_no_plan_uses_recent_average(self):
        acts = [act(TODAY - timedelta(days=i), load=70) for i in range(28)]
        out = fp.build_race_form(490, 490, TODAY, {"name": "R", "date": (TODAY + timedelta(days=30)).isoformat()}, acts, None)
        self.assertFalse(out["uses_plan"])
        self.assertIsNone(out["hold"])
        self.assertEqual(out["start_daily_load"], 70)
        self.assertEqual(out["usual_daily_load"], 70)  # history only 28 days long: averaged over those
        # Steady training then a 10-day taper: a little fitness lost, fresh on race morning.
        self.assertGreater(out["race_morning"]["tsb"], 0)
        self.assertTrue(380 < out["race_morning"]["ctl"] < 490)
        self.assertEqual(out["series"][-2]["source"], "taper")

    def test_short_plan_ramps_back_and_offers_hold_line(self):
        acts = [act(TODAY - timedelta(days=i), load=80) for i in range(90)]
        plan = [{"date": (TODAY + timedelta(days=i)).isoformat(), "session": "Easy walk-run 20 min",
                 "activity_type": "running"} for i in range(1, 21)]
        out = fp.build_race_form(560, 560, TODAY, {"name": "R", "date": (TODAY + timedelta(days=60)).isoformat()},
                                 acts, {"sessions": plan})
        loads = [p["load"] for p in out["series"] if p["source"] in ("ramp", "usual")]
        self.assertEqual(loads, sorted(loads))  # a ramp, no cliff
        self.assertLess(loads[0], 0.3 * out["usual_daily_load"])
        self.assertIsNotNone(out["hold"])
        self.assertLess(out["hold"]["race_morning"]["ctl"], out["race_morning"]["ctl"])

    def test_past_or_today_race_gives_nothing(self):
        self.assertIsNone(fp.build_race_form(500, 500, TODAY, {"date": TODAY.isoformat()}, [], None))


class RacePaceTests(unittest.TestCase):
    def test_cutoff_from_notes(self):
        self.assertEqual(race_pace.cutoff_seconds({"notes": "TMA. 8 h cutoff with intermediate barriers"})[0], 8 * 3600)
        self.assertEqual(race_pace.cutoff_seconds({"notes": "Single-push loop, 60 h cutoff, 14 aid stations"})[0], 60 * 3600)
        self.assertEqual(race_pace.cutoff_seconds({"notes": "Cut-off of 5:30 at the finish"})[0], 5 * 3600 + 30 * 60)
        self.assertEqual(race_pace.cutoff_seconds({"cutoff": "8:00:00", "notes": "10 h cutoff"}), (8 * 3600, "cutoff"))
        self.assertEqual(race_pace.cutoff_seconds({"notes": "nice views"}), (None, None))

    def test_road_run_target(self):
        rp = race_pace.required_pace({"sport": "running", "distance": "10 km", "goal": "53:00"})
        self.assertEqual(rp["mode"], "run")
        self.assertEqual(rp["target"]["s_per_km"], 318)
        self.assertIsNone(rp["cutoff"])

    def test_bike_speed(self):
        rp = race_pace.required_pace({"sport": "cycling", "distance": "120 km", "cutoff": "6 h"})
        self.assertEqual(rp["mode"], "bike")
        self.assertEqual(rp["cutoff"]["kmh"], 20.0)

    def test_trail_gap_is_faster_than_ground_pace_with_climb(self):
        rp = race_pace.required_pace({"sport": "trail running", "distance": "37 km", "elevation": "2,000 m D+",
                                      "notes": "8 h cutoff"})
        self.assertEqual(rp["mode"], "trail")
        self.assertEqual(rp["basis"], "assumed")
        self.assertLess(rp["cutoff"]["gap_s_per_km"], rp["cutoff"]["s_per_km"])
        self.assertGreater(rp["flat_equivalent_km"], 37)

    def test_hilly_run_counts_as_trail(self):
        rp = race_pace.required_pace({"sport": "running", "distance": "20 km", "elevation": "800 m", "cutoff": "4h"})
        self.assertEqual(rp["mode"], "trail")

    def test_profile_flat_equivalent(self):
        flat = [[i * 100, 100.0] for i in range(101)]
        km, basis = race_pace.flat_equivalent_km(10, {"profile": flat}, 0, 0)
        self.assertEqual(basis, "profile")
        self.assertAlmostEqual(km, 10, places=3)
        climb = [[i * 100, 100.0 + i * 10] for i in range(101)]  # 10% all the way up
        km2, _ = race_pace.flat_equivalent_km(10, {"profile": climb}, 1000, 0)
        self.assertGreater(km2, 15)

    def test_nothing_without_distance_or_times(self):
        self.assertIsNone(race_pace.required_pace({"sport": "running", "goal": "Finish"}))
        self.assertIsNone(race_pace.required_pace({"sport": "running", "distance": "10 km", "goal": "Finish"}))
        self.assertIsNone(race_pace.required_pace({"kind": "goal", "distance": "10 km", "cutoff": "2h"}))

    def test_parse_helpers(self):
        self.assertEqual(race_pace.parse_km("~106 km"), 106)
        self.assertAlmostEqual(race_pace.parse_km("Half marathon"), 21.0975)
        self.assertEqual(race_pace.parse_climb("±11,600 m"), (11600, 11600))
        self.assertEqual(race_pace.parse_duration_text("8h30"), 8 * 3600 + 1800)


class BestEffortsTests(unittest.TestCase):
    def test_best_means(self):
        vals = [100.0] * 100 + [300.0] * 10 + [100.0] * 100
        best = best_efforts.best_means(vals, [5, 10, 20, 500])
        self.assertEqual(best[5], 300)
        self.assertEqual(best[10], 300)
        self.assertEqual(best[20], 200)
        self.assertNotIn(500, best)

    def test_metric_for(self):
        self.assertEqual(best_efforts.metric_for("virtual_ride"), "bike_power")
        self.assertEqual(best_efforts.metric_for("trail_running"), "run_gap")
        self.assertEqual(best_efforts.metric_for("treadmill_running"), "run_speed")
        self.assertIsNone(best_efforts.metric_for("strength_training"))

    def test_store_and_curves(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["EFFORTS_DB"] = os.path.join(tmp, "e.db")
            try:
                old = {"activityId": 1, "startTimeLocal": (TODAY - timedelta(days=200)).isoformat() + " 08:00:00",
                       "activityType": {"typeKey": "road_biking"}, "activityName": "Old"}
                new = {"activityId": 2, "startTimeLocal": (TODAY - timedelta(days=5)).isoformat() + " 08:00:00",
                       "activityType": {"typeKey": "virtual_ride"}, "activityName": "New"}
                best_efforts.save("u", old, {"bike_power": {60: 400.0, 300: 300.0}}, "used")
                best_efforts.save("u", new, {"bike_power": {60: 350.0, 300: 310.0}}, "used")
                c = best_efforts.curves("u", TODAY)["bike"]
                i60, i300 = c["durations"].index(60), c["durations"].index(300)
                self.assertEqual(c["windows"]["90d"][i60]["value"], 350)
                self.assertEqual(c["windows"]["365d"][i60]["value"], 400)
                self.assertEqual(c["windows"]["365d"][i300]["activity_id"], "2")
                self.assertTrue(c["windows"]["90d"][i300]["indoor"])
                self.assertEqual(best_efforts.processed_ids("u"), {"1", "2"})
            finally:
                del os.environ["EFFORTS_DB"]


class ZoneDistributionTests(unittest.TestCase):
    def test_weekly_buckets_and_verdict(self):
        today = TODAY.isoformat()
        acts = [act(TODAY - timedelta(days=d), zones=[1800, 1800, 300, 300, 0]) for d in range(0, 35, 3)]
        acts.append(act(TODAY, kind="strength_training", zones=[0, 0, 0, 3600, 0]))  # ignored
        zd = dashboard_data.build_zone_distribution(acts, today)
        self.assertEqual(len(zd["weeks"]), dashboard_data.ZONE_WEEKS)
        self.assertTrue(zd["weeks"][-1]["current"])
        self.assertEqual(zd["recent"]["low_pct"], 86)
        self.assertEqual(zd["verdict"]["key"], "polarised")

    def test_no_zone_data(self):
        self.assertIsNone(dashboard_data.build_zone_distribution([act(TODAY)], TODAY.isoformat()))


class MorningTests(unittest.TestCase):
    def test_recommendation(self):
        self.assertEqual(morning_summary.recommendation(80, "Balanced", 5, 85)[0], "Go as planned")
        self.assertEqual(morning_summary.recommendation(45, "Balanced", 5, 85)[0].split(":")[0], "Keep it easy")
        self.assertEqual(morning_summary.recommendation(80, "Poor", 5, 85)[0], "Rest or very easy today")
        call, why = morning_summary.recommendation(70, "Unbalanced", 40, 45)
        self.assertTrue(call.startswith("Keep it easy"))
        self.assertIn("HRV unbalanced", why)

    def test_validate(self):
        self.assertIsNone(morning_summary.validate("https://ntfy.sh", "trainstate-abcdefgh", "07:00"))
        self.assertIsNotNone(morning_summary.validate("http://ntfy.sh", "trainstate-abcdefgh", "07:00"))
        self.assertIsNotNone(morning_summary.validate("https://ntfy.sh", "a b", "07:00"))
        self.assertIsNotNone(morning_summary.validate("https://ntfy.sh", "trainstate-abcdefgh", "7am"))

    def test_due(self):
        from datetime import datetime
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["NOTIFY_DB"] = os.path.join(tmp, "n.db")
            try:
                morning_summary.save_settings("u", True, "https://ntfy.sh", "trainstate-abcdefgh", "07:00")
                self.assertEqual(morning_summary.due_usernames(datetime(2026, 12, 10, 6, 50)), [])
                self.assertEqual(morning_summary.due_usernames(datetime(2026, 12, 10, 7, 5)), ["u"])
                self.assertEqual(morning_summary.due_usernames(datetime(2026, 12, 10, 11, 0)), [])
                morning_summary._mark("u", "2026-12-10", None)
                self.assertEqual(morning_summary.due_usernames(datetime(2026, 12, 10, 7, 30)), [])
            finally:
                del os.environ["NOTIFY_DB"]


if __name__ == "__main__":
    unittest.main()


class RaceResultTests(unittest.TestCase):
    def test_fill_results_prefers_multisport_and_keeps_manual_times(self):
        import race_days
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["RACE_DAYS_DB"] = os.path.join(tmp, "r.db")
            try:
                race_days.mark_race_day("u", "2026-08-15", "Tri")
                race_days.mark_race_day("u", "2026-09-01", "Run", result_time="3:59:59")
                race_days.mark_race_day("u", "2027-01-01", "Future")
                acts = [
                    {"startTimeLocal": "2026-08-15 06:00:00", "activityType": {"typeKey": "walking"}, "distance": 300000, "duration": 99},
                    {"startTimeLocal": "2026-08-15 07:00:00", "activityType": {"typeKey": "multi_sport"}, "distance": 226000,
                     "duration": 40000, "elapsedDuration": 40577},
                    {"startTimeLocal": "2026-09-01 09:00:00", "activityType": {"typeKey": "running"}, "distance": 42000, "duration": 15000},
                ]
                self.assertEqual(race_days.fill_results("u", acts, "2026-12-10"), 1)
                by = {r["date"]: r["result_time"] for r in race_days.get_race_days("u")}
                self.assertEqual(by, {"2026-08-15": "11:16:17", "2026-09-01": "3:59:59", "2027-01-01": None})
            finally:
                del os.environ["RACE_DAYS_DB"]
