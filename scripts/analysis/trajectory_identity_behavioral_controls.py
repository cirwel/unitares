"""Controls for the schema-2 behavioral lineage statistic.

Reads an export file and opens no database connection. For each identity, the
input is its sequence of behavioral readings per axis within one instrument
era (an axis listed in ``unread`` on a row is dropped for that row, matching
the estimator's own history). It reports:

1. a no-drift control: two adjacent windows of one agent, scored by the
   window-variance Bhattacharyya (schema 1's method) and by the shipped
   statistic (``operating_point_similarity``: the move in the window mean
   scaled by the agent's long-run spread, floored at MIN_MEANINGFUL_EISV_STD);
2. a positive control: genesis of agent A against the current window of
   agent B, against the same agent's own genesis, with P(same > cross);
3. a lag check: same-agent score by the number of windows between them.

Usage: trajectory_identity_behavioral_controls.py <repo root> <readings.jsonl>

The export query is in docs/analysis/trajectory-identity-replay-2026-11-29.md.
"""
import collections
import json
import math
import sys

sys.path.insert(0, sys.argv[1])
from src.behavioral_trajectory import V2_WINDOW as W  # noqa: E402
from src.trajectory_identity import bhattacharyya_similarity, operating_point_similarity  # noqa: E402

AXES = "EISV"
seqs = collections.defaultdict(lambda: {k: [] for k in AXES})
for line in open(sys.argv[2]):
    if not line.startswith("{"):
        continue
    r = json.loads(line)
    unread = set(r.get("unread") or [])
    for axis, key in zip(AXES, "bisv"):
        v = r.get(key)
        if v is not None and axis not in unread:
            seqs[r["id"]][axis].append(float(v))


def mean(x):
    return sum(x) / len(x)


def sd(x):
    m = mean(x)
    return math.sqrt(sum((y - m) ** 2 for y in x) / len(x))


def axes_of(window, spread):
    out = {}
    for k in AXES:
        if len(window[k]) >= 5:
            out[k] = {"mean": mean(window[k])}
            if spread.get(k):
                out[k]["long_run_sd"] = spread[k]
    return out


def shipped(cur, gen, spread):
    return operating_point_similarity(axes_of(cur, spread), axes_of(gen, spread))


def window_variance(cur, gen):
    d, n = 0.0, 0
    for k in AXES:
        if len(cur[k]) >= 5 and len(gen[k]) >= 5:
            b = bhattacharyya_similarity([mean(cur[k])], [[sd(cur[k]) ** 2 + 1e-6]],
                                         [mean(gen[k])], [[sd(gen[k]) ** 2 + 1e-6]])
            d += -math.log(max(b, 1e-300))
            n += 1
    return math.exp(-d) if n else None


def win(s, a, b):
    return {k: s[k][a:b] for k in AXES}


def long_run(s, upto):
    """Spread from readings before index ``upto`` (no peeking at the compared
    window or anything after it). A negative ``upto`` counts from the end."""
    out = {}
    for k in AXES:
        v = s[k][:upto]
        if len(v) >= 2 * W and sd(v) > 0:
            out[k] = sd(v)
    return out


def q(x, p):
    x = sorted(v for v in x if v is not None)
    return x[int(p * (len(x) - 1))] if x else float("nan")


ids = [i for i, s in seqs.items() if min(len(s["E"]), len(s["S"])) >= 2 * W]
print(f"identities with >= {2 * W} E and S readings: {len(ids)}")

wv, sh = [], []
for i in ids:
    s = seqs[i]
    adj_a, adj_b = win(s, -2 * W, -W), win(s, -W, None)
    wv.append(window_variance(adj_b, adj_a))
    sh.append(shipped(adj_b, adj_a, long_run(s, -W)))
print("1. no-drift control, adjacent windows of one agent:")
print(f"   window variance: p50 {q(wv, .5):.3f}, below 0.6: {sum(x < .6 for x in wv if x is not None)} of {len(wv)}")
scored = [x for x in sh if x is not None]
print(f"   shipped statistic: p50 {q(scored, .5):.3f}, below 0.6: {sum(x < .6 for x in scored)} of {len(scored)} scored"
      f" ({len(sh) - len(scored)} without enough earlier readings for a spread)")

same, cross = [], []
for b in ids:
    sb = seqs[b]
    spread = long_run(sb, -W)
    cur = win(sb, -W, None)
    same.append(shipped(cur, win(sb, 0, W), spread))
    for a in ids:
        if a != b:
            cross.append(shipped(cur, win(seqs[a], 0, W), spread))
same = [x for x in same if x is not None]
cross = [x for x in cross if x is not None]
if same and cross:
    p = sum((x > y) + 0.5 * (x == y) for x in same for y in cross) / (len(same) * len(cross))
    print("2. positive control, first window vs last window:")
    print(f"   same agent: n={len(same)} p50 {q(same, .5):.3f}")
    print(f"   cross agent: n={len(cross)} p50 {q(cross, .5):.3f} p90 {q(cross, .9):.3f}")
    print(f"   P(same > cross) = {p:.2f}")

print("3. same-agent score by lag (windows apart):")
for lag in (1, 2, 4, 8, 16):
    vals = []
    for b in ids:
        sb = seqs[b]
        n = min(len(sb["E"]), len(sb["S"]))
        for start in range(0, n - (lag + 1) * W, 4 * W):
            # spread from readings before the later (compared) window only
            spread = long_run(sb, start + lag * W)
            vals.append(shipped(win(sb, start + lag * W, start + (lag + 1) * W), win(sb, start, start + W), spread))
    vals = [v for v in vals if v is not None]
    if vals:
        print(f"   lag {lag:>2}: n={len(vals)} p50 {q(vals, .5):.3f}")
