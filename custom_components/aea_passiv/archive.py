"""AEA-02A offline ingest for observed decision, forecast and applier evidence."""
import gzip
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timezone

FORMAT = "aea-02a/evidence/1"
SOURCE_FIELDS = (
    "source", "topic", "provider_issued_at", "provider_last_poll", "provider_known_until",
    "stale", "availability", "unit",
)
CONSUMPTION = ("load_forecast_slots", "consumption_averages", "weight_1d", "weight_3d",
               "weight_7d", "weight_14d")
SCHEMA = """
CREATE TABLE IF NOT EXISTS blob (
    id TEXT PRIMARY KEY, store_format TEXT NOT NULL, payload_gzip BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS observation (
    site TEXT NOT NULL, kind TEXT NOT NULL, observed_at TEXT NOT NULL,
    point_id TEXT NOT NULL REFERENCES blob(id),
    PRIMARY KEY (site, kind, observed_at, point_id)
);
CREATE TABLE IF NOT EXISTS plan (
    id TEXT PRIMARY KEY REFERENCES blob(id), site TEXT NOT NULL,
    calculated_at TEXT NOT NULL, hsem_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_time ON plan(site, calculated_at);
CREATE TABLE IF NOT EXISTS source_version (
    id TEXT PRIMARY KEY REFERENCES blob(id), site TEXT NOT NULL, topic TEXT NOT NULL,
    first_observed_at TEXT NOT NULL, UNIQUE (site, topic, id)
);
CREATE INDEX IF NOT EXISTS source_time ON source_version(site, topic, first_observed_at);
CREATE TABLE IF NOT EXISTS source_observed (
    site TEXT NOT NULL, topic TEXT NOT NULL, observed_at TEXT NOT NULL,
    version_id TEXT NOT NULL REFERENCES source_version(id),
    PRIMARY KEY (site, topic, observed_at, version_id)
);
"""


def utc(iso):
    parsed = datetime.fromisoformat(iso)
    if parsed.utcoffset() is None:
        raise ValueError(f"Tidsstempel uden offset: {iso}")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def canonical(record):
    return json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def put(db, record):
    raw = canonical(record)
    key = "sha256:" + hashlib.sha256(raw).hexdigest()
    db.execute("INSERT OR IGNORE INTO blob VALUES (?, ?, ?)",
               (key, FORMAT, gzip.compress(raw, mtime=0)))
    return key


def get(db, key):
    row = db.execute("SELECT payload_gzip FROM blob WHERE id=?", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    raw = gzip.decompress(row[0])
    if key != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError(f"Indholdet matcher ikke {key}")
    return json.loads(raw)


def observed(db, site, kind, timestamp, point):
    key = put(db, point)
    db.execute("INSERT OR IGNORE INTO observation VALUES (?, ?, ?, ?)",
               (site, kind, utc(timestamp), key))
    return key


def partitions(data, groups):
    unused = dict(data)
    segments = {}
    for kind, fields in groups.items():
        segments[kind] = {field: unused.pop(field) for field in fields if field in unused}
    segments["other_native_fields"] = unused
    return segments


def native_plan(db, site, diagnostic, *, keep_capture=True):
    original_input = diagnostic["planner_input"]
    original_output = diagnostic["planner_output"]
    calculated = utc(original_input["now_iso"])
    captured = utc(diagnostic["dump_timestamp"])
    if captured < calculated:
        raise ValueError("Native dump ligger før den beregning, det angiver.")
    inputs = partitions(original_input, {
        "prices": ("price_points", "price_profile", "price_published_until"),
        "solar": ("solcast_slots", "solar_corrector"),
        "consumption": CONSUMPTION,
        "clock": ("now_iso", "time_zone", "interval_minutes", "interval_length_hours"),
        "effective_battery": tuple(k for k in original_input if k.startswith("battery_")),
    })
    outputs = partitions(original_output, {
        "decisions": ("slots", "charge_windows", "discharge_windows"),
        "solver": ("explanation",),
    })
    manifest = {
        "format": FORMAT, "site": site, "calculated_at": calculated,
        "hsem_version": diagnostic["hsem_version"],
        "input": {name: put(db, value) for name, value in inputs.items()},
        "output": {name: put(db, value) for name, value in outputs.items()},
    }
    plan_id = put(db, manifest)
    db.execute("INSERT OR IGNORE INTO plan VALUES (?, ?, ?, ?)",
               (plan_id, site, calculated, manifest["hsem_version"]))
    if keep_capture:
        observed(db, site, "native_plan", captured, {"plan_id": plan_id})
    if keep_capture and "apply_result" in diagnostic:
        observed(db, site, "diagnostic_apply_summary", captured, {
            "stage": "reported_applier_summary",
            "plan_link_status": "unconfirmed",
            "plan_id": None,
            "apply_result": diagnostic["apply_result"],
        })
    return plan_id


def ingest_source(db, site, source):
    stamp = utc(source["observed_at"])
    content = {field: source.get(field) for field in SOURCE_FIELDS}
    for field in ("provider_issued_at", "provider_last_poll", "provider_known_until"):
        if content[field] is not None:
            content[field] = utc(content[field])
    content["series_id"] = put(db, source["values"])
    key = put(db, {"format": FORMAT, "site": site, **content})
    db.execute(
        """INSERT INTO source_version VALUES (?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET first_observed_at =
           min(first_observed_at, excluded.first_observed_at)""",
        (key, site, content["topic"], stamp),
    )
    db.execute("INSERT OR IGNORE INTO source_observed VALUES (?,?,?,?)",
               (site, content["topic"], stamp, key))
    state_time = source.get("source_state_updated_at")
    observed(db, site, "external_source", stamp, {
        "version_id": key,
        "source_state_updated_at": utc(state_time) if state_time else None,
        "observation_time_basis": source.get("observation_time_basis"),
    })
    return key


def plan_sources(db, site, calculated_at):
    """External observations are eligible context, never a claim of HSEM use."""
    rows = db.execute(
        """SELECT s.version_id, s.topic, s.observed_at, v.first_observed_at
           FROM source_observed s JOIN source_version v ON s.version_id=v.id
           WHERE s.site=? AND s.observed_at<=?
           ORDER BY s.observed_at DESC, s.version_id""",
        (site, calculated_at),
    )
    eligible = {}
    for key, topic, seen_at, first_observed in rows:
        if topic in eligible and eligible[topic]["matched_observed_at"] != seen_at:
            continue
        data = get(db, key)
        provider_times = (data.get("provider_issued_at"), data.get("provider_last_poll"))
        if any(value and value > calculated_at for value in provider_times):
            continue
        if topic in eligible:
            existing = eligible[topic]
            if existing["usage"] != "ambiguous_same_observation_time":
                eligible[topic] = {
                    "usage": "ambiguous_same_observation_time",
                    "candidate_ids": [existing["version_id"]],
                    "matched_observed_at": seen_at,
                }
            eligible[topic]["candidate_ids"].append(key)
        else:
            eligible[topic] = {
                "version_id": key, "first_observed_at": first_observed, "matched_observed_at": seen_at,
                "availability": data["availability"], "stale": data["stale"],
                "usage": "available_context_only",
            }
    return eligible


def applier(db, site, event):
    """This observer has no controller-provided revision correlation token."""
    status = event["status"]
    register_by_id = {register["entity_id"]: register for register in event["registers"]}
    ids = []
    seen_at = utc(event["observed_at"])
    if utc(status["last_updated"]) > seen_at:
        raise ValueError("Applier-tilstanden ligger efter observationen.")
    for index, detail in enumerate(status.get("attributes", {}).get("last_apply_details", [])):
        entity = detail["entity_id"]
        actual = detail.get("actual")
        wanted = detail.get("desired")
        readback = detail.get("status") == "ok" and actual is not None and actual == wanted
        context = status.get("context", {}).get("id")
        key = observed(db, site, "applier_detail", status["last_updated"], {
            "event_key": {"entity": status["entity_id"], "context_id": context, "index": index},
            "native_summary_status": status["state"],
            "requested_value": wanted,
            "register_value_reported_by_applier": actual,
            "attempts": detail.get("attempts"),
            "status": detail.get("status"),
            "output_entity": entity,
            "transmission_evidence": "attempt_reported_by_hsem" if (detail.get("attempts") or 0) > 0 else
                                     "no_transport_evidence",
            "confirmation": "confirmed_by_applier_readback" if readback else "unconfirmed",
            "plan_id": None,
            "plan_link_status": "unconfirmed",
            "reason": "no_shared_producer_plan_revision",
        })
        ids.append(key)
        register = register_by_id.get(entity)
        if register is not None:
            observed(db, site, "register_observation", event["observed_at"], register)
    for override in event.get("overrides", []):
        observed(db, site, "manual_override_observation", event["observed_at"], override)
    return ids


def parts(db, parts_map):
    out = {}
    for key in parts_map.values():
        selected = get(db, key)
        if set(out).intersection(selected):
            raise ValueError("Overlappende felter ved rekonstruktion.")
        out.update(selected)
    return out


def describe_plan(db, plan_id):
    manifest = get(db, plan_id)
    incoming = parts(db, manifest["input"])
    outgoing = parts(db, manifest["output"])
    prices = incoming.get("price_points", [])
    slots = outgoing.get("slots", [])
    missing_sentinels = [s for s in slots if s.get("recommendation") == "missing_input_entities"]
    missing_price_coverage = len(prices) != len(slots) or any(
        any(type(point.get(side)) not in (int, float) or not math.isfinite(point[side])
            for side in ("import_price", "export_price")) for point in prices
    )
    return {"plan_id": plan_id, "manifest": manifest,
            "native_input": incoming, "native_output": outgoing,
            "price_coverage": {
                "plan_slot_count": len(slots), "native_price_point_count": len(prices),
                "native_price_day_offsets": sorted({p["day_offset"] for p in prices}),
                "native_missing_input_slot_count": len(missing_sentinels),
                "review_required": missing_price_coverage,
            },
            "external_context": plan_sources(db, manifest["site"], manifest["calculated_at"])}

