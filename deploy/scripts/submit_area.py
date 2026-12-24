#!/usr/bin/env python3
"""Submit an area simulation from a cell list (sites + cells JSON) and follow its progress.

Standard library only, so it runs on any host that reaches the orchestrator:

    python3 deploy/scripts/submit_area.py cells.truth.json --name ypenburg-r5km \
        --orchestrator http://127.0.0.1:8001 --implementation crc-covlib --pixel 25 --range 5000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def call(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code} {url}: {e.read().decode()[:2000]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cells", help="JSON with 'sites' and 'cells' (contract shapes)")
    ap.add_argument("--name", required=True)
    ap.add_argument("--orchestrator", default="http://127.0.0.1:8001")
    ap.add_argument("--implementation", default="crc-covlib")
    ap.add_argument("--pixel", type=float, default=25.0)
    ap.add_argument("--range", type=float, default=5000.0)
    ap.add_argument("--model", default="LONGLEY_RICE")
    ap.add_argument("--no-wait", action="store_true")
    a = ap.parse_args()

    d = json.load(open(a.cells))
    body = {"name": a.name, "sites": d["sites"], "cells": d["cells"], "implementation": a.implementation,
            "pixel_size_m": a.pixel, "max_range_m": a.range, "options": {"model": a.model}}
    st = call(f"{a.orchestrator}/areas", body)
    print(json.dumps(st["plan"], indent=1))
    t0 = time.time()
    while not a.no_wait:
        st = call(f"{a.orchestrator}/areas/{st['area_id']}")
        jobs = st["jobs"]
        print(f"{time.time() - t0:7.0f} s  {jobs}", flush=True)
        if not set(jobs) - {"done", "failed", "cancelled"}:
            break
        time.sleep(30)
    print(st["area_id"])


if __name__ == "__main__":
    main()
