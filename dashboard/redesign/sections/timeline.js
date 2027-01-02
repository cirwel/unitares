/*
 * Timeline section — one row per agent across a time window.
 * Marks on each row: check-ins (shape by policy action; hook-recorded ones
 * hollow), graded outcomes (✓/✕), knowledge writes, subagents started
 * (lineage), lifecycle changes, plus bands for pauses and dialectic reviews.
 * Selecting a mark shows its record. Reads DATA.timeline() (/v1/timeline).
 *
 * Rows are bounded: agents ordered by most recent event, the first
 * ROW_LIMIT shown until "show all", with a text filter on label or id.
 * The skeleton (controls, filter input) renders once; refreshes update the
 * body in place so a typed filter is never clobbered.
 */
(function () {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  const ROW_LIMIT = 25;
  const WINDOWS = [1, 6, 24];
  // Refetching on the live tick is cheap for short windows (the 6h read is
  // ~65 ms). A 24h read is several hundred KB, so that window loads on
  // demand only.
  const AUTO_MAX_HOURS = 6;

  const state = { hours: 6, includeSubstrate: true, showAll: false, filter: "", sel: null };
  let MODEL = null;
  let built = false;
  let BY_KEY = {};

  const two = (n) => (n < 10 ? "0" : "") + n;
  function utc(iso) {
    const t = Date.parse(iso);
    if (isNaN(t)) return "—";
    const d = new Date(t);
    return `${d.getUTCFullYear()}-${two(d.getUTCMonth() + 1)}-${two(d.getUTCDate())} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())}:${two(d.getUTCSeconds())} UTC`;
  }
  const hhmm = (ms) => { const d = new Date(ms); return `${two(d.getUTCHours())}:${two(d.getUTCMinutes())}`; };
  const shortId = (s) => String(s || "").slice(0, 8) || "—";

  // The check-in's policy action, normalised to the three shapes drawn.
  function actionClass(a) {
    const v = String(a || "").toLowerCase();
    if (v === "guide") return "guide";
    if (v === "pause" || v === "reject") return "pause";
    return "proceed";
  }

  // How a lineage child relates to its parent, by its spawn_reason. Mirrors
  // src/identity/lineage_semantics.py: only dispatched children are
  // subagents; explicit/new_session are successions (a handoff from a
  // finished predecessor) and compaction continues the same work.
  const RELATION = {
    subagent: "dispatched", dialectic_reviewer: "dispatched", dispatch: "dispatched",
    compaction: "continuation", explicit: "succession", new_session: "succession",
  };
  const relationOf = (spawnReason) => RELATION[spawnReason] || "unknown";
  const RELATION_TEXT = {
    dispatched: { mark: "Started a subagent", row: "subagent of", name: "dispatched subagent" },
    succession: { mark: "Handed off to a successor", row: "successor of", name: "succession (handoff)" },
    continuation: { mark: "Continued after compaction", row: "continues", name: "context continuation" },
    unknown: { mark: "Declared lineage", row: "declared lineage from", name: "declared, kind not registered" },
  };

  // The server forwards an external event's optional fields unchecked. Turn
  // any object into its JSON text here, once, so no later step can throw on it.
  const plain = (v) => (v && typeof v === "object" ? JSON.stringify(v) : v);
  function plainExternal(e) {
    if (!e || e.kind !== "external") return e;
    return Object.fromEntries(Object.entries(e).map(([k, v]) =>
      [k, k === "failed_jobs" && Array.isArray(v) ? v.map(plain) : plain(v)]));
  }

  // One push starts a dozen or more workflows, each its own record. Draw one
  // mark per agent, pull request and commit, at the latest result; every
  // result stays in the mark's record. A result with no commit stays alone.
  function foldCi(events) {
    const groups = new Map();
    events.forEach((e) => {
      if (!e || e.event_type !== "github.ci_result" || !e.agent_id || !e.head_sha || isNaN(Date.parse(e.ts))) return;
      const key = JSON.stringify(["ci", e.agent_id, e.repo, e.pr, e.head_sha]);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(e);
    });
    const folded = new Set();
    const marks = [];
    groups.forEach((runs, key) => {
      runs.forEach((e) => folded.add(e));
      // One result is drawn as itself, but keeps the commit's key, so a
      // selection survives the next result arriving.
      if (runs.length < 2) { marks.push(Object.assign({}, runs[0], { group_key: key })); return; }
      const last = runs.reduce((a, b) => (Date.parse(b.ts) > Date.parse(a.ts) ? b : a));
      marks.push({ kind: "external", event_type: "github.ci_result", ts: last.ts, agent_id: last.agent_id,
        repo: last.repo, pr: last.pr, head_sha: last.head_sha, group_key: key, runs });
    });
    return events.filter((e) => !folded.has(e)).concat(marks);
  }

  const CI_WORDS = new Map([["failure", "failed"], ["success", "passed"]]);
  const CI_FAILED = new Set(["failed", "timed out", "startup failure"]);
  // [word, results] pairs, failures first, then the most common.
  function ciByConclusion(runs) {
    const by = new Map();
    runs.forEach((r) => {
      const c = String(r.conclusion || "").trim().toLowerCase();
      const w = CI_WORDS.get(c) || c.replace(/_/g, " ") || "completed";
      if (!by.has(w)) by.set(w, []);
      by.get(w).push(r);
    });
    return [...by].sort((a, b) => CI_FAILED.has(b[0]) - CI_FAILED.has(a[0]) || b[1].length - a[1].length);
  }
  const ciSummary = (runs) => ciByConclusion(runs).map(([w, rs]) => `${rs.length} ${w}`).join(", ");

  function externalTitle(e) {
    const pr = e.pr != null ? `PR #${e.pr}` : "PR";
    const t = e.event_type || "";
    if (e.runs) return `CI · ${pr} · ${ciSummary(e.runs)}`;
    if (t === "github.pr_opened") return `${pr} opened`;
    if (t === "github.pr_merged") return `${pr} merged`;
    if (t === "github.pr_closed") return `${pr} closed`;
    if (t === "github.pr_reopened") return `${pr} reopened`;
    if (t === "github.ci_result") return `CI · ${e.workflow || e.app || "check"} · ${e.conclusion || "completed"}`;
    if (t === "github.review_record") return `Review · ${e.reviewer || e.key || "gate"} · ${e.verdict || "recorded"}`;
    if (t === "github.claim_checked") {
      const by = e.closed_by ? ` (${String(e.closed_by).replace(/_/g, " ")})` : "";
      const st = e.status === "closed" ? `closed${by}` : e.status || "open";
      return `Claim check · ${pr} · ${st}`;
    }
    return `GitHub · ${t || "event"}`;
  }

  // Counts as the host recorded them. "marked as errors" is the host's flag,
  // so it is never drawn as a failure.
  const plural = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;
  function toolsTitle(e) {
    const calls = typeof e.tool_calls === "number" ? (e.lower_bound ? "at least " : "") + plural(e.tool_calls, "tool call") : "Tool calls (count not reported)";
    return e.marked_errors ? `${calls} · ${e.marked_errors} marked as errors` : calls;
  }

  const KIND_TITLE = {
    checkin: (e) => e.authored_by === "agent" ? `Check-in · ${e.action || "unknown"}` : "Hook observation",
    outcome: (e) => `Outcome · ${e.is_bad ? "failed" : "passed"}`,
    knowledge: () => "Finding shared",
    lineage: (e) => RELATION_TEXT[e.relation || "unknown"].mark,
    lifecycle: (e) => String(e.event_type || "lifecycle").replace(/^lifecycle_/, "").replace(/_/g, " "),
    dialectic: () => "Dialectic review",
    external: externalTitle,
    tools: toolsTitle,
    pause: () => "Paused",
  };
  const title = (e) => (KIND_TITLE[e.kind] || (() => e.kind))(e);

  function windowOf(model) {
    const w = model.window || {};
    let end = Date.parse(w.end);
    if (isNaN(end)) end = Date.now();
    let start = Date.parse(w.start);
    if (isNaN(start)) start = end - (model.hours || state.hours) * 3600e3;
    return { start, end };
  }

  // Group events into agent rows, place each mark, nest subagents under a
  // visible parent, and order rows by most recent event.
  function buildRows(model) {
    const { start, end } = windowOf(model);
    const span = Math.max(1, end - start);
    const pct = (iso) => Math.max(0, Math.min(100, ((Date.parse(iso) - start) / span) * 100));
    const meta = {};
    (model.agents || []).forEach((a) => { meta[a.agent_id] = a; });
    const rows = {};
    // The server dropped older turns, so every row's total is a minimum.
    const toolsCut = (model.truncated || []).includes("tools");
    const rowOf = (id) => rows[id] || (rows[id] = { id, marks: [], bands: [], last: 0, parent: null, checkins: 0, tools: 0, toolTurns: 0, toolsPartial: toolsCut });
    // Keys come from the event itself, so a selection survives a refresh
    // that adds or drops other events.
    BY_KEY = {};
    const keep = (e) => {
      const key = e.group_key || [e.kind, e.agent_id, e.ts, e.event_id || e.fingerprint || e.outcome_id || e.session_id || e.authored_by || ""].join("|");
      BY_KEY[key] = e;
      return key;
    };

    const paused = {};
    foldCi((model.events || []).map(plainExternal)).forEach((e) => {
      if (!e || !e.agent_id || isNaN(Date.parse(e.ts))) return;
      const t = Date.parse(e.ts);
      if (e.kind === "lineage" && e.parent_agent_id) {
        const child = rowOf(e.agent_id);
        child.parent = e.parent_agent_id;
        const spawnReason = (meta[e.agent_id] || {}).spawn_reason || null;
        const le = Object.assign({}, e, { spawn_reason: spawnReason, relation: relationOf(spawnReason) });
        const p = rowOf(e.parent_agent_id);
        p.marks.push({ key: keep(le), cls: "lineage", glyph: "", left: pct(e.ts), e: le });
        p.last = Math.max(p.last, t);
        return;
      }
      // A complete turn with no tool calls is a reading with nothing to draw.
      if (e.kind === "tools" && e.tool_calls === 0 && !e.lower_bound) return;
      const row = rowOf(e.agent_id);
      row.last = Math.max(row.last, t);
      if (e.kind === "dialectic") {
        const to = e.end && !isNaN(Date.parse(e.end)) ? pct(e.end) : 100;
        row.bands.push({ key: keep(e), cls: "dialectic", left: pct(e.ts), width: Math.max(0.4, to - pct(e.ts)), e });
        return;
      }
      if (e.kind === "lifecycle") {
        if (e.event_type === "lifecycle_paused") paused[e.agent_id] = e;
        if (e.event_type === "lifecycle_resumed") {
          const from = paused[e.agent_id];
          const band = { kind: "pause", agent_id: e.agent_id, ts: from ? from.ts : new Date(start).toISOString(), end: e.ts, reason: from ? from.reason : null, lifted_by: e.reason };
          row.bands.push({ key: keep(band), cls: "pause", left: pct(band.ts), width: Math.max(0.4, pct(e.ts) - pct(band.ts)), e: band });
          delete paused[e.agent_id];
        }
      }
      let cls = e.kind;
      let glyph = "";
      if (e.kind === "checkin") {
        cls += e.authored_by === "agent" ? " " + actionClass(e.action) : " substrate";
        if (e.authored_by === "agent") row.checkins++;
      } else if (e.kind === "outcome") {
        cls += e.is_bad ? " bad" : "";
        glyph = e.is_bad ? "✕" : "✓";
      } else if (e.kind === "tools") {
        row.toolTurns++;
        row.tools += e.tool_calls || 0;
        if (e.lower_bound || typeof e.tool_calls !== "number") row.toolsPartial = true;
      }
      row.marks.push({ key: keep(e), cls, glyph, left: pct(e.ts), e });
    });
    Object.keys(paused).forEach((id) => {
      const from = paused[id];
      const band = { kind: "pause", agent_id: id, ts: from.ts, end: null, reason: from.reason, lifted_by: null };
      rows[id].bands.push({ key: keep(band), cls: "pause", left: pct(from.ts), width: Math.max(0.4, 100 - pct(from.ts)), e: band });
    });

    Object.values(rows).forEach((r) => {
      const m = meta[r.id] || {};
      r.label = m.label || shortId(r.id);
      r.meta = m;
      if (!r.parent && m.parent_agent_id) r.parent = m.parent_agent_id;
      if (r.parent === r.id) r.parent = null;
      r.relation = relationOf(m.spawn_reason);
    });
    // A family sorts by its most recent member, so a busy subagent under a
    // quiet parent still lands near the top rather than past the row cap.
    const kids = {};
    Object.values(rows).forEach((r) => { if (r.parent && r.parent !== r.id && rows[r.parent]) (kids[r.parent] = kids[r.parent] || []).push(r); });
    const latest = (r, seen = new Set()) => {
      if (seen.has(r.id)) return r.last;
      seen.add(r.id);
      return Math.max(r.last, ...(kids[r.id] || []).map((c) => latest(c, seen)));
    };
    Object.values(rows).forEach((r) => { r.familyLast = latest(r); });
    const byRecency = Object.values(rows).sort((a, b) => b.familyLast - a.familyLast);
    const ordered = [];
    const placed = new Set();
    const place = (r, depth) => {
      if (placed.has(r.id)) return;
      placed.add(r.id);
      ordered.push(Object.assign(r, { child: depth > 0 }));
      byRecency.filter((c) => c.parent === r.id).forEach((c) => place(c, depth + 1));
    };
    byRecency.forEach((r) => { if (!r.parent || !rows[r.parent]) place(r, 0); });
    byRecency.forEach((r) => place(r, 0));
    return { rows: ordered, start, end, labels: Object.fromEntries(Object.values(rows).map((r) => [r.id, r.label])) };
  }

  function visibleRows(all) {
    const q = state.filter.trim().toLowerCase();
    const matched = q ? all.filter((r) => r.label.toLowerCase().includes(q) || r.id.toLowerCase().includes(q)) : all;
    return { matched, shown: state.showAll ? matched : matched.slice(0, ROW_LIMIT) };
  }

  function rowHtml(r, labels) {
    const sub = r.child && r.parent
      ? `↳ ${RELATION_TEXT[r.relation].row} ${esc(labels[r.parent] || shortId(r.parent))}`
      : [r.meta.model_type, r.meta.trust_tier, `${r.checkins} check-in${r.checkins === 1 ? "" : "s"}`, r.toolTurns ? (r.toolsPartial ? "at least " : "") + plural(r.tools, "tool call") : ""].filter(Boolean).map(esc).join(" · ");
    const bands = r.bands.map((b) => `<button type="button" class="tl-band ${b.cls}${state.sel === b.key ? " sel" : ""}" style="left:${b.left.toFixed(3)}%;width:${b.width.toFixed(3)}%" data-k="${esc(b.key)}" aria-label="${esc(title(b.e))}, ${esc(r.label)}"></button>`).join("");
    const marks = r.marks.map((m) => {
      const label = `${title(m.e)}, ${r.label}, ${utc(m.e.ts)}`;
      return `<button type="button" class="tl-mk ${m.cls}${state.sel === m.key ? " sel" : ""}" style="left:${m.left.toFixed(3)}%" data-k="${esc(m.key)}" aria-label="${esc(label)}" title="${esc(label)}"><span class="tl-dot">${m.glyph || ""}</span></button>`;
    }).join("");
    return `<div class="tl-row${r.child ? " child" : ""}">
      <div class="tl-lab"><div class="tl-name" title="${esc(r.id)}">${esc(r.label)}</div><div class="tl-sub">${sub}</div></div>
      <div class="tl-track">${bands}${marks}</div></div>`;
  }

  function detailHtml(e, labels) {
    if (!e) return `<p class="empty">Select a mark to see its record.</p>`;
    const name = (id) => id ? `${labels[id] || shortId(id)}` : "—";
    const rows = [["Agent", name(e.agent_id)]];
    let note = "";
    if (e.kind === "pause") {
      rows.push(["From", utc(e.ts)], ["To", e.end ? utc(e.end) : "still paused at the end of the window"], ["Reason", e.reason || "—"], ["Lifted by", e.lifted_by || "—"]);
      note = "Governed writes were held for the whole band.";
    } else if (e.kind === "dialectic") {
      rows.push(["Opened", utc(e.ts)], ["Closed", e.end ? utc(e.end) : "still open"], ["Reviewer", name(e.reviewer_agent_id)], ["Status", e.status || "—"], ["Phase", e.phase || "—"]);
    } else {
      rows.push(["Time", utc(e.ts)]);
      if (e.kind === "checkin") {
        const own = e.authored_by === "agent";
        rows.push(["Written by", own ? "The agent (sync_state)" : "A hook, not the agent"], ["Action", e.action || "—"], ["Verdict", e.verdict || "—"],
          ["Risk", typeof e.risk_score === "number" ? e.risk_score.toFixed(2) : "—"]);
        if (own) {
          rows.push(["Report", typeof e.report_excerpt === "string" && e.report_excerpt ? e.report_excerpt : "Report text not retained for this check-in."]);
          // Shown only when the server sends the field, so an older server's
          // silence is not read as "the agent reported none".
          if ("confidence_reported" in e) {
            rows.push(["Reported confidence", typeof e.confidence_reported === "number" ? e.confidence_reported.toFixed(2) : "none reported"]);
          }
        } else {
          note = "Recorded automatically. It is evidence about the agent, not a claim the agent made.";
        }
      } else if (e.kind === "outcome") {
        rows.push(["Type", e.outcome_type || "—"], ["Result", e.is_bad ? "failed" : "passed"],
          ["Reported confidence", typeof e.reported_confidence === "number" ? e.reported_confidence.toFixed(2) : "none reported"],
          ["Verified by", String(e.verification_source || "—").replace(/_/g, " ")]);
        if (typeof e.reported_confidence === "number") {
          note = e.is_bad
            ? `The agent reported ${e.reported_confidence.toFixed(2)} confidence and the outcome failed.`
            : "The outcome confirmed the agent's report.";
        }
      } else if (e.kind === "knowledge") {
        rows.push(["Summary", e.summary || "—"], ["Type", e.discovery_type || "—"]);
      } else if (e.kind === "lineage") {
        rows.push(["Child", name(e.agent_id)], ["Parent", name(e.parent_agent_id)],
          ["Relationship", RELATION_TEXT[e.relation || "unknown"].name], ["Spawn reason", e.spawn_reason || "not recorded"]);
        rows[0] = ["Agent", name(e.parent_agent_id)];
      } else if (e.kind === "lifecycle") {
        rows.push(["Event", String(e.event_type || "—").replace(/_/g, " ")], ["Reason", e.reason || "—"]);
      } else if (e.kind === "tools") {
        const n = (v) => typeof v === "number" ? (e.lower_bound ? `at least ${v}` : String(v)) : "not reported";
        rows.push(["Tool calls", n(e.tool_calls)], ["Marked as errors", n(e.marked_errors)],
          ["Of those, never ran", n(e.not_executed)], ["Repeats of a failed call", n(e.repeated_failures)],
          ["Status unknown", n(e.unknown_status)], ["Host", e.host || "—"]);
        note = "Counted from the host's record at the end of a turn. An error mark can be a search that found nothing or a test meant to fail, and a command that fails but reports success is not counted.";
      } else if (e.kind === "external") {
        rows.push(
          ["Event", e.event_type || "—"],
          ["Repository", e.repo || "—"],
          ["PR", e.pr != null ? `#${e.pr}` : "—"]
        );
        if (e.runs) {
          note = "Every CI result recorded in this window for one commit. A re-run is its own result.";
          ciByConclusion(e.runs).forEach(([word, runs]) => {
            const names = runs.map((r) => {
              const failedJobs = Array.isArray(r.failed_jobs) ? r.failed_jobs.filter((j) => j != null && j !== "") : [];
              const jobs = failedJobs.length ? ` (${failedJobs.join(", ")})` : "";
              const attempt = r.attempt > 1 ? `, attempt ${r.attempt}` : "";
              return (r.workflow || r.app || "check") + attempt + jobs;
            });
            rows.push([`${word[0].toUpperCase()}${word.slice(1)} (${runs.length})`, names.join("; ")]);
          });
          const distinct = (k) => [...new Set(e.runs.map((r) => r[k]).filter(Boolean))].join("; ");
          if (distinct("fingerprint")) rows.push(["Fingerprints", distinct("fingerprint")]);
          if (distinct("producer")) rows.push(["Producer", distinct("producer")]);
        } else if (e.event_type === "github.ci_result") {
          rows.push(["Workflow", e.workflow || e.app || "—"], ["Conclusion", e.conclusion || "—"]);
          if (Array.isArray(e.failed_jobs) && e.failed_jobs.length) {
            rows.push(["Failed jobs", e.failed_jobs.join(", ")]);
          }
        } else if (e.event_type === "github.review_record") {
          rows.push(
            ["Reviewer", e.reviewer || "—"],
            ["Key", e.key || "—"],
            ["Verdict", e.verdict || "—"],
            ["Findings", e.findings != null ? String(e.findings) : "—"],
            ["Disposed", e.disposed === true ? "yes" : e.disposed === false ? "no" : "—"]
          );
        } else if (e.event_type === "github.claim_checked") {
          rows.push(
            ["Status", e.status || "—"],
            ["Check-in state", e.checkin_state_id != null ? String(e.checkin_state_id) : "—"],
            ["Claim excerpt", e.excerpt || "—"],
            ["CI conclusion", e.ci_conclusion || "—"]
          );
          if (e.workflow || e.app) rows.push(["Workflow", e.workflow || e.app]);
          if (e.closed_by) rows.push(["Closed by", String(e.closed_by).replace(/_/g, " ")]);
          if (e.closing_checkin_state_id != null) rows.push(["Closing check-in", String(e.closing_checkin_state_id)]);
        }
        const head = e.head_sha || e.head_sha_at_observation || e.merge_commit_sha;
        if (head) rows.push(["Head SHA", head]);
        if (e.fingerprint) rows.push(["Fingerprint", e.fingerprint]);
        if (e.producer) rows.push(["Producer", e.producer]);
      }
    }
    return `<div class="panel-head" style="margin-bottom:var(--space-3)"><h2>${esc(title(e))}</h2></div>
      ${note ? `<p style="color:var(--ink-2);margin-bottom:var(--space-3)">${esc(note)}</p>` : ""}
      <dl class="tl-detail">${rows.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>`;
  }

  function skeleton() {
    const mount = $("#tl-mount");
    mount.innerHTML = `
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:var(--space-3)">
        <span id="tl-wins" style="display:flex;gap:6px"></span>
        <button type="button" class="theme-toggle" id="tl-sub" aria-pressed="true">hook observations</button>
        <label class="fresh" for="tl-filter" style="margin-left:var(--space-2)">filter</label>
        <input id="tl-filter" type="search" placeholder="agent label or id" autocomplete="off"
          style="font:inherit;font-size:var(--text-sm);padding:var(--space-1) var(--space-3);border:var(--hairline) solid var(--line-2);border-radius:var(--radius-pill);background:var(--surface);color:var(--ink);min-width:200px">
        <span class="spring"></span><span id="tl-src" class="src-badge"></span>
      </div>
      <div id="tl-counts" class="fresh" style="margin-bottom:var(--space-2)"></div>
      <div id="tl-note"></div>
      <div class="panel" style="padding:var(--space-2) 0 var(--space-3)"><div class="tl-scroll"><div class="tl-grid" id="tl-grid"></div></div>
        <div id="tl-more" style="padding:var(--space-3) var(--space-5) 0"></div></div>
      <div class="tl-legend" style="margin:var(--space-3) 0 var(--space-5)">
        <span><span class="tl-mk checkin proceed"><span class="tl-dot"></span></span>proceed</span>
        <span><span class="tl-mk checkin guide"><span class="tl-dot"></span></span>guide</span>
        <span><span class="tl-mk checkin pause"><span class="tl-dot"></span></span>pause</span>
        <span><span class="tl-mk checkin substrate"><span class="tl-dot"></span></span>hook observation</span>
        <span><span class="tl-mk outcome"><span class="tl-dot">✓</span></span>outcome passed</span>
        <span><span class="tl-mk outcome bad"><span class="tl-dot">✕</span></span>outcome failed</span>
        <span><span class="tl-mk knowledge"><span class="tl-dot"></span></span>finding shared</span>
        <span><span class="tl-mk lineage"><span class="tl-dot"></span></span>lineage (subagent or successor)</span>
        <span><span class="tl-mk lifecycle"><span class="tl-dot"></span></span>lifecycle</span>
        <span><span class="tl-mk external"><span class="tl-dot"></span></span>github event</span>
        <span><span class="tl-mk tools"><span class="tl-dot"></span></span>tool calls in a turn</span>
        <span><span class="tl-band pause"></span>paused</span>
        <span><span class="tl-band dialectic"></span>dialectic review</span>
      </div>
      <div class="panel" id="tl-detail" style="padding:var(--space-5)"></div>`;
    $("#tl-filter").addEventListener("input", (ev) => { state.filter = ev.target.value; body(); });
    $("#tl-sub").onclick = () => { state.includeSubstrate = !state.includeSubstrate; state.sel = null; load(); };
    $("#tl-grid").addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-k]");
      if (!b) return;
      state.sel = b.dataset.k;
      body();
    });
    built = true;
  }

  function body() {
    if (!MODEL) return;
    $("#tl-wins").innerHTML = WINDOWS.map((h) => `<button type="button" class="theme-toggle tl-win" data-h="${h}" aria-pressed="${h === state.hours}" style="${h === state.hours ? "border-color:var(--accent);color:var(--accent)" : ""}">${h}h</button>`).join("");
    document.querySelectorAll(".tl-win").forEach((b) => b.onclick = () => { state.hours = Number(b.dataset.h); state.sel = null; load(); });
    const subBtn = $("#tl-sub");
    subBtn.setAttribute("aria-pressed", String(state.includeSubstrate));
    subBtn.style.cssText = state.includeSubstrate ? "border-color:var(--accent);color:var(--accent)" : "";
    const src = $("#tl-src");
    src.className = "src-badge " + MODEL.source;
    src.textContent = MODEL.source;

    const grid = $("#tl-grid");
    const more = $("#tl-more");
    const note = $("#tl-note");
    if (MODEL.source === "unavailable") {
      $("#tl-counts").textContent = "";
      note.innerHTML = "";
      grid.innerHTML = `<p class="empty" style="padding:var(--space-4) var(--space-5)">Server not answering — timeline unavailable.</p>`;
      more.innerHTML = "";
      $("#tl-detail").innerHTML = detailHtml(null, {});
      return;
    }
    const view = buildRows(MODEL);
    const { matched, shown } = visibleRows(view.rows);
    const c = MODEL.counts || {};
    $("#tl-counts").textContent = `Last ${MODEL.hours}h · ${view.rows.length} agent${view.rows.length === 1 ? "" : "s"} · ${c.checkin || 0} check-ins · ${c.outcome || 0} outcomes · ${c.dialectic || 0} dialectic sessions · times UTC`;
    note.innerHTML = (MODEL.truncated || []).length
      ? `<div class="attn-band calm" style="margin-bottom:var(--space-3)"><span class="glyph">○</span><span>Only the newest ${esc(MODEL.limitPerKind || "")} rows of ${MODEL.truncated.map(esc).join(", ")} fit this window; earlier ones are not drawn. Choose a shorter window to see them all.</span></div>`
      : "";
    const ticks = [0, 1, 2, 3, 4, 5, 6].map((i) => {
      const at = view.start + (i / 6) * (view.end - view.start);
      return `<span class="tl-tick" style="left:${((i / 6) * 100).toFixed(3)}%">${i === 6 ? "now" : hhmm(at)}</span>`;
    }).join("");
    const axis = `<div class="tl-row tl-axis" style="border-top:0"><div class="tl-lab"><span class="eyebrow" style="margin:0">Agent</span></div><div class="tl-track">${ticks}</div></div>`;
    grid.innerHTML = view.rows.length
      ? axis + (shown.length ? shown.map((r) => rowHtml(r, view.labels)).join("") : `<p class="empty" style="padding:var(--space-4) var(--space-5)">No agent matches “${esc(state.filter)}”.</p>`)
      : `<p class="empty" style="padding:var(--space-4) var(--space-5)">No agent events in the last ${MODEL.hours}h.</p>`;
    more.innerHTML = matched.length > ROW_LIMIT
      ? `<button type="button" class="theme-toggle" id="tl-all">${state.showAll ? `show the ${ROW_LIMIT} most recent` : `show all ${matched.length} agents`}</button> <span class="fresh">${shown.length} of ${matched.length} shown, most recent first</span>`
      : "";
    const all = $("#tl-all");
    if (all) all.onclick = () => { state.showAll = !state.showAll; body(); };
    $("#tl-detail").innerHTML = detailHtml(BY_KEY[state.sel], view.labels);
  }

  // Only the newest request may render: switching 1h then 24h must not let a
  // slower 1h answer replace the 24h one.
  let seq = 0;
  async function load() {
    const mine = ++seq;
    const r = await DATA.timeline({ hours: state.hours, includeSubstrate: state.includeSubstrate });
    if (mine !== seq) return;
    MODEL = Object.assign({}, r.data, { source: r.source });
    if (!built || !$("#tl-filter")) skeleton();
    body();
  }

  // The live tick: refetch short windows only (see AUTO_MAX_HOURS).
  function refresh() {
    if (state.hours > AUTO_MAX_HOURS) return Promise.resolve();
    return load();
  }

  // Stream frames (app.html APPLY). Without this every /ws/eisv frame fell
  // through to the debounced full refetch, mostly for frames this tab never
  // shows (knowledge_read, identity_*, dashboard_*). Frames that can change
  // the view queue at most one refetch per LIVE_MIN_MS; everything is reported
  // handled so the shell's doorbell never refetches on top.
  const RELEVANT = /^(?:eisv_update$|lifecycle_|knowledge_write$|dialectic_|github\.)/;
  const LIVE_MIN_MS = 15000;
  let lastLive = 0;
  let liveTimer = null;
  function applyEvent(msg) {
    const type = msg && msg.type;
    if (!type || !RELEVANT.test(type) || state.hours > AUTO_MAX_HOURS || liveTimer) return true;
    const wait = Math.max(0, lastLive + LIVE_MIN_MS - Date.now());
    liveTimer = setTimeout(() => {
      liveTimer = null;
      if (document.hidden) return; // re-focus refreshes the active view
      lastLive = Date.now();
      refresh();
    }, wait);
    return true;
  }

  window.Timeline = { load, refresh, applyEvent };
})();
