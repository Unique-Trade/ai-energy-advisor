"""Prepare a compact, read-only energy snapshot for the AEA briefing."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
from typing import Any
from zoneinfo import ZoneInfo

from .quality import aware, number, reading

MAX_INPUT_BYTES = 48 * 1024
MAX_PLAN_SLOTS = 100
MODEL_ID = "gpt-6.2-sol"
MAX_OUTPUT_TOKENS = 900

INSTRUCTIONS = """Skriv en kort, præcis og naturlig Energibriefing på dansk som almindelig tekst.

Fortæl i få sætninger, hvad solproduktionen gør, hvad elpriserne betyder, hvordan
batteriet er planlagt til at oplade eller aflade, og hvornår bilopladning ser
attraktiv ud. Brug konkrete tidspunkter og priser fra input, når de er gyldige.
Brug `heatmap_hourly_prices` og `charge_price_examples` til alle konkrete
timepriser og ladevinduer; priserne er de samme gennemsnit som dashboardets
heatmap. Brug ikke HSEM's kvarterpriser til at udlede andre timepriser.
Skeln mellem målte værdier, prognoser og HSEM's plan. Forklar HSEM's strategi
kun ud fra den medsendte plan og forklaring. Hvis HSEM-planen ikke er tilgængelig,
skal du stadig give en kort briefing ud fra de øvrige data og nævne planens
begrænsning kort. Hvis andre data mangler, er forældede eller usikre, så sig det
kort og udelad tal, der ikke kan underbygges. Opfind ikke målinger, priser,
tidspunkter eller ladebehov. Et bilvindue er et priseksempel, ikke en personlig
ladeanbefaling, når bilens behov er ukendt.

Skriv ikke JSON, overskriftsfelter, sensorlister, beregningsdetaljer eller
samlede omkostningssummer. Undgå gentagelser af status, der allerede vises i
dashboardet. Energibriefingen er kun rådgivning; du må aldrig bede om eller
foreslå direkte ændringer i Home Assistant, HSEM eller energistyringen.
"""


def _entity_value(state: Any, at: datetime, max_age: int = 180) -> dict[str, Any]:
    value, status, age, update_age = reading(state, at, max_age)
    return {
        "value": value,
        "quality": status,
        "report_age_s": age,
        "state_change_age_s": update_age,
    }


def _bounded_text(value: Any, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    result = " ".join(value.split())[:limit]
    return result or None


def _iso_or_none(value: Any) -> str | None:
    parsed = aware(value)
    return parsed.isoformat() if parsed else None


def _interval_coverage(records: list[tuple[datetime, datetime]], now: datetime,
                       horizon_end: datetime) -> dict[str, Any]:
    """Measure the union of intervals clipped to the rolling analysis window."""
    clipped = sorted((max(start, now), min(end, horizon_end))
                     for start, end in records if end > now and start < horizon_end)
    covered_seconds = 0.0
    cursor = now
    has_gap = False
    has_overlap = False
    for start, end in clipped:
        if end <= start:
            continue
        if start > cursor + timedelta(seconds=1):
            has_gap = True
        elif start < cursor - timedelta(seconds=1):
            has_overlap = True
        if end > cursor:
            covered_seconds += (end - max(cursor, start)).total_seconds()
            cursor = end
    horizon_seconds = (horizon_end - now).total_seconds()
    complete = (not has_gap and not has_overlap and cursor >= horizon_end - timedelta(seconds=1)
                and abs(covered_seconds - horizon_seconds) <= 1)
    return {"covered_hours": round(min(covered_seconds, horizon_seconds) / 3600, 3),
            "expected_hours": round(horizon_seconds / 3600, 3),
            "complete": complete, "has_gap": has_gap, "has_overlap": has_overlap}


def _overlap_fraction(start: datetime, end: datetime, now: datetime,
                      horizon_end: datetime) -> float:
    overlap = max(0.0, (min(end, horizon_end) - max(start, now)).total_seconds())
    return overlap / (end - start).total_seconds()


def _freshness(state: Any, now: datetime, *, provider_clock: Any = None, stale_flag: Any = None,
               max_age: int = 7200) -> str:
    if state is None:
        return "entity_missing"
    if state.state in ("unavailable", "unknown"):
        return "source_unavailable"
    if stale_flag is True:
        return "stale_source"
    reported = aware(provider_clock) or aware(getattr(state, "last_reported", None))
    if reported is None:
        return "source_time_unknown"
    age = (now - reported).total_seconds()
    if age < -60:
        return "clock_inconsistent"
    return "stale_source" if age > max_age else "available"


def _published_price_summary(get_state, now: datetime, horizon_end: datetime) -> dict:
    records = []
    issues = []
    for entity_id, expected_state in (
        ("sensor.stromligning_current_price_vat", None),
        ("binary_sensor.stromligning_tomorrow_available_vat", "on"),
    ):
        state = get_state(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            issues.append(entity_id + "_unavailable")
            continue
        if expected_state and state.state != expected_state:
            continue
        rows = state.attributes.get("prices", [])
        if not isinstance(rows, (list, tuple)):
            issues.append(entity_id + "_invalid_prices")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            start, end = aware(row.get("start")), aware(row.get("end"))
            price = number(row.get("price"))
            if (start and end and end - start == timedelta(minutes=15) and price is not None
                    and end > now and start < horizon_end):
                records.append({"start": start.isoformat(), "end": end.isoformat(), "price": price})
    records.sort(key=lambda item: item["start"])
    coverage = _interval_coverage([(aware(row["start"]), aware(row["end"])) for row in records], now, horizon_end)
    prices = [item["price"] for item in records]
    complete = bool(records) and coverage["complete"]
    return {"source": "Stromligning", "quality": "published" if complete else "partial" if records else "unavailable",
            "unit": "DKK/kWh", "slot_count": len(records),
            "min_dkk_kwh": min(prices) if complete else None,
            "max_dkk_kwh": max(prices) if complete else None,
            "first_slot": records[0] if records else None,
            "last_slot": records[-1] if records else None,
            "coverage": coverage,
            "issues": issues[:4]}


def _open_spot_summary(state: Any, now: datetime, horizon_end: datetime) -> dict:
    if state is None:
        return {"source": "Open Spot Forecast DK2", "quality": "entity_missing"}
    attrs = state.attributes
    quality = _freshness(state, now, provider_clock=attrs.get("last_poll"),
                         stale_flag=attrs.get("stale"), max_age=3 * 3600)
    if attrs.get("includes_vat") is not True or attrs.get("includes_tariffs") is not True:
        quality = "price_basis_incomplete"
    if quality != "available":
        return {"source": "Open Spot Forecast DK2", "quality": quality,
                "last_poll": _iso_or_none(attrs.get("last_poll"))}
    rows = attrs.get("predictions", [])
    if not isinstance(rows, (list, tuple)):
        return {"source": "Open Spot Forecast DK2", "quality": "invalid_data"}
    valid = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        start, end = aware(row.get("start")), aware(row.get("end"))
        price = number(row.get("price"))
        if start and end and end > start and end > now and start < horizon_end and price is not None:
            valid.append({"start": start.isoformat(), "end": end.isoformat(), "price_dkk_kwh": price,
                          "confidence": number(row.get("confidence"))})
    coverage = _interval_coverage([(aware(row["start"]), aware(row["end"])) for row in valid], now, horizon_end)
    prices = [row["price_dkk_kwh"] for row in valid]
    complete = bool(valid) and coverage["complete"]
    return {"source": "Open Spot Forecast DK2", "quality": "available" if complete else "partial" if valid else quality,
            "unit": attrs.get("unit_of_measurement", "DKK/kWh"),
            "stale": attrs.get("stale"), "last_poll": _iso_or_none(attrs.get("last_poll")),
            "slot_count": len(valid), "min_dkk_kwh": min(prices) if complete else None,
            "max_dkk_kwh": max(prices) if complete else None,
            "lowest_price_slot": min(valid, key=lambda row: row["price_dkk_kwh"]) if complete else None,
            "coverage": coverage}


def _solcast_summary(get_state, now: datetime, horizon_end: datetime) -> dict:
    records, source_qualities = {}, []
    for entity_id in ("sensor.solcast_pv_forecast_forecast_today",
                      "sensor.solcast_pv_forecast_forecast_tomorrow"):
        state = get_state(entity_id)
        if state is None:
            source_qualities.append("entity_missing")
            continue
        attrs = state.attributes
        quality = _freshness(state, now, provider_clock=attrs.get("last_poll"), max_age=4 * 3600)
        source_qualities.append(quality)
        if quality != "available":
            continue
        rows = attrs.get("detailedForecast", [])
        if not isinstance(rows, (list, tuple)):
            source_qualities.append("invalid_data")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            start = aware(row.get("period_start"))
            end = aware(row.get("period_end"))
            if start and end is None:
                end = start + timedelta(minutes=30)
            power = number(row.get("pv_estimate"))
            if start and end and end > start and end > now and start < horizon_end and power is not None:
                records[start] = {"start": start.isoformat(), "end": end.isoformat(),
                                  "kw_mean": power,
                                  "kwh_estimate": power * (end - start).total_seconds() / 3600}
    values = list(records.values())
    coverage = _interval_coverage([(aware(row["start"]), aware(row["end"])) for row in values], now, horizon_end)
    total = (sum(row["kwh_estimate"] * _overlap_fraction(aware(row["start"]), aware(row["end"]), now, horizon_end)
                 for row in values) if values and coverage["complete"] else None)
    peak = max(values, key=lambda row: row["kw_mean"]) if values else None
    stale = not values or all(item != "available" for item in source_qualities)
    return {"source": "Solcast", "quality": "stale_or_missing" if stale else "forecast" if total is not None else "partial",
            "slot_count": len(values), "pv_kwh_24h": round(total, 2) if total is not None else None,
            "peak_period": peak, "coverage": coverage,
            "source_statuses": sorted(set(source_qualities))}


def heatmap_hourly_prices(get_state, now: datetime, timezone_name: str) -> dict[str, Any]:
    """Use the same price-source precedence and complete-hour average as the heatmap."""
    zone = ZoneInfo(timezone_name)
    local_today = now.astimezone(zone).date()
    now_utc = now.astimezone(timezone.utc)
    quarter = timedelta(minutes=15)
    prices: dict[datetime, tuple[float, bool]] = {}

    def add(rows: Any, forecast: bool) -> None:
        if not isinstance(rows, (list, tuple)):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            start = aware(row.get("start"))
            value = number(row.get("price"))
            if start is None or value is None or start.second or start.microsecond or start.minute % 15:
                continue
            prices[start.astimezone(timezone.utc)] = (value, forecast)

    forecast_state = get_state("sensor.open_spot_forecast_dk2_price_forecast_ml")
    if forecast_state is not None and forecast_state.state not in ("unknown", "unavailable"):
        attrs = forecast_state.attributes
        if (attrs.get("includes_vat") is True and attrs.get("includes_tariffs") is True
                and attrs.get("stale") is not True):
            add(attrs.get("predictions"), True)

    current_state = get_state("sensor.stromligning_current_price_vat")
    if current_state is not None:
        add(current_state.attributes.get("prices"), False)
    tomorrow_state = get_state("binary_sensor.stromligning_tomorrow_available_vat")
    if tomorrow_state is not None and tomorrow_state.state == "on":
        add(tomorrow_state.attributes.get("prices"), False)

    days = []
    for offset in range(3):
        day = local_today + timedelta(days=offset)
        day_start = datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)
        next_start = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
        groups: dict[int, list[datetime]] = {}
        stamp = day_start
        while stamp < next_start:
            groups.setdefault(stamp.astimezone(zone).hour, []).append(stamp)
            stamp += quarter

        rows = []
        expected_future = 0
        for hour_index in range(24):
            instants = groups.get(hour_index, [])
            if not instants:
                continue
            if all(item >= now_utc for item in instants):
                expected_future += 1
            if any(item < now_utc or item not in prices for item in instants):
                continue
            values = [prices[item] for item in instants]
            average = sum(item[0] for item in values) / len(values)
            status = "forecast" if any(item[1] for item in values) else "official"
            start_local = datetime.combine(day, time(hour_index), tzinfo=zone)
            end_day = day + timedelta(days=1) if hour_index == 23 else day
            end_hour = 0 if hour_index == 23 else hour_index + 1
            end_local = datetime.combine(end_day, time(end_hour), tzinfo=zone)
            rows.append({
                "hour": hour_index,
                "start": start_local.isoformat(),
                "end": end_local.isoformat(),
                "average_price_dkk_kwh": round(average, 6),
                "price_status": status,
            })

        label = ("I dag" if offset == 0 else "I morgen" if offset == 1 else
                 datetime.combine(day, time(12), tzinfo=zone).strftime("%A"))
        if offset == 2:
            label = {
                "Monday": "Mandag", "Tuesday": "Tirsdag", "Wednesday": "Onsdag",
                "Thursday": "Torsdag", "Friday": "Fredag", "Saturday": "Lørdag",
                "Sunday": "Søndag",
            }.get(label, label)
        days.append({
            "date": day.isoformat(), "label": label,
            "available_future_hours": len(rows), "expected_future_hours": expected_future,
            "hours": rows,
        })
    return {"source": "same_as_dashboard_heatmap", "currency": "DKK/kWh", "days": days}


def cheapest_charge_examples(hourly_prices: dict[str, Any], power_kw: float = 11.0) -> dict[str, Any]:
    """Select cheapest future, contiguous 2h and 4h windows from heatmap hours."""
    all_hours = []
    for day in hourly_prices.get("days", []):
        for row in day.get("hours", []):
            if isinstance(row, dict):
                all_hours.append((day.get("date"), row))
    all_hours.sort(key=lambda item: aware(item[1].get("start")) or datetime.max.replace(tzinfo=timezone.utc))
    days_out = []
    for day in hourly_prices.get("days", []):
        windows = []
        for duration in (2, 4):
            candidates = []
            for index, (start_date, _) in enumerate(all_hours):
                if start_date != day.get("date"):
                    continue
                selected = [item[1] for item in all_hours[index:index + duration]]
                if len(selected) != duration:
                    continue
                starts = [aware(row.get("start")) for row in selected]
                ends = [aware(row.get("end")) for row in selected]
                if (any(start is None for start in starts) or any(end is None for end in ends)
                        or any(end - start != timedelta(hours=1) for start, end in zip(starts, ends))
                        or any(ends[i] != starts[i + 1] for i in range(len(selected) - 1))):
                    continue
                average = sum(row["average_price_dkk_kwh"] for row in selected) / duration
                status = "forecast" if any(row.get("price_status") == "forecast" for row in selected) else "official"
                candidates.append({
                    "duration_hours": duration,
                    "start": selected[0]["start"], "end": selected[-1]["end"],
                    "average_price_dkk_kwh": round(average, 6),
                    "assumed_power_kw": power_kw,
                    "energy_kwh": round(power_kw * duration, 2),
                    "estimated_cost_dkk": round(average * power_kw * duration, 2),
                    "price_status": status,
                })
            if candidates:
                windows.append(min(candidates, key=lambda row: (row["average_price_dkk_kwh"], row["start"])))
        days_out.append({"date": day.get("date"), "label": day.get("label"), "windows": windows})
    return {"assumed_power_kw": power_kw, "days": days_out}


def build_fallback_analysis_input(get_state, *, now: datetime, timezone_name: str) -> dict[str, Any]:
    """Build a usable price/solar/current-state snapshot when HSEM diagnostics are missing."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("analysis clock must be timezone aware")
    horizon_end = now + timedelta(hours=24)
    measured = {}
    for entity_id, key in (
        ("sensor.batteries_state_of_capacity", "battery_soc"),
        ("sensor.hsem_house_load_power", "house_power"),
        ("sensor.batteries_charge_discharge_power", "battery_power"),
        ("sensor.power_meter_active_power", "grid_power"),
        ("sensor.inverter_input_power", "slave_dc_power"),
        ("sensor.inverter_input_power_2", "master_dc_power"),
    ):
        measured[key] = _entity_value(get_state(entity_id), now)
    degraded_state = get_state("sensor.hsem_degraded_mode_sensor")
    applier_state = get_state("sensor.hsem_applier_status_sensor")
    solcast = _solcast_summary(get_state, now, horizon_end)
    stromligning = _published_price_summary(get_state, now, horizon_end)
    open_spot = _open_spot_summary(
        get_state("sensor.open_spot_forecast_dk2_price_forecast_ml"), now, horizon_end)
    hourly = heatmap_hourly_prices(get_state, now, timezone_name)
    quality = ["hsem_plan_unavailable"]
    if solcast.get("quality") != "forecast":
        quality.append("solcast_forecast_stale_or_missing")
    return {
        "snapshot_version": 1,
        "generated_at": now.isoformat(),
        "local_time": now.astimezone(ZoneInfo(timezone_name)).isoformat(),
        "timezone": timezone_name,
        "horizon_end": horizon_end.isoformat(),
        "quality": {"overall": "partial", "issues": quality},
        "measured": measured,
        "hsem_status": {
            "degraded_mode": degraded_state.state if degraded_state is not None else "unknown",
            "applier": applier_state.state if applier_state is not None else "unknown",
            "plan_quality": "unavailable",
        },
        "forecasts": {
            "house_kwh_24h": None,
            "pv_kwh_24h": solcast.get("pv_kwh_24h"),
            "source": "Solcast; HSEM plan unavailable",
            "solcast": solcast,
        },
        "known_prices": {
            "currency": "DKK/kWh", "stromligning": stromligning,
            "open_spot_forecast": open_spot,
        },
        "hsem_plan": {
            "quality": "unavailable", "summary": None, "selected_strategy": None,
            "charge_windows": [], "discharge_windows": [], "intervals": [],
            "coverage": {"complete": False}, "energy_totals_complete": {},
            "energy_totals_kwh": {},
        },
        "heatmap_hourly_prices": hourly,
        "charge_price_examples": cheapest_charge_examples(hourly),
    }


def three_hour_ev_windows(slots: list[dict], published_until: Any, *, now: datetime,
                          power_kw: float = 11.0, hours: float = 3.0,
                          max_results: int = 2) -> list[dict]:
    """Rank known HSEM input price windows for the dashboard's 3h/11kW example."""
    cutoff = aware(published_until)
    if cutoff is None or power_kw <= 0 or hours <= 0:
        return []
    count = int(round(hours * 4))
    energy_per_slot = power_kw / 4
    rows = []
    for row in slots:
        if not isinstance(row, dict):
            continue
        start, end = aware(row.get("start")), aware(row.get("end"))
        price = number(row.get("import_price", row.get("import_price_dkk_kwh")))
        if (start is None or end is None or price is None or end - start != timedelta(minutes=15)
                or start < now or end > cutoff):
            continue
        rows.append((start, end, price, row))
    rows.sort(key=lambda item: item[0])
    by_start = {row[0]: row for row in rows}
    candidates = []
    for start, _, _, _ in rows:
        chosen = [by_start.get(start + timedelta(minutes=15 * index)) for index in range(count)]
        if any(item is None for item in chosen):
            continue
        end = chosen[-1][1]
        cost = sum(energy_per_slot * item[2] for item in chosen)
        hsem_charge_overlap = any(
            item[3].get("recommendation", item[3].get("action")) == "batteries_charge_grid"
            and number(item[3].get("batteries_charged_kwh", item[3].get("battery_charge_kwh"))) not in (None, 0)
            for item in chosen
        )
        candidates.append({
            "start": start.isoformat(), "end": end.isoformat(),
            "power_kw": power_kw, "energy_from_grid_kwh": round(power_kw * hours, 2),
            "estimated_cost_dkk": round(cost, 2),
            "price_basis": "published_hsem_input",
            "hsem_grid_charge_overlap": hsem_charge_overlap,
            "personalized_to_car_soc": False,
        })
    candidates.sort(key=lambda item: (item["estimated_cost_dkk"], item["start"]))
    result = []
    for candidate in candidates:
        if any(candidate["start"] < saved["end"] and candidate["end"] > saved["start"]
               for saved in result):
            continue
        result.append(candidate)
        if len(result) >= max_results:
            break
    if len(result) > 1:
        # Show a deterministic relative cost difference between the two
        # cheapest non-overlapping illustrative windows. This is not a claim
        # about the car's actual charging need or a personalized saving.
        result[0]["saving_vs_next_window_dkk"] = round(
            result[1]["estimated_cost_dkk"] - result[0]["estimated_cost_dkk"], 2)
    return result


def three_hour_price_extremes(slots: list[dict], published_until: Any, *, now: datetime,
                              hours: float = 3.0) -> dict[str, dict | None]:
    """Return the lowest and highest complete published rolling price windows."""
    cutoff = aware(published_until)
    if cutoff is None or hours <= 0:
        return {"cheapest": None, "most_expensive": None}
    count = int(round(hours * 4))
    rows = []
    for row in slots:
        if not isinstance(row, dict):
            continue
        start, end = aware(row.get("start")), aware(row.get("end"))
        price = number(row.get("import_price", row.get("import_price_dkk_kwh")))
        if (start is not None and end is not None and price is not None
                and end - start == timedelta(minutes=15) and start >= now and end <= cutoff):
            rows.append((start, end, price))
    rows.sort(key=lambda item: item[0])
    by_start = {row[0]: row for row in rows}
    windows = []
    for start, _, _ in rows:
        selected = [by_start.get(start + timedelta(minutes=15 * index)) for index in range(count)]
        if any(item is None for item in selected):
            continue
        average = sum(item[2] for item in selected) / count
        windows.append({
            "start": start.isoformat(),
            "end": selected[-1][1].isoformat(),
            "average_price_dkk_kwh": round(average, 4),
            "price_basis": "published_hsem_input",
        })
    if not windows:
        return {"cheapest": None, "most_expensive": None}
    cheapest = min(windows, key=lambda item: (item["average_price_dkk_kwh"], item["start"]))
    most_expensive = max(windows, key=lambda item: (item["average_price_dkk_kwh"], item["start"]))
    return {"cheapest": cheapest, "most_expensive": most_expensive}


def build_analysis_input(diagnostic: dict, get_state, *, now: datetime, timezone_name: str) -> dict:
    """Make one compact 24-hour snapshot from HSEM's read-only diagnostic response."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("analysis clock must be timezone aware")
    if not isinstance(diagnostic, dict):
        raise ValueError("HSEM diagnostic is not an object")
    planner_input = diagnostic.get("planner_input")
    planner_output = diagnostic.get("planner_output")
    if not isinstance(planner_input, dict) or not isinstance(planner_output, dict):
        raise ValueError("HSEM plan is unavailable")

    created = aware(planner_input.get("now_iso"))
    captured = aware(diagnostic.get("dump_timestamp"))
    if created is None or captured is None or captured < created:
        raise ValueError("HSEM plan timestamp is invalid")
    plan_age = (now - created).total_seconds()
    if plan_age < -60 or plan_age > 20 * 60:
        raise ValueError("HSEM plan is stale")

    horizon_end = now + timedelta(hours=24)
    slots_in = planner_output.get("slots", [])
    if not isinstance(slots_in, list):
        raise ValueError("HSEM plan slots are malformed")
    slots = []
    quality: list[str] = []
    aggregate = {"house_kwh": 0.0, "pv_kwh": 0.0, "grid_import_kwh": 0.0,
                 "grid_export_kwh": 0.0, "battery_charge_kwh": 0.0,
                 "battery_discharge_kwh": 0.0}
    coverage_rows = []
    metric_complete = {key: True for key in aggregate}
    metric_seen = {key: False for key in aggregate}
    for raw in slots_in:
        if not isinstance(raw, dict):
            quality.append("invalid_plan_slot")
            continue
        start, end = aware(raw.get("start")), aware(raw.get("end"))
        if start is None or end is None or end <= start or end <= now or start >= horizon_end:
            continue
        overlap_fraction = _overlap_fraction(start, end, now, horizon_end)
        clipped_start, clipped_end = max(start, now), min(end, horizon_end)
        slot = {"start": clipped_start.isoformat(), "end": clipped_end.isoformat(),
                "action": _bounded_text(raw.get("recommendation"), 60)}
        coverage_rows.append((start, end))
        numeric = (
            ("avg_house_consumption_kwh", "house_kwh"),
            ("solcast_pv_estimate_kwh", "pv_kwh"),
            ("grid_import_kwh", "grid_import_kwh"),
            ("grid_export_kwh", "grid_export_kwh"),
            ("batteries_charged_kwh", "battery_charge_kwh"),
            ("batteries_discharged_kwh", "battery_discharge_kwh"),
            ("estimated_battery_soc_pct", "soc_end_pct"),
            ("import_price", "import_price_dkk_kwh"),
            ("ev_total_planned_load_kwh", "ev_planned_kwh"),
        )
        for source, target in numeric:
            value = number(raw.get(source))
            if value is not None:
                is_energy = target in {
                    "house_kwh", "pv_kwh", "grid_import_kwh", "grid_export_kwh",
                    "battery_charge_kwh", "battery_discharge_kwh", "ev_planned_kwh",
                }
                slot[target] = round(value * overlap_fraction if is_energy else value, 4)
                if target in aggregate:
                    aggregate[target] += value * overlap_fraction
                if target in metric_seen:
                    metric_seen[target] = True
            elif target in metric_complete:
                metric_complete[target] = False
        slots.append(slot)
    if not slots:
        quality.append("no_current_hsem_slots")
    slots.sort(key=lambda slot: slot["start"])
    plan_coverage = _interval_coverage(coverage_rows, now, horizon_end)
    if len(slots) > MAX_PLAN_SLOTS:
        # The cap applies after temporal filtering. More than 100 overlapping
        # rows is unexpected for a 24h/15m plan, so expose the affected window
        # as incomplete instead of silently reporting a truncated sum.
        slots = slots[:MAX_PLAN_SLOTS]
        plan_coverage["complete"] = False
        quality.append("hsem_plan_slot_limit_reached")
    if not plan_coverage["complete"]:
        quality.append("hsem_plan_24h_incomplete")
    if plan_coverage["has_overlap"]:
        quality.append("hsem_plan_slots_overlap")
    metric_names = {
        "house_kwh": "house", "pv_kwh": "pv", "grid_import_kwh": "grid_import",
        "grid_export_kwh": "grid_export", "battery_charge_kwh": "battery_charge",
        "battery_discharge_kwh": "battery_discharge",
    }
    for key in metric_complete:
        if not metric_seen[key] or not metric_complete[key]:
            metric_complete[key] = False
            quality.append(f"hsem_{metric_names[key]}_24h_incomplete")
    metric_complete = {
        key: value and plan_coverage["complete"] for key, value in metric_complete.items()
    }

    explanation = planner_output.get("explanation")
    if not isinstance(explanation, dict):
        explanation = {}
    summary = _bounded_text(explanation.get("summary"))
    measurements = {}
    for entity_id, key in (
        ("sensor.batteries_state_of_capacity", "battery_soc"),
        ("sensor.hsem_house_load_power", "house_power"),
        ("sensor.batteries_charge_discharge_power", "battery_power"),
        ("sensor.power_meter_active_power", "grid_power"),
        ("sensor.inverter_input_power", "slave_dc_power"),
        ("sensor.inverter_input_power_2", "master_dc_power"),
    ):
        item = _entity_value(get_state(entity_id), now)
        measurements[key] = item
        if item["quality"] not in ("fresh_report", "fresh_unchanged_report"):
            quality.append(f"{key}_{item['quality']}")

    degraded_state = get_state("sensor.hsem_degraded_mode_sensor")
    applier_state = get_state("sensor.hsem_applier_status_sensor")
    degraded = degraded_state.state if degraded_state is not None else None
    applier = applier_state.state if applier_state is not None else None
    if degraded != "ok":
        quality.append("hsem_degraded_or_unknown")
    if applier in ("failed", "unverified", "unknown", "unavailable") or applier is None:
        quality.append("hsem_applier_problem_or_unknown")

    ev_state = get_state("binary_sensor.ev_hsem_charging_status")
    ev = {"state": None, "quality": "entity_missing"}
    if ev_state is not None:
        reported = aware(getattr(ev_state, "last_reported", None))
        report_age = int((now - reported).total_seconds()) if reported is not None else None
        ev_quality = ("source_unavailable" if ev_state.state == "unavailable" else
                      "value_unknown" if ev_state.state == "unknown" else
                      "report_time_unknown" if report_age is None else
                      "stale_report" if report_age >= 300 else "fresh_report")
        ev = {"state": ev_state.state if ev_state.state in ("on", "off") else None,
              "quality": ev_quality,
              "report_age_s": report_age,
              "last_updated": _iso_or_none(ev_state.last_updated)}
        if ev["state"] is None or ev_quality not in ("fresh_report",):
            quality.append("ev_status_unavailable")
    else:
        quality.append("ev_status_entity_missing")

    solcast = _solcast_summary(get_state, now, horizon_end)
    stromligning = _published_price_summary(get_state, now, horizon_end)
    open_spot = _open_spot_summary(
        get_state("sensor.open_spot_forecast_dk2_price_forecast_ml"), now, horizon_end)
    if solcast.get("quality") != "forecast" or solcast.get("pv_kwh_24h") is None:
        quality.append("solcast_forecast_stale_or_missing")
    if stromligning.get("quality") != "published":
        quality.append("stromligning_prices_unavailable")
        if stromligning.get("quality") == "partial":
            quality.append("stromligning_24h_incomplete")
    if open_spot.get("quality") not in ("available", "entity_missing"):
        quality.append("open_spot_forecast_not_current")

    data_quality = planner_output.get("data_quality")
    if not isinstance(data_quality, dict):
        data_quality = {}
        quality.append("hsem_quality_missing")
    plan_warnings = planner_output.get("warnings", [])
    plan_warnings = [_bounded_text(item, 220) for item in plan_warnings[:8] if isinstance(item, str)] if isinstance(plan_warnings, list) else []
    missing = planner_output.get("missing_inputs", [])
    missing = [_bounded_text(item, 100) for item in missing[:24] if isinstance(item, str)] if isinstance(missing, list) else []
    missing_tomorrow_prices = data_quality.get("tomorrow_price_missing_hours", [])
    missing_tomorrow_prices = missing_tomorrow_prices if isinstance(missing_tomorrow_prices, list) else []
    if missing_tomorrow_prices:
        quality.append("tomorrow_prices_incomplete")

    charge_windows = []
    for item in (planner_output.get("charge_windows", [])[:4]
                 if isinstance(planner_output.get("charge_windows"), list) else []):
        if not isinstance(item, dict):
            continue
        start, end = aware(item.get("start")), aware(item.get("end"))
        if start and end and start > now and end <= horizon_end:
            window = {"start": start.isoformat(), "end": end.isoformat(),
                      "action": _bounded_text(item.get("recommendation"), 60)}
            energy = number(item.get("total_energy_kwh"))
            price = number(item.get("avg_import_price"))
            if energy is not None:
                window["energy_kwh"] = round(energy, 3)
            if price is not None:
                window["avg_import_price_dkk_kwh"] = round(price, 4)
            charge_windows.append(window)

    discharge_windows = []
    for item in (planner_output.get("discharge_windows", [])[:4]
                 if isinstance(planner_output.get("discharge_windows"), list) else []):
        if not isinstance(item, dict):
            continue
        start, end = aware(item.get("start")), aware(item.get("end"))
        if start and end and end > start and end > now and start < horizon_end:
            window = {"start": max(start, now).isoformat(), "end": min(end, horizon_end).isoformat(),
                      "action": _bounded_text(item.get("recommendation"), 60)}
            energy = number(item.get("total_energy_kwh"))
            price = number(item.get("avg_export_price", item.get("avg_import_price")))
            if energy is not None:
                window["energy_kwh"] = round(energy, 3)
            if price is not None:
                window["average_price_dkk_kwh"] = round(price, 4)
            discharge_windows.append(window)

    prices = [{"start": slot["start"], "end": slot["end"],
               "price_dkk_kwh": slot["import_price_dkk_kwh"]}
              for slot in slots if "import_price_dkk_kwh" in slot]
    if not prices:
        quality.append("hsem_prices_missing")
    price_coverage = _interval_coverage(
        [(aware(row["start"]), aware(row["end"])) for row in prices], now, horizon_end)
    price_periods = three_hour_price_extremes(
        slots, planner_input.get("price_published_until"), now=now)
    cheapest_period = price_periods["cheapest"]
    most_expensive_period = price_periods["most_expensive"]
    if prices and not price_coverage["complete"]:
        quality.append("hsem_prices_24h_incomplete")
    ev_windows = three_hour_ev_windows(
        slots, planner_input.get("price_published_until"), now=now)
    if not ev_windows:
        quality.append("ev_window_unavailable")

    analysis = {
        "snapshot_version": 1,
        "generated_at": now.isoformat(),
        "local_time": now.astimezone(ZoneInfo(timezone_name)).isoformat(),
        "timezone": timezone_name,
        "horizon_end": horizon_end.isoformat(),
        "quality": {
            "overall": "partial" if quality or missing or missing_tomorrow_prices else "complete",
            "issues": sorted(set(quality)),
            "hsem_missing_inputs": missing,
            "tomorrow_price_missing_hours": missing_tomorrow_prices[:24],
            "hsem_warnings": plan_warnings,
            "hsem_plan_coverage": plan_coverage,
            "hsem_energy_totals_complete": metric_complete,
            "hsem_plan_age_seconds": max(0, int(plan_age)),
        },
        "measured": measurements,
        "hsem_status": {"degraded_mode": degraded, "applier": applier},
        "ev": ev,
        "forecasts": {
            "house_kwh_24h": round(aggregate["house_kwh"], 3) if metric_complete["house_kwh"] else None,
            "pv_kwh_24h": round(aggregate["pv_kwh"], 3) if metric_complete["pv_kwh"] else None,
            "source": "HSEM_plan_slots",
            "solcast": solcast,
        },
        "known_prices": {
            "currency": "DKK/kWh",
            "published_until": _iso_or_none(planner_input.get("price_published_until")),
            "from_hsem_plan": {
                "quality": "published" if price_coverage["complete"] else "partial" if prices else "unavailable",
                "slot_count": len(prices),
                "coverage": price_coverage,
                "cheapest_period": cheapest_period if price_coverage["complete"] else None,
                "most_expensive_period": most_expensive_period if price_coverage["complete"] else None,
            },
            "quality": "incomplete" if missing_tomorrow_prices else "hsem_input",
            "stromligning": stromligning,
            "open_spot_forecast": open_spot,
        },
        "hsem_plan": {
            "quality": "available",
            "version": _bounded_text(diagnostic.get("hsem_version"), 40),
            "calculated_at": created.isoformat(),
            "summary": summary,
            "selected_strategy": _bounded_text(explanation.get("selected_strategy"), 80),
            "estimated_total_cost_dkk": number(explanation.get("estimated_total_cost")),
            "battery_soc_at_end_pct": number(explanation.get("battery_soc_at_end_pct")),
            "charge_windows": charge_windows,
            "discharge_windows": discharge_windows,
            "intervals": slots,
            "coverage": plan_coverage,
            "energy_totals_complete": metric_complete,
            "energy_totals_kwh": {
                key: round(aggregate[key], 3) if metric_complete[key] else None
                for key in aggregate
            },
        },
        "ev_advice": {"source": "existing_dashboard_logic_using_hsem_prices",
                      "assumption": "3 timer ved 11 kW; ikke personlig uden bilens aktuelle ladeniveau",
                      "windows": ev_windows,
                      "quality": "illustrative_price_window" if ev_windows else "no_complete_published_window"},
        "heatmap_hourly_prices": heatmap_hourly_prices(get_state, now, timezone_name),
    }
    analysis["charge_price_examples"] = cheapest_charge_examples(analysis["heatmap_hourly_prices"])
    encoded = json.dumps(analysis, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_INPUT_BYTES:
        raise ValueError("compact AEA input exceeds size limit")
    return analysis
