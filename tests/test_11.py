"""AEA 1.1 regression fixtures; no real API, hardware or production filesystem."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import json
import unittest
from zoneinfo import ZoneInfo
from custom_components.aea_passiv.solar_history import read_history
from custom_components.aea_passiv.budget import UsageLedger, BudgetError
from custom_components.aea_passiv.advisor import schema_for_input, validate_response, safe_response_error

ZONE=ZoneInfo("Europe/Copenhagen")
UTC=timezone.utc
NOW=datetime(2026,12,20,12,tzinfo=ZONE)
START=datetime(2026,12,20,0,tzinfo=ZONE).astimezone(UTC)
HALF=timedelta(minutes=30)
def forecast(start, capture, kw):
    return {"schema":1,"kind":"solcast_forecast","captured_at":capture.isoformat(),"last_api_poll":capture.isoformat(),
            "target_date":start.astimezone(ZONE).date().isoformat(),"interval_minutes":30,
            "slots":[{"start":(start+i*HALF).isoformat(),"kw":kw} for i in range(48)]}
def sample(start,i, drop=0):
    return {"schema":1,"kind":"pv_measurement","captured_at":(start+i*HALF+timedelta(seconds=1)).isoformat(),
            "master_dc_total_kwh":100+i*.2-drop,"slave_dc_total_kwh":150+i*.1}
class ArchiveTests(unittest.TestCase):
    def run_fixture(self,records, now=NOW):
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/"archive.yaml"
            f.write_text("\n".join("- "+json.dumps(r) for r in records)+"\n- {")
            original=f.read_bytes()
            result=read_history(now,ZONE,f)
            self.assertEqual(f.read_bytes(),original)
            return result
    def test_comparison_previous_day_and_cutoff(self):
        y=START-timedelta(days=1)
        rows=[forecast(y,y-timedelta(hours=3),1),forecast(START,START-timedelta(hours=3),1),
              forecast(START,START+timedelta(hours=1),3)]
        rows += [sample(y,i) for i in range(0,72)]
        # 48 hours? 48 previous-day slots + 23 complete current-day bins before noon.
        data=self.run_fixture(rows)["days"]
        self.assertEqual(data["2026-12-19"]["comparison"]["forecast_kwh"],24)
        self.assertAlmostEqual(data["2026-12-19"]["comparison"]["actual_dc_kwh"],14.4)
        self.assertEqual(data["2026-12-20"]["forecast"]["total_kwh"],24)
        self.assertAlmostEqual(data["2026-12-20"]["comparison"]["forecast_kwh"],11.5)
        self.assertAlmostEqual(data["2026-12-20"]["comparison"]["actual_dc_kwh"],6.9)
        self.assertAlmostEqual(data["2026-12-20"]["comparison"]["deviation_pct"],-40)
    def test_missing_and_later_forecast_never_backfilled(self):
        bad=forecast(START,START-timedelta(hours=3),1);bad["slots"].pop()
        r=self.run_fixture([bad,forecast(START,START+HALF,9)])["days"]["2026-12-20"]
        self.assertIsNone(r["forecast"]);self.assertNotIn("comparison",r)
    def test_gaps_explicit_and_reset_rejected(self):
        data=self.run_fixture([sample(START,i) for i in (0,1,3)])["days"]["2026-12-20"]["production"]
        self.assertFalse(data["complete"]);self.assertIsNone(data["slots"][1]["kw"])
        self.assertIsNone(self.run_fixture([sample(START,0),sample(START,1,drop=100)])["days"]["2026-12-20"]["production"])
    def test_missing_file(self):
        result=read_history(NOW,ZONE,Path("/nonexistent/archive"))
        self.assertTrue(all(v["forecast"] is None for v in result["days"].values()))
    def test_dst_spring_and_fall(self):
        for day,hours in [(datetime(2026,3,29,tzinfo=ZONE),23),(datetime(2026,10,25,tzinfo=ZONE),25)]:
            start=day.astimezone(UTC)
            r=forecast(start,start-timedelta(hours=3),1)
            r["slots"]=[{"start":(start+i*HALF).isoformat(),"kw":1} for i in range(hours*2)]
            days=self.run_fixture([r], day+timedelta(hours=12))["days"]
            self.assertEqual(days[day.date().isoformat()]["forecast"]["total_kwh"],hours)
class SafetyTests(unittest.TestCase):
    def test_failures_do_not_consume_success_budget_and_manual_cooldown(self):
        ledger=UsageLedger()
        for i in range(4):
            t=NOW+timedelta(minutes=i*15)
            rid,_=ledger.reserve("gpt-6-luna",1000,t,5,manual=True)
            ledger.settle(rid,"gpt-6-luna",{"input_tokens":100,"output_tokens":10},t)
        self.assertEqual(ledger.snapshot(t,5)["successful_analyses_today"],0)
        restored=UsageLedger(ledger.as_dict())
        with self.assertRaisesRegex(BudgetError,"minimum_interval"): restored.check_schedule(t+timedelta(minutes=14),manual=True)
        with self.assertRaisesRegex(BudgetError,"minimum_interval"): restored.check_schedule(t+timedelta(minutes=15))
        for i in range(4,7):
            t=NOW+timedelta(minutes=i*15)
            rid,_=restored.reserve("gpt-6-luna",1000,t,5,manual=True)
            restored.settle(rid,"gpt-6-luna",{"input_tokens":100,"output_tokens":10},t)
            restored.mark_success(t)
        with self.assertRaisesRegex(BudgetError,"daily_call_limit"): restored.check_schedule(t+timedelta(minutes=15),manual=True)
        self.assertGreater(restored.snapshot(t,5)["spent_usd"],0)
    def test_legacy_rejected_attempt_after_last_success_not_counted(self):
        calls=[(NOW+timedelta(hours=i)).isoformat() for i in range(3)]
        ledger=UsageLedger({"calls":calls,"test_calls":[],"spent_by_month":{"2026-12":.415}})
        ledger.migrate_success_history({"generated_at":(NOW+timedelta(seconds=30)).isoformat()})
        self.assertEqual(ledger.snapshot(NOW,5)["successful_analyses_today"],1)
        self.assertEqual(ledger.snapshot(NOW,5)["calls_today"],3)
        self.assertEqual(UsageLedger(ledger.as_dict()).snapshot(NOW,5)["spent_usd"],.415)
    def test_hard_attempt_cap_and_budget_reservations(self):
        ledger=UsageLedger()
        for i in range(8):
            t=NOW+timedelta(minutes=i*15)
            rid,_=ledger.reserve("gpt-6-luna",100,t,5,manual=True)
            ledger.fail(rid,uncertain=True)
        restored=UsageLedger(ledger.as_dict())
        with self.assertRaisesRegex(BudgetError,"daily_attempt_limit"): restored.check_schedule(t+timedelta(minutes=15),manual=True)
        self.assertGreater(restored.snapshot(t,5)["reserved_usd"],0)
        with self.assertRaisesRegex(BudgetError,"monthly_budget_exhausted"):
            UsageLedger({"spent_by_month":{"2026-12":4.9999}}).reserve("gpt-6.2-sol",2000,NOW,5,manual=True)
    def test_schema_and_validation(self):
        schema=schema_for_input({"facts":[{"id":"a"},{"id":"b"}]})
        self.assertEqual(schema["$defs"]["headline"]["properties"]["fact_ids"]["items"]["enum"],["a","b"])
        claim={"text":"Godkendt","fact_ids":["a"]}
        result={"status":"ok","headline":claim,"narrative":claim.copy(),"ev_advice":claim,"next_24h":[],"attention":[],"uncertainty":[]}
        validate_response(result,{"a","b"})
        for refs in ([],["falsk"],["a"]*7):
            result["narrative"]["fact_ids"]=refs
            with self.assertRaisesRegex(ValueError,"ungrounded narrative"): validate_response(result,{"a","b"})
        self.assertEqual(safe_response_error(ValueError("ungrounded narrative")),"response_ungrounded_narrative")
