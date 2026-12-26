import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const dataSource = readFileSync(
  new URL("../redesign/data.js", import.meta.url),
  "utf8",
);
const eisvSource = readFileSync(
  new URL("../redesign/sections/eisv.js", import.meta.url),
  "utf8",
);

function events() {
  return [
    {
      type: "eisv_update",
      timestamp: "2026-08-09T18:01:00Z",
      eisv: { E: 0.2, I: 0.8, S: 0.1, V: -0.3 },
      coherence: 0.5,
      risk: 0.1,
      eisv_telemetry: {
        measurement_source: "physical",
        primary_source: "behavioral",
        behavioral_confidence: 0.9,
        missing_inputs: [],
        enforcement_requested: false,
        enforcement_applied: false,
      },
    },
    {
      type: "eisv_update",
      timestamp: "2026-08-09T18:01:30Z",
      eisv: { E: 0.8, I: 0.6, S: 0.4, V: 0.2 },
      coherence: 0.45,
      risk: 0.2,
      eisv_telemetry: {
        measurement_source: "behavioral_sensor",
        primary_source: "behavioral",
        behavioral_confidence: 0.7,
        missing_inputs: ["outcome_history"],
        enforcement_requested: true,
        enforcement_applied: false,
      },
    },
  ];
}

function observation(primarySource = "behavioral") {
  return {
    t: "2026-09-13T12:00:00Z", E: 0.5, I: 0.7, S: 0.2, V: -0.1,
    telemetry: { primary_source: primarySource, measurement_source: primarySource },
    telemetry_envelope: {
      observed_at: "2026-09-13T12:00:00Z",
      measurement: {
        primary: { source: primarySource, values: { E: 0.5, I: 0.7, S: 0.2, V: -0.1 } },
        behavioral: {
          observation_source: "behavioral_sensor", raw_observation: { E: 0, I: 0.8, S: 0.1 },
          smoothed: { E: 0.3, I: 0.7, S: 0.2, V: -0.1 },
          updates: 2, warmup: { phase: "bootstrapping" }, v_formula_version: 2,
        },
      },
      derivation: {
        missing_inputs: [],
        inputs: { features: { tool_error_rate: 0, calibration_error: null } },
        calibration_signal: {
          schema: "eisv.calibration-signal.v1", policy_applied: false,
          deployed: { scope: "fleet", calibration_error: 0.2, sample_count: 30,
            eligible_sample_count: 25, eligible_bin_count: 3,
            freshness_status: "unknown" },
          agent_candidate: { scope: "agent", evidence_status: "available",
            calibration_error: 0.1, sample_count: 6, eligible_sample_count: 6,
            eligible_bin_count: 1, freshness_status: "recent", age_days: 1,
            sample_window: "lifetime", freshness_rule: "per_bin_recent_activity",
            freshness_note: "Recent activity does not imply all supporting samples are recent." },
        },
        components: {
          schema: "behavioral.components.v1", policy_applied: false,
          dimensions: {
            E: { value: 0.3, base_value: 0.2,
              components: [
                { name: "tool outcomes", source: "tool_usage", value: 0, weight: 0.15, weighted_contribution: 0, observed: true },
                { name: "unavailable calibration", source: "calibration", value: null, weight: 0.3, weighted_contribution: null, observed: false, default_reason: "No calibration sample" },
              ],
              adjustments: [{ name: "continuity", source: "reported_structure", input_value: 0.7, input_weight: 0.2, retained_weight: 0.8, output_value: 0.3, observed: true }],
            },
          },
        },
      },
    },
  };
}

async function section(historyResult, raw = events()) {
  const dom = new JSDOM('<div id="eisv-mount"></div>', {
    runScripts: "outside-only", url: "https://governance.test/#eisv",
  });
  dom.window.Date.now = () => Date.parse("2026-09-13T12:05:00Z");
  dom.window.eval(dataSource);
  dom.window.DATA.eisv = async () => ({ source: "live", data: { raw, series: [], sourceLanes: [], coherenceEq: 0.5 } });
  dom.window.DATA.residents = async () => ({ source: "live", data: [
    { id: "agent-1", name: "Agent 1", eisv: { E: 0.5, I: 0.7, S: 0.2, V: -0.1 } },
    { id: "agent-2", name: "Agent 2", eisv: { E: 0.4, I: 0.6, S: 0.1, V: -0.1 } },
  ] });
  const calls = [], charts = [];
  dom.window.DATA.agentHistory = async (id, options) => {
    calls.push({ id, options });
    return typeof historyResult === "function" ? historyResult(id, options) : historyResult;
  };
  dom.window.Chart = class FakeChart {
    constructor(canvas, config) { this.canvas = canvas; this.data = config.data; this.options = config.options; this.plugins = config.plugins || []; charts.push(this); }
    destroy() { this.destroyed = true; }
    update() {}
  };
  dom.window.eval(eisvSource);
  await dom.window.EISV.load();
  return { dom, calls, charts };
}

async function click(dom, selector) {
  dom.window.document.querySelector(selector).click();
  await new Promise((resolve) => dom.window.setTimeout(resolve, 0));
}

describe("EISV telemetry source separation", () => {
  it("does not draw the startup source change as a behavioral V drop", async () => {
    // Representative values from the diagnosed third-update mechanism. No
    // agent identity or report text is retained in this synthetic history.
    const points = [
      ["ode_fallback", "ode_fallback", -0.003, 1],
      ["ode_fallback", "ode_fallback", -0.020, 1],
      ["behavioral", "continuity_fallback", -0.153137, 2],
      ["behavioral", "behavioral_sensor", -0.10, 3],
      ["behavioral", "behavioral_sensor", 0, 3],
      ["behavioral", "continuity_fallback", -0.12, 4],
    ].map(([primary, source, V, segment], i) => ({
      t: `2026-11-04T12:0${i}:00Z`, E: 0.3, I: 0.5, S: 0.2, V, coherence: 0.49,
      telemetry: { primary_source: primary, measurement_source: source,
        behavioral_source: i < 3 || i === 5 ? "continuity_fallback" : "behavioral_sensor",
        coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback" },
      chart_segments: { eisv: segment, coherence: 1 },
    }));
    const { dom, charts } = await section({ source: "live", data: { points } });
    await click(dom, '[data-traj-id="agent-1"]');
    const lower = charts.find((c) => c.canvas.id === "eisv-traj-lower");
    const valence = lower.data.datasets.filter((d) => d.label.startsWith("Valence"));
    expect(valence.map((d) => d.data)).toEqual([
      [-0.003, -0.020, null, null, null, null],
      [null, null, -0.153137, null, null, -0.12],
      [null, null, null, -0.10, 0, null],
    ]);
    valence.forEach((d) => {
      expect(d.spanGaps).toBe(false);
      expect(d.fill).toBe(false);
      expect(d.tension).toBe(0);
      expect(d.pointRadius).toBeGreaterThan(0); // update 3 must not disappear
    });
    const upper = charts.find((c) => c.canvas.id === "eisv-traj-upper");
    const coherence = upper.data.datasets.filter((d) => d.label.startsWith("Coherence"));
    expect(coherence).toHaveLength(1);
    expect(coherence[0].label).toContain("ODE control feedback");
    expect(coherence[0].data).toEqual(points.map((p) => p.coherence));
    expect(lower.options.plugins.tooltip.callbacks.title([{ dataIndex: 2 }])).toBe(points[2].t);
    expect(lower.options.plugins.tooltip.callbacks.afterBody([{ dataIndex: 2 }]).join(" "))
      .toContain("Estimator: behavioral · consumed source: continuity_fallback");
    dom.window.EISV.retheme();
    expect(charts.at(-1).data.datasets.filter((d) => d.label.startsWith("Valence")).map((d) => d.data))
      .toEqual(valence.map((d) => d.data));
    expect(dom.window.document.getElementById("eisv-trajectory").textContent)
      .toContain("only where it supplied the reported values");
  });

  it("breaks same-source lines across hidden transitions and absent run provenance", async () => {
    const points = [1, 1, 3, undefined].map((segment, i) => ({
      ...observation(), V: i === 3 ? NaN : 0,
      telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor" },
      chart_segments: { eisv: segment },
    }));
    const { dom, charts } = await section({ source: "live", data: { points } });
    await click(dom, '[data-traj-id="agent-1"]');
    const v = charts.at(-1).data.datasets.find((d) => d.label.startsWith("Valence"));
    const color = (a, b) => v.segment.borderColor({ p0DataIndex: a, p1DataIndex: b });
    expect(v.data).toEqual([0, 0, 0, null]);
    expect(color(0, 1)).not.toBe("transparent");
    expect(color(1, 2)).toBe("transparent"); // B omitted between two A samples
    expect(color(2, 3)).toBe("transparent"); // old server cannot establish continuity
  });

  it("shows missing and legacy-inferred producers as isolated observations", async () => {
    const points = [
      { t: "2026-11-04T12:00:00Z", E: 0, V: null },
      { t: "2026-11-04T12:01:00Z", E: 0.5, V: -0.2,
        telemetry: { schema: "eisv.telemetry.summary.legacy", primary_source: "ode_fallback", measurement_source: "ode_fallback" } },
      { t: "2026-11-04T12:02:00Z", E: 0.4,
        telemetry: { primary_source: "behavioral", measurement_source: "unknown", coherence_source: "legacy_tanh_v" } },
      { t: "2026-11-04T12:03:00Z", E: 0.6,
        telemetry: { primary_source: "unknown", measurement_source: "behavioral_sensor", coherence_role: "unknown" } },
    ];
    const { dom, charts } = await section({ source: "live", data: { points } });
    await click(dom, '[data-traj-id="agent-1"]');
    charts.slice(-2).flatMap((c) => c.data.datasets).forEach((d) => {
      expect(d.showLine).toBe(false);
      expect(d.label).toContain("source unrecorded");
    });
    const upper = charts.at(-2), lower = charts.at(-1);
    expect(upper.data.datasets).toHaveLength(3); // one item per dimension
    expect(lower.data.datasets).toHaveLength(2);
    expect(upper.data.datasets[0].data).toEqual([0, 0.5, 0.4, 0.6]);
    expect(lower.data.datasets[1].data).toEqual([null, -0.2, null, null]);
    const tooltip = upper.options.plugins.tooltip.callbacks.afterBody;
    expect(tooltip([{ dataIndex: 1 }])[0]).toContain("(legacy inference)");
    expect(tooltip([{ dataIndex: 2 }])[0]).toContain("Estimator: behavioral · consumed source: unknown");
    expect(tooltip([{ dataIndex: 3 }])[0]).toContain("Estimator: unknown · consumed source: behavioral_sensor");
  });

  it("buckets a selected source without averaging another instrument into it", () => {
    const dom = new JSDOM("", { runScripts: "outside-only", url: "https://governance.test/#eisv" });
    dom.window.SNAPSHOT = {};
    dom.window.eval(dataSource);

    const physical = dom.window.DATA.bucketEisv(events(), "physical");
    const mixed = dom.window.DATA.bucketEisv(events(), "all");
    const lanes = dom.window.DATA.summarizeEisvSources(events());

    expect(physical).toHaveLength(1);
    expect(physical[0].E).toBe(0.2);
    expect(mixed[0].E).toBe(0.5);
    expect(lanes.map((lane) => lane.source)).toEqual(["behavioral_sensor", "physical"]);
    expect(lanes[0].missingObservations).toBe(1);
    expect(lanes[0].enforcementRequested).toBe(1);
    expect(lanes[0].enforcementApplied).toBe(0);
  });

  it("renders neutral measurement lanes and keeps the source selector live", async () => {
    const dom = new JSDOM('<div id="eisv-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#eisv",
    });
    dom.window.SNAPSHOT = {};
    dom.window.eval(dataSource);
    const raw = events();
    dom.window.DATA.eisv = async () => ({
      source: "live",
      data: {
        raw,
        series: dom.window.DATA.bucketEisv(raw),
        sourceLanes: dom.window.DATA.summarizeEisvSources(raw),
        coherenceEq: 0.5,
      },
    });
    dom.window.DATA.residents = async () => ({
      source: "live",
      data: [{
        id: "agent-1", name: "Agent 1",
        eisv: { E: 0.5, I: 0.7, S: 0.2, V: -0.1 }, coherence: 0.5,
      }],
    });
    dom.window.DATA.agentHistory = async () => ({ source: "live", data: { points: [] } });

    const charts = [];
    dom.window.Chart = class FakeChart {
      constructor(_canvas, config) {
        this.data = config.data;
        charts.push(this);
      }
      destroy() {}
      update() {}
    };

    dom.window.eval(eisvSource);
    await dom.window.EISV.load();

    const mount = dom.window.document.getElementById("eisv-mount");
    expect(mount.textContent).toContain("Measurement lanes");
    expect(mount.textContent).toContain("sources never averaged together here");
    expect(mount.textContent).toContain("Fleet readings");
    expect(mount.textContent).toContain("neutral display");
    expect(mount.textContent).not.toContain("green = healthy");

    const selector = dom.window.document.getElementById("eisv-source-filter");
    expect(Array.from(selector.options).map((option) => option.value)).toEqual([
      "all", "behavioral_sensor", "physical",
    ]);
    selector.value = "physical";
    selector.dispatchEvent(new dom.window.Event("change", { bubbles: true }));

    expect(dom.window.document.getElementById("eisv-window-label").textContent).toContain("physical");
    expect(charts[0].data.datasets[0].data).toEqual([0.2]);
  });

  it("distinguishes unknown input coverage from a recorded empty list and shows the newest time", async () => {
    const raw = [
      { ...events()[0], timestamp: "2026-09-13T12:04:00Z", eisv_telemetry: {} },
      { ...events()[0], timestamp: "2026-09-13T12:00:00Z", eisv_telemetry: {} },
      { ...events()[1], timestamp: "2026-09-13T12:03:00Z", eisv_telemetry: { measurement_source: "behavioral_sensor", missing_inputs: [] } },
    ];
    const { dom } = await section({ source: "live", data: { points: [] } }, raw);
    const lanes = dom.window.DATA.summarizeEisvSources(raw);
    const unknown = lanes.find((lane) => lane.source === "unknown");
    expect(unknown.unknownProvenance).toBe(2);
    expect(unknown.latest).toBe("2026-09-13T12:04:00Z");
    const text = dom.window.document.getElementById("eisv-source-lanes").textContent;
    expect(text).toContain("2 observation(s): input coverage unrecorded");
    expect(text).toContain("No missing inputs reported");
    expect(text).toContain("1m ago");
  });

  it("requests only the latest envelope through the data seam and preserves live empty data", async () => {
    const dom = new JSDOM("", { runScripts: "outside-only", url: "https://governance.test/#eisv" });
    const paths = [];
    dom.window.SNAPSHOT = { agentHistory: { "agent-1": [observation()] }, eisv: { raw: events() } };
    dom.window.fetch = async (path) => {
      paths.push(path);
      return { ok: true, status: 200, json: async () => path.includes("/history") ? {
        points: [], total: 0, telemetry_mode: "latest",
        trajectory_context: { observations: 0, policy_applied: false },
      } : { events: [] } };
    };
    dom.window.eval(dataSource);
    const history = await dom.window.DATA.agentHistory("agent-1", { limit: 1, includeTelemetry: "latest" });
    expect(paths[0]).toBe("/v1/agents/agent-1/history?limit=1&include_telemetry=latest");
    expect(history.source).toBe("live");
    expect(history.data.points).toEqual([]);
    expect(history.data.telemetryMode).toBe("latest");
    expect(history.data.trajectoryContext).toEqual({ observations: 0, policy_applied: false });
    const fleet = await dom.window.DATA.eisv();
    expect(fleet.source).toBe("live");
    expect(fleet.data.raw).toEqual([]);
    dom.window.SNAPSHOT = undefined;
    dom.window.fetch = async () => { throw new Error("offline"); };
    expect((await dom.window.DATA.eisv()).data.series).toEqual([]);
  });

  it("inspects on demand with its own snapshot badge and preserves charts and selection on refresh", async () => {
    const { dom, calls, charts } = await section({ source: "snapshot", data: { points: [observation()] } });
    await click(dom, '[data-traj-id="agent-1"]');
    expect(calls).toHaveLength(1);
    expect(calls[0].options.includeTelemetry).toBeUndefined();
    expect(dom.window.document.querySelector("#eisv-trajectory .src-badge").textContent).toBe("snapshot");
    await click(dom, "#eisv-inspect-latest");
    expect(calls[1].options).toEqual({ mode: "recent", limit: 1, includeTelemetry: "latest" });
    const inspector = dom.window.document.getElementById("eisv-observation-inspector");
    expect(inspector.querySelector(".src-badge").textContent).toBe("snapshot");
    expect(inspector.textContent).toContain("5m ago");
    expect(inspector.textContent).toContain("Input timestamps are unrecorded");
    expect(inspector.textContent).toContain("tool outcomes");
    expect(inspector.textContent).toContain("No calibration sample");
    expect(inspector.textContent).toContain("lifetime");
    expect(inspector.textContent).toContain("per_bin_recent_activity");
    expect(inspector.textContent).toContain("Recent activity does not imply all supporting samples are recent.");
    expect(inspector.textContent).toContain("continuity (adjustment)");
    expect(inspector.textContent).toContain("Calibration evidence");
    expect(inspector.textContent).toContain("agent candidate is not applied to policy");
    expect(inspector.textContent).toContain("recent");
    const contribution = Array.from(inspector.querySelectorAll("tr")).find((row) => row.textContent.includes("tool outcomes"));
    expect(contribution.cells[2].textContent).toBe("0.00");
    expect(contribution.cells[4].textContent).toBe("0.00");
    const missing = Array.from(inspector.querySelectorAll("tr")).find((row) => row.textContent.includes("unavailable calibration"));
    expect(missing.cells[2].textContent).toBe("—");
    expect(charts).toHaveLength(4);
    const selector = dom.window.document.getElementById("eisv-source-filter");
    await dom.window.EISV.load();
    expect(calls).toHaveLength(2);
    expect(charts).toHaveLength(4);
    expect(charts.every((chart) => !chart.destroyed)).toBe(true);
    expect(dom.window.document.getElementById("eisv-source-filter")).toBe(selector);
    expect(dom.window.document.getElementById("eisv-observation-inspector")).toBe(inspector);
    expect(dom.window.document.querySelector('#eisv-heatmap [data-traj-id="agent-1"]').style.outline).toContain("1.5px");
  });

  it("marks held numbers with their age and shows four decimals", async () => {
    const { dom } = await section({ source: "live", data: { points: [observation()] } });
    dom.window.DATA.residents = async () => ({ source: "live", data: [
      { id: "agent-1", name: "Agent 1", eisv: { E: 0.84944, I: 0.67634, S: 0.19161, V: 0.00212 }, heldAxes: { I: 8563, V: null } },
    ] });
    await dom.window.EISV.load();
    const text = dom.window.document.getElementById("eisv-heatmap").textContent;
    expect(text).toContain("0.8494");
    expect(text).toContain("0.6763held 8563 check-ins");
    expect(text).toContain("0.0021never read");
    expect(text).not.toContain("0.1916held");
  });

  it("renders server-computed wall-clock trajectory context", async () => {
    const result = { source: "live", data: { points: [observation()], trajectoryContext: {
      observations: 8, points_returned: 5, elapsed_seconds: 72000,
      cadence: { median_seconds: 3600, max_seconds: 28800 },
      transitions: { measurement_source: 2, maturity_phase: 1 },
      slopes_per_hour: { E: 0.01, I: -0.02, S: 0, V: null },
    } } };
    const { dom } = await section(result);
    await click(dom, '[data-traj-id="agent-1"]');
    const text = dom.window.document.getElementById("eisv-trajectory").textContent;
    expect(text).toContain("8 observations over 20h; 5 plotted");
    expect(text).toContain("Median cadence 1h; max gap 8h");
    expect(text).toContain("Descriptive slopes/hour: E 0.01 · I -0.02 · S 0.00 · V —");
    expect(text).toContain("not outcomes");
  });

  it("keeps fallback primary values distinct from latent behavioral inputs", async () => {
    const point = observation("ode_fallback");
    delete point.telemetry_envelope.derivation.missing_inputs;
    point.telemetry_envelope.derivation.components.dimensions.E.components[0].name = '<img src="bad">';
    point.telemetry_envelope.derivation.components.dimensions.E.components[0].value = NaN;
    const { dom } = await section({ source: "live", data: { points: [point] } });
    await click(dom, '[data-traj-id="agent-1"]');
    await click(dom, "#eisv-inspect-latest");
    const inspector = dom.window.document.getElementById("eisv-observation-inspector");
    expect(inspector.textContent).toContain("ode_fallback");
    expect(inspector.textContent).toContain("latent behavioral observations below do not explain the primary values");
    expect(inspector.textContent).toContain("Input coverage unrecorded");
    expect(inspector.textContent).not.toContain("No missing inputs reported");
    expect(inspector.textContent).not.toContain("NaN");
    expect(inspector.querySelector("img")).toBeNull();
  });

  it("does not substitute an older rich envelope for the latest legacy observation", async () => {
    const latest = { t: "2026-09-13T12:04:00Z", E: 0.8 };
    const { dom } = await section({ source: "snapshot", data: { points: [observation(), latest] } });
    await click(dom, '[data-traj-id="agent-1"]');
    await click(dom, "#eisv-inspect-latest");
    const text = dom.window.document.getElementById("eisv-observation-inspector").textContent;
    expect(text).toContain("No derivation envelope is available for this latest state observation");
    expect(text).toContain("1m ago");
    expect(text).not.toContain("tool outcomes");
  });

  it("uses server order to resolve equal-time latest observations", async () => {
    const older = { t: "2026-09-13T12:00:00Z", E: 0.8 };
    const newest = observation();
    const { dom } = await section({ source: "live", data: { points: [older, newest] } });
    await click(dom, '[data-traj-id="agent-1"]');
    await click(dom, "#eisv-inspect-latest");
    expect(dom.window.document.getElementById("eisv-observation-inspector").textContent)
      .toContain("tool outcomes");
  });

  it("drops a late inspector response after selecting another agent", async () => {
    let resolveInspector;
    const { dom } = await section((_id, options) => options.includeTelemetry
      ? new Promise((resolve) => { resolveInspector = resolve; })
      : { source: "live", data: { points: [observation()] } });
    await click(dom, '[data-traj-id="agent-1"]');
    await click(dom, "#eisv-inspect-latest");
    await click(dom, '[data-traj-id="agent-2"]');
    resolveInspector({ source: "live", data: { points: [observation()] } });
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));
    expect(dom.window.document.getElementById("eisv-trajectory").textContent).toContain("Agent 2");
    expect(dom.window.document.getElementById("eisv-observation-inspector").textContent).toBe("");
  });

  it("auto-fits y-axis bounds with a noise-floor span guard in place", async () => {
    const jitter = [
      {
        type: "eisv_update",
        timestamp: "2026-12-24T12:01:00Z",
        eisv: { E: 0.7001, I: 0.7002, S: 0.2001, V: -0.82 },
        coherence: 0.7000,
        risk: 0.05,
        eisv_telemetry: { measurement_source: "behavioral_sensor", primary_source: "behavioral" },
      },
      {
        type: "eisv_update",
        timestamp: "2026-12-24T12:02:00Z",
        eisv: { E: 0.7004, I: 0.6999, S: 0.2003, V: 0.0001 },
        coherence: 0.7001,
        risk: 0.05,
        eisv_telemetry: { measurement_source: "behavioral_sensor", primary_source: "behavioral" },
      },
    ];
    const { dom, charts } = await section({ source: "live", data: { points: [] } }, jitter);
    const upper = charts[0], lower = charts[1];
    const origTickColor = upper.options.scales.y.ticks.color;
    const origTickFont = upper.options.scales.y.ticks.font;
    expect(upper.options.scales.y.min).toBe(0);
    expect(upper.options.scales.y.max).toBe(1);
    // V = -0.82 must not be clipped at -0.6 even in full mode.
    expect(lower.options.scales.y.min).toBeLessThanOrEqual(-0.82);

    const scale = dom.window.document.getElementById("eisv-scale-mode");
    scale.value = "fit";
    scale.dispatchEvent(new dom.window.Event("change", { bubbles: true }));

    // Chart is updated in place (never destroyed), preserves tick theme (color/font),
    // and enforces >= 0.08 span on sub-0.001 jitter.
    expect(upper.destroyed).toBeUndefined();
    expect(upper.options.scales.y.ticks.color).toBe(origTickColor);
    expect(upper.options.scales.y.ticks.font).toEqual(origTickFont);
    expect(upper.options.scales.y.max - upper.options.scales.y.min).toBeGreaterThanOrEqual(0.08);
    expect(upper.options.scales.y.min).toBeGreaterThan(0.5);
    expect(upper.options.scales.y.max).toBeLessThan(0.9);
    expect(upper.options.scales.y.ticks.callback(0.71234)).toBe("0.712");
    // Lower chart in fit mode also keeps V = -0.82 inside bounds without clipping at -0.6.
    expect(lower.options.scales.y.min).toBeLessThanOrEqual(-0.82);

    // Out-of-range reference line (coherenceEq=0.5 < y.min) does not draw outside the plot.
    let stroked = 0;
    const refPlugin = upper.plugins[0];
    refPlugin.afterDraw({
      ctx: { save() {}, beginPath() {}, setLineDash() {}, moveTo() {}, lineTo() {}, stroke() { stroked += 1; }, restore() {} },
      chartArea: { left: 0, right: 100, top: 10, bottom: 200 },
      scales: { y: { min: upper.options.scales.y.min, max: upper.options.scales.y.max, getPixelForValue: () => 260 } },
    });
    expect(stroked).toBe(0);
  });

  it("plots pre-EMA behavioral innovation only on behavioral-primary points and opens non-resident agents", async () => {
    const dom = new JSDOM('<div id="eisv-mount"></div>', {
      runScripts: "outside-only", url: "https://governance.test/#eisv",
    });
    dom.window.Date.now = () => Date.parse("2026-12-24T12:10:00Z");
    dom.window.eval(dataSource);
    dom.window.DATA.eisv = async () => ({ source: "live", data: { raw: events(), series: [], sourceLanes: [], coherenceEq: 0.5 } });
    dom.window.DATA.residents = async () => ({ source: "live", data: [] });
    dom.window.DATA.recentAgents = async () => ({
      source: "live",
      data: { agents: [{ id: "ephemeral-1", name: "Codex Session", checkins: 14 }], coverageStart: null },
    });
    const historyCalls = [], charts = [];
    const pts = [
      // Update 5 under HU1: primary_source is still ode_fallback even though latent behavioral innovation exists!
      {
        t: "2026-12-24T12:01:00Z", E: 0.70, I: 0.80, S: 0.20, V: -0.01, coherence: 0.50,
        telemetry: {
          primary_source: "ode_fallback", measurement_source: "ode_fallback",
          behavioral_source: "behavioral_sensor",
          behavioral_innovation: { E: -0.12, I: null, S: 0.09, V: null },
        },
        chart_segments: { eisv: 1, coherence: 1 },
      },
      {
        t: "2026-12-24T12:02:00Z", E: 0.66, I: 0.50, S: 0.25, V: 0.00, coherence: 0.49,
        telemetry: {
          primary_source: "behavioral", measurement_source: "behavioral_sensor",
          behavioral_source: "behavioral_sensor",
          behavioral_innovation: { E: -0.068, I: null, S: 0.074, V: null },
        },
        chart_segments: { eisv: 2, coherence: 1 },
      },
      {
        t: "2026-12-24T12:03:00Z", E: 0.64, I: 0.50, S: 0.27, V: 0.00, coherence: 0.49,
        telemetry: {
          primary_source: "behavioral", measurement_source: "behavioral_sensor",
          behavioral_source: "behavioral_sensor",
          behavioral_innovation: { E: -0.022, I: null, S: 0.019, V: -1.25 },
        },
        chart_segments: { eisv: 2, coherence: 1 },
        telemetry_envelope: {
          observed_at: "2026-12-24T12:03:00Z",
          measurement: {
            primary: { source: "behavioral", values: { E: 0.64, I: 0.50, S: 0.27, V: 0.00 } },
            behavioral: {
              observation_source: "behavioral_sensor",
              raw_observation: { E: 0.618, I: null, S: 0.289 },
              smoothed: { E: 0.64, I: 0.50, S: 0.27, V: 0.00 },
              innovation: { E: -0.022, I: null, S: 0.019, V: -1.25 },
              updates: 6, warmup: { phase: "bootstrapping" }, v_formula_version: 2,
            },
          },
          derivation: { missing_inputs: [] },
        },
      },
    ];
    dom.window.DATA.agentHistory = async (id, options) => {
      historyCalls.push({ id, options });
      return { source: "live", data: { points: options.includeTelemetry ? [pts[2]] : pts } };
    };
    dom.window.Chart = class FakeChart {
      constructor(canvas, config) { this.canvas = canvas; this.data = config.data; this.options = config.options; charts.push(this); }
      destroy() { this.destroyed = true; }
      update() {}
    };
    dom.window.eval(eisvSource);
    await dom.window.EISV.load();

    // Residentless deployment with recentAgents gets an agent picker instead of dead-ending.
    const picker = dom.window.document.getElementById("eisv-agent-pick");
    expect(picker).not.toBeNull();
    picker.value = "ephemeral-1";
    picker.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));
    expect(historyCalls[0]).toEqual({ id: "ephemeral-1", options: { mode: "all", limit: 120 } });

    // Switch signal to pre-EMA innovation: point 0 (ode_fallback) MUST stay null, points 1-2 plot behavioral innovation.
    const sig = dom.window.document.getElementById("eisv-traj-signal");
    sig.value = "innovation";
    sig.dispatchEvent(new dom.window.Event("change", { bubbles: true }));

    const trajUpper = charts.filter((c) => c.canvas.id === "eisv-traj-upper").at(-1);
    const deltaE = trajUpper.data.datasets.find((d) => d.label.startsWith("ΔE"));
    expect(deltaE.data).toEqual([null, -0.068, -0.022]);
    const deltaI = trajUpper.data.datasets.find((d) => d.label.startsWith("ΔI"));
    expect(deltaI.data).toEqual([null, null, null]);
    expect(trajUpper.options.scales.y.min).toBeLessThan(0);
    expect(trajUpper.options.scales.y.max).toBeGreaterThanOrEqual(0);

    const trajLower = charts.filter((c) => c.canvas.id === "eisv-traj-lower").at(-1);
    // |ΔV| > 1.0 (e.g. -1.25) is never clipped at -1.0.
    expect(trajLower.options.scales.y.min).toBeLessThanOrEqual(-1.25);

    // Live WebSocket pushes add new ephemeral agents to the picker in place.
    const handled = dom.window.EISV.applyEvent({
      type: "eisv_update",
      agent_id: "ephemeral-2",
      agent_name: "Live Push Agent",
      timestamp: "2026-12-24T12:04:00Z",
      eisv: { E: 0.71, I: 0.65, S: 0.22, V: 0.06 },
      coherence: 0.50,
    });
    expect(handled).toBe(true);
    expect(dom.window.document.getElementById("eisv-agent-pick").textContent).toContain("Live Push Agent");

    // Switching window mode to recent requests consecutive recent rows and updates smoothed caption.
    const liveSig = dom.window.document.getElementById("eisv-traj-signal");
    liveSig.value = "smoothed";
    liveSig.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    const mode = dom.window.document.getElementById("eisv-traj-mode");
    mode.value = "recent";
    mode.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));
    expect(historyCalls.at(-1)).toEqual({ id: "ephemeral-1", options: { mode: "recent", limit: 120 } });
    expect(dom.window.document.getElementById("eisv-trajectory").textContent).toContain("consecutive recent observations");

    // Inspector exposes the behavioral innovation column cleanly.
    await click(dom, "#eisv-inspect-latest");
    const inspectorText = dom.window.document.getElementById("eisv-observation-inspector").textContent;
    expect(inspectorText).toContain("behavioral innovation (obs − prior)");
    expect(inspectorText).toContain("-0.0220");

    // Clearing the picker resets the source badge and preserves idle picker element identity across focused live events.
    const activePicker = dom.window.document.getElementById("eisv-agent-pick");
    activePicker.value = "";
    activePicker.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    expect(dom.window.document.querySelector("#eisv-trajectory .src-badge")).toBeNull();
    const idlePicker = dom.window.document.getElementById("eisv-agent-pick");
    idlePicker.focus();
    dom.window.EISV.applyEvent({
      type: "eisv_update",
      agent_id: "ephemeral-3",
      agent_name: "Focused Push Agent",
      timestamp: "2026-12-24T12:05:00Z",
      eisv: { E: 0.72, I: 0.65, S: 0.21, V: 0.07 },
      coherence: 0.50,
    });
    expect(dom.window.document.getElementById("eisv-agent-pick")).toBe(idlePicker);
  });

  it("excludes unscored behavioral placeholders, labels ODE priors, plots sparse stated confidence, and renders the inflection tape", async () => {
    const rawEvents = [
      {
        type: "eisv_update",
        timestamp: "2026-12-25T06:01:00Z",
        eisv: { E: 0.78, I: 0.50, S: 0.16, V: 0.00 },
        coherence: 0.51,
        risk: 0.10,
        axis_readings: {
          shown_from: "behavioral",
          axes: {
            E: { status: "read", checkins_since_read: 0 },
            I: { status: "never_read", checkins_since_read: null },
            S: { status: "read", checkins_since_read: 0 },
            V: { status: "never_read", checkins_since_read: null },
          },
        },
        eisv_telemetry: {
          measurement_source: "behavioral_sensor",
          primary_source: "behavioral",
          behavioral_confidence: 0.6,
          missing_inputs: [],
        },
      },
    ];
    const points = [
      {
        t: "2026-12-25T06:00:00Z", E: 0.72, I: 0.81, S: 0.19, V: -0.02, coherence: 0.50,
        telemetry: { primary_source: "ode_fallback", measurement_source: "ode_fallback", behavioral_source: "behavioral_sensor", coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback" },
        axis_readings: { shown_from: "ode_fallback", axes: { E: { status: "prior" }, I: { status: "prior" }, S: { status: "prior" }, V: { status: "prior" } } },
        stated_confidence: { value: 0.82, source: "stated", reference: null, deviation: null, statements: 1 },
        inflection: { causes: ["ode_prior"] },
        chart_segments: { eisv: 1, coherence: 1 },
      },
      {
        t: "2026-12-25T06:05:00Z", E: 0.74, I: 0.50, S: 0.18, V: 0.00, coherence: 0.50,
        telemetry: {
          primary_source: "behavioral", measurement_source: "behavioral_sensor", behavioral_source: "behavioral_sensor",
          coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback",
          behavioral_raw_observation: { E: 0.76, I: null, S: 0.17 },
          behavioral_innovation: { E: 0.045, I: null, S: -0.01, V: null },
        },
        axis_readings: {
          shown_from: "behavioral",
          axes: { E: { status: "read", checkins_since_read: 0 }, I: { status: "never_read", checkins_since_read: null }, S: { status: "read", checkins_since_read: 0 }, V: { status: "never_read", checkins_since_read: null } },
        },
        stated_confidence: { value: null, source: "not_stated", reference: null, statements: 1 },
        inflection: { causes: ["source_switch", "new_observation"], source_change: { from: "ode_fallback/ode_fallback", to: "behavioral/behavioral_sensor" }, unscored_axes: ["I", "V"] },
        chart_segments: { eisv: 2, coherence: 1 },
      },
      {
        t: "2026-12-25T06:10:00Z", E: 0.77, I: 0.50, S: 0.17, V: 0.00, coherence: 0.50,
        telemetry: {
          primary_source: "behavioral", measurement_source: "behavioral_sensor", behavioral_source: "behavioral_sensor",
          coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback",
          behavioral_raw_observation: { E: 0.80, I: null, S: 0.16 },
          behavioral_innovation: { E: 0.028, I: null, S: -0.01, V: null },
        },
        axis_readings: {
          shown_from: "behavioral",
          axes: { E: { status: "read", checkins_since_read: 0 }, I: { status: "never_read", checkins_since_read: null }, S: { status: "read", checkins_since_read: 0 }, V: { status: "never_read", checkins_since_read: null } },
        },
        stated_confidence: { value: 0.62, source: "stated", reference: 0.82, deviation: -0.20, statements: 4 },
        inflection: { causes: ["composition_shift", "new_observation"], dropped_terms: { E: ["outcome_success"] }, unscored_axes: ["I", "V"] },
        chart_segments: { eisv: 2, coherence: 1 },
      },
    ];

    const { dom, charts } = await section({ source: "live", data: { points } }, rawEvents);
    // Lane summaries and buckets omit never_read I=0.50 and V=0.00 placeholders.
    const lanes = dom.window.DATA.summarizeEisvSources(rawEvents);
    expect(lanes[0].E).toBeCloseTo(0.78);
    expect(lanes[0].I).toBeNull();
    expect(lanes[0].V).toBeNull();
    const buckets = dom.window.DATA.bucketEisv(rawEvents, "behavioral_sensor");
    expect(buckets[0].I).toBeNull();
    expect(buckets[0].V).toBeNull();

    // Resident heatmap labels ODE fallback priors explicitly.
    dom.window.DATA.residents = async () => ({
      source: "live",
      data: [{
        id: "agent-1", name: "Startup Resident",
        eisv: { E: 0.72, I: 0.81, S: 0.19, V: -0.02 },
        eisvSource: "ode_fallback",
        axisReadings: { shown_from: "ode_fallback", axes: { E: { status: "prior" }, I: { status: "prior" }, S: { status: "prior" }, V: { status: "prior" } } },
      }],
    });
    await dom.window.EISV.load();
    expect(dom.window.document.getElementById("eisv-heatmap").textContent).toContain("ODE prior");

    // Open trajectory: unread behavioral I/V do not plot a solid Behavioral line, stated confidence is sparse, and inflection tape renders causes.
    await click(dom, '[data-traj-id="agent-1"]');
    const upper = charts.filter((c) => c.canvas.id === "eisv-traj-upper").at(-1);
    const lower = charts.filter((c) => c.canvas.id === "eisv-traj-lower").at(-1);
    const iDatasets = upper.data.datasets.filter((d) => d.label.startsWith("Integrity"));
    expect(iDatasets.map((d) => d.label)).toEqual(["Integrity · ODE startup"]);
    expect(iDatasets[0].data).toEqual([0.81, null, null]);
    const vDatasets = lower.data.datasets.filter((d) => d.label.startsWith("Valence"));
    expect(vDatasets.map((d) => d.label)).toEqual(["Valence · ODE startup"]);

    const scDs = upper.data.datasets.find((d) => d.label === "Stated confidence (unscored)");
    expect(scDs.showLine).toBe(false);
    expect(scDs.spanGaps).toBe(false);
    expect(scDs.data).toEqual([0.82, null, 0.62]);
    const scMed = upper.data.datasets.find((d) => d.label === "Stated confidence median");
    expect(scMed.data).toEqual([null, null, 0.82]);

    const tape = dom.window.document.getElementById("eisv-inflection-tape");
    expect(tape.textContent).toContain("source switch");
    expect(tape.textContent).toContain("composition shift");
    expect(tape.textContent).toContain("expired/dropped E[outcome_success]");
    expect(tape.textContent).toContain("stated confidence");
    expect(tape.textContent).toContain("observation impulse");

    const tooltipLines = upper.options.plugins.tooltip.callbacks.afterBody([{ dataIndex: 2 }]).join(" ");
    expect(tooltipLines).toContain("Raw behavioral obs: E=0.800 · S=0.160");
    expect(tooltipLines).toContain("I:never_read");
    expect(tooltipLines).toContain("term composition shift (−E[outcome_success])");
    expect(tooltipLines).toContain("Stated confidence (unscored): 0.62 (median 0.82, Δ-0.20, n=4)");
  });

  it("renders decimated interval shifts as sampled-gap ranges instead of blaming the next plotted timestamp", async () => {
    const rawEvents = [
      {
        agent_id: "agent-1", agent_name: "Sampled Resident",
        timestamp: "2026-09-13T12:04:00Z",
        E: 0.78, I: 0.50, S: 0.17, V: 0.00, coherence: 0.51,
        eisv_telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor", missing_inputs: [] },
        axis_readings: {
          shown_from: "behavioral",
          axes: { E: { status: "read" }, I: { status: "never_read" }, S: { status: "read" }, V: { status: "never_read" } },
        },
      },
    ];
    const points = [
      {
        t: "2026-09-13T12:00:00Z",
        E: 0.76, I: 0.50, S: 0.18, V: 0.00, coherence: 0.50, risk: 0.12,
        telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor", behavioral_source: "behavioral_sensor" },
        axis_readings: { shown_from: "behavioral", axes: { E: { status: "read" }, I: { status: "never_read" }, S: { status: "read" }, V: { status: "never_read" } } },
        inflection: { causes: ["new_observation"], unscored_axes: ["I", "V"] },
        chart_segments: { eisv: 1, coherence: 1 },
      },
      {
        t: "2026-09-13T12:04:00Z",
        E: 0.78, I: 0.50, S: 0.17, V: 0.00, coherence: 0.51, risk: 0.11,
        telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor", behavioral_source: "behavioral_sensor" },
        axis_readings: { shown_from: "behavioral", axes: { E: { status: "read" }, I: { status: "never_read" }, S: { status: "read" }, V: { status: "never_read" } } },
        inflection: { causes: ["new_observation"], unscored_axes: ["I", "V"] },
        sampled_interval_inflection: {
          after_t: "2026-09-13T12:00:00Z",
          through_t: "2026-09-13T12:02:00Z",
          skipped_observations: 1,
          causes: ["composition_shift"],
          dropped_terms: { E: ["outcome_success"] },
        },
        chart_segments: { eisv: 1, coherence: 1 },
      },
    ];
    const { dom, charts } = await section({ source: "live", data: { points } }, rawEvents);
    await click(dom, '[data-traj-id="agent-1"]');
    const tape = dom.window.document.getElementById("eisv-inflection-tape");
    const kinds = Array.from(tape.querySelectorAll(".tag")).map((el) => el.textContent.trim());
    expect(kinds).toContain("sampled-gap shift");
    expect(kinds).not.toContain("composition shift");
    expect(tape.textContent).toContain("1 unplotted obs");
    const upper = charts.filter((c) => c.canvas.id === "eisv-traj-upper").at(-1);
    const tooltipLines = upper.options.plugins.tooltip.callbacks.afterBody([{ dataIndex: 1 }]).join(" ");
    expect(tooltipLines).toContain("Prior sampled gap (1 unplotted): composition shift (−E[outcome_success])");
    expect(tooltipLines).not.toContain("Inflection: term composition shift");
  });
});
