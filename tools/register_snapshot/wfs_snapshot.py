#!/usr/bin/env python3
"""Dated full snapshot of one WFS 2.0 layer to gzipped NDJSON (standard library only).

    python3 wfs_snapshot.py --url <wfs endpoint> --layer ms:Antennes_Groepen --out <dir> [--page 1000]

Writes ``<out>/<layer>-<date>.ndjson.gz`` (one JSON object per feature: attributes as strings
as served, geometry as GML text if present) and ``<...>.meta.json`` (URL, layer, time, count,
sha256). Fetches the whole layer page by page (STARTINDEX), never a bounding box: snapshots are
reproducible and do not reveal areas of interest to the service.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

WFS = "{http://www.opengis.net/wfs/2.0}"


def fetch(url: str, retries: int = 5) -> bytes:
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "wfs-snapshot"}),
                                        timeout=120) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 - network errors: retry with backoff
            if i == retries - 1:
                raise
            print(f"retry {i + 1}: {e}", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise RuntimeError("unreachable")


def features(xml: bytes):
    root = ET.fromstring(xml)
    for member in root.iter(f"{WFS}member"):
        for feat in member:
            row = {}
            for child in feat:
                name = child.tag.split("}", 1)[-1]
                if len(child):  # geometry or nested: keep the GML text
                    row[name] = ET.tostring(child[0], encoding="unicode")
                else:
                    row[name] = child.text
            yield row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--layer", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--page", type=int, default=1000)
    ap.add_argument("--pause", type=float, default=0.5, help="seconds between requests")
    a = ap.parse_args()

    started = datetime.now(timezone.utc)
    stem = f"{a.layer.split(':')[-1].lower()}-{started.date().isoformat()}"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    data = out / f"{stem}.ndjson.gz"
    base = a.url.split("?", 1)[0]
    n = 0
    with gzip.open(data.with_suffix(".part"), "wt", encoding="utf-8") as f:
        start = 0
        while True:
            q = urllib.parse.urlencode({"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
                                        "TYPENAMES": a.layer, "COUNT": a.page, "STARTINDEX": start})
            rows = list(features(fetch(f"{base}?{q}")))
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
            n += len(rows)
            print(f"\r{n} features", end="", file=sys.stderr, flush=True)
            if len(rows) < a.page:
                break
            start += a.page
            time.sleep(a.pause)
    data.with_suffix(".part").rename(data)
    print(file=sys.stderr)
    meta = {"url": base, "layer": a.layer, "started": started.isoformat(),
            "finished": datetime.now(timezone.utc).isoformat(), "features": n, "page": a.page,
            "sha256": hashlib.sha256(data.read_bytes()).hexdigest(), "file": data.name}
    (out / f"{stem}.meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    print(json.dumps(meta))
    return 0


if __name__ == "__main__":
    sys.exit(main())
