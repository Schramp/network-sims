"""Export JSON Schema files: ``python -m ns_contracts.export [out_dir]``.

The generated files are checked in (contracts/schemas/); a test fails when they
are out of date, so non-Python components can rely on them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import BaseModel

from . import artefacts, behaviour, cells, geodata, grid, jobs, propagation
from .version import CONTRACT_VERSION

TOP_LEVEL: dict[str, type[BaseModel]] = {
    "Position": grid.Position,
    "GridSpec": grid.GridSpec,
    "Extent": grid.Extent,
    "ArtefactRef": artefacts.ArtefactRef,
    "RasterMeta": artefacts.RasterMeta,
    "Provenance": artefacts.Provenance,
    "Site": cells.Site,
    "Cell": cells.Cell,
    "TerrainDataset": geodata.TerrainDataset,
    "TerrainViewRecipe": geodata.TerrainViewRecipe,
    "TerrainViewRef": geodata.TerrainViewRef,
    "JobRequest": jobs.JobRequest,
    "JobState": jobs.JobState,
    "ComponentInfo": jobs.ComponentInfo,
    "ClaimRequest": jobs.ClaimRequest,
    "Lease": jobs.Lease,
    "Heartbeat": jobs.Heartbeat,
    "Completion": jobs.Completion,
    "PropagationInputs": propagation.PropagationInputs,
    "StatisticsProfile": behaviour.StatisticsProfile,
    "UsageProfile": behaviour.UsageProfile,
    "Hypothesis": behaviour.Hypothesis,
    "Evidence": behaviour.Evidence,
    "BehaviourMapInputs": behaviour.BehaviourMapInputs,
    "LikelihoodInputs": behaviour.LikelihoodInputs,
}


def schemas() -> dict[str, str]:
    out = {}
    for name, model in TOP_LEVEL.items():
        schema = model.model_json_schema(mode="validation")
        schema["$id"] = f"https://github.com/Schramp/network-sims/contracts/{CONTRACT_VERSION}/{name}.json"
        out[f"{name}.json"] = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    return out


def main(argv: list[str]) -> int:
    out_dir = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2] / "schemas"
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, text in schemas().items():
        (out_dir / fname).write_text(text)
    print(f"wrote {len(TOP_LEVEL)} schemas to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
