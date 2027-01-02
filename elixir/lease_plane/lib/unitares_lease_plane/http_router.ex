defmodule UnitaresLeasePlane.HTTPRouter do
  @moduledoc """
  HTTP surface for the lease plane. Routes match RFC v0.5 §5 exactly so the
  Python client at `src/lease_plane/` is the conformance target.

  Bind is local-only (`127.0.0.1`); a single shared bearer token from the
  process env (`LEASE_PLANE_BEARER_TOKEN`, set by `docker-compose.yml` under
  Compose, or by `scripts/start.sh` from the secrets env file on a native
  install) gates every
  route except the single unauthenticated `GET /health` liveness probe
  (see the `:liveness` plug). Body shapes are validated by Pattern +
  JSON-decode errors map to
  `schema_invalid` per the typed-absence protocol — there is no leaky 400
  HTML page.

  Handoff (`/v1/lease/handoff/{offer,accept}`) uses the release-and-reacquire
  pattern: accepting closes the old lease with `release_reason='handoff'` and
  creates a new remote-heartbeat lease for the recipient.
  """

  use Plug.Router
  use Plug.ErrorHandler

  require Logger

  alias UnitaresLeasePlane
  alias UnitaresLeasePlane.{Canonicalize, HandoffServer, IdentityBinding, Repo}

  @dialectic_identity_surface "dialectic_beam"

  plug(:match)

  # Liveness exemption — the ONLY pre-auth path. Exact match on GET /health;
  # returns a fully static body (no DB touch, no config echo, no identity
  # metrics), so up-and-fail-closed is distinguishable from down without a
  # bearer. Everything else — including /v1/health, /health/*, and any other
  # verb on /health — still hits HTTPAuth below and 401s/503s exactly as
  # before. A static payload preserves the anti-enumeration property (only
  # this one fixed path behaves differently pre-auth) and cannot 503 when
  # Postgres is down, which is exactly what a liveness probe wants.
  plug(:liveness)

  # HTTPAuth runs BEFORE body parsing so an unauthenticated caller cannot
  # probe endpoint existence by sending malformed JSON (which would otherwise
  # raise inside Plug.Parsers and surface a generic 400 *before* auth ran).
  # Bearer auth doesn't need the parsed body; it only reads the Authorization
  # header.
  plug(UnitaresLeasePlane.HTTPAuth)

  # SafeParsers wraps Plug.Parsers so JSON / media-type errors become typed
  # 422 / 415 schema_invalid responses instead of Bandit's default empty 400.
  plug(UnitaresLeasePlane.SafeParsers,
    parsers: [:json],
    # The pre-1.21 Plug JSON default, kept explicit (Plug 1.21 lowers it to 1 MB).
    length: 8_000_000,
    pass: ["application/json"],
    json_decoder: Jason,
    body_reader: {UnitaresLeasePlane.RawBodyReader, :read_body, []}
  )

  plug(:dispatch)

  # Plug.ErrorHandler catches anything raised inside route handlers
  # (Postgrex connection failures, unexpected nil dereferences, etc.) and
  # converts them into a typed-absence 503 with a redacted reason. The full
  # error is logged server-side; the wire body never carries inspect output.
  @impl Plug.ErrorHandler
  def handle_errors(conn, %{kind: kind, reason: reason, stack: _stack}) do
    Logger.error("lease plane HTTP error: kind=#{kind} reason=#{safe_reason(reason)}")

    json(conn, 503, %{
      ok: false,
      error: "service_unavailable",
      reason: "internal error"
    })
  end

  # ---------- /v1/lease/acquire ----------
  post "/v1/lease/acquire" do
    case extract_acquire_params(conn.body_params) do
      {:ok, params} ->
        requested_subject = Map.get(params, :requested_holder_subject)

        distinct_subject? =
          is_binary(requested_subject) and requested_subject != params.holder_agent_uuid

        expected_subject = requested_subject || params.holder_agent_uuid
        kind = surface_kind(params.surface_id)

        case IdentityBinding.authorize_lease_principal(
               expected_subject,
               IdentityBinding.proof_from_conn(conn),
               kind,
               IdentityBinding.request_context(conn),
               allow_multiple_issuers: true,
               require_attestation: distinct_subject?
             ) do
          {:ok, nil} when distinct_subject? ->
            identity_refusal(conn, :identity_proof_invalid)

          {:ok, principal} ->
            acquire_params =
              params
              |> attach_verified_principal(principal)
              |> maybe_allow_unverified_principal_fallback(kind)
              |> maybe_allow_legacy_row_attested_reacquire()

            acquire_authorized(conn, acquire_params)

          {:error, reason} ->
            identity_refusal(conn, reason)
        end

      {:permission_denied, reason} ->
        # RFC §4.4 / §7.3.5 — application-layer typed-absence for policy
        # rejection (e.g. holder_class="role"). Distinct from the auth-layer
        # 401 (http_auth.ex) by carrying a machine-readable reason atom and
        # using the 200 + ok:false envelope per §7.3.5 ("HTTP 409 on
        # held_by_other; 200 + ok:false otherwise"). The reason field is the
        # discriminator (e.g. "role_holders_unsupported").
        json(conn, 200, %{ok: false, error: "permission_denied", reason: reason})

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  defp acquire_authorized(conn, params) do
    case acquire_for_surface(params) do
      {:ok, lease, kind} ->
        json(conn, 200, %{
          ok: true,
          lease: present_lease(lease),
          idempotent: kind == :idempotent,
          drift_warning: []
        })

      {:error, :held_by_other, info} ->
        # PR 5 council BLOCK fix: emit all 5 fields the v0.7 §7.3.2
        # AcquireHeldByOther typed-absence shape requires (was 2 pre-PR-5;
        # missing fields caused production 409s to fail Pydantic validation
        # → degraded to AcquireSchemaInvalid → acquire_with_retry never retried).
        now = DateTime.utc_now()

        remaining_ms =
          max(0, DateTime.diff(info.expires_at, now, :millisecond))

        retry_after_hint_ms = min(remaining_ms, 5_000)

        json(conn, 409, %{
          ok: false,
          error: "held_by_other",
          surface_id: Map.get(info, :surface_id),
          blocking_lease_id: Map.get(info, :blocking_lease_id),
          held_by_uuid: info.held_by_uuid,
          expires_at: DateTime.to_iso8601(info.expires_at),
          retry_after_hint_ms: retry_after_hint_ms
        })

      {:error, :effect_in_progress} ->
        json(conn, 409, %{ok: false, error: "effect_in_progress"})

      {:error, %Postgrex.Error{postgres: %{code: :check_violation, constraint: name}}} ->
        # RFC §7.13.5 typed-error contract. Map any CHECK violation to
        # HTTP 422 schema_invalid with the constraint name as detail (one
        # of the four §7.13 substrate_state CHECKs). MUST precede the
        # generic {:error, reason} arm — falling through to 503 would
        # mask a writer bug as a transient outage.
        #
        # ⛔The key is `:constraint`, NOT `:constraint_name`. Postgrex's
        # `@metadata` is `[:table, :column, :constraint, :hint]`
        # (`Postgrex.Error`), so the `constraint_name:` this clause matched
        # until 2026-08-28 was never present — the clause could not match,
        # every CHECK violation fell through to the 503 arm below, and the
        # contract this comment describes was not the one being served.
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: name})

      {:error, reason} ->
        Logger.error("lease plane acquire failed: #{safe_reason(reason)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  # ---------- /v1/effects (governed-effect record / execute / promote) ----------
  # record_only observes without acquiring. Enabled execute types own custody.
  # A declared promotion additionally proves its named record_only predecessor
  # and exact payload hash, then records decision-standard, approval, and
  # evidence references before any lease or mutation. See GovernedEffect.
  post "/v1/effects" do
    case UnitaresLeasePlane.GovernedEffect.handle(conn.body_params) do
      {:ok, body} ->
        json(conn, 202, body)

      {:error, :execute_not_implemented} ->
        json(conn, 501, %{
          ok: false,
          error: "not_implemented",
          reason: "execute mode is disabled or unsupported for this effect type"
        })

      {:error, :idempotency_conflict} ->
        json(conn, 409, %{
          ok: false,
          error: "idempotency_conflict",
          reason: "idempotency_key already used for a materially different effect"
        })

      {:error, :promotion_mismatch} ->
        json(conn, 409, %{
          ok: false,
          error: "promotion_mismatch",
          reason:
            "execute effect type, surface, or payload hash does not match the record_only predecessor"
        })

      {:error, reason}
      when reason in [:promotion_predecessor_not_found, :promotion_predecessor_unverifiable] ->
        json(conn, 422, %{
          ok: false,
          error: Atom.to_string(reason),
          reason: "the declared record_only predecessor cannot support promotion"
        })

      {:error, :promotion_lookup_failed} ->
        json(conn, 503, %{
          ok: false,
          error: "promotion_lookup_failed",
          reason: "the promotion predecessor could not be verified; nothing was committed"
        })

      {:error, :promotion_already_consumed} ->
        json(conn, 409, %{
          ok: false,
          error: "promotion_already_consumed",
          reason: "the record_only predecessor already owns a commit-bearing promotion"
        })

      {:error, reason}
      when reason in [:promotion_not_enabled, :promotion_effect_type_not_supported] ->
        json(conn, 501, %{
          ok: false,
          error: Atom.to_string(reason),
          reason:
            "declared promotion is disabled or unsupported; direct execute remains available"
        })

      {:error, :persist_failed} ->
        json(conn, 503, %{
          ok: false,
          error: "persist_failed",
          reason: "could not durably record the proposal; nothing was recorded"
        })

      {:error, :spawn_failed} ->
        json(conn, 502, %{
          ok: false,
          error: "spawn_failed",
          reason: "execute custody could not complete the spawn via the orchestrator"
        })

      {:error, :governance_blocked} ->
        json(conn, 403, %{
          ok: false,
          error: "governance_blocked",
          reason: "governance vetoed the effect or could not affirmatively clear it"
        })

      {:error, :proposer_invalid} ->
        json(conn, 422, %{
          ok: false,
          error: "proposer_invalid",
          reason: "proposer.agent_uuid must be a valid UUID"
        })

      {:error, :lease_ttl_too_short} ->
        json(conn, 422, %{
          ok: false,
          error: "lease_ttl_too_short",
          reason: "every required lease must request ttl_s above the execute floor"
        })

      {:error, :lease_held} ->
        json(conn, 409, %{
          ok: false,
          error: "lease_held",
          reason: "a required surface is currently leased by another holder"
        })

      {:error, reason} when reason in [:revoked, :custody_expired, :effect_in_progress] ->
        json(conn, 409, %{
          ok: false,
          error: Atom.to_string(reason),
          reason: "the effect lost its acquired lease before dispatch; nothing was written"
        })

      {:error, reason}
      when reason in [:lease_acquire_failed, :idempotency_lookup_failed, :custody_unavailable] ->
        json(conn, 503, %{
          ok: false,
          error: Atom.to_string(reason),
          reason: "transient lease-plane error; nothing was committed"
        })

      {:error, :spawn_profile_not_allowed} ->
        json(conn, 422, %{
          ok: false,
          error: "spawn_profile_not_allowed",
          reason:
            "the launch profile is not listed in " <>
              "UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES; nothing was spawned"
        })

      {:error, :path_outside_allowed_roots} ->
        json(conn, 422, %{
          ok: false,
          error: "path_outside_allowed_roots",
          reason:
            "the target is not under a directory listed in " <>
              "UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS; nothing was written"
        })

      # Executor validation rejections — client errors (bad payload/path), not 500s.
      {:error, reason}
      when reason in [
             :path_required,
             :surface_path_mismatch,
             :content_required,
             :bad_base64,
             :payload_too_large
           ] ->
        json(conn, 422, %{
          ok: false,
          error: Atom.to_string(reason),
          reason: "effect rejected at validation; nothing was written"
        })

      # The write could not be applied but was cleanly rolled back — the surface
      # is unchanged. Distinct from the quarantine case below.
      {:error, {:committed_failed_rolled_back, write_reason}} ->
        json(conn, 422, %{
          ok: false,
          error: "effect_write_failed",
          reason: "the write could not be applied and was rolled back: #{inspect(write_reason)}"
        })

      # Pre-image persist failed before any write attempt — durable record missing.
      {:error, {:persist_failed, persist_reason}} ->
        json(conn, 503, %{
          ok: false,
          error: "persist_failed",
          reason:
            "could not durably record the effect; nothing was written: #{inspect(persist_reason)}"
        })

      # Write failed AND the rollback also failed — the surface is quarantined and
      # needs operator review. A genuine 500, but reported, not a bare catch-all.
      {:error, :rollback_failed} ->
        json(conn, 500, %{
          ok: false,
          error: "rollback_failed",
          reason:
            "write failed and the rollback also failed; the surface is quarantined for operator review"
        })

      {:error, detail} when is_binary(detail) ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

      # Catch-all: an unmapped error atom must never crash the handler into a
      # bare 500 — report it cleanly. Nothing is committed on any error path.
      {:error, other} ->
        json(conn, 500, %{ok: false, error: "internal", reason: inspect(other)})
    end
  end

  # ---------- /v1/dialectic/session ----------
  # BEAM-owned dialectic session creation (Slice 2): guarded INSERT + start a
  # liveness watcher at birth. Python computes the session_id + fields; BEAM owns
  # the write. Gated Python-side by UNITARES_DIALECTIC_BEAM_RESOLUTION.
  post "/v1/dialectic/session" do
    case extract_create_params(conn.body_params) do
      {:ok, params} ->
        with :ok <-
               IdentityBinding.authorize(
                 params.paused_agent_id,
                 IdentityBinding.proof_from_conn(conn),
                 @dialectic_identity_surface,
                 IdentityBinding.request_context(conn)
               ) do
          case UnitaresLeasePlane.DialecticSaga.create_session(params) do
            {:ok, :created} ->
              json(conn, 201, %{ok: true, session_id: params.session_id, created: true})

            {:ok, :exists} ->
              json(conn, 200, %{ok: true, session_id: params.session_id, created: false})

            {:error, :reviewer_recused} ->
              json(conn, 409, %{ok: false, error: "reviewer_recused"})

            {:error, :invalid_review_authorship} ->
              json(conn, 409, %{ok: false, error: "invalid_review_authorship"})

            {:error, _} ->
              json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
          end
        else
          {:error, identity_reason} -> identity_refusal(conn, identity_reason)
        end

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  # ---------- /v1/dialectic/phase ----------
  # BEAM-owned non-terminal phase advance (thesis/antithesis/synthesis). Makes
  # BEAM sole writer of the session row across the whole lifecycle. Gated
  # Python-side by UNITARES_DIALECTIC_BEAM_RESOLUTION.
  post "/v1/dialectic/phase" do
    round = Map.get(conn.body_params, "synthesis_round")

    with %{"session_id" => sid, "phase" => phase, "actor_agent_id" => actor} <- conn.body_params,
         true <- is_binary(sid) and byte_size(sid) > 0 and is_binary(phase),
         true <- phase in ~w(awaiting_thesis thesis antithesis synthesis quorum_voting),
         true <- is_binary(actor) and byte_size(actor) > 0,
         true <- is_nil(round) or (is_integer(round) and round >= 0),
         :ok <- authorize_dialectic_participant(conn, sid, actor, [:paused, :reviewer]) do
      case UnitaresLeasePlane.DialecticSaga.update_phase(sid, phase, round) do
        :ok ->
          json(conn, 200, %{ok: true, session_id: sid, phase: phase})

        {:error, :invalid_phase} ->
          json(conn, 422, %{
            ok: false,
            error: "schema_invalid",
            detail: "invalid non-terminal phase"
          })

        {:error, :session_not_found} ->
          json(conn, 404, %{ok: false, error: "session_not_found"})

        {:error, _} ->
          json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
      end
    else
      {:error, :not_found} ->
        json(conn, 404, %{ok: false, error: "session_not_found"})

      {:error, identity_reason}
      when identity_reason in [
             :identity_proof_invalid,
             :identity_proof_replayed,
             :identity_verification_unavailable
           ] ->
        identity_refusal(conn, identity_reason)

      _ ->
        json(conn, 422, %{
          ok: false,
          error: "schema_invalid",
          detail: "session_id and phase required"
        })
    end
  end

  # ---------- /v1/dialectic/reviewer ----------
  # BEAM-owned reviewer assignment/reassignment — the last session-row column.
  post "/v1/dialectic/reviewer" do
    claim_if_unassigned = Map.get(conn.body_params, "claim_if_unassigned", false)
    update_dialectic_reviewer(conn, claim_if_unassigned)
  end

  # New Python uses this distinct route for NULL-to-reviewer claims. An old
  # BEAM returns 404 before touching the row, allowing a safe Python CAS
  # fallback during a schema-before-code rollout.
  post "/v1/dialectic/reviewer/claim" do
    update_dialectic_reviewer(conn, true)
  end

  defp update_dialectic_reviewer(conn, claim_if_unassigned) do
    with %{
           "session_id" => sid,
           "reviewer_agent_id" => rev,
           "actor_agent_id" => actor
         } <- conn.body_params,
         true <- is_binary(sid) and byte_size(sid) > 0 and is_binary(rev) and byte_size(rev) > 0,
         true <- is_binary(actor) and byte_size(actor) > 0,
         true <- is_boolean(claim_if_unassigned),
         :ok <-
           authorize_dialectic_reviewer_change(
             conn,
             sid,
             actor,
             rev,
             claim_if_unassigned
           ) do
      case UnitaresLeasePlane.DialecticSaga.update_reviewer(
             sid,
             rev,
             claim_if_unassigned
           ) do
        :ok ->
          json(conn, 200, %{
            ok: true,
            session_id: sid,
            reviewer_agent_id: rev,
            claim_if_unassigned: claim_if_unassigned
          })

        {:error, :session_not_found} ->
          json(conn, 404, %{ok: false, error: "session_not_found"})

        # ⛔409, not 200. The row exists but is terminal, so the guarded UPDATE
        # wrote nothing. Reporting ok:true here made Python record a reviewer
        # reassignment that never occurred (2026-08-22).
        {:error, :session_terminal} ->
          json(conn, 409, %{ok: false, error: "session_terminal"})

        {:error, :reviewer_recused} ->
          json(conn, 409, %{ok: false, error: "reviewer_recused"})

        {:error, :invalid_review_authorship} ->
          json(conn, 409, %{ok: false, error: "invalid_review_authorship"})

        {:error, :reviewer_write_refused} ->
          json(conn, 409, %{ok: false, error: "reviewer_write_refused"})

        {:error, _} ->
          json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
      end
    else
      {:error, :not_found} ->
        json(conn, 404, %{ok: false, error: "session_not_found"})

      {:error, :reviewer_write_refused} ->
        json(conn, 409, %{ok: false, error: "reviewer_write_refused"})

      {:error, identity_reason}
      when identity_reason in [
             :identity_proof_invalid,
             :identity_proof_replayed,
             :identity_verification_unavailable
           ] ->
        identity_refusal(conn, identity_reason)

      _ ->
        json(conn, 422, %{
          ok: false,
          error: "schema_invalid",
          detail: "session_id and reviewer_agent_id required"
        })
    end
  end

  # ---------- /v1/dialectic/resolve ----------
  # BEAM-owned dialectic SYNTHESIS->RESOLVED commit (dialectic-on-BEAM Slice 1).
  # Python computes the resolution payload (convergence + agent-state mutation
  # stay Python) and POSTs the finished payload here; BEAM is the serialization
  # owner (saga slot) and the sole writer of the terminal session row. Gated on
  # the Python side by UNITARES_DIALECTIC_BEAM_RESOLUTION (default off), so this
  # endpoint is dormant until an operator flips the flag.
  post "/v1/dialectic/resolve" do
    resolve_dialectic(conn, nil, false)
  end

  # Versioned opt-in for the durable runtime-effect protocol.  New Python calls
  # only this path; an old BEAM returns 404 before touching the session, so the
  # caller can safely use its own atomic PostgreSQL writer.  The legacy path
  # above intentionally stays terminal-only for old Python, which still owns
  # and directly applies the effect after the response.
  post "/v1/dialectic/resolve-with-effect" do
    resolve_dialectic(conn, "v1", false)
  end

  # Frontier-aware terminal protocol. New Python calls only this distinct path:
  # a BEAM version predating transcript_revision returns 404 instead of
  # accepting and silently ignoring an unknown JSON field on the v1 route.
  # v1 remains for compatibility and diagnosis only; after migration 078 there
  # is no traffic-bearing rollback to old Python. v2 requires a concrete
  # transcript/facilitation frontier.
  post "/v2/dialectic/resolve-with-effect" do
    resolve_dialectic(conn, "v1", true)
  end

  defp resolve_dialectic(conn, effect_protocol, require_frontier) do
    case extract_resolve_params(conn.body_params) do
      {:ok, params} ->
        if require_frontier and
             (is_nil(Map.get(params, :expected_transcript_revision)) or
                is_nil(Map.get(params, :expected_awaiting_facilitation))) do
          json(conn, 422, %{
            ok: false,
            error: "schema_invalid",
            detail:
              "expected_transcript_revision and expected_awaiting_facilitation are required on the v2 route"
          })
        else
          params = Map.put(params, :effect_protocol, effect_protocol)

          with :ok <-
                 authorize_dialectic_resolution_participant(
                   conn,
                   params.session_id,
                   params.actor_agent_id
                 ) do
            case UnitaresLeasePlane.DialecticSaga.resolve(params) do
              {:ok, result} ->
                json(conn, 200, Map.put(result, :ok, true))

              {:error, :saga_in_flight} ->
                json(conn, 409, %{
                  ok: false,
                  error: "saga_in_flight",
                  reason: "a resolution is already in progress for this session"
                })

              {:error, :session_not_found} ->
                json(conn, 404, %{ok: false, error: "session_not_found"})

              {:error, :reviewer_recused} ->
                json(conn, 409, %{ok: false, error: "reviewer_recused"})

              {:error, :invalid_review_authorship} ->
                json(conn, 409, %{ok: false, error: "invalid_review_authorship"})

              {:error, :session_identity_mismatch} ->
                json(conn, 409, %{ok: false, error: "session_identity_mismatch"})

              {:error, :self_review_not_authorizing} ->
                json(conn, 409, %{ok: false, error: "self_review_not_authorizing"})

              {:error, reason}
              when reason in [
                     :session_phase_mismatch,
                     :session_revision_mismatch,
                     :session_facilitation_mismatch,
                     :session_activity_mismatch,
                     :saga_claim_lost,
                     :session_write_refused
                   ] ->
                json(conn, 409, %{ok: false, error: Atom.to_string(reason)})

              {:error, _other} ->
                json(conn, 503, %{
                  ok: false,
                  error: "service_unavailable",
                  reason: "internal error"
                })
            end
          else
            {:error, :not_found} ->
              json(conn, 404, %{ok: false, error: "session_not_found"})

            {:error, :session_identity_mismatch} ->
              json(conn, 409, %{ok: false, error: "session_identity_mismatch"})

            {:error, identity_reason} ->
              identity_refusal(conn, identity_reason)
          end
        end

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  # ---------- /v1/dialectic/presence ----------
  # BEAM-served liveness read: which dialectic sessions are alive right now, each
  # with phase, age, and whether a resolution saga is in flight. A coordination
  # signal sourced from BEAM rather than each consumer polling the DB directly.
  get "/v1/dialectic/presence" do
    limit =
      case Integer.parse(Map.get(conn.query_params, "limit", "100")) do
        {n, _} when n > 0 and n <= 500 -> n
        _ -> 100
      end

    case UnitaresLeasePlane.DialecticSaga.live_sessions(limit) do
      {:ok, sessions} ->
        json(conn, 200, %{ok: true, count: length(sessions), sessions: sessions})

      {:error, _} ->
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  # ---------- /v1/health ----------
  # Wave 2 §"Lease-integration boundary hardening" — Phase C (supervised
  # health). Liveness signal for the boundary itself: if this responds 200,
  # the router is up, the auth path resolves, and the JSON envelope round-
  # trips. Bearer auth applies (the service is localhost-only, but health
  # info is sensitive and the auth plug runs globally — keeping it
  # consistent simplifies the surface). Used by Python's
  # LeasePlaneClient.health_check() and by future supervisor-side probes
  # (governance-mcp deep-health hook is a Phase C.5 follow-on).
  #
  # Intentionally minimal payload: `{ok: true, status: "ok"}`. The
  # `protocol_version` field is injected by `json/3`. Future phases extend
  # the payload (e.g., `db_ready`, `pool_size`, `inflight_lease_count`)
  # additively per Stability discipline; clients tolerate unknown fields.
  get "/v1/health" do
    json(conn, 200, %{
      ok: true,
      status: "ok",
      identity_binding: %{
        mode: IdentityBinding.mode(),
        bound_surface_kinds: IdentityBinding.bound_surface_kinds(),
        warning: IdentityBinding.posture_warning(),
        proof_format: Application.get_env(:lease_plane, :identity_proof_format, :hybrid),
        metrics: UnitaresLeasePlane.IdentityMetrics.snapshot()
      },
      # Reported here, behind the bearer, because a stopped intake stays
      # stopped until someone restarts it.
      checkin_intake: UnitaresLeasePlane.CheckinIntake.status()
    })
  end

  # ---------- /v1/checkin-intake/submit ----------
  # Stores a check-in in the intake's journal and answers once it is
  # synced. 202: the report is held, and nothing is yet known about whether
  # the Python server accepts it. Off unless UNITARES_CHECKIN_INTAKE is
  # "1" or "drain" (in drain mode, returns 503 intake_draining).
  post "/v1/checkin-intake/submit" do
    alias UnitaresLeasePlane.CheckinIntake

    if CheckinIntake.enabled?() do
      case CheckinIntake.submit_with_queue_status(conn.body_params) do
        {:ok, receipt} ->
          json(conn, 202, Map.put(receipt, :ok, true))

        {:error, {:invalid, detail}} ->
          json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

        {:error, {:too_large, queue_has_pending}} ->
          json(conn, 413, %{
            ok: false,
            error: "arguments_too_large",
            queue_has_pending: queue_has_pending
          })

        {:error, :too_large} ->
          json(conn, 413, %{ok: false, error: "arguments_too_large"})

        {:error, :key_conflict} ->
          json(conn, 409, %{ok: false, error: "key_conflict"})

        {:error, {reason, queue_has_pending}} when reason in [:draining, :full, :fenced] ->
          json(conn, 503, %{
            ok: false,
            error: "intake_" <> Atom.to_string(reason),
            queue_has_pending: queue_has_pending
          })

        {:error, reason} when reason in [:draining, :full, :fenced, :not_running, :unavailable] ->
          json(conn, 503, %{ok: false, error: "intake_" <> Atom.to_string(reason)})
      end
    else
      json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is off"})
    end
  end

  # ---------- /v1/checkin-intake/drain ----------
  # Stops accepting new /v1/checkin-intake/submit requests (503 intake_draining)
  # while keeping the forwarder running to drain held pending items.
  # Behind the same lease-plane bearer auth; 404 when intake is off or observing.
  post "/v1/checkin-intake/drain" do
    alias UnitaresLeasePlane.CheckinIntake

    if CheckinIntake.enabled?() do
      case CheckinIntake.drain() do
        {:ok, status} ->
          json(conn, 200, %{
            ok: true,
            draining: true,
            state: status.state,
            pending: get_in(status, [:journal, :pending]),
            parked: get_in(status, [:journal, :parked]),
            checkin_intake: status
          })

        {:error, :not_running} ->
          json(conn, 503, %{ok: false, error: "intake_not_running"})

        {:error, _reason} ->
          json(conn, 503, %{ok: false, error: "intake_unavailable"})
      end
    else
      json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is off"})
    end
  end

  # ---------- /v1/checkin-intake/export ----------
  # Non-mutating, bounded export of held pending and parked journal entries
  # (with credential fields in payload arguments redacted). Behind the same
  # lease-plane bearer auth; 404 when intake is off or observing.
  get "/v1/checkin-intake/export" do
    alias UnitaresLeasePlane.CheckinIntake

    if CheckinIntake.enabled?() do
      with {:ok, export_opts} <- parse_intake_export_query(conn.query_params),
           {:ok, snapshot} <- CheckinIntake.export(export_opts) do
        json(conn, 200, Map.put(snapshot, :ok, true))
      else
        {:error, {:invalid, detail}} ->
          json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

        {:error, :off} ->
          json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is off"})

        {:error, reason} when reason in [:not_running, :unavailable] ->
          json(conn, 503, %{ok: false, error: "intake_" <> Atom.to_string(reason)})
      end
    else
      json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is off"})
    end
  end

  # ---------- /v1/checkin-intake/clear-fence ----------
  # Explicitly clears checkin-intake.fenced after operator inspection while
  # preserving held entries and any .damaged-* forensic copies. Behind the same
  # lease-plane bearer auth; 404 when intake is off or observing.
  post "/v1/checkin-intake/clear-fence" do
    alias UnitaresLeasePlane.CheckinIntake

    if CheckinIntake.enabled?() do
      params =
        case conn.body_params do
          %Plug.Conn.Unfetched{} -> %{}
          other -> other
        end

      case CheckinIntake.clear_fence(params) do
        {:ok, result} ->
          json(conn, 200, Map.put(result, :ok, true))

        {:error, {:invalid, detail}} ->
          json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

        {:error, reason} when reason in [:not_running, :unavailable] ->
          json(conn, 503, %{ok: false, error: "intake_" <> Atom.to_string(reason)})

        {:error, _reason} ->
          json(conn, 503, %{ok: false, error: "intake_unavailable"})
      end
    else
      json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is off"})
    end
  end

  defp parse_intake_export_query(query) when is_map(query) do
    with {:ok, limit} <- parse_export_limit(Map.get(query, "limit")),
         {:ok, after_ordinal} <- parse_export_after_ordinal(Map.get(query, "after_ordinal")),
         {:ok, status} <- parse_export_status(Map.get(query, "status")) do
      {:ok, [limit: limit, after_ordinal: after_ordinal, status: status]}
    end
  end

  defp parse_export_limit(nil), do: {:ok, 100}
  defp parse_export_limit(""), do: {:ok, 100}

  defp parse_export_limit(raw) when is_binary(raw) do
    case Integer.parse(raw) do
      {n, ""} when n >= 1 and n <= 500 -> {:ok, n}
      _ -> {:error, {:invalid, "limit must be an integer between 1 and 500"}}
    end
  end

  defp parse_export_limit(_), do: {:error, {:invalid, "limit must be an integer between 1 and 500"}}

  defp parse_export_after_ordinal(nil), do: {:ok, 0}
  defp parse_export_after_ordinal(""), do: {:ok, 0}

  defp parse_export_after_ordinal(raw) when is_binary(raw) do
    case Integer.parse(raw) do
      {n, ""} when n >= 0 -> {:ok, n}
      _ -> {:error, {:invalid, "after_ordinal must be a non-negative integer"}}
    end
  end

  defp parse_export_after_ordinal(_),
    do: {:error, {:invalid, "after_ordinal must be a non-negative integer"}}

  defp parse_export_status(nil), do: {:ok, :all}
  defp parse_export_status(""), do: {:ok, :all}
  defp parse_export_status("all"), do: {:ok, :all}
  defp parse_export_status("pending"), do: {:ok, :pending}
  defp parse_export_status("parked"), do: {:ok, :parked}

  defp parse_export_status(_),
    do: {:error, {:invalid, "status must be one of all, pending, parked"}}

  # ---------- /v1/checkin-intake/notice ----------
  # Records that the Python server received a check-in, or what came of
  # one. Nothing is delivered. Off unless UNITARES_CHECKIN_INTAKE=observe.
  post "/v1/checkin-intake/notice" do
    alias UnitaresLeasePlane.CheckinIntake

    if CheckinIntake.observing?() do
      case CheckinIntake.notice(conn.body_params) do
        :ok ->
          json(conn, 202, %{ok: true})

        {:error, {:invalid, detail}} ->
          json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

        {:error, reason} when reason in [:full, :fenced, :not_running, :unavailable] ->
          json(conn, 503, %{ok: false, error: "intake_" <> Atom.to_string(reason)})
      end
    else
      json(conn, 404, %{ok: false, error: "not_found", reason: "checkin intake is not observing"})
    end
  end

  # ---------- /v1/lease/status ----------
  get "/v1/lease/status" do
    case Map.get(conn.query_params, "surface_id") do
      nil ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: "surface_id required"})

      raw_surface_id ->
        # PR 7 — server-side canonicalization (RFC v0.8 §7.12.1). Mirrors the
        # Python field_validator so non-Python callers cannot bypass and
        # produce split-brain rows.
        case Canonicalize.canonicalize(raw_surface_id) do
          {:error, reason} ->
            json(conn, 422, %{
              ok: false,
              error: "schema_invalid",
              detail: "surface_id canonicalization failed: #{reason}"
            })

          {:ok, surface_id} ->
            case UnitaresLeasePlane.status(surface_id) do
              {:ok, nil} ->
                json(conn, 200, %{ok: true, lease: nil})

              {:ok, lease} ->
                json(conn, 200, %{ok: true, lease: present_lease(lease)})

              {:error, reason} ->
                Logger.error("lease plane status failed: #{safe_reason(reason)}")

                json(conn, 503, %{
                  ok: false,
                  error: "service_unavailable",
                  reason: "internal error"
                })
            end
        end
    end
  end

  # ---------- /v1/lease/renew ----------
  post("/v1/lease/renew", do: renew_or_heartbeat(conn))

  # ---------- /v1/lease/heartbeat ----------
  post("/v1/lease/heartbeat", do: renew_or_heartbeat(conn))

  # ---------- /v1/lease/release ----------
  post "/v1/lease/release" do
    case extract_release_params(conn.body_params) do
      {:ok, lease_id, reason} ->
        case authorize_active_lease(conn, lease_id) do
          :ok ->
            release_authorized(conn, lease_id, reason)

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, identity_reason} ->
            identity_refusal(conn, identity_reason)
        end

      {:permission_denied, reason} ->
        # RFC §7.10 — release_reason='forced' must arrive at /v1/lease/force-release
        # so HTTPAuth gates it with the elevated token. Same envelope shape as
        # other application-layer policy rejections (cf. holder_class='role').
        json(conn, 200, %{ok: false, error: "permission_denied", reason: reason})

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  # ---------- /v1/lease/force-release (RFC §7.10) ----------
  # Operator-only. Gated at the contract layer by HTTPAuth's per-path token
  # check (`:force_release_token`, sourced from `LEASE_FORCE_RELEASE_TOKEN`).
  # The regular bearer cannot reach this route — see http_auth.ex.
  post "/v1/lease/force-release" do
    case extract_force_release_params(conn.body_params) do
      {:ok, lease_id} ->
        case UnitaresLeasePlane.force_release(lease_id) do
          :ok ->
            json(conn, 200, %{ok: true})

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, :effect_in_progress} ->
            json(conn, 409, %{ok: false, error: "effect_in_progress"})

          {:error, reason_atom} ->
            Logger.error("lease plane force-release failed: #{safe_reason(reason_atom)}")
            json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
        end

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  post "/v1/lease/handoff/offer" do
    case extract_handoff_offer_params(conn.body_params) do
      {:ok, lease_id, to_holder_agent_uuid, ttl_s, opts} ->
        case authorize_active_lease(conn, lease_id) do
          :ok ->
            handoff_offer_authorized(conn, lease_id, to_holder_agent_uuid, ttl_s, opts)

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, identity_reason} ->
            identity_refusal(conn, identity_reason)
        end

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  defp handoff_offer_authorized(conn, lease_id, to_holder_agent_uuid, ttl_s, opts) do
    case UnitaresLeasePlane.handoff_offer(lease_id, to_holder_agent_uuid, ttl_s, opts) do
      {:ok, handoff_id} ->
        json(conn, 200, %{ok: true, handoff_id: handoff_id})

      {:error, :not_found} ->
        json(conn, 404, %{ok: false, error: "not_found"})

      {:error, reason} ->
        Logger.error("lease plane handoff offer failed: #{safe_reason(reason)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  post "/v1/lease/handoff/accept" do
    case extract_handoff_accept_params(conn.body_params) do
      {:ok, handoff_id} ->
        case authorize_handoff_recipient(conn, handoff_id) do
          {:ok, principal} ->
            handoff_accept_authorized(conn, handoff_id, principal)

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, :expired} ->
            json(conn, 409, %{ok: false, error: "expired"})

          {:error, identity_reason} ->
            identity_refusal(conn, identity_reason)
        end

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  defp handoff_accept_authorized(conn, handoff_id, principal) do
    case UnitaresLeasePlane.handoff_accept(handoff_id, principal) do
      :ok ->
        json(conn, 200, %{ok: true})

      {:error, :not_found} ->
        json(conn, 404, %{ok: false, error: "not_found"})

      {:error, :expired} ->
        json(conn, 409, %{ok: false, error: "expired"})

      {:error, :effect_in_progress} ->
        json(conn, 409, %{ok: false, error: "effect_in_progress"})

      {:error, reason} ->
        Logger.error("lease plane handoff accept failed: #{safe_reason(reason)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  # ---------- /v1/msg/* — agent-to-agent message transport ----------
  #
  # NOT part of the lease RFC's conformance surface. Leases and messages share
  # this node (one bearer, one identity gate, one Postgrex pool) but not one
  # contract: a lease is an exclusive claim, a message is not exclusive.
  # Contract: docs/proposals/active/agent-message-transport-v0.md.
  #
  # TRANSPORT ONLY. Nothing here long-polls, wakes, spawns, or spends, so the
  # disconfirmers in agent-channel-wake-gate-v0.md are untouched.
  #
  # ⛔BOTH routes verify identity UNCONDITIONALLY, via
  # `IdentityBinding.authorize_strict/3` rather than `authorize/4`. The shared
  # bearer authenticates a *deployment*, not an *agent*; without proof-bound
  # identity any bearer holder could send as anyone and read anyone's inbox.
  #
  # An earlier cut gated these routes on `identity_binding_mode == :enforce`.
  # That was wrong twice over. It made the mailbox's confidentiality boundary a
  # function of an unrelated lease rollout — the live plane runs `:log`, so both
  # routes would have 503'd unconditionally — and the documented remedy
  # (`UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS=topic`) would have narrowed
  # `required_for_surface?/1` so that every OTHER lease surface silently fell
  # from `:log` to `:off`, stopping verification and its metrics. Enabling a
  # mailbox with no callers must not stand down lease identity telemetry.

  post "/v1/msg/send" do
    with {:ok, params} <- extract_msg_send_params(conn.body_params),
         :ok <-
           IdentityBinding.authorize_strict(
             params.sender_agent_uuid,
             IdentityBinding.proof_from_conn(conn),
             IdentityBinding.request_context(conn)
           ) do
      msg_send_authorized(conn, params)
    else
      {:error, detail} when is_binary(detail) ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

      {:error, identity_reason} ->
        identity_refusal(conn, identity_reason)
    end
  end

  defp msg_send_authorized(conn, params) do
    case Repo.send_message(params) do
      {:ok, message} ->
        json(conn, 200, %{ok: true, message: present_message(message)})

      {:error, :parent_not_found} ->
        json(conn, 404, %{ok: false, error: "not_found", reason: "response_to_id"})

      {:error, :reply_depth_exceeded} ->
        # A real conflict with the loop bound, not a malformed body: the same
        # message would have been accepted earlier in the thread.
        json(conn, 409, %{ok: false, error: "reply_depth_exceeded"})

      # Without this the sender picks a reply's topic freely, so a third agent
      # can answer into an A<->B thread and silently relocate the whole
      # conversation onto a topic its participants are not reading.
      {:error, :topic_mismatch} ->
        json(conn, 409, %{ok: false, error: "topic_mismatch"})

      {:error, reason}
      when reason in [:ttl_out_of_range, :invalid_topic, :self_addressed, :envelope_not_object] ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: Atom.to_string(reason)})

      {:error, {:constraint_violation, name}} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: name})

      {:error, reason} ->
        Logger.error("lease plane msg send failed: #{safe_reason(reason)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  post "/v1/msg/inbox" do
    with {:ok, recipient_agent_uuid, limit} <- extract_msg_inbox_params(conn.body_params),
         # The caller names the inbox; this proves the caller IS that agent.
         # Recipient-only read, mirroring authorize_handoff_recipient/2.
         :ok <-
           IdentityBinding.authorize_strict(
             recipient_agent_uuid,
             IdentityBinding.proof_from_conn(conn),
             IdentityBinding.request_context(conn)
           ) do
      msg_inbox_authorized(conn, recipient_agent_uuid, limit)
    else
      {:error, detail} when is_binary(detail) ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})

      {:error, identity_reason} ->
        identity_refusal(conn, identity_reason)
    end
  end

  defp msg_inbox_authorized(conn, recipient_agent_uuid, limit) do
    case Repo.inbox(recipient_agent_uuid, limit) do
      {:ok, messages} ->
        json(conn, 200, %{ok: true, messages: Enum.map(messages, &present_message/1)})

      {:error, reason} ->
        Logger.error("lease plane msg inbox failed: #{safe_reason(reason)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  # ---------- catch-all ----------
  match _ do
    json(conn, 404, %{ok: false, error: "not_found"})
  end

  # ---------- helpers ----------

  defp renew_or_heartbeat(conn) do
    case Map.get(conn.body_params, "lease_id") do
      lease_id when is_binary(lease_id) and byte_size(lease_id) > 0 ->
        case authorize_active_lease(conn, lease_id) do
          :ok ->
            renew_authorized(conn, lease_id)

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, identity_reason} ->
            identity_refusal(conn, identity_reason)
        end

      _ ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: "lease_id required"})
    end
  end

  defp renew_authorized(conn, lease_id) do
    # RFC §7.13: optional substrate_state + substrate_state_observed_at.
    # Pair-coherence is enforced server-side by the migration-034 CHECK;
    # client-side rejection happens in Pydantic for Python callers.
    substrate_state = Map.get(conn.body_params, "substrate_state")

    substrate_observed_at =
      case Map.get(conn.body_params, "substrate_state_observed_at") do
        nil ->
          nil

        iso when is_binary(iso) ->
          case DateTime.from_iso8601(iso) do
            {:ok, dt, _} -> dt
            _ -> :invalid_iso
          end

        _ ->
          :invalid_iso
      end

    cond do
      substrate_observed_at == :invalid_iso ->
        json(conn, 422, %{
          ok: false,
          error: "schema_invalid",
          detail: "substrate_state_observed_at must be ISO-8601 timestamp"
        })

      substrate_state != nil and not is_map(substrate_state) ->
        json(conn, 422, %{
          ok: false,
          error: "schema_invalid",
          detail: "substrate_state must be a JSON object"
        })

      true ->
        case UnitaresLeasePlane.renew(lease_id, substrate_state, substrate_observed_at) do
          :ok ->
            json(conn, 200, %{ok: true})

          {:error, :not_found} ->
            json(conn, 404, %{ok: false, error: "not_found"})

          {:error, %Postgrex.Error{postgres: %{code: :check_violation, constraint: name}}} ->
            # RFC §7.13.5 typed-error contract for renew CHECK violations.
            # MUST precede the generic 503 arm. `:constraint`, not
            # `:constraint_name` — see the acquire arm above.
            json(conn, 422, %{ok: false, error: "schema_invalid", detail: name})

          {:error, reason} ->
            Logger.error("lease plane renew failed: #{safe_reason(reason)}")

            json(conn, 503, %{
              ok: false,
              error: "service_unavailable",
              reason: "internal error"
            })
        end
    end
  end

  defp release_authorized(conn, lease_id, reason) do
    case UnitaresLeasePlane.release(lease_id, reason) do
      :ok ->
        json(conn, 200, %{ok: true})

      {:error, :not_found} ->
        json(conn, 404, %{ok: false, error: "not_found"})

      {:error, :effect_in_progress} ->
        json(conn, 409, %{ok: false, error: "effect_in_progress"})

      {:error, reason_atom} ->
        Logger.error("lease plane release failed: #{safe_reason(reason_atom)}")
        json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
    end
  end

  defp authorize_active_lease(conn, lease_id) do
    if IdentityBinding.enabled?() do
      case Repo.active_lease(lease_id) do
        {:ok, lease} ->
          expected_subject = Map.get(lease, :holder_subject) || lease.holder_agent_uuid
          expected_issuer = Map.get(lease, :holder_issuer)

          case IdentityBinding.authorize_lease_principal(
                 expected_subject,
                 IdentityBinding.proof_from_conn(conn),
                 lease.surface_kind,
                 IdentityBinding.request_context(conn),
                 expected_issuer: expected_issuer,
                 allow_multiple_issuers: is_binary(expected_issuer)
               ) do
            {:ok, _principal} -> :ok
            {:error, reason} -> {:error, reason}
          end

        {:error, :not_found} ->
          {:error, :not_found}

        {:error, _reason} ->
          {:error, :identity_verification_unavailable}
      end
    else
      :ok
    end
  end

  defp authorize_handoff_recipient(conn, handoff_id) do
    case HandoffServer.authorization_context(handoff_id) do
      {:ok,
       %{
         recipient_uuid: recipient_uuid,
         recipient_issuer: recipient_issuer,
         recipient_subject: recipient_subject,
         lease_id: lease_id
       }} ->
        distinct_recipient_subject? =
          is_binary(recipient_subject) and recipient_subject != recipient_uuid

        cond do
          not IdentityBinding.enabled?() and distinct_recipient_subject? ->
            {:error, :identity_proof_invalid}

          not IdentityBinding.enabled?() ->
            {:ok, nil}

          true ->
            case Repo.active_lease(lease_id) do
              {:ok, lease} ->
                expected_subject = recipient_subject || recipient_uuid

                case IdentityBinding.authorize_lease_principal(
                       expected_subject,
                       IdentityBinding.proof_from_conn(conn),
                       lease.surface_kind,
                       IdentityBinding.request_context(conn),
                       expected_issuer: recipient_issuer,
                       require_attestation: distinct_recipient_subject?,
                       allow_multiple_issuers: is_binary(recipient_issuer)
                     ) do
                  {:ok, nil} when distinct_recipient_subject? ->
                    {:error, :identity_proof_invalid}

                  other ->
                    other
                end

              {:error, :not_found} ->
                {:error, :not_found}

              {:error, _reason} ->
                {:error, :identity_verification_unavailable}
            end
        end

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp attach_verified_principal(params, %{issuer: issuer, subject: subject})
       when is_binary(issuer) and is_binary(subject) do
    params
    |> Map.delete(:requested_holder_subject)
    |> Map.put(:holder_issuer, issuer)
    |> Map.put(:holder_subject, subject)
  end

  defp attach_verified_principal(params, nil) do
    Map.delete(params, :requested_holder_subject)
  end

  defp maybe_allow_unverified_principal_fallback(params, surface_kind) do
    if IdentityBinding.enforced_for_surface?(surface_kind) do
      params
    else
      Map.put(params, :allow_unverified_principal_fallback, true)
    end
  end

  defp maybe_allow_legacy_row_attested_reacquire(params) do
    if IdentityBinding.single_or_no_trusted_issuer?() do
      Map.put(params, :allow_legacy_row_attested_reacquire, true)
    else
      params
    end
  end

  # Domain dialectic participant/role membership is always enforced regardless
  # of IdentityBinding rollout mode (`:off` / `:log` / narrowed surface kinds).
  # IdentityBinding only governs whether the cryptographic
  # `x-unitares-identity-proof` header must prove `actor_agent_id`.
  defp authorize_dialectic_participant(conn, session_id, actor_agent_id, roles) do
    with :ok <- authorize_dialectic_actor(conn, actor_agent_id) do
      authorize_dialectic_participant_membership(session_id, actor_agent_id, roles)
    end
  end

  defp authorize_dialectic_participant_membership(session_id, actor_agent_id, roles) do
    case UnitaresLeasePlane.DialecticSaga.get_session_principals(session_id) do
      {:ok, %{paused_agent_id: paused, reviewer_agent_id: reviewer}} ->
        allowed =
          Enum.any?(roles, fn
            :paused -> actor_agent_id == paused
            :reviewer -> actor_agent_id == reviewer
          end)

        if allowed, do: :ok, else: {:error, :identity_proof_invalid}

      {:ok, nil} ->
        {:error, :not_found}

      {:error, _reason} ->
        {:error, :identity_verification_unavailable}
    end
  end

  defp authorize_dialectic_resolution_participant(conn, session_id, actor_agent_id) do
    with :ok <- authorize_dialectic_actor(conn, actor_agent_id) do
      authorize_dialectic_resolution_membership(session_id, actor_agent_id)
    end
  end

  defp authorize_dialectic_resolution_membership(session_id, actor_agent_id) do
    case UnitaresLeasePlane.DialecticSaga.get_session_principals(session_id) do
      {:ok, %{paused_agent_id: paused, reviewer_agent_id: reviewer}} ->
        if actor_agent_id in [paused, reviewer],
          do: :ok,
          else: {:error, :session_identity_mismatch}

      {:ok, nil} ->
        {:error, :not_found}

      {:error, _reason} ->
        {:error, :identity_verification_unavailable}
    end
  end

  defp authorize_dialectic_reviewer_change(
         conn,
         session_id,
         actor_agent_id,
         new_reviewer_agent_id,
         claim_if_unassigned
       ) do
    with :ok <- authorize_dialectic_actor(conn, actor_agent_id) do
      authorize_dialectic_reviewer_membership(
        session_id,
        actor_agent_id,
        new_reviewer_agent_id,
        claim_if_unassigned
      )
    end
  end

  defp authorize_dialectic_reviewer_membership(
         session_id,
         actor_agent_id,
         new_reviewer_agent_id,
         claim_if_unassigned
       ) do
    case UnitaresLeasePlane.DialecticSaga.get_session_principals(session_id) do
      {:ok, %{reviewer_agent_id: reviewer}} ->
        allowed =
          if claim_if_unassigned do
            is_nil(reviewer) and actor_agent_id == new_reviewer_agent_id
          else
            not is_nil(reviewer) and actor_agent_id == reviewer
          end

        cond do
          claim_if_unassigned and not is_nil(reviewer) ->
            {:error, :reviewer_write_refused}

          allowed ->
            :ok

          true ->
            {:error, :identity_proof_invalid}
        end

      {:ok, nil} ->
        {:error, :not_found}

      {:error, _reason} ->
        {:error, :identity_verification_unavailable}
    end
  end

  defp authorize_dialectic_actor(conn, actor_agent_id) do
    IdentityBinding.authorize(
      actor_agent_id,
      IdentityBinding.proof_from_conn(conn),
      @dialectic_identity_surface,
      IdentityBinding.request_context(conn)
    )
  end

  defp identity_refusal(conn, :identity_proof_invalid) do
    json(conn, 403, %{
      ok: false,
      error: "permission_denied",
      reason: "identity_proof_invalid"
    })
  end

  defp identity_refusal(conn, :identity_proof_replayed) do
    json(conn, 403, %{
      ok: false,
      error: "permission_denied",
      reason: "identity_proof_replayed"
    })
  end

  defp identity_refusal(conn, :identity_verification_unavailable) do
    json(conn, 503, %{
      ok: false,
      error: "service_unavailable",
      reason: "identity_verification_unavailable"
    })
  end

  defp identity_refusal(conn, _reason) do
    json(conn, 503, %{
      ok: false,
      error: "service_unavailable",
      reason: "identity_verification_unavailable"
    })
  end

  defp surface_kind(surface_id) when is_binary(surface_id) do
    surface_id |> String.split(":", parts: 2) |> List.first()
  end

  defp extract_acquire_params(%{} = body) do
    # surface_kind dropped from required + params map per RFC v0.8 §7.2.3:
    # post-migration-026, surface_kind is a generated column derived from
    # split_part(surface_id, ':', 1). Including it in the Repo INSERT params
    # would raise `ERROR: column "surface_kind" is a generated column`.
    # Caller-supplied surface_kind in the body is silently ignored.
    required = ["surface_id", "holder_agent_uuid", "holder_kind", "ttl_s"]
    missing = Enum.filter(required, fn k -> is_nil(Map.get(body, k)) end)
    raw_surface_id = Map.get(body, "surface_id")

    # PR 7 — server-side canonicalization (RFC v0.8 §7.12.1). Mirror of the
    # Python field_validator on AcquireRequest.surface_id; prevents split-brain
    # from non-Python callers (curl, future Hermes/Codex/Elixir clients).
    canonical_or_error =
      if is_binary(raw_surface_id), do: Canonicalize.canonicalize(raw_surface_id), else: nil

    cond do
      missing != [] ->
        {:error, "missing required fields: #{Enum.join(missing, ", ")}"}

      not is_binary(raw_surface_id) ->
        {:error, "surface_id must be a string"}

      match?({:error, _}, canonical_or_error) ->
        {:error, reason} = canonical_or_error
        {:error, "surface_id canonicalization failed: #{reason}"}

      Map.get(body, "holder_class") == "role" ->
        # RFC §4.4 line 481: roles cannot hold leases — surface this as
        # application-layer permission_denied with a machine-readable reason,
        # NOT as schema_invalid. holder_class is structurally valid; the
        # rejection is a policy decision, not a malformed request. Closes
        # §9 gate `test http_router returns 200 on permission_denied`.
        {:permission_denied, "role_holders_unsupported"}

      Map.get(body, "holder_class") not in [nil, "process_instance", "substrate_earned"] ->
        # Unknown/unsupported holder_class values (anything that isn't
        # process_instance, substrate_earned, or the policy-rejected "role")
        # remain schema_invalid — they're genuinely malformed input.
        {:error, "holder_class must be process_instance or substrate_earned (RFC §7.1)"}

      not is_integer(Map.get(body, "ttl_s")) ->
        {:error, "ttl_s must be an integer"}

      Map.get(body, "ttl_s") <= 0 or Map.get(body, "ttl_s") > 3600 ->
        {:error, "ttl_s must be in (0, 3600]"}

      true ->
        {:ok, canonical_surface_id} = canonical_or_error

        # RFC §7.13: optional substrate_state + substrate_state_observed_at.
        # Both nullable; type-checked here. Pair-coherence + resident-kind-only
        # + sensor.status enforcement happens in the DB CHECKs (typed-error
        # path returns 422 with the constraint name).
        substrate_state = Map.get(body, "substrate_state")
        holder_subject = Map.get(body, "holder_subject")

        substrate_observed_at =
          case Map.get(body, "substrate_state_observed_at") do
            nil ->
              {:ok, nil}

            iso when is_binary(iso) ->
              case DateTime.from_iso8601(iso) do
                {:ok, dt, _} -> {:ok, dt}
                _ -> {:error, "substrate_state_observed_at must be ISO-8601 timestamp"}
              end

            _ ->
              {:error, "substrate_state_observed_at must be ISO-8601 timestamp"}
          end

        cond do
          not is_nil(holder_subject) and not valid_principal_component?(holder_subject) ->
            {:error,
             "holder_subject must be a non-empty string up to 256 bytes without whitespace"}

          substrate_state != nil and not is_map(substrate_state) ->
            {:error, "substrate_state must be a JSON object"}

          match?({:error, _}, substrate_observed_at) ->
            {:error, detail} = substrate_observed_at
            {:error, detail}

          true ->
            {:ok, observed_at} = substrate_observed_at

            {:ok,
             %{
               surface_id: canonical_surface_id,
               holder_agent_uuid: body["holder_agent_uuid"],
               requested_holder_subject: holder_subject,
               holder_class: Map.get(body, "holder_class", "process_instance"),
               holder_kind: body["holder_kind"],
               ttl_s: body["ttl_s"],
               intent: Map.get(body, "intent"),
               audit_session:
                 UnitaresLeasePlane.SessionRef.reference(Map.get(body, "audit_session")),
               holder_pid: Map.get(body, "holder_pid"),
               substrate_state: substrate_state,
               substrate_state_observed_at: observed_at
             }}
        end
    end
  end

  defp extract_acquire_params(_), do: {:error, "body must be a JSON object"}

  # Route the acquire to the correct lease lifecycle based on the surface scheme.
  #
  # `file://` surfaces are file-edit leases from the plugin's per-edit hook —
  # one-shot / session-scoped and MUST self-heal if the editing session dies
  # without releasing. They take the `remote_heartbeat` path: a pure DB row with
  # NO auto-renewing LeaseHolder, reaped by the Reaper at `expires_at` (the
  # editor's post-edit heartbeat extends it while the session is alive). Before
  # this, every file edit spawned an immortally-auto-renewing local_beam holder
  # that locked the file for the BEAM process's lifetime — memory files, with
  # their stable cross-session path, stayed locked for hours/days.
  #
  # `agent:/` surfaces are ephemeral-agent PRESENCE rows from the BEAM agent
  # orchestrator (elixir/agent_orchestrator). `maintenance:/` surfaces are
  # short-lived cleanup/repair jobs. Both are session-scoped like file edits and
  # MUST self-heal if the caller dies without releasing. They take the same
  # remote_heartbeat (pure-TTL-row) path. See migrations 042 and 049.
  #
  # Every other surface (resident:/ presence, migration:/, etc.) keeps the
  # local_beam auto-renew path. Residents are intentionally long-lived and rely
  # on server-side auto-renew for continuity, so the routing is scoped to the
  # file + agent + maintenance schemes precisely so it CANNOT regress resident
  # coordination.
  defp acquire_for_surface(%{surface_id: surface_id} = params)
       when is_binary(surface_id) do
    if String.starts_with?(surface_id, "file://") or
         String.starts_with?(surface_id, "maintenance:/") or
         String.starts_with?(surface_id, "agent:/") do
      UnitaresLeasePlane.acquire_remote_heartbeat(params)
    else
      UnitaresLeasePlane.acquire_local_beam(params)
    end
  end

  defp acquire_for_surface(params), do: UnitaresLeasePlane.acquire_local_beam(params)

  defp extract_create_params(%{"session_id" => sid, "paused_agent_id" => paused} = body)
       when is_binary(sid) and byte_size(sid) > 0 and is_binary(paused) and byte_size(paused) > 0 do
    optional =
      ~w(reviewer_agent_id session_type topic reason discovery_id dispute_type
                  max_synthesis_rounds synthesis_round paused_agent_state trigger_source phase status)

    params =
      Enum.reduce(optional, %{session_id: sid, paused_agent_id: paused}, fn key, acc ->
        case Map.get(body, key) do
          nil -> acc
          val -> Map.put(acc, String.to_atom(key), val)
        end
      end)

    {:ok, params}
  end

  defp extract_create_params(_),
    do: {:error, "session_id and paused_agent_id (non-empty strings) required"}

  defp extract_resolve_params(
         %{
           "session_id" => session_id,
           "paused_agent_id" => paused,
           "reviewer_agent_id" => reviewer,
           "resolution" => resolution
         } = body
       )
       when is_binary(session_id) and byte_size(session_id) > 0 and
              is_binary(paused) and byte_size(paused) > 0 and
              is_binary(reviewer) and byte_size(reviewer) > 0 and is_map(resolution) do
    # status is optional, defaults to "resolved"; the phase/revision fields are
    # optional for old clients but, when supplied, fence the exact protocol
    # frontier on which the terminal decision was computed.
    status = Map.get(body, "status", "resolved")
    expected_phase = Map.get(body, "expected_phase")
    expected_revision = Map.get(body, "expected_transcript_revision")
    expected_awaiting = Map.get(body, "expected_awaiting_facilitation")
    actor_agent_id = Map.get(body, "actor_agent_id", reviewer)

    expected_updated_at =
      case Map.get(body, "expected_updated_at") do
        nil ->
          nil

        iso when is_binary(iso) ->
          case DateTime.from_iso8601(iso) do
            {:ok, value, _offset} -> value
            _ -> :invalid
          end

        _ ->
          :invalid
      end

    cond do
      status not in ["resolved", "failed"] ->
        {:error, "status must be 'resolved' or 'failed'"}

      not is_nil(expected_phase) and
          (not is_binary(expected_phase) or byte_size(expected_phase) == 0) ->
        {:error, "expected_phase must be a non-empty string or null"}

      not is_nil(expected_revision) and
          (not is_integer(expected_revision) or expected_revision < 0) ->
        {:error, "expected_transcript_revision must be a non-negative integer or null"}

      not is_nil(expected_awaiting) and not is_boolean(expected_awaiting) ->
        {:error, "expected_awaiting_facilitation must be a boolean or null"}

      not is_binary(actor_agent_id) or byte_size(actor_agent_id) == 0 ->
        {:error, "actor_agent_id must be a non-empty string"}

      expected_updated_at == :invalid ->
        {:error, "expected_updated_at must be an ISO-8601 timestamp or null"}

      true ->
        {:ok,
         %{
           session_id: session_id,
           paused_agent_id: paused,
           reviewer_agent_id: reviewer,
           actor_agent_id: actor_agent_id,
           resolution_payload: resolution,
           status: status,
           expected_phase: expected_phase,
           expected_transcript_revision: expected_revision,
           expected_awaiting_facilitation: expected_awaiting,
           expected_updated_at: expected_updated_at
         }}
    end
  end

  defp extract_resolve_params(_),
    do:
      {:error,
       "session_id, paused_agent_id, reviewer_agent_id (non-empty strings) and resolution (object) required"}

  defp extract_release_params(%{"lease_id" => lease_id} = body)
       when is_binary(lease_id) and byte_size(lease_id) > 0 do
    reason = Map.get(body, "release_reason", "normal")

    cond do
      # RFC §7.10: force-release requires the elevated bearer at the contract
      # layer. The /v1/lease/release endpoint is gated by the regular bearer
      # (HTTPAuth), so accepting release_reason='forced' here would route
      # around the operator-only authority check. Reject as application-layer
      # permission_denied with a machine-readable reason that points the
      # caller at the correct endpoint.
      reason == "forced" ->
        {:permission_denied, "forced_release_requires_force_release_endpoint"}

      reason in [
        "normal",
        "down_local",
        "reaped_after_supervisor_failed",
        "reaped_local_ttl",
        "reaped_remote_ttl",
        "handoff",
        # A client releasing its OWN lease that it recognized via a
        # held_by_other naming a holder uuid it minted for an earlier acquire
        # whose response was lost (2026-08-01 incident). Distinct from
        # 'normal' so span-based analyses of legitimate long holds don't
        # absorb reclaimed orphans' spans.
        "reclaimed_lost_acquire"
      ] ->
        {:ok, lease_id, reason}

      true ->
        {:error, "invalid release_reason"}
    end
  end

  defp extract_release_params(_), do: {:error, "lease_id required"}

  # /v1/lease/force-release takes only lease_id. release_reason is implicit
  # ('forced') so callers can't accidentally bypass the elevated-bearer gate
  # by, e.g., passing release_reason='normal'.
  defp extract_force_release_params(%{} = body) do
    case Map.get(body, "lease_id") do
      lease_id when is_binary(lease_id) and byte_size(lease_id) > 0 ->
        {:ok, lease_id}

      _ ->
        {:error, "lease_id required"}
    end
  end

  defp extract_force_release_params(_), do: {:error, "lease_id required"}

  defp extract_handoff_offer_params(%{} = body) do
    lease_id = Map.get(body, "lease_id")
    to_holder_agent_uuid = Map.get(body, "to_holder_agent_uuid")
    to_holder_issuer = Map.get(body, "to_holder_issuer")
    to_holder_subject = Map.get(body, "to_holder_subject")
    ttl_s = Map.get(body, "ttl_s")

    cond do
      not (is_binary(lease_id) and byte_size(lease_id) > 0) ->
        {:error, "lease_id required"}

      not (is_binary(to_holder_agent_uuid) and byte_size(to_holder_agent_uuid) > 0) ->
        {:error, "to_holder_agent_uuid required"}

      not valid_uuid?(lease_id) ->
        {:error, "lease_id must be a valid UUID"}

      not valid_uuid?(to_holder_agent_uuid) ->
        {:error, "to_holder_agent_uuid must be a valid UUID"}

      is_nil(to_holder_issuer) and not IdentityBinding.single_or_no_trusted_issuer?() ->
        {:error, "to_holder_issuer required when multiple trusted issuers are configured"}

      not is_nil(to_holder_issuer) and not valid_principal_component?(to_holder_issuer) ->
        {:error, "to_holder_issuer must be a non-empty string up to 256 bytes without whitespace"}

      not is_nil(to_holder_subject) and not valid_principal_component?(to_holder_subject) ->
        {:error,
         "to_holder_subject must be a non-empty string up to 256 bytes without whitespace"}

      not is_integer(ttl_s) ->
        {:error, "ttl_s must be an integer"}

      ttl_s <= 0 or ttl_s > 3600 ->
        {:error, "ttl_s must be in (0, 3600]"}

      true ->
        {:ok, lease_id, to_holder_agent_uuid, ttl_s,
         [to_holder_issuer: to_holder_issuer, to_holder_subject: to_holder_subject]}
    end
  end

  defp extract_handoff_offer_params(_), do: {:error, "body must be a JSON object"}

  defp valid_principal_component?(value), do: IdentityBinding.valid_principal_component?(value)

  defp extract_handoff_accept_params(%{"handoff_id" => handoff_id})
       when is_binary(handoff_id) and byte_size(handoff_id) > 0 do
    {:ok, handoff_id}
  end

  defp extract_handoff_accept_params(_), do: {:error, "handoff_id required"}

  @msg_ttl_max_s 604_800
  @msg_inbox_limit_max 100
  # Plug.Parsers caps the whole body; this caps the part that gets stored, so a
  # single message cannot become the thing that fills the table.
  @msg_envelope_max_bytes 64_000

  # `Repo.uuid_to_binary/1` has clauses only for a 16-byte binary and a
  # well-formed 36-char UUID; anything else raises FunctionClauseError, which
  # Plug.ErrorHandler renders as 503 service_unavailable. A caller's typo is not
  # an outage, so shape-check here and return 422. `recipient_agent_uuid` and
  # `response_to_id` are never identity-verified (only the sender is), so they
  # reach the repo unvalidated unless this does it.
  defp valid_uuid?(
         <<a::binary-size(8), ?-, b::binary-size(4), ?-, c::binary-size(4), ?-, d::binary-size(4),
           ?-, e::binary-size(12)>>
       ) do
    match?({:ok, _}, Base.decode16(a <> b <> c <> d <> e, case: :mixed))
  end

  defp valid_uuid?(_), do: false

  defp extract_msg_send_params(%{} = body) do
    topic = Map.get(body, "topic")
    sender = Map.get(body, "sender_agent_uuid")
    recipient = Map.get(body, "recipient_agent_uuid")
    envelope = Map.get(body, "envelope", %{})
    response_to_id = Map.get(body, "response_to_id")
    ttl_s = Map.get(body, "ttl_s")

    cond do
      not (is_binary(topic) and byte_size(topic) > 0) ->
        {:error, "topic required"}

      not (is_binary(sender) and byte_size(sender) > 0) ->
        {:error, "sender_agent_uuid required"}

      not (is_binary(recipient) and byte_size(recipient) > 0) ->
        {:error, "recipient_agent_uuid required"}

      not valid_uuid?(sender) ->
        {:error, "sender_agent_uuid must be a UUID"}

      not valid_uuid?(recipient) ->
        {:error, "recipient_agent_uuid must be a UUID"}

      not is_map(envelope) ->
        {:error, "envelope must be a JSON object"}

      byte_size(Jason.encode!(envelope)) > @msg_envelope_max_bytes ->
        {:error, "envelope exceeds #{@msg_envelope_max_bytes} bytes"}

      not (is_nil(response_to_id) or valid_uuid?(response_to_id)) ->
        {:error, "response_to_id must be a UUID"}

      not is_integer(ttl_s) ->
        {:error, "ttl_s must be an integer"}

      ttl_s <= 0 or ttl_s > @msg_ttl_max_s ->
        {:error, "ttl_s must be in (0, #{@msg_ttl_max_s}]"}

      true ->
        # Canonicalize server-side, exactly as acquire does: two agents naming
        # one topic differently must land in one conversation, and the client
        # is not the authority on that.
        case Canonicalize.canonicalize(topic) do
          {:ok, canonical_topic} ->
            {:ok,
             %{
               topic: canonical_topic,
               sender_agent_uuid: sender,
               recipient_agent_uuid: recipient,
               envelope: envelope,
               response_to_id: response_to_id,
               ttl_s: ttl_s
             }}

          {:error, reason} ->
            {:error, "topic #{reason}"}
        end
    end
  end

  defp extract_msg_send_params(_), do: {:error, "body must be a JSON object"}

  defp extract_msg_inbox_params(%{} = body) do
    recipient = Map.get(body, "recipient_agent_uuid")
    limit = Map.get(body, "limit", 20)

    cond do
      not (is_binary(recipient) and byte_size(recipient) > 0) ->
        {:error, "recipient_agent_uuid required"}

      not valid_uuid?(recipient) ->
        {:error, "recipient_agent_uuid must be a UUID"}

      not is_integer(limit) ->
        {:error, "limit must be an integer"}

      limit <= 0 or limit > @msg_inbox_limit_max ->
        {:error, "limit must be in (0, #{@msg_inbox_limit_max}]"}

      true ->
        {:ok, recipient, limit}
    end
  end

  defp extract_msg_inbox_params(_), do: {:error, "body must be a JSON object"}

  defp present_message(%{} = message) do
    %{
      message_id: message.message_id,
      topic: message.topic,
      sender_agent_uuid: message.sender_agent_uuid,
      recipient_agent_uuid: message.recipient_agent_uuid,
      envelope: message.envelope,
      response_to_id: message.response_to_id,
      reply_depth: message.reply_depth,
      delivery_state: message.delivery_state,
      created_at: iso(message.created_at),
      expires_at: iso(message.expires_at),
      delivered_at: iso(message.delivered_at)
    }
  end

  defp present_lease(%{} = lease) do
    %{
      lease_id: lease.lease_id,
      surface_id: lease.surface_id,
      surface_kind: lease.surface_kind,
      holder_agent_uuid: lease.holder_agent_uuid,
      holder_issuer: Map.get(lease, :holder_issuer),
      holder_subject: Map.get(lease, :holder_subject),
      holder_class: lease.holder_class,
      holder_kind: lease.holder_kind,
      holder_pid: lease.holder_pid,
      heartbeat_required: lease.heartbeat_required,
      intent: lease.intent,
      acquired_at: iso(lease.acquired_at),
      expires_at: iso(lease.expires_at),
      last_heartbeat_at: iso(lease.last_heartbeat_at),
      released_at: iso(lease.released_at),
      release_reason: lease.release_reason,
      active_effect_id: Map.get(lease, :effect_fence),
      audit_session: lease.audit_session,
      original_ttl_s: lease.original_ttl_s,
      earned_status: lease.earned_status,
      # RFC §7.13: include substrate columns so callers reading via /v1/lease/status
      # see what they wrote (PR 1 §7.13.6 touch-list "Elixir router — response shape").
      substrate_state: Map.get(lease, :substrate_state),
      substrate_state_observed_at: iso(Map.get(lease, :substrate_state_observed_at))
    }
  end

  defp iso(nil), do: nil
  defp iso(%DateTime{} = dt), do: DateTime.to_iso8601(dt)

  # Wave 2 §"Lease-integration boundary hardening" — versioned contracts.
  # Every response from this router carries a `protocol_version` field so
  # clients can detect server/client shape skew without having to enumerate
  # every endpoint. Bump when response shapes change in a way that requires
  # a coordinated client/server deploy. The Python client
  # (src/lease_plane/client.py) keeps its own constant and logs a WARNING
  # on mismatch (does NOT fail) during the rollout grace window — see
  # `tests/test_lease_plane_protocol_version.py`. URL versioning (/v1/lease/*)
  # remains the major-version axis; `protocol_version` is the finer-grained
  # shape-version axis within /v1.
  @protocol_version "v1.0"

  @doc """
  Boundary protocol version. Public so tests on the Elixir side can pin
  the constant; Python-side callers don't reach this directly — they
  receive it in every response body as the `protocol_version` field.
  """
  @spec protocol_version() :: String.t()
  def protocol_version, do: @protocol_version

  defp json(conn, status, body) do
    versioned_body = Map.put(body, :protocol_version, @protocol_version)

    conn
    |> Plug.Conn.put_resp_content_type("application/json")
    |> Plug.Conn.send_resp(status, Jason.encode!(versioned_body))
  end

  # Unauthenticated liveness probe — the deliberate, single, static exception
  # to the fail-closed posture (see the `plug(:liveness)` site for rationale).
  # Exact match only: `["health"]` on GET. POST /health, /health/anything,
  # /healthz and /v1/lease/health all fall through to HTTPAuth unchanged.
  # Must halt (the private `json/3` above does not), so replicate the
  # three-line send inline as HTTPAuth.send_json does. `protocol_version()`
  # (the function, not the attribute) avoids attribute-ordering issues.
  #
  # `build_sha` is the boot commit, resolved once at application start and read
  # from app env here, so the body stays static and DB-free. It is what
  # `deploy-status.sh`'s `build_sha()` helper scrapes (it curls the
  # unauthenticated /health, as it does for the governance MCP). Without it the
  # lease plane could never report CURRENT or STALE at all — its `hot-reload`
  # row was hardcoded to "up => HOT-RELOAD", so running-code drift on this one
  # service was structurally invisible.
  defp liveness(%Plug.Conn{method: "GET", path_info: ["health"]} = conn, _opts) do
    body = %{
      ok: true,
      status: "ok",
      service: "lease-plane",
      build_sha: UnitaresLeasePlane.BuildInfo.build_sha(),
      protocol_version: protocol_version()
    }

    conn
    |> Plug.Conn.put_resp_content_type("application/json")
    |> Plug.Conn.send_resp(200, Jason.encode!(body))
    |> Plug.Conn.halt()
  end

  defp liveness(conn, _opts), do: conn

  defp safe_reason(%module{}), do: inspect(module)
  defp safe_reason(reason) when is_atom(reason), do: Atom.to_string(reason)
  defp safe_reason(reason) when is_binary(reason), do: redact_sensitive(reason)

  defp safe_reason(reason) do
    reason
    |> inspect(limit: 5, printable_limit: 120)
    |> redact_sensitive()
  end

  defp redact_sensitive(text) do
    Regex.replace(
      ~r/(password|token|secret|authorization|bearer)(\s*[=:]\s*)[^\s,}\]]+/i,
      text,
      "\\1\\2[REDACTED]"
    )
  end
end
