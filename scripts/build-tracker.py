#!/usr/bin/env python3
"""Package the TMS Tracker Chrome extension for download from the Broker Sheet.

Reads the version from browser-extension/manifest.json, writes ui/tms-tracker-<version>.zip,
removes older tms-tracker zips from ui/, and sets TRACKER_VERSION in ui/broker.html (which names
the download and tells people with an older version to update).

Release: bump "version" in browser-extension/manifest.json, then  python3 scripts/build-tracker.py
"""
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXT, UI = ROOT / "browser-extension", ROOT / "ui"

version = json.loads((EXT / "manifest.json").read_text())["version"]
out = UI / f"tms-tracker-{version}.zip"
for old in UI.glob("tms-tracker*.zip"):
    if old != out:
        old.unlink()
        print("removed", old.name)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted(EXT.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            z.write(f, f.name)
page = UI / "broker.html"
html, n = re.subn(r'const TRACKER_VERSION = "[^"]*";', f'const TRACKER_VERSION = "{version}";', page.read_text())
if n != 1:
    raise SystemExit("TRACKER_VERSION not found in ui/broker.html")
page.write_text(html)
print(f"built {out.relative_to(ROOT)} ({out.stat().st_size} bytes); broker.html TRACKER_VERSION = {version}")
