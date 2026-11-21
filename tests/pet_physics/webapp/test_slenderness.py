"""Tests the slenderness verdicts the web app gets from genpack's checker (`pet_physics.webapp.slenderness`)."""

import stat
import tempfile
from pathlib import Path

import pytest

from pet_physics.data_model.packing.action import Action
from pet_physics.data_model.packing.packing_plan import PackingPlan
from pet_physics.webapp.plans import OrderPlan
from pet_physics.webapp.slenderness import SlendernessError, check_slenderness

# Stands in for genpack's check_plan: reports box 1 as failing only without leaning inwards, box 2 as failing either
# way, and checks that the plan it is handed is in genpack's format.
FAKE_CHECKER = """#!/usr/bin/env python3
import json, sys
orders, plan, flag, out = sys.argv[1:5]
assert flag == "--slenderness-out"
items = json.load(open(orders))["order"]["item_sequence"]
placements = json.load(open(plan))["order"]["packing_plan"]
assert [p["item_id"] for p in placements] == [1, 2] and placements[1]["rotation"] == 90
assert items["2"]["length/mm"] == 400
json.dump({"order": {"limit": 4, "failing": [1, 2], "failing_lean_inward": [2]}}, open(out, "w"))
"""


def _order() -> OrderPlan:
    def item(sequence: int, length: int, width: int, height: int) -> dict:
        return {
            "article": f"article-{sequence}", "id": f"0000{sequence}", "product_group": "test", "length/mm": length,
            "width/mm": width, "height/mm": height, "weight/kg": 5.0, "sequence": sequence,
        }  # fmt: skip

    actions = [
        Action.from_dict({"item": item(1, 600, 400, 300), "orientation": 0, "flb_coordinates": [0, 0, 0]}),
        Action.from_dict({"item": item(2, 400, 300, 200), "orientation": 1, "flb_coordinates": [0, 0, 300]}),
    ]
    return OrderPlan(id="0001", packing_plan=PackingPlan(id="0001", actions=actions), n_items=2)


def _executable(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_verdicts_from_the_checker() -> None:
    """The plan goes to the checker in genpack's format and its answer becomes one verdict per box."""
    with tempfile.TemporaryDirectory() as tmp:
        checker = _executable(Path(tmp), "check_plan", FAKE_CHECKER)
        assert check_slenderness(checker, _order()) == {"limit": 4, "boxes": ["inward", "fails"]}


def test_failing_checker() -> None:
    """A checker that fails, or is missing, is reported as an error."""
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(SlendernessError):
            check_slenderness(_executable(Path(tmp), "broken", "#!/bin/sh\nexit 3\n"), _order())
        with pytest.raises(SlendernessError):
            check_slenderness(Path(tmp) / "missing", _order())
