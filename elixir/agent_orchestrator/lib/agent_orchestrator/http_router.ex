defmodule AgentOrchestrator.HTTPRouter do
  @moduledoc """
  HTTP control surface for the ephemeral-agent orchestrator — the "spawn / list
  / stop agents from outside BEAM" capability deferred in
  `docs/proposals/active/agent-orchestrator-beam-v0.md`.

  Without this, the only way to drive the orchestrator was to BE Elixir code
  running inside the same VM. This surface lets a Python/TS/shell caller (the
  dispatch worker, a CLI, a future MCP shim) drive the same `AgentOrchestrator`
  facade over localhost HTTP.

  ## Routes

      GET    /v1/health             liveness + live-agent count
      POST   /v1/agents             spawn a supervised ephemeral agent
      GET    /v1/executions             list live execution ids
      GET    /v1/executions/:id         snapshot (captured output + status), no block
      POST   /v1/executions/:id/await   block until exit (or `timeout_ms`)
      DELETE /v1/executions/:id         stop exactly that execution

  The original `/v1/agents/:id` lifecycle routes remain compatibility aliases
  for the execution routes. `POST /v1/agents` returns both `execution_id` and
  the legacy `agent_id` field; for HTTP-created executions those values are
  identical. New callers should persist and use `execution_id`.

  `POST /v1/agents` also accepts an optional `Idempotency-Key` header. The
  production ledger persists only hashes + execution metadata in PostgreSQL,
  so same key + same material spec replays the original execution id across
  orchestrator restarts; same key + a different spec returns
  `idempotency_conflict`. A retry that finds a crash-ambiguous reservation
  returns `idempotency_outcome_unknown` rather than risking a duplicate spawn.
  Deployment order and replay operations are documented in
  `docs/operations/agent-orchestrator-idempotency.md`.

  ## Trust boundary

  Bind is local-only (`127.0.0.1`, enforced in `Application`) and every route is
  bearer-gated by `AgentOrchestrator.HTTPAuth`, which fails closed. `POST
  /v1/agents` spawns an OS process, so this is an authenticated RCE surface by
  design — the same capability the in-VM `AgentOrchestrator.run/1` already has,
  exposed over one localhost trust boundary. An optional `:cmd_allowlist`
  (config, default `nil` = parity with the in-VM API) restricts which
  executables a caller may spawn.

  ## Profile spawns

  A body carrying `profile` names one of the operator's launch profiles
  (`AgentOrchestrator.Profiles`) and may set only `vars`, `max_runtime_ms`,
  `max_output_lines` and, where the profile accepts it, `lineage`. Everything
  that decides what runs is fixed by the profile. Raw spawns (`cmd`, `args`,
  `env`, `cd`, ...) stay available while `AGENT_ORCHESTRATOR_RAW_SPAWN` is
  `allow`, which is the default only when no profiles file is configured.
  `/v1/health` reports the profile state and the raw-spawn mode.

  A profile marked `write_capable` lets its agent change files. With
  `AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN` set, such a profile starts only for
  a request that presented that token; the shared bearer gets 403
  `write_profile_requires_write_token`. The check runs before admission and
  before a keyed retry is replayed. Without the variable the shared bearer
  starts every profile, as before. `/v1/health` reports `write_token` as
  `set` or `unset`.

  An execution remembers, from the moment it starts, whether its profile was
  write-capable. With the write token set, the routes that read, await or
  stop one execution answer the shared bearer for such an execution exactly
  as they answer an unknown id (404 `not_found`), and the two list routes
  leave it out. The write token sees every execution. Without the variable
  these routes behave as before.

  ## Envelope

  Every response is `{ok: boolean, ...}` JSON with a `protocol_version` field.
  Errors are typed (`schema_invalid` / `permission_denied` / `not_found` /
  `lease_denied` / `idempotency_conflict` / `idempotency_outcome_unknown` /
  `idempotency_unavailable` / `await_timeout` / `unknown_profile` /
  `profiles_unavailable` / `profile_unconfigured` / `profile_changed` / `rate_limited` /
  `write_profile_requires_write_token` / `service_unavailable`) rather than leaky
  HTML — same typed-absence discipline as the lease plane router.
  """

  use Plug.Router
  use Plug.ErrorHandler

  require Logger

  alias AgentOrchestrator.AgentRunner
  alias AgentOrchestrator.HTTPAuth
  alias AgentOrchestrator.Profiles

  @protocol_version "v0.2"

  plug(:match)

  # Auth BEFORE parsing: an unauthenticated caller must not be able to reach the
  # spawn path or probe routes by sending a body. Bearer auth reads only the
  # authorization header, so it needs no parsed body.
  plug(HTTPAuth)

  # SafeParsers wraps Plug.Parsers so malformed JSON / wrong media type become
  # typed 422 / 415 at one named site, rather than Bandit's default empty 400
  # (relying on Plug.ErrorHandler for that is unreliable — see SafeParsers).
  plug(AgentOrchestrator.SafeParsers,
    parsers: [:json],
    # The pre-1.21 Plug JSON default, kept explicit (Plug 1.21 lowers it to 1 MB).
    length: 8_000_000,
    pass: ["application/json"],
    json_decoder: Jason
  )

  plug(:dispatch)

  # Backstop: anything raised inside a route handler becomes a redacted 503
  # (full error logged server-side only). Parse errors are handled upstream by
  # SafeParsers, so they never reach here.
  @impl Plug.ErrorHandler
  def handle_errors(conn, %{kind: kind, reason: reason}) do
    Logger.error("agent orchestrator HTTP error: #{Exception.format_banner(kind, reason)}")
    json(conn, 503, %{ok: false, error: "service_unavailable", reason: "internal error"})
  end

  # ---------- routes ----------

  get "/v1/health" do
    json(conn, 200, %{
      ok: true,
      status: "ok",
      active_agents: AgentOrchestrator.count(),
      idempotency: AgentOrchestrator.SpawnGate.status(),
      profiles: Profiles.status(),
      write_token: if(HTTPAuth.write_token(), do: "set", else: "unset")
    })
  end

  # Aggregate of the lifecycle telemetry since boot. Behind the same bearer as
  # everything else: spawn counts and command names are operational detail about
  # what the fleet is running, not public information.
  get "/v1/metrics" do
    json(conn, 200, %{ok: true, metrics: AgentOrchestrator.Metrics.snapshot()})
  end

  post "/v1/agents" do
    if is_map(conn.body_params) and Map.has_key?(conn.body_params, "profile"),
      do: profile_spawn(conn),
      else: raw_spawn(conn)
  end

  get "/v1/agents" do
    ids =
      if HTTPAuth.write_authorized?(conn),
        do: AgentOrchestrator.list(),
        else: AgentRunner.list_not_write_capable()

    json(conn, 200, %{ok: true, agents: ids, count: length(ids)})
  end

  get "/v1/agents/:id" do
    snapshot_response(conn, id)
  end

  post "/v1/agents/:id/await" do
    await_response(conn, id)
  end

  delete "/v1/agents/:id" do
    stop_response(conn, id)
  end

  get "/v1/executions" do
    details = Enum.filter(AgentOrchestrator.list_details(), &visible?(conn, &1))
    ids = Enum.map(details, & &1.execution_id)

    json(conn, 200, %{
      ok: true,
      executions: ids,
      execution_details: Enum.map(details, &present_execution/1),
      count: length(ids)
    })
  end

  get "/v1/executions/:id" do
    snapshot_response(conn, id)
  end

  post "/v1/executions/:id/await" do
    await_response(conn, id)
  end

  delete "/v1/executions/:id" do
    stop_response(conn, id)
  end

  match _ do
    json(conn, 404, %{ok: false, error: "not_found"})
  end

  # ---------- profile spawn ----------

  defp profile_spawn(conn) do
    with {:ok, idempotency_key} <- fetch_idempotency_key(conn),
         {:ok, prepared} <- prepare_profile(conn.body_params),
         # Before spawn_admitted/2, which both admits a new start and replays
         # a keyed one: neither happens for a request refused here.
         :ok <- write_allowed(conn, prepared) do
      case spawn_admitted(prepared, idempotency_key) do
        {:ok, execution_id, disposition} ->
          status = if disposition == :idempotent, do: 200, else: 201

          json(conn, status, %{
            ok: true,
            execution_id: execution_id,
            idempotent: disposition == :idempotent,
            profile: prepared.profile,
            agent_id: execution_id
          })

        {:error, reason} ->
          spawn_error(conn, reason)
      end
    else
      {:error, {:profile, code, detail}} ->
        {status, error} = profile_error(code)
        json(conn, status, %{ok: false, error: error, detail: detail})

      {:error, :write_token_required} ->
        json(conn, 403, %{
          ok: false,
          error: "write_profile_requires_write_token",
          reason:
            "this profile is write-capable; present AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN as the bearer"
        })

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  # The profile's own attribute decides, never its name. `prepared` is one
  # reading of the loaded profiles, and its revision covers the attribute:
  # admission refuses the request as changed (`profile_changed`) if a reload
  # has altered the attribute since, so nothing starts on a stale answer.
  defp write_allowed(conn, prepared) do
    if prepared.write_capable and not HTTPAuth.write_authorized?(conn),
      do: {:error, :write_token_required},
      else: :ok
  end

  defp prepare_profile(body) do
    case Profiles.prepare(body) do
      {:ok, prepared} -> {:ok, prepared}
      {:error, code, detail} -> {:error, {:profile, code, detail}}
    end
  end

  defp profile_error(:schema_invalid), do: {422, "schema_invalid"}
  defp profile_error(:unknown_profile), do: {422, "unknown_profile"}
  defp profile_error(:profiles_unavailable), do: {503, "profiles_unavailable"}
  defp profile_error(:profile_unconfigured), do: {503, "profile_unconfigured"}
  defp profile_error(:rate_limited), do: {429, "rate_limited"}
  defp profile_error(:profile_changed), do: {409, "profile_changed"}

  # Admission runs once a start is known to be new: for a keyed request,
  # inside SpawnGate after a started key has replayed. It ties a slot to the
  # execution id and resolves the secrets, which reach the runner only behind
  # a closure, so no timeout message or report can print them.
  defp admit(prepared) do
    fn execution_id ->
      case Profiles.admit(prepared.profile, prepared.revision, execution_id) do
        {:ok, secret_env} ->
          # The execution carries the attribute this request was checked
          # and admitted on (the revision covers it), for as long as it and
          # its retained result exist.
          spec =
            prepared.spec
            |> Map.put(:secret_env, fn -> secret_env end)
            |> Map.put(:write_capable, prepared.write_capable)

          {:ok, spec, &admission_outcome(execution_id, &1)}

        {:error, code, detail} ->
          {:error, {:profile, code, detail}}
      end
    end
  end

  defp admission_outcome(execution_id, :started), do: Profiles.started(execution_id)
  defp admission_outcome(execution_id, :failed), do: Profiles.refund(execution_id)

  defp spawn_admitted(prepared, nil) do
    execution_id = AgentOrchestrator.AgentRunner.generate_execution_id()

    case admit(prepared).(execution_id) do
      {:ok, spec, on_outcome} ->
        case AgentOrchestrator.AgentSupervisor.start_reserved_agent(spec, execution_id) do
          {:ok, ^execution_id, _pid} ->
            on_outcome.(:started)
            {:ok, execution_id, :new}

          {:error, reason} ->
            on_outcome.(:failed)
            {:error, reason}
        end

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp spawn_admitted(prepared, idempotency_key) do
    case AgentOrchestrator.SpawnGate.start_agent(
           idempotency_key,
           prepared.digest,
           prepared.spec,
           admit(prepared)
         ) do
      {:ok, execution_id, _pid, disposition} -> {:ok, execution_id, disposition}
      {:error, reason} -> {:error, reason}
    end
  end

  # ---------- raw spawn ----------

  defp raw_spawn(conn) do
    with :ok <- raw_allowed(),
         {:ok, spec} <- build_spec(conn.body_params),
         {:ok, idempotency_key} <- fetch_idempotency_key(conn),
         :ok <- check_allowed(spec.cmd) do
      case spawn(spec, idempotency_key) do
        {:ok, execution_id, disposition} ->
          status = if disposition == :idempotent, do: 200, else: 201

          json(conn, status, %{
            ok: true,
            execution_id: execution_id,
            idempotent: disposition == :idempotent,
            # Compatibility alias for v0.1 clients. HTTP callers cannot set a
            # logical agent_id, so this is exactly the execution handle.
            agent_id: execution_id
          })

        {:error, reason} ->
          spawn_error(conn, reason)
      end
    else
      {:error, :cmd_not_allowed, cmd} ->
        json(conn, 403, %{
          ok: false,
          error: "permission_denied",
          reason: "cmd not in allowlist: #{cmd}"
        })

      {:error, :raw_spawn_denied} ->
        json(conn, 403, %{
          ok: false,
          error: "permission_denied",
          reason: "raw spawns are disabled (AGENT_ORCHESTRATOR_RAW_SPAWN=deny); name a profile"
        })

      {:error, detail} ->
        json(conn, 422, %{ok: false, error: "schema_invalid", detail: detail})
    end
  end

  defp raw_allowed do
    if Profiles.raw_spawn_mode() == :allow, do: :ok, else: {:error, :raw_spawn_denied}
  end

  # ---------- spec translation (JSON body -> AgentRunner spec) ----------

  # Translate the JSON body (string keys) into the runner spec (atom keys) via a
  # FIXED whitelist. We never `String.to_atom/1` on caller input — that is atom
  # exhaustion and is how a control surface leaks into the VM's atom table.
  defp build_spec(body) when is_map(body) do
    with {:ok, cmd} <- fetch_cmd(body),
         {:ok, args} <- fetch_args(body),
         {:ok, env} <- fetch_env(body),
         {:ok, cd} <- fetch_string(body, "cd"),
         {:ok, max_lines} <- fetch_max_lines(body),
         {:ok, max_runtime} <- fetch_max_runtime(body),
         {:ok, lease} <- fetch_lease(body),
         {:ok, lineage} <- fetch_lineage(body),
         {:ok, server_url} <- fetch_string(body, "server_url"),
         {:ok, client_session_id} <- fetch_string(body, "client_session_id"),
         {:ok, stdin} <- fetch_stdin(body) do
      spec =
        %{cmd: cmd, args: args, env: env}
        |> put_opt(:stdin, stdin)
        |> put_opt(:cd, cd)
        |> put_opt(:max_output_lines, max_lines)
        |> put_opt(:max_runtime_ms, max_runtime)
        |> put_opt(:lineage, lineage)
        |> put_opt(:server_url, server_url)
        |> put_opt(:client_session_id, client_session_id)
        |> put_lease(lease)

      {:ok, spec}
    end
  end

  defp build_spec(_), do: {:error, "body must be a JSON object"}

  # How the child's stdin is wired. Ports always give a spawned child an open
  # stdin pipe, and this server has no way to write to it — there is no
  # `Port.command` call and no route that feeds a child input — so an open stdin
  # is unusable by construction. It is also actively harmful: CLIs that read
  # stdin when it is not a TTY (`claude -p`, `codex exec`) block on it forever
  # and only die to the max-runtime backstop. Hence `close` is the default.
  # `pipe` restores the raw Port behaviour for a caller that wants it.
  defp fetch_stdin(body) do
    case Map.get(body, "stdin") do
      nil -> {:ok, nil}
      s when s in ["close", "pipe"] -> {:ok, s}
      _ -> {:error, ~s(stdin must be "close" or "pipe")}
    end
  end

  defp fetch_cmd(body) do
    case Map.get(body, "cmd") do
      cmd when is_binary(cmd) and byte_size(cmd) > 0 -> {:ok, cmd}
      _ -> {:error, "cmd is required and must be a non-empty string"}
    end
  end

  defp fetch_args(body) do
    case Map.get(body, "args") do
      nil ->
        {:ok, []}

      list when is_list(list) ->
        if Enum.all?(list, &is_binary/1),
          do: {:ok, list},
          else: {:error, "args must be a list of strings"}

      _ ->
        {:error, "args must be a list of strings"}
    end
  end

  # JSON object {"KEY": "VAL"} -> [{"KEY", "VAL"}] (the Port env shape).
  defp fetch_env(body) do
    case Map.get(body, "env") do
      nil ->
        {:ok, []}

      %{} = map ->
        if Enum.all?(map, fn {k, v} -> is_binary(k) and is_binary(v) end),
          do: {:ok, map |> Map.to_list() |> Enum.sort()},
          else: {:error, "env must be a JSON object of string => string"}

      _ ->
        {:error, "env must be a JSON object of string => string"}
    end
  end

  defp fetch_string(body, key) do
    case Map.get(body, key) do
      nil -> {:ok, nil}
      v when is_binary(v) -> {:ok, v}
      _ -> {:error, "#{key} must be a string"}
    end
  end

  defp fetch_max_lines(body) do
    case Map.get(body, "max_output_lines") do
      nil -> {:ok, nil}
      n when is_integer(n) and n > 0 -> {:ok, n}
      _ -> {:error, "max_output_lines must be a positive integer"}
    end
  end

  # Absent => omit (runner applies its configured default ceiling). A positive
  # integer overrides the lifetime cap for this spawn. HTTP callers can raise the
  # cap for a legitimately long agent; the in-VM API additionally accepts nil to
  # disable, which is not exposed here (the control surface should stay bounded).
  defp fetch_max_runtime(body) do
    case Map.get(body, "max_runtime_ms") do
      nil -> {:ok, nil}
      n when is_integer(n) and n > 0 -> {:ok, n}
      _ -> {:error, "max_runtime_ms must be a positive integer"}
    end
  end

  # Presence/lease: absent => omit (runner default = best-effort presence);
  # `false` => opt out; object => override map (atom keys, whitelisted).
  defp fetch_lease(body) do
    case Map.get(body, "lease") do
      nil -> {:ok, :absent}
      false -> {:ok, false}
      %{} = cfg -> lease_cfg(cfg)
      _ -> {:error, "lease must be false or a JSON object"}
    end
  end

  defp lease_cfg(cfg) do
    Enum.reduce_while(
      [
        {"required", :required, &is_boolean/1, "required must be a boolean"},
        {"surface_id", :surface_id, &nonempty_string?/1, "surface_id must be a non-empty string"},
        {"holder_agent_uuid", :holder_agent_uuid, &nonempty_string?/1,
         "holder_agent_uuid must be a non-empty string"},
        {"ttl_s", :ttl_s, &positive_integer?/1, "ttl_s must be a positive integer"}
      ],
      {:ok, %{}},
      fn {json_key, atom_key, valid?, err}, {:ok, acc} ->
        case Map.fetch(cfg, json_key) do
          :error ->
            {:cont, {:ok, acc}}

          {:ok, v} ->
            if valid?.(v),
              do: {:cont, {:ok, Map.put(acc, atom_key, v)}},
              else: {:halt, {:error, err}}
        end
      end
    )
  end

  # Lineage: absent => no lineage; object => {parent_agent_uuid, spawn_reason}.
  # The runner does the authoritative UUID-shape check and refuses the spawn on a
  # bad parent (mapped to 422 by spawn_error/2); we only translate keys + types.
  defp fetch_lineage(body) do
    case Map.get(body, "lineage") do
      nil ->
        {:ok, nil}

      %{} = cfg ->
        with {:ok, parent} <- require_string(cfg, "parent_agent_uuid"),
             {:ok, reason} <- optional_string(cfg, "spawn_reason") do
          base = %{parent_agent_uuid: parent}
          {:ok, if(reason, do: Map.put(base, :spawn_reason, reason), else: base)}
        end

      _ ->
        {:error, "lineage must be a JSON object"}
    end
  end

  defp require_string(cfg, key) do
    case Map.get(cfg, key) do
      v when is_binary(v) and byte_size(v) > 0 -> {:ok, v}
      _ -> {:error, "#{key} is required and must be a non-empty string"}
    end
  end

  defp optional_string(cfg, key) do
    case Map.get(cfg, key) do
      nil -> {:ok, nil}
      v when is_binary(v) and byte_size(v) > 0 -> {:ok, v}
      _ -> {:error, "#{key} must be a non-empty string"}
    end
  end

  defp nonempty_string?(v), do: is_binary(v) and byte_size(v) > 0
  defp positive_integer?(v), do: is_integer(v) and v > 0

  defp put_opt(spec, _key, nil), do: spec
  defp put_opt(spec, key, value), do: Map.put(spec, key, value)

  defp put_lease(spec, :absent), do: spec
  defp put_lease(spec, value), do: Map.put(spec, :lease, value)

  # ---------- idempotent spawn ----------

  defp fetch_idempotency_key(conn) do
    case Plug.Conn.get_req_header(conn, "idempotency-key") do
      [] ->
        {:ok, nil}

      [raw] ->
        key = String.trim(raw)

        if byte_size(key) in 1..200 and String.printable?(key),
          do: {:ok, key},
          else: {:error, "Idempotency-Key must be 1-200 printable characters"}

      _multiple ->
        {:error, "Idempotency-Key must appear at most once"}
    end
  end

  defp spawn(spec, nil) do
    case AgentOrchestrator.run(spec) do
      {:ok, execution_id, _pid} -> {:ok, execution_id, :new}
      {:error, reason} -> {:error, reason}
    end
  end

  defp spawn(spec, idempotency_key) do
    digest = spawn_digest(spec)

    case AgentOrchestrator.SpawnGate.start_agent(idempotency_key, digest, spec) do
      {:ok, execution_id, _pid, disposition} -> {:ok, execution_id, disposition}
      {:error, reason} -> {:error, reason}
    end
  end

  defp spawn_digest(spec) do
    spec
    |> :erlang.term_to_binary([:deterministic])
    |> then(&:crypto.hash(:sha256, &1))
    |> Base.encode16(case: :lower)
  end

  # ---------- spawn-error mapping ----------

  defp spawn_error(conn, {:invalid_lineage, reason}),
    do:
      json(conn, 422, %{
        ok: false,
        error: "schema_invalid",
        detail: "invalid lineage: #{inspect(reason)}"
      })

  defp spawn_error(conn, {:invalid_server_url, reason}),
    do:
      json(conn, 422, %{
        ok: false,
        error: "schema_invalid",
        detail: "invalid server_url: #{inspect(reason)}"
      })

  defp spawn_error(conn, {:invalid_client_session_id, reason}),
    do:
      json(conn, 422, %{
        ok: false,
        error: "schema_invalid",
        detail: "invalid client_session_id: #{inspect(reason)}"
      })

  defp spawn_error(conn, {:executable_not_found, cmd}),
    do:
      json(conn, 422, %{
        ok: false,
        error: "schema_invalid",
        detail: "executable not found: #{cmd}"
      })

  defp spawn_error(conn, {:lease_denied, reason}),
    do: json(conn, 409, %{ok: false, error: "lease_denied", reason: inspect(reason)})

  defp spawn_error(conn, {:already_running, id}),
    do: json(conn, 409, %{ok: false, error: "already_running", execution_id: id})

  defp spawn_error(conn, :idempotency_conflict),
    do:
      json(conn, 409, %{
        ok: false,
        error: "idempotency_conflict",
        reason: "Idempotency-Key was already used for a different spawn spec"
      })

  defp spawn_error(conn, {:idempotency_outcome_unknown, execution_id}),
    do:
      json(conn, 409, %{
        ok: false,
        error: "idempotency_outcome_unknown",
        execution_id: execution_id,
        reason: "a durable reservation exists but process-start completion is unknown"
      })

  defp spawn_error(conn, {:profile, code, detail}) do
    {status, error} = profile_error(code)
    json(conn, status, %{ok: false, error: error, detail: detail})
  end

  defp spawn_error(conn, :idempotency_unavailable),
    do:
      json(conn, 503, %{
        ok: false,
        error: "idempotency_unavailable",
        reason: "durable idempotency storage is unavailable; no process was started"
      })

  defp spawn_error(conn, reason) do
    Logger.error("agent orchestrator spawn failed: #{inspect(reason)}")
    json(conn, 503, %{ok: false, error: "service_unavailable", reason: "spawn failed"})
  end

  # ---------- write-capable executions ----------

  # An execution started from a write-capable profile belongs to the write
  # token once one is configured. The attribute is the one the execution
  # recorded at start, never a fresh reading of the profiles, and the
  # credential check is HTTPAuth's constant-time comparison. With no write
  # token configured `write_authorized?/1` is true for every request, so
  # nothing here changes an answer.
  defp visible?(conn, execution) do
    Map.get(execution, :write_capable) != true or HTTPAuth.write_authorized?(conn)
  end

  # Runs before a route acts on one execution, so a refused request neither
  # waits on it nor stops it. A refusal is `:not_found`, the answer an
  # unknown id gets: the shared bearer learns nothing about the execution,
  # not even that the id is live. An id this cannot place is let through to
  # the route, which answers `not_found` on its own.
  defp execution_access(conn, execution_id) do
    if HTTPAuth.write_authorized?(conn) do
      :ok
    else
      case AgentRunner.write_capable?(execution_id) do
        {:ok, true} -> {:error, :not_found}
        _ -> :ok
      end
    end
  end

  defp not_found(conn), do: json(conn, 404, %{ok: false, error: "not_found"})

  # `visible?/2` on the result is the same rule read from the result itself,
  # for a result that reaches a response by any path.
  defp result_response(conn, result) do
    if visible?(conn, result),
      do: json(conn, 200, %{ok: true, result: present(result)}),
      else: not_found(conn)
  end

  # ---------- helpers ----------

  defp snapshot_response(conn, execution_id) do
    with :ok <- execution_access(conn, execution_id),
         {:ok, result} <- AgentOrchestrator.snapshot(execution_id) do
      result_response(conn, result)
    else
      {:error, :not_found} -> not_found(conn)
    end
  end

  defp await_response(conn, execution_id) do
    with :ok <- execution_access(conn, execution_id) do
      await_execution(conn, execution_id)
    else
      {:error, :not_found} -> not_found(conn)
    end
  end

  defp await_execution(conn, execution_id) do
    case AgentOrchestrator.await(execution_id, await_timeout(conn.body_params)) do
      {:ok, result} ->
        result_response(conn, result)

      {:error, :timeout} ->
        # The await deadline passed; the execution may still be running.
        # Distinct from not_found so a caller can re-await or snapshot.
        json(conn, 504, %{
          ok: false,
          error: "await_timeout",
          execution_id: execution_id,
          agent_id: execution_id
        })

      {:error, :not_found} ->
        not_found(conn)
    end
  end

  defp stop_response(conn, execution_id) do
    with :ok <- execution_access(conn, execution_id),
         :ok <- AgentOrchestrator.stop(execution_id) do
      json(conn, 200, %{ok: true, execution_id: execution_id})
    else
      {:error, :not_found} -> not_found(conn)
    end
  end

  # Default 30s, clamped to (0, 120_000]. The await holds a Bandit connection
  # open, so an unbounded client-supplied timeout would let a caller pin a
  # connection indefinitely.
  defp await_timeout(body) when is_map(body) do
    case Map.get(body, "timeout_ms") do
      n when is_integer(n) and n > 0 -> min(n, 120_000)
      _ -> 30_000
    end
  end

  defp await_timeout(_), do: 30_000

  defp check_allowed(cmd) do
    case Application.get_env(:agent_orchestrator, :cmd_allowlist) do
      nil ->
        :ok

      list when is_list(list) ->
        if Path.basename(cmd) in list, do: :ok, else: {:error, :cmd_not_allowed, cmd}
    end
  end

  # JSON-safe projection of the runner result. exit_status is an integer for a
  # clean exit but a `{:port_closed, reason}` tuple on an abnormal close — Jason
  # cannot encode a tuple, so stringify the non-integer case rather than crash
  # the response (which Plug.ErrorHandler would otherwise turn into a 503).
  defp present(result) do
    %{
      execution_id: result.execution_id,
      agent_id: result.agent_id,
      cmd: Map.get(result, :cmd),
      started_at: Map.get(result, :started_at),
      os_pid: result.os_pid,
      lease_id: result.lease_id,
      presence: result.presence,
      lineage: result.lineage,
      exit_status: encode_status(result.exit_status),
      running: result.running,
      lease_released: result.lease_released,
      output: result.output
    }
  end

  defp present_execution(details) do
    %{
      execution_id: details.execution_id,
      agent_id: details.agent_id,
      cmd: details.cmd,
      started_at: details.started_at,
      os_pid: details.os_pid,
      lease_id: details.lease_id,
      presence: details.presence,
      lineage: details.lineage,
      profile: Map.get(details, :profile),
      write_capable: Map.get(details, :write_capable) == true,
      exit_status: encode_status(details.exit_status),
      running: details.running
    }
  end

  defp encode_status(nil), do: nil
  defp encode_status(n) when is_integer(n), do: n
  defp encode_status(other), do: inspect(other)

  @doc "Control-surface protocol version, surfaced in every response body."
  @spec protocol_version() :: String.t()
  def protocol_version, do: @protocol_version

  defp json(conn, status, body) do
    versioned = Map.put(body, :protocol_version, @protocol_version)

    conn
    |> Plug.Conn.put_resp_content_type("application/json")
    |> Plug.Conn.send_resp(status, Jason.encode!(versioned))
  end
end
