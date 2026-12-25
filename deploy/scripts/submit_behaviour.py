#!/usr/bin/env python3
"""Submit a network-behaviour job (map or likelihood) and wait for the result.

Standard library only. Profiles default to the bundled literature priors
(services/nb-mc/src/nb_mc/profiles). Examples:

    # P(serving cell | x) map for operator 001-01 over two model areas (ensemble):
    python3 deploy/scripts/submit_behaviour.py map --area <id>=crc-covlib:LONGLEY_RICE \\
        --area <id>=crc-covlib:ITU_R_P_1812 --mcc 001 --mnc 01 --usage chat-only --pixel 50

    # likelihoods: evidence and hypotheses as JSON files (contract shapes)
    python3 deploy/scripts/submit_behaviour.py likelihood --area <id>=crc-covlib:LONGLEY_RICE \\
        --evidence ev.json --hypotheses hyps.json --usage chat-only
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROFILES = Path(__file__).resolve().parents[2] / "services" / "nb-mc" / "src" / "nb_mc" / "profiles"
IMPLEMENTATION, VERSION = "nb-mc", "0.1.0"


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
    ap.add_argument("kind", choices=["map", "likelihood"])
    ap.add_argument("--area", action="append", required=True, help="area_id=model label (repeat for an ensemble)")
    ap.add_argument("--orchestrator", default="http://127.0.0.1:8001")
    ap.add_argument("--profile", default=str(PROFILES / "literature-lte-v0.json"))
    ap.add_argument("--usage", default="chat-only", help="preset name or JSON file")
    ap.add_argument("--mcc"), ap.add_argument("--mnc")
    ap.add_argument("--record-type", choices=["voice_start", "voice_end", "sms", "data"])
    ap.add_argument("--pixel", type=float)
    ap.add_argument("--bbox", help="lon_min,lat_min,lon_max,lat_max")
    ap.add_argument("--evidence"), ap.add_argument("--hypotheses")
    ap.add_argument("--sampling", help='JSON, e.g. {"outer_draws": 20, "inner_draws": 10}')
    ap.add_argument("--name", help="human-readable label (shown in the GUI; not part of the job id)")
    ap.add_argument("--version", default=VERSION)
    ap.add_argument("--no-wait", action="store_true")
    a = ap.parse_args()

    areas = [{"area_id": s.split("=", 1)[0], "model": s.split("=", 1)[1]} for s in a.area]
    usage = json.loads(Path(a.usage).read_text()) if a.usage.endswith(".json") else \
        json.loads((PROFILES / "usage-presets.json").read_text())[a.usage]
    inputs = {"areas": areas, "profile": json.loads(Path(a.profile).read_text()), "usage": usage}
    if a.pixel:
        inputs["pixel_size_m"] = a.pixel
    if a.sampling:
        inputs["sampling"] = json.loads(a.sampling)
    if a.kind == "map":
        if not (a.mcc and a.mnc):
            sys.exit("map needs --mcc and --mnc")
        inputs.update(mcc=a.mcc, mnc=a.mnc)
        if a.record_type:
            inputs["record_type"] = a.record_type
        if a.bbox:
            v = [float(x) for x in a.bbox.split(",")]
            inputs["bbox"] = dict(zip(["lon_min", "lat_min", "lon_max", "lat_max"], v))
        jtype = "network-behaviour.map.v1"
    else:
        if not (a.evidence and a.hypotheses):
            sys.exit("likelihood needs --evidence and --hypotheses")
        inputs.update(evidence=json.loads(Path(a.evidence).read_text()),
                      hypotheses=json.loads(Path(a.hypotheses).read_text()))
        jtype = "network-behaviour.likelihood.v1"

    st = call(f"{a.orchestrator}/queue/jobs", {"implementation": IMPLEMENTATION, "version": a.version,
                                               "request": {"type": jtype, "inputs": inputs, "priority": "interactive",
                                                           **({"label": a.name} if a.name else {})}})
    jid = st["job_id"]
    print(jid, st["status"], flush=True)
    if a.no_wait:
        return
    t0 = time.time()
    while st["status"] in ("queued", "running"):
        time.sleep(5)
        st = call(f"{a.orchestrator}/queue/jobs/{jid}")
        print(f"\r{st['status']} {time.time() - t0:.0f}s", end="", flush=True)
    print()
    print(json.dumps(st.get("result") or st.get("error"), indent=1)[:6000])


if __name__ == "__main__":
    main()
