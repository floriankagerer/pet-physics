<h1 align="center">
<img src="branding/pet-physics-wallpaper.png" width="1000">
</h1><br>

<div align="center">

# PET-Physics: A Packing Evaluation Tool Considering Physics

</div>

---

<!-- -------------------------------------------------------------- -->
## <div align="center">Paper Accepted</div>
I am happy to announce that our paper "PET-Physics: A Packing Evaluation Tool Considering Physics" has been accepted for publication in the proceedings of the <a href="https://2026.ieeecase.org/" target="_blank">2026 IEEE 22nd International Conference on Automation Science and Engineering</a> in Shenyang, China.


Whenever you use our tool, please cite our publication:

>
> F. Enzenhofer, J. Ondřej and A. Nüchter, "PET-Physics: A Packing Evaluation Tool Considering Physics," 
> 2026 IEEE 22nd International Conference on Automation Science and Engineering (CASE), Shenyang, China, 2026, 
> pp. 2164-2169, doi: 10.1109/CASE69030.2026.11704414
> <br>
> <a href=".bib" target="_blank">[BibTeX]</a>
<a href="https://doi.org/10.1109/CASE69030.2026.11704414" target="_blank">[DOI]</a>
>

<!-- -------------------------------------------------------------- -->
## <div align="center">Getting Started</div>

The recommended Python setup is as follows:
- Python 3.12
- Create virtual environment using `Anaconda`
- Install `poetry` for managing dependencies
- Run command `poetry config virtualenvs.create false` to avoid that `poetry` creates virtual environments.
- Run `poetry install`

<!-- -------------------------------------------------------------- -->
## <div align="center">In a nutshell</div>
Without having a robotic bin packing setup, the prediction whether a packing plan results in a stable pallet is based
on an informed guess based on prior experience. Since such a setup is costly, for many algorithms it is unclear
if they are suitable for production. To close this gap, we provide our simulation framework PET-Physics that enables
researchers to assess a solver’s quality. Based on the pose recording of all bodies, it is possible to check not only
for static stability, but also dynamic stability of a packing plan. A novel feature of our tool is the provision of
data that supports the detection of boxes that might be overloaded. 

<!-- -------------------------------------------------------------- -->
## <div align="center">Scripts</div>
Demo scripts for different applications are in the folder [examples](./examples/).

<!-- -------------------------------------------------------------- -->
## <div align="center">Web app</div>
A browser front end for packing plans: pick an order, look at its planned packing, simulate it and replay the
simulation.

```
PYTHONPATH=src python -m pet_physics.webapp [[LABEL=]PLAN.json ...] [--plans-dir DIR ...] [--orders ORDERS.json] [--port 8765] [--open]
```

With several plans (for example two solver settings on the same orders) the page gets a plan picker, labelled with
`LABEL` or the file name; switching plans keeps the selected order, so the same order can be compared across plans.
`--plans-dir DIR` adds every plan in a directory and its subdirectories, labelled by its path there and listed most
recently modified first (JSON files that are not plans, or are plans of orders `--orders` does not have, are skipped;
so is the `--edits-dir`). A file also named on the command line keeps its label; named files outside the directories
follow the directory's plans. **Reload plans** reads the files again: new files appear, changed ones are read anew
(only those), deleted ones go, and the page stays on the plan and order it shows if they are still there. The page
also does this on its own: every 15 s while a genpack run is in progress, every 60 s otherwise. A run in progress
is the side file genpack writes each finished order to, `PLAN.json.partial.jsonl`; it is listed as
"PLAN (in progress)" with the orders finished so far, which are added to the order list as they come without
resetting the order shown, and when genpack has written `PLAN.json` the page moves on to it.

Then open http://127.0.0.1:8765/. `PLAN.json` is a packing plan in PET-Physics' format (as in
[examples](./examples/)) or in genpack's (`{order_id: {"packing_plan": [...], "unpacked": [...]}}`); a genpack plan
references items by id, so it needs the BED-BPP order data with `--orders`. With PET-Physics' format `--orders` is
optional and adds the order's unpacked items to the view.

- The order list shows how many boxes each plan places and how full the order makes the pallet; filter by id or show
  only incomplete orders.
- The view shows the planned packing (drag to rotate, scroll to zoom, right-drag to pan; click a box for its details)
  inside the pallet outline (`--bin L W H`, default 1200 × 800 × 2000 mm).
  Boxes the plan leaves out stand on the floor to the right of the pallet, outlined in red; they are not simulated.
- **Simulate** runs PET-Physics on the server: *one by one* teleports the boxes onto the pallet in packing order
  (genpack plans bottom-up), every 0.7 s by default, then lets the pallet settle; *static* starts with every box in
  place. The run is recorded at 20 frames per simulated second and replayed in the browser (play, pause, scrub,
  speed). The verdict is PET-Physics' pose-delta check (each box within 20 mm of its planned position on every axis
  and tilted by at most 20°); colour by stability to see which boxes moved.
- **then move the pallet N times at X g** shakes the load after it is packed and has settled: each move accelerates
  the pallet in a random horizontal direction at X g, brakes it to a stop at the same rate, and pauses for a second. The directions
  come from a fixed seed, so every plan sees the same moves. The verdict is taken after the last move, and the replay
  shows the pallet moving. Gravity alone only shows whether a pallet stands; this shows what it survives being moved.
- Colour "by slenderness rule" shows, without a simulation, which boxes break genpack's limit on slender
  free-standing stacks (red: not held at all; amber: would only fall towards the middle of the pallet). The web app
  works it out for each order by running genpack's `check_plan` tool, named with `--slenderness-checker`; nothing is
  read from the plan file.
- **Move boxes** lets you change a packing by hand, with no checks at all: a box goes exactly where you put it,
  nothing lines it up, and no other box moves. Boxes may overlap, hang in the air or stand beside the pallet; what
  such a packing does is for the simulation to show. Drag a box to move it sideways at the height it is at;
  `Shift`+drag moves it straight up and down. With a box selected, the arrow keys move it 10 mm in the direction the
  arrow points on the screen and `PgUp`/`PgDn` move it up and down (1 mm with `Shift`), `R` turns it a quarter, `G`
  lowers it onto the highest box under it, and `Del` sets it aside (it joins the boxes the plan leaves out, on the
  floor beside the pallet; any of those can be dragged into the plan). The moved packing is kept as a plan of its own
  ("edited by hand: ..."), so it is shown, coloured and simulated like any other, and the plan it came from is
  untouched. **Undo** takes back the last move and **Original plan** goes back to that plan. With `--edits-dir DIR`
  every edit is also written to `DIR` in genpack's plan format, and read back from there when the web app starts, so
  edits outlast a restart.

Simulations run in the background (`--workers`, default 2) and are kept, so selecting the same order and settings
again shows the recording at once. The page loads three.js from cdn.jsdelivr.net. Tests: `tests/pet_physics/webapp/`.
