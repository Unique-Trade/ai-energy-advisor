"""Private, read-only decision support; no service calls or external I/O."""
from datetime import timedelta, timezone
import json
import re
from .quality import aware, number, expected_prices
UTC=timezone.utc

def snapshot(state, now):
    """Use only the already-published HSEM plan, keyed by UTC slot start."""
    if state is None or state.state in ('unknown','unavailable'):
        return {}
    reported=aware(getattr(state,'last_reported',None)) or aware(getattr(state,'last_updated',None))
    if reported is None or not -60 <= (now-reported).total_seconds() <= 1200: return {}
    rows=state.attributes.get('hourly_recommendations')
    if not isinstance(rows,(list,tuple)):
        return {}
    result={}
    for r in rows[:200]:
        if not isinstance(r,dict): continue
        a,b=aware(r.get('start')),aware(r.get('end'))
        ch,dis,soc=(number(r.get(k)) for k in ('batteries_charged_kwh','batteries_discharged_kwh','estimated_battery_soc_pct'))
        action=r.get('recommendation')
        if a is None or b is None or b<=a or a<now or a>=now+timedelta(hours=24) or action in (None,'time_passed') or not isinstance(action,str):
            continue
        if None in (ch,dis,soc) or min(ch,dis,soc)<0 or soc>100: continue
        result[a.astimezone(UTC).isoformat()]=[b.astimezone(UTC).isoformat(),action[:60],ch,dis,soc]
    return result

def changes(previous,current,now):
    """Same future UTC intervals only; don't confuse a rolling horizon with changes."""
    if not isinstance(previous,dict) or not isinstance(current,dict): return None
    n=0; changed_minutes=0.; energy=0.; charge=0.; discharge=0.; soc=0.; coverage=0.
    for key in sorted(previous.keys() & current.keys()):
        a=aware(key); x,y=previous[key],current[key]
        if a is None or a<now or a>=now+timedelta(hours=12): continue
        if not isinstance(x,list) or not isinstance(y,list) or len(x)!=5 or len(y)!=5 or x[0]!=y[0]: continue
        b=aware(x[0])
        if b is None or b<=a: continue
        vals=[number(z) for z in x[2:]+y[2:]]
        if None in vals: continue
        minutes=(b-a).total_seconds()/60; coverage+=minutes;n+=1
        if x[1]!=y[1]: changed_minutes+=minutes
        dc,dd=vals[3]-vals[0],vals[4]-vals[1]
        charge+=dc;discharge+=dd;energy+=abs(dc)+abs(dd);soc=max(soc,abs(vals[5]-vals[2]))
    if coverage<120: return None
    return {'compared_hours':round(coverage/60,2),'changed_action_minutes':round(changed_minutes,1),
            'charge_delta_kwh':round(charge,3),'discharge_delta_kwh':round(discharge,3),
            'absolute_energy_change_kwh':round(energy,3),'max_soc_difference_pp':round(soc,2),
            'material':changed_minutes>=30 or energy>=1.5 or soc>=5}

def enrich(analysis, previous, current, now, max_bytes, max_facts, reason):
    """Bound previous narrative as context ONLY and add a computed comparison fact."""
    analysis['analysis_reason']=reason
    if not isinstance(previous,dict): return
    stamp=aware(previous.get('generated_at'))
    if stamp is None or stamp>now or now-stamp>timedelta(hours=48): return
    narrative=previous.get('result',{}).get('narrative',{}).get('text')
    context={'generated_at':stamp.isoformat(),'prior_narrative_context_only': ' '.join(narrative.split())[:600] if isinstance(narrative,str) else None}
    delta=changes(previous.get('plan_snapshot'),current,now)
    if delta and len(analysis['facts'])<max_facts:
        analysis['facts'].append({'id':'plan_change','kind':'plan_comparison','label':'Ændring i samme fremtidige HSEM-intervaller siden seneste analyse','value':delta})
    analysis['previous_analysis']=context
    size=lambda:len(json.dumps(analysis,ensure_ascii=False,separators=(',',':')).encode())
    if size()>max_bytes: analysis.pop('previous_analysis',None)
    if size()>max_bytes and delta and analysis['facts'][-1].get('id')=='plan_change': analysis['facts'].pop()
    if size()>max_bytes: analysis.pop('analysis_reason',None)

def expires(result, facts, now):
    """Never present a timed claim as current past its referenced future window start.
    Generic text gets a maximum of 4h; intervals themselves remain local UI data."""
    deadlines=[now+timedelta(hours=4)]
    values={f['id']:f.get('value') for f in facts}
    claims=[result[k] for k in ('headline','narrative','ev_advice')]
    claims += [c for k in ('next_24h','attention','uncertainty') for c in result[k]]
    for claim in claims:
        for ref in claim['fact_ids']:
            v=values.get(ref)
            if isinstance(v,dict) and ref.startswith(('charge_window_','ev_window_','open_spot_low')):
                a,b=aware(v.get('start')),aware(v.get('end'))
                if a and a>=now: deadlines.append(a)
                elif b and b>now: deadlines.append(b)
                elif a and a<now: deadlines.append(now)
    return min(deadlines).isoformat()

def same_day_success(stamp, now):
    t=aware(stamp)
    return t is not None and t.astimezone(now.tzinfo).date()==now.date()

def tomorrow_ready(state, now):
    if state is None or state.state != 'on': return False
    rows=state.attributes.get('prices')
    if not isinstance(rows,(list,tuple)): return False
    expected=expected_prices(now.date()+timedelta(days=1),now.tzinfo)
    actual=set()
    for row in rows:
        if not isinstance(row,dict): return False
        a,b=aware(row.get('start')),aware(row.get('end'))
        if a is None or b is None or b-a!=timedelta(minutes=15) or number(row.get('price')) is None or a in actual: return False
        actual.add(a.astimezone(UTC))
    return expected <= actual

def validate_timeless(result):
    """Clock-specific advice belongs to the local UI, not AI prose."""
    for k in ('headline','narrative','ev_advice','next_24h','attention','uncertainty'):
        items=result[k] if isinstance(result[k],list) else [result[k]]
        for claim in items:
            if re.search(r"\b(?:kl\.?\s*\d{1,2}|(?:[01]?\d|2[0-3])[:.][0-5]\d)\b",claim['text'],re.I):
                raise ValueError(f"invalid {k} text")
    return result
