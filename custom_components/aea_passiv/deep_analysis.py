"""Independent, read-only daily deep energy analysis."""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta, timezone
import json
import logging
import math
from zoneinfo import ZoneInfo

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store

from .advisor import MODEL_ID
from .collector import normalize_json, utc_now
from .const import DOMAIN, EXPORT, HSEM
from .openai_client import OpenAIRequestError, request_analysis

LOG = logging.getLogger(__name__)
SIGNAL_UPDATE = f"{DOMAIN}_deep_analysis_updated"
STORAGE_KEY = f"{DOMAIN}.deep_analysis"
DAILY_ANALYSIS_HOUR = 7
STATISTIC_TYPES = ["change"]
BASE_STATISTICS = {
    "grid_import": ("sensor.power_meter_consumption",),
    "grid_export": ("sensor.power_meter_exported",),
    "solar_dc": ("sensor.inverter_total_dc_input_energy_2",
                 "sensor.inverter_total_dc_input_energy"),
    "battery_charge": ("sensor.batteries_day_charge",),
    "battery_discharge": ("sensor.batteries_day_discharge",),
}
HOUSE_PROFILE_STATISTICS = tuple(
    f"sensor.hsem_house_consumption_energy_{hour:02d}_{(hour + 1) % 24:02d}_utility_meter"
    for hour in range(24)
)
ALL_STATISTICS = tuple(dict.fromkeys(
    entity_id for ids in BASE_STATISTICS.values() for entity_id in ids
)) + HOUSE_PROFILE_STATISTICS

DEEP_INSTRUCTIONS = """Skriv en dybdegående, men letlæselig AI-analyse på dansk i præcis fire korte afsnit.

Brug disse fire afsnit i rækkefølge: Samlet vurdering af driften; Observationer og afvigelser;
Konkrete forbedringsforslag; Forventet økonomisk gevinst. Skriv naturligt og konkret.
Vurdér HSEM, batteriets økonomi og strategi, solprognoser, energiforbrug, systemdrift
og datakvalitet. Sammenhold de medsendte perioder på 24 timer, 7 dage og 30 dage.
Brug HSEM-planen og prognoserne for den del af de kommende 48 timer, som faktisk er tilgængelig.
Hvis planen eller prognosen dækker mindre end 48 timer, sig det tydeligt og opfind ikke resten.

Skeln mellem registrerede energitotaler, prognoser og planlagt drift. Vær tydelig, når
Recorder-dækningen er delvis. Et delvist tal må ikke beskrives som en komplet periode.
Brug kun beregnede priser og omkostninger, når snapshot udtrykkeligt indeholder dem og
deres grundlag. Behandl estimerede tal som estimater. Udelad økonomiske gevinster, som
ikke kan beregnes sikkert. HSEM's planer er rådgivningsgrundlag; du foreslår aldrig direkte
ændringer i Home Assistant, HSEM, invertere eller energistyringen. Ingen JSON, faktuelle
tal uden for input, eller generiske råd uden forbindelse til de viste data."""


def _numeric(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    if result.tzinfo is None:
        return None
    return result


def _local_iso(value, zone):
    return value.astimezone(zone).isoformat(timespec="minutes") if value else None


def _stats_payload(response):
    if not isinstance(response, dict):
        return {}
    statistics = response.get("statistics")
    return statistics if isinstance(statistics, dict) else {}


def _records_for(statistics, entity_id, start, end, zone):
    selected = []
    rows = statistics.get(entity_id, [])
    if not isinstance(rows, (list, tuple)):
        return selected
    for row in rows:
        if not isinstance(row, dict):
            continue
        at = _stamp(row.get("start"))
        change = _numeric(row.get("change"))
        if at is None or change is None:
            continue
        local_date = at.astimezone(zone).date()
        if start <= local_date < end:
            selected.append((at, change))
    return selected


def _metric(statistics, entity_ids, start, end, expected_per_day, zone):
    days = max(0, (end - start).days)
    expected = days * expected_per_day
    found = []
    dates = set()
    for entity_id in entity_ids:
        rows = _records_for(statistics, entity_id, start, end, zone)
        found.extend(rows)
        dates.update(at.astimezone(zone).date() for at, _value in rows)
    observed = len(found)
    ratio = (observed / expected) if expected else None
    return {
        "observed_kwh": round(sum(value for _at, value in found), 3) if found else None,
        "status": "complete" if expected and observed == expected else "partial" if observed else "unavailable",
        "coverage": {"observed_bins": observed, "expected_bins": expected,
                     "ratio": round(ratio, 4) if ratio is not None else None,
                     "recorded_days": len(dates), "expected_days": days},
    }


def _period_metrics(statistics, start, end, zone):
    metrics = {}
    for name, ids in BASE_STATISTICS.items():
        metrics[name] = _metric(statistics, ids, start, end, len(ids), zone)
    metrics["house_consumption"] = _metric(
        statistics, HOUSE_PROFILE_STATISTICS, start, end, len(HOUSE_PROFILE_STATISTICS), zone)
    return metrics


def historical_summary(hourly_statistics, daily_statistics, now, zone):
    """Summarize Recorder statistics without filling absent bins or days."""
    local_today = now.astimezone(zone).date()
    full_day_end = local_today
    utc_hour_end = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hour_start = utc_hour_end - timedelta(hours=24)

    last_24 = {}
    expected_hours = 24
    for name, ids in BASE_STATISTICS.items():
        found = []
        for entity_id in ids:
            rows = hourly_statistics.get(entity_id, [])
            if not isinstance(rows, (list, tuple)):
                continue
            for row in rows:
                at = _stamp(row.get("start")) if isinstance(row, dict) else None
                change = _numeric(row.get("change")) if isinstance(row, dict) else None
                if at is not None and change is not None and hour_start <= at.astimezone(timezone.utc) < utc_hour_end:
                    found.append((at, change))
        expected = expected_hours * len(ids)
        observed = len(found)
        last_24[name] = {
            "observed_kwh": round(sum(value for _at, value in found), 3) if found else None,
            "status": "complete" if observed == expected else "partial" if observed else "unavailable",
            "coverage": {"observed_bins": observed, "expected_bins": expected,
                         "ratio": round(observed / expected, 4) if expected else None},
        }

    house_rows = []
    for entity_id in HOUSE_PROFILE_STATISTICS:
        rows = hourly_statistics.get(entity_id, [])
        if not isinstance(rows, (list, tuple)):
            continue
        for row in rows:
            at = _stamp(row.get("start")) if isinstance(row, dict) else None
            change = _numeric(row.get("change")) if isinstance(row, dict) else None
            if at is not None and change is not None and hour_start <= at.astimezone(timezone.utc) < utc_hour_end:
                house_rows.append((at, change))
    house_expected = expected_hours * len(HOUSE_PROFILE_STATISTICS)
    house_observed = len(house_rows)
    last_24["house_consumption"] = {
        "observed_kwh": round(sum(value for _at, value in house_rows), 3) if house_rows else None,
        "status": "complete" if house_observed == house_expected else "partial" if house_observed else "unavailable",
        "coverage": {"observed_bins": house_observed, "expected_bins": house_expected,
                     "ratio": round(house_observed / house_expected, 4) if house_expected else None},
    }

    periods = {}
    for label, days in (("7d", 7), ("30d", 30)):
        start = full_day_end - timedelta(days=days)
        periods[label] = _period_metrics(daily_statistics, start, full_day_end, zone)

    return {
        "last_24h": {"through": _local_iso(utc_hour_end, zone), "metrics": last_24},
        "last_7d": {"through_date": (full_day_end - timedelta(days=1)).isoformat(),
                    "metrics": periods["7d"]},
        "last_30d": {"through_date": (full_day_end - timedelta(days=1)).isoformat(),
                     "metrics": periods["30d"]},
    }


def hsem_summary(diagnostic, now, zone):
    if not isinstance(diagnostic, dict):
        return {"status": "unavailable", "reason": "HSEM-diagnostik ikke tilgængelig."}
    incoming = diagnostic.get("planner_input")
    outgoing = diagnostic.get("planner_output")
    slots = outgoing.get("slots") if isinstance(outgoing, dict) else None
    if not isinstance(incoming, dict) or not isinstance(slots, (list, tuple)):
        return {"status": "unavailable", "reason": "HSEM-plan mangler."}

    end_limit = now + timedelta(hours=48)
    future = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        start, end = _stamp(slot.get("start")), _stamp(slot.get("end"))
        if start and end and end > now and start < end_limit:
            future.append((start, end, slot))
    future.sort(key=lambda item: item[0])
    buckets = {}
    numeric_fields = ("avg_house_consumption_kwh", "solcast_pv_estimate_kwh", "grid_import_kwh",
                      "grid_export_kwh", "batteries_charged_kwh", "batteries_discharged_kwh",
                      "ev_total_planned_load_kwh")
    planned_import_cost = 0.0
    planned_import_cost_complete = bool(future)
    battery_throughput = 0.0
    battery_throughput_complete = bool(future)
    for start, end, slot in future:
        local = start.astimezone(zone)
        key = local.replace(minute=0, second=0, microsecond=0).isoformat(timespec="minutes")
        bucket = buckets.setdefault(key, {"start": key, "interval_count": 0, "actions": set(),
                                          "values": {name: 0.0 for name in numeric_fields},
                                          "field_counts": {name: 0 for name in numeric_fields},
                                          "import_prices": [], "export_prices": [], "soc_end_pct": None})
        bucket["interval_count"] += 1
        recommendation = slot.get("recommendation")
        if isinstance(recommendation, str) and recommendation != "time_passed":
            bucket["actions"].add(recommendation)
        for field in numeric_fields:
            value = _numeric(slot.get(field))
            if value is not None:
                bucket["values"][field] += value
                bucket["field_counts"][field] += 1
        import_price = _numeric(slot.get("import_price"))
        export_price = _numeric(slot.get("export_price"))
        if import_price is not None:
            bucket["import_prices"].append(import_price)
        if export_price is not None:
            bucket["export_prices"].append(export_price)
        soc = _numeric(slot.get("estimated_battery_soc_pct"))
        if soc is not None:
            bucket["soc_end_pct"] = round(soc, 1)

        grid_import = _numeric(slot.get("grid_import_kwh"))
        if grid_import is not None and import_price is not None:
            planned_import_cost += grid_import * import_price
        else:
            planned_import_cost_complete = False
        charged = _numeric(slot.get("batteries_charged_kwh"))
        discharged = _numeric(slot.get("batteries_discharged_kwh"))
        if charged is not None and discharged is not None:
            battery_throughput += charged + discharged
        else:
            battery_throughput_complete = False

    hourly = []
    for key in sorted(buckets):
        item = buckets[key]
        row = {"start": item["start"], "interval_count": item["interval_count"],
               "actions": sorted(item["actions"]), "soc_end_pct": item["soc_end_pct"]}
        for field, value in item["values"].items():
            count = item["field_counts"][field]
            row[field] = round(value, 3) if count == item["interval_count"] else None
        row["import_price_avg_dkk_kwh"] = (round(sum(item["import_prices"]) / len(item["import_prices"]), 4)
                                            if len(item["import_prices"]) == item["interval_count"] else None)
        row["export_price_avg_dkk_kwh"] = (round(sum(item["export_prices"]) / len(item["export_prices"]), 4)
                                            if len(item["export_prices"]) == item["interval_count"] else None)
        hourly.append(row)

    horizon_start = future[0][0] if future else None
    horizon_end = max((end for _start, end, _slot in future), default=None)
    coverage_hours = (sum((end - start).total_seconds() for start, end, _slot in future) / 3600
                      if future else 0)
    quality = outgoing.get("data_quality") if isinstance(outgoing.get("data_quality"), dict) else {}
    explanatory = outgoing.get("explanation") if isinstance(outgoing.get("explanation"), dict) else {}
    cycle_cost = _numeric(incoming.get("battery_cycle_cost_per_kwh"))
    return {
        "status": "available" if future else "unavailable",
        "hsem_version": diagnostic.get("hsem_version"),
        "calculated_at": incoming.get("now_iso"),
        "captured_at": diagnostic.get("dump_timestamp"),
        "native_horizon_hours": incoming.get("interval_length_hours"),
        "requested_future_hours": 48,
        "future_coverage_hours": round(coverage_hours, 2),
        "coverage_start": _local_iso(horizon_start, zone),
        "coverage_end": _local_iso(horizon_end, zone),
        "future_interval_count": len(future),
        "plan_quality": quality,
        "missing_inputs": (outgoing.get("missing_inputs", []) or [])[:20],
        "warnings": (outgoing.get("warnings", []) or [])[:5],
        "explanation": explanatory.get("summary"),
        "hours": hourly,
        "planned_import_cost_kr_estimate": round(planned_import_cost, 2) if planned_import_cost_complete else None,
        "planned_import_cost_status": "complete_plan_estimate" if planned_import_cost_complete else "incomplete_price_or_import_data",
        "battery_cycle_cost_kr_estimate": (round(battery_throughput * cycle_cost, 2)
                                          if battery_throughput_complete and cycle_cost is not None else None),
        "battery_throughput_kwh": round(battery_throughput, 3) if battery_throughput_complete else None,
        "battery_cycle_cost_basis_kr_per_kwh_throughput": cycle_cost,
        "sale_revenue_estimate": None,
        "sale_revenue_status": "not_calculated_settlement_basis_not_verified",
    }


def _state_summary(get_state, entity_id, now):
    state = get_state(entity_id)
    if state is None:
        return {"status": "entity_missing"}
    value = state.state if isinstance(state.state, (str, int, float, bool)) else None
    updated = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    age = None
    if isinstance(updated, datetime) and updated.tzinfo is not None:
        age = max(0, int((now - updated.astimezone(timezone.utc)).total_seconds()))
    attrs = getattr(state, "attributes", {}) or {}
    result = {"state": value, "age_seconds": age}
    for key in ("unit_of_measurement", "degraded_mode", "data_quality", "apply_status",
                "failed_entities", "last_poll", "stale", "includes_vat", "includes_tariffs"):
        item = attrs.get(key)
        if isinstance(item, (str, int, float, bool, list, dict)):
            normalized, issue = normalize_json(item, f"$.{key}")
            if issue is None:
                result[key] = normalized
    return result


def build_deep_snapshot(hourly_statistics, daily_statistics, diagnostic, get_state,
                        now, timezone_name):
    zone = ZoneInfo(timezone_name)
    history = historical_summary(hourly_statistics, daily_statistics, now, zone)
    hsem = hsem_summary(diagnostic, now, zone)
    hsem_quality = hsem.get("plan_quality", {})
    state_ids = (
        "sensor.hsem_last_updated_sensor", "sensor.hsem_applier_status_sensor",
        "sensor.hsem_workingmode_sensor", "sensor.batteries_state_of_capacity",
        "sensor.power_meter_active_power", "sensor.inverter_input_power",
        "sensor.inverter_input_power_2", "sensor.batteries_charge_discharge_power",
        "sensor.solcast_pv_forecast_forecast_today", "sensor.solcast_pv_forecast_forecast_tomorrow",
        "sensor.open_spot_forecast_dk2_price_forecast_ml",
    )
    states = {entity_id: _state_summary(get_state, entity_id, now) for entity_id in state_ids}
    return {
        "generated_at": _local_iso(now, zone),
        "system_scope": "read_only_advice",
        "history": history,
        "hsem_plan_and_forecast": hsem,
        "current_system_and_data_status": states,
        "overall_data_status": {
            "hsem_plan": hsem.get("status"),
            "hsem_plan_complete": hsem_quality.get("is_complete") if isinstance(hsem_quality, dict) else None,
            "recorder_30d_days_available": history["last_30d"]["metrics"]["grid_import"]["coverage"]["recorded_days"],
            "recorder_30d_days_expected": 30,
        },
    }


class DeepAnalysisRuntime:
    """Owns one independent daily/manual AI analysis and keeps the last good text."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.store = Store(hass, 1, STORAGE_KEY)
        self.http = async_get_clientsession(hass)
        self.zone = ZoneInfo(hass.config.time_zone)
        self.last_success = None
        self.status = "starting"
        self.last_error = None
        self.scheduled_day = None
        self.unsubscribe = None
        self.lock = asyncio.Lock()

    async def async_start(self):
        saved = await self.store.async_load() or {}
        self.last_success = saved.get("last_success") if isinstance(saved.get("last_success"), dict) else None
        self.last_error = saved.get("last_error") if isinstance(saved.get("last_error"), str) else None
        self.scheduled_day = saved.get("scheduled_day") if isinstance(saved.get("scheduled_day"), str) else None
        self.status = saved.get("status") or ("ready" if self.last_success else "waiting_for_first_analysis")
        self.unsubscribe = async_track_time_change(
            self.hass, self._scheduled_analysis, hour=DAILY_ANALYSIS_HOUR, minute=0, second=0)
        self.hass.services.async_register(DOMAIN, "generate_deep_analysis", self.async_manual_generate)

    async def async_stop(self):
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        if self.hass.services.has_service(DOMAIN, "generate_deep_analysis"):
            self.hass.services.async_remove(DOMAIN, "generate_deep_analysis")

    def _scheduled_analysis(self, now):
        day = now.date().isoformat()
        if self.scheduled_day == day or self.lock.locked():
            return
        self.scheduled_day = day
        self.hass.async_create_task(self._run_scheduled())

    async def _run_scheduled(self):
        await self._save()
        await self.async_generate("scheduled_07")

    async def async_manual_generate(self, call):
        await self.async_generate("manual")

    def _api_key(self):
        options = self.entry.options
        return options.get("api_key") if "api_key" in options else self.entry.data.get("api_key")

    async def _snapshot(self, now):
        zone = self.zone
        utc_hour_end = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        hourly_start = utc_hour_end - timedelta(hours=24)
        local_today = now.astimezone(zone).date()
        day_end = datetime.combine(local_today, time.min, tzinfo=zone)
        day_start = datetime.combine(local_today - timedelta(days=30), time.min, tzinfo=zone)
        hsem_task = self.hass.services.async_call(
            HSEM, EXPORT, {"write_file": False}, blocking=True, return_response=True)
        hourly_task = self.hass.services.async_call(
            "recorder", "get_statistics", {
                "start_time": hourly_start.isoformat(), "end_time": utc_hour_end.isoformat(),
                "statistic_ids": list(ALL_STATISTICS), "period": "hour", "types": STATISTIC_TYPES,
            }, blocking=True, return_response=True)
        daily_task = self.hass.services.async_call(
            "recorder", "get_statistics", {
                "start_time": day_start.isoformat(), "end_time": day_end.isoformat(),
                "statistic_ids": list(ALL_STATISTICS), "period": "day", "types": STATISTIC_TYPES,
            }, blocking=True, return_response=True)
        gathered = await asyncio.gather(hsem_task, hourly_task, daily_task, return_exceptions=True)
        if any(isinstance(result, asyncio.CancelledError) for result in gathered):
            raise asyncio.CancelledError
        diagnostic = gathered[0] if not isinstance(gathered[0], BaseException) else None
        hourly = _stats_payload(gathered[1]) if not isinstance(gathered[1], BaseException) else {}
        daily = _stats_payload(gathered[2]) if not isinstance(gathered[2], BaseException) else {}
        if isinstance(gathered[0], BaseException):
            LOG.info("AEA deep analysis HSEM snapshot unavailable (%s)", type(gathered[0]).__name__)
        if isinstance(gathered[1], BaseException):
            LOG.info("AEA deep analysis hourly Recorder statistics unavailable (%s)", type(gathered[1]).__name__)
        if isinstance(gathered[2], BaseException):
            LOG.info("AEA deep analysis daily Recorder statistics unavailable (%s)", type(gathered[2]).__name__)
        if isinstance(diagnostic, dict) and isinstance(diagnostic.get("response"), dict):
            diagnostic = diagnostic["response"]
        snapshot = build_deep_snapshot(hourly, daily, diagnostic, self.hass.states.get,
                                       now, self.hass.config.time_zone)
        json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return snapshot

    async def async_generate(self, reason):
        if self.lock.locked():
            return
        async with self.lock:
            api_key = self._api_key()
            if not api_key:
                self.status = "api_key_missing"
                self.last_error = "OpenAI-nøgle mangler. Seneste analyse vises fortsat."
                await self._save()
                self._notify()
                return
            self.status = "running"
            self.last_error = None
            await self._save()
            self._notify()
            try:
                snapshot = await self._snapshot(utc_now())
            except Exception as err:
                self.status = "data_snapshot_error"
                self.last_error = "Data kunne ikke samles. Seneste analyse vises fortsat."
                LOG.warning("AEA deep analysis snapshot failed (%s)", type(err).__name__)
                await self._save()
                self._notify()
                return
            try:
                response = await request_analysis(
                    self.http, api_key, MODEL_ID, snapshot,
                    instructions=DEEP_INSTRUCTIONS, max_output_tokens=1400)
            except OpenAIRequestError as err:
                self.status = err.code
                self.last_error = "AI-analysen kunne ikke opdateres. Seneste analyse vises fortsat."
                LOG.warning("AEA deep analysis request failed (%s)", err.code)
                await self._save()
                self._notify()
                return
            except Exception as err:
                self.status = "analysis_error"
                self.last_error = "AI-analysen kunne ikke opdateres. Seneste analyse vises fortsat."
                LOG.error("AEA deep analysis failed (%s)", type(err).__name__)
                await self._save()
                self._notify()
                return

            self.last_success = {
                "analysis": response["text"], "generated_at": utc_now().isoformat(),
                "model": MODEL_ID, "reason": reason, "response_id": response.get("response_id"),
                "usage": response.get("usage", {}), "history_quality": snapshot["overall_data_status"],
                "plan_quality": snapshot["hsem_plan_and_forecast"].get("plan_quality"),
                "advisor_version": "1.5.1",
            }
            if reason == "scheduled_07":
                self.scheduled_day = utc_now().astimezone(self.zone).date().isoformat()
            self.status = "fresh"
            self.last_error = None
            await self._save()
            self._notify()

    async def _save(self):
        await self.store.async_save({"last_success": self.last_success, "last_error": self.last_error,
                                     "status": self.status, "scheduled_day": self.scheduled_day})

    def _notify(self):
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def view(self):
        success = self.last_success
        return {"status": self.status, "last_error": self.last_error, "last_success": success,
                "analysis": success.get("analysis") if success else None,
                "generated_at": success.get("generated_at") if success else None}
