"""Asks genpack's plan checker which boxes of a plan break its limit on slender free-standing stacks.

genpack (the packer whose plans the web app shows) lets a stack stand free only if it is at most N times as tall as its
narrow side (N = 4); a more slender one must be held by adjacent stacks on every side it would fall to. The rule is
genpack's, with its model of shared loads and bracing, so the web app does not restate it: it hands the plan to
genpack's `check_plan` tool (`--slenderness-checker`) and reads the verdict back. Nothing is read from the plan file,
so the verdict always reflects the checker in use.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from pet_physics.data_model.packing.orientation import Orientation
from pet_physics.webapp.plans import OrderPlan

TIMEOUT_S = 60


class SlendernessError(RuntimeError):
    """Raised when the checker cannot be run or its answer cannot be read."""


def check_slenderness(checker: Path, order: OrderPlan) -> dict:
    """Runs genpack's checker on an order's plan.

    Args:
        checker: genpack's `check_plan` executable.
        order: The plan to check.

    Returns:
        `{"limit": N, "boxes": [...], "columns": [...], "column_max_run": K}`. `boxes` has one verdict per action of
        the plan, in order: `"fails"` (the stack from this box up is too slender to stand free and nothing holds it,
        even if stacks may lean towards the middle of the pallet), `"inward"` (it fails only if leaning inwards is not
        allowed) or `"ok"`. `columns` says per action whether the box fails genpack's column rule (it stands in a
        run of boxes stacked one on one that is too slender and that nothing holds; if K > 0, also in any run of
        more than K boxes); it is missing if the checker does not report that rule.

    Raises:
        SlendernessError: If the checker fails or answers in an unexpected form.
    """
    actions = order.packing_plan.actions
    # The checker reads genpack's formats: items by number, placements with rotation 0 | 90.
    items = {
        str(i + 1): {
            "length/mm": action.item.length_mm,
            "width/mm": action.item.width_mm,
            "height/mm": action.item.height_mm,
            "weight/kg": action.item.weight_kg,
        }
        for i, action in enumerate(actions)
    }
    placements = [
        {
            "item_id": i + 1,
            "x": action.flb_coordinates.x,
            "y": action.flb_coordinates.y,
            "z": action.flb_coordinates.z,
            "rotation": 90 if Orientation(action.orientation) is Orientation.WLH else 0,
        }
        for i, action in enumerate(actions)
    ]
    with tempfile.TemporaryDirectory() as tmp:
        orders_path, plan_path, out_path = (Path(tmp) / name for name in ("orders.json", "plan.json", "out.json"))
        orders_path.write_text(json.dumps({"order": {"item_sequence": items}}))
        plan_path.write_text(json.dumps({"order": {"packing_plan": placements, "unpacked": []}}))
        try:
            subprocess.run(
                [str(checker), str(orders_path), str(plan_path), "--slenderness-out", str(out_path)],
                check=True,
                capture_output=True,
                timeout=TIMEOUT_S,
            )
            record = json.loads(out_path.read_text())["order"]
            failing = {int(i) for i in record["failing"]}
            failing_inward = {int(i) for i in record["failing_lean_inward"]}
            limit = record["limit"]
            columns = {int(i) for i in record["failing_columns"]} if "failing_columns" in record else None
            max_run = record.get("column_max_run")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            raise SlendernessError(f"slenderness check with '{checker}' failed: {error}") from error
    verdicts = [
        "fails" if i + 1 in failing_inward else "inward" if i + 1 in failing else "ok" for i in range(len(actions))
    ]
    result = {"limit": limit, "boxes": verdicts}
    if columns is not None:
        result["columns"] = [i + 1 in columns for i in range(len(actions))]
        result["column_max_run"] = max_run
    return result
