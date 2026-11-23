"""Tests which plan files the web app shows and reading them again (`pet_physics.webapp.catalog`, `App.reload`)."""

import json
import os
import threading
import urllib.request
from pathlib import Path

from pet_physics.webapp.catalog import PlanSources
from pet_physics.webapp.server import App, serve


def _item(sequence: int) -> dict:
    return {
        "article": f"article-{sequence}", "id": f"0000{sequence}", "product_group": "test",
        "length/mm": 600, "width/mm": 400, "height/mm": 300, "weight/kg": 5.0, "sequence": sequence,
    }  # fmt: skip


def _plan(path: Path, boxes: int = 1, mtime: float | None = None) -> Path:
    """A plan in PET-Physics' format: one order with `boxes` boxes in a stack."""
    actions = [{"item": _item(i + 1), "orientation": 0, "flb_coordinates": [0, 0, 300 * i]} for i in range(boxes)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"0001": actions}))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_directory_newest_first(tmp_path: Path) -> None:
    """Every plan in the directory and its subdirectories, newest first, labelled by its path inside; a file also named
    on the command line keeps its label; files that are not plans, hidden ones and the edits directory are left out;
    named files outside the directory follow."""
    plans = tmp_path / "plans"
    _plan(plans / "old.json", mtime=1000)
    _plan(plans / "runs" / "new.json", mtime=3000)
    named = _plan(plans / "middle.json", mtime=2000)
    (plans / "notes.json").write_text(json.dumps({"something": 1}))
    (plans / "broken.json").write_text("{")
    _plan(plans / ".hidden" / "x.json", mtime=4000)
    _plan(plans / "edited" / "edit-old__0001.json", mtime=5000)
    elsewhere = _plan(tmp_path / "elsewhere.json", mtime=6000)

    sources = PlanSources([f"elsewhere={elsewhere}", f"the middle one={named}"], [plans], edits_dir=plans / "edited")
    loaded = sources.load(strict=True)
    assert [(p.label, p.id) for p in loaded.sets] == [
        ("runs/new", "runs-new"),
        ("the middle one", "the-middle-one"),
        ("old", "old"),
        ("elsewhere", "elsewhere"),
    ]
    assert [p.mtime for p in loaded.sets] == [3000, 2000, 1000, 6000]
    assert sorted(Path(line.split(":")[0].strip("'")).name for line in loaded.skipped) == ["broken.json", "notes.json"]


def test_reload(tmp_path: Path) -> None:
    """New files are added, changed ones read anew, removed ones dropped; unchanged plans keep their loaded sets and
    what was worked out for them; hand edits stay."""
    plans = tmp_path / "plans"
    keep = _plan(plans / "keep.json", mtime=1000)
    change = _plan(plans / "change.json", mtime=2000)
    gone = _plan(plans / "gone.json", mtime=3000)
    sources = PlanSources([], [plans])
    app = App(sources.load().sets, (1200, 800, 2000), workers=1, sources=sources)
    try:
        assert list(app.plan_sets) == ["gone", "change", "keep"]
        kept = app.plan_sets["keep"]
        app.order_detail("keep", "0001")
        app.order_detail("change", "0001")
        app.edit("keep", "0001", [{"sequence": 1, "flb_mm": [100, 0, 0], "orientation": 0}])

        _plan(change, boxes=2, mtime=2500)
        gone.unlink()
        _plan(plans / "new.json", mtime=4000)
        changes = app.reload()
        assert changes == {"added": ["new"], "changed": ["change"], "removed": ["gone"], "skipped": []}
        assert list(app.plan_sets) == ["new", "change", "keep", "edit-keep"]
        assert app.plan_sets["keep"] is kept and ("keep", "0001") in app._boxes
        assert ("change", "0001") not in app._boxes
        assert len(app.order_detail("change", "0001")["boxes"]) == 2

        # a file that cannot be read now keeps what was read before, and is reported
        change.write_text("{")
        os.utime(change, (2600, 2600))
        changes = app.reload()
        assert changes["changed"] == [] and len(changes["skipped"]) == 1
        assert len(app.plan_sets["change"].orders["0001"].packing_plan.actions) == 2
        assert app.reload() == {"added": [], "changed": [], "removed": [], "skipped": changes["skipped"]}
    finally:
        app.shutdown()


def test_reload_over_http(tmp_path: Path) -> None:
    """POST /api/reload answers with the plans and what changed; /api/plans says whether reloading is possible."""
    plans = tmp_path / "plans"
    _plan(plans / "first.json", mtime=1000)
    sources = PlanSources([], [plans])
    app = App(sources.load().sets, (1200, 800, 2000), workers=1, sources=sources)
    server = serve(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/api/plans") as response:
            listed = json.loads(response.read())
        assert listed["reloadable"] is True and listed["plans"][0]["modified"] == 1000
        _plan(plans / "second.json", mtime=2000)
        request = urllib.request.Request(f"{base}/api/reload", data=b"{}", method="POST")
        with urllib.request.urlopen(request) as response:
            answer = json.loads(response.read())
        assert answer["added"] == ["second"] and [p["id"] for p in answer["plans"]] == ["second", "first"]
    finally:
        server.shutdown()
        server.server_close()
        app.shutdown()

    fixed = App(sources.load().sets, (1200, 800, 2000), workers=1)
    try:
        try:
            fixed.reload()
        except ValueError as error:
            assert "cannot read them again" in str(error)
        else:
            raise AssertionError("reload without sources must fail")
    finally:
        fixed.shutdown()


def test_run_in_progress(tmp_path: Path) -> None:
    """A genpack run in progress (its side file, PLAN.json.partial.jsonl) is listed as "PLAN (in progress)" with the
    orders it has finished, a line still being written left out; not before it has finished an order; and no more
    once PLAN.json is newer (the run is done; with --keep-partial the side file stays behind)."""
    orders = {order: {"item_sequence": {"1": _item(1)}} for order in ("0001", "0002")}
    entry = {"packing_plan": [{"item_id": 1, "x": 0, "y": 0, "z": 0, "rotation": 0}], "unpacked": []}
    plans = tmp_path / "plans"
    plans.mkdir()
    side = plans / "run.json.partial.jsonl"
    side.write_text("")
    sources = PlanSources([], [plans], orders=orders)
    nothing_yet = sources.load()
    assert nothing_yet.sets == [] and nothing_yet.skipped == []

    side.write_text(json.dumps({"order_id": "0001", "result": entry}) + "\n" + '{"order_id": "0002", "res')
    app = App(sources.load().sets, (1200, 800, 2000), sources=sources)
    assert [(p["label"], p["n_orders"], p["in_progress"]) for p in app.plan_summaries()] == [("run (in progress)", 1, True)]

    with open(side, "a") as file:
        file.write('ult": ' + json.dumps(entry) + "}\n")
    later = side.stat().st_mtime + 1
    os.utime(side, (later, later))
    assert app.reload()["changed"] == ["run-in-progress"]
    assert app.plan_summaries()[0]["n_orders"] == 2

    final = plans / "run.json"
    final.write_text(json.dumps({"0001": entry, "0002": entry}))
    os.utime(final, (later + 1, later + 1))
    changes = app.reload()
    assert changes["added"] == ["run"] and changes["removed"] == ["run-in-progress"]
    assert [(p["label"], p["n_orders"], p["in_progress"]) for p in app.plan_summaries()] == [("run", 2, False)]
