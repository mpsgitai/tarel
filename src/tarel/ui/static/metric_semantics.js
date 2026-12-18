"use strict";

// Scoped metrics: descriptive metadata over existing measures, never a calculation.
// Nothing renders until the session's workspace defines a metric; in --edit mode the only
// addition is a quiet pin action inside an expanded field card.

const metricState = {payload: null, request: 0, drawer: null, focusId: null};
const _MEASURE_NODE_CLASSES = "measure-additive measure-semi measure-ratio measure-dim";
const _MEASURE_TYPES = new Set(["table", "view"]);

function scopedMetrics() {
  return metricState.payload?.enabled ? metricState.payload.metrics : [];
}

function canPinMetrics() {
  return Boolean(metricState.payload?.enabled && metricState.payload.editable && canWrite("graph") && !state.familyMode);
}

function liveMetrics() {
  return scopedMetrics().filter(metric => metric.state !== "rejected");
}

function metricsForObject(item) {
  if (!item) return [];
  return scopedMetrics().filter(metric => metric.binding.graph === item.graph && metric.binding.object_id === item.object_id);
}

function metricById(id) {
  return scopedMetrics().find(metric => metric.id === id) || null;
}

async function loadScopedMetrics() {
  const request = ++metricState.request;
  try {
    const payload = await api("/api/metrics");
    if (request !== metricState.request) return;
    metricState.payload = payload;
  } catch (error) {
    if (request !== metricState.request) return;
    metricState.payload = null;
    toast(`Scoped metrics could not be loaded: ${error.message}`);
  }
  if (metricState.focusId && !metricById(metricState.focusId)) metricState.focusId = null;
  syncMetricUI();
}

function syncMetricUI() {
  const count = liveMetrics().length;
  const button = $("#measures-lens-btn");
  if (button) button.hidden = count === 0;
  if (!count && typeof healthState !== "undefined" && healthState.lens === "measures") setHealthLens("schema");
  if (!state.data) return;
  renderInspector();
  renderZones();
  if (typeof applyHealthCanvasDecorations === "function") applyHealthCanvasDecorations(state.cy);
}

// ---- Shared rendering -------------------------------------------------------------------

function metricRule(metric) {
  const rule = metric.aggregation;
  const time = rule.time_aggregation ? ` · ${rule.time_aggregation} over time` : "";
  return `${rule.default_aggregation} · ${rule.additivity.replace("_", "-")}${time}`;
}

function metricTone(metrics) {
  const rules = metrics.map(metric => metric.aggregation);
  if (rules.some(rule => rule.additivity === "non_additive")) return "ratio";
  if (rules.some(rule => rule.additivity === "semi_additive")) return "semi";
  return "additive";
}

function metricBadges(metric) {
  const badges = [`<span class="metric-pill is-${metricTone([metric])}">Σ ${escapeHtml(metricRule(metric))}</span>`];
  badges.push(`<span class="metric-pill is-scope">${escapeHtml(metric.scope_label)}</span>`);
  badges.push(`<span class="metric-pill is-authority">${escapeHtml(metric.authority.replace("_", " "))}</span>`);
  badges.push(`<span class="state-badge" data-state="${escapeAttr(metric.state)}">${escapeHtml(metric.state)}</span>`);
  return badges.join("");
}

function guardrailList(guardrails) {
  return guardrails.length ? `<ul class="metric-guardrails">${guardrails.map(line => `<li>${escapeHtml(line)}</li>`).join("")}</ul>` : "";
}

function guardrailText(metric) {
  const binding = metric.binding;
  return [
    `${metric.name} (${metric.scope_label}; ${metric.authority}; ${metric.state})`,
    `Measure: ${binding.graph}:${binding.object}.${binding.fields.join(",")}`,
    `Aggregation: ${metricRule(metric)}`,
    ...(metric.effective_grain ? [`Grain: ${metric.effective_grain}`] : []),
    ...metric.guardrails.map(line => `Guardrail: ${line}`),
  ].join("\n");
}

// ---- Concept A: inspector section, field pills and the quick-pin drawer -------------------

function metricInspectorSection(item) {
  const metrics = metricsForObject(item);
  const drawer = metricState.drawer?.objectId === item.id ? metricPinDrawer(item) : "";
  if (!metrics.length && !drawer) return "";
  return `<section class="detail-section metric-section" aria-label="Scoped metrics"><h3>Scoped metrics · ${metrics.length}</h3>
    <div class="metric-list">${metrics.map(metricCard).join("")}</div>${drawer}
    <small class="semantic-origin">Metadata over the existing measure · TAREL does not calculate it</small></section>`;
}

function metricCard(metric) {
  const focused = metric.id === metricState.focusId;
  const binding = metric.binding;
  const facts = [
    ["Fields", binding.fields.join(", ")],
    ["Time field", binding.time_field],
    ["Currency field", binding.currency_field],
    ["Weight field", binding.weight_field],
    ["Unit", metric.aggregation.unit],
    ["Grain", metric.effective_grain ? `${metric.effective_grain}${metric.grain_source === "object" ? " (from object)" : ""}` : null],
    ["Provenance", metric.provenance],
  ].filter(([, value]) => value);
  return `<details class="metric-card${focused ? " is-focused" : ""}" data-metric-card="${escapeAttr(metric.id)}"${focused ? " open" : ""}>
    <summary><span class="metric-card-title"><strong>${escapeHtml(metric.name)}</strong><small class="mono">${escapeHtml(metric.id)}</small></span><span class="metric-badges">${metricBadges(metric)}</span></summary>
    <div class="field-annotation-body">
      ${metric.description ? `<p class="description">${escapeHtml(metric.description)}</p>` : ""}
      <div class="fact-grid">${facts.map(([label, value]) => fact(label, value)).join("")}</div>
      ${guardrailList(metric.guardrails)}
      ${metric.review ? fieldDetail(`Review · ${metric.review.decision}`, metric.review.reason) : ""}
      <div class="metric-actions"><button type="button" class="quiet-button" data-metric-copy="${escapeAttr(metric.id)}">Copy agent guardrail</button>${canPinMetrics() ? `<button type="button" class="quiet-button" data-metric-unpin="${escapeAttr(metric.id)}">Unpin</button>` : ""}</div>
    </div></details>`;
}

function metricFieldPills(field) {
  const item = selectedObject();
  const pills = [];
  for (const metric of metricsForObject(item)) {
    const binding = metric.binding;
    if (binding.fields.includes(field.label)) pills.push(`<span class="metric-pill is-${metricTone([metric])}" title="${escapeAttr(`${metric.name} · ${metric.scope_label}`)}">Σ ${escapeHtml(metric.aggregation.default_aggregation)}</span>`);
    if (binding.time_field === field.label) pills.push(`<span class="metric-pill is-semi" title="${escapeAttr(`Time axis of ${metric.name}`)}">time axis</span>`);
    if (binding.currency_field === field.label) pills.push(`<span class="metric-pill is-guard" title="${escapeAttr(`Currency of ${metric.name}`)}">currency</span>`);
    if (binding.weight_field === field.label) pills.push(`<span class="metric-pill is-guard" title="${escapeAttr(`Weight of ${metric.name}`)}">weight</span>`);
  }
  if (!pills.length && canPinMetrics() && field.annotation?.role === "measure" && field.annotation.state !== "rejected") {
    pills.push('<span class="metric-pill is-candidate" title="Annotated as a measure; no scoped metric describes it yet">Σ candidate</span>');
  }
  return [...new Set(pills)].join("");
}

function metricFieldAction(field) {
  if (!canPinMetrics()) return "";
  return `<button type="button" class="quiet-button metric-pin-open" data-metric-pin-field="${escapeAttr(field.label)}">+ Pin as scoped metric…</button>`;
}

function metricScopeOptions(item) {
  const options = [];
  for (const workspace of state.data.workspaces || []) {
    if (workspace.name !== metricState.payload.workspace) continue;
    for (const system of workspace.systems) {
      for (const zone of system.zones) {
        if (zone.members.some(member => member.graph === item.graph && member.object_id === item.object_id)) {
          options.push({value: `zone:${system.name}:${zone.name}`, label: `zone ${system.name}:${zone.name}`});
        }
      }
      if ((system.graphs || []).includes(item.graph)) options.push({value: `system:${system.name}`, label: `system ${system.name}`});
    }
  }
  options.push({value: "workspace", label: `workspace ${metricState.payload.workspace}`});
  return options;
}

function metricPinDrawer(item) {
  const vocabulary = metricState.payload.vocabulary;
  const field = metricState.drawer.field;
  const fields = item.fields.map(entry => entry.label);
  const choice = (values, selected = "") => values.map(value => `<option value="${escapeAttr(value)}"${value === selected ? " selected" : ""}>${escapeHtml(value)}</option>`).join("");
  const fieldChoice = `<option value="">—</option>${choice(fields)}`;
  return `<form id="metric-pin-drawer" class="metric-drawer" aria-label="Pin scoped metric">
    <p class="eyebrow">Pin ${escapeHtml(field)} as a scoped metric · draft until reviewed</p>
    <label><span>Name</span><input name="name" required maxlength="200" value="${escapeAttr(field.toLowerCase().replace(/_/g, " "))}" /></label>
    <label><span>Scope</span><select name="scope">${metricScopeOptions(item).map(option => `<option value="${escapeAttr(option.value)}">${escapeHtml(option.label)}</option>`).join("")}</select></label>
    <label class="form-half"><span>Aggregation</span><select name="default_aggregation">${choice(vocabulary.aggregations, "SUM")}</select></label>
    <label class="form-half"><span>Additivity</span><select name="additivity">${choice(vocabulary.additivity, "additive")}</select></label>
    <label class="form-half" data-metric-when="semi"><span>Over time</span><select name="time_aggregation">${choice(vocabulary.aggregations, "LAST_NON_EMPTY")}</select></label>
    <label class="form-half" data-metric-when="semi"><span>Time field</span><select name="time_field">${fieldChoice}</select></label>
    <label class="form-half" data-metric-when="weight"><span>Weight field</span><select name="weight_field">${fieldChoice}</select></label>
    <label class="form-half"><span>Currency field · optional</span><select name="currency_field">${fieldChoice}</select></label>
    <label class="form-half"><span>Unit · optional</span><input name="unit" maxlength="40" /></label>
    <label data-metric-when="ratio"><span>Ratio hint</span><input name="ratio_hint" maxlength="200" placeholder="SUM(numerator) / SUM(denominator)" /></label>
    <label class="form-half"><span>Authority</span><select name="authority">${choice(vocabulary.authorities, "operational")}</select></label>
    <label class="form-half"><span>Grain · optional</span><input name="grain" maxlength="200" placeholder="${escapeAttr(item.grain || "")}" /></label>
    <label><span>Caveats · one per line</span><textarea name="caveats"></textarea></label>
    <p class="semantic-origin">Guardrails are derived from these choices when the metric is saved.</p>
    <div class="metric-actions"><button class="primary-button">Pin metric</button><button type="button" class="quiet-button" data-metric-pin-cancel>Cancel</button></div>
  </form>`;
}

function syncMetricDrawer(form) {
  const additivity = form.elements.additivity.value;
  const aggregation = form.elements.default_aggregation.value;
  const visible = {
    semi: additivity === "semi_additive",
    weight: aggregation === "WEIGHTED_AVG" || (additivity === "semi_additive" && form.elements.time_aggregation.value === "WEIGHTED_AVG"),
    ratio: additivity === "non_additive" || aggregation === "RATIO",
  };
  form.querySelectorAll("[data-metric-when]").forEach(label => {
    label.hidden = !visible[label.dataset.metricWhen];
    label.querySelectorAll("select, input").forEach(input => { input.disabled = label.hidden; });
  });
  form.elements.time_field.required = visible.semi;
  form.elements.weight_field.required = visible.weight;
}

async function submitMetricPin(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (!form.reportValidity()) return;
  const item = selectedObject();
  const values = new FormData(form);
  const [kind, system, zone] = String(values.get("scope")).split(":");
  const optional = name => (values.get(name) || "").trim() || null;
  const button = form.querySelector(".primary-button");
  button.disabled = true;
  try {
    const result = await api("/api/metrics/pin", {
      revision: metricState.payload.revision,
      name: values.get("name").trim(),
      graph: item.graph,
      object_id: item.object_id,
      fields: [metricState.drawer.field],
      system: kind === "workspace" ? null : system,
      zone: kind === "zone" ? zone : null,
      default_aggregation: values.get("default_aggregation"),
      additivity: values.get("additivity"),
      time_aggregation: optional("time_aggregation"),
      time_field: optional("time_field"),
      currency_field: optional("currency_field"),
      weight_field: optional("weight_field"),
      unit: optional("unit"),
      ratio_hint: optional("ratio_hint"),
      authority: values.get("authority"),
      grain: optional("grain"),
      caveats: lines(values.get("caveats")),
    });
    metricState.drawer = null;
    metricState.focusId = result.metric.id;
    toast(`Pinned ${result.metric.name} as a draft scoped metric.`);
    await loadScopedMetrics();
  } catch (error) {
    toast(error.message);
    button.disabled = false;
  }
}

async function unpinMetric(id) {
  const metric = metricById(id);
  if (!metric || !window.confirm(`Unpin ${metric.name} (${metric.scope_label})? The source measure is not changed.`)) return;
  try {
    await api("/api/metrics/unpin", {id, revision: metricState.payload.revision});
    toast(`Unpinned ${metric.name}.`);
    await loadScopedMetrics();
  } catch (error) { toast(error.message); }
}

async function copyMetricGuardrail(id) {
  const metric = metricById(id);
  if (!metric) return;
  try {
    await navigator.clipboard.writeText(guardrailText(metric));
    toast("Agent guardrail copied.");
  } catch (_error) { toast("Clipboard is not available in this browser."); }
}

function bindMetricInspectorEvents() {
  $$("[data-metric-pin-field]").forEach(button => button.addEventListener("click", () => {
    metricState.drawer = {objectId: state.selectedId, field: button.dataset.metricPinField};
    renderInspector();
    $("#metric-pin-drawer")?.scrollIntoView({block: "nearest"});
  }));
  const form = $("#metric-pin-drawer");
  if (form) {
    syncMetricDrawer(form);
    form.elements.additivity.addEventListener("change", () => syncMetricDrawer(form));
    form.elements.default_aggregation.addEventListener("change", () => syncMetricDrawer(form));
    form.elements.time_aggregation.addEventListener("change", () => syncMetricDrawer(form));
    form.addEventListener("submit", submitMetricPin);
    form.querySelector("[data-metric-pin-cancel]").addEventListener("click", () => { metricState.drawer = null; renderInspector(); });
  }
  $$("[data-metric-copy]").forEach(button => button.addEventListener("click", () => copyMetricGuardrail(button.dataset.metricCopy)));
  $$("[data-metric-unpin]").forEach(button => button.addEventListener("click", () => unpinMetric(button.dataset.metricUnpin)));
}

function focusScopedMetric(id) {
  const metric = metricById(id);
  if (!metric) return;
  const object = state.data.objects.find(item => item.graph === metric.binding.graph && item.object_id === metric.binding.object_id);
  metricState.focusId = id;
  if (!object) {
    toast(`${metric.binding.object} is outside the objects this view loaded.`);
    return;
  }
  selectObject(object.id);
}

// ---- Concept B: zone shelf and the Σ Measures lens -------------------------------------

function metricShelf(metrics, label) {
  if (!metrics.length) return "";
  return `<details class="metric-shelf"><summary>Σ ${metrics.length} scoped metric${metrics.length === 1 ? "" : "s"}${label ? ` · ${escapeHtml(label)}` : ""}</summary>
    <div class="metric-shelf-list">${metrics.map(metric => `<button type="button" class="metric-shelf-item" data-metric-focus="${escapeAttr(metric.id)}"><strong>${escapeHtml(metric.name)}</strong><span class="metric-pill is-${metricTone([metric])}">${escapeHtml(metric.aggregation.default_aggregation)}</span><small>${escapeHtml(metric.authority)} · ${escapeHtml(metric.state)}</small></button>`).join("")}</div></details>`;
}

function metricZoneShelf(context) {
  const metrics = liveMetrics().filter(metric => metric.scope.kind === "zone" && metric.scope.system === context.system.name && metric.scope.zone === context.zone.name);
  return metricShelf(metrics, "");
}

function metricBroadShelf() {
  const metrics = liveMetrics().filter(metric => metric.scope.kind !== "zone");
  return metrics.length ? `<article class="zone-card metric-broad-card"><header><strong>System and workspace metrics</strong><small>${metrics.length}</small></header>${metricShelf(metrics, "")}</article>` : "";
}

function bindMetricShelfEvents() {
  $$("[data-metric-focus]").forEach(button => button.addEventListener("click", event => {
    event.stopPropagation();
    focusScopedMetric(button.dataset.metricFocus);
  }));
}

function applyMetricCanvasDecorations(cy = state.cy) {
  const active = typeof healthState !== "undefined" && healthState.lens === "measures";
  const byNode = new Map();
  if (active) {
    for (const metric of liveMetrics()) {
      const object = state.data.objects.find(item => item.graph === metric.binding.graph && item.object_id === metric.binding.object_id);
      if (!object) continue;
      byNode.set(object.id, [...(byNode.get(object.id) || []), metric]);
    }
  }
  const nodeClass = id => {
    const metrics = byNode.get(id);
    return metrics ? `measure-${metricTone(metrics)}` : "measure-dim";
  };
  if (cy && !cy.destroyed()) {
    cy.batch(() => {
      cy.nodes().removeClass(_MEASURE_NODE_CLASSES);
      cy.edges().removeClass("measure-fanout");
      if (!active) return;
      cy.nodes().forEach(node => { if (_MEASURE_TYPES.has(node.data("type"))) node.addClass(nodeClass(node.id())); });
      cy.edges().forEach(edge => {
        const ends = [...(byNode.get(edge.source().id()) || []), ...(byNode.get(edge.target().id()) || [])];
        if (byNode.has(edge.source().id()) && byNode.has(edge.target().id()) && ends.some(metric => metric.fanout_warnings.length)) edge.addClass("measure-fanout");
      });
    });
  }
  // The Atlas card layer mirrors these node classes on its next refresh.
}

// ---- Concept C: search disambiguation and the context preview ------------------------------

function metricAnchorCard(anchor, actions) {
  const rule = anchor.aggregation || {};
  const additivity = rule.additivity === "non_additive" ? "ratio" : rule.additivity === "semi_additive" ? "semi" : "additive";
  return `<article class="metric-anchor" data-metric-anchor="${escapeAttr(anchor.id)}">
    <div class="metric-anchor-head"><strong>${escapeHtml(anchor.name)}</strong><span class="metric-pill is-scope">${escapeHtml(anchor.scope)}</span><span class="metric-pill is-authority">${escapeHtml(anchor.authority)}</span><span class="metric-pill is-${additivity}">Σ ${escapeHtml(rule.default_aggregation || "")}</span></div>
    <small class="mono">${escapeHtml(anchor.measure)}${anchor.grain ? ` · grain ${escapeHtml(anchor.grain)}` : ""}</small>
    ${guardrailList(anchor.guardrails || [])}
    ${alternativeList(anchor.alternatives || [], actions)}
    ${actions ? `<div class="metric-actions"><button type="button" class="quiet-button" data-metric-anchor-focus="${escapeAttr(anchor.id)}">Show</button><button type="button" class="quiet-button" data-metric-anchor-context="${escapeAttr(anchor.id)}">Add to context</button></div>` : ""}
  </article>`;
}

// Alternatives can name definitions the query did not match (an alias of one definition), so
// they count toward the disambiguation prompt even when only one anchor came back.
function alternativeList(ids, actions) {
  if (!ids.length) return "";
  const items = ids.map(id => {
    const label = `${id}${metricById(id) ? ` · ${metricById(id).scope_label}` : ""}`;
    return actions
      ? `<button type="button" class="quiet-button" data-metric-anchor-focus="${escapeAttr(id)}">${escapeHtml(label)}</button>`
      : `<span class="mono">${escapeHtml(label)}</span>`;
  });
  return `<div class="metric-alternatives"><small>Also defined as</small>${items.join("")}</div>`;
}

function metricSearchStrip(anchors) {
  if (!anchors.length) return "";
  const definitions = new Set(anchors.flatMap(anchor => [anchor.id, ...(anchor.alternatives || [])]));
  const scopes = new Set(anchors.map(anchor => anchor.scope));
  const heading = definitions.size > 1
    ? `${definitions.size} scoped definitions · choose one, TAREL does not pick`
    : `Scoped metric · ${[...scopes][0]}`;
  return `<section class="metric-strip" aria-label="Scoped metric definitions"><p class="eyebrow">${escapeHtml(heading)}</p>${anchors.map(anchor => metricAnchorCard(anchor, true)).join("")}</section>`;
}

function bindMetricSearchStrip() {
  $$("[data-metric-anchor-focus]").forEach(button => button.addEventListener("click", () => focusScopedMetric(button.dataset.metricAnchorFocus)));
  $$("[data-metric-anchor-context]").forEach(button => button.addEventListener("click", () => {
    const metric = metricById(button.dataset.metricAnchorContext);
    if (!metric) return;
    queryTools.selectedObjects.add(`${metric.binding.graph}:${metric.binding.object_id}`);
    $("#context-kind").value = "selected";
    updateContextKind();
    if (typeof renderContextActionBar === "function") renderContextActionBar();
    toast(`${metric.binding.object} added to the context selection.`);
  }));
}

function metricContextSection(anchors) {
  if (!anchors.length) return "";
  return `<details class="optional-details metric-context" open><summary><span>Scoped metrics · ${anchors.length}</span><small>Aggregation guardrails for the agent</small></summary><div class="optional-body">${anchors.map(anchor => metricAnchorCard(anchor, false)).join("")}</div></details>`;
}
