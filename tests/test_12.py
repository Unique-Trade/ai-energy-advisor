from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import unittest
from custom_components.aea_passiv.dynamics import snapshot,changes,enrich,expires,tomorrow_ready,same_day_success
from custom_components.aea_passiv.advisor import MAX_INPUT_BYTES,MAX_FACTS,validate_response
UTC=timezone.utc; NOW=datetime(2026,12,21,12,tzinfo=UTC); ZONE=ZoneInfo('Europe/Copenhagen')
def state(rows,at=NOW):
    return SimpleNamespace(state='ok',last_reported=at,attributes={'hourly_recommendations':rows})
def rows(now=NOW,n=48):
    return [{'start':(now+timedelta(minutes=15*i)).isoformat(),'end':(now+timedelta(minutes=15*(i+1))).isoformat(),'recommendation':'wait','batteries_charged_kwh':0,'batteries_discharged_kwh':0,'estimated_battery_soc_pct':50} for i in range(n)]
def response():
    claim={'text':'Rådgivning','fact_ids':['charge_window_1']}
    return dict(status='ok',headline=claim,narrative=claim,ev_advice=claim,next_24h=[],attention=[],uncertainty=[])
class DynamicTests(unittest.TestCase):
    def test_rolling_horizon_is_not_change(self):
        old=snapshot(state(rows()),NOW)
        t=NOW+timedelta(hours=1); new=snapshot(state(rows(t),t),t)
        self.assertFalse(changes(old,new,t)['material'])
    def test_change_threshold_and_accumulation(self):
        old=snapshot(state(rows()),NOW)
        new=rows();new[5]['recommendation']='charge';new[6]['recommendation']='charge'
        self.assertTrue(changes(old,snapshot(state(new),NOW),NOW)['material'])
        new=rows();new[5]['batteries_charged_kwh']=.2
        self.assertFalse(changes(old,snapshot(state(new),NOW),NOW)['material'])
        new[6]['batteries_charged_kwh']=1.4
        self.assertTrue(changes(old,snapshot(state(new),NOW),NOW)['material'])
    def test_unknown_stale_short_plan(self):
        self.assertEqual(snapshot(state(rows(),NOW-timedelta(minutes=21)),NOW),{})
        self.assertIsNone(changes(snapshot(state(rows(n=3)),NOW),snapshot(state(rows(n=3)),NOW),NOW))
    def test_prior_context_and_fact(self):
        old=snapshot(state(rows()),NOW); new=rows();new[5]['estimated_battery_soc_pct']=60
        previous={'generated_at':(NOW-timedelta(hours=4)).isoformat(),'plan_snapshot':old,'result':{'narrative':{'text':'tidligere tekst'}}}
        a={'facts':[{'id':'original','value':1}]}
        enrich(a,previous,snapshot(state(new),NOW),NOW,MAX_INPUT_BYTES,MAX_FACTS,'material_hsem_change')
        self.assertEqual(a['previous_analysis']['prior_narrative_context_only'],'tidligere tekst');self.assertEqual(a['facts'][-1]['id'],'plan_change');self.assertTrue(a['facts'][-1]['value']['material'])
        previous['generated_at']=(NOW-timedelta(days=3)).isoformat();a={'facts':[]}
        enrich(a,previous,old,NOW,MAX_INPUT_BYTES,MAX_FACTS,'manual');self.assertNotIn('previous_analysis',a)
    def test_expires_and_fact_grounded_times(self):
        start=NOW+timedelta(minutes=30)
        facts=[{'id':'charge_window_1','value':{'start':start.isoformat()}}]
        a=response();validate_response(a,{'charge_window_1'},facts=facts)
        self.assertEqual(expires(a,[{'id':'charge_window_1','value':{'start':start.isoformat()}}],NOW),start.isoformat())
        a['ev_advice']={'text':'Lad kl. 13:30','fact_ids':['charge_window_1']}
        validated=validate_response(a,{'charge_window_1'},facts=facts)
        self.assertEqual(validated['ev_advice']['text'],'Lad kl. 13:30')
        a['ev_advice']={'text':'Lad kl. 16:00','fact_ids':['charge_window_1']}
        diagnostics=[]
        validated=validate_response(a,{'charge_window_1'},diagnostics,facts=facts)
        self.assertIsNone(validated['ev_advice'])
        self.assertEqual(diagnostics[0]['reason'],'time_not_in_cited_facts')
    def test_price_publication_exact_date_and_dst(self):
        from custom_components.aea_passiv.quality import expected_prices
        for now in [NOW.astimezone(ZONE),datetime(2026,3,28,13,tzinfo=ZONE),datetime(2026,10,24,13,tzinfo=ZONE)]:
            times=sorted(expected_prices(now.date()+timedelta(days=1),ZONE))
            datas=[{'start':t.isoformat(),'end':(t+timedelta(minutes=15)).isoformat(),'price':0} for t in times]
            st=SimpleNamespace(state='on',attributes={'prices':datas})
            self.assertTrue(tomorrow_ready(st,now));datas.pop();self.assertFalse(tomorrow_ready(st,now))
    def test_same_day(self):
        self.assertTrue(same_day_success(NOW.isoformat(),NOW.astimezone(ZONE)))
        self.assertFalse(same_day_success((NOW-timedelta(days=1)).isoformat(),NOW.astimezone(ZONE)))
