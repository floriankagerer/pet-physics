"""Tests the web app's HTTP API and static files (`pet_physics.webapp.server`) over a real socket."""

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from pet_physics.data_model.packing.action import Action
from pet_physics.data_model.packing.packing_plan import PackingPlan
from pet_physics.webapp.plans import OrderPlan
from pet_physics.webapp.__main__ import _plan_sets, _saved_edits
from pet_physics.webapp.server import App, PlanSet, serve


def _plans() -> dict[str, OrderPlan]:
    item = {
        "article": "article-1",
        "id": "00001",
        "product_group": "test",
        "length/mm": 600,
        "width/mm": 400,
        "height/mm": 300,
        "weight/kg": 8.0,
        "sequence": 1,
    }
    action = Action.from_dict({"item": item, "orientation": 0, "flb_coordinates": [0, 0, 0]})
    missing = dict(item, sequence=2, key="2")
    return {
        "0001": OrderPlan(id="0001", packing_plan=PackingPlan(id="0001", actions=[action]), n_items=2, unpacked=[missing]),
        "0002": OrderPlan(id="0002", packing_plan=PackingPlan(id="0002", actions=[]), n_items=1),
    }


@contextmanager
def _running_server():
    second = {"0001": _plans()["0001"]}
    plan_sets = [PlanSet("a", "first", "a.json", _plans()), PlanSet("b", "second", "b.json", second)]
    app = App(plan_sets, (1200, 800, 2000), workers=1)
    server = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        app.shutdown()


def _request(url: str, payload: dict | None = None) -> tuple[int, object]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method="GET" if payload is None else "POST")
    try:
        with urllib.request.urlopen(request) as response:
            body = response.read()
            status = response.status
            kind = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        body, status, kind = error.read(), error.code, error.headers.get("Content-Type", "")
    return status, json.loads(body) if "json" in kind else body.decode()


def test_api_and_static_files() -> None:
    """Plans, orders, an order's boxes, a simulation from request to result, and the page itself."""
    with _running_server() as base:
        status, plans = _request(f"{base}/api/plans")
        assert status == 200
        assert [(p["id"], p["label"], p["n_orders"], p["n_incomplete"]) for p in plans["plans"]] == [
            ("a", "first", 2, 1),
            ("b", "second", 1, 1),
        ]
        status, orders = _request(f"{base}/api/plans/a/orders")
        assert status == 200
        assert [o["id"] for o in orders["orders"]] == ["0001", "0002"]
        assert orders["orders"][0]["n_unpacked"] == 1

        status, order = _request(f"{base}/api/plans/a/orders/0001")
        assert status == 200
        assert len(order["boxes"]) == 1 and order["unpacked"][0]["key"] == "2"

        status, job = _request(f"{base}/api/plans/a/orders/0001/simulate", {"teleport_interval_s": 0.5, "settle_time_s": 0.5})
        assert status == 202
        for _ in range(300):
            status, job = _request(f"{base}/api/jobs/{job['id']}")
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(0.1)
        assert job["status"] == "done"
        status, result = _request(f"{base}/api/jobs/{job['id']}/result")
        assert status == 200 and result["evaluation"]["is_stable"] is True

        # the same request again reuses the finished job; the same order in another plan is a new one
        settings = {"teleport_interval_s": 0.5, "settle_time_s": 0.5}
        status, again = _request(f"{base}/api/plans/a/orders/0001/simulate", settings)
        assert again["id"] == job["id"] and again["status"] == "done"
        status, other = _request(f"{base}/api/plans/b/orders/0001/simulate", settings)
        assert other["id"] != job["id"] and other["plan_id"] == "b"

        status, page = _request(f"{base}/")
        assert status == 200 and "PET-Physics" in page
        status, script = _request(f"{base}/app.js")
        assert status == 200 and "OrbitControls" in script


def test_errors() -> None:
    """Unknown orders and jobs, bad settings, empty plans, and paths outside the static directory."""
    with _running_server() as base:
        assert _request(f"{base}/api/plans/a/orders/9999")[0] == 404
        assert _request(f"{base}/api/plans/b/orders/0002")[0] == 404
        assert _request(f"{base}/api/plans/zz/orders")[0] == 404
        assert _request(f"{base}/api/jobs/abcdef")[0] == 404
        assert _request(f"{base}/api/plans/a/orders/0001/simulate", {"check_type": "wiggle"})[0] == 400
        assert _request(f"{base}/api/plans/a/orders/0002/simulate", {})[0] == 400
        assert _request(f"{base}/../../pyproject.toml")[0] == 404
        assert _request(f"{base}/%2e%2e/%2e%2e/pyproject.toml")[0] == 404


def test_plan_arguments() -> None:
    """`LABEL=PATH` sets the label; a bare path is labelled by its file name; ids are unique and URL-safe."""
    examples = str(Path(__file__).parents[3] / "examples" / "packing_plan_5-bed-bpp.json")
    sets = _plan_sets([f"best fit (new)={examples}", examples, examples], None)
    assert [p.label for p in sets] == ["best fit (new)", "packing_plan_5-bed-bpp", "packing_plan_5-bed-bpp"]
    assert [p.id for p in sets] == ["best-fit-new", "packing_plan_5-bed-bpp", "packing_plan_5-bed-bpp-2"]
    assert all(len(p.orders) == 5 for p in sets)


def _three_boxes() -> OrderPlan:
    """A 600 x 400 box on the pallet, a 300 x 400 box beside it and a 300 x 200 box on top of the first."""

    def item(sequence: int, length: int, width: int, height: int) -> dict:
        return {
            "article": f"article-{sequence}", "id": f"0000{sequence}", "product_group": "test",
            "length/mm": length, "width/mm": width, "height/mm": height, "weight/kg": 4.0, "sequence": sequence,
        }  # fmt: skip

    actions = [
        Action.from_dict({"item": item(1, 600, 400, 300), "orientation": 0, "flb_coordinates": [0, 0, 0]}),
        Action.from_dict({"item": item(2, 300, 400, 300), "orientation": 0, "flb_coordinates": [600, 0, 0]}),
        Action.from_dict({"item": item(3, 300, 200, 200), "orientation": 0, "flb_coordinates": [0, 0, 300]}),
    ]
    return OrderPlan(id="0001", packing_plan=PackingPlan(id="0001", actions=actions), n_items=3)


def test_edit(tmp_path: Path) -> None:
    """Boxes moved by hand become a plan of their own, written in genpack's format; boxes can be set aside and put
    back; a box can be put anywhere."""
    app = App([PlanSet("a", "first", "a.json", {"0001": _three_boxes()})], (1200, 800, 2000), workers=1, edits_dir=tmp_path)
    server = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        stay = [
            {"sequence": 1, "flb_mm": [0, 0, 0], "orientation": 0},
            {"sequence": 2, "flb_mm": [600, 0, 0], "orientation": 0},
        ]
        # the top box onto the second box, turned a quarter
        status, edited = _request(
            f"{base}/api/plans/a/orders/0001/edit",
            {"placements": [*stay, {"sequence": 3, "flb_mm": [650, 50, 300], "orientation": 1}]},
        )
        assert status == 200 and edited["plan_id"] == "edit-a"
        status, order = _request(f"{base}/api/plans/edit-a/orders/0001")
        assert status == 200
        top = next(b for b in order["boxes"] if b["item"]["sequence"] == 3)
        assert top["flb_mm"] == [650, 50, 300] and top["size_mm"] == [200, 300, 200] and top["orientation"] == 1
        assert [p["id"] for p in _request(f"{base}/api/plans")[1]["plans"]] == ["a", "edit-a"]
        # the source plan is untouched
        assert _request(f"{base}/api/plans/a/orders/0001")[1]["boxes"][2]["flb_mm"] == [0, 0, 300]
        saved = json.loads(Path(edited["saved"]).read_text())["0001"]["packing_plan"]
        assert {"item_id": 3, "x": 650.0, "y": 50.0, "z": 300.0, "length": 200, "width": 300, "height": 200, "rotation": 90} in saved

        # a box that is not named is set aside: left out of the edited plan, and listed as such
        status, edited = _request(f"{base}/api/plans/edit-a/orders/0001/edit", {"placements": stay})
        assert status == 200 and edited["plan_id"] == "edit-a"
        status, order = _request(f"{base}/api/plans/edit-a/orders/0001")
        assert len(order["boxes"]) == 2 and [u["sequence"] for u in order["unpacked"]] == [3]
        assert order["unpacked"][0]["length/mm"] == 300 and order["unpacked"][0]["key"] == "3"
        assert json.loads(Path(edited["saved"]).read_text())["0001"]["unpacked"] == [3]
        # ... and it can be put back from there
        status, edited = _request(
            f"{base}/api/plans/edit-a/orders/0001/edit",
            {"placements": [*stay, {"sequence": 3, "flb_mm": [0, 100, 300], "orientation": 0}]},
        )
        assert status == 200
        status, order = _request(f"{base}/api/plans/edit-a/orders/0001")
        assert len(order["boxes"]) == 3 and order["unpacked"] == []

        # nothing is checked: a box may overlap another, hang in the air or stand beside the pallet
        for anywhere in ([100, 100, 100], [100, 100, 900], [1500, -200, -144]):
            status, edited = _request(
                f"{base}/api/plans/a/orders/0001/edit",
                {"placements": [*stay, {"sequence": 3, "flb_mm": anywhere, "orientation": 0}]},
            )
            assert status == 200
            status, order = _request(f"{base}/api/plans/edit-a/orders/0001")
            assert next(b for b in order["boxes"] if b["item"]["sequence"] == 3)["flb_mm"] == anywhere

        def refused(*third: dict) -> str:
            status, body = _request(f"{base}/api/plans/a/orders/0001/edit", {"placements": [*stay, *third]})
            assert status == 400
            return body["error"]

        assert "no item #9" in refused({"sequence": 9, "flb_mm": [0, 0, 300], "orientation": 0})
        assert "placed twice" in refused({"sequence": 1, "flb_mm": [0, 0, 300], "orientation": 0})
        assert "malformed" in refused({"sequence": 3, "flb_mm": [0, 0], "orientation": 0})
    finally:
        server.shutdown()
        server.server_close()
        app.shutdown()


def test_saved_edits_are_restored(tmp_path: Path) -> None:
    """An edit written to the edits directory is loaded again as the edited plan of its source plan."""
    plan = _three_boxes()
    orders = {
        "0001": {
            "item_sequence": {
                str(a.item.sequence): {
                    "article": a.item.article, "id": a.item.id, "product_group": a.item.product_group,
                    "length/mm": a.item.length_mm, "width/mm": a.item.width_mm, "height/mm": a.item.height_mm,
                    "weight/kg": a.item.weight_kg, "sequence": a.item.sequence,
                }  # fmt: skip
                for a in plan.packing_plan.actions
            }
        }
    }
    source = [PlanSet("a", "first", "a.json", {"0001": plan})]
    app = App(source, (1200, 800, 2000), workers=1, edits_dir=tmp_path)
    try:
        app.edit(
            "a", "0001",
            [{"sequence": 1, "flb_mm": [0, 0, 0], "orientation": 0}, {"sequence": 2, "flb_mm": [600, 0, 0], "orientation": 0}],
        )  # fmt: skip
    finally:
        app.shutdown()
    restored = _saved_edits(tmp_path, source, orders)
    assert [(p.id, p.label) for p in restored] == [("edit-a", "edited by hand: first")]
    order = restored[0].orders["0001"]
    assert len(order.packing_plan.actions) == 2 and [u["key"] for u in order.unpacked] == ["3"]
    assert _saved_edits(tmp_path, [PlanSet("b", "other", "b.json", {})], orders) == []
    assert _saved_edits(None, source, orders) == []
