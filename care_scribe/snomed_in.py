"""SNOMED CT India drug extension codes mapped to the International Edition generic CARE's valueset holds.

vtt1 codes medicines with India brand concepts (e.g. "Dolo 650 mg oral tablet"); CARE's
system-medication valueset holds only International Edition products. A brand whose single
International parent is its generic (same ingredient, strength and form) maps to it; any other
brand has no exact generic and stays out of the map.
"""

import csv
import gzip
import json
from functools import cache
from pathlib import Path

MAP_FILE = Path(__file__).parent / "data" / "snomed_in_generic.json.gz"

# SCTID = item id + 7-digit namespace + 2-digit partition + check digit.
INDIA_NAMESPACE = "1000189"
IS_A = "116680003"
FULLY_SPECIFIED_NAME = "900000000000003001"
BRANDED_CLINICAL_DRUG = "(real clinical drug)"


def is_india_code(code: str) -> bool:
    return len(code) > 10 and code[-10:-3] == INDIA_NAMESPACE


@cache
def _generics() -> dict[str, str]:
    if not MAP_FILE.exists():
        return {}
    with gzip.open(MAP_FILE, "rt", encoding="utf-8") as f:
        return json.load(f)["generic"]


def generic_for(code: str) -> str | None:
    """The International Edition generic of an India branded clinical drug, if it has exactly one."""
    return _generics().get(code)


def _rows(path: Path):
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        next(reader)
        yield from reader


def _snapshot(folder: Path, kind: str) -> Path:
    (path,) = folder.glob(f"sct2_{kind}_Snapshot*_IN1000189_*.txt")
    return path


def build_map(folder: Path) -> dict:
    """Reads an India drug extension RF2 Snapshot folder into {"release", "generic": {brand: generic}}."""
    india = {row[0] for row in _rows(_snapshot(folder, "Concept")) if row[2] == "1"}
    branded = {
        row[4]
        for row in _rows(_snapshot(folder, "Description"))
        if row[2] == "1"
        and row[6] == FULLY_SPECIFIED_NAME
        and row[7].endswith(BRANDED_CLINICAL_DRUG)
    } & india
    parents: dict[str, set[str]] = {}
    for row in _rows(_snapshot(folder, "Relationship")):
        source, destination = row[4], row[5]
        if row[2] == "1" and row[7] == IS_A and source in branded:
            if destination not in india:
                parents.setdefault(source, set()).add(destination)
    release = _snapshot(folder, "Concept").stem.rsplit("_", 1)[-1]
    return {
        "release": release,
        "generic": {
            brand: next(iter(found))
            for brand, found in sorted(parents.items())
            if len(found) == 1
        },
    }


def write_map(mapping: dict, path: Path = MAP_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(mapping, f, separators=(",", ":"))
    _generics.cache_clear()
