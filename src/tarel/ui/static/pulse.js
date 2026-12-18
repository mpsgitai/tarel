"use strict";

// TAREL · Pulse: every anomaly time series in the session scope. Opt-in (--anomaly only).
// All text goes through textContent and every chart is built with SVG attributes, because
// the page CSP forbids inline scripts and styles.
(() => {
  const TOKEN = document.querySelector('meta[name="tarel-token"]').content;
  const MODE_KEY = "tarel-atlas-mode";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const DAY_MS = 86400000;
  const CATEGORY_CLASSES = 7;
  const state = {
    days: "90", filter: "all", query: "", sort: "anomalies",
    overview: null, overviewDays: null, detail: null, charts: [], request: 0,
  };
  const $ = selector => document.querySelector(selector);

  async function api(path) {
    const response = await fetch(path, {headers: {"X-Tarel-Token": TOKEN}});
    const data = await response.json();
    if (!response.ok) throw new Error(data?.error?.message || `HTTP ${response.status}`);
    return data;
  }

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat()) {
      if (child !== null && child !== undefined) node.append(child);
    }
    return node;
  }

  function svg(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value !== null && value !== undefined) node.setAttribute(key, String(value));
    }
    return node;
  }

  const dayIndex = text => Math.floor(Date.parse(`${String(text).slice(0, 10)}T00:00:00Z`) / DAY_MS);
  const dayText = index => new Date(index * DAY_MS).toISOString().slice(0, 10);
  const fmt = value => {
    if (value === null || value === undefined || Number.isNaN(value)) return "–";
    const abs = Math.abs(value);
    if (abs >= 1e6) return `${(value / 1e6).toFixed(1)}M`;
    if (abs >= 1e4) return `${(value / 1e3).toFixed(1)}k`;
    if (abs > 0 && abs < 1) return value.toFixed(3);
    return Number.isInteger(value) ? String(value) : value.toFixed(1);
  };
  const pct = value => (value === null || value === undefined ? "–" : `${(value * 100).toFixed(1)} %`);
  const delta = value => (value === null || value === undefined ? "" : `${value > 0 ? "+" : ""}${value.toFixed(1)} % (7d)`);

  // ---------- shared time axis and crosshair ----------

  // A loop, not Math.min(...values): spreading 250k observations exceeds the argument limit.
  function extent(values) {
    let low = Infinity;
    let high = -Infinity;
    for (const value of values) {
      if (!Number.isFinite(value)) continue;
      if (value < low) low = value;
      if (value > high) high = value;
    }
    return low <= high ? [low, high] : null;
  }

  function domainOf(window, seriesList) {
    if (window?.from && window?.to) return [dayIndex(window.from), dayIndex(window.to)];
    const days = [];
    for (const series of seriesList) for (const point of series) days.push(dayIndex(point[0]));
    return extent(days) || [0, 1];
  }

  function chart({width, height, domain, values, padTop = 6, padBottom = 6, padX = 4, axis = false}) {
    let [low, high] = extent(values) || [0, 1];
    const dataLow = low;
    const dataHigh = high;
    if (low === high) { low -= Math.abs(low) * 0.1 || 1; high += Math.abs(high) * 0.1 || 1; }
    const spread = high - low;
    low -= spread * 0.08; high += spread * 0.08;
    const bottom = height - padBottom - (axis ? 14 : 0);
    const span = Math.max(1, domain[1] - domain[0]);
    const root = svg("svg", {class: "pl-chart", viewBox: `0 0 ${width} ${height}`, role: "img"});
    return {
      root, width, height, domain, low, high, dataLow, dataHigh, top: padTop, bottom, padX,
      x: day => padX + ((day - domain[0]) / span) * (width - padX * 2),
      y: value => bottom - ((value - low) / (high - low)) * (bottom - padTop),
      dayAt: px => Math.round(domain[0] + ((px - padX) / (width - padX * 2)) * span),
    };
  }

  function polyline(frame, points, cls = "pl-line") {
    const coords = points
      .filter(point => Number.isFinite(point[1]))
      .map(point => `${frame.x(dayIndex(point[0])).toFixed(1)},${frame.y(point[1]).toFixed(1)}`);
    if (coords.length > 1) frame.root.append(svg("polyline", {class: cls, points: coords.join(" ")}));
    if (coords.length === 1) {
      // A single bucket has no line; draw it as a point so the band is not silently empty.
      const [cx, cy] = coords[0].split(",");
      frame.root.append(svg("circle", {class: "pl-dot", cx, cy, r: 3}));
    }
    return coords.length;
  }

  function axisLabels(frame) {
    const y = frame.height - 3;
    frame.root.append(svg("line", {class: "pl-grid-line", x1: frame.padX, x2: frame.width - frame.padX, y1: frame.bottom, y2: frame.bottom}));
    for (const [day, anchor] of [[frame.domain[0], "start"], [frame.domain[1], "end"]]) {
      const label = svg("text", {class: "pl-axis", x: frame.x(day), y, "text-anchor": anchor});
      label.textContent = dayText(day);
      frame.root.append(label);
    }
  }

  // Real data extremes in the left gutter (not the padded axis bounds), so nobody reads 112 %.
  function yLabels(frame, format = fmt) {
    const marks = frame.dataLow === frame.dataHigh ? [frame.dataLow] : [frame.dataHigh, frame.dataLow];
    for (const value of marks) {
      const label = svg("text", {class: "pl-axis", x: frame.padX - 6, y: frame.y(value) + 3, "text-anchor": "end"});
      label.textContent = format(value);
      frame.root.append(label);
    }
  }

  // Daily row counts and table-level totals are different quantities: totals are only drawn
  // when a table has no date column, otherwise they would flatten the daily curve.
  const plottedSnapshots = item => (item.points?.length || item.rows?.length ? [] : item.snapshots);
  const latestTotal = item => item.snapshots.at(-1)?.[1] ?? null;

  // Every chart registers here; hovering any of them moves the date line on all of them.
  function registerCrosshair(frame, describe) {
    const line = svg("line", {class: "pl-cross", y1: frame.top, y2: frame.bottom, visibility: "hidden"});
    frame.root.append(line);
    const entry = {frame, line, describe};
    state.charts.push(entry);
    const move = event => {
      const box = frame.root.getBoundingClientRect();
      const px = ((event.clientX - box.left) / box.width) * frame.width;
      const day = Math.min(frame.domain[1], Math.max(frame.domain[0], frame.dayAt(px)));
      showCrosshair(day, entry, event);
    };
    frame.root.addEventListener("mousemove", move);
    frame.root.addEventListener("mouseleave", hideCrosshair);
  }

  function showCrosshair(day, hovered, event) {
    for (const entry of state.charts) {
      const inside = day >= entry.frame.domain[0] && day <= entry.frame.domain[1];
      entry.line.setAttribute("visibility", inside ? "visible" : "hidden");
      if (inside) {
        const x = entry.frame.x(day).toFixed(1);
        entry.line.setAttribute("x1", x);
        entry.line.setAttribute("x2", x);
      }
    }
    const tip = $("#pl-tooltip");
    tip.replaceChildren(el("strong", {text: dayText(day)}), ...hovered.describe(day).map(line => el("div", {text: line})));
    tip.hidden = false;
    tip.style.left = `${Math.min(window.innerWidth - 290, event.clientX + 14)}px`;
    tip.style.top = `${event.clientY + 14}px`;
  }

  function hideCrosshair() {
    for (const entry of state.charts) entry.line.setAttribute("visibility", "hidden");
    $("#pl-tooltip").hidden = true;
  }

  // Points are chronological; the last match is the newest (several runs can share a day).
  const valueOn = (points, day) => {
    for (let index = points.length - 1; index >= 0; index -= 1) {
      if (dayIndex(points[index][0]) === day) return points[index][1];
    }
    return null;
  };

  // ---------- overview grid ----------

  async function loadOverview() {
    $("#pl-status").textContent = "Loading time series…";
    const request = ++state.request;
    const days = state.days;
    let overview;
    try {
      overview = await api(`/api/anomaly/pulse?days=${encodeURIComponent(days)}`);
    } catch (error) {
      if (request === state.request) $("#pl-status").textContent = `Could not load time series: ${error.message}`;
      return;
    }
    if (request !== state.request) return;  // a newer navigation superseded this response
    state.overview = overview;
    state.overviewDays = days;
    renderOverview();
  }

  function notices(payload) {
    const items = [];
    if (payload.source === "signals") items.push("No sketches.sqlite found: showing the 14-day sidecar sparklines only. Run tarel-anomaly observe to build history.");
    if (payload.stale_graphs?.length) items.push(`Stale signals for ${payload.stale_graphs.join(", ")}: the physical schema changed after the last observe run.`);
    if (payload.missing_graphs?.length) items.push(`No anomaly sidecar for ${payload.missing_graphs.join(", ")}.`);
    if (payload.truncated) items.push("History truncated to the newest rows the page can show; choose a shorter window.");
    return items.map(text => el("p", {class: "pl-notice", text}));
  }

  function lastValue(item) {
    return item.points.length ? item.points[item.points.length - 1][1] : (item.snapshots.at(-1)?.[1] ?? null);
  }

  function visibleObjects() {
    const query = state.query.trim().toLowerCase();
    const rank = item => (
      item.state === "anomalous" ? 0
        : item.state === "blind" ? 1
        : item.coverage_status === "degraded" ? 2
        : item.state === "empty" ? 3
        : 4
    );
    return state.overview.objects
      .filter(item => {
        if (state.filter === "all") return true;
        if (state.filter === "degraded") return item.coverage_status === "degraded";
        return item.state === state.filter;
      })
      .filter(item => !query || `${item.label} ${item.graph} ${item.object_id} ${item.coverage_reason || ""}`.toLowerCase().includes(query))
      .sort((a, b) => {
        if (state.sort === "name") return String(a.label).localeCompare(String(b.label));
        if (state.sort === "volume") return (lastValue(b) ?? -1) - (lastValue(a) ?? -1);
        if (state.sort === "delta") return Math.abs(b.delta_7d_pct ?? -1) - Math.abs(a.delta_7d_pct ?? -1);
        return rank(a) - rank(b) || b.finding_count - a.finding_count
          || Math.abs(b.delta_7d_pct ?? 0) - Math.abs(a.delta_7d_pct ?? 0)
          || String(a.label).localeCompare(String(b.label));
      });
  }

  function renderCoverageLedger(cov) {
    const box = $("#pl-coverage");
    if (!box) return;
    if (!cov || typeof cov !== "object") {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    const fmtMap = m => Object.entries(m || {}).map(([k, v]) => `${k}: ${v}`).join(" · ") || "none";
    box.hidden = false;
    box.replaceChildren(
      el("div", {class: "pl-cov-head"},
        el("strong", {text: `Coverage Ledger (${cov.total} objects)`}),
        el("span", {class: "pl-cov-pct", text: `${cov.observed_pct ?? 0}% observed`})),
      el("div", {class: "pl-cov-grid"},
        el("div", {class: "pl-cov-cell is-obs"},
          el("span", {class: "pl-cov-num", text: `${cov.observed} observed`}),
          el("span", {class: "pl-cov-sub", text: fmtMap(cov.by_depth)})),
        el("div", {class: "pl-cov-cell is-deg"},
          el("span", {class: "pl-cov-num", text: `${cov.degraded} degraded`}),
          el("span", {class: "pl-cov-sub", text: fmtMap(cov.degraded_reasons)})),
        el("div", {class: "pl-cov-cell is-bld"},
          el("span", {class: "pl-cov-num", text: `${cov.blind} blind`}),
          el("span", {class: "pl-cov-sub", text: fmtMap(cov.blind_reasons)})))
    );
  }

  function renderOverview() {
    const payload = state.overview;
    state.charts = [];
    hideCrosshair();
    renderCoverageLedger(payload.coverage);
    $("#pl-notices").replaceChildren(...notices(payload));
    const items = visibleObjects();
    const anomalous = payload.objects.filter(item => item.state === "anomalous").length;
    const blind = payload.objects.filter(item => item.state === "blind").length;
    const window = payload.window?.from ? `${payload.window.from} – ${payload.window.to}` : "all history";
    $("#pl-status").textContent = `${items.length} of ${payload.objects.length} tables · ${anomalous} anomalous`
      + (blind ? ` · ${blind} blind` : "")
      + ` · ${window} · source: ${payload.source}`
      + (payload.untracked_objects ? ` · ${payload.untracked_objects} untracked` : "");
    const domain = domainOf(payload.window, payload.objects.map(item => [...item.points, ...item.snapshots]));
    const grid = $("#pl-grid");
    grid.replaceChildren(...(items.length ? items.map(item => card(item, domain)) : [el("p", {class: "pl-empty", text: "No time series match this filter."})]));
  }

  function statePill(item) {
    const pills = [];
    if (item.depth && item.depth !== "off") pills.push(el("span", {class: "pl-pill is-depth", text: item.depth}));
    if (item.state) pills.push(el("span", {class: `pl-pill is-${item.state}`, text: item.state}));
    if (item.coverage_status === "degraded") pills.push(el("span", {class: "pl-pill is-degraded", text: "degraded"}));
    if (item.stale) pills.push(el("span", {class: "pl-pill is-stale", text: "stale"}));
    return pills;
  }

  function card(item, domain) {
    const snapshots = plottedSnapshots(item);
    const frame = chart({width: 300, height: 74, domain, values: [
      ...item.points.map(point => point[1]), ...snapshots.map(point => point[1]), ...(item.expected_range || []),
    ]});
    if (item.expected_range) {
      const [low, high] = item.expected_range;
      frame.root.append(svg("rect", {class: "pl-band", x: frame.padX, width: frame.width - frame.padX * 2, y: frame.y(high), height: Math.max(1, frame.y(low) - frame.y(high))}));
    }
    polyline(frame, item.points);
    for (const [observed, value, estimate] of snapshots) {
      frame.root.append(svg("circle", {class: `pl-dot${estimate ? " is-estimate" : ""}`, cx: frame.x(dayIndex(observed)), cy: frame.y(value), r: 2.4}));
    }
    const last = item.points.at(-1);
    if (last && Number.isFinite(last[1])) {
      frame.root.append(svg("circle", {class: `pl-dot pl-last${item.state === "anomalous" ? " is-anomalous" : ""}`, cx: frame.x(dayIndex(last[0])), cy: frame.y(last[1]), r: 3}));
    }
    registerCrosshair(frame, day => [
      item.points.length ? `${item.label}: ${fmt(valueOn(item.points, day))} rows that day`
        : `${item.label}: ${fmt(valueOn(item.snapshots, day))} rows in total`,
      item.expected_range ? `expected now ${fmt(item.expected_range[0])}–${fmt(item.expected_range[1])}` : "",
    ].filter(Boolean));
    const foot = [
      item.coverage_reason ? `reason: ${item.coverage_reason}` : null,
      item.points.length ? `${item.points.length} days` : (item.snapshots.length ? `${item.snapshots.length} snapshots` : null),
      latestTotal(item) !== null ? `${fmt(latestTotal(item))} rows in total` : null,
      item.metrics_tracked ? `${item.metrics_tracked} metrics` : null,
      item.finding_count ? `${item.finding_count} active finding${item.finding_count > 1 ? "s" : ""}` : null,
    ].filter(Boolean).map(text => el("span", {text}));
    return el("button", {
      type: "button", class: `pl-card${item.state === "anomalous" ? " is-anomalous" : ""}`,
      onclick: () => openDetail(item.graph, item.object_id),
    },
    el("div", {class: "pl-card-head"},
      el("span", {class: "pl-card-title", text: item.label, title: item.object_id}),
      ...statePill(item),
      el("span", {class: "pl-card-delta", text: delta(item.delta_7d_pct)})),
    el("div", {class: "pl-card-graph", text: `${item.graph} · ${item.object_id}`}),
    frame.root,
    el("div", {class: "pl-card-foot"}, ...foot));
  }

  // ---------- single table detail ----------

  async function openDetail(graph, objectId, push = true) {
    if (push) {
      const params = new URLSearchParams({graph, object: objectId, days: state.days});
      history.pushState({graph, objectId}, "", `/pulse?${params}`);
    }
    $("#pl-overview").hidden = true;
    $("#pl-detail").hidden = false;
    $("#pl-detail-title").textContent = objectId;
    $("#pl-detail-meta").textContent = "Loading…";
    $("#pl-bands").replaceChildren();
    $("#pl-side").replaceChildren();
    $("#pl-detail-notice").replaceChildren();
    const request = ++state.request;
    let detail;
    try {
      const query = new URLSearchParams({graph, object_id: objectId, days: state.days});
      detail = await api(`/api/anomaly/pulse/object?${query}`);
    } catch (error) {
      if (request === state.request) $("#pl-detail-meta").textContent = `Could not load this table: ${error.message}`;
      return;
    }
    if (request !== state.request) return;  // a newer navigation superseded this response
    state.detail = detail;
    renderDetail();
  }

  function band(title, note, frame, legend = []) {
    return el("section", {class: "pl-band-card"},
      el("h2", {}, title, note ? el("small", {text: note}) : null),
      frame.root,
      legend.length ? el("div", {class: "pl-legend"}, ...legend) : null);
  }

  function decorate(frame, detail) {
    for (const item of detail.ignored) {
      const x = frame.x(dayIndex(item.bucket_date));
      const step = Math.max(2, frame.x(frame.domain[0] + 1) - frame.x(frame.domain[0]));
      frame.root.append(svg("rect", {class: "pl-ignored", x: x - step / 2, width: step, y: frame.top, height: frame.bottom - frame.top}));
    }
    for (const change of detail.schema_changes) {
      const x = frame.x(dayIndex(change.observed_at));
      frame.root.append(svg("line", {class: "pl-schema", x1: x, x2: x, y1: frame.top, y2: frame.bottom}));
    }
  }

  function renderDetail() {
    const detail = state.detail;
    state.charts = [];
    hideCrosshair();
    $("#pl-detail-title").textContent = detail.label;
    $("#pl-detail-meta").textContent = [
      `${detail.graph} · ${detail.object_id}`, detail.state ? `state: ${detail.state}` : null,
      delta(detail.delta_7d_pct) || null, `source: ${detail.source}`,
      detail.origins?.length ? `origin: ${detail.origins.join(", ")}` : null,
      detail.window?.from ? `${detail.window.from} – ${detail.window.to}` : null,
    ].filter(Boolean).join(" · ");
    $("#pl-detail-notice").replaceChildren(...(detail.stale ? [el("p", {class: "pl-notice",
      text: "Stale signals: the physical schema changed after the last observe run. State, expected band and findings describe the old schema."})] : []));
    const fieldSeries = detail.fields.flatMap(field => Object.values(field.metrics));
    const domain = domainOf(detail.window, [detail.rows, detail.snapshots, ...detail.lineage.map(item => item.points), ...fieldSeries, ...detail.categories.map(item => item.points)]);
    const bands = [];

    // 1. Row volume with corridor, ignored days and schema changes.
    const totals = plottedSnapshots(detail);
    const rows = chart({width: 900, padX: 52, height: 150, domain, axis: true, values: [...detail.rows.map(p => p[1]), ...totals.map(p => p[1]), ...(detail.expected_range || [])]});
    decorate(rows, detail);
    if (detail.expected_range) {
      const [low, high] = detail.expected_range;
      rows.root.append(svg("rect", {class: "pl-band", x: rows.padX, width: rows.width - rows.padX * 2, y: rows.y(high), height: Math.max(1, rows.y(low) - rows.y(high))}));
    }
    polyline(rows, detail.rows);
    for (const [observed, value, estimate] of totals) {
      rows.root.append(svg("circle", {class: `pl-dot${estimate ? " is-estimate" : ""}`, cx: rows.x(dayIndex(observed)), cy: rows.y(value), r: 3}));
    }
    axisLabels(rows);
    yLabels(rows);
    registerCrosshair(rows, day => [`rows: ${fmt(valueOn(detail.rows, day) ?? valueOn(detail.snapshots, day))}`,
      ...detail.ignored.filter(item => dayIndex(item.bucket_date) === day).map(item => `ignored: ${item.reason}`)]);
    const rowLegend = [];
    if (detail.expected_range) rowLegend.push(el("span", {text: `grey band: expected now ${fmt(detail.expected_range[0])}–${fmt(detail.expected_range[1])}`}));
    if (detail.ignored.length) rowLegend.push(el("span", {text: `${detail.ignored.length} ignored day(s) shaded`}));
    if (detail.schema_changes.length) rowLegend.push(el("span", {text: `${detail.schema_changes.length} schema change(s) as dashed lines`}));
    if (latestTotal(detail) !== null) rowLegend.push(el("span", {text: `${fmt(latestTotal(detail))} rows in total at the last observe run`}));
    bands.push(band("Row volume", detail.rows.length ? "rows per day" : "total rows per observe run", rows, rowLegend));

    // 2. Lineage ratios per upstream edge.
    for (const edge of detail.lineage) {
      const frame = chart({width: 900, padX: 52, height: 80, domain, values: edge.points.map(p => p[1])});
      decorate(frame, detail);
      polyline(frame, edge.points);
      yLabels(frame);
      registerCrosshair(frame, day => [`${edge.upstream} → ${detail.label}: ${fmt(valueOn(edge.points, day))}`]);
      bands.push(band(`Lineage ratio from ${edge.upstream}`, "downstream ÷ upstream rows", frame));
    }

    // 3. Field metrics; fields named by active findings come first.
    const flagged = new Set(detail.findings.map(item => item.field).filter(Boolean));
    const fields = [...detail.fields].sort((a, b) => Number(flagged.has(b.field)) - Number(flagged.has(a.field)));
    for (const field of fields) {
      const metrics = field.metrics;
      if (metrics.null_rate?.some(point => point[1] > 0)) {
        const frame = chart({width: 900, padX: 52, height: 70, domain, values: metrics.null_rate.map(p => p[1])});
        decorate(frame, detail);
        polyline(frame, metrics.null_rate);
        yLabels(frame, pct);
        registerCrosshair(frame, day => [`${field.field} null rate: ${pct(valueOn(metrics.null_rate, day))}`]);
        bands.push(band(`${field.field} · null rate`, flagged.has(field.field) ? "has an active finding" : "", frame));
      }
      if (metrics.p50) {
        const values = [...metrics.p50, ...(metrics.p10 || []), ...(metrics.p90 || [])].map(p => p[1]);
        const frame = chart({width: 900, padX: 52, height: 80, domain, values});
        decorate(frame, detail);
        if (metrics.p10 && metrics.p90) {
          const upper = metrics.p90.map(p => `${frame.x(dayIndex(p[0])).toFixed(1)},${frame.y(p[1]).toFixed(1)}`);
          const lower = [...metrics.p10].reverse().map(p => `${frame.x(dayIndex(p[0])).toFixed(1)},${frame.y(p[1]).toFixed(1)}`);
          frame.root.append(svg("polygon", {class: "pl-range", points: [...upper, ...lower].join(" ")}));
        }
        polyline(frame, metrics.p50);
        yLabels(frame);
        registerCrosshair(frame, day => [`${field.field} median: ${fmt(valueOn(metrics.p50, day))}`,
          `p10–p90: ${fmt(valueOn(metrics.p10 || [], day))}–${fmt(valueOn(metrics.p90 || [], day))}`]);
        bands.push(band(`${field.field} · median`, "shaded p10–p90", frame));
      }
      if (metrics.distinct && new Set(metrics.distinct.map(p => p[1])).size > 1) {
        const frame = chart({width: 900, padX: 52, height: 60, domain, values: metrics.distinct.map(p => p[1])});
        decorate(frame, detail);
        polyline(frame, metrics.distinct);
        yLabels(frame);
        registerCrosshair(frame, day => [`${field.field} distinct: ${fmt(valueOn(metrics.distinct, day))}`]);
        bands.push(band(`${field.field} · distinct values`, "", frame));
      }
    }

    // 4. Category shares as 100 % stacked columns.
    // A field whose only value is always the same (e.g. a new, all-NULL column) tells nothing.
    const informative = category => new Set(category.points.flatMap(([, shares]) => Object.keys(shares))).size > 1;
    for (const category of detail.categories.filter(informative)) bands.push(categoryBand(category, domain, detail));

    $("#pl-bands").replaceChildren(...bands);
    renderSide(detail);
  }

  function categoryBand(category, domain, detail) {
    const totals = new Map();
    for (const [, shares] of category.points) {
      for (const [key, value] of Object.entries(shares)) totals.set(key, (totals.get(key) || 0) + value);
    }
    const keys = [...totals.keys()].sort((a, b) => totals.get(b) - totals.get(a));
    const frame = chart({width: 900, padX: 52, height: 90, domain, values: [0, 1], padTop: 4, padBottom: 4});
    frame.low = 0; frame.high = 1;
    const step = Math.max(1.5, frame.x(domain[0] + 1) - frame.x(domain[0]));
    for (const [bucket, shares] of category.points) {
      let offset = 0;
      keys.forEach((key, index) => {
        const share = shares[key] || 0;
        if (share <= 0) return;
        const top = frame.bottom - (offset + share) * (frame.bottom - frame.top);
        const height = share * (frame.bottom - frame.top);
        frame.root.append(svg("rect", {class: `pl-cat-${index % CATEGORY_CLASSES}`, x: frame.x(dayIndex(bucket)) - step / 2, width: step * 0.9, y: top, height}));
        offset += share;
      });
    }
    decorate(frame, detail);
    registerCrosshair(frame, day => {
      const shares = category.points.find(point => dayIndex(point[0]) === day)?.[1];
      return shares ? keys.filter(key => shares[key]).map(key => `${key}: ${pct(shares[key])}`) : ["no data"];
    });
    const legend = keys.slice(0, 8).map((key, index) => el("span", {}, el("i", {class: `pl-cat-${index % CATEGORY_CLASSES}`}), key));
    return band(`${category.field} · category shares`, "100 % per day", frame, legend);
  }

  function renderSide(detail) {
    const side = $("#pl-side");
    if (!detail.findings.length) {
      side.replaceChildren(el("p", {class: "pl-side-note", text: "No active findings for this table in the latest observe run."}));
      return;
    }
    side.replaceChildren(...detail.findings.map(finding => {
      const det = finding.details && typeof finding.details === "object" ? finding.details : null;
      const conservationMeta = det && typeof det.mass_ratio === "number"
        ? el("div", {class: "pl-conserve-box"},
            el("div", {text: `Mass ratio: ${(det.mass_ratio * 100).toFixed(2)}% (delta: ${det.mass_delta >= 0 ? "+" : ""}${Number(det.mass_delta).toLocaleString()})`}),
            el("div", {text: `Upstream ${det.upstream_label}.${det.upstream_field}: ${Number(det.upstream_sum).toLocaleString()} (${det.upstream_rows} rows) -> Downstream: ${Number(det.downstream_sum).toLocaleString()} (${det.downstream_rows} rows)`}),
            ...(Array.isArray(det.orphan_checks) ? det.orphan_checks.map(o =>
              el("div", {class: "pl-orphan-line", text: `Orphan join check: ${o.fact_key_field} -> ${o.dim_object}.${o.dim_key_field}: ${o.orphan_rows}/${o.total_rows} unmatched (${(o.orphan_rate * 100).toFixed(2)}%)`})
            ) : []))
        : null;
      return el("article", {class: "pl-finding"},
        el("h3", {text: `${finding.category}${finding.field ? ` · ${finding.field}` : ""} · ${finding.rule}`}),
        el("p", {text: finding.summary}),
        conservationMeta,
        finding.downstream_affected?.length ? el("p", {text: `Downstream affected: ${finding.downstream_affected.join(", ")}`}) : null,
        finding.evidence_sql ? el("code", {text: finding.evidence_sql}) : null,
        el("div", {class: "pl-actions"},
          copyButton("Copy for agent", [
            `Observation on ${detail.graph}:${detail.object_id}`,
            detail.stale ? "WARNING: stale signals; the physical schema changed after this observe run." : "",
            `Finding: ${finding.finding_id} (${finding.category}/${finding.rule})`,
            finding.summary, finding.evidence_sql ? `Evidence SQL: ${finding.evidence_sql}` : "",
            "Investigate the cause; this finding is a reason to look, not a proven root cause.",
          ].filter(Boolean).join("\n")),
          copyButton("Copy ignore cmd", `tarel observe ignore --object ${detail.object_id} --date ${detail.window?.to || ""} --reason ""`)));
    }));
  }

  function copyButton(label, text) {
    return el("button", {type: "button", class: "pl-quiet", text: label, onclick: async event => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(text);
        button.textContent = "Copied";
      } catch (_error) {
        button.textContent = "Clipboard unavailable";
      }
      setTimeout(() => { button.textContent = label; }, 1600);
    }});
  }

  function showOverview(push = true) {
    if (push) history.pushState({}, "", `/pulse?days=${encodeURIComponent(state.days)}`);
    $("#pl-detail").hidden = true;
    $("#pl-overview").hidden = false;
    // The cache belongs to one window; Back/Forward can change the window without a click.
    if (state.overview && state.overviewDays === state.days) {
      state.request += 1;  // drop any detail response still in flight
      renderOverview();
    } else {
      loadOverview();
    }
  }

  // ---------- controls ----------

  function syncButtons() {
    document.querySelectorAll("[data-days]").forEach(button => button.classList.toggle("is-active", button.dataset.days === state.days));
    document.querySelectorAll("[data-state]").forEach(button => button.classList.toggle("is-active", button.dataset.state === state.filter));
  }

  // Shares the Atlas light/dark choice with the Explore view; only an explicit toggle saves it.
  function setDark(enabled, persist = true) {
    document.body.classList.toggle("pl-dark", enabled);
    $("#pl-theme").textContent = enabled ? "Light" : "Dark";
    if (!persist) return;
    try { localStorage.setItem(MODE_KEY, enabled ? "dark" : "light"); } catch (_error) { /* private mode */ }
  }

  function routeFromLocation() {
    const params = new URLSearchParams(location.search);
    const days = params.get("days");
    if (days && [...document.querySelectorAll("[data-days]")].some(button => button.dataset.days === days)) state.days = days;
    syncButtons();
    if (params.get("graph") && params.get("object")) openDetail(params.get("graph"), params.get("object"), false);
    else showOverview(false);
  }

  document.querySelectorAll("[data-days]").forEach(button => button.addEventListener("click", () => {
    state.days = button.dataset.days;
    state.overview = null;
    syncButtons();
    if (!$("#pl-detail").hidden && state.detail) openDetail(state.detail.graph, state.detail.object_id);
    else showOverview();
  }));
  document.querySelectorAll("[data-state]").forEach(button => button.addEventListener("click", () => {
    state.filter = button.dataset.state;
    syncButtons();
    if (state.overview) renderOverview();
  }));
  $("#pl-search").addEventListener("input", event => { state.query = event.target.value; if (state.overview) renderOverview(); });
  $("#pl-sort").addEventListener("change", event => { state.sort = event.target.value; if (state.overview) renderOverview(); });
  $("#pl-back").addEventListener("click", () => showOverview());
  $("#pl-theme").addEventListener("click", () => setDark(!document.body.classList.contains("pl-dark")));
  window.addEventListener("popstate", routeFromLocation);
  let dark = false;
  try { dark = localStorage.getItem(MODE_KEY) === "dark"; } catch (_error) { dark = false; }
  setDark(dark, false);
  routeFromLocation();
})();
