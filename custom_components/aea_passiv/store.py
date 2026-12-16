"""Private, transactionally written archive; all methods run off the HA loop."""
import hashlib
import os
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import archive
from .const import SITE
from .quality import quarter

SCHEMA_VERSION = 1
MAX_BYTES = 1024**3
MIN_FREE_BYTES = 256 * 1024**2
EXTRAS_PER_DAY = 12


class Store:
    def __init__(self, path, *, max_bytes=MAX_BYTES, min_free=MIN_FREE_BYTES):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.min_free = min_free

    @contextmanager
    def connect(self, *, write=True):
        if write and shutil.disk_usage(self.path.parent).free < self.min_free:
            raise OSError("aea_storage_low_free")
        mode = "rw" if write else "ro"
        uri = f"{self.path.absolute().as_uri()}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                cap = self.max_bytes // page_size
                if db.execute("PRAGMA page_count").fetchone()[0] > cap:
                    raise OSError("aea_storage_limit")
                db.execute(f"PRAGMA max_page_count={cap:d}")
                db.execute("PRAGMA synchronous=FULL")
            yield db

    def initialize(self):
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise OSError("aea_storage_symlink")
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.connect() as db:
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema not in (0, SCHEMA_VERSION):
                raise ValueError("aea_storage_schema_unsupported")
            if schema == 0 and db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                raise ValueError("aea_storage_not_owned")
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise OSError("aea_storage_journal")
            db.executescript("BEGIN IMMEDIATE;\n" + archive.SCHEMA + """
                CREATE TABLE IF NOT EXISTS capture_budget (
                    quarter_utc TEXT NOT NULL, local_day TEXT NOT NULL, tier TEXT NOT NULL,
                    PRIMARY KEY(quarter_utc, tier)
                );
                CREATE INDEX IF NOT EXISTS budget_day ON capture_budget(local_day, tier);
                CREATE TABLE IF NOT EXISTS capture_plan_seen (
                    plan_id TEXT PRIMARY KEY REFERENCES plan(id), observed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_latest (
                    site TEXT NOT NULL, topic TEXT NOT NULL, version_id TEXT NOT NULL,
                    PRIMARY KEY(site, topic)
                );
                PRAGMA user_version=1;
                COMMIT;
            """)

    def reserve_capture(self, timestamp, tier, local_day):
        window = quarter(timestamp).isoformat()
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM capture_budget WHERE quarter_utc=? AND tier=?",
                          (window, tier)).fetchone():
                return False
            if tier == "event":
                count = db.execute(
                    "SELECT count(*) FROM capture_budget WHERE local_day=? AND tier='event'",
                    (local_day,),
                ).fetchone()[0]
                if count >= EXTRAS_PER_DAY:
                    return False
            db.execute("INSERT INTO capture_budget VALUES(?,?,?)", (window, local_day, tier))
            return True

    def record(self, jobs):
        with self.connect() as db, db:
            for kind, at, payload in jobs:
                if kind == "source":
                    self._source(db, payload)
                elif kind == "plan":
                    plan_id = archive.native_plan(db, SITE, payload["diagnostic"], keep_capture=False)
                    new = db.execute(
                        "INSERT OR IGNORE INTO capture_plan_seen VALUES (?,?)",
                        (plan_id, archive.utc(at)),
                    )
                    if new.rowcount:
                        archive.observed(db, SITE, "native_plan", at, {
                            "plan_id": plan_id, "trigger": payload["trigger"],
                            "trigger_context_id": payload.get("trigger_context_id"),
                            "native_plan_age_at_dump_s": payload.get("native_plan_age_at_dump_s"),
                            "native_summary_link": "unconfirmed",
                            "native_apply_summary": payload["diagnostic"].get("apply_result"),
                        })
                elif kind == "applier":
                    archive.applier(db, SITE, payload)
                    archive.observed(db, SITE, "applier_context", at, {
                        **payload["provenance"], "plan_link_status": "unconfirmed",
                        "plan_id": None,
                    })
                else:
                    archive.observed(db, SITE, kind, at, payload)

    @staticmethod
    def _source(db, payload):
        topic = payload["topic"]
        comparable = {key: payload.get(key) for key in (*archive.SOURCE_FIELDS, "values")}
        version = hashlib.sha256(archive.canonical(comparable)).hexdigest()
        latest = db.execute("SELECT version_id FROM source_latest WHERE site=? AND topic=?",
                            (SITE, topic)).fetchone()
        if latest == (version,):
            return
        archive.ingest_source(db, SITE, payload)
        db.execute(
            "INSERT INTO source_latest VALUES(?,?,?) "
            "ON CONFLICT(site,topic) DO UPDATE SET version_id=excluded.version_id",
            (SITE, topic, version),
        )

    def check(self):
        with self.connect(write=False) as db:
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("aea_storage_integrity")
