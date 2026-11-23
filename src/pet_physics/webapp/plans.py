"""Loads the packing plans the web app shows.

Two plan formats are read:

- PET-Physics' own format (see `CollectionPackingPlan.from_file`): each order id maps to its list of actions,
  `{"item": {...}, "flb_coordinates": [x, y, z], "orientation": 0 | 1}`, in packing order. The order data file is
  optional; with it, items of the order that the plan does not place are listed as unpacked.
- genpack's format: each order id maps to `{"packing_plan": [...], "unpacked": [...], "metadata": {...}}`, where a
  placement is `{"item_id", "x", "y", "z", "length", "width", "height", "rotation": 0 | 90}`. Items are referenced by
  their key in the order's `item_sequence`, so the BED-BPP order data file is required. Placements are put in a
  bottom-up order (by z, then y, then x), so that each box is teleported only after the boxes it rests on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pet_physics.data_model.packing.action import Action
from pet_physics.data_model.packing.orientation import Orientation
from pet_physics.data_model.packing.packing_plan import PackingPlan


@dataclass
class OrderPlan:
    """The packing plan of one order, as the web app shows it.

    Attributes:
        id: The order id.
        packing_plan: The plan's actions, in the order the simulation teleports them.
        n_items: The number of items in the order (packed or not).
        unpacked: The BED-BPP item records of the order's items that the plan leaves out.
        metadata: Whatever the plan file says about this order besides the placements (e.g., genpack's metadata).
    """

    id: str
    packing_plan: PackingPlan
    n_items: int
    unpacked: list[dict] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)

    @property
    def packed_volume_mm3(self) -> float:
        """The volume of the packed items in cubic millimetres."""
        return sum(a.item.length_mm * a.item.width_mm * a.item.height_mm for a in self.packing_plan.actions)

    @property
    def unpacked_volume_mm3(self) -> float:
        """The volume of the unpacked items in cubic millimetres."""
        return sum(i["length/mm"] * i["width/mm"] * i["height/mm"] for i in self.unpacked)

    @property
    def top_mm(self) -> float:
        """The height of the highest box top in millimetres (0 for an empty plan)."""
        tops = [a.flb_coordinates.z + a.item.height_mm for a in self.packing_plan.actions]
        return max(tops, default=0.0)


class PlanFormatError(ValueError):
    """Raised when a plan file cannot be read as either supported format."""


PARTIAL_SUFFIX = ".partial.jsonl"
"""genpack writes each order to `PLAN.json.partial.jsonl` as it finishes it (one JSON line, `{"order_id": ...,
"result": <the order's entry in the plan>}`), and removes the file once it has written `PLAN.json`."""


def _read_json(path: Path) -> dict:
    with open(path) as file:
        content = json.load(file)
    if not isinstance(content, dict):
        raise PlanFormatError(f"'{path}' does not contain a JSON object keyed by order id")
    return content


def _read_partial(path: Path) -> dict:
    """The orders of a run of genpack still in progress, from its side file (see PARTIAL_SUFFIX). A line that does not
    parse (the one being written) is left out."""
    content: dict = {}
    with open(path) as file:
        for line in file:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("order_id"), str) and isinstance(record.get("result"), dict):
                content[record["order_id"]] = record["result"]
    return content


def _item_sequence(orders: dict | None, order_id: str) -> dict[str, dict] | None:
    if orders is None or order_id not in orders:
        return None
    return orders[order_id].get("item_sequence")


def _from_genpack(order_id: str, entry: dict, orders: dict | None) -> OrderPlan:
    sequence = _item_sequence(orders, order_id)
    if sequence is None:
        raise PlanFormatError(
            f"order '{order_id}': genpack plans reference items by id, so the order data file is needed "
            "(pass --orders with the BED-BPP orders JSON)"
        )
    placements = sorted(entry.get("packing_plan", []), key=lambda p: (p["z"], p["y"], p["x"]))
    actions = []
    for p in placements:
        key = str(int(p["item_id"]))
        if key not in sequence:
            raise PlanFormatError(f"order '{order_id}': item {key} of the plan is not in the order data")
        if p.get("rotation", 0) not in (0, 90):
            raise PlanFormatError(f"order '{order_id}': item {key} has rotation {p['rotation']}, not 0 or 90")
        orientation = Orientation.WLH if p.get("rotation", 0) == 90 else Orientation.LWH
        actions.append(
            Action.from_dict(
                {"item": sequence[key], "orientation": int(orientation), "flb_coordinates": [p["x"], p["y"], p["z"]]}
            )
        )
    unpacked = [
        dict(sequence[str(int(i))], key=str(int(i))) for i in entry.get("unpacked", []) if str(int(i)) in sequence
    ]
    return OrderPlan(
        id=order_id,
        packing_plan=PackingPlan(id=order_id, actions=actions),
        n_items=len(sequence),
        unpacked=unpacked,
        metadata=entry.get("metadata", {}),
    )


def _from_native(order_id: str, serialized_actions: list[dict], orders: dict | None) -> OrderPlan:
    actions = [Action.from_dict(a) for a in serialized_actions]
    sequence = _item_sequence(orders, order_id)
    unpacked: list[dict] = []
    n_items = len(actions)
    if sequence is not None:
        placed = {a.item.sequence for a in actions}
        unpacked = [dict(item, key=key) for key, item in sequence.items() if item.get("sequence") not in placed]
        n_items = len(sequence)
    return OrderPlan(
        id=order_id,
        packing_plan=PackingPlan(id=order_id, actions=actions),
        n_items=n_items,
        unpacked=unpacked,
    )


def load_orders(paths: list[Path]) -> dict | None:
    """Reads one or more BED-BPP orders files into one `{order_id: order}` mapping (None for no files)."""
    if not paths:
        return None
    merged: dict = {}
    for path in paths:
        merged.update(_read_json(path))
    return merged


def load_plans(plan_path: Path, orders_path: Path | None = None, orders: dict | None = None) -> dict[str, OrderPlan]:
    """Reads a plan file (either format) and, optionally, the BED-BPP order data.

    Args:
        plan_path: The packing plan JSON file, or the side file of a genpack run in progress (`PLAN.json.partial.jsonl`,
            see PARTIAL_SUFFIX): the orders it has finished so far.
        orders_path: The BED-BPP orders JSON file (`{order_id: {"item_sequence": {...}}}`); required for genpack plans.
        orders: The order data already read (see `load_orders`), instead of `orders_path`.

    Returns:
        The plans by order id, in the order of the plan file.

    Raises:
        PlanFormatError: If the file is in neither format, or a genpack plan is given without order data.
    """
    raw = _read_partial(plan_path) if str(plan_path).endswith(PARTIAL_SUFFIX) else _read_json(plan_path)
    if orders is None and orders_path is not None:
        orders = _read_json(orders_path)
    plans: dict[str, OrderPlan] = {}
    for order_id, entry in raw.items():
        if isinstance(entry, list):
            plans[order_id] = _from_native(order_id, entry, orders)
        elif isinstance(entry, dict) and "packing_plan" in entry:
            plans[order_id] = _from_genpack(order_id, entry, orders)
        else:
            raise PlanFormatError(
                f"order '{order_id}' is neither a list of actions (PET-Physics) nor an object with 'packing_plan' "
                "(genpack)"
            )
    return plans
