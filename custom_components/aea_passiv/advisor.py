"""Deterministic, read-only preparation and validation for AEA 1.0."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
from copy import deepcopy
from typing import Any
from zoneinfo import ZoneInfo

from .quality import aware, number, reading

MAX_INPUT_BYTES = 48 * 1024
MAX_PLAN_SLOTS = 100
MAX_FACTS = 32
MAX_OUTPUT_TOKENS = 1400

MODELS = {
    "gpt-6-luna": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "gpt-6.2-sol": {"input": 2.00, "cached_input": 0.10, "output": 10.00},
}

def _claim_schema(max_length: int) -> dict:
    return {
        "type": "object",
        "properties": {
            "text": {"type": "string", "minLength": 1, "maxLength": max_length},
            "fact_ids": {"type": "array", "minItems": 1, "maxItems": 6,
                         "uniqueItems": True, "items": {"type": "string"}},
        },
        "required": ["text", "fact_ids"],
        "additionalProperties": False,
    }


OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "partial", "insufficient_data"]},
        "headline": {"$ref": "#/$defs/headline"},
        "narrative": {"$ref": "#/$defs/narrative"},
        "next_24h": {"type": "array", "maxItems": 8, "items": {"$ref": "#/$defs/short_claim"}},
        "ev_advice": {"anyOf": [{"$ref": "#/$defs/ev_claim"}, {"type": "null"}]},
        "attention": {"type": "array", "maxItems": 8, "items": {"$ref": "#/$defs/short_claim"}},
        "uncertainty": {"type": "array", "maxItems": 8, "items": {"$ref": "#/$defs/uncertainty_claim"}},
    },
    "required": ["status", "headline", "narrative", "next_24h", "ev_advice", "attention", "uncertainty"],
    "additionalProperties": False,
    "$defs": {
        "headline": _claim_schema(180),
        "narrative": _claim_schema(1800),
        "short_claim": _claim_schema(500),
        "uncertainty_claim": _claim_schema(300),
        "ev_claim": _claim_schema(700),
    },
}

def schema_for_input(analysis_input):
    """Constrain references to the actual request facts, not an unrestricted string."""
    ids = sorted({row["id"] for row in analysis_input.get("facts", [])
                  if isinstance(row, dict) and isinstance(row.get("id"), str)})
    if not ids:
        raise ValueError("analysis_input_no_facts")
    schema = deepcopy(OUTPUT_SCHEMA)
    for definition in schema["$defs"].values():
        definition["properties"]["fact_ids"]["items"] = {"type": "string", "enum": ids}
    return schema


INSTRUCTIONS = """Du er AEA, en praktisk dansk energirådgiver. Skriv en naturlig,
sammenhængende Energibriefing om, hvordan energisystemet har det nu, og hvad der
med rimelighed kan forventes det kommende døgn. HSEM er den autoritative
energistyring; forklar dens strategi uden at foreslå eller udføre ændringer i
styringen.

Begynd med en kort fortælling om natten og de seneste timer, hvis input har
tilstrækkelige aktuelle målinger eller arkiverede observationer. Sæt derefter
sol, batteri, elnet, priser og bilopladning ind i samme forløb, og slut med den
vigtigste udvikling de næste 24 timer. Forklar hvorfor HSEM gemmer, oplader eller
aflader energi kun når HSEM-forklaringen og de aktuelle data understøtter det.
Beskriv faktisk DC-produktion og prognose hver for sig, og fortæl om udnyttelsen
af solenergi kun når input giver grundlag for det.

Brug konkrete lokale klokkeslæt og priser, når de er tilgængelige. Nævn særligt
billige og dyre prisperioder samt attraktive bilvinduer. Angiv, at et
bilvindue er et priseksempel og ikke et personligt ladebehov, hvis bilens
ladeniveau eller behov er ukendt. Undgå sensorlister, tekniske forklaringer af
beregninger og samlede omkostningssummer. Skriv ikke en rapport om ændringer
siden sidste AI-analyse. Ingen gentagelser af dashboardets statusfelter.

Skeln mellem faktiske målinger, offentliggjorte priser, prognoser og planlagt
drift. Brug kun input og dets fact-id'er. Opfind ikke tal, tidsrum, årsager,
besparelser eller forklaringer. Gamle, delvise eller utilgængelige målinger må
ikke omtales som aktuelle. Forklar usikkerhed kort og kun dér, hvor den ændrer
konklusionen. Vær tydelig om driftsproblemer, hvis de påvirker briefingen.
Hvis data mangler, sig hvad der derfor ikke kan vurderes; gør aldrig en
manglende værdi til nul.

Hold teksten kort nok til at læse på dashboardet, men giv én sammenhængende
fortælling frem for en punktvis oplistning. Headline og narrative er briefingen;
de øvrige felter er korte tillæg og må gerne være tomme. Sæt ev_advice til null,
hvis ingen komplet, faktuelt understøttet ladeperiode findes. Et dårligt EV-råd
må ikke ændre eller erstatte den gyldige kernebriefing. Hvis input markerer
synthetic_test_only, gør tydeligt opmærksom på, at det er et syntetisk eksempel.
Headline, narrative og hver påstand, der medtages i et tillægsfelt, skal have
1–6 unikke, gyldige fact_ids fra facts[].id. Klokkeslæt må kun nævnes, når et
citeret faktum indeholder det samme lokale tidspunkt. Historiske solmålinger er
DC, og målegrænsen kan afvige fra Solcast. Returnér kun JSON efter det angivne
skema."""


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
    facts: list[dict] = []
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

    def add_fact(fact_id: str, kind: str, label: str, value: Any) -> None:
        if len(facts) < MAX_FACTS and value is not None:
            facts.append({"id": fact_id, "kind": kind, "label": label, "value": value})

    explanation = planner_output.get("explanation")
    if not isinstance(explanation, dict):
        explanation = {}
    summary = _bounded_text(explanation.get("summary"))
    if summary:
        add_fact("hsem_summary", "plan", "HSEM planforklaring", summary)

    measurements = {}
    for entity_id, key, label in (
        ("sensor.batteries_state_of_capacity", "battery_soc", "Batteriets ladeniveau"),
        ("sensor.hsem_house_load_power", "house_power", "Husets effekt"),
        ("sensor.batteries_charge_discharge_power", "battery_power", "Batteriets effekt"),
        ("sensor.power_meter_active_power", "grid_power", "Neteffekt"),
        ("sensor.inverter_input_power", "slave_dc_power", "Slavens målte DC-effekt"),
        ("sensor.inverter_input_power_2", "master_dc_power", "Masterens målte DC-effekt"),
    ):
        item = _entity_value(get_state(entity_id), now)
        measurements[key] = item
        if item["quality"] not in ("fresh_report", "fresh_unchanged_report"):
            quality.append(f"{key}_{item['quality']}")
        if item["value"] is not None and item["quality"] in ("fresh_report", "fresh_unchanged_report"):
            unit = "%" if key == "battery_soc" else "W"
            add_fact(key, "measured", label, f"{item['value']:g} {unit}")

    degraded_state = get_state("sensor.hsem_degraded_mode_sensor")
    applier_state = get_state("sensor.hsem_applier_status_sensor")
    degraded = degraded_state.state if degraded_state is not None else None
    applier = applier_state.state if applier_state is not None else None
    if degraded != "ok":
        quality.append("hsem_degraded_or_unknown")
        add_fact("hsem_degraded", "system_status", "HSEM-driftstilstand", degraded or "ukendt")
    if applier in ("failed", "unverified", "unknown", "unavailable") or applier is None:
        quality.append("hsem_applier_problem_or_unknown")
        add_fact("hsem_applier", "system_status", "HSEM-styringsverificering", applier or "ukendt")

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
            add_fact("ev_status", "measured", "Bilopladning", "aktiv" if ev["state"] == "on" else "ikke aktiv")
    else:
        quality.append("ev_status_entity_missing")

    solcast = _solcast_summary(get_state, now, horizon_end)
    stromligning = _published_price_summary(get_state, now, horizon_end)
    open_spot = _open_spot_summary(
        get_state("sensor.open_spot_forecast_dk2_price_forecast_ml"), now, horizon_end)
    if solcast.get("quality") == "forecast" and solcast.get("pv_kwh_24h") is not None:
        add_fact("solcast_pv", "forecast", "Solcast solprognose næste døgn",
                 f"{solcast['pv_kwh_24h']:.1f} kWh")
    else:
        quality.append("solcast_forecast_stale_or_missing")
    if stromligning.get("quality") != "published":
        quality.append("stromligning_prices_unavailable")
        if stromligning.get("quality") == "partial":
            quality.append("stromligning_24h_incomplete")
    if open_spot.get("quality") == "available" and open_spot.get("lowest_price_slot"):
        low = open_spot["lowest_price_slot"]
        add_fact("open_spot_low", "forecast", "Laveste Open Spot-prisprognose",
                 {"start": low["start"], "price_dkk_kwh": low["price_dkk_kwh"]})
    elif open_spot.get("quality") not in ("entity_missing",):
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
    for index, item in enumerate(planner_output.get("charge_windows", [])[:4] if isinstance(planner_output.get("charge_windows"), list) else []):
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
            add_fact(f"charge_window_{index + 1}", "plan", "HSEM planlagt opladning", window)

    discharge_windows = []
    for index, item in enumerate(planner_output.get("discharge_windows", [])[:4]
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
            add_fact(f"discharge_window_{index + 1}", "plan", "HSEM planlagt batteriafladning", window)

    fact_fields = (
        ("house_kwh", "house_24h", "forecast", "HSEM-forventet husforbrug næste døgn"),
        ("pv_kwh", "pv_24h", "forecast", "Solprognose i HSEM-planen næste døgn"),
        ("grid_import_kwh", "grid_import_24h", "plan", "Forventet elkøb næste døgn"),
        ("grid_export_kwh", "grid_export_24h", "plan", "Forventet elsalg næste døgn"),
        ("battery_charge_kwh", "battery_charge_24h", "plan", "Planlagt batteriopladning næste døgn"),
        ("battery_discharge_kwh", "battery_discharge_24h", "plan", "Planlagt batteriafladning næste døgn"),
    )
    for metric, fact_id, kind, label in fact_fields:
        if metric_complete[metric]:
            add_fact(fact_id, kind, label, f"{aggregate[metric]:.1f} kWh")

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
    if price_coverage["complete"] and cheapest_period is not None:
        add_fact("price_low", "price", "Billigste sammenhængende prisperiode", cheapest_period)
        add_fact("price_high", "price", "Dyreste sammenhængende prisperiode", most_expensive_period)
    elif prices:
        quality.append("hsem_prices_24h_incomplete")
    ev_windows = three_hour_ev_windows(
        slots, planner_input.get("price_published_until"), now=now)
    if ev_windows:
        add_fact("ev_window_best", "known_price_calculation",
                 "Billigste kendte eksempelperiode for bilopladning", ev_windows[0])
        if ev_windows[0]["hsem_grid_charge_overlap"]:
            quality.append("ev_window_overlaps_hsem_battery_charge")
    else:
        quality.append("ev_window_unavailable")

    if quality or missing or missing_tomorrow_prices or plan_warnings:
        details = sorted(set(quality + ["hsem_missing_input:" + item for item in missing if item]
                             + ["plan_warning:" + item for item in plan_warnings if item]))
        add_fact("data_quality", "data_quality", "Datakvalitet", "; ".join(details)[:600])

    analysis = {
        "schema_version": "aea_analysis/1",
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
            "version": _bounded_text(diagnostic.get("hsem_version"), 40),
            "calculated_at": created.isoformat(),
            "summary": summary,
            "selected_strategy": _bounded_text(explanation.get("selected_strategy"), 80),
            "estimated_total_cost_dkk": number(explanation.get("estimated_total_cost")),
            "battery_soc_at_end_pct": number(explanation.get("battery_soc_at_end_pct")),
            "charge_windows": charge_windows,
            "discharge_windows": discharge_windows,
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
        "facts": facts,
    }
    encoded = json.dumps(analysis, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_INPUT_BYTES:
        raise ValueError("compact AEA input exceeds size limit")
    return analysis


class ResponseValidationError(ValueError):
    """A response failure with a safe, structured diagnostic (never model text)."""

    def __init__(self, field: str, reason: str, *, actual_length: int | None = None,
                 limit: int | None = None, actual_count: int | None = None,
                 code: str | None = None):
        self.field = field
        self.reason = reason
        self.actual_length = actual_length
        self.limit = limit
        self.actual_count = actual_count
        base_field = field.split("[", 1)[0]
        if code is None:
            code = (f"response_ungrounded_{base_field}" if reason.startswith("fact_")
                    or reason in {"unknown_fact_id", "time_not_in_cited_facts"}
                    else f"response_invalid_{base_field}_text" if base_field in {
                        "headline", "narrative", "ev_advice", "next_24h", "attention", "uncertainty"}
                    else "response_schema_keys_mismatch" if field == "$" else "response_invalid_status")
        self.code = code
        super().__init__(f"ungrounded {field}" if code.startswith("response_ungrounded_")
                         else "invalid analysis status" if field == "status"
                         else f"invalid {base_field} text" if base_field in {
                             "headline", "narrative", "ev_advice", "next_24h", "attention", "uncertainty"}
                         else "response keys do not match schema")

    def diagnostic(self) -> dict:
        result = {"code": self.code, "field": self.field, "reason": self.reason}
        if self.actual_length is not None:
            result["actual_length"] = self.actual_length
        if self.limit is not None:
            result["limit"] = self.limit
        if self.actual_count is not None:
            result["actual_count"] = self.actual_count
        return result


_CLOCK_RE = re.compile(
    r"\bkl(?:okken)?\.?\s*(?P<kl_h>\d{1,2})(?::(?P<kl_m>[0-5]\d))?\b"
    r"|(?<!\d)(?P<time_h>[01]?\d|2[0-3]):(?P<time_m>[0-5]\d)\b", re.IGNORECASE)


def _clock_minutes(text: str) -> set[int]:
    times = set()
    for match in _CLOCK_RE.finditer(text):
        hour = match.group("kl_h") or match.group("time_h")
        minute = match.group("kl_m") or match.group("time_m") or "00"
        hour, minute = int(hour), int(minute)
        if 0 <= hour <= 23:
            times.add(hour * 60 + minute)
    return times


def _fact_clock_minutes(value: Any, zone: ZoneInfo) -> set[int]:
    found = set()
    if isinstance(value, datetime):
        if value.utcoffset() is not None:
            local = value.astimezone(zone)
            found.add(local.hour * 60 + local.minute)
    elif isinstance(value, str):
        parsed = aware(value)
        if parsed is not None:
            local = parsed.astimezone(zone)
            found.add(local.hour * 60 + local.minute)
        found.update(_clock_minutes(value))
    elif isinstance(value, dict):
        for item in value.values():
            found.update(_fact_clock_minutes(item, zone))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.update(_fact_clock_minutes(item, zone))
    return found


def _validate_claim(value: Any, limit: int, field: str, valid_fact_ids: set[str],
                    fact_values: dict[str, Any], zone: ZoneInfo) -> dict:
    base_field = field.split("[", 1)[0]
    if not isinstance(value, dict) or set(value) != {"text", "fact_ids"}:
        raise ResponseValidationError(field, "expected_claim_object",
                                      code=f"response_invalid_{base_field}_structure")
    text = value["text"]
    if not isinstance(text, str):
        raise ResponseValidationError(field, "text_not_string", limit=limit)
    if not text.strip():
        raise ResponseValidationError(field, "text_empty", actual_length=len(text), limit=limit)
    if len(text) > limit:
        raise ResponseValidationError(field, "text_too_long", actual_length=len(text), limit=limit)
    refs = value["fact_ids"]
    if not isinstance(refs, list):
        raise ResponseValidationError(field, "fact_ids_not_array", code=f"response_ungrounded_{base_field}")
    if not refs:
        raise ResponseValidationError(field, "fact_ids_empty", code=f"response_ungrounded_{base_field}")
    if len(refs) > 6:
        raise ResponseValidationError(field, "too_many_fact_ids", actual_count=len(refs), limit=6,
                                      code=f"response_ungrounded_{base_field}")
    if all(isinstance(ref, str) for ref in refs) and len(set(refs)) != len(refs):
        raise ResponseValidationError(field, "duplicate_fact_ids", actual_count=len(refs), limit=6,
                                      code=f"response_ungrounded_{base_field}")
    if any(not isinstance(ref, str) for ref in refs):
        raise ResponseValidationError(field, "fact_id_not_string", code=f"response_ungrounded_{base_field}")
    if any(ref not in valid_fact_ids for ref in refs):
        raise ResponseValidationError(field, "unknown_fact_id", actual_count=len(refs),
                                      code=f"response_ungrounded_{base_field}")
    mentioned_times = _clock_minutes(text)
    supported_times = set()
    for ref in refs:
        supported_times.update(_fact_clock_minutes(fact_values.get(ref), zone))
    if not mentioned_times.issubset(supported_times):
        raise ResponseValidationError(field, "time_not_in_cited_facts",
                                      actual_count=len(mentioned_times - supported_times),
                                      code=f"response_ungrounded_{base_field}")
    return {"text": text.strip(), "fact_ids": list(refs)}


def validate_response(result: Any, valid_fact_ids: set[str], diagnostics: list | None = None,
                      *, facts: list | None = None, timezone_name: str = "Europe/Copenhagen") -> dict:
    """Keep the grounded core; drop an invalid optional section with a redacted diagnostic."""
    diagnostics = diagnostics if diagnostics is not None else []
    if not isinstance(result, dict):
        raise ResponseValidationError("$", "response_not_object", code="response_not_object")
    allowed = {"status", "headline", "narrative", "next_24h", "ev_advice", "attention", "uncertainty"}
    if set(result) - allowed:
        raise ResponseValidationError("$", "unexpected_keys", actual_count=len(set(result) - allowed),
                                      code="response_schema_keys_mismatch")
    for key in ("status", "headline", "narrative"):
        if key not in result:
            raise ResponseValidationError(key, "required_core_field_missing",
                                          code=f"response_invalid_{key}_structure")
    if not isinstance(result["status"], str) or result["status"] not in {"ok", "partial", "insufficient_data"}:
        raise ResponseValidationError("status", "invalid_enum_value", code="response_invalid_status")
    zone = ZoneInfo(timezone_name)
    fact_values = {item["id"]: item.get("value") for item in facts or []
                   if isinstance(item, dict) and isinstance(item.get("id"), str)}
    normalized = deepcopy(result)
    for key, limit in (("headline", 180), ("narrative", 1800)):
        normalized[key] = _validate_claim(result[key], limit, key, valid_fact_ids, fact_values, zone)

    optional_fields = {"next_24h": [], "ev_advice": None, "attention": [], "uncertainty": []}
    for key, default in optional_fields.items():
        if key not in result:
            diagnostics.append({"code": "response_optional_field_dropped", "field": key,
                                "reason": "optional_field_missing"})
            normalized[key] = default
    if result.get("ev_advice") is not None:
        try:
            normalized["ev_advice"] = _validate_claim(
                result["ev_advice"], 700, "ev_advice", valid_fact_ids, fact_values, zone)
        except ResponseValidationError as err:
            diagnostics.append({**err.diagnostic(), "code": "response_optional_field_dropped"})
            normalized["ev_advice"] = None

    for key, limit in (("next_24h", 500), ("attention", 500), ("uncertainty", 300)):
        raw_items = result.get(key, [])
        if not isinstance(raw_items, list):
            diagnostics.append({"code": "response_optional_field_dropped", "field": key,
                                "reason": "expected_array"})
            normalized[key] = []
            continue
        if len(raw_items) > 8:
            diagnostics.append({"code": "response_optional_field_dropped", "field": key,
                                "reason": "too_many_items", "actual_count": len(raw_items), "limit": 8})
        kept = []
        for index, item in enumerate(raw_items[:8]):
            field = f"{key}[{index}]"
            try:
                kept.append(_validate_claim(item, limit, field, valid_fact_ids, fact_values, zone))
            except ResponseValidationError as err:
                diagnostic = err.diagnostic()
                diagnostic["code"] = "response_optional_item_dropped"
                diagnostics.append(diagnostic)
        normalized[key] = kept
    return normalized


def safe_response_error(error: Exception) -> str:
    """Return a fixed diagnostic code for known response failures.

    Never include model text, exception details, prompts, or credentials in
    persisted diagnostics. Unknown failures intentionally stay generic.
    """
    if isinstance(error, ResponseValidationError):
        return error.code
    if isinstance(error, json.JSONDecodeError):
        return "response_invalid_json"
    message = str(error)
    extraction_errors = {
        "OpenAI response is incomplete": "response_incomplete",
        "OpenAI declined the request": "response_refusal",
        "OpenAI response contains no text": "response_no_text",
        "response must be an object": "response_not_object",
        "response keys do not match schema": "response_schema_keys_mismatch",
        "invalid analysis status": "response_invalid_status",
    }
    response_codes = {
        "response_incomplete", "response_refusal", "response_no_text",
        "response_invalid_json", "response_not_object", "response_schema_keys_mismatch",
        "response_invalid_status", "response_invalid_unclassified",
    }
    for field in ("headline", "narrative", "ev_advice", "next_24h", "attention", "uncertainty"):
        response_codes.update({f"response_invalid_{field}_structure",
                               f"response_invalid_{field}_text",
                               f"response_ungrounded_{field}"})
    if message in response_codes:
        return message
    if message in extraction_errors:
        return extraction_errors[message]
    for field in ("headline", "narrative", "ev_advice", "next_24h", "attention", "uncertainty"):
        if message == f"invalid {field}":
            return f"response_invalid_{field}_structure"
        if message == f"invalid {field} text":
            return f"response_invalid_{field}_text"
        if message == f"ungrounded {field}":
            return f"response_ungrounded_{field}"
    return "response_invalid_unclassified"


def response_retryable(code: str) -> bool:
    """Whether one bounded retry could plausibly produce a usable answer."""
    if code == "response_refusal":
        return False
    return code.startswith("response_")


def transient_api_error(code: str) -> bool:
    """API failures where one bounded retry may succeed without configuration changes."""
    return code in {"api_transport_error", "api_server_error", "rate_limited"}


def retry_output_limit(code: str) -> int:
    """Increase the response cap only when the prior response was cut off."""
    return min(2000, MAX_OUTPUT_TOKENS + 600) if code == "response_incomplete" else MAX_OUTPUT_TOKENS


def retry_failure_summary(first_code: str, second_code: str) -> str:
    """Format two bounded internal error codes without arbitrary exception text."""
    allowed_api_codes = {
        "api_transport_error", "api_server_error", "rate_limited",
        "api_authentication_failed", "api_key_missing", "http_client_unavailable",
        "usage_missing", "invalid_attempt_limit", "response_retry_budget_exhausted",
    }

    def safe_code(code: str) -> str:
        if code in allowed_api_codes or (code.startswith("api_http_") and code[9:].isdigit()):
            return code
        mapped = safe_response_error(ValueError(code))
        return mapped if mapped != "response_invalid_unclassified" else "unknown_safe_error"

    return f"retry_failed:first={safe_code(first_code)};second={safe_code(second_code)}"


def retry_instruction(code: str) -> str:
    """Small corrective instruction based only on a fixed diagnostic code."""
    if code.startswith("response_ungrounded_"):
        return ("Retry: use only fact_ids present in the supplied facts. Every factual claim "
                "must cite one or more of those exact IDs; omit claims you cannot support.")
    if code == "response_incomplete":
        return "Retry: complete the full structured response; do not stop before the JSON object is complete."
    return "Retry: return exactly one complete JSON object matching the required schema, with no extra keys or prose."


def response_json_text(response: dict) -> str:
    """Extract the first completed text response and reject refusal/incomplete output."""
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise ValueError("OpenAI response is incomplete")
    chunks = []
    for item in response.get("output", []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            for content in item.get("content", []):
                if not isinstance(content, dict):
                    continue
                if content.get("type") == "refusal":
                    raise ValueError("OpenAI declined the request")
                if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                    chunks.append(content["text"])
    if not chunks:
        raise ValueError("OpenAI response contains no text")
    return "".join(chunks)


def usage_cost(model: str, usage: dict) -> tuple[float, dict]:
    """Compute standard-rate cost; reasoning tokens are included in output_tokens."""
    if model not in MODELS or not isinstance(usage, dict):
        raise ValueError("unknown model or usage")
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if type(input_tokens) is not int or type(output_tokens) is not int or min(input_tokens, output_tokens) < 0:
        raise ValueError("invalid token usage")
    output_details = usage.get("output_tokens_details") or {}
    reasoning = output_details.get("reasoning_tokens", 0) if isinstance(output_details, dict) else 0
    if type(reasoning) is not int or reasoning < 0 or reasoning > output_tokens:
        raise ValueError("invalid reasoning token usage")
    input_details = usage.get("input_tokens_details") or {}
    cached = input_details.get("cached_tokens", 0) if isinstance(input_details, dict) else 0
    if type(cached) is not int or cached < 0 or cached > input_tokens:
        raise ValueError("invalid cached token usage")
    rates = MODELS[model]
    cost = ((input_tokens - cached) * rates["input"] + cached * rates["cached_input"]
            + output_tokens * rates["output"]) / 1_000_000
    return round(cost, 8), {"input_tokens": input_tokens, "cached_input_tokens": cached,
                           "output_tokens": output_tokens, "reasoning_tokens": reasoning,
                           "total_tokens": usage.get("total_tokens")}


def maximum_call_reserve(model: str, request_bytes: int, max_output_tokens: int = MAX_OUTPUT_TOKENS, attempts: int = 2) -> float:
    """Conservative budget reservation; UTF-8 bytes bound input tokens, output cap includes reasoning."""
    if model not in MODELS or request_bytes < 0 or max_output_tokens < 1 or attempts < 1:
        raise ValueError("invalid budget reservation inputs")
    rate = MODELS[model]
    one = (request_bytes * rate["input"] + max_output_tokens * rate["output"]) / 1_000_000
    return round(one * attempts, 8)
