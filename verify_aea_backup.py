"""Verify the AEA SQLite member from a locally decrypted Home Assistant backup."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
import tarfile
import tempfile

LIMIT = 1024**3
MEMBER = "aea_passiv/archive.sqlite3"
ALLOWED = {MEMBER, "data/" + MEMBER, "config/" + MEMBER, "homeassistant/" + MEMBER}


def backup_check(backup, expected_plan=None):
    """Select one direct HA config archive and never restore anything."""
    with tempfile.TemporaryDirectory() as work:
        destination = Path(work) / "archive.sqlite3"
        matches = []
        checksum = hashlib.sha256()
        with tarfile.open(backup, "r:*") as outer:
            config_members = [item for item in outer.getmembers()
                              if item.name.removeprefix("./") in {"homeassistant.tar.gz", "homeassistant.tar"}]
            if len(config_members) != 1 or not config_members[0].isfile():
                raise ValueError("Én gyldig Home Assistant-konfigurationsdel blev ikke fundet.")
            with outer.extractfile(config_members[0]) as blob:
                try:
                    with tarfile.open(fileobj=blob, mode="r|*") as config:
                        for item in config:
                            name = item.name.removeprefix("./")
                            if name not in ALLOWED or PurePosixPath(name).is_absolute():
                                continue
                            matches.append(item)
                            if len(matches) != 1 or not item.isfile() or not (0 < item.size <= LIMIT):
                                raise ValueError("Flere arkivfiler eller en ugyldig mediefil i backupen.")
                            with config.extractfile(item) as source, destination.open("xb") as target:
                                for block in iter(lambda: source.read(1024 * 1024), b""):
                                    checksum.update(block)
                                    target.write(block)
                except tarfile.ReadError as error:
                    raise ValueError("Konfigurationsdelen kunne ikke læses som TAR. Brug en dekrypteret lokal kopi.") from error
        if not matches:
            raise ValueError("AEA-databasen findes ikke i Home Assistant-konfigurationsdelen.")
        if destination.stat().st_size != matches[0].size:
            raise ValueError("Arkivstørrelsen matcher ikke backupens metadata.")
        with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema != 1:
                raise ValueError("Ukendt AEA-databaseskema.")
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("SQLite-integritetskontrollen mislykkedes.")
            plans = db.execute("SELECT COUNT(*) FROM plan").fetchone()[0]
            return {
                "member": matches[0].name, "bytes": matches[0].size, "sha256": checksum.hexdigest(),
                "schema": schema, "integrity": "ok", "plan_count": plans,
                "source_version_count": db.execute("SELECT COUNT(*) FROM source_version").fetchone()[0],
                "applier_detail_count": db.execute(
                    "SELECT COUNT(*) FROM observation WHERE kind='applier_detail'"
                ).fetchone()[0],
                "expected_plan_found": None if expected_plan is None else bool(
                    db.execute("SELECT 1 FROM plan WHERE id=?", (expected_plan,)).fetchone()),
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("--expected-plan")
    args = parser.parse_args()
    result = backup_check(args.backup, args.expected_plan)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["plan_count"] and result["expected_plan_found"] is not False else 2)
