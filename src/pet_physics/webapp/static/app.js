// PET-Physics viewer: order list, planned packing, and playback of the recorded simulation.
// World frame as in the simulation: metres, pallet corner at the origin, z up.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

THREE.Object3D.DEFAULT_UP.set(0, 0, 1);

const $ = (id) => document.getElementById(id);
const COLOR_GOOD = new THREE.Color('#2e9d57');
const COLOR_BAD = new THREE.Color('#d64545');
const COLOR_WARN = new THREE.Color('#e3a21a');
const COLOR_NONE = new THREE.Color('#b8bec9');
const COLOR_UNPACKED_EDGE = '#d64545';
// Boxes the plan leaves out stand on the floor (the bottom of the pallet deck) beside the pallet, on its +x side.
const FLOOR_Z = -0.144;
const GROUND_OFFSET = 0.35;   // gap between the pallet and the first column of left-out boxes (m)
const GROUND_GAP = 0.06;      // gap between left-out boxes (m)
const POLL_MS = 400;
// The plan files are read again on their own: every FOLLOW_MS while a genpack run is in progress (its side file,
// PLAN.json.partial.jsonl, gains a line per order it finishes), every LOOK_MS otherwise (to find new runs and files).
const FOLLOW_MS = 15000;
const LOOK_MS = 60000;
const PARTIAL_SUFFIX = '.partial.jsonl';

const state = {
  reloading: false,
  followTimer: null,
  binMm: [1200, 800, 2000],
  plans: [],
  planId: null,
  orders: [],
  order: null,       // detail of the selected order
  meshes: [],        // one per box, same order as order.boxes
  ground: [],        // one per left-out box, same order as order.unpacked
  groundLayout: [],  // their places on the floor: { center, size } in metres
  sim: null,         // { times, poses (Float32Array), appear, evaluation, nBodies }
  showPlan: true,    // planned positions instead of the recording
  frame: 0,
  playing: false,
  simTime: 0,
  selected: -1,      // index into order.boxes, or -1
  selectedGround: -1, // index into order.unpacked, or -1
  pollToken: 0,      // bumped to stop following a simulation
  selectToken: 0,    // bumped on every order selection
  userMovedCamera: false,
  job: null,
  // Moving boxes by hand: `drag` is the move in progress, `history` the placements before each move made here
  // (by item number, since the boxes are listed bottom-up again after every move).
  edit: { on: false, drag: null, pending: null, history: [], saving: false },
};

// ---------------------------------------------------------------- scene

const canvas = $('canvas');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
const scene = new THREE.Scene();
scene.background = new THREE.Color('#f4f5f7');
const camera = new THREE.PerspectiveCamera(38, 1, 0.01, 200);
const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true;
controls.addEventListener('start', () => { state.userMovedCamera = true; });
scene.add(new THREE.HemisphereLight(0xffffff, 0x9098a8, 1.6));
const sun = new THREE.DirectionalLight(0xffffff, 1.4);
sun.position.set(2.5, -3.5, 6);
scene.add(sun);
const world = new THREE.Group();   // everything that belongs to the selected order
scene.add(world);

const unitBox = new THREE.BoxGeometry(1, 1, 1);
const unitEdges = new THREE.EdgesGeometry(unitBox);
const edgeMaterial = new THREE.LineBasicMaterial({ color: 0x1d2330, transparent: true, opacity: 0.35 });
const groundEdgeMaterial = new THREE.LineBasicMaterial({ color: COLOR_UNPACKED_EDGE });

function resize() {
  const rect = $('viewport').getBoundingClientRect();
  renderer.setSize(rect.width, rect.height, false);
  camera.aspect = rect.width / Math.max(1, rect.height);
  camera.updateProjectionMatrix();
  if (!state.userMovedCamera) frameCamera();
}
new ResizeObserver(resize).observe($('viewport'));

function viewExtentMm() {
  // The pallet, or the boxes where they reach beyond it (plans need not respect the height limit).
  const extent = [...state.binMm];
  for (const box of state.order?.boxes ?? []) {
    for (let k = 0; k < 3; k++) extent[k] = Math.max(extent[k], box.flb_mm[k] + box.size_mm[k]);
  }
  for (const { center, size } of state.groundLayout) {
    for (let k = 0; k < 2; k++) extent[k] = Math.max(extent[k], 1000 * (center[k] + size[k] / 2));
  }
  return extent;
}

function frameCamera() {
  // Fit the pallet (deck to height limit, or the boxes if higher) in view, seen from the front right, slightly above.
  const [L, W, H] = viewExtentMm().map((v) => v / 1000);
  const target = new THREE.Vector3(L / 2, W / 2, H / 2 - 0.07);
  const radius = 0.5 * Math.hypot(L, W, H + 0.14);
  const fov = THREE.MathUtils.degToRad(camera.fov);
  const fit = Math.min(fov, 2 * Math.atan(Math.tan(fov / 2) * camera.aspect));
  const distance = (radius / Math.sin(fit / 2)) * 1.05;
  const direction = new THREE.Vector3(0.75, -1.1, 0.55).normalize();
  controls.target.copy(target);
  camera.position.copy(target).addScaledVector(direction, distance);
  camera.lookAt(target);
  controls.update();
}

function buildPallet() {
  const [L, W, H] = state.binMm.map((v) => v / 1000);
  const deck = new THREE.Mesh(
    new THREE.BoxGeometry(L, W, 0.144),
    new THREE.MeshStandardMaterial({ color: '#c9a77a', roughness: 0.9 }),
  );
  deck.position.set(L / 2, W / 2, -0.072);
  world.add(deck);
  state.deck = deck;
  const outline = new THREE.LineSegments(
    new THREE.EdgesGeometry(new THREE.BoxGeometry(L, W, H)),
    new THREE.LineDashedMaterial({ color: 0x6b7385, dashSize: 0.04, gapSize: 0.03, transparent: true, opacity: 0.6 }),
  );
  outline.position.set(L / 2, W / 2, H / 2);
  outline.computeLineDistances();
  world.add(outline);
  const grid = new THREE.GridHelper(8, 32, 0xc8ccd4, 0xdfe2e8);
  grid.rotation.x = Math.PI / 2;
  grid.position.set(L / 2, W / 2, -0.145);
  world.add(grid);
}

function clearWorld() {
  for (const child of [...world.children]) {
    world.remove(child);
    child.traverse((o) => {
      if (o.geometry && o.geometry !== unitBox && o.geometry !== unitEdges) o.geometry.dispose();
      if (o.material && o.material !== edgeMaterial && o.material !== groundEdgeMaterial) o.material.dispose();
    });
  }
  state.meshes = [];
  state.ground = [];
  state.groundLayout = [];
}

function buildBoxes() {
  for (const box of state.order.boxes) {
    const material = new THREE.MeshStandardMaterial({ roughness: 0.75, metalness: 0.0 });
    const mesh = new THREE.Mesh(unitBox, material);
    mesh.scale.set(...box.size);
    mesh.add(new THREE.LineSegments(unitEdges, edgeMaterial));
    mesh.userData.index = state.meshes.length;
    world.add(mesh);
    state.meshes.push(mesh);
  }
}

// Columns along y beside the pallet, largest footprint first; a new column starts where the pallet's width would be
// exceeded. Each box keeps its length along x.
function layoutGround(items) {
  const [L, W] = state.binMm.map((v) => v / 1000);
  const sized = items.map((it, i) => ({ i, l: it['length/mm'] / 1000, w: it['width/mm'] / 1000, h: it['height/mm'] / 1000 }));
  sized.sort((a, b) => b.l * b.w - a.l * a.w || a.i - b.i);
  const out = new Array(items.length);
  let x = L + GROUND_OFFSET, y = 0, column = 0;
  for (const b of sized) {
    if (y > 0 && y + b.w > W) { x += column + GROUND_GAP; y = 0; column = 0; }
    out[b.i] = { center: [x + b.l / 2, y + b.w / 2, FLOOR_Z + b.h / 2], size: [b.l, b.w, b.h] };
    y += b.w + GROUND_GAP;
    column = Math.max(column, b.l);
  }
  return out;
}

function buildGround() {
  state.groundLayout = layoutGround(state.order.unpacked);
  state.groundLayout.forEach(({ center, size }, i) => {
    const mesh = new THREE.Mesh(unitBox, new THREE.MeshStandardMaterial({ roughness: 0.75, metalness: 0.0 }));
    mesh.scale.set(...size);
    mesh.position.set(...center);
    mesh.add(new THREE.LineSegments(unitEdges, groundEdgeMaterial));
    mesh.userData.ground = i;
    world.add(mesh);
    state.ground.push(mesh);
  });
}

// ---------------------------------------------------------------- poses and colours

function applyPlan() {
  world.position.set(0, 0, 0);
  state.order.boxes.forEach((box, i) => {
    const mesh = state.meshes[i];
    mesh.visible = true;
    mesh.position.set(...box.center);
    mesh.quaternion.identity();
  });
}

function applyFrame(f) {
  const { poses, appear, nBodies } = state.sim;
  // With a shake the recording is relative to the pallet: move the whole order to where the pallet is.
  const at = state.sim.baseOffset?.[f];
  world.position.set(at ? at[0] : 0, at ? at[1] : 0, 0);
  const base = f * nBodies * 7;
  for (let i = 0; i < nBodies; i++) {
    const mesh = state.meshes[i];
    mesh.visible = f >= appear[i];
    if (!mesh.visible) continue;
    const o = base + i * 7;
    mesh.position.set(poses[o], poses[o + 1], poses[o + 2]);
    // MuJoCo stores quaternions as (w, x, y, z).
    mesh.quaternion.set(poses[o + 4], poses[o + 5], poses[o + 6], poses[o + 3]);
  }
}

function boxColor(i) {
  const by = $('color-by').value;
  if (by === 'stability') {
    const verdict = state.sim?.evaluation.boxes[i];
    if (!verdict) return COLOR_NONE;
    return verdict.within_threshold ? COLOR_GOOD : COLOR_BAD;
  }
  if (by === 'slenderness') {
    // genpack's rule, worked out by the server when the order is loaded (no simulation needed).
    const verdict = state.order.slenderness?.boxes?.[i];
    if (!verdict) return COLOR_NONE;
    return verdict === 'fails' ? COLOR_BAD : verdict === 'inward' ? COLOR_WARN : COLOR_GOOD;
  }
  if (by === 'columns') {
    const failing = state.order.slenderness?.columns;
    if (!failing) return COLOR_NONE;
    return failing[i] ? COLOR_BAD : COLOR_GOOD;
  }
  const [r, g, b] = state.order.boxes[i].rgba;
  return new THREE.Color(r, g, b);
}

function articleColors() {
  const colors = new Map();
  for (const box of state.order.boxes) if (!colors.has(box.item.article)) colors.set(box.item.article, box.rgba);
  return colors;
}

function groundColor(i) {
  // Left out of the simulation, so no stability verdict: grey then; otherwise its article's colour if a packed box has it.
  if ($('color-by').value !== 'article') return COLOR_NONE;
  const rgba = articleColors().get(state.order.unpacked[i].article);
  return rgba ? new THREE.Color(rgba[0], rgba[1], rgba[2]) : COLOR_NONE;
}

function applyColors() {
  state.meshes.forEach((mesh, i) => {
    mesh.material.color.copy(boxColor(i));
    mesh.material.emissive.set(i === state.selected ? 0x334466 : 0x000000);
  });
  state.ground.forEach((mesh, i) => {
    mesh.material.color.copy(groundColor(i));
    mesh.material.emissive.set(i === state.selectedGround ? 0x334466 : 0x000000);
  });
  renderLegend();
}

function renderLegend() {
  const legend = $('legend');
  if (!state.order || !state.order.boxes.length) { legend.hidden = true; return; }
  if ($('color-by').value === 'stability') {
    if (!state.sim) {
      legend.innerHTML = '<div class="muted">Run a simulation to colour by stability.</div>';
    } else {
      const t = state.sim.evaluation.threshold;
      const bad = state.sim.evaluation.boxes.filter((v) => v && !v.within_threshold).length;
      legend.innerHTML =
        `<div><span class="swatch" style="background:${COLOR_GOOD.getStyle()}"></span>within threshold</div>` +
        `<div><span class="swatch" style="background:${COLOR_BAD.getStyle()}"></span>moved or tilted beyond it (${bad})</div>` +
        `<div class="muted">threshold: ${t.max_delta_mm.map((v) => v.toFixed(0)).join(' / ')} mm, ${t.max_tilt_deg}°</div>`;
    }
  } else if ($('color-by').value === 'slenderness') {
    const s = state.order.slenderness;
    if (!s || !s.boxes) {
      legend.innerHTML = `<div class="muted">${escapeHtml(s?.error || 'No slenderness verdict for this order.')}</div>`;
    } else {
      const n = (v) => s.boxes.filter((b) => b === v).length;
      legend.innerHTML =
        `<div><span class="swatch" style="background:${COLOR_BAD.getStyle()}"></span>stack from this box up is too slender and not held (${n('fails')})</div>` +
        `<div><span class="swatch" style="background:${COLOR_WARN.getStyle()}"></span>the same, but it would only fall inwards (${n('inward')})</div>` +
        `<div><span class="swatch" style="background:${COLOR_GOOD.getStyle()}"></span>passes (${n('ok')})</div>` +
        `<div class="muted">limit: ${s.limit} times as tall as the narrow side</div>`;
    }
  } else if ($('color-by').value === 'columns') {
    const s = state.order.slenderness;
    if (!s || !s.columns) {
      legend.innerHTML = `<div class="muted">${escapeHtml(s?.error || 'The checker does not report the column rule.')}</div>`;
    } else {
      const bad = s.columns.filter(Boolean).length;
      legend.innerHTML =
        `<div><span class="swatch" style="background:${COLOR_BAD.getStyle()}"></span>${s.column_max_run ? `in a run of more than ${s.column_max_run} boxes one on one, or ` : ''}in a slender run of boxes one on one that nothing holds (${bad})</div>` +
        `<div><span class="swatch" style="background:${COLOR_GOOD.getStyle()}"></span>passes (${s.columns.length - bad})</div>` +
        `<div class="muted">a box resting on two or more boxes ends a run; runs may lean inwards</div>`;
    }
  } else {
    const seen = new Map();
    state.order.boxes.forEach((box) => {
      const key = box.item.article;
      if (!seen.has(key)) seen.set(key, { rgba: box.rgba, n: 0 });
      seen.get(key).n += 1;
    });
    legend.innerHTML = [...seen.entries()]
      .map(([article, { rgba, n }]) => {
        const color = new THREE.Color(rgba[0], rgba[1], rgba[2]).getStyle();
        return `<div title="${escapeHtml(article)}"><span class="swatch" style="background:${color}"></span>${n} × ${escapeHtml(article)}</div>`;
      })
      .join('');
  }
  const n = state.order.unpacked.length;
  if (n) {
    legend.innerHTML += `<div><span class="swatch" style="background:transparent;border:2px solid ${COLOR_UNPACKED_EDGE}"></span>` +
      `${n} not packed: on the floor, right of the pallet</div>`;
  }
  legend.hidden = false;
}

// ---------------------------------------------------------------- order list

function renderOrderList() {
  const query = $('filter').value.trim();
  const onlyIncomplete = $('only-incomplete').checked;
  const list = $('orders');
  list.innerHTML = '';
  for (const o of state.orders) {
    if (query && !o.id.includes(query)) continue;
    if (onlyIncomplete && o.n_unpacked === 0) continue;
    const li = document.createElement('li');
    li.setAttribute('role', 'option');
    li.dataset.id = o.id;
    li.setAttribute('aria-selected', String(state.order?.id === o.id));
    const badge = o.n_unpacked > 0
      ? `<span class="badge bad">${o.n_unpacked} missing</span>`
      : '<span class="badge good">complete</span>';
    li.innerHTML =
      `<span class="id">${escapeHtml(o.id)}</span><span class="count">${badge}</span>` +
      `<span class="sub">${o.n_packed}/${o.n_items} boxes · order ${(100 * o.volume_share).toFixed(1)}% of the pallet · top ${o.top_mm.toFixed(0)} mm</span>`;
    li.addEventListener('click', () => selectOrder(o.id));
    list.appendChild(li);
  }
}

const planUrl = () => `/api/plans/${encodeURIComponent(state.planId)}`;

function updateHash() {
  const params = new URLSearchParams();
  if (state.plans.length > 1) params.set('plan', state.planId);
  if (state.order) params.set('order', state.order.id);
  history.replaceState(null, '', `#${params}`);
}

// When a plan's file was last changed, short: "21 Nov 10:35" ('' for plans not read from a file as they are).
function modifiedText(seconds) {
  if (seconds === null || seconds === undefined) return '';
  return new Date(seconds * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

function renderPlanPicker() {
  const select = $('plan');
  select.innerHTML = state.plans
    .map((p) => {
      const when = modifiedText(p.modified);
      const title = when ? `${p.path} (changed ${when})` : p.path;
      const count = p.in_progress
        ? `${p.n_orders} order${p.n_orders === 1 ? '' : 's'} so far`
        : `${p.n_orders - p.n_incomplete}/${p.n_orders} complete`;
      return `<option value="${escapeHtml(p.id)}" title="${escapeHtml(title)}">${escapeHtml(p.label)}${when ? ` · ${escapeHtml(when)}` : ''} (${count})</option>`;
    })
    .join('');
  $('plan-picker').hidden = state.plans.length < 2;
  if (state.plans.some((p) => p.id === state.planId)) select.value = state.planId;
}

// Reads the plan files again (new files in the plan directories, files that changed) and stays on the plan and
// order shown if they are still there. `auto`: a reading the page made on its own (scheduleFollow), which says
// nothing unless something changed. A run in progress that gained orders only adds them to the list (the order on
// screen stays as it is); a run that finished is followed to the plan file it wrote.
async function reloadPlans(auto = false) {
  if (state.reloading) return;
  state.reloading = true;
  const button = $('reload-plans');
  const status = $('reload-status');
  if (!auto) {
    button.disabled = true;
    status.textContent = 'reading…';
    status.title = '';
  }
  const before = state.plans.find((p) => p.id === state.planId);
  try {
    const data = await postJson('/api/reload', {});
    state.plans = data.plans;
    renderPlanPicker();
    const parts = [];
    if (data.added.length) parts.push(`${data.added.length} new`);
    if (data.changed.length) parts.push(`${data.changed.length} changed`);
    if (data.removed.length) parts.push(`${data.removed.length} gone`);
    if (data.skipped.length) parts.push(`${data.skipped.length} skipped`);
    const when = new Date().toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    if (!auto || data.added.length || data.changed.length || data.removed.length) {
      status.textContent = (parts.length ? parts.join(' · ') : 'no changes') + (auto ? ` (${when})` : '');
      status.title = data.skipped.length ? `skipped:\n${data.skipped.join('\n')}` : '';
    }
    if (!state.plans.some((p) => p.id === state.planId)) {
      // A run that finished: the plan it wrote takes the place of its side file.
      const done = before?.in_progress
        ? state.plans.find((p) => p.path === before.path.slice(0, -PARTIAL_SUFFIX.length))
        : undefined;
      state.edit.history = [];
      state.planId = done ? done.id : state.plans[0].id;
      $('plan').value = state.planId;
      await loadOrders(done ? state.order?.id : null);
      updateHash();
    } else if (data.changed.includes(state.planId)) {
      const now = state.plans.find((p) => p.id === state.planId);
      if (now?.in_progress && before?.in_progress) {
        await refreshOrders();
      } else {
        state.edit.history = [];
        await loadOrders(state.order?.id);
      }
    }
  } catch (error) {
    if (!auto) status.textContent = `could not reload: ${error.message}`;
  } finally {
    button.disabled = false;
    state.reloading = false;
    scheduleFollow();
  }
}

// The next reading of the plan files the page makes on its own (see FOLLOW_MS).
function scheduleFollow() {
  clearTimeout(state.followTimer);
  state.followTimer = null;
  if ($('reload-row').hidden) return;   // the server cannot read its plans again
  const running = state.plans.some((p) => p.in_progress);
  state.followTimer = setTimeout(() => reloadPlans(true), running ? FOLLOW_MS : LOOK_MS);
}

// The order list of the plan shown, again (a run in progress finished more orders); the order on screen stays.
async function refreshOrders() {
  const data = await getJson(`${planUrl()}/orders`);
  state.orders = data.orders;
  renderPlanSummary();
  const list = $('orders');
  const scroll = list.scrollTop;
  renderOrderList();
  list.scrollTop = scroll;
}

function renderPlanSummary() {
  const incomplete = state.orders.filter((o) => o.n_unpacked > 0).length;
  const running = state.plans.find((p) => p.id === state.planId)?.in_progress;
  $('plan-summary').textContent =
    `${state.orders.length} orders${running ? ' so far' : ''} · ${incomplete} incomplete · pallet ${state.binMm.join(' × ')} mm` +
    (running ? ` · packing, the list grows every ${FOLLOW_MS / 1000} s` : '');
}

async function loadPlans() {
  const data = await getJson('/api/plans');
  state.plans = data.plans;
  $('reload-row').hidden = !data.reloadable;
  renderPlanPicker();
  const select = $('plan');
  const hash = new URLSearchParams(location.hash.slice(1));
  const wanted = hash.get('plan');
  state.planId = state.plans.some((p) => p.id === wanted) ? wanted : state.plans[0].id;
  select.value = state.planId;
  await loadOrders(hash.get('order'));
  scheduleFollow();
}

async function loadOrders(keepOrder) {
  const data = await getJson(`${planUrl()}/orders`);
  state.binMm = data.bin_size_mm;
  state.orders = data.orders;
  renderPlanSummary();
  renderOrderList();
  if (keepOrder && state.orders.some((o) => o.id === keepOrder)) {
    await selectOrder(keepOrder);
  } else {
    clearOrder();
  }
}

function clearOrder() {
  state.selectToken += 1;
  state.pollToken += 1;
  stopPlaying();
  state.order = null;
  state.sim = null;
  state.selected = -1;
  state.selectedGround = -1;
  clearWorld();
  setSimBusy(false);
  $('simulate').disabled = true;
  updateEditControls();
  for (const id of ['verdict', 'info', 'legend', 'unpacked']) $(id).hidden = true;
  $('order-title').textContent = 'Select an order';
  $('order-stats').textContent = '';
  $('sim-status').textContent = '';
  $('empty').textContent = 'Pick an order on the left to see its packing.';
  $('empty').hidden = false;
  updatePlayback();
  updateHash();
}

async function switchPlan(planId) {
  const keep = state.order?.id;
  state.edit.history = [];
  state.planId = planId;
  await loadOrders(keep);
  updateHash();
}

// ---------------------------------------------------------------- selecting an order

async function selectOrder(id) {
  const token = ++state.selectToken;
  state.pollToken += 1;            // stop following a simulation of the previous order
  stopPlaying();
  state.sim = null;
  state.job = null;
  state.selected = -1;
  state.selectedGround = -1;
  state.showPlan = true;
  setSimBusy(false);
  $('sim-status').textContent = '';
  $('verdict').hidden = true;
  $('info').hidden = true;
  $('order-title').textContent = `Order ${id}`;
  $('order-stats').textContent = 'loading…';
  for (const li of $('orders').children) li.setAttribute('aria-selected', String(li.dataset.id === id));

  const order = await getJson(`${planUrl()}/orders/${encodeURIComponent(id)}`);
  if (token !== state.selectToken) return;   // another order or plan was picked meanwhile
  state.order = order;
  updateHash();
  state.binMm = order.bin_size_mm;
  clearWorld();
  buildPallet();
  buildBoxes();
  buildGround();
  applyPlan();
  applyColors();
  if (!state.userMovedCamera) frameCamera();

  const summary = state.orders.find((o) => o.id === id);
  const top = summary ? ` · top ${summary.top_mm.toFixed(0)} mm` : '';
  $('order-stats').textContent =
    `${order.boxes.length} of ${order.n_items} boxes placed${top}` +
    (summary ? ` · order volume ${(100 * summary.volume_share).toFixed(1)}% of the pallet` : '');
  $('empty').hidden = order.boxes.length > 0;
  if (!order.boxes.length) $('empty').textContent = 'This order\'s plan places no boxes.';
  renderUnpacked();
  $('simulate').disabled = order.boxes.length === 0;
  updatePlayback();
  updateEditControls();
}

function renderUnpacked() {
  const panel = $('unpacked');
  const items = state.order.unpacked;
  if (!items.length) { panel.hidden = true; return; }
  panel.innerHTML = `<h3>${items.length} not packed</h3><div class="muted">on the floor, right of the pallet</div>` + items
    .map((it, i) => `<div class="pick" data-ground="${i}">${escapeHtml(it.article)} · ${it['length/mm']}×${it['width/mm']}×${it['height/mm']} mm</div>`)
    .join('');
  for (const row of panel.querySelectorAll('[data-ground]')) {
    row.addEventListener('click', () => select(-1, Number(row.dataset.ground)));
  }
  panel.hidden = false;
}

// ---------------------------------------------------------------- simulation

function settingsFromForm() {
  return {
    check_type: $('check-type').value,
    teleport_interval_s: Number($('interval').value),
    settle_time_s: Number($('settle').value),
    static_duration_s: Number($('duration').value),
    shake_g: Number($('shake-g').value) / 9.81,   // the field is in m/s²; the server takes a share of gravity
    shake_moves: Number($('shake-moves').value),
  };
}

function setSimBusy(busy) {
  $('simulate').disabled = busy || !state.order || !state.order.boxes.length;
  $('cancel').hidden = !busy;
  $('progress').hidden = !busy;
  for (const id of ['check-type', 'interval', 'settle', 'duration', 'shake-moves', 'shake-g']) $(id).disabled = busy;
}

async function simulate() {
  const orderId = state.order.id;
  const token = ++state.pollToken;
  setSimBusy(true);
  $('progress').value = 0;
  $('sim-status').textContent = 'starting…';
  try {
    let job = await postJson(`${planUrl()}/orders/${encodeURIComponent(orderId)}/simulate`, settingsFromForm());
    state.job = job.id;
    while (job.status === 'queued' || job.status === 'running') {
      $('progress').value = job.progress;
      $('sim-status').textContent = job.status === 'queued' ? 'waiting for a free worker…' : `simulating… ${(100 * job.progress).toFixed(0)}%`;
      await sleep(POLL_MS);
      if (token !== state.pollToken) return;
      job = await getJson(`/api/jobs/${job.id}`);
    }
    if (token !== state.pollToken) return;
    if (job.status !== 'done') {
      $('sim-status').textContent = job.status === 'cancelled' ? 'cancelled' : `failed: ${job.error}`;
      return;
    }
    $('sim-status').textContent = 'loading recording…';
    const result = await getJson(`/api/jobs/${job.id}/result`);
    if (token !== state.pollToken) return;
    loadRecording(result);
  } catch (error) {
    $('sim-status').textContent = `error: ${error.message}`;
  } finally {
    if (token === state.pollToken) setSimBusy(false);
  }
}

function loadRecording(result) {
  const raw = atob(result.poses);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  const names = state.order.boxes.map((b) => b.name);
  if (result.bodies.length !== names.length || result.bodies.some((n, i) => n !== names[i])) {
    throw new Error('the recording does not match the order\'s boxes');
  }
  state.sim = {
    times: result.times,
    poses: new Float32Array(bytes.buffer),
    appear: result.appear_frame,
    baseOffset: result.base_offset,
    evaluation: result.evaluation,
    nBodies: result.bodies.length,
    settings: result.settings,
  };
  const ev = result.evaluation;
  const bad = ev.boxes.filter((v) => v && !v.within_threshold).length;
  const verdict = $('verdict');
  verdict.hidden = false;
  verdict.className = ev.is_stable ? 'good' : 'bad';
  verdict.textContent = ev.is_stable ? 'Stable' : `Unstable · ${bad} box${bad === 1 ? '' : 'es'} beyond threshold`;
  $('sim-status').textContent = `${result.times.length} frames · ${result.mj_steps.toLocaleString()} MuJoCo steps`;
  state.showPlan = false;
  state.frame = 0;
  state.simTime = 0;
  updatePlayback();
  applyColors();
  showInfo();
  startPlaying();
}

async function cancelSimulation() {
  if (!state.job) return;
  await postJson(`/api/jobs/${state.job}/cancel`, {});
}

// ---------------------------------------------------------------- playback

function lastTime() {
  return state.sim ? state.sim.times[state.sim.times.length - 1] : 0;
}

function frameAt(t) {
  const times = state.sim.times;
  let lo = 0, hi = times.length - 1;
  while (lo < hi) {           // last frame with time <= t
    const mid = (lo + hi + 1) >> 1;
    if (times[mid] <= t) lo = mid; else hi = mid - 1;
  }
  return lo;
}

function showFrame(f) {
  state.frame = f;
  applyFrame(f);
  $('timeline').value = String(f);
  const placed = state.sim.appear.filter((a) => a <= f).length;
  $('time').textContent = `t = ${state.sim.times[f].toFixed(1)} / ${lastTime().toFixed(1)} s · ${placed}/${state.sim.nBodies} placed`;
}

function updatePlayback() {
  const has = Boolean(state.sim);
  $('play').disabled = !has || state.showPlan;
  $('timeline').disabled = !has || state.showPlan;
  $('show-plan').disabled = !has;
  $('show-plan').textContent = state.showPlan ? 'Recording' : 'Plan';
  $('show-plan').title = state.showPlan ? 'Show the recorded simulation' : 'Show the planned positions';
  if (has) $('timeline').max = String(state.sim.times.length - 1);
  if (!has || state.showPlan) {
    if (state.order) applyPlan();
    $('time').textContent = 'plan';
  } else {
    showFrame(state.frame);
  }
}

function startPlaying() {
  if (!state.sim || state.showPlan) return;
  if (state.frame >= state.sim.times.length - 1) { state.frame = 0; state.simTime = 0; }
  state.simTime = state.sim.times[state.frame];
  state.playing = true;
  $('play').textContent = '❚❚';
}

function stopPlaying() {
  state.playing = false;
  $('play').textContent = '▶';
}

let lastTick = performance.now();
function tick(now) {
  const dt = Math.min(0.1, (now - lastTick) / 1000);
  lastTick = now;
  if (state.playing && state.sim && !state.showPlan) {
    state.simTime += dt * Number($('speed').value);
    if (state.simTime >= lastTime()) { state.simTime = lastTime(); stopPlaying(); }
    const f = frameAt(state.simTime);
    if (f !== state.frame) { showFrame(f); if (state.selected >= 0) showInfo(); }
  }
  controls.update();
  renderer.render(scene, camera);
  requestAnimationFrame(tick);
}

// ---------------------------------------------------------------- picking

const raycaster = new THREE.Raycaster();
let pointerDown = null;

function pointerRay(e) {
  const rect = canvas.getBoundingClientRect();
  const ndc = new THREE.Vector2(((e.clientX - rect.left) / rect.width) * 2 - 1, -((e.clientY - rect.top) / rect.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);
  return raycaster;
}

canvas.addEventListener('pointerdown', (e) => {
  pointerDown = [e.clientX, e.clientY];
  if (!state.edit.on || state.edit.saving || !state.order) return;
  if (state.edit.pending) { flushNudge(); return; }   // first store the box moved with the keys
  const hit = pointerRay(e).intersectObjects([...state.meshes.filter((m) => m.visible), ...state.ground], false)[0];
  if (!hit) return;
  // A box under the pointer: this drag moves the box, not the camera.
  controls.enabled = false;
  try { canvas.setPointerCapture(e.pointerId); } catch { /* not a pointer the browser tracks */ }
  const data = hit.object.userData;
  const which = data.ground !== undefined ? state.order.boxes.length + data.ground : data.index;
  state.edit.drag = { which, grab: world.worldToLocal(hit.point.clone()), boxes: null };
}, { capture: true });   // before the camera controls see the press
canvas.addEventListener('pointermove', (e) => {
  const drag = state.edit.drag;
  if (!drag) return;
  if (!drag.boxes) {
    if (Math.hypot(e.clientX - pointerDown[0], e.clientY - pointerDown[1]) <= 4) return;
    pickUp(drag);
  }
  dragTo(drag, pointerRay(e), e.shiftKey);
});
canvas.addEventListener('pointerup', (e) => {
  const drag = state.edit.drag;
  state.edit.drag = null;
  controls.enabled = true;
  canvas.classList.remove('dragging');
  if (drag && drag.boxes) { letGo(drag); return; }
  if (!pointerDown || Math.hypot(e.clientX - pointerDown[0], e.clientY - pointerDown[1]) > 4) return;
  const hit = pointerRay(e).intersectObjects([...state.meshes.filter((m) => m.visible), ...state.ground], false)[0];
  if (!hit) select(-1, -1);
  else if (hit.object.userData.ground !== undefined) select(-1, hit.object.userData.ground);
  else select(hit.object.userData.index, -1);
});

function select(box, ground) {
  state.selected = box;
  state.selectedGround = ground;
  for (const row of $('unpacked').querySelectorAll('[data-ground]')) {
    row.classList.toggle('selected', Number(row.dataset.ground) === ground);
  }
  applyColors();
  showInfo();
}

function showGroundInfo() {
  const it = state.order.unpacked[state.selectedGround];
  const rows = [
    ['product group', it.product_group],
    ['item', `${it.id} · #${it.sequence}`],
    ['size', `${it['length/mm']} × ${it['width/mm']} × ${it['height/mm']} mm`],
    ['weight', `${Number(it['weight/kg']).toFixed(2)} kg`],
    ['status', 'not packed: the plan leaves it out, so it is not simulated'],
  ];
  const panel = $('info');
  panel.innerHTML = `<h3>${escapeHtml(it.article)}</h3><table>${rows
    .map(([k, v]) => `<tr><td>${k}</td><td>${escapeHtml(String(v))}</td></tr>`)
    .join('')}</table>`;
  panel.hidden = false;
}

function showInfo() {
  const panel = $('info');
  if (state.order && state.selectedGround >= 0) { showGroundInfo(); return; }
  if (state.selected < 0 || !state.order) { panel.hidden = true; return; }
  const box = state.order.boxes[state.selected];
  const it = box.item;
  const rows = [
    ['product group', it.product_group],
    ['item', `${it.id} · #${it.sequence}`],
    ['size', `${box.size_mm.join(' × ')} mm${box.orientation ? ' (turned)' : ''}`],
    ['weight', `${Number(it.weight_kg).toFixed(2)} kg`],
    ['planned at', `${box.flb_mm.map((v) => Math.round(v)).join(', ')} mm`],
    ['rests on', restsOn(state.selected)],
  ];
  const verdict = state.sim?.evaluation.boxes[state.selected];
  if (verdict) {
    rows.push(['moved by', `${verdict.delta_mm.map((v) => v.toFixed(1)).join(', ')} mm`]);
    rows.push(['max tilt', `${verdict.max_tilt_deg.toFixed(1)}°`]);
    rows.push(['verdict', verdict.within_threshold ? 'within threshold' : 'beyond threshold']);
  }
  panel.innerHTML = `<h3>${escapeHtml(it.article)}</h3><table>${rows
    .map(([k, v]) => `<tr><td>${k}</td><td>${escapeHtml(String(v))}</td></tr>`)
    .join('')}</table>`;
  panel.hidden = false;
}

// ---------------------------------------------------------------- moving boxes by hand
// Sizes and positions in millimetres, as in the plan. A box goes exactly where it is put: nothing is checked, nothing
// lines it up, and no other box moves. Boxes may overlap, hang in the air or stand beside the pallet; what that
// packing does is for the simulation to show.

const TOUCH_MM = 1;      // faces this close touch
const EDIT_PREFIX = 'edit-';   // id prefix of a plan edited by hand, as in the server

// The boxes of the plan as they are placed.
function placementsOf(order) {
  return order.boxes.map((b) => ({
    sequence: b.item.sequence,
    x: b.flb_mm[0], y: b.flb_mm[1], z: b.flb_mm[2],
    sx: b.size_mm[0], sy: b.size_mm[1], sz: b.size_mm[2],
    orientation: b.orientation, on: true,
  }));
}

// Everything that can be moved: the boxes of the plan, then the boxes it leaves out (on the floor, `on` false).
function movables(order) {
  const aside = order.unpacked.map((it, i) => {
    const { center, size } = state.groundLayout[i];
    return {
      sequence: it.sequence,
      x: Math.round(1000 * (center[0] - size[0] / 2)), y: Math.round(1000 * (center[1] - size[1] / 2)), z: 1000 * FLOOR_Z,
      sx: it['length/mm'], sy: it['width/mm'], sz: it['height/mm'],
      orientation: 0, on: false,
    };
  });
  return [...placementsOf(order), ...aside];
}

const meshOf = (i) => (i < state.meshes.length ? state.meshes[i] : state.ground[i - state.meshes.length]);

function showPlacements(boxes) {
  boxes.forEach((w, i) => {
    const mesh = meshOf(i);
    mesh.scale.set(w.sx / 1000 - 1e-4, w.sy / 1000 - 1e-4, w.sz / 1000 - 1e-4);
    mesh.position.set((w.x + w.sx / 2) / 1000, (w.y + w.sy / 2) / 1000, (w.z + w.sz / 2) / 1000);
    mesh.quaternion.identity();
    mesh.visible = true;
  });
}

// What a box rests on (for information only): the share of its base on the boxes right under it.
function describeSupport(boxes, i) {
  const b = boxes[i];
  if (Math.abs(b.z) <= TOUCH_MM) return 'the pallet';
  let area = 0, n = 0;
  boxes.forEach((o, j) => {
    if (j === i || !o.on || Math.abs(o.z + o.sz - b.z) > TOUCH_MM) return;
    const ox = Math.min(b.x + b.sx, o.x + o.sx) - Math.max(b.x, o.x);
    const oy = Math.min(b.y + b.sy, o.y + o.sy) - Math.max(b.y, o.y);
    if (ox > 0 && oy > 0) { area += ox * oy; n += 1; }
  });
  if (n === 0) return 'nothing';
  return `${n} box${n === 1 ? '' : 'es'}, ${(100 * area / (b.sx * b.sy)).toFixed(0)}% of its base`;
}

function restsOn(i) {
  return describeSupport(placementsOf(state.order), i);
}

function describeHeld(boxes, i) {
  const b = boxes[i];
  return `at ${Math.round(b.x)}, ${Math.round(b.y)}, ${Math.round(b.z)} mm · on ${describeSupport(boxes, i)}`;
}

function pickUp(drag) {
  drag.boxes = movables(state.order);
  const b = drag.boxes[drag.which];
  // The point of the box that was grabbed stays under the pointer: where in the box it is, in millimetres.
  drag.inBox = [drag.grab.x * 1000 - b.x, drag.grab.y * 1000 - b.y, drag.grab.z * 1000 - b.z];
  const nPacked = state.order.boxes.length;
  state.selected = drag.which < nPacked ? drag.which : -1;
  state.selectedGround = drag.which < nPacked ? -1 : drag.which - nPacked;
  stopPlaying();
  state.showPlan = true;
  world.position.set(0, 0, 0);
  canvas.classList.add('dragging');
  applyColors();
}

// Moves the box in hand with the pointer: sideways at the height it is at, or, with Shift held, straight up and
// down. Nothing else happens: no lining up, no coming to rest, no limits.
function dragTo(drag, ray, vertical) {
  const boxes = drag.boxes, b = boxes[drag.which];
  // The grabbed point as it is now (metres).
  const held = new THREE.Vector3((b.x + drag.inBox[0]) / 1000, (b.y + drag.inBox[1]) / 1000, (b.z + drag.inBox[2]) / 1000);
  if (vertical) {
    // A vertical plane through the grabbed point, facing the camera: the pointer's height on it is the box's.
    const facing = camera.getWorldDirection(new THREE.Vector3());
    facing.z = 0;
    if (facing.lengthSq() < 1e-6) return;   // looking straight down: no height to read
    const plane = new THREE.Plane().setFromNormalAndCoplanarPoint(facing.normalize(), held);
    const point = ray.ray.intersectPlane(plane, new THREE.Vector3());
    if (!point) return;
    b.z = Math.round(point.z * 1000 - drag.inBox[2]);
  } else {
    const plane = new THREE.Plane(new THREE.Vector3(0, 0, 1), -held.z);
    const point = ray.ray.intersectPlane(plane, new THREE.Vector3());
    if (!point) return;
    b.x = Math.round(point.x * 1000 - drag.inBox[0]);
    b.y = Math.round(point.y * 1000 - drag.inBox[1]);
  }
  $('edit-status').textContent = describeHeld(Object.assign([...boxes], { [drag.which]: { ...b, on: true } }), drag.which);
  showPlacements(boxes);
}

// The box in hand is let go and stays where it is.
function letGo(drag) {
  const b = drag.boxes[drag.which];
  b.on = true;
  commitEdit(drag.boxes, b.sequence);
}

// The selected box with the other boxes, ready to be changed: from the move in progress, or a new one.
function startNudge() {
  if (!state.edit.on || state.edit.saving || state.edit.drag) return null;
  let pending = state.edit.pending;
  if (!pending) {
    if (state.selected < 0) return null;
    pending = state.edit.pending = { boxes: movables(state.order), which: state.selected, timer: 0 };
  }
  return pending;
}

// Shows a box changed with the keys and stores it shortly after the last key.
function showNudge(pending) {
  showPlacements(pending.boxes);
  $('edit-status').textContent = describeHeld(pending.boxes, pending.which);
  clearTimeout(pending.timer);
  pending.timer = setTimeout(flushNudge, 900);
}

// Moves the selected box a step with the arrow keys, in the direction the arrow points on the screen (along the
// pallet's nearer axis), or up and down (`lift`).
function nudge(right, up, lift, step) {
  const pending = startNudge();
  if (!pending) return;
  const b = pending.boxes[pending.which];
  if (lift) {
    b.z += lift * step;
  } else {
    const across = new THREE.Vector3(1, 0, 0).applyQuaternion(camera.quaternion);
    let away = new THREE.Vector3(0, 1, 0).applyQuaternion(camera.quaternion);
    if (Math.hypot(away.x, away.y) < 0.2) away = new THREE.Vector3(0, 0, -1).applyQuaternion(camera.quaternion);
    const vx = right * across.x + up * away.x, vy = right * across.y + up * away.y;
    if (Math.abs(vx) >= Math.abs(vy)) b.x += Math.sign(vx) * step; else b.y += Math.sign(vy) * step;
  }
  showNudge(pending);
}

// Lowers the selected box until it stands on the highest box under it (or on the pallet).
function dropSelected() {
  const pending = startNudge();
  if (!pending) return;
  const boxes = pending.boxes, b = boxes[pending.which];
  let z = 0;
  boxes.forEach((o, j) => {
    if (j === pending.which || !o.on || o.z + o.sz > b.z + TOUCH_MM) return;
    const ox = Math.min(b.x + b.sx, o.x + o.sx) - Math.max(b.x, o.x);
    const oy = Math.min(b.y + b.sy, o.y + o.sy) - Math.max(b.y, o.y);
    if (ox > TOUCH_MM && oy > TOUCH_MM) z = Math.max(z, o.z + o.sz);
  });
  b.z = z;
  showNudge(pending);
}

function flushNudge() {
  const pending = state.edit.pending;
  if (!pending) return;
  clearTimeout(pending.timer);
  state.edit.pending = null;
  commitEdit(pending.boxes, pending.boxes[pending.which].sequence);
}

// Turns the selected box (or the box in hand) a quarter about its centre.
function turnSelected() {
  const drag = state.edit.drag;
  const turn = (b) => {
    const cx = b.x + b.sx / 2, cy = b.y + b.sy / 2;
    [b.sx, b.sy] = [b.sy, b.sx];
    b.orientation = b.orientation ? 0 : 1;
    b.x = Math.round(cx - b.sx / 2);
    b.y = Math.round(cy - b.sy / 2);
  };
  if (drag && drag.boxes) {
    const b = drag.boxes[drag.which];
    const held = [b.x + drag.inBox[0], b.y + drag.inBox[1]];
    turn(b);
    drag.inBox[0] = held[0] - b.x;   // the pointer keeps its place over the turned box
    drag.inBox[1] = held[1] - b.y;
    showPlacements(drag.boxes);
    return;
  }
  const pending = startNudge();
  if (!pending) return;
  turn(pending.boxes[pending.which]);
  showNudge(pending);
}

// Takes the selected box out of the plan: it joins the boxes left out, on the floor beside the pallet.
function setAsideSelected() {
  if (state.edit.pending) flushNudge();
  if (!state.edit.on || state.edit.saving || state.edit.drag || state.selected < 0) return;
  const boxes = movables(state.order), b = boxes[state.selected];
  b.on = false;
  commitEdit(boxes, b.sequence);
}

const asPlacements = (boxes) => boxes.filter((b) => b.on)
  .map((b) => ({ sequence: b.sequence, flb_mm: [b.x, b.y, b.z], orientation: b.orientation }));

// Sends the boxes on the pallet to the server, which keeps them as a plan of its own, and shows that plan. The
// boxes not sent are set aside.
async function commitEdit(boxes, sequence) {
  await sendEdit(asPlacements(boxes), sequence, false);
}

async function sendEdit(placements, sequence, isUndo) {
  const order = state.order;
  const before = asPlacements(placementsOf(order));
  state.edit.saving = true;
  $('edit-status').textContent = 'saving…';
  try {
    const result = await postJson(`${planUrl()}/orders/${encodeURIComponent(order.id)}/edit`, { placements });
    if (!isUndo) state.edit.history.push(before);
    await showEditedPlan(result.plan_id, order.id, sequence);
    $('edit-status').textContent = result.saved ? `saved to ${result.saved}` : 'moved';
  } catch (error) {
    $('edit-status').textContent = `not moved: ${error.message}`;
    resetMeshes();
  } finally {
    state.edit.saving = false;
    updateEditControls();
  }
}

function resetMeshes() {
  state.order.boxes.forEach((box, i) => state.meshes[i].scale.set(...box.size));
  state.groundLayout.forEach(({ center, size }, i) => {
    state.ground[i].scale.set(...size);
    state.ground[i].position.set(...center);
  });
  updatePlayback();
}

async function showEditedPlan(planId, orderId, sequence) {
  const data = await getJson('/api/plans');
  state.plans = data.plans;
  state.planId = planId;
  renderPlanPicker();
  const picker = $('plan');
  picker.value = planId;
  const orders = await getJson(`${planUrl()}/orders`);
  state.orders = orders.orders;
  $('plan-summary').textContent = `${state.orders.length} order${state.orders.length === 1 ? '' : 's'} edited by hand · pallet ${state.binMm.join(' × ')} mm`;
  renderOrderList();
  await selectOrder(orderId);
  if (sequence === null || sequence === undefined) return;
  const packed = state.order.boxes.findIndex((b) => b.item.sequence === sequence);
  const aside = state.order.unpacked.findIndex((it) => it.sequence === sequence);
  if (packed >= 0) select(packed, -1);
  else if (aside >= 0) select(-1, aside);
}

async function undoEdit() {
  const before = state.edit.history.pop();
  if (!before || !state.order) return;
  const selected = state.selected >= 0 ? state.order.boxes[state.selected].item.sequence : null;
  await sendEdit(before, selected, true);
}

async function leaveEditedPlan() {
  const base = state.planId.startsWith(EDIT_PREFIX) ? state.planId.slice(EDIT_PREFIX.length) : state.planId;
  if (!state.plans.some((p) => p.id === base)) return;
  state.edit.history = [];
  $('plan').value = base;
  await switchPlan(base);
  $('edit-status').textContent = '';
}

function setEditing(on) {
  if (state.edit.pending) flushNudge();
  state.edit.on = on && Boolean(state.order);
  if (state.edit.on) {
    stopPlaying();
    state.showPlan = true;
    updatePlayback();
    $('edit-status').textContent = 'drag: sideways · Shift+drag: up/down · arrows, PgUp/PgDn: 10 mm (Shift 1) · R turn · G drop · Del set aside';
  } else {
    $('edit-status').textContent = '';
  }
  updateEditControls();
}

function updateEditControls() {
  const has = Boolean(state.order) && state.order.boxes.length + state.order.unpacked.length > 0;
  if (!has) state.edit.on = false;
  $('edit').disabled = !has;
  $('edit').classList.toggle('active', state.edit.on);
  canvas.classList.toggle('editing', state.edit.on);
  $('undo').hidden = !state.edit.on || state.edit.history.length === 0;
  $('undo').disabled = state.edit.saving;
  $('leave-edit').hidden = !(state.planId || '').startsWith(EDIT_PREFIX);
}

// ---------------------------------------------------------------- helpers

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function getJson(url) {
  const response = await fetch(url);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}

async function postJson(url, payload) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}

// ---------------------------------------------------------------- wiring

$('plan').addEventListener('change', (e) => switchPlan(e.target.value).catch((error) => {
  $('plan-summary').textContent = `could not load the plan: ${error.message}`;
}));
$('reload-plans').addEventListener('click', () => reloadPlans(false));
$('filter').addEventListener('input', renderOrderList);
$('only-incomplete').addEventListener('change', renderOrderList);
$('simulate').addEventListener('click', simulate);
$('cancel').addEventListener('click', cancelSimulation);
$('play').addEventListener('click', () => (state.playing ? stopPlaying() : startPlaying()));
$('timeline').addEventListener('input', (e) => {
  stopPlaying();
  showFrame(Number(e.target.value));
  state.simTime = state.sim.times[state.frame];
  if (state.selected >= 0) showInfo();
});
$('color-by').addEventListener('change', applyColors);
$('show-plan').addEventListener('click', () => {
  state.showPlan = !state.showPlan;
  stopPlaying();
  updatePlayback();
});
$('check-type').addEventListener('change', () => {
  const isStatic = $('check-type').value === 'static';
  document.querySelectorAll('.one-by-one').forEach((el) => { el.hidden = isStatic; });
  document.querySelectorAll('.static').forEach((el) => { el.hidden = !isStatic; });
});
$('edit').addEventListener('click', () => setEditing(!state.edit.on));
$('undo').addEventListener('click', undoEdit);
$('leave-edit').addEventListener('click', leaveEditedPlan);
document.addEventListener('keydown', (e) => {
  if (e.target.matches('input, select, textarea')) return;
  if (state.edit.on && !e.ctrlKey && !e.metaKey && !e.altKey) {
    const step = e.shiftKey ? 1 : 10;
    const moves = {
      ArrowLeft: [-1, 0, 0], ArrowRight: [1, 0, 0], ArrowUp: [0, 1, 0], ArrowDown: [0, -1, 0],
      PageUp: [0, 0, 1], PageDown: [0, 0, -1],
    };
    if (moves[e.code]) { e.preventDefault(); nudge(...moves[e.code], step); return; }
    if (e.code === 'KeyR') { e.preventDefault(); turnSelected(); return; }
    if (e.code === 'KeyG') { e.preventDefault(); dropSelected(); return; }
    if (e.code === 'Delete' || e.code === 'Backspace') { e.preventDefault(); setAsideSelected(); return; }
  }
  if (e.code === 'Space' && state.sim && !state.showPlan) {
    e.preventDefault();
    state.playing ? stopPlaying() : startPlaying();
  }
});

// For looking into the page from the browser's console (and for testing it).
window.petViewer = { state, camera, world, canvas };

resize();
frameCamera();
requestAnimationFrame(tick);
loadPlans().catch((error) => { $('plan-summary').textContent = `could not load orders: ${error.message}`; });
