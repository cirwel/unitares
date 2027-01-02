defmodule UnitaresLeasePlane.Application do
  @moduledoc """
  OTP entry point for the lease plane.

  ## HTTP bind discipline

  Defaults to IPv4 `127.0.0.1:8788`. The Python contract anchor uses the
  same dotted-quad literal (`http://127.0.0.1:8788`) so the round-trip is
  consistent without DNS in the path.

  Note: on macOS Sonoma+ with the default `/etc/hosts`, `localhost`
  resolves to `::1` (IPv6) before `127.0.0.1`. A client that uses
  `http://localhost:8788` instead of the dotted-quad will fail with
  connection refused — Bandit binds the IPv4 socket only.

  Operators who need the IPv6 path can override:

      config :lease_plane, http_ip: {0, 0, 0, 0, 0, 0, 0, 1}

  Or run a second listener on the same port via custom supervision —
  Bandit child specs are independent. Off-host exposure is intentionally
  not a built-in option in v0; the bearer-auth fail-closed posture
  assumes a single trust boundary at `localhost`.

  ## Database URL

  `parse_database_url/1` uses `URI.parse/1` plus `URI.decode/1` on the
  username and password components so percent-encoded credentials
  (e.g., `p%40ss` for `p@ss`) survive the round-trip into Postgrex.
  """

  use Application

  require Logger

  @impl true
  def start(_type, _args) do
    if Application.get_env(:lease_plane, :start_application, true) do
      start_full()
    else
      Supervisor.start_link([], strategy: :one_for_one, name: UnitaresLeasePlane.Supervisor)
    end
  end

  defp start_full do
    # First, so the cookie variable is gone before anything else runs.
    UnitaresLeasePlane.NodeDistribution.start_from_env()

    # Bearer token must be sourced from env at boot. Fails closed (HTTPAuth
    # returns 503) if absent — never silently open.
    if token = System.get_env("LEASE_PLANE_BEARER_TOKEN") do
      Application.put_env(:lease_plane, :bearer_token, token)
    end

    for warning <- boot_warnings(), do: Logger.warning(warning)

    # RFC §7.10 — separate elevated bearer for force-release (operator-only).
    # Distinct config key + env var so the regular bearer can't authorize
    # force-release at the contract layer (HTTPAuth picks the right token by
    # path). Same fail-closed posture: if absent, force-release endpoint
    # returns 503.
    if token = System.get_env("LEASE_FORCE_RELEASE_TOKEN") do
      Application.put_env(:lease_plane, :force_release_token, token)
    end

    # Governed-effect `agent_spawn` execute (routes to the live orchestrator).
    # FAIL-CLOSED on every axis: the per-type flag defaults off, and the spawn
    # path additionally requires the orchestrator bearer to be present. With the
    # flag unset, `execute` stays `execute_not_implemented` exactly as before.
    Application.put_env(
      :lease_plane,
      :execute_agent_spawn_enabled,
      System.get_env("UNITARES_GOVERNED_EFFECT_EXECUTE_AGENT_SPAWN") == "1"
    )

    # Launch profiles a governed agent_spawn may name. Unset means the one
    # profile the in-repo producer sends; set means exactly the names listed.
    spawn_profiles =
      UnitaresLeasePlane.GovernedEffect.SpawnProfiles.parse(
        System.get_env("UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES")
      )

    Application.put_env(:lease_plane, :governed_effect_spawn_profiles, spawn_profiles)

    for warning <-
          UnitaresLeasePlane.GovernedEffect.SpawnProfiles.boot_warnings(
            Application.get_env(:lease_plane, :execute_agent_spawn_enabled, false),
            spawn_profiles
          ),
        do: Logger.warning(warning)

    # file_write execute (first reversible surface). TWO flags, both fail-closed:
    # _ENABLED gates the dispatch; _COMMIT gates the real write (dry-run when off).
    Application.put_env(
      :lease_plane,
      :execute_file_write_enabled,
      System.get_env("UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE") == "1"
    )

    Application.put_env(
      :lease_plane,
      :execute_file_write_commit_enabled,
      System.get_env("UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE_COMMIT") == "1"
    )

    # Directories a file_write may land under. Empty unless configured.
    Application.put_env(
      :lease_plane,
      :file_write_allowed_roots,
      UnitaresLeasePlane.FileWriteExecutor.parse_roots(
        System.get_env("UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS")
      )
    )

    # Explicit record_only -> execute continuity remains independently gated.
    # A deploy may exercise direct execute without accepting promotion claims;
    # the promotion gate is enabled only after the continuity review conditions
    # (exact target binding, tier stamp, replay identity) are satisfied there.
    Application.put_env(
      :lease_plane,
      :governed_effect_promotion_enabled,
      System.get_env("UNITARES_GOVERNED_EFFECT_PROMOTION") == "1"
    )

    validate_execute_type_flags!()

    Application.put_env(
      :lease_plane,
      :agent_orchestrator_url,
      System.get_env("AGENT_ORCHESTRATOR_URL") || "http://127.0.0.1:8789"
    )

    if token = System.get_env("AGENT_ORCHESTRATOR_BEARER_TOKEN") do
      Application.put_env(:lease_plane, :agent_orchestrator_bearer_token, token)
    end

    # Governance MCP base URL for the §6 effect-veto (governed-effect execute).
    # Defaults to the local governance MCP REST surface; loopback bypasses its
    # auth, so no token is needed in the default single-host setup.
    Application.put_env(
      :lease_plane,
      :governance_url,
      System.get_env("UNITARES_GOVERNANCE_URL") ||
        System.get_env("GOVERNANCE_URL") || "http://127.0.0.1:8767"
    )

    configure_governance_api_token()

    # Identity attribution is a separate gate from the shared service bearer.
    # Unset means `:log` (verify and record, but allow) so native upgrades keep
    # serving producers that carry no proof yet; Compose opts migrated surface
    # kinds into enforce. Anything short of enforce on every kind is logged
    # below and reported on /v1/health.
    Application.put_env(
      :lease_plane,
      :identity_binding_mode,
      UnitaresLeasePlane.IdentityBinding.parse_mode(
        System.get_env("UNITARES_LEASE_IDENTITY_BINDING")
      )
    )

    Application.put_env(
      :lease_plane,
      :identity_bound_surface_kinds,
      UnitaresLeasePlane.IdentityBinding.parse_surface_kinds(
        System.get_env("UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS")
      )
    )

    if warning = UnitaresLeasePlane.IdentityBinding.posture_warning() do
      Logger.warning(warning)
    end

    Application.put_env(
      :lease_plane,
      :identity_proof_format,
      UnitaresLeasePlane.IdentityBinding.parse_proof_format(
        System.get_env("UNITARES_LEASE_IDENTITY_PROOF_FORMAT")
      )
    )

    trusted_issuers =
      UnitaresLeasePlane.IdentityBinding.parse_trusted_issuers(
        System.get_env("UNITARES_LEASE_TRUSTED_ISSUERS")
      )

    Application.put_env(:lease_plane, :trusted_identity_issuers, trusted_issuers)

    if warning = UnitaresLeasePlane.IdentityBinding.multi_issuer_route_warning(trusted_issuers) do
      Logger.warning(warning)
    end

    Application.put_env(
      :lease_plane,
      :identity_attestation_audience,
      UnitaresLeasePlane.IdentityBinding.parse_attestation_audience(
        System.get_env("UNITARES_LEASE_ATTESTATION_AUDIENCE")
      )
    )

    Application.put_env(
      :lease_plane,
      :insecure_operator_key_urls,
      UnitaresLeasePlane.IdentityBinding.parse_insecure_http_urls(
        System.get_env("UNITARES_LEASE_TRUST_INSECURE_HTTP_URLS")
      )
    )

    # dialectic-on-BEAM Slice 2: per-session liveness timers. The flag gates only
    # whether a stuck-timeout *acts* (fails the session); the watcher processes
    # and presence run regardless and are always safe.
    Application.put_env(
      :lease_plane,
      :dialectic_beam_liveness,
      System.get_env("UNITARES_DIALECTIC_BEAM_LIVENESS") == "1"
    )

    # Resolve the boot sha before anything serves: /health reads it from app
    # env so the pre-auth liveness body stays static and does no per-request work.
    UnitaresLeasePlane.BuildInfo.resolve!()

    children =
      [
        {Postgrex, postgrex_opts()},
        UnitaresLeasePlane.IdentityMetrics,
        UnitaresLeasePlane.OperatorKeyCache,
        {Registry, keys: :unique, name: UnitaresLeasePlane.HolderRegistry},
        UnitaresLeasePlane.LeaseSupervisor,
        UnitaresLeasePlane.HandoffServer,
        UnitaresLeasePlane.SurfaceRegistry,
        {Registry, keys: :unique, name: UnitaresLeasePlane.DialecticLivenessRegistry},
        UnitaresLeasePlane.DialecticLivenessSupervisor,
        # Governed-effect EXECUTE crash recovery (§5b). Runs its orphan scan in
        # init/1 synchronously — placed AFTER Postgrex and BEFORE the HTTP
        # listener. Reserved effects remain fenced for operator recovery;
        # unrelated surfaces may serve requests. Fail-soft: a missing effects.* schema (pre-migration-052) or
        # a DB error is logged and skipped, never crashes boot.
        UnitaresLeasePlane.EffectRecovery
      ] ++ worker_children() ++ http_children()

    opts = [strategy: :one_for_one, name: UnitaresLeasePlane.Supervisor]

    # Before the HTTP listener is up: a submit that comes in ahead of the
    # intake is told "not running" (503, try again), not "off" (404).
    UnitaresLeasePlane.CheckinIntake.configure_from_env()

    with {:ok, pid} <- Supervisor.start_link(children, opts) do
      # After everything else is up, and never able to fail this start: the
      # check-in intake is a temporary child that the lease plane can run
      # without. Off unless UNITARES_CHECKIN_INTAKE is `1`, `drain`, or `observe`.
      UnitaresLeasePlane.CheckinIntake.start_under(pid)
      {:ok, pid}
    end
  end

  # Fail-closed boot guard for the file_write execute flags: turning ON the real
  # write (_COMMIT) without turning ON the dispatch (_ENABLED) is a misconfig —
  # a write capability with no governed path to reach it. Refuse to boot rather
  # than run in that ambiguous state.
  defp validate_execute_type_flags! do
    enabled = Application.get_env(:lease_plane, :execute_file_write_enabled, false)
    commit = Application.get_env(:lease_plane, :execute_file_write_commit_enabled, false)

    if commit and not enabled do
      raise "lease_plane boot refused: UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE_COMMIT is on " <>
              "but UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE (dispatch) is off — enable both or neither."
    end

    # Not a boot refusal: the same plane serves leases. But a plane with file
    # writes on and nowhere to write refuses every one, so say it once here.
    if enabled and Application.get_env(:lease_plane, :file_write_allowed_roots, []) == [] do
      Logger.warning(
        "lease_plane: file_write is switched on but UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS " <>
          "lists no usable directory; every file_write will be refused with path_outside_allowed_roots"
      )
    end

    :ok
  end

  @doc false
  def http_children do
    if Application.get_env(:lease_plane, :start_http, true) do
      unix_socket = resolved_unix_socket()
      disable_tcp? = tcp_disabled?()

      validate_http_transport!(disable_tcp?, unix_socket)

      tcp_children =
        if disable_tcp? do
          []
        else
          port =
            parse_http_port(
              System.get_env("UNITARES_LEASE_PLANE_HTTP_PORT"),
              Application.get_env(:lease_plane, :http_port, 8788)
            )

          ip =
            parse_http_ip(
              System.get_env("UNITARES_LEASE_PLANE_HTTP_IP"),
              Application.get_env(:lease_plane, :http_ip, {127, 0, 0, 1})
            )

          [
            Supervisor.child_spec(
              {Bandit, plug: UnitaresLeasePlane.HTTPRouter, ip: ip, port: port},
              id: UnitaresLeasePlane.HTTP.TCP
            )
          ]
        end

      uds_children =
        if is_binary(unix_socket) do
          [
            Supervisor.child_spec(
              {UnitaresLeasePlane.UnixSocket,
               socket_path: unix_socket, plug: UnitaresLeasePlane.HTTPRouter},
              id: UnitaresLeasePlane.HTTP.UnixSocket
            )
          ]
        else
          []
        end

      tcp_children ++ uds_children
    else
      []
    end
  end

  defp validate_http_transport!(true, nil) do
    raise ArgumentError,
          "lease_plane boot refused: UNITARES_LEASE_PLANE_DISABLE_TCP=1 requires " <>
            "UNITARES_LEASE_PLANE_UNIX_SOCKET (or config :lease_plane, http_unix_socket:) to be set."
  end

  defp validate_http_transport!(_disable_tcp?, _unix_socket), do: :ok

  defp worker_children do
    if Application.get_env(:lease_plane, :start_workers, true) do
      [
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.Reaper,
         name: UnitaresLeasePlane.ReaperScheduler,
         worker: UnitaresLeasePlane.Reaper,
         interval_ms: Application.get_env(:lease_plane, :reaper_interval_ms, 30_000),
         initial_delay_ms: Application.get_env(:lease_plane, :reaper_initial_delay_ms, 1_000)},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.IdentityNonceReaper,
         name: UnitaresLeasePlane.IdentityNonceReaperScheduler,
         worker: UnitaresLeasePlane.IdentityNonceReaper,
         interval_ms: 60_000,
         initial_delay_ms: 15_000},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.TopicMessageReaper,
         name: UnitaresLeasePlane.TopicMessageReaperScheduler,
         worker: UnitaresLeasePlane.TopicMessageReaper,
         interval_ms: Application.get_env(:lease_plane, :topic_message_reaper_interval_ms, 60_000),
         initial_delay_ms: 20_000},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.HandoffTimeout,
         name: UnitaresLeasePlane.HandoffTimeoutScheduler,
         worker: UnitaresLeasePlane.HandoffTimeout,
         interval_ms: Application.get_env(:lease_plane, :handoff_timeout_interval_ms, 5_000),
         initial_delay_ms:
           Application.get_env(:lease_plane, :handoff_timeout_initial_delay_ms, 1_000)},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.AuditOutboxForwarder,
         name: UnitaresLeasePlane.AuditOutboxForwarderScheduler,
         worker: UnitaresLeasePlane.AuditOutboxForwarder,
         interval_ms: Application.get_env(:lease_plane, :audit_outbox_forward_interval_ms, 30_000),
         initial_delay_ms:
           Application.get_env(:lease_plane, :audit_outbox_forward_initial_delay_ms, 2_000)},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.DialecticSagaReaper,
         name: UnitaresLeasePlane.DialecticSagaReaperScheduler,
         worker: UnitaresLeasePlane.DialecticSagaReaper,
         interval_ms:
           Application.get_env(:lease_plane, :dialectic_saga_reaper_interval_ms, 60_000),
         initial_delay_ms:
           Application.get_env(:lease_plane, :dialectic_saga_reaper_initial_delay_ms, 5_000)},
        {UnitaresLeasePlane.PeriodicWorker,
         id: UnitaresLeasePlane.DialecticLivenessReconciler,
         name: UnitaresLeasePlane.DialecticLivenessReconcilerScheduler,
         worker: UnitaresLeasePlane.DialecticLivenessReconciler,
         interval_ms:
           Application.get_env(:lease_plane, :dialectic_liveness_reconcile_interval_ms, 30_000),
         initial_delay_ms:
           Application.get_env(
             :lease_plane,
             :dialectic_liveness_reconcile_initial_delay_ms,
             7_000
           )}
      ]
    else
      []
    end
  end

  @doc false
  def postgrex_opts do
    url =
      Application.get_env(:lease_plane, :database_url) ||
        raise "UNITARES_LEASE_PLANE_DATABASE_URL or :lease_plane database_url config required"

    pool_size =
      parse_pool_size(
        System.get_env("LEASE_PLANE_DB_POOL_SIZE"),
        Application.get_env(:lease_plane, :pool_size, 8)
      )

    parsed = parse_database_url(url)

    [
      hostname: parsed.host,
      port: parsed.port,
      username: parsed.username,
      password: parsed.password,
      database: parsed.database,
      pool_size: pool_size,
      queue_target: Application.get_env(:lease_plane, :db_queue_target_ms, 250),
      queue_interval: Application.get_env(:lease_plane, :db_queue_interval_ms, 2_000),
      name: UnitaresLeasePlane.DB
    ]
  end

  defp parse_pool_size(nil, default), do: positive_pool_default(default)
  defp parse_pool_size("", default), do: positive_pool_default(default)

  defp parse_pool_size(raw, default) when is_binary(raw) do
    case Integer.parse(String.trim(raw)) do
      {n, ""} when n > 0 ->
        n

      _ ->
        fallback = positive_pool_default(default)

        Logger.warning(
          "LEASE_PLANE_DB_POOL_SIZE must be a positive integer, got: #{inspect(raw)} — " <>
            "falling back to #{fallback}"
        )

        fallback
    end
  end

  defp positive_pool_default(n) when is_integer(n) and n > 0, do: n
  defp positive_pool_default(_), do: 8

  @doc false
  def configure_governance_api_token do
    token =
      Enum.find(
        [
          System.get_env("UNITARES_MCP_BEARER_TOKEN"),
          System.get_env("UNITARES_HTTP_API_TOKEN")
        ],
        fn
          value when is_binary(value) -> String.trim(value) != ""
          _ -> false
        end
      )

    if token do
      Application.put_env(:lease_plane, :governance_api_token, token)
    else
      Application.delete_env(:lease_plane, :governance_api_token)
    end
  end

  @doc false
  # Public for testing only. Parses a libpq-style URL into a Postgrex opts
  # map, with URI.decode/1 applied to user and password so percent-encoded
  # credentials (e.g., "p%40ss" for "p@ss") survive into the driver.
  def parse_database_url("postgresql://" <> _ = url), do: parse_database_url(URI.parse(url))
  def parse_database_url("postgres://" <> _ = url), do: parse_database_url(URI.parse(url))

  def parse_database_url(%URI{scheme: scheme} = uri) when scheme in ["postgresql", "postgres"] do
    {user, pass} =
      case uri.userinfo do
        nil ->
          raise ArgumentError, "database_url must include user:password@host"

        userinfo ->
          case String.split(userinfo, ":", parts: 2) do
            [u, p] -> {URI.decode(u), URI.decode(p)}
            [u] -> {URI.decode(u), ""}
          end
      end

    host = uri.host || raise(ArgumentError, "database_url missing host")
    port = uri.port || 5432

    database =
      case uri.path do
        "/" <> db when db != "" -> db
        _ -> raise ArgumentError, "database_url missing database name"
      end

    %{username: user, password: pass, host: host, port: port, database: database}
  end

  # sha256 of the LEASE_PLANE_BEARER_TOKEN default docker-compose.yml publishes.
  # A digest, not the literal, as in src/insecure_defaults.py; both are pinned
  # to the compose file by tests (tests/test_insecure_defaults.py and
  # published_default_test.exs).
  @published_bearer_sha256 "46378d16b298ff0b584fb7f7d9d11d74b36914788d9bf23c6426197bbff3322f"

  @doc false
  def published_bearer_sha256, do: @published_bearer_sha256

  @doc """
  Boot warnings for a bearer token still at its published compose default.

  Names the variable, never its value. Warn-only: inside the compose container
  the lease plane binds every interface by design and only Docker's host port
  mapping, which this process cannot see, decides reachability, so the bind
  address cannot justify a refusal there. Outside a container, a bind beyond
  loopback adds a second, stronger warning. `http_ip` is the address the
  listener resolves (the environment variable, else `config :lease_plane,
  http_ip:`), as a tuple, a `:gen_tcp` atom (`:any`, `:loopback`) or a Unix
  socket (`{:local, path}`, never beyond loopback); a string is parsed for
  convenience. The governance server applies the
  configuration-signalled refusal (src/insecure_defaults.py).
  """
  def published_default_warnings(token, http_ip, in_container?) do
    http_ip = if is_binary(http_ip), do: parse_ip_or_nil(http_ip), else: http_ip

    if published_default_bearer?(token) do
      base =
        "LEASE_PLANE_BEARER_TOKEN is still set to the published docker-compose.yml " <>
          "default, which anyone can read. That suits only a single-user local " <>
          "evaluation. Set your own value, the same one in the lease plane and " <>
          "the governance server (docs/DEPLOYMENT_SECURITY.md)."

      if not in_container? and beyond_loopback?(http_ip) do
        [
          base,
          "The lease plane binds beyond loopback (UNITARES_LEASE_PLANE_HTTP_IP, else " <>
            "config :lease_plane, http_ip:) while LEASE_PLANE_BEARER_TOKEN is the " <>
            "published default: anyone who can reach this port can acquire and " <>
            "release leases."
        ]
      else
        [base]
      end
    else
      []
    end
  end

  defp published_default_bearer?(token) when is_binary(token) do
    trimmed = String.trim(token)

    trimmed != "" and
      Base.encode16(:crypto.hash(:sha256, trimmed), case: :lower) == @published_bearer_sha256
  end

  defp published_default_bearer?(_), do: false

  defp parse_ip_or_nil(raw) do
    case :inet.parse_address(String.to_charlist(raw)) do
      {:ok, address} -> address
      {:error, _} -> nil
    end
  end

  # What start_full/0 logs: the live token, bind and container check.
  @doc false
  def boot_warnings do
    published_default_warnings(
      System.get_env("LEASE_PLANE_BEARER_TOKEN"),
      resolved_http_ip(),
      File.exists?("/.dockerenv")
    )
  end

  # The address the listener will bind: the environment variable, else app
  # config, as http_children/0 resolves it. An unparseable variable is left
  # for http_children/0 to refuse; here it reads as "not known to be exposed".
  @doc false
  def resolved_http_ip do
    case {tcp_disabled?(), resolved_unix_socket()} do
      {true, socket_path} when is_binary(socket_path) ->
        {:local, socket_path}

      _ ->
        parse_http_ip(
          System.get_env("UNITARES_LEASE_PLANE_HTTP_IP"),
          Application.get_env(:lease_plane, :http_ip, {127, 0, 0, 1})
        )
    end
  rescue
    ArgumentError -> nil
  end

  @doc false
  def resolved_unix_socket do
    raw =
      case System.get_env("UNITARES_LEASE_PLANE_UNIX_SOCKET") do
        value when is_binary(value) ->
          trimmed = String.trim(value)
          if trimmed == "", do: nil, else: trimmed

        nil ->
          nil
      end

    case raw || Application.get_env(:lease_plane, :http_unix_socket) do
      value when is_binary(value) ->
        trimmed = String.trim(value)
        if trimmed == "", do: nil, else: trimmed

      _ ->
        nil
    end
  end

  @doc false
  def tcp_disabled? do
    case System.get_env("UNITARES_LEASE_PLANE_DISABLE_TCP") do
      nil ->
        Application.get_env(:lease_plane, :http_disable_tcp, false) == true

      raw when is_binary(raw) ->
        case raw |> String.trim() |> String.downcase() do
          "" ->
            Application.get_env(:lease_plane, :http_disable_tcp, false) == true

          val when val in ["1", "true", "yes", "on"] ->
            true

          val when val in ["0", "false", "no", "off"] ->
            false

          _ ->
            raise ArgumentError,
                  "invalid UNITARES_LEASE_PLANE_DISABLE_TCP: #{inspect(raw)} " <>
                    "(expected one of 1, true, yes, on, 0, false, no, off)"
        end
    end
  end

  defp beyond_loopback?({127, _, _, _}), do: false
  defp beyond_loopback?({0, 0, 0, 0, 0, 0, 0, 1}), do: false
  # IPv4-mapped loopback, ::ffff:127.0.0.0/104.
  defp beyond_loopback?({0, 0, 0, 0, 0, 0xFFFF, hi, _}) when div(hi, 256) == 127, do: false
  # A Unix domain socket has no network port to reach.
  defp beyond_loopback?({:local, _path}), do: false
  defp beyond_loopback?(ip) when is_tuple(ip), do: true
  # :gen_tcp also takes these atoms for `ip:`; :any binds every interface.
  defp beyond_loopback?(:any), do: true
  defp beyond_loopback?(_), do: false

  @doc false
  def parse_http_ip(nil, default), do: default
  def parse_http_ip("", default), do: default

  def parse_http_ip(raw, _default) when is_binary(raw) do
    case :inet.parse_address(String.to_charlist(raw)) do
      {:ok, address} -> address
      {:error, _} -> raise ArgumentError, "invalid UNITARES_LEASE_PLANE_HTTP_IP: #{inspect(raw)}"
    end
  end

  @doc false
  def parse_http_port(nil, default), do: default
  def parse_http_port("", default), do: default

  def parse_http_port(raw, _default) when is_binary(raw) do
    case Integer.parse(raw) do
      {port, ""} when port in 1..65_535 -> port
      _ -> raise ArgumentError, "invalid UNITARES_LEASE_PLANE_HTTP_PORT: #{inspect(raw)}"
    end
  end
end
