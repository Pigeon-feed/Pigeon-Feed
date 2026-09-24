import json
from pathlib import Path

from src.pipeline.occupation_library_contract import library_keys


def test_golden_library_keys_match_bot_contract():
    rows = json.loads((Path(__file__).parents[2] / "fixtures" /
                       "occupation_library_keys.json").read_text(encoding="utf-8"))
    for row in rows:
        keys = library_keys(row["input"])
        assert keys["library_key"] == row["library_key"]
        assert keys["structural_key"] == row["structural_key"]
        reordered = {**row["input"],
                     "role_evidence_units": list(reversed(row["input"]["role_evidence_units"]))}
        assert library_keys(reordered)["structural_key"] == row["structural_key"]
