#!/usr/bin/env python3
"""Build a reproducible ZIP containing only the versioned HA integration."""
import argparse
import hashlib
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "aea_passiv"

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    version = parser.parse_args().version
    manifest = COMPONENT / "manifest.json"
    import json
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data.get("domain") != "aea_passiv" or data.get("version") != version:
        parser.error("--version must match aea_passiv/manifest.json")
    output = ROOT / "dist" / f"aea_passiv-{version}.zip"
    output.parent.mkdir(exist_ok=True)
    files = sorted(p for p in COMPONENT.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            info = zipfile.ZipInfo(relative, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print(f"{output.relative_to(ROOT)}  sha256:{digest}")

if __name__ == "__main__":
    main()
