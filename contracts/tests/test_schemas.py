from pathlib import Path

from ns_contracts.export import schemas

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


def test_checked_in_schemas_are_current():
    expected = schemas()
    stale = [name for name, text in expected.items() if not (SCHEMA_DIR / name).is_file() or (SCHEMA_DIR / name).read_text() != text]
    extra = sorted(p.name for p in SCHEMA_DIR.glob("*.json") if p.name not in expected)
    assert not stale and not extra, f"run `python -m ns_contracts.export`; stale={stale} extra={extra}"
