# cell_match

Links measured LTE cells (a `tools/survey_db` database) to public-register antennas, and optionally to the
synthetic cells generated on those antennas (`tools/synthetic_cells`). Method:
`docs/components/calibration-validation.md`, "Matching measured cells to register antennas".

- Site per eNB: register installations near the eNB's strongest measurements, scored by the median timing
  advance residual |distance − TA·78.12 m| (or the distance of the strongest records without TA), with a
  penalty for missing bands. Devices whose TA never varies are ignored for TA.
- Operator per PLMN: inferred from the operator clusters (register carrier co-occurrence) of clearly
  matched eNBs, or given with `--plmn-operator MCC-MNC=index`; sites are then chosen among that operator's
  installations, which separates operators on shared masts.
- Sector per cell: circular mean bearing of the cell's stronger records, matched to the site's register
  azimuths in that band (one cell per azimuth).
- Status per cell: `matched`, `ambiguous`, `not_in_register` (no installation within the cost limit).

The register helpers are shared with the generator (`tools/synthetic_cells/register.py`, no GDAL).
Outputs contain real cell identities and measurement-derived positions: internal, never commit them.

```sh
pip install duckdb pyyaml pyproj
python match.py --survey-db db --register antennes.ndjson.gz --groups antennes_groepen.ndjson.gz \
  --mapping ../synthetic_cells/nl-antenneregister.yaml --profile ../synthetic_cells/profile-nl-lte.yaml \
  --out match [--synthetic area.truth.json] [--area lat,lon,km]
```
