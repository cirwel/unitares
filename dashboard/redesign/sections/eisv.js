/*
 * EISV section — fleet trajectory charts (Chart.js) + per-resident heatmap.
 * Built from eisv-charts.js oracle, distilled to two line charts:
 *   upper = E, I, coherence (+ coherence equilibrium line)
 *   lower = S, V (+ zero line)
 * Plus a Fleet heatmap (revived from the classic dashboard): a residents ×
 * {E,I,S,V,coherence} grid so an outlier resident pops out instead of being
 * averaged into the blended fleet line. Reads DATA.eisv() + DATA.residents().
 * Upgrade over the oracle: source lanes/filtering keep instruments distinct,
 * and every chart/table colour is read from design tokens. Fleet readings use
 * a neutral surface rather than converting observations into red/green verdicts.
 */
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  let MODEL = { series: [], coherenceEq: 0.5, source: "snapshot", sourceLanes: [], recentAgents: [] };
  let SOURCE_FILTER = "all";
  let SCALE_MODE = "full"; // "full" | "fit"
  let upper = null, lower = null;
  // Raw eisv_update events in the live window — seeded from the REST backfill,
  // then grown by pushed events so the chart re-buckets in place (true diff-push
  // instead of a full refetch). Bounded so a long-lived tab can't grow unbounded.
  let RAW = [];
  const RAW_MAX = 400;
  // Minimum y-axis span when auto-fitting so sub-0.001 scrape jitter stays flat
  // instead of filling the canvas, while real 0.02–0.10 dips expand legibly.
  const MIN_STATE_FIT_SPAN = 0.08;
  const MIN_INNOVATION_FIT_SPAN = 0.04;

  function rgba(hex, a) {
    const h = hex.replace("#", "");
    if (h.length < 6) return hex;
    const n = parseInt(h, 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
  }

  function yBoundsFor(values, fullMin, fullMax, opts) {
    const forceFit = !!(opts && opts.forceFit);
    const digits = (SCALE_MODE === "fit" || forceFit) ? 3 : 2;
    const tickFmt = (v) => Number(v).toFixed(digits);
    const finite = (values || []).filter((v) => typeof v === "number" && Number.isFinite(v));
    const domainMin = (opts && typeof opts.domainMin === "number") ? opts.domainMin : fullMin;
    const domainMax = (opts && typeof opts.domainMax === "number") ? opts.domainMax : fullMax;
    if (!finite.length) {
      return { min: fullMin, max: fullMax, ticks: { callback: tickFmt } };
    }
    let lo = Math.min.apply(null, finite);
    let hi = Math.max.apply(null, finite);
    if (SCALE_MODE !== "fit" && !forceFit) {
      // Never clip legitimate points (e.g. V in [-1, -0.6)) even in full mode.
      return {
        min: lo < fullMin ? Math.min(domainMin, lo) : fullMin,
        max: hi > fullMax ? Math.max(domainMax, hi) : fullMax,
        ticks: { callback: tickFmt },
      };
    }
    if (opts && opts.includeZero) {
      lo = Math.min(lo, 0);
      hi = Math.max(hi, 0);
    }
    const minSpan = (opts && opts.minSpan) || MIN_STATE_FIT_SPAN;
    const rawSpan = hi - lo;
    const pad = Math.max(rawSpan * 0.15, (minSpan - rawSpan) / 2, 0.005);
    const clampMin = Math.min(domainMin, lo);
    const clampMax = Math.max(domainMax, hi);
    let min = Math.min(lo, Math.max(clampMin, lo - pad));
    let max = Math.max(hi, Math.min(clampMax, hi + pad));
    if (max - min < minSpan) {
      const deficit = minSpan - (max - min);
      if (min - deficit / 2 >= clampMin && max + deficit / 2 <= clampMax) {
        min -= deficit / 2;
        max += deficit / 2;
      } else if (min <= clampMin) {
        max = Math.min(clampMax, clampMin + minSpan);
      } else {
        min = Math.max(clampMin, clampMax - minSpan);
      }
    }
    min = Math.floor(min * 1000) / 1000;
    max = Math.ceil(max * 1000) / 1000;
    return { min, max, ticks: { callback: tickFmt } };
  }

  function baseOptions(extraY) {
    const grid = rgba(cssVar("--ink") || "#888", 0.06);
    const tick = cssVar("--muted") || "#888";
    const surface = cssVar("--surface") || "#222";
    const line = cssVar("--line-2") || "#444";
    const yTicks = Object.assign(
      { color: tick, font: { family: "Geist Mono", size: 10 }, callback: (v) => Number(v).toFixed(2) },
      (extraY && extraY.ticks) || {},
    );
    return {
      responsive: true, maintainAspectRatio: false, animation: { duration: 250 },
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: true, position: "bottom", labels: { color: tick, font: { family: "Inter", size: 11 }, boxWidth: 10, boxHeight: 10, usePointStyle: true } },
        tooltip: { backgroundColor: surface, borderColor: line, borderWidth: 1, titleColor: cssVar("--ink"), bodyColor: tick, titleFont: { family: "Geist Mono" }, bodyFont: { family: "Geist Mono", size: 11 }, padding: 10 },
      },
      scales: {
        x: { grid: { color: grid, drawTicks: false }, ticks: { color: tick, font: { family: "Geist Mono", size: 10 }, maxRotation: 0, autoSkipPadding: 16 } },
        y: Object.assign({ grid: { color: grid } }, extraY, { ticks: yTicks }),
      },
    };
  }

  function ds(label, data, color, opts) {
    return Object.assign({ label, data, borderColor: color, backgroundColor: rgba(color, 0.08), borderWidth: 2, pointRadius: 0, tension: 0.35, fill: true }, opts || {});
  }

  // dashed reference-line plugin (equilibrium / zero)
  function refLine(value, color) {
    return {
      id: "ref" + value, afterDraw(chart) {
        const { ctx, chartArea, scales } = chart;
        const y = scales && scales.y;
        if (!y || !chartArea) return;
        if (typeof y.min === "number" && value < y.min) return;
        if (typeof y.max === "number" && value > y.max) return;
        const { left, right, top, bottom } = chartArea;
        const yp = y.getPixelForValue(value);
        if (typeof top === "number" && typeof bottom === "number" && (yp < top || yp > bottom)) return;
        ctx.save(); ctx.beginPath(); ctx.setLineDash([4, 4]); ctx.strokeStyle = rgba(color, 0.5);
        ctx.moveTo(left, yp); ctx.lineTo(right, yp); ctx.stroke(); ctx.restore();
      },
    };
  }

  function fleetUpperY(series) {
    const vals = [];
    (series || []).forEach((p) => { vals.push(p.E, p.I, p.C); });
    return yBoundsFor(vals, 0, 1);
  }

  function fleetLowerY(series) {
    const vals = [];
    (series || []).forEach((p) => { vals.push(p.S, p.V); });
    return yBoundsFor(vals, -0.6, 1, { includeZero: true, domainMin: -1, domainMax: 1 });
  }

  function build() {
    if (upper) { upper.destroy(); upper = null; }
    if (lower) { lower.destroy(); lower = null; }
    const s = MODEL.series, labels = s.map((p) => p.t);
    const E = cssVar("--eisv-e"), I = cssVar("--eisv-i"), Sc = cssVar("--eisv-s"), V = cssVar("--eisv-v"), C = cssVar("--eisv-c");
    const muted = cssVar("--muted");

    upper = new Chart($("#eisv-upper"), {
      type: "line",
      data: { labels, datasets: [
        ds("Energy", s.map((p) => p.E), E),
        ds("Integrity", s.map((p) => p.I), I),
        ds("Coherence", s.map((p) => p.C), C, { fill: false, borderDash: [5, 4], borderWidth: 1.5 }),
      ] },
      options: baseOptions(fleetUpperY(s)),
      plugins: [refLine(MODEL.coherenceEq, muted)],
    });
    lower = new Chart($("#eisv-lower"), {
      type: "line",
      data: { labels, datasets: [
        ds("Entropy", s.map((p) => p.S), Sc),
        ds("Valence", s.map((p) => p.V), V),
      ] },
      options: baseOptions(fleetLowerY(s)),
      plugins: [refLine(0, muted)],
    });
  }

  function fmtValue(value) {
    return typeof value === "number" && Number.isFinite(value) ? value.toFixed(2) : "—";
  }

  function fmtAxis(value) {
    return typeof value === "number" && Number.isFinite(value) ? value.toFixed(4) : "—";
  }

  function observationAge(timestamp) {
    const time = timestamp && Date.parse(timestamp);
    if (!Number.isFinite(time)) return "observation time unrecorded";
    const seconds = Math.floor((Date.now() - time) / 1000);
    if (seconds < 0) return "observation time ahead of browser clock";
    if (seconds < 60) return `${seconds}s ago`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
    return `${Math.floor(seconds / 86400)}d ago`;
  }

  function sourceBadge(source) {
    const label = source === "live" || source === "snapshot" ? source : "unavailable";
    return `<span class="src-badge ${label}">${label}</span>`;
  }

  function sourceOptions(lanes) {
    const mixed = (lanes || []).length > 1 ? "all sources · mixed" : "all sources";
    return [`<option value="all">${mixed}</option>`].concat(
      (lanes || []).map((lane) => `<option value="${esc(lane.source)}">${esc(lane.source)} · ${lane.events}</option>`),
    ).join("");
  }

  function sourceLanesHTML(lanes) {
    if (!lanes || !lanes.length) {
      return `<div class="panel" style="margin-bottom:var(--space-5)">
        <div class="panel-head"><h2>Measurement lanes</h2></div>
        <p class="empty">No source envelope in this window.</p></div>`;
    }
    const grid = "minmax(210px,2fr) repeat(6,minmax(62px,1fr)) minmax(90px,1fr) minmax(115px,1fr)";
    const rowStyle = `display:grid;grid-template-columns:${grid};gap:6px;align-items:center;min-width:960px`;
    const header = ["source / input coverage", "events", "E", "I", "S", "V", "confidence", "actuator req/app", "latest observation"]
      .map((label) => `<div style="font-size:var(--text-xs);color:var(--muted);text-transform:uppercase;letter-spacing:var(--tracking-label)">${label}</div>`).join("");
    const rows = lanes.map((lane) => {
      const unknown = lane.unknownProvenance ?? lane.events;
      const missing = [
        lane.missingObservations ? `${lane.missingObservations} observation(s) with missing inputs: ${(lane.missingInputs || []).join(", ")}` : "",
        unknown ? `${unknown} observation(s): input coverage unrecorded` : "",
        !unknown && !lane.missingObservations ? "No missing inputs reported" : "",
      ].filter(Boolean).join(" · ");
      return `<div style="${rowStyle};padding:7px 0;border-top:1px solid var(--line-2)" title="${esc(missing)}">
        <div style="font-family:var(--font-mono);font-size:var(--text-sm);color:var(--ink-2)">${esc(lane.source)}<div class="sub">${esc(missing)}</div></div>
        <div>${lane.events}</div><div>${fmtAxis(lane.E)}</div><div>${fmtAxis(lane.I)}</div>
        <div>${fmtAxis(lane.S)}</div><div>${fmtAxis(lane.V)}</div><div>${fmtValue(lane.confidence)}</div>
        <div>${lane.enforcementRequested || 0} / ${lane.enforcementApplied || 0}</div>
        <div title="${esc(lane.latest || "No observation timestamp recorded")}">${observationAge(lane.latest)}</div></div>`;
    }).join("");
    return `<div class="panel" style="margin-bottom:var(--space-5)">
      <div class="panel-head" style="margin-bottom:var(--space-3)"><h2>Measurement lanes</h2>
        <span class="spring"></span><span class="fresh">event-weighted · sources never averaged together here</span></div>
      <div style="overflow-x:auto;font-family:var(--font-mono);font-size:var(--text-sm)">
        <div style="${rowStyle};padding-bottom:6px">${header}</div>${rows}</div></div>`;
  }

  // Fleet readings — residents × {E,I,S,V,coherence}. Values use a neutral
  // surface rather than a red/green health transform: an observation is not a
  // verdict, and each dimension's interpretation belongs in the policy layer.
  // Lives in its own #eisv-heatmap container so a periodic refresh can swap it
  // without tearing down the Chart.js canvases beside it.
  function heatmapHTML(residents) {
    const rows = (residents || []).filter((r) => r && r.eisv && r.eisv.E != null);
    if (!rows.length) return "";
    // Four decimals: a typical step is under 0.001, so two hide the movement.
    const fmt = (x) => (x == null ? "—" : Number(x).toFixed(4));
    // Distinguish ODE fallback priors, never-read placeholders, stale carries,
    // and recent held readings so priors/placeholders never masquerade as fresh measurements.
    const heldNote = (r, label) => {
      if (label === "Coh") return "";
      const readings = r.axisReadings;
      if (readings && readings.axes && readings.axes[label]) {
        const entry = readings.axes[label];
        const status = entry.status;
        const age = entry.checkins_since_read;
        if (status === "prior") return "ODE prior";
        if (status === "never_read") return "never read";
        if (status === "stale") return age != null ? `stale ${age} check-in${age === 1 ? "" : "s"}` : "stale";
        if (status === "held") return age == null ? "never read" : `held ${age} check-in${age === 1 ? "" : "s"}`;
        return "";
      }
      if (r.eisvSource === "ode_fallback") return "ODE prior";
      const held = r.heldAxes;
      if (!held || !Object.prototype.hasOwnProperty.call(held, label)) return "";
      return held[label] == null ? "never read" : `held ${held[label]} check-in${held[label] === 1 ? "" : "s"}`;
    };
    const cols = [
      { label: "E", val: (r) => r.eisv.E },
      { label: "I", val: (r) => r.eisv.I },
      { label: "S", val: (r) => r.eisv.S },
      { label: "V", val: (r) => r.eisv.V },
      { label: "Coh", val: (r) => r.coherence },
    ];
    const cell = (value, title) => `<div title="${esc(title)}" style="background:var(--surface-2,var(--surface));border:1px solid var(--line-2);color:var(--ink);font-family:var(--font-mono);font-size:var(--text-sm);text-align:center;padding:6px 0;border-radius:var(--radius-1)">${value}</div>`;
    const headLbl = (t) => `<div style="text-align:center;font-size:var(--text-xs);color:var(--muted);text-transform:uppercase;letter-spacing:var(--tracking-label)">${t}</div>`;
    // Each resident is its own grid row (shared column template) so the whole
    // row is a click target for the per-agent trajectory below. Rows without an
    // agent id (e.g. snapshot-only) stay inert.
    const gridCols = `minmax(72px,1.4fr) repeat(${cols.length}, 1fr)`;
    const rowGrid = `display:grid;grid-template-columns:${gridCols};gap:4px;align-items:stretch`;
    const header = `<div style="${rowGrid};padding:0 1px"><div></div>${cols.map((c) => headLbl(c.label)).join("")}</div>`;
    const body = rows.map((r) => {
      const name = `<div style="font-size:var(--text-sm);color:var(--ink-2);display:flex;align-items:center;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(r.name)}</div>`;
      const cells = cols.map((c) => {
        const text = fmt(c.val(r)), note = heldNote(r, c.label);
        return note
          ? cell(`<span style="color:var(--muted)">${text}</span><div class="sub">${esc(note)}</div>`,
            `${r.name} ${c.label} = ${text}, ${note}: no new reading, so this number is not a measurement of now`)
          : cell(text, `${r.name} ${c.label} = ${text}`);
      }).join("");
      const clickable = !!r.id;
      const attrs = clickable
        ? ` data-traj-id="${esc(r.id)}" data-traj-name="${esc(r.name)}" title="Click for ${esc(r.name)}'s EISV trajectory"` : "";
      return `<div${attrs} style="${rowGrid};border-radius:var(--radius-1);padding:1px${clickable ? ";cursor:pointer" : ""}">${name}${cells}</div>`;
    }).join("");
    return `<div class="panel" style="margin-bottom:var(--space-5)">
        <div class="panel-head" style="margin-bottom:var(--space-3)"><h2>Fleet readings</h2>
          <span class="spring"></span><span class="fresh">reported values · neutral display · grey = held, no new reading · click a row</span></div>
        <div style="display:flex;flex-direction:column;gap:4px">${header}${body}</div></div>`;
  }

  // ---- Per-agent EISV trajectory (drill-down from heatmap or recent picker) -
  let trajUpper = null, trajLower = null, selectedId = null, selectedName = null;
  let trajPoints = [], trajLoading = false, clickBound = false, controlsBound = false;
  let trajSource = null, trajContext = null;
  let trajSignal = "smoothed"; // "smoothed" | "innovation"
  let trajMode = "all"; // "all" (lifespan sampled) | "recent" (consecutive latest)
  let inspector = null;
  let selectionVersion = 0;

  function fmtT(t, wideSpan) {
    const d = new Date(t);
    if (isNaN(d)) return "";
    if (!wideSpan) {
      const p = (x) => String(x).padStart(2, "0");
      return p(d.getHours()) + ":" + p(d.getMinutes());
    }
    return (d.getMonth() + 1) + "/" + d.getDate();
  }

  const recordedSource = (s) => typeof s === "string" && s.length > 0 && !["unknown", "unknown_legacy"].includes(s);

  // Pre-EMA innovation (obs - prior_smoothed) is valid as a primary chart series
  // ONLY when the behavioral estimator actually owned the primary vector. During
  // ode_fallback warm-up (e.g. reading 2 at confidence 0.2), latent behavioral
  // innovation exists in storage while the primary reported vector is still ODE.
  function behavioralInnovationAt(point, dimension) {
    const t = (point && point.telemetry) || {};
    if (t.schema === "eisv.telemetry.summary.legacy") return null;
    if (t.primary_source !== "behavioral" || !recordedSource(t.measurement_source)) return null;
    const inn = t.behavioral_innovation;
    const val = inn && typeof inn === "object" ? inn[dimension] : null;
    return typeof val === "number" && Number.isFinite(val) ? val : null;
  }

  function hasBehavioralInnovation(points) {
    return (points || []).some((pt) => ["E", "I", "S", "V"].some((dim) => behavioralInnovationAt(pt, dim) !== null));
  }

  function trajectoryProducer(point, dimension) {
    const t = point.telemetry || {};
    const legacy = t.schema === "eisv.telemetry.summary.legacy";
    if (dimension === "coherence") {
      const known = !legacy && recordedSource(t.coherence_source) && recordedSource(t.coherence_role);
      return { key: known ? JSON.stringify([t.coherence_source, t.coherence_role, legacy]) : "unrecorded", known,
        label: known ? (t.coherence_role === "ode_control_feedback" ? "ODE control feedback" : t.coherence_source) : "source unrecorded",
        detail: `Source: ${t.coherence_source || "unrecorded"} · role: ${t.coherence_role || "unrecorded"}` };
    }
    const primary = t.primary_source, input = t.measurement_source;
    const known = !legacy && recordedSource(primary) && recordedSource(input);
    const label = !known ? "source unrecorded"
      : primary === "ode_fallback" ? "ODE startup"
      : primary === "behavioral" ? `Behavioral / ${input.replaceAll("_", " ")}`
      : `${primary} / ${input}`;
    // Unknown producers share one points-only legend item; each observation's
    // raw provenance remains available in its tooltip without implying a line.
    return { key: known ? JSON.stringify([primary, input, legacy]) : "unrecorded", known, label,
      detail: `Estimator: ${primary || "unrecorded"} · consumed source: ${input || "unrecorded"}${legacy ? " (legacy inference)" : ""}` };
  }

  function pointAxisUnscored(point, dimension) {
    if (dimension === "coherence") return false;
    if (DATA && typeof DATA.isUnscoredBehavioralAxis === "function") {
      return DATA.isUnscoredBehavioralAxis(point, dimension);
    }
    const readings = point && point.axis_readings;
    if (!readings || readings.shown_from !== "behavioral" || !readings.axes) return false;
    const unscored = (ax) => {
      const entry = readings.axes[ax];
      return !!(entry && (entry.status === "never_read" || entry.status === "stale"));
    };
    return dimension === "V" ? (unscored("V") || unscored("E") || unscored("I")) : unscored(dimension);
  }

  function hasCompositionShift(point) {
    const inf = point && point.inflection;
    return !!(inf && Array.isArray(inf.causes) && inf.causes.includes("composition_shift"));
  }

  function trajectoryDatasets(dimension, label, color) {
    const producers = trajPoints.map((point) => trajectoryProducer(point, dimension));
    const lanes = new Map();
    producers.forEach((producer, index) => {
      if (!pointAxisUnscored(trajPoints[index], dimension)) {
        lanes.set(producer.key, producer);
      }
    });
    const segmentField = dimension === "coherence" ? "coherence" : "eisv";
    const segmentAt = (index) => (trajPoints[index].chart_segments || {})[segmentField];
    const anyShift = trajPoints.some(hasCompositionShift);
    return Array.from(lanes.values()).map((lane) => {
      const baseStyle = lane.known ? (lane.label === "ODE startup" ? "triangle" : "circle") : "crossRot";
      const pointStyle = anyShift && lane.known && lane.label !== "ODE startup"
        ? trajPoints.map((pt) => hasCompositionShift(pt) ? "rect" : baseStyle)
        : baseStyle;
      return ds(`${label} · ${lane.label}`,
        trajPoints.map((point, index) => (
          producers[index].key === lane.key
          && !pointAxisUnscored(point, dimension)
          && Number.isFinite(point[dimension])
            ? point[dimension]
            : null
        )), color, {
          fill: false, tension: 0, spanGaps: false, showLine: lane.known,
          pointRadius: 2.5, pointHoverRadius: 4,
          pointStyle,
          borderDash: dimension === "coherence" || lane.label === "ODE startup" ? [5, 4] : [],
          // Adjacent plotted points can hide a different source in the sampled
          // history. Older servers without run IDs get points, never invented
          // continuity. Explicit nulls also break paths (spanGaps=false).
          segment: { borderColor: (ctx) => Number.isInteger(segmentAt(ctx.p0DataIndex))
            && segmentAt(ctx.p0DataIndex) === segmentAt(ctx.p1DataIndex) ? color : "transparent" },
        });
    });
  }

  function statedConfidenceDatasets() {
    const hasStated = trajPoints.some((p) => p && p.stated_confidence && typeof p.stated_confidence.value === "number");
    if (!hasStated) return [];
    const ink = cssVar("--accent") || cssVar("--ink") || "#e2e8f0";
    const muted = cssVar("--muted") || "#94a3b8";
    const out = [
      ds("Stated confidence (unscored)", trajPoints.map((p) => {
        const sc = p && p.stated_confidence;
        return sc && typeof sc.value === "number" && Number.isFinite(sc.value) ? sc.value : null;
      }), ink, {
        fill: false, tension: 0, spanGaps: false, showLine: false,
        pointRadius: 4, pointHoverRadius: 5.5, pointStyle: "rectRot",
      }),
    ];
    const hasRef = trajPoints.some((p) => p && p.stated_confidence && typeof p.stated_confidence.reference === "number");
    if (hasRef) {
      out.push(ds("Stated confidence median", trajPoints.map((p) => {
        const sc = p && p.stated_confidence;
        return sc && typeof sc.reference === "number" && Number.isFinite(sc.reference) ? sc.reference : null;
      }), muted, {
        fill: false, tension: 0, spanGaps: true, showLine: true,
        borderDash: [2, 3], borderWidth: 1.2, pointRadius: 0,
      }));
    }
    return out;
  }

  function innovationDatasets(dimension, label, color) {
    const producers = trajPoints.map((point) => trajectoryProducer(point, dimension));
    const segmentAt = (index) => (trajPoints[index].chart_segments || {}).eisv;
    const lanes = new Map();
    producers.forEach((producer, index) => {
      if (behavioralInnovationAt(trajPoints[index], dimension) !== null) lanes.set(producer.key, producer);
    });
    if (!lanes.size) {
      return [ds(`${label} · no recorded innovation`, trajPoints.map(() => null), color, {
        fill: false, tension: 0, spanGaps: false, showLine: false, pointRadius: 0,
      })];
    }
    return Array.from(lanes.values()).map((lane) => ds(`${label} · ${lane.label}`,
      trajPoints.map((point, index) => producers[index].key === lane.key ? behavioralInnovationAt(point, dimension) : null), color, {
        fill: false, tension: 0, spanGaps: false, showLine: lane.known,
        pointRadius: 2.5, pointHoverRadius: 4,
        pointStyle: "circle",
        borderDash: [],
        segment: { borderColor: (ctx) => Number.isInteger(segmentAt(ctx.p0DataIndex))
          && segmentAt(ctx.p0DataIndex) === segmentAt(ctx.p1DataIndex) ? color : "transparent" },
      }));
  }

  function formatTermShift(map) {
    if (!map || typeof map !== "object") return "";
    return Object.keys(map).filter((ax) => Array.isArray(map[ax]) && map[ax].length)
      .map((ax) => `${ax}[${map[ax].join(", ")}]`).join(", ");
  }

  function pointInflectionLines(point) {
    const lines = [];
    const t = (point && point.telemetry) || {};
    const raw = t.behavioral_raw_observation;
    if (t.primary_source === "behavioral" && raw && typeof raw === "object") {
      const parts = ["E", "I", "S"].filter((ax) => typeof raw[ax] === "number" && Number.isFinite(raw[ax]))
        .map((ax) => `${ax}=${raw[ax].toFixed(3)}`);
      if (parts.length) lines.push(`Raw behavioral obs: ${parts.join(" · ")}`);
    }
    const readings = point && point.axis_readings;
    if (readings && readings.axes && typeof readings.axes === "object") {
      const tags = ["E", "I", "S", "V"].map((ax) => {
        const entry = readings.axes[ax];
        if (!entry) return null;
        if (entry.status === "held" && entry.checkins_since_read != null) return `${ax}:held(${entry.checkins_since_read})`;
        return `${ax}:${entry.status}`;
      }).filter(Boolean);
      if (tags.length) lines.push(`Axis status: ${tags.join(" · ")}`);
    }
    const inf = point && point.inflection;
    if (inf && Array.isArray(inf.causes)) {
      if (inf.causes.includes("source_switch") && inf.source_change) {
        lines.push(`Inflection: source switch (${inf.source_change.from} → ${inf.source_change.to})`);
      }
      if (inf.causes.includes("instrument_change") && inf.instrument_change) {
        lines.push(`Inflection: instrument ${inf.instrument_change.from || "unrecorded"} → ${inf.instrument_change.to || "unrecorded"}`);
      }
      if (inf.causes.includes("composition_shift")) {
        const added = formatTermShift(inf.added_terms);
        const dropped = formatTermShift(inf.dropped_terms);
        const parts = [added ? `+${added}` : "", dropped ? `−${dropped}` : ""].filter(Boolean).join("; ");
        lines.push(`Inflection: term composition shift (${parts || "active weights changed"})`);
      } else if (inf.causes.includes("held_carry")) {
        lines.push("Inflection: held carry (no new base reading on this check-in)");
      }
    }
    const gapInf = point && point.sampled_interval_inflection;
    if (gapInf && Array.isArray(gapInf.causes) && gapInf.causes.length) {
      const skipped = gapInf.skipped_observations || 1;
      if (gapInf.causes.includes("source_switch") && gapInf.source_change) {
        lines.push(`Prior sampled gap (${skipped} unplotted): source switch (${gapInf.source_change.from} → ${gapInf.source_change.to})`);
      } else if (gapInf.causes.includes("source_excursion")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): unplotted source excursion`);
      } else if (gapInf.causes.includes("unplotted_source_transition")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): recorded source transition`);
      }
      if (gapInf.causes.includes("instrument_change") && gapInf.instrument_change) {
        lines.push(`Prior sampled gap (${skipped} unplotted): instrument ${gapInf.instrument_change.from || "unrecorded"} → ${gapInf.instrument_change.to || "unrecorded"}`);
      } else if (gapInf.causes.includes("instrument_excursion")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): unplotted instrument excursion`);
      } else if (gapInf.causes.includes("unplotted_instrument_transition")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): recorded instrument transition`);
      }
      if (gapInf.causes.includes("composition_shift")) {
        const added = formatTermShift(gapInf.added_terms);
        const dropped = formatTermShift(gapInf.dropped_terms);
        const parts = [added ? `+${added}` : "", dropped ? `−${dropped}` : ""].filter(Boolean).join("; ");
        lines.push(`Prior sampled gap (${skipped} unplotted): composition shift (${parts || "active weights changed"})`);
      } else if (gapInf.causes.includes("composition_excursion")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): transient composition shift and return`);
      } else if (gapInf.causes.includes("unplotted_composition_transition")) {
        lines.push(`Prior sampled gap (${skipped} unplotted): recorded composition transition`);
      }
    }
    const sc = point && point.stated_confidence;
    if (sc && typeof sc === "object") {
      if (typeof sc.value === "number") {
        const refPart = typeof sc.reference === "number"
          ? ` (median ${sc.reference.toFixed(2)}, Δ${sc.deviation >= 0 ? "+" : ""}${Number(sc.deviation || 0).toFixed(2)}, n=${sc.statements || "?"})`
          : (sc.statements ? ` (n=${sc.statements}, <3 for median)` : "");
        lines.push(`Stated confidence (unscored): ${sc.value.toFixed(2)}${refPart}`);
      } else if (typeof sc.reference === "number") {
        lines.push(`Stated confidence: not stated (trailing median ${sc.reference.toFixed(2)}, n=${sc.statements || "?"})`);
      }
    }
    return lines;
  }

  function trajectoryOptions(y) {
    const options = baseOptions(y);
    options.plugins.tooltip.callbacks = {
      title: (items) => items.length ? trajPoints[items[0].dataIndex].t : "",
      afterBody: (items) => {
        if (!items.length) return [];
        const point = trajPoints[items[0].dataIndex];
        const t = point.telemetry || {};
        const lines = [trajectoryProducer(point, "E").detail,
          `Behavioral input: ${t.behavioral_source || "unrecorded"}`];
        if (trajSignal === "innovation") {
          lines.push("Pre-EMA innovation (obs − prior smoothed); ODE startup and held axes omit values");
        } else {
          lines.push(trajectoryProducer(point, "coherence").detail);
        }
        return lines.concat(pointInflectionLines(point));
      },
    };
    return options;
  }

  function datasetValues(datasets) {
    const vals = [];
    (datasets || []).forEach((d) => {
      (d.data || []).forEach((v) => { if (typeof v === "number" && Number.isFinite(v)) vals.push(v); });
    });
    return vals;
  }

  function buildTrajectory() {
    if (trajUpper) { trajUpper.destroy(); trajUpper = null; }
    if (trajLower) { trajLower.destroy(); trajLower = null; }
    const upperCanvas = $("#eisv-traj-upper"), lowerCanvas = $("#eisv-traj-lower");
    if (!upperCanvas || !lowerCanvas || !window.Chart || !trajPoints.length) return;
    const E = cssVar("--eisv-e"), I = cssVar("--eisv-i"), S = cssVar("--eisv-s"), V = cssVar("--eisv-v");
    const C = cssVar("--eisv-c"), muted = cssVar("--muted");
    const spanMs = trajPoints.length > 1
      ? (Date.parse(trajPoints[trajPoints.length - 1].t) - Date.parse(trajPoints[0].t))
      : 0;
    const wideSpan = !(Number.isFinite(spanMs) && spanMs >= 0 && spanMs <= 1.5 * 864e5 && trajPoints.length > 1);
    const labels = trajPoints.map((p) => fmtT(p.t, wideSpan));
    const isInn = trajSignal === "innovation";
    const upperDatasets = isInn ? [
      ...innovationDatasets("E", "ΔE", E),
      ...innovationDatasets("I", "ΔI", I),
    ] : [
      ...trajectoryDatasets("E", "Energy", E),
      ...trajectoryDatasets("I", "Integrity", I),
      ...trajectoryDatasets("coherence", "Coherence", C),
      ...statedConfidenceDatasets(),
    ];
    const lowerDatasets = isInn ? [
      ...innovationDatasets("S", "ΔS", S),
      ...innovationDatasets("V", "ΔV", V),
    ] : [
      ...trajectoryDatasets("S", "Entropy", S),
      ...trajectoryDatasets("V", "Valence", V),
    ];
    const upperY = isInn
      ? yBoundsFor(datasetValues(upperDatasets), -1, 1, { forceFit: true, includeZero: true, minSpan: MIN_INNOVATION_FIT_SPAN, domainMin: -1, domainMax: 1 })
      : yBoundsFor(datasetValues(upperDatasets), 0, 1);
    const lowerY = isInn
      ? yBoundsFor(datasetValues(lowerDatasets), -1, 1, { forceFit: true, includeZero: true, minSpan: MIN_INNOVATION_FIT_SPAN, domainMin: -2, domainMax: 2 })
      : yBoundsFor(datasetValues(lowerDatasets), -1, 1, { includeZero: true });
    // On narrow screens the source-labelled legend needs one row per series.
    // Reserve its space so startup/source lanes cannot crowd out the plot.
    upperCanvas.parentElement.style.height = `${180 + upperDatasets.length * 22}px`;
    lowerCanvas.parentElement.style.height = `${180 + lowerDatasets.length * 22}px`;
    trajUpper = new Chart(upperCanvas, {
      type: "line",
      data: { labels, datasets: upperDatasets },
      options: trajectoryOptions(upperY),
      plugins: [refLine(isInn ? 0 : MODEL.coherenceEq, muted)],
    });
    trajLower = new Chart(lowerCanvas, {
      type: "line",
      data: { labels, datasets: lowerDatasets },
      options: trajectoryOptions(lowerY),
      plugins: [refLine(0, muted)],
    });
  }

  function trajectorySources() {
    const counts = {};
    trajPoints.forEach((point) => {
      const source = DATA.eisvMeasurementSource(point);
      counts[source] = (counts[source] || 0) + 1;
    });
    return Object.keys(counts).sort().map((source) => `${source} ${counts[source]}`).join(" · ");
  }

  function componentsHTML(derivation) {
    const components = derivation.components;
    const dimensions = components && components.dimensions;
    if (!dimensions || typeof dimensions !== "object") {
      return '<p class="sub">Component contributions were not recorded in this envelope.</p>';
    }
    const observed = (value) => value === true ? "observed" : value === false ? "defaulted / unobserved" : "unrecorded";
    const row = (cells) => `<tr>${cells.map((cell) => `<td style="padding:6px;border-top:1px solid var(--line-2)">${cell}</td>`).join("")}</tr>`;
    const rows = ["E", "I", "S", "V"].map((dimension) => {
      const detail = dimensions[dimension];
      if (!detail || typeof detail !== "object") return "";
      const terms = Array.isArray(detail.components) ? detail.components.slice(0, 16) : [];
      const adjustments = Array.isArray(detail.adjustments) ? detail.adjustments.slice(0, 8) : [];
      const role = detail.measurement_role || "role unrecorded";
      return `<tr><th colspan="7" style="text-align:left;padding:10px 6px 4px">${dimension} · base ${fmtValue(detail.base_value)} · submitted output ${fmtValue(detail.value)} · ${esc(role)}</th></tr>` +
        terms.filter((term) => term && typeof term === "object").map((term) => row([
          esc(term.name), esc(term.source || "unrecorded"), fmtValue(term.value),
          fmtValue(term.weight), fmtValue(term.weighted_contribution),
          observed(term.observed), esc(term.default_reason || "—"),
        ])).join("") + adjustments.filter((term) => term && typeof term === "object").map((term) => row([
          `${esc(term.name)} (adjustment)`, esc(term.source || "unrecorded"), fmtValue(term.input_value),
          fmtValue(term.input_weight), `output ${fmtValue(term.output_value)}`,
          observed(term.observed), `retained weight ${fmtValue(term.retained_weight)}`,
        ])).join("");
    }).join("");
    return `<h3>Recorded component contributions</h3><p class="sub">${esc(components.schema || "version unrecorded")} · submitted sensor outputs before BehavioralState input clamping and EMA; adjustments are applied in recorded order. E/I/S are consumed as behavioral inputs. Sensor V is diagnostic and does not produce behavioral V, which is separately derived as an EMA of raw E−I. Input freshness is unrecorded.</p>
      <div style="overflow-x:auto"><table style="width:100%;min-width:760px;font-family:var(--font-mono);font-size:var(--text-sm);border-collapse:collapse;text-align:left">
        <thead><tr>${["component", "source", "value", "weight", "contribution / output", "input", "detail"].map((label) => `<th style="padding:6px">${label}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function calibrationHTML(derivation) {
    const signal = derivation.calibration_signal;
    if (!signal || typeof signal !== "object" || !Object.keys(signal).length) {
      return '<p class="sub">Calibration scope, freshness, and coverage were not recorded in this envelope.</p>';
    }
    const deployed = signal.deployed || {};
    const candidate = signal.agent_candidate || {};
    const cell = (value) => esc(value == null ? "unrecorded" : String(value));
    const row = (label, value) => `<tr><th style="padding:5px;text-align:left">${label}</th><td style="padding:5px">${value}</td></tr>`;
    return `<h3>Calibration evidence</h3><p class="sub">${cell(signal.schema)} · ${signal.policy_applied === false ? "measurement only; agent candidate is not applied to policy" : "policy status unrecorded"}</p>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:var(--space-3)">
        <table style="font-family:var(--font-mono);font-size:var(--text-sm)"><caption style="text-align:left">deployed · ${cell(deployed.scope)}</caption><tbody>
          ${row("error", fmtValue(deployed.calibration_error))}${row("samples", cell(deployed.sample_count))}${row("eligible samples", cell(deployed.eligible_sample_count))}${row("eligible bins", cell(deployed.eligible_bin_count))}${row("freshness", cell(deployed.freshness_status || deployed.freshness_reason))}
        </tbody></table>
        <table style="font-family:var(--font-mono);font-size:var(--text-sm)"><caption style="text-align:left">candidate · ${cell(candidate.scope)}</caption><tbody>
          ${row("status", cell(candidate.evidence_status))}${row("error", fmtValue(candidate.calibration_error))}${row("samples", cell(candidate.sample_count))}${row("sample window", cell(candidate.sample_window))}${row("eligible samples", cell(candidate.eligible_sample_count))}${row("eligible bins", cell(candidate.eligible_bin_count))}${row("freshness", cell(candidate.freshness_status))}${row("freshness rule", cell(candidate.freshness_rule))}${row("age days", fmtValue(candidate.age_days))}${row("freshness note", cell(candidate.freshness_note))}
        </tbody></table>
      </div>`;
  }

  function compactDuration(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "duration unrecorded";
    if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
    if (seconds < 86400) return `${(seconds / 3600).toFixed(seconds % 3600 ? 1 : 0)}h`;
    return `${(seconds / 86400).toFixed(seconds % 86400 ? 1 : 0)}d`;
  }

  function inflectionTapeHTML() {
    if (!trajPoints.length) return "";
    const events = [];
    const spanMs = trajPoints.length > 1
      ? (Date.parse(trajPoints[trajPoints.length - 1].t) - Date.parse(trajPoints[0].t))
      : 0;
    const wideSpan = !(Number.isFinite(spanMs) && spanMs >= 0 && spanMs <= 1.5 * 864e5 && trajPoints.length > 1);
    trajPoints.forEach((pt) => {
      const gap = pt && pt.sampled_interval_inflection;
      const gapCauses = (gap && Array.isArray(gap.causes)) ? gap.causes : [];
      if (gapCauses.length) {
        const aStamp = fmtT(gap.after_t, wideSpan) || gap.after_t || "—";
        const bStamp = fmtT(gap.through_t, wideSpan) || gap.through_t || "—";
        const gapStamp = aStamp === bStamp ? `${aStamp} (gap)` : `${aStamp}–${bStamp}`;
        const gapTitle = `Sampled interval (${gap.skipped_observations || 1} unplotted observation(s) after ${gap.after_t || "?"} through ${gap.through_t || "?"})`;
        const skippedNote = `${gap.skipped_observations || 1} unplotted obs`;
        if (gapCauses.includes("source_switch") && gap.source_change) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap switch", detail: `${gap.source_change.from} → ${gap.source_change.to} (${skippedNote})` });
        } else if (gapCauses.includes("source_excursion")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap excursion", detail: `source changed and returned within ${skippedNote}` });
        } else if (gapCauses.includes("unplotted_source_transition")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap transition", detail: `recorded source changed within ${skippedNote}` });
        }
        if (gapCauses.includes("instrument_change") && gap.instrument_change) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap instrument", detail: `${gap.instrument_change.from || "unrecorded"} → ${gap.instrument_change.to || "unrecorded"} (${skippedNote})` });
        } else if (gapCauses.includes("instrument_excursion")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap instrument", detail: `instrument changed and returned within ${skippedNote}` });
        } else if (gapCauses.includes("unplotted_instrument_transition")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap instrument", detail: `recorded instrument changed within ${skippedNote}` });
        }
        if (gapCauses.includes("composition_shift")) {
          const added = formatTermShift(gap.added_terms);
          const dropped = formatTermShift(gap.dropped_terms);
          const parts = [added ? `added ${added}` : "", dropped ? `expired/dropped ${dropped}` : ""].filter(Boolean).join("; ");
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap shift", detail: `${parts || "observed base terms changed"} (${skippedNote}, SN1 renormalization)` });
        } else if (gapCauses.includes("composition_excursion")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap shift", detail: `observed base terms changed and returned within ${skippedNote} (SN1 renormalization)` });
        } else if (gapCauses.includes("unplotted_composition_transition")) {
          events.push({ stamp: gapStamp, t: gapTitle, kind: "sampled-gap shift", detail: `observed base terms changed within ${skippedNote} (SN1 renormalization)` });
        }
      }
      const inf = pt && pt.inflection;
      const causes = (inf && Array.isArray(inf.causes)) ? inf.causes : [];
      const stamp = fmtT(pt.t, wideSpan) || pt.t || "—";
      if (causes.includes("source_switch") && inf.source_change) {
        events.push({ stamp, t: pt.t, kind: "source switch", detail: `${inf.source_change.from} → ${inf.source_change.to} (regime change, not behavioral drift)` });
      }
      if (causes.includes("instrument_change") && inf.instrument_change) {
        const boundaryLabel = inf.instrument_change.across_unrecorded
          ? "instrument boundary across unstamped observation"
          : "instrument boundary";
        events.push({ stamp, t: pt.t, kind: "instrument change", detail: `${inf.instrument_change.from || "unrecorded"} → ${inf.instrument_change.to || "unrecorded"} (${boundaryLabel})` });
      }
      if (causes.includes("composition_shift")) {
        const added = formatTermShift(inf.added_terms);
        const dropped = formatTermShift(inf.dropped_terms);
        const parts = [added ? `added ${added}` : "", dropped ? `expired/dropped ${dropped}` : ""].filter(Boolean).join("; ");
        events.push({ stamp, t: pt.t, kind: "composition shift", detail: `${parts || "observed base terms changed"} (SN1 weight renormalization)` });
      }
      const sc = pt && pt.stated_confidence;
      if (sc && typeof sc.value === "number") {
        const dev = typeof sc.deviation === "number"
          ? ` vs median ${sc.reference.toFixed(2)} (${sc.deviation >= 0 ? "+" : ""}${sc.deviation.toFixed(2)}, n=${sc.statements})`
          : (sc.statements ? ` (statement #${sc.statements})` : "");
        events.push({ stamp, t: pt.t, kind: "stated confidence", detail: `${sc.value.toFixed(2)}${dev} · unscored first-person trace` });
      }
      const innPairs = ["E", "I", "S", "V"]
        .map((ax) => [ax, behavioralInnovationAt(pt, ax)])
        .filter((pair) => pair[1] !== null && Math.abs(pair[1]) >= 0.04);
      if (innPairs.length) {
        const summary = innPairs.map(([ax, val]) => `Δ${ax} ${val >= 0 ? "+" : ""}${val.toFixed(3)}`).join(" · ");
        events.push({ stamp, t: pt.t, kind: "observation impulse", detail: `${summary} (pre-EMA innovation)` });
      }
    });
    if (!events.length) return "";
    const shown = events.slice(-8);
    const items = shown.map((ev) =>
      `<div style="display:flex;gap:var(--space-2);flex-wrap:wrap;padding:4px 0;border-top:1px solid var(--line-2);font-family:var(--font-mono);font-size:var(--text-xs)">
        <span style="color:var(--muted);min-width:52px" title="${esc(ev.t || "")}">${esc(ev.stamp)}</span>
        <span class="tag" style="padding:0 6px">${esc(ev.kind)}</span>
        <span style="color:var(--ink-2)">${esc(ev.detail)}</span>
      </div>`
    ).join("");
    return `<div id="eisv-inflection-tape" style="margin-top:var(--space-3)">
      <div class="eyebrow" style="margin-bottom:4px">Inflection tape · ${shown.length}${events.length > shown.length ? ` of ${events.length}` : ""} recent cause-tagged event${shown.length === 1 ? "" : "s"}</div>
      ${items}
    </div>`;
  }

  function trajectoryContextHTML() {
    if (!trajContext || typeof trajContext !== "object") {
      return '<p class="sub">Clock-time trajectory context is unrecorded for this source.</p>';
    }
    const cadence = trajContext.cadence || {};
    const transitions = trajContext.transitions || {};
    const slopes = trajContext.slopes_per_hour || {};
    const slopeText = ["E", "I", "S", "V"].map((key) => `${key} ${fmtValue(slopes[key])}`).join(" · ");
    return `<p class="sub">Requested scope: ${cellText(trajContext.observations)} observations over ${compactDuration(trajContext.elapsed_seconds)}; ${cellText(trajContext.points_returned)} plotted. Median cadence ${compactDuration(cadence.median_seconds)}; max gap ${compactDuration(cadence.max_seconds)}. Source transitions ${cellText(transitions.measurement_source)}, maturity transitions ${cellText(transitions.maturity_phase)}. Descriptive slopes/hour: ${slopeText}. These describe recorded measurements, not outcomes.</p>`;
  }

  function cellText(value) {
    return esc(value == null ? "unrecorded" : String(value));
  }

  function renderInspector() {
    const mount = $("#eisv-observation-inspector");
    const button = $("#eisv-inspect-latest");
    if (!mount || !button) return;
    button.disabled = !!(inspector && inspector.loading);
    button.setAttribute("aria-expanded", String(!!inspector));
    button.textContent = inspector ? "Refresh latest observation" : "Inspect latest observation";
    if (!inspector) { mount.innerHTML = ""; return; }
    if (inspector.loading) { mount.innerHTML = '<p class="sub">Loading the latest observation…</p>'; return; }
    const point = inspector.point;
    const head = `<div class="panel-head"><h3>Latest observation · inputs and derivation</h3><span class="spring"></span>${sourceBadge(inspector.source)}</div>`;
    if (!point) {
      mount.innerHTML = head + '<p class="empty">No latest observation is available from this source.</p>';
      return;
    }
    const envelope = point.telemetry_envelope;
    const time = (envelope && envelope.observed_at) || point.t;
    const age = `<p class="sub" title="${esc(time || "unrecorded")}">Observation recorded ${esc(time || "at an unrecorded time")} · ${observationAge(time)}. Input timestamps are unrecorded; observation age does not establish input freshness.</p>`;
    if (!envelope || typeof envelope !== "object") {
      mount.innerHTML = head + age + '<p class="sub">No derivation envelope is available for this latest state observation. An earlier envelope has not been substituted.</p>';
      return;
    }
    const measurement = envelope.measurement || {};
    const primary = measurement.primary || {};
    const behavioral = measurement.behavioral || {};
    const raw = behavioral.raw_observation || {};
    const smoothed = behavioral.smoothed || {};
    const innovation = behavioral.innovation || {};
    const derivation = envelope.derivation || {};
    const maturity = behavioral.warmup || {};
    const missing = Array.isArray(derivation.missing_inputs)
      ? (derivation.missing_inputs.length ? `Missing inputs: ${derivation.missing_inputs.join(", ")}` : "No missing inputs reported")
      : "Input coverage unrecorded";
    const rows = ["E", "I", "S", "V"].map((dimension) => `<tr>
      <th style="padding:6px;text-align:left">${dimension}</th><td>${fmtAxis((primary.values || {})[dimension])}</td>
      <td>${fmtAxis(raw[dimension])}</td><td>${fmtAxis(smoothed[dimension])}</td>
      <td>${fmtAxis(innovation[dimension])}</td></tr>`).join("");
    const distinction = primary.source === "behavioral"
      ? "Primary values use the behavioral estimate. Raw E/I/S are clamped inputs before smoothing; innovation is pre-EMA (obs − prior smoothed); behavioral V separately smooths the raw E−I gap, so it need not equal the difference of the displayed smoothed E and I."
      : "Primary values use a separate instrument; the latent behavioral observations below do not explain the primary values.";
    const features = derivation.inputs && derivation.inputs.features;
    const featureRows = features && typeof features === "object" ? Object.entries(features).slice(0, 20).map(([name, value]) =>
      `<span><code>${esc(name)}</code> ${fmtValue(value)}</span>`).join(" · ") : "";
    mount.innerHTML = head + age +
      `<p class="sub">Primary source: <code>${esc(primary.source || "unknown")}</code> · behavioral input: <code>${esc(behavioral.observation_source || "unrecorded")}</code> · maturity: ${esc(maturity.phase || "unrecorded")}. ${distinction}</p>
       <p class="sub">${esc(missing)}. Observation count: ${fmtValue(behavioral.updates)}. V has no independent raw behavioral input; formula version: ${esc(behavioral.v_formula_version ?? "unrecorded")}.</p>
       <table style="width:100%;max-width:740px;font-family:var(--font-mono);font-size:var(--text-sm);text-align:left"><thead><tr><th>dimension</th><th>primary</th><th>raw behavioral</th><th>smoothed behavioral</th><th>behavioral innovation (obs − prior)</th></tr></thead><tbody>${rows}</tbody></table>
       ${componentsHTML(derivation)}
       ${calibrationHTML(derivation)}
       ${featureRows ? `<details><summary>Recorded input features</summary><p class="sub">${featureRows}</p></details>` : ""}`;
  }

  async function inspectLatest() {
    if (!selectedId || (inspector && inspector.loading)) return;
    const version = selectionVersion;
    const id = selectedId;
    inspector = { loading: true };
    renderInspector();
    let result;
    try {
      result = await DATA.agentHistory(id, { mode: "recent", limit: 1, includeTelemetry: "latest" });
    } catch {
      result = null;
    }
    if (selectionVersion !== version) return;
    const points = (result && result.data && result.data.points) || [];
    // The history API orders by (recorded_at, state_id), so the final row is
    // newest even when multiple observations share a timestamp. Selecting by
    // timestamp alone could choose the older equal-time row whose envelope was
    // intentionally omitted by include_telemetry=latest.
    const latest = points.length ? points[points.length - 1] : null;
    inspector = { loading: false, point: latest, source: result && result.source };
    renderInspector();
  }

  // Whether Fleet readings has a row that opens a trajectory. It lists only
  // configured residents, so an install with none has nothing to click, and
  // the prompt must not point at a grid that is not there.
  const hasConfiguredResidents = () => (MODEL.residents || []).some((r) => r && r.id);
  const pickable = () => (MODEL.residents || []).some((r) => r && r.id && r.eisv && r.eisv.E != null);

  function selectableAgents() {
    const seen = new Set();
    const out = [];
    (MODEL.residents || []).forEach((r) => {
      if (r && r.id && !seen.has(r.id)) {
        seen.add(r.id);
        out.push({ id: r.id, name: r.name || r.id.slice(0, 8), tag: "resident" });
      }
    });
    (MODEL.recentAgents || []).forEach((a) => {
      if (a && a.id && !seen.has(a.id)) {
        seen.add(a.id);
        out.push({ id: a.id, name: a.name || a.id.slice(0, 8), checkins: a.checkins || 0 });
      }
    });
    if (selectedId && !seen.has(selectedId)) {
      out.push({ id: selectedId, name: selectedName || selectedId.slice(0, 8) });
    }
    return out;
  }

  function agentPickerOptionsHTML() {
    const list = selectableAgents();
    if (!list.length) return "";
    return `<option value="">select an agent…</option>` + list.map((a) => {
      const suffix = a.tag ? ` · ${a.tag}` : (a.checkins ? ` · ${a.checkins} recent` : "");
      return `<option value="${esc(a.id)}" data-agent-name="${esc(a.name)}"${a.id === selectedId ? " selected" : ""}>${esc(a.name)}${esc(suffix)}</option>`;
    }).join("");
  }

  function trajectoryControlsHTML() {
    const agents = selectableAgents();
    const picker = agents.length
      ? `<select id="eisv-agent-pick" class="theme-toggle" title="Select any resident or recently active agent">${agentPickerOptionsHTML()}</select>`
      : "";
    if (!selectedId) return picker;
    return `${picker}
      <select id="eisv-traj-mode" class="theme-toggle" title="Observation window">
        <option value="all"${trajMode === "all" ? " selected" : ""}>full lifespan</option>
        <option value="recent"${trajMode === "recent" ? " selected" : ""}>recent raw</option>
      </select>
      <select id="eisv-traj-signal" class="theme-toggle" title="Plotted signal">
        <option value="smoothed"${trajSignal === "smoothed" ? " selected" : ""}>smoothed state</option>
        <option value="innovation"${trajSignal === "innovation" ? " selected" : ""}>innovation (obs − EMA)</option>
      </select>`;
  }

  let lastIdleMode = null;

  function currentIdleMode() {
    const hasRes = pickable();
    const hasCfg = hasConfiguredResidents();
    const hasRec = (MODEL.recentAgents || []).some((a) => a && a.id);
    return `${hasRes ? 1 : 0}:${hasCfg ? 1 : 0}:${hasRec ? 1 : 0}`;
  }

  function syncPickerOptionsInPlace() {
    const picker = document.getElementById("eisv-agent-pick");
    if (!picker || document.activeElement === picker) return;
    const nextHTML = agentPickerOptionsHTML();
    if (picker.innerHTML !== nextHTML) {
      picker.innerHTML = nextHTML;
      picker.value = selectedId || "";
    }
  }

  function renderTrajectory() {
    const mount = $("#eisv-trajectory");
    if (!mount) return;
    const controls = trajectoryControlsHTML();
    const headHTML = (sub) => `<div class="panel-head" style="margin-bottom:var(--space-3);flex-wrap:wrap;gap:var(--space-2)">
        <h2>${selectedName ? esc(selectedName) + " · trajectory" : "Agent trajectory"}</h2>
        <span class="spring"></span>${controls}<span class="fresh">${sub}</span>${trajSource ? sourceBadge(trajSource) : ""}</div>`;
    const note = (txt) => `<p style="color:var(--muted);font-size:var(--text-sm);margin:0">${txt}</p>`;
    const hasRecent = (MODEL.recentAgents || []).some((a) => a && a.id);
    const hasCfgRes = hasConfiguredResidents();
    lastIdleMode = selectedId ? null : currentIdleMode();
    let inner;
    if (!selectedId) inner = pickable()
      ? headHTML("click a row above") + note("Select a row in Fleet readings" + (hasRecent ? " or pick a recently active agent" : "") + " to see that agent's own EISV observation history.")
      : hasCfgRes
        ? headHTML("pick an agent") + note("Configured residents have no current Fleet readings row yet; pick an agent above to see its own EISV observation history.")
        : hasRecent
          ? headHTML("pick a recent agent") + note("No residents are configured; pick a recently active agent above to see its own EISV observation history.")
          : headHTML("no agent selected") + note("Fleet readings lists the residents this deployment configures, and there are none, so there is no row to pick here. The Risk tab's picker opens the check-in history of any recently active agent.");
    else if (trajLoading) inner = headHTML("loading…") + note("Loading trajectory…");
    else if (!trajPoints.length) inner = headHTML("no history") + note("No observation history available" + (trajSource === "snapshot" ? " offline." : "."));
    else {
      const innNotice = trajSignal === "innovation" && !hasBehavioralInnovation(trajPoints)
        ? `<p class="sub" id="eisv-innovation-empty">No recorded behavioral innovation (obs − prior smoothed) in this window — requires behavioral-primary observations carrying persisted innovation.</p>`
        : "";
      const samplingNote = trajMode === "recent"
        ? "These are consecutive recent observations, spaced by observation order."
        : "These are sampled observations, spaced by observation order.";
      const caption = trajSignal === "innovation"
        ? "Pre-EMA behavioral innovation (raw observation minus prior smoothed state), centered on zero to expose un-lagged impulses. Shown only where behavioral state was primary; ODE startup and held/unread axes omit values."
        : `Each estimate is shown only where it supplied the reported values. Lines stop at recorded estimator, input-source, or instrument-version changes; unrecorded provenance is shown as points. ODE control feedback has its own source. ${samplingNote}`;
      inner = headHTML(trajPoints.length + " state observations · " + esc(trajectorySources())) +
        `<p class="sub">${caption}</p>${innNotice}
         <div style="height:250px"><canvas id="eisv-traj-upper"></canvas></div>
         <div style="height:170px;margin-top:var(--space-3)"><canvas id="eisv-traj-lower"></canvas></div>
         ${inflectionTapeHTML()}
         ${trajectoryContextHTML()}`;
    }
    if (selectedId && !trajLoading) inner += `<div style="margin-top:var(--space-4)"><button id="eisv-inspect-latest" class="theme-toggle" aria-expanded="false" aria-controls="eisv-observation-inspector">Inspect latest observation</button><div id="eisv-observation-inspector" style="margin-top:var(--space-3)"></div></div>`;
    mount.innerHTML = `<div class="panel" style="margin-bottom:var(--space-5)">${inner}</div>`;
    renderInspector();
    if (selectedId && !trajLoading && trajPoints.length) buildTrajectory();
  }

  function applySelectionHighlight() {
    document.querySelectorAll("#eisv-heatmap [data-traj-id]").forEach((el) => {
      el.style.outline = el.getAttribute("data-traj-id") === selectedId ? "1.5px solid var(--accent)" : "none";
      el.style.outlineOffset = "-1px";
    });
  }

  async function selectAgent(id, name) {
    const version = ++selectionVersion;
    selectedId = id; selectedName = name; trajLoading = true; trajPoints = [];
    trajSource = null; trajContext = null; inspector = null;
    if (trajUpper) { trajUpper.destroy(); trajUpper = null; }
    if (trajLower) { trajLower.destroy(); trajLower = null; }
    renderTrajectory(); applySelectionHighlight();
    // Compact provenance is present on every point. Full derivation histories
    // remain an explicit API opt-in and are unnecessary for these charts.
    const r = await DATA.agentHistory(id, { mode: trajMode, limit: 120 });
    if (selectionVersion !== version) return; // a newer selection won — drop this result
    trajLoading = false;
    // withFallback wraps the result as { source, data: { points, ... } }.
    trajPoints = (r && r.data && r.data.points) || [];
    trajSource = r && r.source;
    trajContext = r && r.data && r.data.trajectoryContext;
    renderTrajectory();
  }

  // Delegated click on the stable mount, bound once. Closest [data-traj-id]
  // survives the heatmap's periodic in-place re-render.
  function bindHeatmapClicks() {
    if (clickBound) return;
    const mount = document.getElementById("eisv-mount");
    if (!mount) return;
    mount.addEventListener("click", (e) => {
      if (e.target.closest("#eisv-inspect-latest")) { inspectLatest(); return; }
      const row = e.target.closest("[data-traj-id]");
      if (!row || !mount.contains(row)) return;
      const id = row.getAttribute("data-traj-id");
      if (id) selectAgent(id, row.getAttribute("data-traj-name") || id);
    });
    clickBound = true;
  }

  function recomputeSeries() {
    if (RAW.length) {
      MODEL.series = DATA.bucketEisv(RAW, SOURCE_FILTER);
      MODEL.sourceLanes = DATA.summarizeEisvSources(RAW);
    }
  }

  function assignY(chart, nextY) {
    const y = chart && chart.options && chart.options.scales && chart.options.scales.y;
    if (!y || !nextY) return;
    y.min = nextY.min;
    y.max = nextY.max;
    if (nextY.ticks) {
      if (y.ticks) Object.assign(y.ticks, nextY.ticks);
      else y.ticks = Object.assign({}, nextY.ticks);
    }
  }

  function applyScaleInPlace() {
    if (upper && lower) {
      assignY(upper, fleetUpperY(MODEL.series));
      assignY(lower, fleetLowerY(MODEL.series));
      upper.update(); lower.update();
    }
    if (trajUpper && trajLower && trajPoints.length) {
      const isInn = trajSignal === "innovation";
      const upperY = isInn
        ? yBoundsFor(datasetValues(trajUpper.data.datasets), -1, 1, { forceFit: true, includeZero: true, minSpan: MIN_INNOVATION_FIT_SPAN, domainMin: -1, domainMax: 1 })
        : yBoundsFor(datasetValues(trajUpper.data.datasets), 0, 1);
      const lowerY = isInn
        ? yBoundsFor(datasetValues(trajLower.data.datasets), -1, 1, { forceFit: true, includeZero: true, minSpan: MIN_INNOVATION_FIT_SPAN, domainMin: -2, domainMax: 2 })
        : yBoundsFor(datasetValues(trajLower.data.datasets), -1, 1, { includeZero: true });
      assignY(trajUpper, upperY);
      assignY(trajLower, lowerY);
      trajUpper.update(); trajLower.update();
    }
  }

  function bindSourceControl() {
    if (controlsBound) return;
    const mount = document.getElementById("eisv-mount");
    if (!mount) return;
    mount.addEventListener("change", (event) => {
      const t = event.target;
      if (!t) return;
      if (t.id === "eisv-source-filter") {
        SOURCE_FILTER = t.value || "all";
        recomputeSeries();
        updateInPlace();
      } else if (t.id === "eisv-scale-mode") {
        SCALE_MODE = t.value === "fit" ? "fit" : "full";
        applyScaleInPlace();
      } else if (t.id === "eisv-agent-pick") {
        const id = t.value;
        if (!id) {
          ++selectionVersion;
          selectedId = null; selectedName = null;
          trajLoading = false; trajPoints = []; trajSource = null; trajContext = null; inspector = null;
          if (trajUpper) { trajUpper.destroy(); trajUpper = null; }
          if (trajLower) { trajLower.destroy(); trajLower = null; }
          renderTrajectory(); applySelectionHighlight();
        } else {
          const opt = t.options[t.selectedIndex];
          selectAgent(id, (opt && opt.getAttribute("data-agent-name")) || id);
        }
      } else if (t.id === "eisv-traj-signal") {
        trajSignal = t.value === "innovation" ? "innovation" : "smoothed";
        renderTrajectory();
      } else if (t.id === "eisv-traj-mode") {
        trajMode = t.value === "recent" ? "recent" : "all";
        if (selectedId) selectAgent(selectedId, selectedName);
      }
    });
    controlsBound = true;
  }

  function render() {
    $("#eisv-mount").innerHTML =
      `<div style="display:flex;align-items:center;gap:var(--space-3);margin-bottom:var(--space-4);flex-wrap:wrap">
         <span id="eisv-window-label" class="eyebrow" style="margin:0">Fleet trajectory · ${SOURCE_FILTER === "all" ? "all sources (mixed)" : esc(SOURCE_FILTER)} · last ${MODEL.series.length} min</span>
         <span class="spring"></span><label style="font-size:var(--text-sm);color:var(--muted)">scale
           <select id="eisv-scale-mode" style="margin-left:6px">
             <option value="full"${SCALE_MODE === "full" ? " selected" : ""}>full range</option>
             <option value="fit"${SCALE_MODE === "fit" ? " selected" : ""}>fit range</option>
           </select></label><label style="font-size:var(--text-sm);color:var(--muted)">source
           <select id="eisv-source-filter" style="margin-left:6px">${sourceOptions(MODEL.sourceLanes)}</select></label>
         <span class="src-badge ${MODEL.source}">${MODEL.source}</span></div>
       <p class="sub">Read each trajectory with its measurement source. With behavioral-sensor inputs, E blends observations and prior decisions, I includes calibration and consistency, and S includes drift and activity. Behavioral V separately smooths the raw E−I gap. Physical inputs and ODE readings have their own mappings. <a href="https://github.com/cirwel/unitares/blob/master/docs/EISV_COMPUTATION.md" target="_blank" rel="noopener noreferrer">Signal definitions and provenance</a>.</p>
       <div id="eisv-source-lanes">${sourceLanesHTML(MODEL.sourceLanes)}</div>
       <div id="eisv-heatmap">${heatmapHTML(MODEL.residents)}</div>
       <div id="eisv-trajectory"></div>
       <div class="panel" style="margin-bottom:var(--space-5)">
         <div class="panel-head" style="margin-bottom:var(--space-3)"><h2>Energy · Integrity · Coherence</h2></div>
         <div style="height:240px"><canvas id="eisv-upper"></canvas></div>
       </div>
       <div class="panel">
         <div class="panel-head" style="margin-bottom:var(--space-3)"><h2>Entropy · Valence</h2></div>
         <div style="height:200px"><canvas id="eisv-lower"></canvas></div>
       </div>`;
    bindHeatmapClicks();
    bindSourceControl();
    const sourceSelect = $("#eisv-source-filter");
    if (sourceSelect) sourceSelect.value = SOURCE_FILTER;
    renderTrajectory();
    applySelectionHighlight();
    if (window.Chart) build();
    else $("#eisv-mount").insertAdjacentHTML("beforeend", `<p class="empty">Chart.js not loaded.</p>`);
  }

  // Update the existing charts' data in place (smooth, no rebuild flicker).
  function updateInPlace() {
    const s = MODEL.series, labels = s.map((p) => p.t);
    upper.data.labels = labels;
    upper.data.datasets[0].data = s.map((p) => p.E);
    upper.data.datasets[1].data = s.map((p) => p.I);
    upper.data.datasets[2].data = s.map((p) => p.C);
    lower.data.labels = labels;
    lower.data.datasets[0].data = s.map((p) => p.S);
    lower.data.datasets[1].data = s.map((p) => p.V);
    assignY(upper, fleetUpperY(s));
    assignY(lower, fleetLowerY(s));
    upper.update(); lower.update();
    const lanes = document.getElementById("eisv-source-lanes");
    if (lanes) lanes.innerHTML = sourceLanesHTML(MODEL.sourceLanes);
    const selector = document.getElementById("eisv-source-filter");
    if (selector) {
      selector.innerHTML = sourceOptions(MODEL.sourceLanes);
      selector.value = SOURCE_FILTER;
    }
    const scaleSelect = document.getElementById("eisv-scale-mode");
    if (scaleSelect) scaleSelect.value = SCALE_MODE;
    const windowLabel = document.getElementById("eisv-window-label");
    if (windowLabel) windowLabel.textContent = `Fleet trajectory · ${SOURCE_FILTER === "all" ? "all sources (mixed)" : SOURCE_FILTER} · last ${MODEL.series.length} min`;
    // Swap the heatmap in place too — its own container, so the canvases above
    // are untouched.
    const hm = document.getElementById("eisv-heatmap");
    if (hm) { hm.innerHTML = heatmapHTML(MODEL.residents); applySelectionHighlight(); }
    // Keep any mounted agent picker options fresh without tearing down an open
    // trajectory chart, inspector DOM node, or a focused idle picker.
    if (!selectedId) {
      const idlePicker = document.getElementById("eisv-agent-pick");
      if (lastIdleMode !== currentIdleMode() && (!idlePicker || document.activeElement !== idlePicker)) {
        renderTrajectory();
      } else {
        syncPickerOptionsInPlace();
      }
    } else {
      syncPickerOptionsInPlace();
    }
    const badge = document.querySelector("#eisv-mount .src-badge");
    if (badge) { badge.className = "src-badge " + MODEL.source; badge.textContent = MODEL.source; }
    if (inspector && !inspector.loading) renderInspector();
  }

  async function load() {
    // Fleet trajectory (DATA.eisv), per-resident snapshot (DATA.residents), and
    // optional recent-agents feed (DATA.recentAgents) in one batch. A missing or
    // offline recentAgents feed never degrades MODEL.source.
    const recentCall = typeof DATA.recentAgents === "function"
      ? DATA.recentAgents().catch(() => null)
      : Promise.resolve(null);
    const [r, res, recent] = await Promise.all([DATA.eisv(), DATA.residents(), recentCall]);
    RAW = (r.data.raw || []).slice(-RAW_MAX);
    const sourceLanes = RAW.length ? DATA.summarizeEisvSources(RAW) : (r.data.sourceLanes || []);
    if (SOURCE_FILTER !== "all" && !sourceLanes.some((lane) => lane.source === SOURCE_FILTER)) SOURCE_FILTER = "all";
    MODEL = {
      series: RAW.length ? DATA.bucketEisv(RAW, SOURCE_FILTER) : (r.data.series || []),
      coherenceEq: r.data.coherenceEq || 0.5, sourceLanes,
      source: r.source, residents: (res && res.data) || [],
      recentAgents: (recent && recent.data && recent.data.agents) || [],
    };
    // Refresh in place if the charts are already mounted; full render on first load.
    if (upper && lower && document.getElementById("eisv-upper") && window.Chart) updateInPlace();
    else render();
  }

  // Apply one pushed eisv_update directly — no refetch. Returns true if it
  // handled the event (the caller then skips the doorbell refetch). Only acts
  // once the charts are mounted; first paint still goes through load().
  function applyEvent(msg) {
    if (!msg || msg.type !== "eisv_update" || !msg.eisv || !msg.timestamp) return false;
    if (!upper || !lower || !window.Chart) return false;
    RAW.push(msg);
    if (RAW.length > RAW_MAX) RAW = RAW.slice(-RAW_MAX);
    if (msg.agent_id) {
      const list = Array.isArray(MODEL.recentAgents) ? MODEL.recentAgents.slice() : [];
      const idx = list.findIndex((a) => a && a.id === msg.agent_id);
      const prev = idx >= 0 ? list.splice(idx, 1)[0] : null;
      list.unshift({
        id: msg.agent_id,
        name: msg.agent_name || (prev && prev.name) || msg.agent_id.slice(0, 8),
        ts: msg.timestamp,
        checkins: ((prev && prev.checkins) || 0) + 1,
      });
      MODEL.recentAgents = list.slice(0, 100);
    }
    recomputeSeries();
    MODEL.source = "live"; // a live push by definition
    updateInPlace();
    return true;
  }
  // re-theme without refetch (called on theme toggle) — full rebuild reads new tokens
  function retheme() {
    if (MODEL.series.length && window.Chart) build();
    if (selectedId && trajPoints.length && window.Chart) buildTrajectory();
  }

  window.EISV = { load, retheme, applyEvent };
})();
