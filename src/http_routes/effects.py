"""Governed-effect endpoints: /v1/effect-grant and /v1/effect-veto.

Split out of src/http_api.py (see that module for route registration).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time

from starlette.responses import JSONResponse


from src.logging_utils import get_logger

from src.http_routes import access
from src.services.http_request_parser import (
    MAX_HTTP_SMALL_JSON_BODY,
    HttpToolRequestError,
    read_bounded_json_body,
)

logger = get_logger(__name__)


async def http_effect_grant(request):
    """POST /v1/effect-grant — mint a single-use, content-bound effect grant.

    Phase 1 of effect-binding (governed-effect-effect-binding-v0 §4-B / #1075).
    A proposer calls this BEFORE submitting an effect to the lease plane: it
    presents its continuity_token plus the effect's content fields; gov-mcp
    re-certifies the token to ``strong`` (the §7 path) and, if strong, mints a
    ``gnt.v1`` grant bound to (aid, payload_sha256, surface, custody_mode,
    idempotency_key, nonce, exp). The proposer then carries the grant in the
    effect envelope's ``proposer`` object; the lease plane forwards it to
    ``/v1/effect-veto``, which verifies it covers THIS exact effect (a later
    slice).

    Closes T1 (retarget) + the grant-only slice of T2 (replay) — NOT T3 (a
    bearer+token holder can still mint grants for effects it authors). See the
    design's threat model.

    INERT by default: gated on ``UNITARES_GOVERNED_EFFECT_BINDING``; off → 501.
    Nothing forwards or verifies the grant yet (wiring is a later slice).

    Request:  ``{"proposer_agent_uuid", "proposer_continuity_token",
                 "payload_sha256", "surface", "custody_mode",
                 "idempotency_key", "ttl_seconds"?}``
    Response: ``{"ok": true, "grant": "gnt.v1...."}`` — the grant is issued TO
              the caller (like onboard's continuity_token); never logged.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    # Inert unless explicitly enabled. Fail-closed: off → not implemented, so a
    # premature caller is refused rather than silently issued a grant nothing
    # verifies yet. Minting opens when the global flag OR any per-type flag is
    # set (#1252 item 2): during a staged rollout producers must be able to
    # mint before every type enforces.
    if not _binding_mint_enabled():
        return JSONResponse(
            {"ok": False, "error": "binding_not_enabled",
             "detail": "effect-binding grant minting is disabled (Phase 1, inert)"},
            status_code=501,
        )

    try:
        body = await read_bounded_json_body(request, MAX_HTTP_SMALL_JSON_BODY)
    except HttpToolRequestError as exc:
        return JSONResponse(exc.payload, status_code=exc.status_code)
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    proposer = body.get("proposer_agent_uuid") or body.get("agent_id")
    fields = {
        "proposer_agent_uuid": proposer,
        "payload_sha256": body.get("payload_sha256"),
        "surface": body.get("surface"),
        "custody_mode": body.get("custody_mode"),
        "idempotency_key": body.get("idempotency_key"),
    }
    missing = [k for k, v in fields.items() if not (isinstance(v, str) and v)]
    if missing:
        return JSONResponse(
            {"ok": False, "error": "schema_invalid",
             "detail": f"required string fields missing: {', '.join(missing)}"},
            status_code=422,
        )

    # A grant is only minted for a proposer that re-certifies as a STRONG
    # identity — the same §7 gate the veto enforces (the grant asserts
    # aid=proposer). Fail-closed: no/invalid/expired/mismatched token → no
    # grant. The token is consumed for verification only, never logged.
    from src.mcp_handlers.identity.session import recertify_strong_tier
    if not recertify_strong_tier(body.get("proposer_continuity_token"), proposer):
        return JSONResponse(
            {"ok": False, "error": "tier_recert_failed",
             "detail": "proposer did not re-certify as a strong identity"},
            status_code=403,
        )

    # Optional caller TTL; the primitive clamps it to [floor, ceiling]. Default
    # applies if absent or unparseable.
    mint_kwargs = {}
    ttl_raw = body.get("ttl_seconds")
    if ttl_raw is not None:
        try:
            mint_kwargs["ttl_seconds"] = int(ttl_raw)
        except (TypeError, ValueError):
            pass

    from src.effect_grant import mint_effect_grant
    grant = mint_effect_grant(
        aid=proposer,
        payload_sha256=fields["payload_sha256"],
        surface=fields["surface"],
        custody_mode=fields["custody_mode"],
        idempotency_key=fields["idempotency_key"],
        **mint_kwargs,
    )
    if not grant:
        # No HMAC secret configured — cannot mint. Fail closed.
        return JSONResponse(
            {"ok": False, "error": "grant_mint_unavailable",
             "detail": "no signing secret configured"},
            status_code=503,
        )

    return JSONResponse({"ok": True, "grant": grant})


_BINDING_FLAG = "UNITARES_GOVERNED_EFFECT_BINDING"


def _binding_enforced(effect_type) -> bool:
    """Return whether effect binding is enabled for this type; unset is off. (#1252 item 2)

    The global ``UNITARES_GOVERNED_EFFECT_BINDING`` enforces every type at
    once — flipping it requires every producer to be minting simultaneously.
    Per-type flags (``UNITARES_GOVERNED_EFFECT_BINDING_FILE_WRITE``,
    ``.._AGENT_SPAWN``, derived generically from the forwarded effect_type)
    stage the rollout: enforce+prove file_write first while agent_spawn's
    ad-hoc producers stay unbound. The effect_type here is the one the lease
    plane forwards in the veto body (trusted loopback forwarder, always set
    by its validated envelope) — a missing type under per-type staging is
    simply not yet enforced; the global flag remains the blanket lockdown.
    """
    if access._http_bool(os.getenv(_BINDING_FLAG)):
        return True
    if not isinstance(effect_type, str) or not effect_type:
        return False
    suffix = "".join(c if c.isalnum() else "_" for c in effect_type).upper()
    return access._http_bool(os.getenv(f"{_BINDING_FLAG}_{suffix}"))


def _binding_mint_enabled() -> bool:
    """Grant minting opens when the global OR any per-type flag is set."""
    if access._http_bool(os.getenv(_BINDING_FLAG)):
        return True
    prefix = _BINDING_FLAG + "_"
    return any(k.startswith(prefix) and access._http_bool(v) for k, v in os.environ.items())


async def _check_effect_binding(body: dict, proposer: str):
    """§8 effect-binding: verify the forwarded grant covers THIS effect, then
    consume its nonce exactly once (#1075 Phase 1). Returns (binding_ok, reason).

    Called only when UNITARES_GOVERNED_EFFECT_BINDING is on. Fail-closed: a
    missing/invalid/expired/mismatched grant, a replayed nonce, or a store error
    → (False, reason). On a valid grant the nonce is consumed atomically
    (INSERT ... ON CONFLICT DO NOTHING in one statement — no SELECT-then-INSERT
    TOCTOU); a second presentation of the same grant finds the row present →
    replay → vetoed. The grant is a credential: verified transiently, never
    logged.
    """
    grant = body.get("proposer_effect_grant")
    if not grant or not isinstance(grant, str):
        return False, "binding_absent"
    from src.effect_grant import verify_effect_grant
    v = verify_effect_grant(
        grant,
        aid=proposer,
        payload_sha256=str(body.get("payload_sha256") or ""),
        surface=str(body.get("surface") or ""),
        custody_mode=str(body.get("custody_mode") or ""),
        idempotency_key=str(body.get("idempotency_key") or ""),
    )
    if not v.ok:
        return False, f"binding_{v.reason}"
    if v.nonce == _PURGE_WATERMARK_KEY:
        return False, "binding_bad_nonce"
    try:
        from src.db import get_db
        db = get_db()
        async with db.acquire() as conn:
            result = await _consume_nonce(conn, v.nonce, v.exp)
    except Exception as e:  # noqa: BLE001 — store failure → fail closed
        logger.warning("effect-binding nonce consume failed: %s", e)
        return False, "binding_store_unavailable"
    # asyncpg returns a command tag like "INSERT 0 1" (1 row) or "INSERT 0 0".
    if str(result).split()[-1] != "1":
        return False, "binding_replayed"
    _schedule_nonce_purge(db)
    return True, None


# Nonce-ledger retention (migration 054): a row must outlive its grant's exp.
# A row is purged only once its grant has been expired, on the verifier's own
# clock (src.effect_grant.grant_clock), for longer than the retention margin:
# one maximum grant lifetime plus the iat skew tolerance. The cutoff is computed
# in Python and passed to SQL; the database's now() is never compared, so a
# database clock ahead of or behind the verifier cannot purge a nonce whose
# grant still verifies. Rows with a grant_exp in the future are always kept:
# such a grant can verify again until it expires.
#
# The purge never runs on the veto's request path: the lease plane's veto call
# has a short client timeout, and the nonce is already consumed, so a slow purge
# there would turn an allowed effect into a vetoed one that cannot be retried.
# It runs as one background task at a time, skips rows another transaction has
# locked, and is bounded by a lock timeout, a statement timeout and a deadline.
#
# Deleting a row must not depend on the clock staying where it was. If the
# verifier's clock is later set back to before a purged grant's exp, that grant
# verifies again and its row is gone. Each purge therefore records, in the
# reserved row _PURGE_WATERMARK_KEY, the latest grant_exp it has deleted, and
# a consume refuses any grant whose exp is not after that watermark. Every
# deleted row has a grant_exp at or before the watermark and every row after it
# is kept, so a consumed grant is refused on any clock: by its own row, or by
# the watermark. A fresh grant minted while the clock is set back that far is
# refused too, until the clock passes the watermark again.
_PURGE_WATERMARK_KEY = "purge-watermark:v1"
_NONCE_PURGE_BATCH = 1000
_NONCE_PURGE_INTERVAL_SECONDS = 60.0
_NONCE_PURGE_LOCK_TIMEOUT_MS = 500
_NONCE_PURGE_STATEMENT_TIMEOUT_MS = 2000
_NONCE_PURGE_DEADLINE_SECONDS = 5.0
_last_nonce_purge = 0.0
_nonce_purge_task: asyncio.Task | None = None


async def _purge_consumed_nonces(conn, now: int | None = None) -> None:
    """Delete one bounded batch of nonce rows whose grants can no longer verify.

    ``now`` defaults to the verifier's clock; tests pass it explicitly.
    """
    from src.effect_grant import (
        GRANT_CLOCK_SKEW_SECONDS,
        MAX_GRANT_TTL_SECONDS,
        grant_clock,
    )

    app_now = grant_clock() if now is None else int(now)
    cutoff = app_now - int(MAX_GRANT_TTL_SECONDS) - int(GRANT_CLOCK_SKEW_SECONDS)
    async with conn.transaction():
        await conn.execute(
            f"SET LOCAL lock_timeout = '{int(_NONCE_PURGE_LOCK_TIMEOUT_MS)}ms'"
        )
        await conn.execute(
            f"SET LOCAL statement_timeout = '{int(_NONCE_PURGE_STATEMENT_TIMEOUT_MS)}ms'"
        )
        await conn.execute(
            f"""
            WITH gone AS (
                DELETE FROM effects.consumed_nonces
                WHERE nonce IN (
                    SELECT nonce FROM effects.consumed_nonces
                    WHERE grant_exp < to_timestamp($1) AND nonce <> $2
                    LIMIT {int(_NONCE_PURGE_BATCH)}
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING grant_exp
            )
            INSERT INTO effects.consumed_nonces (nonce, grant_exp)
            SELECT $2, max(grant_exp) FROM gone HAVING count(*) > 0
            ON CONFLICT (nonce) DO UPDATE
                SET grant_exp = GREATEST(
                    effects.consumed_nonces.grant_exp, EXCLUDED.grant_exp
                )
            """,
            cutoff,
            _PURGE_WATERMARK_KEY,
        )


async def _consume_nonce(conn, nonce: str, exp: int) -> str:
    """Record a grant's nonce as used; return the command tag.

    ``INSERT 0 1`` means first use. ``INSERT 0 0`` means the nonce is already
    in the ledger, or the grant expired no later than the purge watermark, so
    a purged earlier use cannot be ruled out.

    The insert and its watermark check are one statement, but that is not
    enough against a purge in flight. A purge that has deleted this nonce and
    not yet committed leaves the insert waiting on the deleted row; once the
    purge commits, the insert goes through, judged against the watermark the
    statement read before the purge. So a successful insert is checked again
    in a new statement, which reads the committed watermark: a purge that
    freed this nonce has committed by then, since the insert waited for it.
    """
    result = await conn.execute(
        """
        INSERT INTO effects.consumed_nonces (nonce, grant_exp)
        SELECT $1, to_timestamp($2)
        WHERE NOT EXISTS (
            SELECT 1 FROM effects.consumed_nonces
            WHERE nonce = $3 AND grant_exp >= to_timestamp($2)
        )
        ON CONFLICT (nonce) DO NOTHING
        """,
        nonce, int(exp), _PURGE_WATERMARK_KEY,
    )
    if str(result).split()[-1] == "1" and await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM effects.consumed_nonces
            WHERE nonce = $1 AND grant_exp >= to_timestamp($2)
        )
        """,
        _PURGE_WATERMARK_KEY, int(exp),
    ):
        return "INSERT 0 0"
    return result


async def _run_nonce_purge(db) -> None:
    """One bounded purge pass; failures and timeouts are logged, never raised."""
    try:
        async with asyncio.timeout(_NONCE_PURGE_DEADLINE_SECONDS):
            async with db.acquire() as conn:
                await _purge_consumed_nonces(conn)
    except Exception as e:  # noqa: BLE001 — cleanup only; the nonce is already consumed
        logger.warning("effect-binding nonce purge failed: %s", e)


def _schedule_nonce_purge(db) -> None:
    """Start a rate-limited background purge; return at once, whatever happens.

    At most one purge is in flight. Nothing here awaits the database, so the
    veto response is never delayed or failed by cleanup.
    """
    global _last_nonce_purge, _nonce_purge_task
    now = time.monotonic()
    if now - _last_nonce_purge < _NONCE_PURGE_INTERVAL_SECONDS:
        return
    if _nonce_purge_task is not None and not _nonce_purge_task.done():
        return
    _last_nonce_purge = now
    try:
        _nonce_purge_task = asyncio.get_running_loop().create_task(_run_nonce_purge(db))
    except Exception as e:  # noqa: BLE001 — scheduling cleanup must not fail the veto
        logger.warning("effect-binding nonce purge not scheduled: %s", e)


# Identity lifecycle states that may not commit a governed effect. A pause holds
# governed writes; archived/disabled/deleted identities are retired.
_INACTIVE_IDENTITY_STATUSES = frozenset({"archived", "disabled", "deleted", "paused"})
_MAX_VETO_AUDIT_LABEL_LEN = 128
_EFFECT_VETO_AUDIT_TIMEOUT_S = 0.25
_CREDENTIAL_MARKER_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])v1\.[A-Za-z0-9_\-]{6,}|(?<![A-Za-z0-9])gnt\.v1\.|"
    r"agent-[0-9a-f]{8}-[0-9a-f]{3}-[a-z2-7]{20}|\bbearer\s+|(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,})"
)
_SAFE_PROPOSER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@\-]{0,127}$")


def _safe_audit_proposer_id(proposer: str) -> str:
    """Return a credential-safe proposer identifier for logs and ``audit.events``.

    If a buggy caller misroutes a continuity token (``v1....``), grant
    (``gnt.v1....``), keyed ``client_session_id`` (``agent-<uuid12>-<tag>``),
    or bearer header into ``proposer_agent_uuid`` / ``agent_id``, replace it
    with a non-invertible prefix digest so credentials never reach logs or
    audit storage (Invariant 7).
    """
    cleaned = proposer.strip()
    if (
        cleaned
        and not _CREDENTIAL_MARKER_RE.search(cleaned)
        and _SAFE_PROPOSER_ID_RE.fullmatch(cleaned)
    ):
        try:
            from src.report_excerpt import scrub_credentials_with_counts

            _, counts = scrub_credentials_with_counts(cleaned)
            if not counts:
                return cleaned
        except Exception:
            return cleaned
    digest = hashlib.sha256(proposer.encode("utf-8", "replace")).hexdigest()[:12]
    return f"redacted_invalid_id:{digest}"


def _bounded_veto_audit_label(value: object) -> str | None:
    """Sanitize optional surface/effect_type strings for best-effort audit logging.

    Refuses oversized strings, control characters, and token/credential-shaped
    substrings (``v1.``, ``gnt.v1.``, keyed ``agent-*-*`` session IDs,
    ``Bearer``, or ``scrub_credentials_with_counts`` hits) to uphold Invariant 7.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _MAX_VETO_AUDIT_LABEL_LEN:
        return None
    if _CREDENTIAL_MARKER_RE.search(cleaned) or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
    ):
        return None
    try:
        from src.report_excerpt import scrub_credentials_with_counts

        _, counts = scrub_credentials_with_counts(cleaned)
        if counts:
            return None
    except Exception:
        pass
    return cleaned


async def _record_effect_veto_audit(
    *,
    proposer: str,
    surface: object,
    effect_type: object,
    vetoed: bool,
    state_present: bool,
    identity_status: str | None,
    verdict: str | None,
    action: str | None,
    risk_score: object,
    tier: str,
    tier_ok: bool,
    binding_enforced: bool,
    binding_ok: bool,
    posture: str,
    verdict_advisory: bool,
    reason: str | None,
) -> None:
    """Best-effort, deadline-bounded append of an ``effect_veto`` receipt.

    Bounded by ``_EFFECT_VETO_AUDIT_TIMEOUT_S`` so a slow audit partition after
    grant-nonce consumption cannot stall the lease plane past its client
    timeout. ``proposer_continuity_token`` is excluded and ``proposer`` is
    scrubbed before persistence and logging (Invariant 7).
    """
    safe_proposer = _safe_audit_proposer_id(proposer)
    try:
        from src.audit_db import append_audit_event_async

        ok = await asyncio.wait_for(
            append_audit_event_async(
                {
                    "event_type": "effect_veto",
                    "agent_id": safe_proposer,
                    "confidence": 1.0,
                    "details": {
                        "proposer_agent_uuid": safe_proposer,
                        "proposer_id_redacted": safe_proposer != proposer.strip(),
                        "surface": _bounded_veto_audit_label(surface),
                        "effect_type": _bounded_veto_audit_label(effect_type),
                        "vetoed": bool(vetoed),
                        "state_present": bool(state_present),
                        "identity_status": identity_status,
                        "verdict": verdict,
                        "action": action,
                        "risk_score": risk_score,
                        "tier": tier,
                        "tier_ok": bool(tier_ok),
                        "binding_enforced": bool(binding_enforced),
                        "binding_ok": bool(binding_ok),
                        "posture": posture,
                        "verdict_advisory": bool(verdict_advisory),
                        "reason": reason,
                    },
                }
            ),
            timeout=_EFFECT_VETO_AUDIT_TIMEOUT_S,
        )
        if not ok:
            logger.warning(
                "effect-veto audit append returned False for %s", safe_proposer
            )
    except Exception as exc:  # noqa: BLE001 — audit append must not stall or 500 a computed veto
        logger.warning(
            "effect-veto audit append failed for %s: %s", safe_proposer, exc
        )


async def http_effect_veto(request):
    """POST /v1/effect-veto — governance veto for a proposed governed effect.

    The lease plane calls this BEFORE committing an ``execute`` agent_spawn
    (governed-effect-plane-v0 §6 + §7). Two independent gates compose; either
    trips the veto:

      §6 (verdict) — reads the proposer's DURABLE last-decided governance
      posture (``verdict``/``action`` from the latest
      ``core.agent_state.state_json``) and vetoes a flagged proposer:
      a pause/block action (∉ {approve, guide}), or, under the ``enforce``
      policy-actuation posture only, verdict ``high-risk``. Under the default
      ``observe`` posture the verdict is advice: the posture rewrites the
      decision but never the stored verdict, and before warm-up that verdict
      comes from a cold-start prior over the agent's own reported confidence
      and complexity, so honouring it here would let a self-report refuse a spawn or write
      that observe promises it cannot. The verdict is still returned, with
      ``verdict_advisory: true`` when it would have vetoed under enforce
      (operator delegation 2026-11-28, council + cross-family consult).

      §7 (tier) — re-certifies the proposer's IDENTITY tier as ``strong`` from
      a forwarded ``proposer_continuity_token`` (HMAC + expiry, aid==proposer),
      WITHOUT a fresh transport resolution. A proposer that does not
      re-certify as strong is vetoed. This gate applies on EVERY path,
      including the unknown-proposer branch §6 alone fails open.

      §6b (lifecycle) — vetoes a proposer whose ``core.identities.status`` is
      archived, disabled, deleted or paused. Archival does not revoke
      continuity tokens, so without this an archived identity with a clean
      last check-in passes §6/§7 until its token expires.

    Policy:
      * VETO   §6 flagged  OR  §6b inactive  OR  §7 not strong (no/invalid/expired/mismatched token)
      * ALLOW  approve/guide  AND  active status  AND  strong-tier re-cert,
               with verdict safe/caution (any verdict, including high-risk,
               under ``observe``; high-risk then returns ``verdict_advisory``)
      * UNKNOWN proposer (no governance state) → §6 fails OPEN, but §7 still
        applies: allowed only if the token re-certifies strong (a strong,
        never-flagged identity may spawn; a weak/unverified one may not).
      * DB error → 503 so the CALLER fails closed (can't confirm safety).

    The ``proposer_continuity_token`` is a credential: verified transiently,
    never read into the DB query, the response body, or any log line
    (Invariant 7).

    Request:  ``{"proposer_agent_uuid": "...", "proposer_continuity_token": "v1...",
                 "surface": "...", "effect_type": "..."}``
    Response: ``{"ok": true, "vetoed": bool, "verdict", "action",
                 "risk_score", "tier", "tier_ok", "binding_ok", "posture",
                 "verdict_advisory", "reason"}``
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    try:
        body = await read_bounded_json_body(request, MAX_HTTP_SMALL_JSON_BODY)
    except HttpToolRequestError as exc:
        return JSONResponse(exc.payload, status_code=exc.status_code)
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    proposer = body.get("proposer_agent_uuid") or body.get("agent_id")
    if not proposer or not isinstance(proposer, str):
        return JSONResponse(
            {"ok": False, "error": "schema_invalid",
             "detail": "proposer_agent_uuid required"},
            status_code=422,
        )

    # §7 strong-tier re-certification (governed-effect-plane-v0 §2/§7). The
    # proposer forwards its continuity_token (transport-robust HMAC proof); we
    # re-verify it server-side to the `strong` tier WITHOUT a fresh transport
    # resolution (that would stamp server_inferred → weak — the trap that would
    # block every effect). This gate DOMINATES every allow path below: a
    # proposer that does not re-certify as strong is vetoed regardless of its
    # governance verdict — including the unknown-proposer branch that §6 alone
    # fails OPEN. Fail-closed: a missing, malformed, expired, or aid-mismatched
    # token → tier_ok False → vetoed. The token is consumed for verification
    # only — never read into the DB query, the response, or any log line.
    from src.mcp_handlers.identity.session import recertify_strong_tier
    tier_ok = recertify_strong_tier(body.get("proposer_continuity_token"), proposer)
    tier = "strong" if tier_ok else "unverified"
    tier_reason = None if tier_ok else "tier_recert_failed:not_strong_identity"

    # §8 effect-binding (governed-effect-effect-binding-v0 §5 / #1075). ADDITIVE,
    # flag-gated: with no binding flag set (default), this is a no-op
    # (binding_ok=True) and the live §6/§7 veto is byte-identical. Enforcement
    # is per effect type (#1252 item 2): the global flag covers every type,
    # per-type flags (e.g. UNITARES_GOVERNED_EFFECT_BINDING_FILE_WRITE) stage
    # the rollout one type at a time. When enforced, the forwarded grant must
    # cover THIS exact effect and its nonce must be unconsumed — otherwise
    # binding_ok is False and the effect is vetoed. Like §7, this gate applies
    # on EVERY exit path below.
    binding_ok, binding_reason = True, None
    effect_type_raw = body.get("effect_type")
    surface_raw = body.get("surface")
    binding_enforced = _binding_enforced(effect_type_raw)
    if binding_enforced:
        binding_ok, binding_reason = await _check_effect_binding(body, proposer)

    try:
        from src.db import get_db
        from src.db.mixins.identity import fetch_identity_effect_veto_state

        db = get_db()
        async with db.acquire() as conn:
            row = await fetch_identity_effect_veto_state(conn, proposer)
    except Exception as e:  # noqa: BLE001 — governance read failed; let caller fail closed
        logger.warning(
            "effect-veto governance read failed for %s: %s",
            _safe_audit_proposer_id(proposer),
            e,
        )
        return JSONResponse(
            {"ok": False, "error": "governance_unavailable",
             "detail": "could not read proposer governance state"},
            status_code=503,
        )

    # Lifecycle status (§6b). Archival does not revoke continuity tokens, so an
    # archived identity whose last check-in was clean could otherwise pass §6
    # and §7 until its token expires. The issuer's own store is the authority
    # here; no cross-deployment lookup is implied. Applies on every exit path,
    # including the unknown-proposer branch.
    identity_status = row.get("identity_status") if row is not None else None
    status_ok = identity_status not in _INACTIVE_IDENTITY_STATUSES
    status_reason = None if status_ok else f"identity_status={identity_status}"

    from src.agent_loop_detection import policy_actuation_posture

    try:
        posture = policy_actuation_posture()
    except ValueError:
        # An invalid posture refuses check-ins; keep the strict veto here.
        posture = "invalid"

    if row is None or row.get("state_present", True) is False:
        # Unknown proposer. §6 (verdict) fails OPEN for newcomers — the two
        # bearers already gate access and the veto's job is to stop a KNOWN-
        # flagged agent. But §7 (tier) still applies: a newcomer must STILL
        # re-certify as a strong identity to commit an RCE-class spawn. So an
        # unknown proposer is allowed only when its token re-certifies strong;
        # no/invalid token → vetoed. This is the intended composition —
        # "a strong, never-flagged identity may spawn; a weak/unverified one
        # may not" — not an emergent property of the old early return.
        unknown_reasons = [r for r in (status_reason, tier_reason, binding_reason) if r]
        unknown_vetoed = not (status_ok and tier_ok and binding_ok)
        unknown_reason = " ; ".join(unknown_reasons) if unknown_reasons else "no_governance_state"
        await _record_effect_veto_audit(
            proposer=proposer,
            surface=surface_raw,
            effect_type=effect_type_raw,
            vetoed=unknown_vetoed,
            state_present=False,
            identity_status=identity_status,
            verdict=None,
            action=None,
            risk_score=None,
            tier=tier,
            tier_ok=tier_ok,
            binding_enforced=binding_enforced,
            binding_ok=binding_ok,
            posture=posture,
            verdict_advisory=False,
            reason=unknown_reason,
        )
        return JSONResponse({
            "ok": True,
            "vetoed": unknown_vetoed,
            "verdict": None, "action": None, "risk_score": None,
            "tier": tier, "tier_ok": tier_ok,
            "binding_ok": binding_ok,
            "posture": posture,
            "verdict_advisory": False,
            "reason": unknown_reason,
        })

    verdict = row["verdict"]
    action = row["action"]
    risk_score = row["risk_score"]
    high_risk = verdict == "high-risk"
    block_verdict = high_risk and posture != "observe"
    verdict_advisory = high_risk and not block_verdict
    block_action = action is not None and action not in ("approve", "guide")
    # §6 verdict/action OR §7 tier OR §8 effect-binding — any trips the veto.
    vetoed = bool(block_verdict or block_action or (not status_ok)
                  or (not tier_ok) or (not binding_ok))

    if vetoed:
        reasons = []
        if not status_ok:
            reasons.append(status_reason)
        if block_verdict or block_action:
            reasons.append(f"verdict={verdict} action={action}")
        if not tier_ok:
            reasons.append(tier_reason)
        if not binding_ok:
            reasons.append(binding_reason)
        reason = " ; ".join(r for r in reasons if r)
    else:
        reason = None

    await _record_effect_veto_audit(
        proposer=proposer,
        surface=surface_raw,
        effect_type=effect_type_raw,
        vetoed=vetoed,
        state_present=True,
        identity_status=identity_status,
        verdict=verdict,
        action=action,
        risk_score=risk_score,
        tier=tier,
        tier_ok=tier_ok,
        binding_enforced=binding_enforced,
        binding_ok=binding_ok,
        posture=posture,
        verdict_advisory=verdict_advisory,
        reason=reason,
    )
    return JSONResponse({
        "ok": True,
        "vetoed": vetoed,
        "verdict": verdict,
        "action": action,
        "risk_score": risk_score,
        "tier": tier,
        "tier_ok": tier_ok,
        "binding_ok": binding_ok,
        "posture": posture,
        "verdict_advisory": verdict_advisory,
        "reason": reason,
    })
