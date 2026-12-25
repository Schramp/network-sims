"""Inventory of LteRecord fields per schema version in a Network Survey NDJSON export.

Per version: record count, first / last device time, and per field the share of records that have
it and the JSON types seen (with an example value for non-identifying numeric fields). Identifying
fields (device, mission, position) are reported by presence and type only.

Usage: python3 schema_survey.py survey.json > survey_schema.txt
"""

import collections
import json
import sys

PRIVATE = {"deviceSerialNumber", "deviceName", "missionId", "latitude", "longitude", "altitude"}

count = collections.Counter()
span: dict = {}
fields: dict = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
example: dict = collections.defaultdict(dict)
top = collections.defaultdict(collections.Counter)
for line in open(sys.argv[1], "rb"):
    if b'"LteRecord"' not in line:
        continue
    try:
        r = json.loads(line)
    except ValueError:
        continue
    v = str(r.get("version"))
    count[v] += 1
    for k in r:
        top[v][k] += 1
    d = r.get("data", {})
    t = d.get("deviceTime")
    if t:
        lo, hi = span.get(v, (t, t))
        span[v] = (min(lo, t), max(hi, t))
    for k, val in d.items():
        fields[v][k][type(val).__name__] += 1
        if k not in PRIVATE and k not in example[v] and val is not None:
            example[v][k] = val
for v in sorted(count, key=lambda s: [int(p) if p.isdigit() else p for p in s.split(".")]):
    print(f"== version {v}: {count[v]} LteRecords, {span.get(v)}; top-level keys {dict(top[v])}")
    for k in sorted(fields[v]):
        n = sum(fields[v][k].values())
        print(f"   {k:22s} {n / count[v]:6.1%}  {dict(fields[v][k])}  e.g. {example[v].get(k, '-') if k not in PRIVATE else '(private)'}")
