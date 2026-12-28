"""One bounded writer and passive observation logic, independent of HA imports."""
import asyncio
from collections import Counter, deque
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
import logging
from math import isfinite
import re
import sqlite3
from zoneinfo import ZoneInfo

from .archive import canonical
from .const import APPLIER, HEARTBEAT, OVERRIDES, REGISTERS, SOLCAST_POLL, SOURCES, WORK_MODE
from .quality import Measurements, aware, iso, number, source_record
from .store import Store

LOG = logging.getLogger(__name__)
MAX_PENDING = 64
MAX_BATCH = 12
MAX_SOURCE = 128 * 1024
MAX_DIAGNOSTIC = 2 * 1024**2
QUEUE_AGE = 135
PLAN_FIELDS = ("recommendation", "batteries_charged_kwh", "batteries_discharged_kwh",
               "estimated_battery_soc_pct")
NATIVE_FIELDS = ("hsem_version", "dump_timestamp", "planner_input", "planner_output")


def own_state(state, attributes=()):
    if state is None:
        return None
    return {
        "entity_id": state.entity_id, "state": state.state,
        "last_updated": iso(state.last_updated), "last_reported": iso(getattr(state, "last_reported", None)),
        "context": {"id": getattr(state.context, "id", None),
                    "parent_id": getattr(state.context, "parent_id", None)},
        "attributes": {field: state.attributes[field] for field in attributes
                       if field in state.attributes},
    }


def material_change(old, new, now):
    if old is None or new is None or new.state in ("unknown", "unavailable"):
        return False
    start = now.astimezone(timezone.utc)
    finish = start + timedelta(hours=12)

    def relevant(state):
        series = state.attributes.get("hourly_recommendations", ())
        if not isinstance(series, (list, tuple)):
            return {}
        by_slot = {}
        for item in series[:200]:
            if not isinstance(item, dict):
                continue
            at = aware(item.get("start"))
            if at is not None and start <= at < finish:
                by_slot[at.astimezone(timezone.utc)] = tuple(item.get(k) for k in PLAN_FIELDS)
        return by_slot

    a, b = relevant(old), relevant(new)
    changes, energy, largest_soc = 0, 0.0, 0.0
    for at in a.keys() & b.keys():
        x, y = a[at], b[at]
        changes += x[0] != y[0]
        for j in (1, 2, 3):
            previous, current = number(x[j]), number(y[j])
            if previous is None or current is None:
                continue
            difference = abs(current - previous)
            if j == 3:
                largest_soc = max(largest_soc, difference)
            else:
                energy += difference
    return changes >= 2 or energy >= 1.5 or largest_soc >= 5


def utc_now():
    return datetime.now(timezone.utc)


def normalize_json(value, path="$", depth=0):
    """Convert common HA-native values and locate unsupported values without logging data."""
    if depth > 24:
        return None, (path, "maximum_depth", type(value).__name__)
    if value is None or isinstance(value, (str, bool, int)):
        return value, None
    if isinstance(value, float):
        return (value, None) if isfinite(value) else (None, (path, "non_finite", "float"))
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(), None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, (path, "non_finite", "Decimal")
        return str(value), None
    if isinstance(value, Enum):
        return normalize_json(value.value, path, depth + 1)
    if isinstance(value, dict):
        clean = {}
        for key, child in value.items():
            if not isinstance(key, str):
                return None, (f"{path}.<key>", "non_string_key", type(key).__name__)
            safe_key = key if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", key) else "<key>"
            clean_value, issue = normalize_json(child, f"{path}.{safe_key}", depth + 1)
            if issue:
                return None, issue
            clean[key] = clean_value
        return clean, None
    if isinstance(value, (list, tuple)):
        clean = []
        for index, child in enumerate(value):
            clean_value, issue = normalize_json(child, f"{path}[{index}]", depth + 1)
            if issue:
                return None, issue
            clean.append(clean_value)
        return clean, None
    return None, (path, "unsupported_type", type(value).__name__)


def _issue_path(issue):
    return {"field": issue[0][:160],
            "detail": f"reason={issue[1][:60]};type={issue[2][:60]}"}


class Collector:
    def __init__(self, store: Store, execute, get_state, diagnostics, timezone_name, clock=utc_now):
        self.store = store
        self.execute = execute
        self.get_state = get_state
        self.diagnostics = diagnostics
        self.zone = ZoneInfo(timezone_name)
        self.clock = clock
        self.queue = deque()
        self.plan_pending = False
        self.wake = asyncio.Event()
        self.writable = asyncio.Event()
        self.writable.set()
        self.lock = asyncio.Lock()
        self.accepting = True
        self.measurements = Measurements()
        self.losses = Counter()
        self.last_source_state = {}
        self.last_log = {}

    def issue(self, reason, *, source=None, field=None, detail=None):
        self.losses[reason] += 1
        now = self.clock()
        key = (reason, source, field)
        prior = self.last_log.get(key)
        if prior is None or now - prior >= timedelta(minutes=15):
            LOG.warning("AEA collector issue code=%s source=%s field=%s detail=%s count=%d",
                        reason[:80], (source or "unspecified")[:100], (field or "unspecified")[:160],
                        (detail or "unspecified")[:120], self.losses[reason])
            self.last_log[key] = now

    def enqueue(self, kind, at, payload, *, priority=False):
        if not self.accepting:
            return False
        if len(self.queue) >= MAX_PENDING:
            if not priority:
                self.issue("queue_full")
                return False
            for i, item in enumerate(self.queue):
                if item[0] not in {"applier", "register"}:
                    del self.queue[i]
                    if item[0] == "capture":
                        self.plan_pending = False
                    self.issue("queue_evicted")
                    break
            else:
                self.issue("queue_full_priority")
                return False
        self.queue.append((kind, at.isoformat(), payload))
        self.wake.set()
        return True

    def capture(self, at, trigger, context=None):
        if self.plan_pending:
            return
        self.plan_pending = self.enqueue("capture", at, {
            "trigger": trigger, "trigger_context_id": context,
        })

    def sample(self, at):
        complete = self.measurements.sample(at, self.get_state)
        if complete:
            self.enqueue("measurement_quarter", at, complete)

    def sources(self, at):
        for name in SOURCES:
            self.source(name, self.get_state(name), at, refresh=True)

    def source(self, name, state, at, *, refresh=False):
        # Same HA State object means no new observation. Recheck publication state at 15:00.
        hourly = at.astimezone(self.zone).replace(minute=0, second=0, microsecond=0)
        boundary = hourly if hourly.hour in (0, 15) and name.startswith("binary_sensor.") else None
        previous = self.last_source_state.get(name)
        if refresh and previous is not None and previous[0] is state and previous[1] == boundary:
            return
        record = source_record(name, state, at, self.zone.key)
        record, problem = normalize_json(record)
        if problem:
            code = "source_non_finite_value" if problem[1] == "non_finite" else "source_non_json_value"
            self.issue(code, source=name, **_issue_path(problem))
            return
        if self.enqueue("source", at, record):
            self.last_source_state[name] = (state, boundary)

    def applier(self, old, new, at):
        if new is None:
            return
        raw = new.attributes.get("last_apply_details", ())
        old_raw = old.attributes.get("last_apply_details", ()) if old else ()
        if not isinstance(raw, (tuple, list)) or not raw or (
            old is not None and raw == old_raw and new.state == old.state
            and new.attributes.get("total_writes") == old.attributes.get("total_writes")
        ):
            return
        live = own_state(new, ("total_writes",))
        details = []
        if len(raw) > 32:
            self.issue("applier_details_truncated")
        for detail in raw[:32]:
            if not isinstance(detail, dict) or not isinstance(detail.get("entity_id"), str):
                continue
            detail = {key: detail[key] for key in (
                "entity_id", "desired", "actual", "status", "attempts"
            ) if key in detail}
            if type(detail.get("attempts")) is not int:
                detail.pop("attempts", None)
            details.append(detail)
        if not details:
            return
        live["attributes"]["last_apply_details"] = details
        registers = [own_state(self.get_state(name), ("unit_of_measurement",))
                     for name in sorted({d["entity_id"] for d in details}.intersection(REGISTERS))]
        overrides = [own_state(self.get_state(name)) for name in OVERRIDES]
        payload = {
            "observed_at": at.isoformat(), "status": live,
            "registers": [item for item in registers if item is not None],
            "overrides": [item for item in overrides if item is not None],
            "provenance": {"applier_event": live["context"],
                           "applier_state_updated_at": live["last_updated"],
                           "coordinator_state_at_observation": own_state(self.get_state(HEARTBEAT)),
                           "capture_basis": "HA_state_changed_event"},
        }
        self.enqueue("applier", at, payload, priority=True)
        self.capture(at, "applier_context", live["context"]["id"])

    async def write(self, fn, *args):
        while True:
            await self.writable.wait()
            async with self.lock:
                if not self.writable.is_set():
                    continue
                work = asyncio.ensure_future(self.execute(fn, *args))
                try:
                    return await asyncio.shield(work)
                except asyncio.CancelledError:
                    # Do not let a reload start another writer while SQLite is still committing.
                    try:
                        await work
                    except Exception:
                        LOG.warning("AEA write could not finish during unload")
                    raise

    async def pause_backup(self):
        self.writable.clear()
        try:
            async with self.lock:
                # Any in-flight commit has fully closed its DELETE journal.
                pass
        except BaseException:
            self.writable.set()
            raise

    def resume_backup(self):
        self.writable.set()

    async def native(self, at, payload):
        requested = aware(at)
        now = self.clock()
        if requested is None or (now - requested).total_seconds() > QUEUE_AGE:
            self.issue("diagnostic_capture_expired")
            return None
        standard = payload["trigger"] == "quarter"
        tier = "quarter" if standard else "event"
        if not await self.write(self.store.reserve_capture, now, tier, now.astimezone(self.zone).date().isoformat()):
            return None
        try:
            async with asyncio.timeout(12):
                data = await self.diagnostics()
            if not isinstance(data, dict) or any(k not in data for k in NATIVE_FIELDS):
                self.issue("diagnostic_invalid", source="hsem", field="export_diagnostics",
                           detail="missing_required_field_or_non_object")
                return None
            required = {key: data[key] for key in NATIVE_FIELDS}
            if not isinstance(required["planner_input"], dict) or not isinstance(required["planner_output"], dict):
                self.issue("diagnostic_invalid", source="hsem", field="planner_input_or_output",
                           detail="expected_object")
                return None
            calculated = aware(required["planner_input"].get("now_iso"))
            captured = aware(required["dump_timestamp"])
            if calculated is None or captured is None or captured < calculated:
                self.issue("diagnostic_invalid", source="hsem", field="dump_timestamp",
                           detail="invalid_or_before_plan_time")
                return None
            if "apply_result" in data:
                required["apply_result"] = data["apply_result"]
            required, issue = normalize_json(required)
            if issue:
                self.issue("diagnostic_non_json_value", source="hsem", **_issue_path(issue))
                return None
            if len(canonical(required)) > MAX_DIAGNOSTIC:
                self.issue("diagnostic_invalid", source="hsem", field="export_diagnostics",
                           detail="over_2_mib_limit")
                return None
        except Exception as error:
            self.issue("diagnostic_capture_failed", source="hsem", field="export_diagnostics",
                       detail=type(error).__name__)
            return None
        return ("plan", self.clock().isoformat(), {
            **payload, "diagnostic": required,
            "native_plan_age_at_dump_s": (captured - calculated).total_seconds(),
        })

    async def flush(self, batch):
        problems = dict(self.losses)
        pending = list(batch)
        if problems:
            pending.append(("collector_health", self.clock().isoformat(), {"counters": problems}))
        if not pending:
            return
        normalized = []
        for kind, at, payload in pending:
            clean, issue = normalize_json(payload)
            if issue:
                self.issue("record_non_json_value", source=kind, **_issue_path(issue))
                continue
            normalized.append((kind, at, clean))
        pending = normalized
        if not pending:
            return
        try:
            for attempt in range(2):
                try:
                    await self.write(self.store.record, pending)
                    break
                except sqlite3.OperationalError as error:
                    if attempt or not any(token in str(error).lower() for token in ("locked", "busy")):
                        raise
                    await asyncio.sleep(1)
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.issue("archive_write_failed", source="sqlite_archive", field="record_batch",
                       detail=type(error).__name__)
            self.issue("archive_batch_not_written", source="sqlite_archive", field="record_batch")
            self.losses["archive_records_not_written"] += len(batch)
            self.last_source_state.clear()
        except sqlite3.Error:
            self.issue("archive_sqlite")
            self.losses["archive_records_not_written"] += len(batch)
            self.last_source_state.clear()
        else:
            self.losses.subtract(problems)
            self.losses += Counter()

    async def run(self):
        while self.accepting or self.queue:
            if not self.queue:
                self.wake.clear()
                await self.wake.wait()
                continue
            await self.writable.wait()
            batch = []
            for _ in range(min(MAX_BATCH, len(self.queue))):
                kind, at, payload = self.queue.popleft()
                if kind == "capture":
                    # Commit evidence before a potentially slow diagnostic read.
                    await self.flush(batch)
                    batch.clear()
                    try:
                        plan = await self.native(at, payload)
                    except (OSError, ValueError, sqlite3.Error) as error:
                        self.issue("capture_budget_" + type(error).__name__)
                        plan = None
                    finally:
                        self.plan_pending = False
                    if plan is not None:
                        batch.append(plan)
                elif kind == "source":
                    problem = self.source_problem(payload)
                    if problem is not None:
                        code = {"non_finite": "source_non_finite_value",
                                "unsupported_type": "source_non_json_value",
                                "non_string_key": "source_non_json_value",
                                "maximum_depth": "source_non_json_value",
                                "over_size_limit": "source_over_size_limit"}.get(
                                    problem["reason"], "source_invalid_value")
                        self.issue(code, source=payload.get("source", "unknown"),
                                   field=problem["field"],
                                   detail=f"reason={problem['reason']};type={problem['value_type']}")
                    else:
                        batch.append((kind, at, payload))
                else:
                    batch.append((kind, at, payload))
            await self.flush(batch)

    @staticmethod
    def source_size(payload):
        try:
            clean, issue = normalize_json(payload)
            return len(canonical(clean)) if not issue else MAX_SOURCE + 1
        except (ValueError, TypeError):
            return MAX_SOURCE + 1

    @staticmethod
    def source_problem(payload):
        clean, issue = normalize_json(payload)
        if issue:
            return {"reason": issue[1], "field": issue[0], "value_type": issue[2]}
        try:
            size = len(canonical(clean))
        except ValueError:
            return {"reason": "non_finite", "field": "$", "value_type": "float"}
        except TypeError:
            return {"reason": "unsupported_type", "field": "$", "value_type": "unknown"}
        return ({"reason": "over_size_limit", "field": "$", "value_type": "object"}
                if size > MAX_SOURCE else None)

    def stop(self):
        # During an active backup, do not release its write gate to flush.
        if self.writable.is_set():
            final = self.measurements.finish("integration_stopped")
            if final:
                self.enqueue("measurement_quarter", self.clock(), final)
        self.accepting = False
        self.wake.set()
