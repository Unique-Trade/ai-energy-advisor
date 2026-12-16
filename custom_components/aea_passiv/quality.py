"""Conservative price publication and report quality classifications."""
from datetime import datetime, time, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .const import SOURCES, SIGNALS

UTC = timezone.utc
INVALID = {"unknown", "unavailable", None}


def aware(raw):
    try:
        value = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
        return value if value is not None and value.utcoffset() is not None else None
    except (ValueError, AttributeError, TypeError):
        return None


def iso(raw):
    value = aware(raw)
    return value.isoformat() if value is not None else None


def number(raw):
    if isinstance(raw, bool):
        return None
    try:
        n = float(raw)
        return n if isfinite(n) else None
    except (ValueError, TypeError):
        return None


def expected_prices(day, zone):
    start = datetime.combine(day, time(), zone).astimezone(UTC)
    finish = datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC)
    step = timedelta(minutes=15)
    return {start + i * step for i in range((finish - start) // step)}


def price_state(topic, state, rows, observed, timezone_name, malformed=False):
    if state is None or state in INVALID:
        return "source_unavailable"
    zone = ZoneInfo(timezone_name)
    local = observed.astimezone(zone)
    tomorrow = topic.endswith("_tomorrow")
    if malformed:
        return "data_error"
    if tomorrow and state not in {"on", "off"}:
        return "publication_status_unknown"
    if tomorrow and state == "off":
        if rows:
            return "publication_status_conflict"
        if local.hour >= 15:
            return "publication_unconfirmed_after_window"
        return "not_yet_published"
    wanted = expected_prices(local.date() + timedelta(days=int(tomorrow)), zone)
    actual = set()
    for item in rows:
        if not isinstance(item, dict):
            return "data_error"
        start = aware(item.get("start"))
        end = aware(item.get("end"))
        if start is None or end is None or number(item.get("price")) is None:
            return "data_error"
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if end - start != timedelta(minutes=15) or start in actual:
            return "data_error"
        actual.add(start)
    return "available" if wanted <= actual else "data_error"


def source_record(name, state, observed, timezone_name):
    topic, field, unit = SOURCES[name]
    attrs = state.attributes if state is not None else {}
    state_value = state.state if state is not None else None
    raw = attrs.get(field)
    malformed = raw is not None and not isinstance(raw, (tuple, list))
    rows = list(raw) if isinstance(raw, (tuple, list)) else []
    if topic.startswith("published_"):
        availability = price_state(topic, state_value, rows, observed, timezone_name, malformed)
    elif state_value in INVALID:
        availability = "source_unavailable"
    elif malformed or not rows:
        availability = "data_error"
    else:
        availability = "available"
    return {
        "source": name, "topic": topic, "observed_at": observed.isoformat(),
        "source_state_updated_at": iso(getattr(state, "last_updated", None)),
        "observation_time_basis": "ha_event_or_snapshot",
        "provider_issued_at": iso(attrs.get("generated_at")),
        "provider_last_poll": iso(attrs.get("last_poll")),
        "provider_known_until": iso(attrs.get("known_until")),
        "stale": attrs.get("stale"), "unit": unit, "availability": availability, "values": rows,
    }


def reading(state, observed, max_age=120):
    """Distinguish HA report freshness from change age; no interpolation."""
    if state is None:
        return [None, "entity_missing", None, None]
    value = number(state.state)
    reported = aware(getattr(state, "last_reported", None))
    updated = aware(state.last_updated)
    age = int((observed - reported).total_seconds()) if reported is not None else None
    lag = int((observed - updated).total_seconds()) if updated is not None else None
    if state.state == "unavailable":
        status = "source_unavailable"
    elif state.state == "unknown":
        status = "value_unknown"
    elif value is None:
        status = "invalid_value"
    elif age is None:
        status = "report_time_unknown"
    elif observed < reported:
        status = "clock_inconsistent"
    elif age >= max_age:
        status = "stale_report"
    elif updated is not None and reported > updated:
        status = "fresh_unchanged_report"
    else:
        status = "fresh_report"
    return [value, status, age, lag]


def quarter(observed):
    when = observed.astimezone(UTC)
    return when.replace(minute=when.minute // 15 * 15, second=0, microsecond=0)


class Measurements:
    """One bounded quarter of 30-second observations, stored as a single record."""
    def __init__(self):
        self.start = None
        self.rows = []

    def sample(self, observed, get_state):
        start = quarter(observed)
        finished = self.finish("quarter_closed") if self.start is not None and self.start != start else None
        self.start = start
        # The timer and an immediate startup read can share a bucket.
        offset = int((observed - start).total_seconds())
        row = [offset, [reading(get_state(key), observed) for key in SIGNALS]]
        if self.rows and self.rows[-1][0] // 30 == offset // 30:
            self.rows[-1] = row
        elif len(self.rows) < 30:
            self.rows.append(row)
        return finished

    def finish(self, reason):
        if not self.rows:
            return None
        result = {
            "quarter_start": self.start.isoformat(), "reason": reason,
            "cadence_seconds": 30, "columns": list(SIGNALS),
            "row_fields": ["offset_seconds", ["value", "quality", "report_age_s", "update_age_s"]],
            "rows": self.rows,
        }
        self.start, self.rows = None, []
        return result
