import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const sectionSource = readFileSync(
  new URL("../redesign/sections/agents.js", import.meta.url),
  "utf8",
);

describe("agents observability semantics", () => {
  it("renders persisted state, observation provenance, and soft silence honestly", async () => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#agents",
    });
    const last = new Date(Date.now() - 14 * 60 * 60 * 1000).toISOString();
    dom.window.DATA = {
      agents: async () => ({
        source: "live",
        data: {
          list: [{
            agent_id: "Claude_Code_20260809_7abd8537",
            label: "claude-unitares#33c592ca",
            status: "active",
            tier: "emerging",
            updates: 42,
            last,
            tags: [],
            presence: { status: "unknown", signals: [] },
            metrics: {
              E: 0.70, I: 0.74, S: 0.28, V: -0.04,
              coherence: 0.48, risk: 0, riskSource: "resolved",
              phiRiskCurrent: 0.88, verdict: "safe",
              verdictSource: "behavioral_assessment",
              source: "persisted_state", recordedAt: last,
              rollingMetricsAvailable: false,
            },
          }],
          summary: {
            total: 1, active: 1, observed: 1, unobserved: 0,
            live: 0, presenceUnknown: 1, presenceUnavailable: 0, archived: 0,
          },
        },
      }),
      residentFreshness: async () => ({ source: "live", data: {} }),
      stuckAgents: async () => ({
        source: "live",
        data: [{
          id: "Claude_Code_20260809_7abd8537",
          reason: "cadence_silence",
          soft: true,
          details: "Possibly finished or silent; verify.",
        }],
      }),
      agentHistory: async () => ({
        source: "live",
        data: {
          total: 42,
          observationSummary: {
            state_rows: 42,
            agent_reports: 0,
            substrate_rows: 42,
            other_rows: 0,
            telemetry_envelopes: 0,
          },
          points: [{
            t: last,
            E: 0.70, I: 0.74, S: 0.28, V: -0.04,
            coherence: 0.48, risk: 0,
            epistemic_class: "substrate_interpretation",
            telemetry_available: false,
          }],
        },
      }),
      residentLiveness: () => "down",
    };
    dom.window.Chart = class FakeChart {
      constructor(_canvas, config) { this.data = config.data; }
      destroy() {}
    };

    dom.window.eval(sectionSource);
    await dom.window.Agents.load();

    let text = dom.window.document.getElementById("ag-mount").textContent;
    expect(text).toContain("State rows");
    expect(text).toContain("observed");
    expect(text).toContain("Decision risk");
    expect(text).toContain("Policy band");
    expect(text).toContain("policy · safe");
    const policy = dom.window.document.querySelector(".ag-row td:nth-child(3) .tag");
    expect(policy.getAttribute("title")).toContain("behavioral_assessment");
    expect(text).not.toContain("Raw risk telemetry");

    dom.window.document.querySelector(".ag-row").dispatchEvent(
      new dom.window.Event("click", { bubbles: true }),
    );
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));

    text = dom.window.document.getElementById("ag-mount").textContent;
    expect(text).toContain("Possible cadence silence");
    expect(text).not.toContain("Flagged stuck");
    expect(text).toContain("persisted");
    expect(text).toContain("rolling metrics unavailable");
    expect(text).toContain("registry lifecycle");
    expect(text).toContain("runtime presence");
    expect(text).toContain("unknown · no live binding/lease");
    expect(text).toContain("state rows");
    expect(text).toContain("Last observation");
    expect(text).not.toContain("Last seen");
    expect(text).toContain("state observations of 42");
    expect(text).toContain("0 authored");
    expect(text).toContain("42 automatic");
    expect(text).toContain("telemetry legacy/missing");
    expect(text).toContain("decision risk 0.00");
    expect(text).toContain("Φ risk 0.88");
  });

  it("keeps positive presence independent from archived lifecycle and state rows", async () => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#agents",
    });
    dom.window.DATA = {
      agents: async () => ({
        source: "live",
        data: {
          list: [{
            agent_id: "archived-but-bound",
            label: "Resident",
            status: "archived",
            updates: 0,
            tags: [],
            presence: { status: "unknown", signals: [] },
            metrics: {},
          }],
          summary: {
            total: 1, active: 0, archived: 1, observed: 0, unobserved: 1,
            live: 1, presenceUnknown: 0, presenceUnavailable: 0,
          },
        },
      }),
      residentFreshness: async () => ({
        source: "live",
        data: { Resident: { silence: 5, status: "healthy", coherence: 0.5 } },
      }),
      residentLiveness: () => "reporting",
      stuckAgents: async () => ({ source: "live", data: [] }),
    };

    dom.window.eval(sectionSource);
    await dom.window.Agents.load();

    const text = dom.window.document.getElementById("ag-mount").textContent;
    expect(text).toContain("No state observations — 1");
    expect(text).toContain("Resident");
    expect(text).toContain("live");
    expect(text).not.toContain("not live · registry archived");
  });

  it("separates startup source changes and supports fit-range and innovation views on agent trajectories", async () => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#agents",
    });
    const charts = [];
    dom.window.DATA = {
      agents: async () => ({
        source: "live",
        data: {
          list: [{
            agent_id: "ag-1",
            label: "Active Worker",
            status: "active",
            tier: "emerging",
            updates: 3,
            last: "2026-12-24T12:03:00Z",
            tags: [],
            presence: { status: "live", signals: ["process_binding"] },
            metrics: { E: 0.66, I: 0.50, S: 0.25, V: 0.0, coherence: 0.49, risk: 0.05, verdict: "safe" },
          }],
          summary: { total: 1, active: 1, observed: 1, unobserved: 0, live: 1, presenceUnknown: 0, presenceUnavailable: 0, archived: 0 },
        },
      }),
      residentFreshness: async () => ({ source: "live", data: {} }),
      stuckAgents: async () => ({ source: "live", data: [] }),
      residentLiveness: () => "down",
      agentHistory: async () => ({
        source: "live",
        data: {
          total: 3,
          observationSummary: { state_rows: 3, agent_reports: 3, substrate_rows: 0, other_rows: 0, telemetry_envelopes: 3 },
          points: [
            {
              t: "2026-12-24T12:01:00Z", E: 0.72, I: 0.74, S: 0.20, V: -0.01, coherence: 0.50, risk: 0.05,
              telemetry: {
                primary_source: "ode_fallback", measurement_source: "ode_fallback",
                coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback",
                behavioral_innovation: { E: -0.10, I: null, S: 0.08, V: null },
              },
              chart_segments: { eisv: 1, coherence: 1 },
            },
            {
              t: "2026-12-24T12:02:00Z", E: 0.68, I: 0.50, S: 0.24, V: 0.00, coherence: 0.49, risk: 0.05,
              telemetry: {
                primary_source: "behavioral", measurement_source: "behavioral_sensor",
                coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback",
                behavioral_innovation: { E: -0.055, I: null, S: 0.062, V: null },
              },
              chart_segments: { eisv: 2, coherence: 1 },
            },
            {
              t: "2026-12-24T12:03:00Z", E: 0.66, I: 0.50, S: 0.25, V: -0.72, coherence: 0.49, risk: 0.05,
              telemetry: {
                primary_source: "behavioral", measurement_source: "behavioral_sensor",
                coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback",
                behavioral_innovation: { E: -0.021, I: null, S: 0.014, V: -1.20 },
              },
              chart_segments: { eisv: 2, coherence: 1 },
            },
          ],
        },
      }),
    };
    dom.window.Chart = class FakeChart {
      constructor(canvas, config) {
        if (canvas._activeChart) throw new Error("Canvas is already in use");
        canvas._activeChart = this;
        this.canvas = canvas;
        this.data = config.data;
        this.options = config.options;
        charts.push(this);
      }
      destroy() {
        if (this.canvas && this.canvas._activeChart === this) this.canvas._activeChart = null;
      }
    };

    dom.window.eval(sectionSource);
    await dom.window.Agents.load();
    dom.window.document.querySelector(".ag-row").dispatchEvent(
      new dom.window.Event("click", { bubbles: true }),
    );
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));

    // Startup ODE I=0.74 and behavioral I=0.50 are separated into distinct lanes instead of joined as a drop.
    const smoothedChart = charts.at(-1);
    const iSeries = smoothedChart.data.datasets.filter((d) => d.label.startsWith("I ·"));
    expect(iSeries.map((d) => d.data)).toEqual([
      [0.74, null, null],
      [null, 0.50, 0.50],
    ]);
    // Coherence explicitly names ODE feedback in legend and tooltip, and V=-0.72 is not clipped in full scale.
    const cohSeries = smoothedChart.data.datasets.find((d) => d.label.startsWith("coherence ·"));
    expect(cohSeries.label).toContain("ODE feedback");
    expect(smoothedChart.options.scales.y.min).toBe(-1);
    expect(smoothedChart.options.plugins.tooltip.callbacks.afterBody([{ dataIndex: 1 }]).join(" "))
      .toContain("Coherence: legacy_tanh_v (ode_control_feedback)");

    // Toggle fit range: narrows y-axis to the observed band (including V=-0.72 < -0.6) with 3-decimal ticks.
    dom.window.document.querySelector('[data-hscale="fit"]').click();
    const fittedChart = charts.at(-1);
    expect(fittedChart.options.scales.y.min).toBeLessThanOrEqual(-0.72);
    expect(fittedChart.options.scales.y.max).toBeLessThan(0.99);
    expect(fittedChart.options.scales.y.ticks.callback(0.6842)).toBe("0.684");

    // Toggle innovation: plots behavioral-primary residuals only (point 0 stays null), handles |ΔV| > 1, and hides inert full/fit buttons.
    dom.window.document.querySelector('[data-hsignal="innovation"]').click();
    const innChart = charts.at(-1);
    const deltaE = innChart.data.datasets.find((d) => d.label.startsWith("ΔE"));
    expect(deltaE.data).toEqual([null, -0.055, -0.021]);
    expect(innChart.options.scales.y.min).toBeLessThanOrEqual(-1.20);
    expect(dom.window.document.querySelector('[data-hscale="full"]')).toBeNull();
  });

  it("drops stale out-of-order agentHistory responses without double-binding the canvas", async () => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#agents",
    });
    let resolveAll;
    const charts = [];
    dom.window.DATA = {
      agents: async () => ({
        source: "live",
        data: {
          list: [{
            agent_id: "ag-race",
            label: "Race Worker",
            status: "active",
            tier: "emerging",
            updates: 300,
            last: "2026-12-24T12:03:00Z",
            tags: [],
            presence: { status: "live", signals: ["process_binding"] },
            metrics: { E: 0.7, I: 0.7, S: 0.2, V: 0, coherence: 0.5, risk: 0.05, verdict: "safe" },
          }],
          summary: { total: 1, active: 1, observed: 1, unobserved: 0, live: 1, presenceUnknown: 0, presenceUnavailable: 0, archived: 0 },
        },
      }),
      residentFreshness: async () => ({ source: "live", data: {} }),
      stuckAgents: async () => ({ source: "live", data: [] }),
      residentLiveness: () => "down",
      agentHistory: async (_id, opts) => {
        if (opts.mode === "all") {
          return new Promise((resolve) => { resolveAll = resolve; });
        }
        return {
          source: "live",
          data: {
            total: 300,
            points: [{ t: "2026-12-24T12:03:00Z", E: 0.71, I: 0.70, S: 0.20, V: 0.01, coherence: 0.50 }],
          },
        };
      },
    };
    dom.window.Chart = class FakeChart {
      constructor(canvas, config) {
        if (canvas._activeChart) throw new Error("Canvas is already in use");
        canvas._activeChart = this;
        this.canvas = canvas;
        this.data = config.data;
        charts.push(this);
      }
      destroy() {
        if (this.canvas && this.canvas._activeChart === this) this.canvas._activeChart = null;
      }
    };

    dom.window.eval(sectionSource);
    await dom.window.Agents.load();
    dom.window.document.querySelector(".ag-row").dispatchEvent(
      new dom.window.Event("click", { bubbles: true }),
    );
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));

    // Switch to uncached "all" (stays pending), then back to cached "recent" before "all" resolves.
    dom.window.document.querySelector('[data-hmode="all"]').click();
    dom.window.document.querySelector('[data-hmode="recent"]').click();
    resolveAll({
      source: "live",
      data: {
        total: 300,
        points: [{ t: "2026-12-20T12:00:00Z", E: 0.22, I: 0.30, S: 0.60, V: -0.08, coherence: 0.45 }],
      },
    });
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));

    // Active chart must remain the "recent" one (E=0.71), with no canvas collision error.
    expect(charts.at(-1).data.datasets[0].data).toEqual([0.71]);
  });

  it("omits never-read behavioral axes from solid lines and renders sparse stated confidence + inflection tooltips", async () => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only",
      url: "https://governance.test/#agents",
    });
    const charts = [];
    dom.window.DATA = {
      agents: async () => ({
        source: "live",
        data: {
          list: [{
            agent_id: "ag-inf",
            label: "Inflection Worker",
            status: "active",
            tier: "emerging",
            updates: 3,
            last: "2026-12-25T06:10:00Z",
            tags: [],
            presence: { status: "live", signals: ["process_binding"] },
            metrics: { E: 0.77, I: 0.50, S: 0.17, V: 0.00, coherence: 0.50, risk: 0.08, verdict: "safe" },
          }],
          summary: { total: 1, active: 1, observed: 1, unobserved: 0, live: 1, presenceUnknown: 0, presenceUnavailable: 0, archived: 0 },
        },
      }),
      residentFreshness: async () => ({ source: "live", data: {} }),
      stuckAgents: async () => ({ source: "live", data: [] }),
      residentLiveness: () => "down",
      agentHistory: async () => ({
        source: "live",
        data: {
          total: 2,
          points: [
            {
              t: "2026-12-25T06:05:00Z", E: 0.74, I: 0.50, S: 0.18, V: 0.00, coherence: 0.50,
              telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor", coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback", behavioral_raw_observation: { E: 0.75, S: 0.17 } },
              axis_readings: { shown_from: "behavioral", axes: { E: { status: "read" }, I: { status: "never_read" }, S: { status: "read" }, V: { status: "never_read" } } },
              stated_confidence: { value: null, source: "not_stated", reference: 0.80, statements: 3 },
              inflection: { causes: ["new_observation"], unscored_axes: ["I", "V"] },
              chart_segments: { eisv: 1, coherence: 1 },
            },
            {
              t: "2026-12-25T06:10:00Z", E: 0.77, I: 0.50, S: 0.17, V: 0.00, coherence: 0.50,
              telemetry: { primary_source: "behavioral", measurement_source: "behavioral_sensor", coherence_source: "legacy_tanh_v", coherence_role: "ode_control_feedback", behavioral_raw_observation: { E: 0.79, S: 0.16 } },
              axis_readings: { shown_from: "behavioral", axes: { E: { status: "read" }, I: { status: "never_read" }, S: { status: "read" }, V: { status: "never_read" } } },
              stated_confidence: { value: 0.65, source: "stated", reference: 0.80, deviation: -0.15, statements: 4 },
              inflection: { causes: ["composition_shift", "new_observation"], dropped_terms: { E: ["outcome_success"] }, unscored_axes: ["I", "V"] },
              chart_segments: { eisv: 1, coherence: 1 },
            },
          ],
        },
      }),
    };
    dom.window.Chart = class FakeChart {
      constructor(canvas, config) {
        if (canvas._activeChart) throw new Error("Canvas is already in use");
        canvas._activeChart = this;
        this.canvas = canvas;
        this.data = config.data;
        this.options = config.options;
        charts.push(this);
      }
      destroy() {
        if (this.canvas && this.canvas._activeChart === this) this.canvas._activeChart = null;
      }
    };

    dom.window.eval(sectionSource);
    await dom.window.Agents.load();
    dom.window.document.querySelector(".ag-row").dispatchEvent(new dom.window.Event("click", { bubbles: true }));
    await new Promise((resolve) => dom.window.setTimeout(resolve, 0));

    const chart = charts.at(-1);
    expect(chart.data.datasets.some((d) => d.label.startsWith("I ·"))).toBe(false);
    expect(chart.data.datasets.some((d) => d.label.startsWith("V ·"))).toBe(false);
    const stated = chart.data.datasets.find((d) => d.label === "stated conf (unscored)");
    expect(stated.showLine).toBe(false);
    expect(stated.data).toEqual([null, 0.65]);
    const tip = chart.options.plugins.tooltip.callbacks.afterBody([{ dataIndex: 1 }]).join(" ");
    expect(tip).toContain("Composition shift: −E[outcome_success]");
    expect(tip).toContain("Stated confidence: 0.65 (median 0.80, Δ-0.15, n=4)");
  });
});

describe("stuck diagnostics on loopback", () => {
  it.each(["", "?snapshot=1"])("offers sign-in and retries with the Security token %s", async (query) => {
    const dom = new JSDOM('<div id="ag-mount"></div>', {
      runScripts: "outside-only", url: "http://127.0.0.1/" + query + "#agents",
    });
    const w = dom.window;
    w.SNAPSHOT = { stats: { stuckList: [{ id: "fixture" }] } };
    const tokenRecipients = [];
    w.fetch = async (path, opts) => {
      const op = opts.headers["X-Unitares-Operator"];
      const name = opts.body && JSON.parse(opts.body).name;
      if (op) tokenRecipients.push(name);
      const result = name === "detect_stuck_agents"
        ? op === "test-token" ? { stuck_agents: [] } : { success: false, error_code: "DIAGNOSTICS_RESTRICTED" }
        : { agents: {} };
      return { ok: true, json: async () => ({ success: true, result }) };
    };
    w.eval(readFileSync(new URL("../redesign/data.js", import.meta.url), "utf8"));
    w.eval(sectionSource);
    await w.Agents.load();
    const pane = w.document.querySelector("#ag-mount");
    expect(pane.textContent).toMatch(/sign in.*operator token.*stuck reasons/i);
    expect(pane.querySelector('a[href="/auth/signin"]')).toBeTruthy();
    expect(pane.querySelector('a[href="#security"]')).toBeTruthy();
    expect(pane.textContent).not.toMatch(/no stuck|0 stuck|snapshot/i);
    expect(await w.DATA.stuckAgents()).toMatchObject({ source: "unavailable", restricted: true });
    w.DATA.setOperatorToken("test-token");
    expect(await w.DATA.stuckAgents()).toEqual({ source: "live", data: [] });
    await w.Agents.load();
    expect(pane.textContent).not.toMatch(/operator token|snapshot/i);
    expect(tokenRecipients).toEqual(["detect_stuck_agents", "detect_stuck_agents"]);
    dom.window.close();
  });
});
