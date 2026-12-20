"use strict";

const TOKEN = document.querySelector('meta[name="tarel-token"]').content;
const state = {
  data: null,
  selectedId: null,
  reviewId: null,
  objectKind: "all",
  reviewFilter: "pending",
  canvasMode: "space",
  structureLevel: null,
  systemOverviewScope: null,
  drilldownOverviewFilters: null,
  focusNames: null,
  focusSelection: null,
  focusSelectedOnly: false,
  showEntityResolution: false,
  showDerived: false,
  loadedHintEdges: new Map(),
  scopeFilters: null,
  trace: null,
  traceOnCanvas: false,
  cy: null,
  familyMode: undefined,
  familyPages: new Map(),
  viewRequest: 0,
  reviewData: null,
  reviewRequest: 0,
  reviewLoading: false,
  reviewError: null,
  objectListLimit: 150,
  objectListBound: false,
  zonesDirty: false,
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

async function api(path, payload, timeoutMs = 0) {
  const options = payload === undefined ? {headers: {"X-Tarel-Token": TOKEN}} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Tarel-Token": TOKEN},
    body: JSON.stringify(payload),
  };
  const controller = new AbortController();
  const timer = timeoutMs ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const response = await fetch(path, {...options, signal: controller.signal});
    const body = await response.json();
    if (!response.ok) {
      const failure = new Error(body.error?.message || `Request failed (${response.status})`);
      failure.code = body.error?.code || null;
      throw failure;
    }
    return body;
  } catch (error) {
    if (controller.signal.aborted) throw new Error("Loading timed out. Please retry.");
    throw error;
  } finally { clearTimeout(timer); }
}

async function load(familyMode = state.familyMode, focusNames = undefined, derivedSelection = undefined) {
  setFooter("Loading local artifacts…");
  const request = ++state.viewRequest;
  const focuses = focusNames ?? state.focusSelection?.focuses;
  const data = derivedSelection !== undefined
    ? await api("/api/optional/view", {kind: "derived_relations", enabled: derivedSelection, mode: familyMode || null, focuses: focuses || []})
    : familyMode === undefined
    ? await api("/api/bootstrap")
    : await api("/api/families/view", {mode: familyMode, derived: state.showDerived, ...(focuses ? {focuses} : {})});
  if (request !== state.viewRequest) return;
  const nextMode = data.object_families?.mode || null;
  if (nextMode !== state.familyMode || focusNames !== undefined) state.scopeFilters = null;
  state.data = data;
  state.drilldownOverviewFilters = null;
  state.showDerived = data.derived_enabled ?? derivedSelection ?? state.showDerived;
  clearLoadedHintEdges();
  $("#toggle-derived-relations").checked = state.showDerived;
  state.reviewData = null;
  state.reviewLoading = false;
  state.reviewError = null;
  state.reviewRequest += 1;
  state.familyMode = nextMode;
  state.familyPages.clear();
  if (!data.objects.some(item => item.id === state.selectedId)) state.selectedId = null;
  if (!data.review.some(item => item.id === state.reviewId)) state.reviewId = null;
  $("#family-mode").value = nextMode || "";
  state.focusSelection = state.data.focus_selection;
  state.focusNames = new Set(state.focusSelection?.focuses || []);
  initializeScopeFilters();
  if (data.architecture) {
    const firstArchitecture = !arch.snapshot;
    acceptArchitecture(data.architecture, firstArchitecture);
    if (firstArchitecture) state.canvasMode = "architecture";
  }
  const params = new URLSearchParams(window.location.search);
  if (params.get("mode") === "lineage") state.canvasMode = "lineage";
  const requestedObject = params.get("object");
  const requestedMatch = requestedObject && state.data.objects.find(item =>
    item.id === requestedObject || item.label === requestedObject || item.name === requestedObject
  );
  if (requestedMatch) { state.selectedId = requestedMatch.id; state.structureLevel = "objects"; state.canvasMode = "space"; }
  if (state.structureLevel === null) {
    state.structureLevel = defaultStructureLevel(visibleObjects());
    if (state.structureLevel === "systems") setPanel("inspector", false);
  }
  if (!state.selectedId) adoptFocusSelection();
  if (!state.reviewId) state.reviewId = nextReview()?.id || null;
  renderAll();
  // Metrics arrive separately: the bootstrap stays unchanged and never waits for them.
  if (typeof loadScopedMetrics === "function") loadScopedMetrics();
  if (typeof queryToolsScopeChanged === "function") queryToolsScopeChanged();
  $$('[data-canvas-mode]').forEach(button => button.classList.toggle("is-active", button.dataset.canvasMode === state.canvasMode));
  if (params.get("view") === "review") switchView("review");
  else if ($("#review-view").classList.contains("is-active")) await loadReview();
  if (params.get("trace")) {
    await trace(params.get("trace"));
    if (state.canvasMode === "lineage" && state.trace) showTraceOnCanvas();
  }
  setFooter("Ready");
}

function renderAll() {
  const data = state.data;
  $("#graph-name").textContent = data.title || data.graph;
  $("#revision").textContent = data.revision.slice(0, 12);
  $("#revision").title = `Graph revision ${data.revision}`;
  applyWritePermissions();
  renderReviewBadge();
  $("#new-zone").disabled = Boolean(state.familyMode);
  $("#new-zone").title = state.familyMode ? "Switch to physical objects before editing zones." : "";
  const hasLineage = Boolean(data.lineages.length);
  // Without lineage the choice does not exist; the View menu says how to load it.
  $('[data-canvas-mode="lineage"]').hidden = !hasLineage;
  $('[data-canvas-mode="lineage"]').title = "Show selected lineage documents";
  $("#lineage-load-hint").hidden = hasLineage;
  syncCanvasModeGroup();
  $("#entity-layer-option").hidden = !state.loadedHintEdges.size && !data.edges.some(isOptionalHintEdge);
  $("#entity-layer-option span").textContent = "Show loaded hint edges";
  $("#toggle-derived-relations").disabled = Boolean(state.familyMode);
  $("#toggle-derived-relations").checked = state.showDerived || Boolean(state.familyMode && data.objects.some(item => item.type === "derived_relation"));
  $("#toggle-derived-relations").title = state.familyMode ? "Family view owns its logical projection. Switch to physical objects to change this layer." : "Read logical-topology metadata on demand; no execution.";
  renderLogicalTopologyNotices();
  renderFamilyNotices();
  if (typeof syncAnomalyUI === "function") syncAnomalyUI();
  if (typeof renderHealthFilterBar === "function") renderHealthFilterBar();
  renderObjectList();
  renderFocuses();
  renderScopeFilters();
  if (typeof renderActiveFilterPills === "function") renderActiveFilterPills();
  if (typeof syncSearchScopePill === "function") syncSearchScopePill();
  renderGraph();
  renderInspector();
  renderZones();
  renderReview();
  renderManualLineage();
}

function renderLogicalTopologyNotices() {
  const notices = state.data.logical_topology_notices || [];
  const container = $("#logical-topology-notices");
  container.hidden = notices.length === 0;
  container.innerHTML = notices.map(item =>
    `<p><strong>Logical topology not shown</strong><span>${escapeHtml(item.graph)} · ${escapeHtml(item.message)}</span></p>`
  ).join("");
}

function renderFamilyNotices() {
  const summary = state.data.object_families;
  const container = $("#family-notices");
  container.hidden = !summary;
  if (!summary) return;
  container.innerHTML = `<p><strong>${summary.collapsed_member_count} physical members grouped</strong><span>${state.familyMode === "include_candidates" ? "Includes exploratory families · inspect before use." : "Family membership is not proof of a family-wide join."}</span></p>${summary.stale_graphs.map(graph => `<p><strong>Stale family omitted</strong><span>${escapeHtml(graph)} · Physical objects remain visible.</span></p>`).join("")}`;
}

function bindObjectListEvents() {
  if (state.objectListBound) return;
  const list = $("#object-list");
  if (!list) return;
  state.objectListBound = true;
  list.addEventListener("click", event => {
    const more = event.target.closest("#load-more-objects");
    if (more) {
      state.objectListLimit += 200;
      renderObjectList(false);
      return;
    }
    if (event.target.closest("[data-object-check]")) return;
    const row = event.target.closest(".object-row");
    if (row) selectObject(row.dataset.object);
  });
  list.addEventListener("keydown", event => {
    if ((event.key !== "Enter" && event.key !== " ") || event.target.closest("[data-object-check]")) return;
    const row = event.target.closest(".object-row");
    if (row) { event.preventDefault(); selectObject(row.dataset.object); }
  });
  list.addEventListener("change", event => {
    const input = event.target.closest("[data-object-check]");
    if (input && typeof toggleObjectContextSelection === "function") {
      toggleObjectContextSelection(input.dataset.objectCheck);
    }
  });
  list.addEventListener("dragstart", event => {
    const row = event.target.closest(".object-row[draggable='true']");
    if (row) event.dataTransfer.setData("text/tarel-object", row.dataset.object);
  });
}

function renderObjectList(resetLimit = true) {
  if (typeof projectSearchActive === "function" && projectSearchActive()) {
    renderProjectSearch();
    return;
  }
  bindObjectListEvents();
  if (resetLimit) state.objectListLimit = 150;
  const needle = $("#object-search").value.trim().toLowerCase();
  const objects = visibleObjects().filter(item =>
    (state.objectKind === "all" || item.type === state.objectKind) &&
    (typeof matchesHealthFilter !== "function" || matchesHealthFilter(item)) &&
    (!needle || item.label.toLowerCase().includes(needle) || annotationText(item).includes(needle))
  );
  const shown = objects.slice(0, state.objectListLimit);
  const remaining = objects.length - shown.length;
  $("#object-list").innerHTML = shown.map(item => {
    const memberships = focusMembership(item.id);
    const logical = ["derived_relation", "object_family"].includes(item.type);
    const family = item.type === "object_family";
    const objectState = item.state || item.annotation?.state || "missing";
    const ref = !logical && typeof objectContextRef === "function" ? objectContextRef(item) : "";
    const checked = ref && typeof queryTools !== "undefined" && queryTools.selectedObjects.has(ref);
    const micro = typeof healthMicroBadges === "function" ? healthMicroBadges(item) : "";
    const spark = typeof anomalyListSparkline === "function" ? anomalyListSparkline(item) : "";
    return `
    <div class="object-row${item.id === state.selectedId ? " is-active" : ""}" data-object="${escapeAttr(item.id)}" role="button" tabindex="0" draggable="${logical ? "false" : "true"}">
      ${logical ? '<span class="hit-check-spacer"></span>' : `<input type="checkbox" class="row-check" data-object-check="${escapeAttr(ref)}" aria-label="Select ${escapeAttr(item.name)} for context" ${checked ? "checked" : ""} />`}
      <span class="kind-icon">${family ? "F" : logical ? "D" : item.type === "view" ? "V" : "T"}</span>
      <span class="object-copy"><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.graph)} · ${escapeHtml(item.namespace)} · ${item.fields.length} fields${family ? ` · ${item.object_family.member_count} members` : ""}${memberships.length ? ` · ${memberships.length} focus${memberships.length === 1 ? "" : "es"}` : ""}</small></span>
      <span class="row-tail">${spark}${micro}<i class="state-dot ${escapeAttr(objectState)}" title="${escapeAttr(objectState)}"></i></span>
    </div>`;
  }).join("") + (remaining > 0
    ? `<div class="list-more-row"><button id="load-more-objects" type="button" class="quiet-button">Show ${Math.min(200, remaining).toLocaleString()} more · ${remaining.toLocaleString()} remaining</button></div>`
    : "") || '<div class="empty-state"><p>No matching objects.</p></div>';
}

function renderFocuses() {
  const catalog = state.data.focuses || [];
  $("#focus-panel").hidden = !catalog.length;
  const needle = $("#focus-search").value.trim().toLowerCase();
  const visible = catalog.filter(item =>
    (!state.focusSelectedOnly || state.focusNames.has(item.name)) &&
    (!needle || `${item.name} ${item.seed} ${item.sources.join(" ")}`.toLowerCase().includes(needle))
  );
  $("#focus-list").innerHTML = visible.map(item => `
    <label class="focus-row${item.current ? "" : " is-stale"}" title="${escapeAttr(item.stale_reason || item.seed)}">
      <input type="checkbox" data-focus-name="${escapeAttr(item.name)}" ${state.focusNames.has(item.name) ? "checked" : ""} ${item.current ? "" : "disabled"} />
      <span><strong>${escapeHtml(item.name)}</strong><small>${item.current ? `${item.graph_objects} graph objects · ${item.origins} origins` : "Stale · rebuild required"}</small></span>
      ${item.truncated || !item.current ? `<i class="focus-warning" title="${escapeAttr(item.stale_reason || "Truncated focus")}">!</i>` : ""}
    </label>`).join("") || '<div class="empty-state compact"><p>No matching focuses.</p></div>';
  $$('[data-focus-name]').forEach(input => input.addEventListener("change", () => {
    input.checked ? state.focusNames.add(input.dataset.focusName) : state.focusNames.delete(input.dataset.focusName);
    if (state.focusSelectedOnly) renderFocuses();
    else $("#focus-count").textContent = `${state.focusNames.size}/${catalog.length}`;
  }));
  $("#focus-count").textContent = `${state.focusNames.size}/${catalog.length}`;
  const selection = state.focusSelection;
  $("#focus-summary").innerHTML = selection?.focuses.length ? `
    <strong>${selection.focuses.length} active report filter${selection.focuses.length === 1 ? "" : "s"}</strong>
    <span>${selection.object_ids.length} graph objects · ${selection.members.length} assets · ${selection.origins.length} origins</span>
    ${selection.warnings.length ? `<small title="${escapeAttr(selection.warnings.join(" · "))}">⚠ ${selection.warnings.length} lineage warning${selection.warnings.length === 1 ? "" : "s"}</small>` : ""}` :
    '<span>Full workspace visible. Select one or more report paths to narrow the estate.</span>';
}

async function applyFocuses() {
  try {
    setFooter("Loading selected focuses…");
    if (state.familyMode) {
      state.trace = null;
      state.traceOnCanvas = false;
      await load(state.familyMode, [...state.focusNames].sort());
      return;
    }
    state.focusSelection = await api("/api/focus/select", {focuses: [...state.focusNames].sort()});
    state.data.scope_revision = state.focusSelection.scope_revision;
    state.viewRequest += 1;
    clearLoadedHintEdges();
    state.reviewData = null;
    state.reviewLoading = false;
    state.data.review_summary = {known: false};
    state.reviewRequest += 1;
    state.trace = null;
    state.traceOnCanvas = false;
    const visible = visibleObjects();
    if (!visible.some(item => item.id === state.selectedId)) adoptFocusSelection();
    renderAll();
    setFooter("Ready");
  } catch (error) {
    setFooter("Focus failed");
    toast(error.message);
  }
}

async function clearFocuses() {
  if (state.familyMode) {
    try {
      state.trace = null;
      state.traceOnCanvas = false;
      await load(state.familyMode, []);
      return true;
    } catch (error) { toast(error.message); setFooter("View unchanged"); return false; }
  }
  let selection;
  try { selection = await api("/api/focus/select", {focuses: []}); }
  catch (error) { toast(error.message); setFooter("View unchanged"); return false; }
  state.data.scope_revision = selection.scope_revision;
  state.viewRequest += 1;
  clearLoadedHintEdges();
  state.focusNames.clear();
  state.focusSelection = null;
  state.reviewData = null;
  state.reviewLoading = false;
  state.data.review_summary = {known: false};
  state.reviewRequest += 1;
  state.trace = null;
  state.traceOnCanvas = false;
  state.selectedId = null;
  setPanel("inspector", false);
  renderAll();
  return true;
}

function focusMembership(id) {
  return state.focusSelection?.members.find(item => item.id === id)?.focuses || [];
}

function emptyWorkspaceSystems(objects) {
  const populated = new Set((objects || []).map(item => item.system).filter(Boolean));
  const selectedSystems = state.scopeFilters?.systems;
  const workspaceSystems = [];
  for (const workspace of state.data?.workspaces || []) {
    for (const system of workspace.systems || []) {
      if (system?.name) workspaceSystems.push(system.name);
    }
  }
  return unique(workspaceSystems).filter(
    name =>
      !populated.has(name) &&
      (!(selectedSystems instanceof Set) || selectedSystems.has(name)),
  );
}

function initializeScopeFilters() {
  const workspaceSystems = [];
  for (const workspace of state.data?.workspaces || []) {
    for (const system of workspace.systems || []) {
      if (system?.name) workspaceSystems.push(system.name);
    }
  }
  const facets = {
    systems: unique([
      ...state.data.objects.map(item => item.system).filter(Boolean),
      ...workspaceSystems,
    ]),
    areas: unique(state.data.objects.map(item => item.area_ref).filter(Boolean)),
    graphs: unique(state.data.objects.map(item => item.graph)),
    schemas: unique(state.data.objects.map(item => item.schema_ref)),
    zones: unique(state.data.objects.flatMap(item => item.zones || [])),
  };
  if (!state.scopeFilters) {
    state.scopeFilters = Object.fromEntries(
      Object.entries(facets).map(([name, values]) => [name, new Set(values)]),
    );
  } else {
    for (const [name, values] of Object.entries(facets)) {
      const current = state.scopeFilters[name] || new Set();
      state.scopeFilters[name] = new Set(values.filter(value => current.has(value)));
    }
  }
  state.scopeFacets = facets;
}

function renderScopeFilters() {
  const labels = {systems: "Systems", areas: "Areas", graphs: "Graphs", schemas: "Schemas", zones: "Zones"};
  const totalCheckboxes = Object.values(state.scopeFacets).reduce((sum, values) => sum + values.length, 0);
  const searchHtml = totalCheckboxes > 15
    ? `<label class="focus-search scope-filter-search"><span>⌕</span><input id="scope-filter-search" type="search" placeholder="Filter systems, graphs, schemas…" autocomplete="off" /></label>`
    : "";
  $("#scope-filters").innerHTML = searchHtml + Object.entries(state.scopeFacets)
    .filter(([, values]) => values.length)
    .map(([facet, values]) => `<section class="scope-group"><header><strong>${labels[facet]}</strong><button data-scope-all="${facet}">All</button></header>${values.map(value => `<label data-scope-label="${escapeAttr(value.toLowerCase())}"><input type="checkbox" data-scope-facet="${facet}" value="${escapeAttr(value)}" ${state.scopeFilters[facet].has(value) ? "checked" : ""}/><span>${escapeHtml(value)}</span></label>`).join("")}</section>`)
    .join("");
  $("#scope-filter-search")?.addEventListener("input", event => {
    const q = event.target.value.trim().toLowerCase();
    $$("#scope-filters label[data-scope-label]").forEach(label => {
      label.hidden = Boolean(q) && !label.dataset.scopeLabel.includes(q);
    });
  });
  $$('[data-scope-facet]').forEach(input => input.addEventListener("change", () => {
    const selected = state.scopeFilters[input.dataset.scopeFacet];
    input.checked ? selected.add(input.value) : selected.delete(input.value);
    applyVisualScope();
  }));
  $$('[data-scope-all]').forEach(button => button.addEventListener("click", () => {
    const facet = button.dataset.scopeAll;
    state.scopeFilters[facet] = new Set(state.scopeFacets[facet]);
    applyVisualScope();
  }));
  const visible = visibleObjects().length;
  const total = state.data.objects.length;
  $("#scope-count").textContent = `${visible}/${total}`;
  const narrowed = visible !== total;
  $("#scope-panel").hidden = !narrowed && !Object.values(state.scopeFacets).some(values => values.length > 1);
  const reports = state.focusSelection?.focuses || [];
  const count = narrowed ? `${visible.toLocaleString("en-US")} of ${total.toLocaleString("en-US")} objects in view` : `All ${total.toLocaleString("en-US")} objects in view`;
  $("#active-scope").textContent = reports.length ? `${count} · Report filter: ${reports.join(", ")}` : count;
  // Searching "here" only differs from the project once the view is narrowed.
  $("#search-here").hidden = !narrowed;
  renderFiltersCount();
}

// One number for every restriction someone set; each filter keeps its own heading and meaning.
function activeFilterCount() {
  const facets = Object.entries(state.scopeFacets || {});
  const source = facets.filter(([facet, values]) => (state.scopeFilters?.[facet]?.size ?? values.length) < values.length).length;
  const reports = state.focusSelection?.focuses.length || 0;
  const refine = typeof refineFilterCount === "function" ? refineFilterCount() : 0;
  return source + reports + refine;
}

function renderFiltersCount() {
  const count = activeFilterCount();
  $("#filters-count").textContent = count ? String(count) : "";
  $("#filters-toggle").classList.toggle("has-filters", count > 0);
}

function toggleSidebarPanel(button, open = button.getAttribute("aria-expanded") !== "true") {
  button.setAttribute("aria-expanded", String(open));
  $(`#${button.getAttribute("aria-controls")}`).hidden = !open;
}

function applyVisualScope() {
  clearLoadedHintEdges();
  if (state.selectedId && !visibleObjects().some(item => item.id === state.selectedId)) {
    state.selectedId = null;
    setPanel("inspector", false);
  }
  renderScopeFilters();
  if (typeof renderHealthFilterBar === "function") renderHealthFilterBar();
  if (typeof renderActiveFilterPills === "function") renderActiveFilterPills();
  if (typeof syncSearchScopePill === "function") syncSearchScopePill();
  renderObjectList();
  renderGraph();
  renderInspector();
  renderZones();
  renderReview();
}

function visibleObjects() {
  const zoneNarrowed = state.scopeFilters.zones.size < state.scopeFacets.zones.length;
  const focusObjects = state.focusSelection?.focuses.length
    ? new Set(state.focusSelection.object_ids)
    : null;
  return state.data.objects.filter(item =>
    (!focusObjects || focusObjects.has(item.id) || focusObjects.has(item.logical_topology?.source)) &&
    (!item.system || state.scopeFilters.systems.has(item.system)) &&
    (!item.area_ref || state.scopeFilters.areas.has(item.area_ref)) &&
    state.scopeFilters.graphs.has(item.graph) &&
    state.scopeFilters.schemas.has(item.schema_ref) &&
    (!zoneNarrowed || (item.zones || []).some(zone => state.scopeFilters.zones.has(zone)))
  );
}

function unique(values) { return [...new Set(values)].sort((left, right) => left.localeCompare(right)); }

function clearLoadedHintEdges() {
  state.loadedHintEdges.clear();
  state.showEntityResolution = false;
  $("#toggle-entity-resolution").checked = false;
  $("#entity-layer-option").hidden = !state.data.edges.some(isOptionalHintEdge);
}

function isOptionalHintEdge(edge) {
  return ["entity_resolution_candidate", "reference_mapping"].includes(edge.type);
}

function graphEdgesForView(objectIds) {
  const loaded = state.showEntityResolution ? [...state.loadedHintEdges.values()] : [];
  const edges = [...new Map([...state.data.edges, ...loaded].map(edge => [edge.id, edge])).values()];
  return edges.filter(edge => objectIds.has(edge.source) && objectIds.has(edge.target) &&
    (state.showEntityResolution || !isOptionalHintEdge(edge)));
}

function graphRelationshipSummary(edges) {
  const hints = edges.filter(isOptionalHintEdge).length;
  const derivations = edges.filter(edge => edge.type === "derives").length;
  const relationships = edges.length - hints - derivations;
  return `${relationships} relationships${hints ? ` · ${hints} optional hints` : ""}${derivations ? ` · ${derivations} derivations` : ""}`;
}

function renderGraph() {
  toggleArchitectureSurface();
  if (state.canvasMode === "architecture" && arch.snapshot) { renderArchitecture(); return; }
  const data = state.data;
  const scopedObjects = visibleObjects();
  updateCanvasNavigation();
  if (typeof systemBlocksActive === "function" && systemBlocksActive() && typeof renderSystemBlocksCanvas === "function") {
    renderSystemBlocksCanvas(scopedObjects, state.canvasMode);
    state.lineagePathActive = false;
    updateLineagePathControls();
    return;
  }
  if (typeof renderBlockExpansionBar === "function") renderBlockExpansionBar();
  if (state.canvasMode === "space" && state.structureLevel === "systems") {
    renderSystemOverview(scopedObjects);
    return;
  }
  const connectedObjects = lineageObjectIds();
  const objects = state.canvasMode === "lineage" && connectedObjects.size
    ? scopedObjects.filter(item => connectedObjects.has(item.id))
    : scopedObjects;
  const objectIds = new Set(objects.map(item => item.id));
  const lanes = unique(objects.map(item => `${item.system || "Standalone"} · ${item.area || item.graph} · ${item.namespace}`));
  const counts = new Map();
  // Computed once: per-object evaluation made "All objects" quadratic on large estates.
  const groupedSpace = state.canvasMode === "space" && showSpaceGroups(objects);
  const elements = objects.map(item => {
    const laneName = `${item.system || "Standalone"} · ${item.area || item.graph} · ${item.namespace}`;
    const lane = lanes.indexOf(laneName);
    const index = counts.get(laneName) || 0;
    counts.set(laneName, index + 1);
    return {data: {id: item.id, label: item.name, type: item.type, state: item.state || item.annotation?.state || "missing", namespace: item.namespace, graph: item.graph, parent: groupedSpace ? spaceGroupIds(item).schema : undefined}, position: {x: lane * 300 + (index % 2) * 130, y: Math.floor(index / 2) * 82}};
  });
  if (state.canvasMode === "space") {
    elements.unshift(...spaceGroupElements(objects));
    const graphEdges = graphEdgesForView(objectIds);
    elements.push(...graphEdges.map(edge => ({data: {id: edge.id, source: edge.source, target: edge.target, type: edge.type, state: edge.metadata.state || "declared"}})));
  } else {
    elements.push(...lineageElements(objectIds));
  }
  if (state.cy) { if (state.canvasMode === "lineage") rememberLineageLayout(); state.cy.destroy(); }
  state.cy = cytoscape({
    container: $("#graph-canvas"), elements,
    layout: state.canvasMode === "space" || window.TarelAtlas?.active() ? {name: "preset", fit: true, padding: 75} : {name: "breadthfirst", directed: true, fit: true, padding: 115, spacingFactor: 1.25, animate: !state.traceOnCanvas, animationDuration: 260},
    ...lineageRenderOptions(elements),
    minZoom: .002, maxZoom: 2.3, wheelSensitivity: .18,
    style: [
      {selector: "node", style: {"background-color": "#181818", "border-color": "#5f5f68", "border-width": 1, "color": "#f4f4f5", "font-family": "Inter, sans-serif", "font-size": 11, "label": "data(label)", "shape": "round-rectangle", "text-max-width": 104, "text-wrap": "ellipsis", "text-valign": "center", "width": 112, "height": 42}},
      {selector: 'node[type = "view"]', style: {"border-color": "#22d3ee"}},
      {selector: 'node[type = "derived_relation"]', style: {"background-color": "#10202a", "border-color": "#2dd4bf", "border-style": "dashed", "shape": "round-tag"}},
      {selector: 'node[type = "object_family"]', style: {"background-color": "#25213a", "border-color": "#a78bfa", "border-width": 2, "shape": "round-rectangle"}},
      {selector: 'node[type = "object_family"][state = "candidate"]', style: {"border-style": "dashed"}},
      {selector: 'node[type = "asset"]', style: {"background-color": "#10202a", "border-color": "#22d3ee", "shape": "diamond"}},
      {selector: 'node[type = "procedure"], node[type = "query"], node[type = "script"]', style: {"background-color": "#4a2d73", "border-color": "#d8b4fe", "color": "#faf5ff", "shape": "hexagon"}},
      {selector: 'node[type = "group-system"]', style: {"background-opacity": .05, "border-color": "#6366f1", "border-style": "solid", "border-width": 2, "label": "data(label)", "text-valign": "top", "text-halign": "center", "padding": 34, "shape": "round-rectangle", "font-size": 12}},
      {selector: 'node[type = "group-area"]', style: {"background-opacity": .035, "border-color": "#52525b", "border-style": "dashed", "label": "data(label)", "text-valign": "top", "padding": 25, "shape": "round-rectangle", "font-size": 10}},
      {selector: 'node[type = "group-schema"]', style: {"background-opacity": .02, "border-color": "#303038", "border-style": "dotted", "label": "data(label)", "text-valign": "top", "padding": 18, "shape": "round-rectangle", "font-size": 9}},
      {selector: 'node[state = "draft"], node[state = "review_required"]', style: {"border-color": "#f59e0b", "border-width": 2}},
      {selector: 'node[state = "validated"]', style: {"border-color": "#10b981", "border-width": 2}},
      {selector: "node:selected", style: {"background-color": "#24243a", "border-color": "#818cf8", "border-width": 3}},
      {selector: "edge", style: {"curve-style": "bezier", "line-color": "#52525b", "target-arrow-color": "#71717a", "target-arrow-shape": "triangle", "width": 1, "opacity": .85}},
      {selector: 'edge[type = "relationship_candidate"]', style: {"line-style": "dashed", "line-color": "#f59e0b", "target-arrow-color": "#f59e0b"}},
      {selector: 'edge[type = "entity_resolution_candidate"]', style: {"line-style": "dashed", "line-color": "#a855f7", "target-arrow-color": "#a855f7", "width": 2}},
      {selector: 'edge[type = "entity_resolution_candidate"][state = "reviewed"]', style: {"line-style": "solid", "line-color": "#c084fc", "target-arrow-color": "#c084fc", "width": 2.5}},
      {selector: 'edge[type = "derives"]', style: {"line-style": "dotted", "line-color": "#22d3ee", "target-arrow-color": "#22d3ee", "width": 2}},
      {selector: 'edge[type = "reference_mapping"]', style: {"line-style": "dashed", "line-color": "#14b8a6", "target-arrow-color": "#14b8a6", "width": 2}},
      {selector: 'edge[type = "reference_mapping"][state = "reviewed"]', style: {"line-style": "solid", "line-color": "#2dd4bf", "target-arrow-color": "#2dd4bf", "width": 2.5}},
      {selector: 'edge[type = "lineage"]', style: {"line-color": "#818cf8", "target-arrow-color": "#a5b4fc", "width": 2.5, "opacity": .95}},
      {selector: 'edge[type = "process"]', style: {"line-style": "dashed", "line-color": "#22d3ee", "target-arrow-color": "#22d3ee"}},
      {selector: ".hidden", style: {"display": "none"}},
      {selector: ".dimmed", style: {"opacity": .42}},
      {selector: ".zone-focus", style: {"background-color": "#252547", "border-color": "#818cf8", "opacity": 1}},
      {selector: ".trace-focus", style: {"opacity": 1, "border-color": "#10b981", "border-width": 3}},
      {selector: ".search-dimmed", style: {"opacity": .2}},
      {selector: ".search-neighbor", style: {"opacity": .72, "border-color": "#818cf8"}},
      {selector: ".search-spotlight", style: {"opacity": 1, "border-color": "#6366f1", "border-width": 3}},
      {selector: ".health-empty", style: {"border-style": "dashed", "border-color": "#94a3b8", "border-width": 2, "opacity": .52}},
      {selector: ".health-orphan", style: {"border-color": "#f59e0b", "border-width": 3}},
      {selector: ".health-isolated-unannotated", style: {"border-color": "#f43f5e", "border-style": "dotted", "border-width": 2.5}},
      {selector: ".health-ok", style: {"border-color": "#10b981", "border-width": 2}},
      {selector: ".health-filter-dim", style: {"opacity": .2}},
      {selector: ".health-filter-match", style: {"opacity": 1, "border-width": 3}},
      {selector: ".pulse-anomalous", style: {"border-color": "#f43f5e", "border-width": 3.5, "background-color": "#2b161d"}},
      {selector: ".pulse-downstream", style: {"border-color": "#f59e0b", "border-style": "dashed", "border-width": 2.5}},
      {selector: ".pulse-active", style: {"border-color": "#10b981", "border-width": 2}},
      {selector: ".pulse-static", style: {"border-color": "#64748b", "border-width": 1.5}},
      {selector: ".measure-additive", style: {"border-color": "#10b981", "border-width": 3.5}},
      {selector: ".measure-semi", style: {"border-color": "#f59e0b", "border-width": 3.5}},
      {selector: ".measure-ratio", style: {"border-color": "#f43f5e", "border-width": 3.5}},
      {selector: ".measure-dim", style: {"opacity": .28}},
      {selector: "edge.measure-fanout", style: {"line-color": "#f59e0b", "target-arrow-color": "#f59e0b", "line-style": "dashed", "width": 3}},
      {selector: ".pulse-empty", style: {"border-style": "dashed", "border-color": "#94a3b8", "border-width": 2, "opacity": .52}},
      {selector: "edge[anomalyShift]", style: {"line-color": "#f59e0b", "target-arrow-color": "#f59e0b", "width": 3.5, "label": "data(shiftLabel)", "color": "#fef3c7", "font-size": 10, "font-weight": 700, "text-background-color": "#78350f", "text-background-opacity": .92, "text-background-padding": 3, "text-background-shape": "roundrectangle", "text-border-color": "#f59e0b", "text-border-width": 1, "text-border-opacity": .85}},
    ],
  });
  bindCanvasZoom();
  // One click inspects an object in place; a double click opens its neighbour view.
  const objectNodes = 'node[type = "table"], node[type = "view"], node[type = "derived_relation"], node[type = "object_family"]';
  state.cy.on("tap", objectNodes, event => inspectObject(event.target.id()));
  state.cy.on("dbltap", objectNodes, event => selectObject(event.target.id()));
  state.cy.on("tap", 'node[type = "asset"], node[type = "procedure"], node[type = "query"], node[type = "script"]', event => {
    const reference = event.target.data("reference");
    if (!reference) return;
    const analyzer = event.target.data("analyzer");
    const dialect = event.target.data("dialect");
    $("#lineage-drawer").hidden = false;
    $("#lineage-reference").value = reference;
    $("#lineage-status").className = "notice";
    $("#lineage-status").textContent = analyzer
      ? `Analysis: ${analyzer}${dialect ? ` · ${dialect}` : ""} · review state remains separate. Trace this asset to show its upstream path.`
      : "Trace this lineage asset to show its upstream path.";
  });
  bindLineageCanvas();
  if (state.selectedId && state.cy.$id(state.selectedId).length) state.cy.$id(state.selectedId).select();
  if (state.traceOnCanvas && state.trace) setTimeout(focusTrace, 0);
  if (typeof applyHealthCanvasDecorations === "function") applyHealthCanvasDecorations(state.cy);
  if (typeof applySearchSpotlight === "function" && typeof projectSearchActive === "function" && projectSearchActive() && queryTools.searchResult?.results?.hits) {
    applySearchSpotlight(queryTools.searchResult.results.hits);
  }
  state.lineagePathActive = false;
  updateLineagePathControls();
  const focusCount = state.focusSelection?.focuses.length || 0;
  $("#canvas-title").textContent = focusCount
    ? `Report filter · ${focusCount} report${focusCount === 1 ? "" : "s"}`
    : state.canvasMode === "space" ? "Information space" : state.lineageProcessNodes ? "Processes & data" : "Data flow";
  const emptySystems = emptyWorkspaceSystems(objects);
  const emptySuffix = emptySystems.length
    ? ` · ${emptySystems.length} empty system${emptySystems.length === 1 ? "" : "s"} (${emptySystems.join(", ")})`
    : "";
  $("#canvas-subtitle").textContent = state.canvasMode === "space"
    ? `${objects.length} objects · ${graphRelationshipSummary(graphEdgesForView(objectIds))} · ${lanes.length} schema spaces${emptySuffix}`
    : `${objects.length} graph objects · ${activeLineageFlows().edges.length} data flows${baseLineageFlows().truncated ? ` of ${baseLineageFlows().total_edges}` : ""}${focusCount ? ` · ${state.focusSelection.origins.length} origins` : ` · ${data.lineages.length} documents`}`;
}

function lineageObjectIds() {
  const objectIds = new Set(state.data.objects.map(item => item.id));
  const connected = new Set();
  for (const edge of activeLineageFlows().edges) {
    if (objectIds.has(edge.source)) connected.add(edge.source);
    if (objectIds.has(edge.target)) connected.add(edge.target);
  }
  if (state.traceOnCanvas && state.trace) {
    for (const hop of state.trace.hops) {
      for (const reference of [hop.source.reference, hop.target.reference]) {
        const id = resolveReference(reference);
        if (id && objectIds.has(id)) connected.add(id);
      }
    }
  }
  return connected;
}

function spaceGroupIds(item) {
  const systemName = item.system || "Standalone";
  const areaName = item.area || item.graph;
  return {
    system: `space-system::${systemName}`,
    area: `space-area::${systemName}::${areaName}`,
    schema: `space-schema::${systemName}::${areaName}::${item.graph}::${item.namespace}`,
  };
}

function spaceGroupElements(objects) {
  if (!showSpaceGroups(objects)) return [];
  const groups = new Map();
  for (const item of objects) {
    const ids = spaceGroupIds(item);
    groups.set(ids.system, {data: {id: ids.system, label: item.system || "Standalone graphs", type: "group-system"}});
    groups.set(ids.area, {data: {id: ids.area, label: item.area || item.graph, type: "group-area", parent: ids.system}});
    groups.set(ids.schema, {data: {id: ids.schema, label: `${item.graph} · ${item.namespace}`, type: "group-schema", parent: ids.area}});
  }
  return [...groups.values()];
}

function showSpaceGroups(objects) {
  return new Set(objects.map(item => `${item.system || ""}::${item.area || ""}::${item.graph}::${item.namespace}`)).size > 1;
}

function resolveReference(reference) {
  const needle = String(reference || "").toLowerCase();
  const objects = state.data.objects.filter(item => [item.id, item.object_id, item.label, item.reference].some(value => String(value || "").toLowerCase() === needle));
  if (objects.length === 1) return objects[0].id;
  const lineage = baseLineageFlows().nodes.filter(item => String(item.reference || "").toLowerCase() === needle);
  return lineage.length === 1 ? lineage[0].id : null;
}

function selectObject(id) {
  state.selectedId = id;
  renderObjectList(false);
  renderInspector();
  setPanel("objects", false);
  setPanel("inspector", true);
  if (state.cy) { state.cy.nodes().unselect(); state.cy.$id(id).select(); focusSelected(); }
}

// Select without re-laying out the canvas: the graph keeps its position and zoom.
function inspectObject(id) {
  state.selectedId = id;
  renderObjectList(false);
  renderInspector();
  setPanel("objects", false);
  setPanel("inspector", true);
  if (state.cy) { state.cy.nodes().unselect(); state.cy.$id(id).select(); }
}

function focusSelected() {
  ensureObjectCanvas();
  const selected = state.cy.$id(state.selectedId);
  if (!selected.length) return;
  const focus = selected.closedNeighborhood();
  const visible = focus.union(focus.nodes().ancestors());
  state.cy.elements().removeClass("hidden dimmed zone-focus");
  state.cy.elements().difference(visible).addClass("hidden");
  focus.layout({
    name: "concentric",
    animate: false,
    avoidOverlap: true,
    concentric: node => node.id() === state.selectedId ? 10 : 1,
    levelWidth: () => 1,
    minNodeSpacing: 42,
    startAngle: -Math.PI / 2,
    sweep: 2 * Math.PI,
  }).run();
  state.cy.fit(focus, 115);
  $("#canvas-title").textContent = `Neighbours · ${selectedObject()?.name || "object"}`;
  $("#canvas-subtitle").textContent = `${focus.nodes().length} objects · ${focus.edges().length} relationships · All objects restores the view`;
}

function selectedObject() { return state.data.objects.find(item => item.id === state.selectedId); }

// A group with only "Structure" left offers no choice, so it is not drawn.
function syncCanvasModeGroup() {
  const choices = [...document.querySelectorAll("#canvas-mode-group [data-canvas-mode]")].filter(button => !button.hidden);
  $("#canvas-mode-group").hidden = choices.length < 2;
}

function renderInspector() {
  const item = selectedObject();
  document.body?.classList.toggle("has-selection", Boolean(item));
  $("#trace-selected").disabled = !item?.reference || !state.data.lineages.length;
  $("#fit-graph").disabled = !item;
  $("#trace-selected").title = state.data.lineages.length ? "Trace the selected object's upstream lineage" : "No lineage documents loaded. Add --lineage when starting the UI.";
  if (!item) {
    $("#inspector").innerHTML = `${inspectorHeading("Object details", "Nothing selected")}<div class="empty-state"><h2>Select an object</h2><p>Choose a table from the list or graph.</p></div>`;
    return;
  }
  const connectedEdges = state.data.edges.filter(edge => edge.source === item.id || edge.target === item.id);
  if (item.type === "object_family") {
    renderFamilyInspector(item);
    return;
  }
  if (item.type === "derived_relation") {
    renderDerivedRelationInspector(item, connectedEdges);
    return;
  }
  const annotation = item.annotation;
  const relationships = connectedEdges.filter(edge => !["derives", "entity_resolution_candidate", "reference_mapping"].includes(edge.type));
  const facts = [["Role", annotation?.role], ["Grain", item.grain], ["Primary key", item.primary_key.join(", ")]];
  const known = facts.filter(([, value]) => value);
  const unknown = facts.filter(([, value]) => !value).map(([label]) => label.toLowerCase());
  const unknownLine = unknown.length ? `Not documented: ${unknown.join(", ")}.` : "";
  const fieldState = uniformFieldState(item.fields);
  $("#inspector").innerHTML = `
    ${inspectorHeading(`${item.type} · ${item.graph} · ${item.namespace}`, item.name, item.label, item.id)}
    ${typeof healthInspectorSummary === "function" ? healthInspectorSummary(item) : ""}
    ${typeof anomalyInspectorSection === "function" ? anomalyInspectorSection(item) : ""}
    ${typeof metricInspectorSection === "function" ? metricInspectorSection(item) : ""}
    ${typeof inspectorSearchMatchCard === "function" ? inspectorSearchMatchCard(item) : ""}
    ${sourceChangeNotice(item.source_change)}
    ${annotation ? `<section class="detail-section tarel-semantics"><h3>TAREL annotation</h3><p class="description">${escapeHtml(annotation.description)}</p>
      ${annotation.synonyms?.length ? fieldDetail("Synonyms", annotation.synonyms.join(" · ")) : ""}
      ${annotation.tags?.length ? fieldDetail("Tags", annotation.tags.join(" · ")) : ""}
      <small class="semantic-origin">Optional metadata on the existing object · autonomous drafts are usable</small></section>
    <section class="detail-section"><div class="fact-grid">${fact("State", stateLabel(annotation.state))}${known.map(([label, value]) => fact(label, value)).join("")}</div>${unknownLine ? `<p class="semantic-origin">${escapeHtml(unknownLine)}</p>` : ""}</section>`
    : `<section class="detail-section tarel-semantics"><p class="annotation-gap">No TAREL annotation yet.${known.map(([label, value]) => ` ${escapeHtml(label)}: <strong>${escapeHtml(value)}</strong>.`).join("")}${unknownLine ? ` ${escapeHtml(unknownLine)}` : ""}</p></section>`}
    ${annotation?.warnings?.length ? `<section class="detail-section"><h3>Warnings</h3><p class="logical-warning">${annotation.warnings.map(escapeHtml).join(" · ")}</p></section>` : ""}
    <section class="detail-section"><h3>Fields · ${item.fields.length}</h3>${fieldStateLine(fieldState, item.fields.length)}<div class="field-list">${item.fields.map(field => fieldAnnotationCard(field, !fieldState)).join("")}</div></section>
    ${relationshipList(relationships)}`;
  $$('[data-related-object]').forEach(button => button.addEventListener("click", () => selectObject(button.dataset.relatedObject)));
  $$(".field-quick-annotation").forEach(form => form.addEventListener("submit", saveQuickFieldAnnotation));
  if (typeof bindAnomalyInspectorEvents === "function") bindAnomalyInspectorEvents(item);
  if (typeof bindMetricInspectorEvents === "function") bindMetricInspectorEvents();
  mountOptionalInformation(item);
}

async function saveQuickFieldAnnotation(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (!form.reportValidity()) return;
  const values = new FormData(form);
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    await api("/api/annotation/edit", {
      graph: form.dataset.graph,
      reference: form.dataset.reference,
      patch: {
        description: values.get("description"),
        synonyms: lines(values.get("synonyms")),
        tags: lines(values.get("tags")),
      },
      reason: "Description added in the local TAREL UI.",
      revision: state.data.revisions[form.dataset.graph],
    });
    toast("Field annotation added as a usable draft.");
    await load();
  } catch (error) {
    toast(error.message);
    button.disabled = false;
  }
}

// Only a heading that names an object gets that object's summary; other panels have no such object.
function inspectorHeading(kind, name, reference = "", objectId = null) {
  return `<div class="inspector-head"${objectId ? ` data-inspector-object="${escapeAttr(objectId)}"` : ""}><p class="eyebrow">${escapeHtml(kind)}</p><h2>${escapeHtml(name)}</h2>${reference ? `<p class="mono">${escapeHtml(reference)}</p>` : ""}<button class="icon-button panel-close" data-close-panel="inspector" aria-label="Close object details">×</button></div>`;
}

function optionalDetails(title, count, content, trust = "") {
  if (!count) return "";
  const caution = /exploratory|unreviewed|stale|incomplete|failed|errors/i.test(trust);
  return `<details class="optional-details"><summary><span>${escapeHtml(title)} · ${count}</span>${trust ? `<small${caution ? ' class="caution"' : ""}>${escapeHtml(trust)}</small>` : ""}</summary><div class="optional-body">${content}</div></details>`;
}

function candidateTrust(edges) {
  const exploratory = edges.filter(edge => edge.metadata.requires_runtime_validation || edge.metadata.usage === "exploratory_only" || !["reviewed", "validated"].includes(edge.metadata.state));
  return exploratory.length ? `${exploratory.length} exploratory · validate before use` : "Reviewed · inspect evidence";
}

function relationshipList(edges) {
  if (!edges.length) return "";
  return `<section class="detail-section"><h3>Relationships · ${edges.length}</h3><div class="relationship-summary">${edges.map(edge => {
    const otherId = edge.source === state.selectedId ? edge.target : edge.source;
    const other = state.data.objects.find(candidate => candidate.id === otherId);
    return `<button class="quiet-button" data-related-object="${escapeAttr(otherId)}">${escapeHtml(other?.name || otherId)} · ${escapeHtml(edge.metadata.state || "declared")}</button>`;
  }).join("")}</div></section>`;
}

function renderFamilyInspector(item) {
  const family = item.object_family;
  const page = state.familyPages.get(item.id);
  const hidden = family.hidden_details;
  $("#inspector").innerHTML = `
    ${inspectorHeading(`Logical object family · ${item.graph}`, item.name, "", item.id)}
    <section class="detail-section"><div class="fact-grid">${fact("State", stateLabel(family.state))}${fact("Usage", family.usage)}${fact("Scope members", String(family.member_count))}${fact("Namespaces", String(family.namespace_count))}${fact("Grain", family.grain.join(" + ") || "—")}${fact("Revision", shortRevision(family.revision))}</div></section>
    <p class="logical-warning">Schema compatibility only. Membership does not prove partition disjointness, common business meaning or a family-wide join.${family.usage === "exploratory_only" ? " Exploratory only · validate at runtime." : ""}</p>
    <section class="detail-section"><h3>Common schema · ${item.fields.length}</h3><div class="logical-field-list">${item.fields.map(logicalOutputFieldCard).join("")}</div></section>
    <section class="detail-section"><h3>Metadata attributes</h3><p class="semantic-origin">Attribute values are derived only from object names or namespaces and returned with requested members.</p>${family.attributes.map(attribute => `<p class="field-detail"><strong>${escapeHtml(attribute.name)}</strong><span>${escapeHtml(attribute.source)}</span></p>`).join("") || '<p class="semantic-origin">None declared.</p>'}</section>
    <section class="detail-section"><h3>Collapsed member details</h3><div class="fact-grid">${fact("Relationships", String(hidden.physical_relationships))}${fact("Derived relations", String(hidden.derived_relations))}${fact("Reference mappings", String(hidden.reference_mappings))}${fact("Entity candidates", String(hidden.entity_candidates))}</div><p class="semantic-origin">Disable object families to inspect member annotations, relationships and lineage. Edges are never promoted to family-wide joins.</p></section>
    <section class="detail-section"><h3>Members · on demand</h3><p class="semantic-origin">Bounded metadata only; no table rows are queried. Page requests are pinned to this family revision and the server workspace and report/cube focus scope.</p><div id="family-member-list">${page ? page.members.map(member => `<article class="family-member"><strong>${escapeHtml(member.reference)}</strong>${Object.entries(member.attributes).map(([name, value]) => `<small>${escapeHtml(name)}: ${escapeHtml(value)}</small>`).join("")}</article>`).join("") || '<p class="semantic-origin">No members in this scope.</p>' : '<p class="semantic-origin">Members have not been loaded.</p>'}</div><div class="family-page-actions">${page ? `<span>${page.offset + (page.members.length ? 1 : 0)}–${page.offset + page.members.length} of ${page.matched_members}</span>${page.offset ? `<button class="quiet-button" data-family-offset="${Math.max(0, page.offset - page.limit)}">Previous</button>` : ""}${page.next_offset !== null ? `<button class="quiet-button" data-family-offset="${page.next_offset}">Next</button>` : ""}` : '<button class="quiet-button" data-family-offset="0">Load members</button>'}</div></section>`;
  $$("[data-family-offset]").forEach(button => button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const scopeRevision = state.data.object_families?.scope_revision;
      const viewRequest = state.viewRequest;
      const page = await api("/api/families/members", {
        graph: item.graph, family_id: family.id, revision: family.revision,
        mode: state.familyMode, offset: Number(button.dataset.familyOffset), limit: 50,
        focuses: state.focusSelection?.focuses || [], scope_revision: scopeRevision,
      });
      if (viewRequest === state.viewRequest && scopeRevision === state.data.object_families?.scope_revision && page.scope_revision === scopeRevision && state.data.objects.some(current => current.id === item.id && current.object_family?.revision === family.revision)) {
        state.familyPages.set(item.id, page);
        if (state.selectedId === item.id) renderFamilyInspector(item);
      }
    } catch (error) { toast(error.message); button.disabled = false; }
  }));
  mountOptionalInformation(item);
}

function renderDerivedRelationInspector(item, connectedEdges) {
  const logical = item.logical_topology || {};
  const source = state.data.objects.find(candidate => candidate.id === logical.source);
  const evidence = logical.evidence || [];
  const derives = connectedEdges.filter(edge => edge.type === "derives");
  $("#inspector").innerHTML = `
    ${inspectorHeading(`Logical object · ${item.namespace}`, item.name, `Derived from ${source?.label || logical.source_object || "unknown source"}`, item.id)}
    <section class="detail-section"><div class="fact-grid">
      ${fact("State", stateLabel(logical.state || item.state))}${fact("Usage", logical.usage || item.usage || "exploratory_only")}${fact("Grain", (logical.grain_fields || item.primary_key || []).join(" + ") || "—")}${fact("Output fields", String(item.fields.length))}
      ${fact("Steps", String((logical.step_kinds || []).length))}${fact("Evidence runs", String(evidence.length))}${fact("Plan revision", shortRevision(logical.plan_revision))}${fact("Topology revision", shortRevision(logical.document_revision))}
    </div></section>
    ${logical.requires_runtime_validation ? '<p class="logical-warning">Exploratory only · validate this derivation at runtime before analytical use.</p>' : ""}
    <section class="detail-section"><h3>Output schema · ${item.fields.length}</h3><div class="logical-field-list">${item.fields.map(logicalOutputFieldCard).join("")}</div></section>
    <section class="detail-section logical-operation"><h3>Logical operation</h3><p class="semantic-origin">Read-only typed topology; executable code and extraction pointers are intentionally not exposed here.</p><div class="logical-step-chain">${(logical.step_kinds || []).map((kind, index) => `<span><small>${index + 1}</small>${escapeHtml(kind)}</span>`).join('<i aria-hidden="true">→</i>') || "<em>No steps recorded</em>"}</div></section>
    ${optionalDetails("Derivation evidence", evidence.length, derivationEvidenceCards(evidence), evidence.some(record => record.error_count) ? "Errors reported" : "Aggregate observations")}
    ${optionalDetails("Reference mappings", connectedEdges.filter(edge => edge.type === "reference_mapping").length, referenceMappingCards(connectedEdges.filter(edge => edge.type === "reference_mapping")), candidateTrust(connectedEdges.filter(edge => edge.type === "reference_mapping")))}
    <section class="detail-section"><p class="semantic-origin">${derives.length} source-to-derived topology edge${derives.length === 1 ? "" : "s"} projected without changing the physical graph.</p></section>`;
  mountOptionalInformation(item);
}

function logicalOutputFieldCard(field) {
  return `<article class="logical-field-card"><span><strong>${escapeHtml(field.label)}</strong><small class="mono">${escapeHtml(field.data_type || "—")}</small></span><span><small>${escapeHtml(field.kind)}</small>${field.is_nullable ? "nullable" : "required"}</span></article>`;
}

function derivationEvidenceCards(evidence) {
  if (!evidence.length) return "";
  return `<section class="detail-section"><h3>Derivation evidence · ${evidence.length}</h3><div class="logical-evidence-list">${evidence.map(item => `<article class="source-semantic-card logical-evidence-card"><header><span><strong>${escapeHtml(item.id)}</strong><small>${escapeHtml(item.level)}</small></span><span class="source-state">${item.truncated ? "bounded" : "complete"}</span></header><div class="fact-grid">${fact("Input rows", String(item.input_count))}${fact("Output rows", String(item.output_count))}${fact("Errors", String(item.error_count))}${fact("Executor", `${item.executor?.name || "—"}@${item.executor?.version || "—"}`)}</div></article>`).join("")}</div></section>`;
}

function referenceMappingCards(edges) {
  if (!edges.length) return "";
  return `<section class="detail-section"><h3>Reference mappings · ${edges.length}</h3><p class="semantic-origin">Directed correspondences with aggregate evidence only; mapping values remain private.</p>${edges.map(edge => {
    const mapping = edge.metadata || {};
    const otherId = edge.source === state.selectedId ? edge.target : edge.source;
    const other = state.data.objects.find(candidate => candidate.id === otherId);
    const support = mapping.support || {};
    const challenge = mapping.challenge || {};
    const executor = support.executor || challenge.executor;
    return `<article class="source-semantic-card reference-mapping-card"><header><span><strong>${escapeHtml(other?.name || mapping.target_object || mapping.source_object || "Reference mapping")}</strong><small>${escapeHtml(mapping.source_object)}.${escapeHtml(mapping.source_field)} → ${escapeHtml(mapping.target_object)}.${escapeHtml(mapping.target_field)}</small></span>${sourceStateBadge(mapping.usage || mapping.state, mapping.usage || mapping.state, mapping.requires_runtime_validation)}</header><div class="fact-grid">${fact("State", stateLabel(mapping.state))}${fact("Cardinality", mapping.cardinality || "—")}${fact("Mapped references", String(mapping.mapping_count ?? "—"))}${fact("Support coverage", coveragePercent(support.coverage))}${fact("Challenge coverage", coveragePercent(challenge.coverage))}${fact("Counterexamples", String(challenge.counterexample_count ?? "—"))}${fact("Collision rate", coveragePercent(support.collision_rate))}${fact("Revision", shortRevision(mapping.revision))}</div>${executor ? `<p class="field-detail"><strong>Executor</strong><span>${escapeHtml(executor.id || "—")}@${escapeHtml(executor.version || "—")}</span></p>` : ""}${mapping.review ? `<p class="field-detail"><strong>Human review</strong><span>${escapeHtml(mapping.review.decision)} · ${escapeHtml(mapping.review.source)}</span></p>` : ""}${mapping.requires_runtime_validation ? '<p class="field-detail warning"><strong>Usage</strong><span>Exploratory only · validate at runtime</span></p>' : ""}</article>`;
  }).join("")}</section>`;
}

function shortRevision(value) {
  return value ? String(value).slice(0, 10) : "—";
}

function queryLinkedCoverageCards(coverages) {
  if (!coverages.length) return "";
  return `<section class="detail-section"><h3>Query-linked entity coverage · ${coverages.length}</h3><p class="semantic-origin">Ranking-slice coverage is independent from inventory, probes, and global mapping.</p>${coverages.map(coverage => {
    const measure = coverage.measure || {};
    const failures = Number(coverage.failed_component_count || 0);
    return `<article class="source-semantic-card"><header><span><strong>Query-linked Slice</strong><small>${escapeHtml(coverage.run_id)}</small></span>${sourceStateBadge(coverage.candidate_usage)}</header><p class="field-detail"><strong>Ranking scope</strong><span>Top-${escapeHtml(String(coverage.top_n))} · ${escapeHtml(measure.reference || "—")} · ${escapeHtml(measure.sort_direction || "—")}</span></p><p class="field-detail"><strong>Components fully reviewed</strong><span>${escapeHtml(String(coverage.completed_component_count))}/${escapeHtml(String(coverage.declared_component_count))}</span></p><p class="field-detail${failures ? " warning" : ""}"><strong>Failed components</strong><span>${escapeHtml(String(failures))}</span></p><div class="fact-grid">${fact("Inventory coverage", coveragePercent(coverage.inventory_coverage))}${fact("Query-slice coverage", coveragePercent(coverage.query_slice_coverage))}${fact("Probe coverage", coveragePercent(coverage.probe_coverage))}${fact("Global mapping coverage", coveragePercent(coverage.mapped_record_coverage))}</div></article>`;
  }).join("")}</section>`;
}

function entityResolutionCards(edges) {
  if (!edges.length) return "";
  return `<section class="detail-section"><h3>Entity-resolution hypotheses · ${edges.length}</h3><p class="semantic-origin">Candidates are information, not executable joins. Unreviewed rules require a runtime probe.</p>${edges.map(edge => {
    const evidence = edge.metadata;
    const otherId = edge.source === state.selectedId ? edge.target : edge.source;
    const other = state.data.objects.find(item => item.id === otherId);
    const threshold = evidence.threshold == null ? "—" : `${Math.round(evidence.threshold * 100)}%`;
    const executor = evidence.executor_id ? `${evidence.executor_id}@${evidence.executor_version}` : "Not recorded";
    const isSelfMatch = evidence.entity_scope === "self_object";
    const heading = isSelfMatch ? `Self match · ${evidence.self_object || other?.name || "Selected object"}` : (other?.name || "Unknown object");
    const fields = isSelfMatch ? (evidence.comparison_fields || []).join(" + ") : `${evidence.source_field} → ${evidence.target_field}`;
    const aliasDetails = evidence.identity_mapping_persisted
      ? `<p class="field-detail"><strong>Protected alias group</strong><span>${escapeHtml(evidence.identity_group_id || "—")} · ${escapeHtml(String(evidence.identity_member_count || 0))} keys · ${Math.round((evidence.identity_group_confidence || 0) * 100)}%</span></p>`
      : "";
    const selfDetails = isSelfMatch
      ? `<p class="field-detail"><strong>Record key</strong><span>${escapeHtml(evidence.record_key_field || "—")}</span></p><p class="field-detail"><strong>Contradiction guards</strong><span>${escapeHtml((evidence.guard_fields || []).join(" + ") || "—")}</span></p><p class="field-detail"><strong>Pair policy</strong><span>${escapeHtml(evidence.pair_policy || "—")}</span></p>${aliasDetails}${evidence.supersedes_candidate_id ? `<p class="field-detail"><strong>Supersedes</strong><span>${escapeHtml(evidence.supersedes_candidate_id)}</span></p>` : ""}`
      : "";
    return `<article class="source-semantic-card"><header><span><strong>${escapeHtml(heading)}</strong><small>${escapeHtml(fields)}</small></span>${sourceStateBadge(evidence.state, evidence.usage || evidence.state, evidence.requires_runtime_validation)}</header><div class="fact-grid">${fact("Evidence", evidence.evidence_level)}${fact("Evaluated", evidence.evaluated_count)}${fact("Candidate evidence coverage", coveragePercent(evidence.coverage))}${fact("Collisions", `${Math.round(evidence.collision_rate * 100)}%`)}${fact("Quality", evidence.quality_rating || "legacy")}${fact("Score", `${Math.round((evidence.quality_score ?? evidence.confidence) * 100)}%`)}${fact("Threshold", threshold)}${fact("Human review", evidence.human_reviewed ? "Yes" : "No")}</div><p class="description mono">${escapeHtml(evidence.rule_kind)} · ${escapeHtml((evidence.operations || []).join(" → "))}</p>${selfDetails}<p class="field-detail"><strong>Executor</strong><span>${escapeHtml(executor)} · ${escapeHtml(evidence.blocking_strategy || "blocking not recorded")}</span></p>${(evidence.quality_warnings || []).length ? `<p class="field-detail warning"><strong>Quality warnings</strong><span>${escapeHtml(evidence.quality_warnings.join(" · "))}</span></p>` : ""}${evidence.requires_runtime_validation ? '<p class="field-detail warning"><strong>Usage</strong><span>Exploratory only · validate at runtime</span></p>' : ""}</article>`;
  }).join("")}</section>`;
}

function coveragePercent(value) {
  if (!Number.isFinite(value) || value < 0 || value > 1) return "—";
  if (value === 1) return "100%";
  if (value === 0) return "0%";
  const percent = Math.round(value * 1000) / 10;
  if (percent >= 100) return "<100%";
  if (percent === 0) return "<0.1%";
  return `${percent}%`;
}

function sourceStateBadge(label, reviewState = label, requiresRuntimeValidation = false) {
  const confirmed = ["confirmed", "reviewed", "validated"].includes(reviewState) && !requiresRuntimeValidation;
  return `<span class="source-state${confirmed ? "" : " caution"}">${escapeHtml(label || "unknown")}</span>`;
}

// When every field carries the same state, one line says it instead of a pill on each field.
function uniformFieldState(fields) {
  const states = new Set(fields.map(field => field.annotation?.state || "missing"));
  return fields.length && states.size === 1 ? [...states][0] : null;
}

function fieldStateLine(fieldState, count) {
  if (!fieldState) return "";
  const text = fieldState === "missing" ? `No field descriptions (0/${count})` : `All ${count} fields: ${stateLabel(fieldState)}`;
  return `<p class="field-state-line" data-state="${escapeAttr(fieldState)}">${escapeHtml(text)}</p>`;
}

function fieldAnnotationCard(field, showState = true) {
  const annotation = field.annotation;
  const provenance = annotation?.provenance;
  const reviewEvents = Array.isArray(field.review?.events) ? field.review.events : [];
  const latestReview = reviewEvents[reviewEvents.length - 1];
  const sourceSemantics = field.source_semantics || [];
  const contextDocuments = field.annotation_context_documents || [];
  return `<details class="field-card">
    <summary>
      <span class="field-summary-copy"><strong>${escapeHtml(field.label)}</strong><small class="mono">${escapeHtml(field.data_type || "—")}</small>${annotation?.description ? `<small class="field-summary-description">${escapeHtml(annotation.description)}</small>` : ""}</span>
      <span class="field-summary-badges">${field.source_change ? '<span class="source-change-pill">Source changed</span>' : ""}${field.semantic_type ? `<span class="semantic-pill">${escapeHtml(field.semantic_type)}</span>` : ""}${typeof metricFieldPills === "function" ? metricFieldPills(field) : ""}${showState ? `<span class="state-badge" data-state="${escapeAttr(annotation?.state || "missing")}">${escapeHtml(stateLabel(annotation?.state || "missing"))}</span>` : ""}</span>
    </summary>
    <div class="field-annotation-body">
      ${sourceChangeNotice(field.source_change)}
      ${annotation ? `<p class="description">${escapeHtml(annotation.description)}</p>
        ${annotation.synonyms?.length ? fieldDetail("Synonyms", annotation.synonyms.join(" · ")) : ""}
        ${annotation.tags?.length ? fieldDetail("Tags", annotation.tags.join(" · ")) : ""}
        ${annotation.warnings?.length ? fieldDetail("Warnings", annotation.warnings.join(" · "), "warning") : ""}
        <details class="field-advanced"><summary>Evidence &amp; technical detail</summary><div class="field-advanced-body">
          <div class="fact-grid">${fact("Role", annotation.role || "—")}${fact("Semantic type", field.semantic_type || "—")}${fact("Confidence", annotation.confidence == null ? "—" : `${Math.round(annotation.confidence * 100)}%`)}${fact("Review", latestReview ? reviewActionLabel(latestReview.action) : "Not reviewed")}</div>
          ${annotation.confidence_reason ? fieldDetail("Confidence reason", annotation.confidence_reason) : ""}
          ${fieldEvidence(annotation.evidence || [])}
          <div class="field-provenance"><strong>Provenance</strong><span>${escapeHtml(provenance?.source || "unknown")}${provenance?.provider ? ` · ${escapeHtml(provenance.provider)}` : ""}${provenance?.model ? ` · ${escapeHtml(provenance.model)}` : ""}</span></div>
          ${latestReview ? fieldDetail(`Human review · ${reviewActionLabel(latestReview.action)}`, latestReview.reason) : ""}
          ${contextDocuments.length ? fieldDetail("Context documents", contextDocuments.map(item => `${item.id}@${item.revision}`).join(" · ")) : ""}
        </div></details>` : `<p class="field-missing">No TAREL field annotation yet.</p>${canWrite("graph") ? `<form class="field-quick-annotation" data-graph="${escapeAttr(selectedObject().graph)}" data-reference="${escapeAttr(field.reference)}"><label><span>Description</span><textarea name="description" required placeholder="What does this field mean?"></textarea></label><details><summary>Optional synonyms &amp; tags</summary><label class="form-half"><span>Synonyms · one per line</span><textarea name="synonyms"></textarea></label><label class="form-half"><span>Tags · one per line</span><textarea name="tags"></textarea></label></details><button class="quiet-button">Add annotation</button></form>` : ""}`}
      ${typeof metricFieldAction === "function" ? metricFieldAction(field) : ""}
      ${sourceSemantics.length ? `<div class="field-source-semantics"><strong>Imported source semantics</strong><div>${sourceSemantics.map(entry => `<span class="source-pill" title="${escapeAttr(entry.import_name)}">${escapeHtml(entry.name)}</span>`).join(" ")}</div></div>` : ""}
    </div>
  </details>`;
}

function sourceChangeNotice(change) {
  if (!change || !Array.isArray(change.reasons) || !change.reasons.length) return "";
  const reasons = change.reasons.map(reason => reason.replaceAll("_", " ")).join(" · ");
  const revision = typeof change.from_revision === "string" ? change.from_revision.slice(0, 12) : "unknown";
  return `<div class="source-change-notice"><strong>Source schema changed</strong><span>${escapeHtml(reasons)}</span><small>Previous graph ${escapeHtml(revision)}</small></div>`;
}

function fieldDetail(label, value, kind = "") {
  return `<div class="field-detail${kind ? ` ${escapeAttr(kind)}` : ""}"><strong>${escapeHtml(label)}</strong><span>${escapeHtml(value)}</span></div>`;
}

function fieldEvidence(evidence) {
  if (!evidence.length) return "";
  return `<div class="field-evidence"><strong>Evidence · ${evidence.length}</strong>${evidence.map(item => `<article><span>${escapeHtml(item.source)}</span><code>${escapeHtml(item.reference)}</code>${item.reason ? `<small>${escapeHtml(item.reason)}</small>` : ""}${item.value ? `<small>${escapeHtml(item.value)}</small>` : ""}</article>`).join("")}</div>`;
}

function semanticImportStrip() {
  const imports = state.data.semantic_imports || [];
  if (!imports.length) return "";
  return `<section class="semantic-import-strip"><div><strong>Source imports</strong><small>${imports.length} separate from TAREL annotations</small></div><div class="semantic-format-list">${imports.map(item => `<span class="semantic-format ${item.complete ? "complete" : "incomplete"}" title="${escapeAttr(`${item.name} · ${item.diagnostics} diagnostics`)}">${escapeHtml(item.format_name)}</span>`).join("")}</div></section>`;
}

function sourceSemanticCards(entries, title) {
  if (!entries.length) return "";
  return `<section class="detail-section source-semantics"><h3>${escapeHtml(title)} · ${entries.length}</h3><p class="semantic-origin">Imported values remain separate. Saving creates a TAREL overlay; the original source snapshot stays unchanged.</p>${entries.map(entry => `
    <form class="source-semantic-card source-semantic-form" data-import-name="${escapeAttr(entry.import_name)}" data-target-id="${escapeAttr(entry.target_id)}" data-revision="${escapeAttr(entry.import_revision)}">
      <header><span><strong>${escapeHtml(entry.display_label || entry.field_label || entry.name)}</strong><small>${escapeHtml(entry.import_name)} · ${escapeHtml(entry.kind)}</small></span><span class="source-state" data-review-state="${escapeAttr(entry.review_state || "imported")}">${escapeHtml((entry.review_state || "imported").replaceAll("_", " "))}</span></header>
      ${canWrite("graph") ? `<label><span>Description</span><textarea name="description">${escapeHtml(entry.description || "")}</textarea></label>
      <label class="form-half"><span>Synonyms · one per line</span><textarea class="short-textarea" name="synonyms">${escapeHtml((entry.synonyms || []).join("\n"))}</textarea></label>
      <label><span>Edit reason · optional</span><input name="reason" maxlength="2000" placeholder="${REASON_PLACEHOLDER}" /></label>`
      : `${readField("Description", entry.description || "No description")}${readField("Synonyms", (entry.synonyms || []).join(" · "))}`}
      <div class="source-actions"><small class="mono">${escapeHtml(entry.source_reference)}</small><button class="quiet-button" type="submit" data-write="graph">Save source overlay</button></div>
      ${entry.original ? `<details><summary>Original imported values</summary><p>${escapeHtml(entry.original.description || "No description")}</p><small>${escapeHtml((entry.original.synonyms || []).join(" · ") || "No synonyms")}</small></details>` : '<p class="semantic-origin">Original source snapshots are intentionally not included in this projection.</p>'}
    </form>`).join("")}</section>`;
}

function semanticCatalogEntries() {
  const entries = [];
  for (const model of state.data.semantic_models || []) {
    entries.push({...model, display_label: `Model · ${model.name}`});
    for (const metric of model.metrics || []) entries.push({...metric, display_label: `Metric · ${metric.name}`});
    for (const dataset of model.datasets || []) {
      if (!dataset.graph_node_id) entries.push({...dataset, display_label: `Unbound dataset · ${dataset.name}`});
      for (const field of dataset.fields || []) {
        if (!field.graph_node_id) entries.push({...field, display_label: `Unbound field · ${dataset.name}.${field.name}`});
      }
    }
    for (const relationship of model.relationships || []) {
      if (!relationship.graph_edge_id) entries.push({...relationship, display_label: `Unbound relationship · ${relationship.name}`});
    }
  }
  return entries;
}

function semanticImportDiagnostics() {
  const imports = state.data.semantic_imports || [];
  if (!imports.length) return "";
  return `<section class="detail-section source-diagnostics"><h3>Semantic imports · ${imports.length}</h3>${imports.map(item => `<details ${item.complete ? "" : "open"}><summary><strong>${escapeHtml(item.name)}</strong><span class="source-state">${item.complete ? "complete" : "incomplete"} · ${item.diagnostics} diagnostics</span></summary><div>${(item.diagnostic_items || []).map(diagnostic => `<p><strong>${escapeHtml(diagnostic.level)} · ${escapeHtml(diagnostic.code)}</strong><br>${escapeHtml(diagnostic.message)}<br><small class="mono">${escapeHtml(diagnostic.source_reference)}</small></p>`).join("") || "<p>No diagnostics.</p>"}</div></details>`).join("")}</section>`;
}

async function saveSourceSemantic(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (!form.reportValidity()) return;
  const values = new FormData(form);
  try {
    await api("/api/semantic/edit", {
      import_name: form.dataset.importName,
      target_id: form.dataset.targetId,
      revision: form.dataset.revision,
      patch: {description: emptyToNull(values.get("description")), synonyms: lines(values.get("synonyms"))},
      reason: decisionReason(values.get("reason"), "save"),
    });
    toast("Imported semantics updated; source snapshot preserved.");
    await load();
  } catch (error) { toast(error.message); }
}

function renderZones(force = false) {
  const contexts = [];
  for (const workspace of state.data.workspaces) for (const system of workspace.systems) for (const zone of system.zones) contexts.push({workspace, system, zone});
  const panel = $("#zones-panel");
  panel.hidden = !contexts.length && !canWrite("graph");
  $("#zone-count").textContent = String(contexts.length);
  if (!force && !panel.open) {
    state.zonesDirty = true;
    return;
  }
  state.zonesDirty = false;
  const broadShelf = typeof metricBroadShelf === "function" ? metricBroadShelf() : "";
  $("#zone-list").innerHTML = broadShelf + contexts.map((context, index) => `
    <article class="zone-card" data-zone-index="${index}"><header><strong>${escapeHtml(context.zone.name)}</strong><small>${context.zone.members.length}</small></header><p>${escapeHtml(context.zone.description || `${context.workspace.name} · ${context.system.name}`)}</p><div class="zone-members">${context.zone.members.map(member => { const object = objectForZoneMember(member); return `<button class="zone-member" data-focus-object="${escapeAttr(object?.id || "")}">${escapeHtml(object?.name || `${member.graph}:${member.object_id}`)}</button>`; }).join("")}</div>${typeof metricZoneShelf === "function" ? metricZoneShelf(context) : ""}</article>`).join("") || '<div class="zone-card"><strong>No zones yet</strong><p>Create one to group objects across schemas.</p></div>';
  $$(".zone-member").forEach(button => button.addEventListener("click", () => selectObject(button.dataset.focusObject)));
  if (typeof bindMetricShelfEvents === "function") bindMetricShelfEvents();
  $$(".zone-card[data-zone-index]").forEach(card => {
    const context = contexts[Number(card.dataset.zoneIndex)];
    card.addEventListener("click", event => { if (!event.target.closest(".zone-member, .metric-shelf")) highlightZone(context.zone); });
    card.addEventListener("dragover", event => { event.preventDefault(); card.classList.add("is-over"); });
    card.addEventListener("dragleave", () => card.classList.remove("is-over"));
    card.addEventListener("drop", async event => {
      event.preventDefault(); card.classList.remove("is-over");
      const objectId = event.dataTransfer.getData("text/tarel-object");
      if (!objectId) return;
      const members = context.zone.members.map(item => ({graph: item.graph, object_id: item.object_id}));
      const selected = state.data.objects.find(item => item.id === objectId);
      if (selected && !members.some(item => item.graph === selected.graph && item.object_id === selected.object_id)) members.push({graph: selected.graph, object_id: selected.object_id});
      await saveZone(context.workspace, context.system, context.zone, members);
    });
  });
}

function highlightZone(zone) {
  ensureObjectCanvas();
  if (!state.cy) return;
  state.cy.elements().removeClass("hidden dimmed zone-focus");
  state.cy.elements().addClass("dimmed");
  const members = zone.members.map(objectForZoneMember).filter(Boolean).map(item => state.cy.$id(item.id));
  members.forEach(node => { node.removeClass("dimmed").addClass("zone-focus"); node.connectedEdges().removeClass("dimmed"); });
  state.cy.fit(state.cy.collection(members), 100);
  $("#canvas-title").textContent = `Zone · ${zone.name}`;
}

function objectForZoneMember(member) {
  return state.data.objects.find(item => item.graph === member.graph && item.object_id === member.object_id);
}

async function saveZone(workspace, system, zone, members) {
  if (state.familyMode) return toast("Disable object families before editing zones.");
  if (!state.data.editable) return toast("Restart with --edit to change zones.");
  try {
    await api("/api/zone/save", {workspace: workspace.name, workspace_revision: workspace.revision, system: system.name, area: system.areas[0]?.name || "discovered", zone: zone.name, description: zone.description, members});
    toast(`Zone ${zone.name} updated.`); await load();
  } catch (error) { toast(error.message); }
}

function reviewRecords() { return state.reviewData?.review || []; }
function reviewPending(record) { return record.has_pending ?? (["draft", "review_required", "deferred"].includes(record.state) || record.pending_field_count > 0); }

function renderReviewBadge() {
  const summary = state.reviewData?.review_summary || state.data?.review_summary;
  const badge = $("#review-badge");
  badge.textContent = summary?.known ? String(summary.review_objects) : "?";
  badge.title = summary?.known ? `${counted(summary.pending_tables, "table proposal")} · ${counted(summary.pending_fields, "field proposal")} awaiting review. Display grouping does not change this count.` : "Review counts have not been loaded. Open Review to inspect the physical scope.";
}

async function loadReview() {
  const request = ++state.reviewRequest;
  state.reviewLoading = true;
  state.reviewError = null;
  renderReview();
  try {
    const payload = await api("/api/review/view", {focuses: state.focusSelection?.focuses || []}, 60000);
    if (request !== state.reviewRequest) return;
    state.reviewData = payload;
    state.reviewLoading = false;
    renderReviewBadge();
    renderReview();
  } catch (error) {
    if (request !== state.reviewRequest) return;
    state.reviewLoading = false;
    state.reviewError = error.message;
    renderReview();
  }
}

function renderReview() {
  if (!state.reviewData || state.reviewLoading || state.reviewError) {
    const message = state.reviewError ? `Review could not be loaded: ${state.reviewError}` : state.reviewLoading ? "Loading physical-scope review records…" : "Open Review to load table and field proposals independently of graph grouping.";
    $("#review-progress").textContent = message;
    $("#review-progress-bar").style.width = "0%";
    $("#review-list").innerHTML = "";
    $("#review-editor").innerHTML = `<div class="empty-state"><h2>${state.reviewError ? "Review unavailable" : "Annotation review"}</h2><p>${escapeHtml(message)}</p>${state.reviewError ? '<button id="retry-review" class="quiet-button">Retry</button>' : ""}</div>`;
    $("#retry-review")?.addEventListener("click", loadReview);
    renderEvidence(null);
    return;
  }
  const scopedReview = reviewRecords();
  const pending = scopedReview.filter(reviewPending);
  const summary = state.reviewData.review_summary;
  $("#review-progress").textContent = `${counted(summary.pending_tables, "table proposal")} · ${counted(summary.pending_fields, "field proposal")} pending · ${counted(summary.missing_tables, "table")} / ${counted(summary.missing_fields, "field")} missing annotations`;
  const decided = scopedReview.filter(item => !reviewPending(item) && item.state !== "missing").length;
  $("#review-progress-bar").style.width = `${summary.total_objects ? Math.round(decided / summary.total_objects * 100) : 0}%`;
  const records = state.reviewFilter === "pending" ? pending : scopedReview;
  if (!records.some(item => item.id === state.reviewId)) state.reviewId = records[0]?.id || null;
  $("#review-list").innerHTML = records.map(item => `
    <button class="review-item${item.id === state.reviewId ? " is-active" : ""}" data-review="${escapeAttr(item.id)}"><i class="state-dot ${item.pending_field_count ? "draft" : escapeAttr(item.state)}"></i><span><strong>${escapeHtml(item.label)}</strong><small>${item.pending_field_count ? `${item.pending_field_count} field proposal${item.pending_field_count === 1 ? "" : "s"} pending · ` : ""}${escapeHtml(item.annotation?.description || "No semantic description")}</small></span><span class="state-badge" data-state="${escapeAttr(item.state)}">${queueStateLabel(item)}</span></button>`).join("") || '<div class="empty-state"><p>No proposals in this filter.</p></div>';
  $$(".review-item").forEach(button => button.addEventListener("click", () => { state.reviewId = button.dataset.review; setPanel("review-queue", false); renderReview(); }));
  renderReviewEditor();
}

function currentReview() { return reviewRecords().find(item => item.id === state.reviewId); }
function nextReview() { return reviewRecords().find(reviewPending); }

function renderReviewEditor() {
  const record = currentReview();
  if (!record) {
    const emptyScope = !reviewRecords().length;
    $("#review-editor").innerHTML = `<div class="empty-state"><h2>${emptyScope ? "No objects in this scope" : "No pending proposals"}</h2><p>${emptyScope ? "Change the report or workspace scope to inspect annotations." : "No table or field proposals are waiting in this scope. Missing annotations remain listed under All."}</p></div>`;
    renderEvidence(null);
    return;
  }
  const annotation = record.annotation;
  const disabled = !annotation;
  const readOnly = !canWrite("graph");
  const contextDocuments = record.context_documents || [];
  const documentById = new Map((state.reviewData.knowledge_documents || []).map(item => [item.id, item]));
  const availableDocuments = (record.available_context_document_ids || []).map(id => documentById.get(id)).filter(Boolean);
  $("#review-editor").innerHTML = `
    <div class="review-title"><div><p class="eyebrow">${escapeHtml(record.type)} annotation</p><h2>${escapeHtml(record.label)}</h2><p>${counted(record.field_count, "field")}</p></div><span class="state-badge" data-state="${escapeAttr(record.state)}">${stateLabel(record.state)}</span></div>
    ${record.pending_field_count ? `<div class="review-field-notice"><strong>${record.pending_field_count} field proposals also need review.</strong><p>Approving only the table does not approve its fields. Inspect the field descriptions before applying a decision to them.</p><button id="inspect-review-fields" class="quiet-button">Inspect fields${state.familyMode ? " · physical view" : ""}</button></div>` : ""}
    ${knowledgeContextPanel(record, contextDocuments, availableDocuments)}
    ${!annotation ? `<div class="missing-callout"><strong>No provider proposal exists for this table.</strong><p>Generate one with the configured provider or coding agent, then return here for review. Add a private connector configuration and sampling only when required.</p><code>${escapeHtml(annotationCommand(record))}</code></div>` : readOnly ? reviewReadView(record) : `
    <form id="annotation-form" class="editor-form">
      <label><span>Business description</span><textarea name="description" required ${disabled ? "disabled" : ""}>${escapeHtml(annotation.description)}</textarea></label>
      <div class="field-grid"><label><span>Business role</span><input name="role" value="${escapeAttr(annotation.role || "")}" ${disabled ? "disabled" : ""} /></label><label><span>Grain</span><input name="grain" value="${escapeAttr(record.grain || "")}" ${disabled ? "disabled" : ""} /></label></div>
      <label class="form-half"><span>Synonyms · one per line</span><textarea class="short-textarea" name="synonyms" ${disabled ? "disabled" : ""}>${escapeHtml((annotation.synonyms || []).join("\n"))}</textarea></label>
      <label class="form-half"><span>Tags · one per line</span><textarea class="short-textarea" name="tags" ${disabled ? "disabled" : ""}>${escapeHtml((annotation.tags || []).join("\n"))}</textarea></label>
      <label><span>Warnings · one per line</span><textarea class="short-textarea" name="warnings" ${disabled ? "disabled" : ""}>${escapeHtml((annotation.warnings || []).join("\n"))}</textarea></label>
      <label><span>Human review reason · optional</span><input name="reason" maxlength="2000" placeholder="${REASON_PLACEHOLDER}" ${disabled ? "disabled" : ""} /></label>
      ${includeFieldsOption(record, disabled)}
    </form>
    <div class="editor-actions"><button class="danger-button" data-review-action="reject" ${disabled ? "disabled" : ""}>Reject</button><button class="quiet-button" data-review-action="later">Later</button><button class="quiet-button" data-review-action="save" ${disabled ? "disabled" : ""}>Save edits</button><span class="spacer"></span><button class="primary-button" data-review-action="approve" ${disabled ? "disabled" : ""}>Approve &amp; next</button></div>`}`;
  $$('[data-review-action]').forEach(button => button.addEventListener("click", () => reviewAction(button.dataset.reviewAction)));
  $("#inspect-review-fields")?.addEventListener("click", () => inspectReviewFields(record));
  renderEvidence(record);
}

// Reading a proposal: the values as text, empty ones left out, and navigation to the next one.
function reviewReadView(record) {
  const annotation = record.annotation;
  return `<section class="review-read">
      ${readField("Business description", annotation.description)}
      ${readField("Business role", annotation.role)}
      ${readField("Grain", record.grain)}
      ${readField("Synonyms", (annotation.synonyms || []).join(" · "))}
      ${readField("Tags", (annotation.tags || []).join(" · "))}
      ${readField("Warnings", (annotation.warnings || []).join("\n"), "warning")}
    </section>
    <div class="editor-actions"><small class="read-hint">Decisions need <code>${EDIT_COMMANDS.graph}</code>.</small><span class="spacer"></span><button class="quiet-button" data-review-action="later">Next proposal</button></div>`;
}

// The decision can include the fields that have a proposal; fields without one stay
// unchanged in the application. Say which fields are affected before submitting.
function includeFieldsOption(record, disabled) {
  const missing = record.missing_field_count || 0;
  const proposals = record.field_count - missing;
  if (!proposals) return `<p class="include-fields-note">This table has no field proposals; the decision applies to the table only.</p>`;
  const plural = proposals === 1 ? "" : "s";
  return `<label class="checkbox"><input name="include_fields" type="checkbox" ${disabled ? "disabled" : ""} ${missing ? 'aria-describedby="include-fields-why"' : ""} /><span>Apply the final decision to the ${proposals} field proposal${plural} too</span></label>
    ${missing ? `<p id="include-fields-why" class="include-fields-note">${missing} of ${record.field_count} fields have no proposal yet and stay unchanged.</p>` : ""}`;
}

async function inspectReviewFields(record) {
  try {
    if (state.familyMode) await load(null);
    state.canvasMode = "space";
    state.structureLevel = "objects";
    state.traceOnCanvas = false;
    switchView("graph");
    renderGraph();
    selectObject(record.id);
    $("#inspector .field-list")?.scrollIntoView({block: "start", behavior: "smooth"});
  } catch (error) { toast(error.message); }
}

function knowledgeContextPanel(record, used, available) {
  if (!used.length && !available.length) return "";
  const documents = used.length ? used : available;
  return `<details class="knowledge-context" ${used.length ? "open" : ""}>
    <summary><span>Knowledge context</span><small>${used.length} used · ${available.length} available now</small></summary>
    <p>Reference documents are optional provider input, not automatically accepted evidence.</p>
    <div class="knowledge-list">${documents.map(item => `<article><span><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(knowledgeScope(item.scope))} · ${escapeHtml(item.state)}${knowledgeRevisionState(item, used, available)}</small></span><code>${escapeHtml(item.revision.slice(0, 10))}</code></article>`).join("") || "<small>No scoped documents.</small>"}</div>
    <div class="knowledge-options"><small>Off · default</small><code>${escapeHtml(annotationCommand(record))}</code><small>Scoped documents</small><code>${escapeHtml(annotationCommand(record, true))}</code></div>
  </details>`;
}

async function reviewAction(action) {
  const record = currentReview();
  if (!record) return;
  if (action === "later") { advanceReview(record.id); return; }
  const form = $("#annotation-form");
  if (!form?.reportValidity()) return;
  const values = new FormData(form);
  const patch = {description: values.get("description"), role: emptyToNull(values.get("role")), grain: emptyToNull(values.get("grain")), synonyms: lines(values.get("synonyms")), tags: lines(values.get("tags")), warnings: lines(values.get("warnings"))};
  const reason = decisionReason(values.get("reason"), action);
  try {
    if (action === "save" || changed(record, patch)) {
      const result = await api("/api/annotation/edit", {graph: record.graph, reference: record.label, patch, reason, revision: state.reviewData.revisions[record.graph]});
      state.reviewData.revisions[record.graph] = result.revision;
    }
    if (action === "approve" || action === "reject") {
      await api("/api/annotation/decision", {graph: record.graph, reference: record.label, state: action === "approve" ? "validated" : "rejected", reason, include_fields: values.get("include_fields") === "on", revision: state.reviewData.revisions[record.graph]});
    }
    toast(action === "approve" ? "Annotation approved." : action === "reject" ? "Annotation rejected." : "Edits saved as a draft.");
    const previous = record.id; await load(); if (action !== "save") advanceReview(previous);
  } catch (error) {
    if (error.code === "annotation_not_found" && values.get("include_fields") === "on") {
      toast("Decision not saved: at least one field has no proposal yet. Decide the table without its fields, or create the missing field proposals first.");
      await load();
      return;
    }
    toast(error.message);
  }
}

function advanceReview(previousId) {
  const pending = reviewRecords().filter(item => reviewPending(item) && item.id !== previousId);
  state.reviewId = pending[0]?.id || null; renderReview();
}

function renderEvidence(record) {
  const heading = '<div class="evidence-heading"><div><p class="eyebrow">Proposal context</p><h2>Evidence</h2></div><button class="icon-button panel-close" data-close-panel="evidence" aria-label="Close evidence">×</button></div>';
  if (!record?.annotation) { $("#review-evidence").innerHTML = `${heading}<div class="empty-state"><h2>No evidence selected</h2><p>Select a proposal to inspect its evidence.</p></div>`; return; }
  const annotation = record.annotation;
  const documents = record.context_documents || [];
  $("#review-evidence").innerHTML = `${heading}${annotation.evidence.map(item => `<article class="evidence-card"><strong>${escapeHtml(item.source)}</strong><span>${escapeHtml(item.reference)}</span>${item.value ? `<small>${escapeHtml(item.value)}</small>` : ""}${item.reason ? `<small>${escapeHtml(item.reason)}</small>` : ""}</article>`).join("") || '<p class="guidance">No explicit evidence was recorded.</p>'}${documents.length ? `<div class="provenance"><h3>Documents supplied</h3>${documents.map(item => `<p><strong>${escapeHtml(item.title)}</strong><br><small>${escapeHtml(knowledgeScope(item.scope))} · ${escapeHtml(item.state)} · ${escapeHtml(item.revision.slice(0, 10))}</small></p>`).join("")}</div>` : ""}<div class="provenance"><h3>Provenance</h3><p>${escapeHtml(annotation.provenance?.source || "unknown")}${annotation.provenance?.provider ? ` · ${escapeHtml(annotation.provenance.provider)}` : ""}${annotation.provenance?.model ? ` · ${escapeHtml(annotation.provenance.model)}` : ""}</p>${annotation.confidence_reason ? `<p>${escapeHtml(annotation.confidence_reason)}</p>` : ""}</div>`;
}

function manualDocuments() {
  return state.data.lineage_documents.filter(item => item.manual);
}

function renderManualLineage() {
  const documents = manualDocuments();
  const container = $("#manual-lineage-list");
  if (!documents.length) {
    container.innerHTML = '<div class="empty-state compact"><p>No manual lineage overlay yet.</p><small>Add a job first, then connect a source and target through it.</small></div>';
  } else {
    container.innerHTML = documents.map(document => `
      <article class="manual-document">
        <header><span><strong>${escapeHtml(document.name)}</strong><small>${document.jobs.length} jobs · ${document.hops.length} hops</small></span><code>${escapeHtml(document.revision.slice(0, 10))}</code></header>
        <div class="manual-jobs">${document.jobs.map(job => `<div class="manual-job"><span class="kind-icon">${job.kind === "procedure" ? "SP" : "S"}</span><span><strong>${escapeHtml(job.qualified_name)}</strong><small>${escapeHtml(job.description || job.source_reference)}</small></span></div>`).join("")}</div>
        <div class="manual-hops">${document.hops.map(hop => `<div class="manual-hop"><span><strong>${escapeHtml(hop.source)}</strong><small>${escapeHtml(hop.role)}</small></span><span class="hop-relation">${escapeHtml(hop.operation)} →</span><span><strong>${escapeHtml(hop.target)}</strong><small>via ${escapeHtml(hop.job)}</small></span><span class="state-badge" data-state="${escapeAttr(hop.state)}">${stateLabel(hop.state)}</span>${hop.state === "draft" && canWrite("graph") ? `<span class="manual-review-actions"><button class="quiet-button" data-lineage-decision="reject" data-lineage="${escapeAttr(document.name)}" data-item="${escapeAttr(hop.item_id)}">Reject</button><button class="primary-button" data-lineage-decision="validate" data-lineage="${escapeAttr(document.name)}" data-item="${escapeAttr(hop.item_id)}">Approve</button></span>` : ""}</div>`).join("") || '<p class="guidance">No data-flow hops yet.</p>'}</div>
      </article>`).join("");
  }
  $$('[data-lineage-decision]').forEach(button => button.addEventListener("click", () => decideManualHop(button)));
}

async function decideManualHop(button) {
  const document = state.data.lineage_documents.find(item => item.name === button.dataset.lineage);
  const decision = button.dataset.lineageDecision;
  const answer = window.prompt(
    `${decision === "validate" ? "Why is this lineage hop correct?" : "Why should this hop be rejected?"} (optional)`, "",
  );
  if (answer === null) return;  // Cancel stops; an empty answer is recorded as "no reason given".
  const reason = decisionReason(answer, decision);
  try {
    await api("/api/lineage/decision", {lineage: document.name, item_id: button.dataset.item, decision, reason, revision: document.revision});
    toast(decision === "validate" ? "Lineage hop approved." : "Lineage hop rejected.");
    await load();
  } catch (error) { toast(error.message); }
}

function selectLineageForm(name) {
  $$('[data-lineage-form]').forEach(button => button.classList.toggle("is-active", button.dataset.lineageForm === name));
  $("#manual-job-form").hidden = name !== "job";
  $("#manual-hop-form").hidden = name !== "hop";
}

function populateManualForms() {
  const documents = manualDocuments();
  const defaultName = `${state.data.graph}-manual`;
  $("#manual-overlay-names").innerHTML = documents.map(item => `<option value="${escapeAttr(item.name)}"></option>`).join("");
  $("#graph-object-names").innerHTML = state.data.objects.map(item => `<option value="${escapeAttr(item.label)}"></option>`).join("");
  const jobOverlay = $("#manual-job-form [name=lineage]");
  if (!jobOverlay.value) jobOverlay.value = documents[0]?.name || defaultName;
  const hopOverlay = $("#manual-hop-form [name=lineage]");
  hopOverlay.innerHTML = documents.map(item => `<option value="${escapeAttr(item.name)}">${escapeHtml(item.name)}</option>`).join("");
  populateJobChoices();
}

function populateJobChoices() {
  const overlay = $("#manual-hop-form [name=lineage]").value;
  const document = manualDocuments().find(item => item.name === overlay);
  $("#manual-hop-form [name=job]").innerHTML = (document?.jobs || []).map(item => `<option value="${escapeAttr(item.qualified_name)}">${escapeHtml(item.qualified_name)}</option>`).join("");
}

function openLineageDialog(form = "job") {
  if (!state.data.editable) return toast("Restart with --edit to add manual lineage.");
  populateManualForms();
  if (form === "hop" && !manualDocuments().some(item => item.jobs.length)) {
    form = "job";
    toast("Add a job before creating a lineage hop.");
  }
  selectLineageForm(form);
  $("#lineage-dialog").showModal();
}

async function createManualJob(event) {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(event.currentTarget));
  const existing = state.data.lineage_documents.find(item => item.name === values.lineage);
  try {
    await api("/api/manual/job", {...values, revision: existing?.revision || null});
    toast(`Job ${values.qualified_name} added.`);
    await load();
    populateManualForms();
    selectLineageForm("hop");
  } catch (error) { toast(error.message); }
}

async function createManualHop(event) {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(event.currentTarget));
  const document = state.data.lineage_documents.find(item => item.name === values.lineage);
  try {
    await api("/api/manual/hop", {...values, line_start: Number(values.line_start), line_end: Number(values.line_end), revision: document.revision});
    $("#lineage-dialog").close();
    $("#lineage-drawer").hidden = false;
    toast(`Draft lineage hop added through ${values.job}.`);
    await load();
  } catch (error) { toast(error.message); }
}

// An unresolved name's own name says which scope it belongs to; its reference cannot.
function traceLabel(item) {
  return item.kind === "unresolved" ? item.name : item.reference;
}

async function trace(reference) {
  if (!state.data.lineages.length) { $("#lineage-drawer").hidden = false; $("#lineage-status").className = "notice error"; $("#lineage-status").textContent = "Restart with one or more --lineage options."; return; }
  $("#lineage-drawer").hidden = false; $("#lineage-reference").value = reference; $("#lineage-status").className = "notice"; $("#lineage-status").textContent = "Resolving selected lineage documents…";
  try {
    const result = await api("/api/lineage/upstream", {reference, lineages: state.data.lineages, max_hops: 40, states: ["draft", "review_required", "validated"]});
    state.trace = result;
    state.traceOnCanvas = false;
    $("#show-trace-canvas").hidden = false;
    $("#lineage-title").textContent = traceLabel(result.start);
    $("#lineage-status").textContent = `${result.hops.length} hops · ${result.origins.length} origins${result.truncated ? " · truncated" : ""}${result.warnings.length ? ` · ${result.warnings.join(" ")}` : ""}`;
    $("#lineage-origins").innerHTML = result.origins.map(item => `<span class="origin">Origin · ${escapeHtml(traceLabel(item))}</span>`).join("");
    $("#lineage-hops").innerHTML = result.hops.map(hop => `<article class="hop"><span class="hop-depth">${hop.depth}</span><span><strong>${escapeHtml(traceLabel(hop.source))}</strong><small>${escapeHtml(hop.source.kind)}</small></span><span class="hop-relation">${escapeHtml(hop.relation)} →</span><span><strong>${escapeHtml(traceLabel(hop.target))}</strong><small>${escapeHtml(hop.state)}${hop.via_definition ? ` · via ${escapeHtml(hop.via_definition)}` : ""}</small>${hop.evidence?.reason ? `<small class="hop-evidence">Evidence · ${escapeHtml(hop.evidence.reason)}</small>` : ""}${hop.write_evidence?.reason ? `<small class="hop-evidence">Write · ${escapeHtml(hop.write_evidence.reason)}</small>` : ""}</span></article>`).join("") || '<div class="empty-state"><p>No upstream hops found.</p></div>';
  } catch (error) { state.trace = null; state.traceOnCanvas = false; $("#show-trace-canvas").hidden = true; $("#lineage-status").className = "notice error"; $("#lineage-status").textContent = error.message; $("#lineage-origins").innerHTML = ""; $("#lineage-hops").innerHTML = ""; }
}

function showTraceOnCanvas() {
  if (!state.trace) return;
  state.canvasMode = "lineage";
  state.traceOnCanvas = true;
  $$('[data-canvas-mode]').forEach(button => button.classList.toggle("is-active", button.dataset.canvasMode === "lineage"));
  $("#lineage-drawer").hidden = true;
  renderGraph();
}

function openZoneDialog() {
  if (state.familyMode) return toast("Disable object families before editing zones.");
  if (!state.data.editable) return toast("Restart with --edit to create zones.");
  const selected = selectedObject();
  if (selected?.type === "derived_relation") return toast("Logical objects are read-only projections and cannot be zone members.");
  $("#zone-selection").textContent = selected ? `Initial member: ${selected.label}` : "Select an object first."; $("#zone-dialog").showModal();
}

async function createZone(event) {
  if (state.familyMode) { event.preventDefault(); return toast("Disable object families before editing zones."); }
  event.preventDefault(); const selected = selectedObject(); if (!selected) return toast("Select an object first.");
  if (selected.type === "derived_relation") return toast("Logical objects are read-only projections and cannot be zone members.");
  const values = Object.fromEntries(new FormData(event.currentTarget));
  try { await api("/api/zone/save", {...values, members: [{graph: selected.graph, object_id: selected.object_id}]}); $("#zone-dialog").close(); toast(`Zone ${values.zone} created.`); await load(); } catch (error) { toast(error.message); }
}

function switchView(view) {
  $$(".tab[data-view]").forEach(button => button.classList.toggle("is-active", button.dataset.view === view));
  $$(".view").forEach(section => section.classList.toggle("is-active", section.id === `${view}-view`));
  if (view === "graph" && state.cy) setTimeout(() => {
    state.cy.resize();
    if (systemOverviewActive() && window.TarelAtlas?.active()) window.TarelAtlas.showSystems(state.cy);
    else state.cy.fit(undefined, 70);
  }, 0);
  if (view === "review" && !state.reviewData && !state.reviewLoading) loadReview();
  for (const panel of ["objects", "review-queue", "evidence"]) setPanel(panel, false);
}

function setPanel(name, open) {
  const triggers = {objects: "#open-objects", inspector: "#open-inspector", "review-queue": "#open-review-queue", evidence: "#open-evidence"};
  document.body.classList.toggle(`${name}-open`, open);
  if (name === "inspector") document.body.classList.toggle("inspector-closed", !open);
  $(triggers[name])?.setAttribute("aria-expanded", String(open));
  if (state.cy && name === "inspector") setTimeout(() => state.cy.resize(), 0);
  if (open && name === "objects") $("#object-search").focus();
}

// The one place that decides what this session may write. Every write control carries
// data-write="graph" or data-write="architecture"; without the permission it is not shown
// at all, so a read-only session reads as reading instead of as a greyed-out form.
const EDIT_COMMANDS = {graph: "tarel ui --edit", architecture: "tarel ui --architecture-edit"};

function canWrite(surface = "graph") {
  if (surface === "architecture") return Boolean(typeof arch !== "undefined" && arch.snapshot?.editable);
  return Boolean(state.data?.editable);
}

function applyWritePermissions() {
  document.body?.classList.toggle("can-write-graph", canWrite("graph"));
  document.body?.classList.toggle("can-write-architecture", canWrite("architecture"));
  renderModeChip();
}

// The chip names the mode and, when reading only, the command that allows changes.
function renderModeChip() {
  const architecture = Boolean(document.body?.classList.contains("architecture-mode"));
  const surface = architecture ? "architecture" : "graph";
  const editable = canWrite(surface);
  const chip = $("#mode");
  // The command is code, so the font cannot fuse "--" into a dash.
  chip.innerHTML = !editable ? `Read only · <code>${escapeHtml(EDIT_COMMANDS[surface])}</code>`
    : escapeHtml(architecture ? `Map editable · graph ${canWrite("graph") ? "editable" : "read-only"}` : "Edit enabled");
  chip.title = editable ? "" : `Restart with ${EDIT_COMMANDS[surface]} to ${architecture ? "change the architecture map" : "record decisions and change metadata"}.`;
  chip.className = `mode-badge${editable ? " edit" : ""}`;
}

// A decision without a written reason is recorded as exactly that, never as an invented one.
const NO_REASON = {
  approve: "Approved in the local UI; no reason given",
  validate: "Approved in the local UI; no reason given",
  reject: "Rejected in the local UI; no reason given",
  save: "Edited in the local UI; no reason given",
};

function decisionReason(text, action) {
  return String(text ?? "").trim() || NO_REASON[action] || NO_REASON.save;
}

const REASON_PLACEHOLDER = "Optional. Left empty, TAREL records that no reason was given.";

function readField(label, value, className = "") {
  return value ? `<div class="read-field${className ? ` ${className}` : ""}"><small>${escapeHtml(label)}</small><p>${escapeHtml(value)}</p></div>` : "";
}

function fact(label, value) { return `<div class="fact"><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong></div>`; }
// Only an explicit focus preselects an object. Otherwise the map stays whole and unfaded until someone chooses.
function adoptFocusSelection() {
  const objectIds = new Set(state.focusSelection?.object_ids || []);
  const focusMember = state.focusSelection?.members
    ?.filter(item => objectIds.has(item.id))
    .sort((left, right) => left.depth - right.depth || left.reference.localeCompare(right.reference))[0];
  state.selectedId = focusMember?.id || null;
  if (!state.selectedId) setPanel("inspector", false);
  else if (state.structureLevel !== "systems" && !window.matchMedia("(max-width: 1100px)").matches) setPanel("inspector", true);
}
function annotationText(item) {
  const imported = [
    ...(item.source_semantics || []),
    ...item.fields.flatMap(field => field.source_semantics || []),
  ].map(entry => `${entry.name} ${entry.description || ""} ${(entry.synonyms || []).join(" ")}`).join(" ");
  return `${item.annotation?.description || ""} ${(item.annotation?.synonyms || []).join(" ")} ${(item.annotation?.tags || []).join(" ")} ${imported}`.toLowerCase();
}
function annotationCommand(record, scopedKnowledge = false) {
  const focus = focusMembership(record.id)[0];
  const scope = focus ? `--focus ${shellArg(focus)}` : shellArg(record.graph);
  const workspace = state.data.scope?.workspace;
  const knowledge = scopedKnowledge ? ` --knowledge scoped${workspace ? ` --knowledge-workspace ${shellArg(workspace)}` : ""}` : " --knowledge none";
  const includeAnnotated = record.annotation ? " --include-annotated" : "";
  return `tarel annotation next ${scope} --object ${shellArg(record.label)}${includeAnnotated}${knowledge}`;
}
function knowledgeScope(scope) { return scope.kind === "global" ? "global" : scope.workspace ? `${scope.kind}:${scope.workspace}:${scope.reference}` : scope.graph ? `${scope.kind}:${scope.graph}:${scope.reference}` : `${scope.kind}:${scope.reference}`; }
function knowledgeRevisionState(item, used, available) {
  if (!used.length) return "";
  const current = available.find(candidate => candidate.id === item.id);
  if (!current) return " · no longer registered";
  return current.revision === item.revision ? " · current" : " · changed since proposal";
}
function shellArg(value) { return `'${String(value).replaceAll("'", "'\\''")}'`; }
function counted(count, noun) { return `${count} ${noun}${count === 1 ? "" : "s"}`; }
// A decided table can stay queued for its fields; the badge then must not read as the entry's outcome.
function queueStateLabel(item) {
  const decided = item.state === "validated" || item.state === "rejected";
  return item.pending_field_count && decided ? `Table ${stateLabel(item.state).toLowerCase()}` : stateLabel(item.state);
}
function stateLabel(value) { return ({draft: "Draft", review_required: "Review required", deferred: "Deferred", validated: "Approved", rejected: "Removed", missing: "Missing"})[value] || value; }
function reviewActionLabel(value) { return ({validate: "Approved", reject: "Removed", defer: "Deferred", edit: "Edited"})[value] || value; }
function lines(value) { return String(value || "").split("\n").map(item => item.trim()).filter(Boolean); }
function emptyToNull(value) { const clean = String(value || "").trim(); return clean || null; }
function changed(record, patch) { const a = record.annotation; return patch.description !== a.description || patch.role !== (a.role || null) || patch.grain !== (record.grain || null) || JSON.stringify(patch.synonyms) !== JSON.stringify(a.synonyms || []) || JSON.stringify(patch.tags) !== JSON.stringify(a.tags || []) || JSON.stringify(patch.warnings) !== JSON.stringify(a.warnings || []); }
function escapeHtml(value) { return String(value ?? "").replace(/[&<>"']/g, character => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[character]); }
function escapeAttr(value) { return escapeHtml(value); }
function setFooter(value) { $("#footer-status").textContent = value; }
// Drawing thousands of objects blocks the page for seconds. Show what is happening
// first, let the browser paint it, then render; small graphs render immediately.
function withCanvasBusy(count, work) {
  const busy = $("#canvas-busy");
  if (count < 1500 || !busy) { work(); return; }
  busy.querySelector("strong").textContent = `Drawing ${count.toLocaleString()} objects…`;
  busy.hidden = false;
  $("#graph-canvas").setAttribute("aria-busy", "true");
  setFooter(`Drawing ${count.toLocaleString()} objects…`);
  requestAnimationFrame(() => setTimeout(() => {
    try { work(); }
    finally {
      busy.hidden = true;
      $("#graph-canvas").removeAttribute("aria-busy");
      setFooter("Ready");
    }
  }, 0));
}
function toast(value) { const element = $("#toast"); element.textContent = value; element.hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(() => { element.hidden = true; }, 4200); }

$("#object-search").addEventListener("input", () => {
  if (typeof scheduleProjectSearch === "function") scheduleProjectSearch();
  else renderObjectList();
});
for (const [id, panel] of [["open-objects", "objects"], ["open-inspector", "inspector"], ["open-review-queue", "review-queue"], ["open-evidence", "evidence"]]) {
  $(`#${id}`).addEventListener("click", () => {
    const open = panel === "inspector" ? $("#inspector").getClientRects().length > 0 : document.body.classList.contains(`${panel}-open`);
    setPanel(panel, !open);
  });
}
document.addEventListener("click", event => {
  const close = event.target.closest("[data-close-panel]");
  if (close) {
    setPanel(close.dataset.closePanel, false);
    const trigger = {objects: "#open-objects", inspector: "#open-inspector", "review-queue": "#open-review-queue", evidence: "#open-evidence"}[close.dataset.closePanel];
    $(trigger)?.focus();
  }
  if (!event.target.closest("#view-options")) $("#view-options").open = false;
});
document.addEventListener("keydown", event => {
  if (document.querySelector("dialog[open]")) return;
  if (event.key === "Escape") {
    const activePanel = document.activeElement?.closest("#object-sidebar, #inspector, #review-queue, #review-evidence")?.id;
    for (const panel of ["objects", "review-queue", "evidence"]) setPanel(panel, false);
    if (window.matchMedia("(max-width: 1100px)").matches) setPanel("inspector", false);
    $("#view-options").open = false;
    const trigger = {"object-sidebar": "#open-objects", inspector: "#open-inspector", "review-queue": "#open-review-queue", "review-evidence": "#open-evidence"}[activePanel];
    if (trigger && $(trigger).getClientRects().length) $(trigger).focus();
  }
});
$("#open-inspector").setAttribute("aria-expanded", String(!window.matchMedia("(max-width: 1100px)").matches));
$("#family-mode").addEventListener("change", async event => {
  const control = event.target;
  control.disabled = true;
  try { await load(control.value || null); }
  catch (error) { control.value = state.familyMode || ""; toast(error.message); setFooter("View unchanged"); }
  finally { control.disabled = false; }
});
$("#focus-search").addEventListener("input", renderFocuses);
$("#focus-selected-only").addEventListener("change", event => {
  state.focusSelectedOnly = event.target.checked;
  renderFocuses();
});
$("#apply-focuses").addEventListener("click", applyFocuses);
$("#clear-focuses").addEventListener("click", clearFocuses);
for (const id of ["#search-settings-toggle", "#filters-toggle"]) $(id).addEventListener("click", () => toggleSidebarPanel($(id)));
$$('[data-kind]').forEach(button => button.addEventListener("click", () => { state.objectKind = button.dataset.kind; $$('[data-kind]').forEach(item => item.classList.toggle("is-active", item === button)); renderObjectList(); }));
$$(".tab[data-view]").forEach(button => button.addEventListener("click", () => switchView(button.dataset.view)));
$$('.review-filter').forEach(button => button.addEventListener("click", () => { state.reviewFilter = button.dataset.reviewFilter; $$('.review-filter').forEach(item => item.classList.toggle("is-active", item === button)); renderReview(); }));
$("#fit-graph").addEventListener("click", focusSelected);
$("#show-all").addEventListener("click", () => {
  if (state.canvasMode === "architecture") state.canvasMode = "space";
  state.traceOnCanvas = false;
  if (state.canvasMode === "lineage" && typeof blockState !== "undefined") {
    blockState.lineageOverview = false;
  } else {
    state.structureLevel = "objects";
  }
  withCanvasBusy(visibleObjects().length, renderGraph);
});
$("#toggle-entity-resolution").addEventListener("change", event => { state.showEntityResolution = event.target.checked; renderGraph(); });
$("#toggle-derived-relations").addEventListener("change", async event => {
  const control = event.target;
  control.disabled = true;
  try { await load(state.familyMode, undefined, control.checked); }
  catch (error) { control.checked = state.showDerived; toast(error.message); setFooter("View unchanged"); }
  finally { control.disabled = false; }
});
$("#trace-selected").addEventListener("click", () => trace(selectedObject()?.reference || ""));
$("#show-trace-canvas").addEventListener("click", showTraceOnCanvas);
$$('[data-canvas-mode]').forEach(button => button.addEventListener("click", () => {
  state.canvasMode = button.dataset.canvasMode;
  state.traceOnCanvas = state.canvasMode === "lineage" && state.traceOnCanvas;
  $$('[data-canvas-mode]').forEach(item => item.classList.toggle("is-active", item === button));
  renderGraph();
}));
$("#close-lineage").addEventListener("click", () => { $("#lineage-drawer").hidden = true; });
bindLineageControls();
$("#lineage-form").addEventListener("submit", event => { event.preventDefault(); trace($("#lineage-reference").value); });
$("#add-lineage").addEventListener("click", () => openLineageDialog("job"));
$("#add-lineage-drawer").addEventListener("click", () => openLineageDialog("job"));
$$('[data-lineage-form]').forEach(button => button.addEventListener("click", () => selectLineageForm(button.dataset.lineageForm)));
$("#manual-hop-form [name=lineage]").addEventListener("change", populateJobChoices);
$("#manual-job-form").addEventListener("submit", createManualJob);
$("#manual-hop-form").addEventListener("submit", createManualHop);
$("#close-lineage-dialog").addEventListener("click", () => $("#lineage-dialog").close());
$("#new-zone").addEventListener("click", openZoneDialog);
$("#zones-panel").addEventListener("toggle", () => { if ($("#zones-panel").open && state.zonesDirty) renderZones(true); });
$("#zone-form").addEventListener("submit", createZone);
$("#close-zone").addEventListener("click", () => $("#zone-dialog").close());
$("#cancel-zone").addEventListener("click", () => $("#zone-dialog").close());

initializeEstateNavigation();
initializeArchitectureActions();
if (typeof initializeHealthSignals === "function") initializeHealthSignals();
if (typeof initializeCompactRetrieval === "function") initializeCompactRetrieval();
if (typeof initializeQueryTools === "function") initializeQueryTools();
load().catch(error => { setFooter("Failed"); document.body.innerHTML = `<div class="empty-state"><h1>TAREL UI could not start</h1><p>${escapeHtml(error.message)}</p></div>`; });
