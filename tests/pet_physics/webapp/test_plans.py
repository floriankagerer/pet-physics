"""Tests the loading of packing plans for the web app (`pet_physics.webapp.plans`)."""

import json
import tempfile
from pathlib import Path

import pytest

from pet_physics.data_model.packing.orientation import Orientation
from pet_physics.webapp.plans import PlanFormatError, load_orders, load_plans

EXAMPLES = Path(__file__).parents[3] / "examples"


def _item(sequence: int, length: int, width: int, height: int) -> dict:
    return {
        "article": f"article-{sequence}",
        "id": f"0000{sequence}",
        "product_group": "test",
        "length/mm": length,
        "width/mm": width,
        "height/mm": height,
        "weight/kg": 5.0,
        "sequence": sequence,
    }


ORDERS = {"0001": {"item_sequence": {"1": _item(1, 600, 400, 300), "2": _item(2, 400, 300, 200), "3": _item(3, 300, 200, 100)}}}
GENPACK_PLAN = {
    "0001": {
        # deliberately not bottom-up: the loader must sort by z
        "packing_plan": [
            {"item_id": 2, "x": 0, "y": 0, "z": 300, "length": 300, "width": 400, "height": 200, "rotation": 90},
            {"item_id": 1, "x": 0, "y": 0, "z": 0, "length": 600, "width": 400, "height": 300, "rotation": 0},
        ],
        "unpacked": [3],
        "metadata": {"items_total": 3, "items_packed": 2},
    }
}


def _write(directory: Path, name: str, content: object) -> Path:
    path = directory / name
    path.write_text(json.dumps(content))
    return path


def test_genpack_plan_with_orders() -> None:
    """genpack placements become actions bottom-up, rotation 90 becomes WLH, unpacked ids become item records."""
    with tempfile.TemporaryDirectory() as tmp:
        plans = load_plans(_write(Path(tmp), "plan.json", GENPACK_PLAN), _write(Path(tmp), "orders.json", ORDERS))
    plan = plans["0001"]
    assert plan.n_items == 3
    assert [a.item.sequence for a in plan.packing_plan.actions] == [1, 2]
    assert [a.flb_coordinates.z for a in plan.packing_plan.actions] == [0, 300]
    assert Orientation(plan.packing_plan.actions[1].orientation) is Orientation.WLH
    assert Orientation(plan.packing_plan.actions[1].orientation).get_item_size(plan.packing_plan.actions[1].item) == (
        300,
        400,
        200,
    )
    assert [u["key"] for u in plan.unpacked] == ["3"]
    assert plan.metadata["items_packed"] == 2
    assert plan.top_mm == 500
    assert plan.packed_volume_mm3 == 600 * 400 * 300 + 400 * 300 * 200


def test_genpack_plan_needs_orders() -> None:
    """A genpack plan cannot be read without the order data, which holds the items."""
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(PlanFormatError):
            load_plans(_write(Path(tmp), "plan.json", GENPACK_PLAN))


def test_native_plan() -> None:
    """PET-Physics' own format is read as is, without order data."""
    plans = load_plans(EXAMPLES / "packing_plan_5-bed-bpp.json")
    assert len(plans) == 5
    first = plans["00100408"]
    assert len(first.packing_plan.actions) == first.n_items == 26
    assert first.unpacked == []


def test_native_plan_with_orders_lists_unpacked() -> None:
    """With order data, items of the order that a native plan does not place are listed as unpacked."""
    native = {"0001": [{"item": _item(1, 600, 400, 300), "flb_coordinates": [0, 0, 0], "orientation": 0}]}
    with tempfile.TemporaryDirectory() as tmp:
        plans = load_plans(_write(Path(tmp), "plan.json", native), _write(Path(tmp), "orders.json", ORDERS))
    assert plans["0001"].n_items == 3
    assert sorted(u["key"] for u in plans["0001"].unpacked) == ["2", "3"]


def test_unknown_format() -> None:
    """Anything else is rejected with a message."""
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(PlanFormatError):
            load_plans(_write(Path(tmp), "plan.json", {"0001": {"boxes": []}}))


def test_several_orders_files() -> None:
    """Order data from several files is merged, so plans of different batches can be shown together."""
    other = {"0002": {"item_sequence": {"1": _item(1, 400, 300, 200)}}}
    plan_b = {"0002": {"packing_plan": [{"item_id": 1, "x": 0, "y": 0, "z": 0, "length": 400, "width": 300, "height": 200, "rotation": 0}], "unpacked": []}}
    with tempfile.TemporaryDirectory() as tmp:
        orders = load_orders([_write(Path(tmp), "a.json", ORDERS), _write(Path(tmp), "b.json", other)])
        assert sorted(orders) == ["0001", "0002"]
        assert load_plans(_write(Path(tmp), "pa.json", GENPACK_PLAN), orders=orders)["0001"].n_items == 3
        assert load_plans(_write(Path(tmp), "pb.json", plan_b), orders=orders)["0002"].n_items == 1
    assert load_orders([]) is None
