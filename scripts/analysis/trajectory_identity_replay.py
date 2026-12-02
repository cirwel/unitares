"""Replay trajectory-identity similarity over stored genesis/current pairs.

Reads an export file and opens no database connection. Recomputes schema-1
lineage similarity under candidate fixes, one at a time and combined, and
reports distributions, threshold crossings and the trajectory-only trust tier.
Its "deployed" variant must match TrajectorySignature.similarity() exactly; the
last line reports mismatches.

Usage: trajectory_identity_replay.py <repo root> <pairs.jsonl>

The export query is in docs/analysis/trajectory-identity-replay-2026-11-29.md.
"""
import json
import math
import sys
from collections import Counter

sys.path.insert(0, sys.argv[1])
import src.trajectory_identity as ti  # noqa: E402

TS = ti.TrajectorySignature


def bhatt(mu1, c1, mu2, c2, eps):
    n = len(mu1)
    s_avg = [[(c1[i][j] + c2[i][j]) / 2 + (eps if i == j else 0) for j in range(n)] for i in range(n)]
    s1 = [[c1[i][j] + (eps if i == j else 0) for j in range(n)] for i in range(n)]
    s2 = [[c2[i][j] + (eps if i == j else 0) for j in range(n)] for i in range(n)]
    da, d1, d2 = ti._det(s_avg), ti._det(s1), ti._det(s2)
    if da <= 0 or d1 <= 0 or d2 <= 0:
        return math.exp(-2 * math.dist(mu1, mu2))
    inv = ti._inv(s_avg)
    if inv is None:
        return math.exp(-2 * math.dist(mu1, mu2))
    d = [a - b for a, b in zip(mu1, mu2)]
    m = sum(d[i] * inv[i][j] * d[j] for i in range(n) for j in range(n)) / 8
    return max(0.0, min(1.0, math.exp(-(m + 0.5 * math.log(da / math.sqrt(d1 * d2))))))


def cos01(v1, v2):
    if not v1 or not v2 or len(v1) != len(v2):
        return None
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 == 0 or n2 == 0:
        return None
    return (dot / (n1 * n2) + 1) / 2


def pref_vec(p1, p2):
    """Π vector: explicit 'vector' if both carry one, else task-type distribution over the union of keys."""
    if p1.get("vector") and p2.get("vector"):
        return p1["vector"], p2["vector"]
    t1, t2 = p1.get("task_type_distribution") or {}, p2.get("task_type_distribution") or {}
    if not t1 or not t2:
        return None, None
    keys = sorted(set(t1) | set(t2))
    return [t1.get(k, 0.0) for k in keys], [t2.get(k, 0.0) for k in keys]


def synthesized(sig):
    return (sig.relational or {}).get("agent_type") == "non_embodied"


def sim(c, g, *, eps=1e-6, pi=False, beta_alias=False, eta=False, rho=True):
    parts = []
    if pi:
        v1, v2 = pref_vec(c.preferences or {}, g.preferences or {})
        s = cos01(v1, v2)
        if s is not None:
            parts.append((s, 0.15))
    else:
        s = cos01((c.preferences or {}).get("vector"), (g.preferences or {}).get("vector"))
        if s is not None:
            parts.append((s, 0.15))
    bv1, bv2 = (c.beliefs or {}).get("values"), (g.beliefs or {}).get("values")
    aliased = (
        c.attractor and g.attractor
        and bv1 == c.attractor.get("center") and bv2 == g.attractor.get("center")
    )
    if not (beta_alias and aliased):
        s = cos01(bv1, bv2)
        if s is not None:
            parts.append((s, 0.15))
    if c.attractor and g.attractor:
        c1, c2 = c.attractor.get("center") or [], g.attractor.get("center") or []
        if c1 and c2 and len(c1) == len(c2):
            k1, k2 = c.attractor.get("covariance"), g.attractor.get("covariance")
            if k1 and k2 and len(k1) == len(c1) and len(k2) == len(c2):
                parts.append((bhatt(c1, k1, c2, k2, eps), 0.25))
            else:
                parts.append((math.exp(-2 * math.dist(c1, c2)), 0.25))
    coh_derived = synthesized(c) and synthesized(g)
    if rho or not coh_derived:
        t1, t2 = (c.recovery or {}).get("tau_estimate"), (g.recovery or {}).get("tau_estimate")
        if t1 and t2 and t1 > 0 and t2 > 0:
            parts.append((math.exp(-abs(math.log(t1 / t2))), 0.20))
    r1, r2 = (c.relational or {}).get("valence_tendency"), (g.relational or {}).get("valence_tendency")
    if r1 is not None and r2 is not None:
        parts.append((max(0.0, 1 - abs(r1 - r2) / 2), 0.10))
    if eta and c.homeostatic and g.homeostatic:
        parts.append((ti.homeostatic_similarity(c.homeostatic, g.homeostatic), 0.15))
    if not parts:
        return 0.5
    return sum(s * w for s, w in parts) / sum(w for _, w in parts)


VARIANTS = {
    "pre_change (eta weighted)": {"eta": True},
    "library (eta unweighted)": {},
    "single_eps": {"eps": 0.0},
    "pi_task_types": {"pi": True},
    "beta_alias_dropped": {"beta_alias": True},
    "rho_coherence_excluded": {"rho": False},
    "all_structural(pi,beta,eps)": {"eps": 0.0, "pi": True, "beta_alias": True},
    "all+rho_excluded": {"eps": 0.0, "pi": True, "beta_alias": True, "rho": False},
}


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]


def tier(meta_tt, gen, cur, s, *, gated=True):
    """Trajectory-only trust tier with lineage forced to ``s``.

    ``gated=True`` applies the pre-change rule (lineage always gates);
    ``gated=False`` applies the library's current rule (schema-1 lineage
    between server-made signatures gates nothing).
    """
    md = {"trajectory_genesis": gen, "trajectory_current": cur, "trust_tier": meta_tt or {}}
    orig_sim, orig_assess = TS.similarity, ti.assess_lineage
    TS.similarity = lambda self, other: s  # noqa: E731
    if gated:
        ti.assess_lineage = lambda c, g: {"similarity": s, "comparable": True, "reason": None, "gates": True}  # noqa: E731
    try:
        return ti.compute_trust_tier(md)["tier"]
    finally:
        TS.similarity, ti.assess_lineage = orig_sim, orig_assess

rows = []
for line in open(sys.argv[2]):
    r = json.loads(line)
    if not r.get("genesis") or not r.get("current"):
        continue
    g, c = TS.from_dict(r["genesis"]), TS.from_dict(r["current"])
    if not (g.attractor or (g.beliefs or {}).get("values")):
        continue
    rows.append((r, g, c))

print(f"pairs with genesis+current and comparable data: n={len(rows)}")
print(f"  synthesized (non_embodied) both sides: {sum(synthesized(g) and synthesized(c) for _, g, c in rows)}")
print(f"  carry preferences.vector both sides: {sum(bool((g.preferences or {}).get('vector')) and bool((c.preferences or {}).get('vector')) for _, g, c in rows)}")
print(f"  carry task_type_distribution both sides: {sum(bool((g.preferences or {}).get('task_type_distribution')) and bool((c.preferences or {}).get('task_type_distribution')) for _, g, c in rows)}")
print(f"  beta values == attractor center both sides: {sum(bool(g.attractor and c.attractor and (g.beliefs or {}).get('values') == g.attractor.get('center') and (c.beliefs or {}).get('values') == c.attractor.get('center')) for _, g, c in rows)}")
taus = Counter(((g.recovery or {}).get("tau_estimate"), (c.recovery or {}).get("tau_estimate")) for _, g, c in rows)
print(f"  tau pairs, top: {taus.most_common(3)}")

# alpha diagnostics: centre drift in units of the attractor's own spread
zs = []
for _, g, c in rows:
    if g.attractor and c.attractor and g.attractor.get("covariance") and c.attractor.get("covariance"):
        cg, cc = g.attractor["center"], c.attractor["center"]
        var = [(g.attractor["covariance"][i][i] + c.attractor["covariance"][i][i]) / 2 for i in range(4)]
        zs.append(max(abs(a - b) / math.sqrt(v) for a, b, v in zip(cg, cc, var)))
if zs:
    print(f"  alpha: max per-axis centre drift in pooled-sd units, n={len(zs)} p10={q(zs,.1):.1f} p50={q(zs,.5):.1f} p90={q(zs,.9):.1f}")

bins = [(0, 50), (50, 200), (200, 1000), (1000, 10**9)]
print()
print("tiers below use the pre-change rule (lineage gates), to isolate each variant's effect")
print(f"{'variant':34} {'p10':>6} {'p50':>6} {'p90':>6} {'<0.6':>5} {'<0.7':>5} {'tier0/1/2/3 (traj-only)':>24} {'tier moves':>10}")
base_t = None
for name, kw in VARIANTS.items():
    sims, tiers = [], []
    for r, g, c in rows:
        s = sim(c, g, **kw)
        sims.append(s)
        tiers.append(tier(r.get("trust_tier"), r["genesis"], r["current"], round(s, 4)))
    if base_t is None:
        base_t = tiers
    tc = Counter(tiers)
    moves = sum(a != b for a, b in zip(base_t, tiers))
    print(f"{name:34} {q(sims,.1):6.3f} {q(sims,.5):6.3f} {q(sims,.9):6.3f} {sum(s<0.6 for s in sims):5d} {sum(s<0.7 for s in sims):5d} "
          f"{tc[0]:>5}/{tc[1]}/{tc[2]}/{tc[3]:<10} {moves:>10}")
    by = []
    for lo, hi in bins:
        sub = [s for (r, g, c), s in zip(rows, sims) if lo <= (c.observation_count or 0) < hi]
        by.append(f"obs[{lo},{hi if hi < 10**9 else 'inf'}): n={len(sub)} p50={q(sub,.5):.3f}" if sub else f"obs[{lo},..): n=0")
    print("    " + " | ".join(by))

# this change's rule: schema-1 lineage between server-made signatures gates nothing
before = Counter(); after = Counter(); moved = Counter()
for r, g, c in rows:
    s_lib = round(c.similarity(g), 4)
    a = tier(r.get("trust_tier"), r["genesis"], r["current"], s_lib, gated=True)
    b = tier(r.get("trust_tier"), r["genesis"], r["current"], s_lib, gated=False)
    before[a] += 1; after[b] += 1
    if a != b:
        moved[(a, b)] += 1
print(f"\nthis change, trajectory-only tiers 0/1/2/3: before {before[0]}/{before[1]}/{before[2]}/{before[3]}"
      f" -> after {after[0]}/{after[1]}/{after[2]}/{after[3]}; moves {dict(moved)}")

# the "library" variant must match TrajectorySignature.similarity() exactly
mism = sum(abs(sim(c, g) - c.similarity(g)) > 1e-12 for _, g, c in rows)
print(f"\nreplay 'library' vs TrajectorySignature.similarity(): mismatches={mism}")

# mature pairs: the window spread against the genesis-to-current move
print("\npairs with current observation_count >= 200 (window sd vs centre move):")
mature = []
for r, g, c in rows:
    if (c.observation_count or 0) < 200 or not (g.attractor and c.attractor):
        continue
    gc, cc = g.attractor.get("covariance"), c.attractor.get("covariance")
    if not (gc and cc):
        continue
    move = math.dist(g.attractor["center"], c.attractor["center"])
    sd = max(math.sqrt(cc[i][i]) for i in range(4))
    alpha = ti.bhattacharyya_similarity(c.attractor["center"], cc, g.attractor["center"], gc)
    mature.append((move, sd, alpha, (r.get("genesis_at") or "")[:10]))
for move, sd, alpha, at in sorted(mature, reverse=True):
    print(f"  move={move:.4f} max window sd={sd:.4f} move/sd={move / sd:6.1f} alpha={alpha:.3g} genesis={at}")
print(f"  n={len(mature)}, alpha < 0.01: {sum(a < 0.01 for _, _, a, _ in mature)}")
