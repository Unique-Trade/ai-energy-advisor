"""Bounded local read of the existing append-only energy archive; no hardware calls."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, time, timezone
import json
import math
import os
from pathlib import Path
import stat

ARCHIVE = Path("/media/ha-energiarkiv.yaml")
MAX_BYTES = 12 * 1024 * 1024
MAX_LINE = 128 * 1024
HALF = timedelta(minutes=30)
UTC = timezone.utc


def stamp(value):
    try:
        d = datetime.fromisoformat(value)
        return d.astimezone(UTC) if d.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def number(value):
    try:
        return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None
    except (OverflowError, ValueError):
        return None


def read_history(now, zone, path=ARCHIVE):
    """Fixed local path in production; only yesterday/today, no raw file exposed."""
    now = now.astimezone(UTC)
    today = now.astimezone(zone).date()
    days = {}
    endpoints = {}
    for day in (today - timedelta(days=1), today):
        start = datetime.combine(day, time.min, zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
        endpoints[day.isoformat()] = (start, end)
        days[day.isoformat()] = {"forecast": None, "production": None}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("not regular file")
            offset = max(0, info.st_size - MAX_BYTES)
            f.seek(offset)
            blob = f.read(MAX_BYTES)
    except OSError:
        return {"status": "Arkivfil ikke tilgængelig lokalt", "days": days}
    lines = blob.split(b"\n")
    if offset:
        lines = lines[1:]
    # Last line may be partially written. Invalid lines simply remain absent.
    samples = {}
    for line in lines:
        if len(line) > MAX_LINE or not line.startswith(b"- {"):
            continue
        try:
            r = json.loads(line[2:])
        except (ValueError, UnicodeError):
            continue
        if not isinstance(r, dict) or r.get("schema") != 1:
            continue
        captured = stamp(r.get("captured_at"))
        if captured is None or captured > now:
            continue
        if r.get("kind") == "pv_measurement":
            vals = tuple(number(r.get(k)) for k in ("master_dc_total_kwh", "slave_dc_total_kwh"))
            if None in vals:
                continue
            # Map the automation's half-hour capture to the nearest boundary, only
            # if within 90 s. No interpolation or filling missing bins.
            slot = datetime.fromtimestamp(round(captured.timestamp()/1800)*1800, UTC)
            if abs((captured-slot).total_seconds()) > 90 or slot > now:
                continue
            if slot not in samples or abs(captured-slot) < abs(samples[slot][0]-slot):
                samples[slot] = (captured, vals)
        elif r.get("kind") == "solcast_forecast":
            k = r.get("target_date")
            if not isinstance(k,str) or k not in days or r.get("interval_minutes") != 30 or not isinstance(r.get("slots"), list):
                continue
            start, end = endpoints[k]
            poll = stamp(r.get("last_api_poll"))
            if not poll or poll > captured or captured >= start:
                continue
            slots = {}
            invalid = False
            for row in r["slots"]:
                if not isinstance(row, dict):
                    invalid = True
                    break
                t, v = stamp(row.get("start")), number(row.get("kw"))
                if t is None or v is None or t in slots or t < start or t >= end or (t-start) % HALF:
                    invalid = True
                    break
                slots[t] = v
            if invalid or len(slots) != (end-start)//HALF:
                continue
            old = days[k]["forecast"]
            if old and stamp(old["captured_at"]) >= captured:
                continue
            days[k]["forecast"] = {"captured_at": captured.isoformat(), "last_api_poll": poll.isoformat(),
                "target_date": k, "interval_minutes": 30, "total_kwh": round(sum(slots.values())/2, 6),
                "slots": [{"start": t.isoformat(), "kw": slots[t]} for t in sorted(slots)]}
    for k, (start, end) in endpoints.items():
        limit = min(now, end)
        available = sorted(t for t in samples if start <= t <= limit)
        if not available or available[0] != start or available[-1] == start:
            continue
        cutoff = available[-1]
        # Yesterday must have the closing midnight to qualify as a daily total.
        if k != today.isoformat() and cutoff != end:
            continue
        ordered = [samples[t][1] for t in available]
        if any(any(y < x for x,y in zip(a,b)) for a,b in zip(ordered, ordered[1:])):
            continue
        rows = []
        t = start
        while t < cutoff:
            a,b = samples.get(t), samples.get(t+HALF)
            kw = round(2*sum(y-x for x,y in zip(a[1],b[1])),6) if a and b else None
            rows.append({"start":t.isoformat(),"end":(t+HALF).isoformat(),"kw":kw})
            t += HALF
        total = round(sum(y-x for x,y in zip(ordered[0],ordered[-1])),6)
        production = {"total_kwh":total,"cutoff":cutoff.isoformat(),"complete":all(r["kw"] is not None for r in rows),
                      "slots":rows, "boundary_tolerance_seconds":90}
        days[k]["production"] = production
        f = days[k]["forecast"]
        if f:
            expected = round(sum(r["kw"]/2 for r in f["slots"] if stamp(r["start"]) < cutoff), 6)
            days[k]["comparison"] = {"date":k,"cutoff":cutoff.isoformat(),"forecast_kwh":expected,
                "actual_dc_kwh":total,"deviation_pct":round((total-expected)/expected*100,2) if expected>0 else None,
                "forecast_captured_at":f["captured_at"]}
    return {"status":"Lokalt energiarkiv · afgrænset læsning" if any(v["forecast"] or v["production"] for v in days.values())
                     else "Ingen verificerede arkivdata i læsevinduet", "days":days}


class SolarHistory:
    """One shared executor/cache for the service and the advisor."""
    def __init__(self, hass, zone):
        self.hass, self.zone = hass, zone
        self.lock = asyncio.Lock()
        self.cached = None
        self.at = None

    async def get(self, now):
        async with self.lock:
            if self.at is None or now.astimezone(self.zone).date()!=self.at.astimezone(self.zone).date() or now-self.at>=timedelta(minutes=5):
                self.cached = await self.hass.async_add_executor_job(read_history, now, self.zone)
                self.at = now
            return self.cached
