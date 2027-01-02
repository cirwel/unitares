defmodule UnitaresLeasePlane.CheckinIntake do
  @moduledoc """
  Entry point of the check-in intake
  (`docs/proposals/active/checkin-intake-on-beam-v0.md` §4.2 and §4.4).

  The intake stores a check-in in its journal before answering, then
  delivers it to the Python server in order and retries until an outcome
  is known. It decides nothing about who the caller is: the Python server
  resolves identity from the stored arguments when the item is delivered.

  It is off unless `UNITARES_CHECKIN_INTAKE` is `"1"`, `"drain"`, or
  `"observe"`. Off means no intake process runs and no file is written.
  Switched on, it also needs `UNITARES_CHECKIN_INTAKE_DIR`, the journal's
  directory; without it the intake does not start and `status/0` says so.

  ## Draining, Exporting, and Clearing a Fence (Exit Check 6)

  `UNITARES_CHECKIN_INTAKE=drain` (or runtime `POST /v1/checkin-intake/drain`)
  refuses new `POST /v1/checkin-intake/submit` requests with HTTP 503
  (`intake_draining`) while keeping the journal and forwarder running so held
  pending items can finish draining. `status/0` reports `state: "draining"`
  (when not fenced or degraded) and `draining: true` alongside remaining
  `pending` and `parked` counts.

  `export/1` (`GET /v1/checkin-intake/export`) returns a bounded, non-mutating
  snapshot of held `pending` and `parked` entries with credential fields in
  `arguments` redacted. `clear_fence/1` (`POST /v1/checkin-intake/clear-fence`)
  explicitly clears `checkin-intake.fenced` after an operator inspects any
  retained `.damaged-*` copy, rewriting a contiguous journal and mark without
  deleting held items or damaged copies.

  ## Parked Escalation (§7.5)

  `status/0` surfaces `oldest_parked_age_seconds`,
  `parked_escalation_threshold_seconds` (default 7 days = `604_800` s,
  configurable via `UNITARES_CHECKIN_INTAKE_PARKED_ESCALATION_SECONDS`), and
  `parked_escalation_exceeded`. This is escalation/alerting only — parked
  entries are never silently deleted.

  ## Observing

  `UNITARES_CHECKIN_INTAKE=observe` starts a different, smaller tree: a
  journal, an `Observer`, and a `Compactor`, which record notices about
  check-ins that the Python server handles itself and compact settled
  entries periodically at the 25% threshold. No forwarder runs and
  `submit/1` stays off, so nothing can be delivered. Its files are in the
  `observe` directory under the intake's own, so a later switch to `1`
  never finds them.

  ## Before real check-ins are sent here

  The Python server must declare `receipt_only` on `process_agent_update`.
  Without it a refusal cannot be checked against an earlier acceptance, so
  it is retried until its attempts run out and then parked. Later reports
  of that identity wait during the retries and go ahead once it is parked.
  `status/0` reports `receipt_lookup: "not_supported"` once a lookup has
  been needed and could not be made.

  ## Starting and stopping

  `start_under/1` is called once the lease plane's own supervisor is up.
  The intake is a `:temporary` child with its own restart budget: if it
  cannot start, or uses that budget up, it stops and stays stopped, and
  the lease plane goes on without it. `status/0` says which.

  ## What an acknowledgement means

  `submit/1` answers after the journal has synced the item. That covers a
  killed process and an operating-system crash, not a power loss. It says
  the report is stored. It does not say the Python server has accepted
  it: identity and admission checks may still refuse it.
  """

  require Logger

  alias UnitaresLeasePlane.CheckinIntake.{Compactor, Forwarder, Journal, Observer, PythonClient}

  @supervisor __MODULE__.Supervisor
  @journal __MODULE__.JournalServer
  @forwarder __MODULE__.ForwarderServer
  @compactor __MODULE__.CompactorServer
  @observer __MODULE__.ObserverServer

  @max_key_bytes 200
  @default_max_arguments_bytes 262_144
  @max_delivery_grant_bytes 8_192
  @default_parked_escalation_seconds 7 * 86_400
  @status_timeout_ms 1_000
  @default_drain_timeout_ms 15_000
  @max_clear_fence_reason_bytes 200

  # Credential key pattern redacted from exported `payload` arguments so
  # operator exports never leak session proofs, tokens, grants, or API keys
  # while preserving report content and benign fields (`idempotency_key`,
  # `max_tokens`, `response_text`).
  @secret_key_regex ~r/(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|signing[_-]?key|access[_-]?key|session[_-]?(?:key|id)|authorization|bearer|cookie|credentials?|identity[_-]?proof|delivery[_-]?grant)$/i

  # How a caller proves itself and what reply it asks for. The Python
  # server leaves these out when it compares a repeated key's content
  # (`capture_checkpoint_request`), and so does the digest here: the same
  # report sent again after a rebind is the same report.
  @not_content ~w(
    client_session_id continuity_token api_key require_strong_identity
    response_mode lite include_memory_suggestions delivery_grant
  )

  # Restarts allowed before the intake stops for good. A journal that
  # stops takes the forwarder with it, which can count as two.
  @max_restarts 6
  @max_seconds 300

  def journal, do: @journal
  def forwarder, do: @forwarder
  def compactor, do: @compactor
  def observer, do: @observer
  def supervisor, do: @supervisor

  @doc """
  Whether the switch is on for storing/delivering (including drain mode).
  Says nothing about whether the intake is running.
  """
  def enabled?, do: Application.get_env(:lease_plane, :checkin_intake_enabled, false) == true

  @doc """
  Whether the delivering intake is draining: refusing new submissions while
  keeping the forwarder running to drain held pending items.
  """
  def draining?,
    do:
      enabled?() and
        Application.get_env(:lease_plane, :checkin_intake_draining, false) == true

  @doc "Whether the switch is set to observe. Never true together with `enabled?/0`."
  def observing?,
    do:
      not enabled?() and
        Application.get_env(:lease_plane, :checkin_intake_observe, false) == true

  @doc "Threshold in seconds after which parked entries trigger escalation alerting."
  def parked_escalation_seconds do
    case Application.get_env(:lease_plane, :checkin_intake_parked_escalation_seconds) do
      n when is_integer(n) and n > 0 -> n
      _ -> @default_parked_escalation_seconds
    end
  end

  @doc """
  Reads the intake switch, directory, escalation threshold, and optional
  journal bounds from the environment into application settings.
  """
  def configure_from_env(env \\ System.get_env()) do
    mode = Map.get(env, "UNITARES_CHECKIN_INTAKE")

    Application.put_env(
      :lease_plane,
      :checkin_intake_enabled,
      mode in ["1", "drain"]
    )

    Application.put_env(
      :lease_plane,
      :checkin_intake_draining,
      mode == "drain"
    )

    Application.put_env(
      :lease_plane,
      :checkin_intake_observe,
      mode == "observe"
    )

    case Map.get(env, "UNITARES_CHECKIN_INTAKE_DIR") do
      dir when is_binary(dir) and dir != "" ->
        Application.put_env(:lease_plane, :checkin_intake_dir, dir)

      _ ->
        Application.delete_env(:lease_plane, :checkin_intake_dir)
    end

    configure_positive_int_env(
      env,
      "UNITARES_CHECKIN_INTAKE_PARKED_ESCALATION_SECONDS",
      :checkin_intake_parked_escalation_seconds,
      1,
      @default_parked_escalation_seconds
    )

    configure_positive_int_env(
      env,
      "UNITARES_CHECKIN_INTAKE_MAX_BYTES",
      :checkin_intake_max_bytes,
      1,
      Journal.default_max_bytes()
    )

    # Never silently lower reserve_bytes below the safe 4 MiB default via env.
    configure_positive_int_env(
      env,
      "UNITARES_CHECKIN_INTAKE_RESERVE_BYTES",
      :checkin_intake_reserve_bytes,
      Journal.default_reserve_bytes(),
      Journal.default_reserve_bytes()
    )

    :ok
  end

  defp configure_positive_int_env(env, var_name, app_key, min_value, default_value) do
    case Map.get(env, var_name) do
      nil ->
        Application.delete_env(:lease_plane, app_key)

      "" ->
        Application.delete_env(:lease_plane, app_key)

      raw when is_binary(raw) ->
        case Integer.parse(String.trim(raw)) do
          {n, ""} when n >= min_value ->
            Application.put_env(:lease_plane, app_key, n)

          _ ->
            Logger.warning(
              "#{var_name} must be an integer >= #{min_value}, got: #{inspect(raw)} — " <>
                "keeping safe default #{default_value}"
            )

            Application.delete_env(:lease_plane, app_key)
        end

      _ ->
        Application.delete_env(:lease_plane, app_key)
    end
  end

  @doc """
  Starts the intake under `parent` if the switch is on. Always returns
  `:ok`: a failure is logged and kept for `status/0`, never raised, so
  that the caller's own start cannot fail because of it.

  `opts` may replace `:dir`, `:deliver` and `:lookup`, and pass journal,
  forwarder and observer settings as `:journal_opts`, `:forwarder_opts` and
  `:observer_opts`.
  """
  def start_under(parent, opts \\ []) do
    Application.delete_env(:lease_plane, :checkin_intake_start_error)

    cond do
      not enabled?() and not observing?() ->
        :ok

      not is_binary(dir(opts)) ->
        start_failed("directory_not_set")

      true ->
        spec = %{
          id: @supervisor,
          start: {__MODULE__, :start_link, [Keyword.put(opts, :dir, dir(opts))]},
          restart: :temporary,
          type: :supervisor
        }

        try do
          case Supervisor.start_child(parent, spec) do
            {:ok, _pid} -> :ok
            {:error, {:already_started, _pid}} -> :ok
            {:error, reason} -> start_failed(reason_tag(reason))
          end
        catch
          :exit, _reason -> start_failed("parent_not_running")
        end
    end
  end

  @doc "Stops the intake if it runs under `parent`."
  def stop_under(parent) do
    _ = Supervisor.terminate_child(parent, @supervisor)
    _ = Supervisor.delete_child(parent, @supervisor)
    :ok
  catch
    :exit, _reason -> :ok
  end

  @doc false
  def start_link(opts) do
    Supervisor.start_link(__MODULE__.Tree, opts, name: @supervisor)
  end

  defmodule Tree do
    @moduledoc false
    use Supervisor

    alias UnitaresLeasePlane.CheckinIntake
    @impl true
    def init(opts) do
      if CheckinIntake.observing?(), do: init_observing(opts), else: init_delivering(opts)
    end

    # No forwarder and no Python client: there is nothing here that could
    # deliver.
    defp init_observing(opts) do
      dir = Path.join(Keyword.fetch!(opts, :dir), "observe")

      journal_opts =
        env_journal_opts()
        |> Keyword.merge(Keyword.get(opts, :journal_opts, []))
        |> Keyword.merge(dir: dir, name: CheckinIntake.journal())

      observer_opts =
        opts
        |> Keyword.get(:observer_opts, [])
        |> Keyword.merge(
          journal: CheckinIntake.journal(),
          dir: dir,
          name: CheckinIntake.observer()
        )

      supervise([
        {Journal, journal_opts},
        {Observer, observer_opts},
        {Compactor, compactor_opts(opts)}
      ])
    end

    defp init_delivering(opts) do
      case PythonClient.ensure_profile() do
        :ok -> :ok
        {:error, reason} -> raise "checkin intake: http profile failed: #{inspect(reason)}"
      end

      journal_opts =
        env_journal_opts()
        |> Keyword.merge(Keyword.get(opts, :journal_opts, []))
        |> Keyword.merge(
          dir: Keyword.fetch!(opts, :dir),
          name: CheckinIntake.journal(),
          draining: &CheckinIntake.draining?/0
        )

      forwarder_opts =
        opts
        |> Keyword.get(:forwarder_opts, [])
        |> Keyword.merge(
          journal: CheckinIntake.journal(),
          name: CheckinIntake.forwarder(),
          deliver: Keyword.get(opts, :deliver, &PythonClient.deliver/1),
          lookup: Keyword.get(opts, :lookup, &PythonClient.lookup/1)
        )

      supervise([
        {Journal, journal_opts},
        {Forwarder, forwarder_opts},
        {Compactor, compactor_opts(opts)}
      ])
    end

    defp env_journal_opts do
      []
      |> maybe_put_env(:max_bytes, :checkin_intake_max_bytes)
      |> maybe_put_env(:reserve_bytes, :checkin_intake_reserve_bytes)
    end

    defp maybe_put_env(opts, opt_key, env_key) do
      case Application.get_env(:lease_plane, env_key) do
        n when is_integer(n) -> Keyword.put(opts, opt_key, n)
        _ -> opts
      end
    end

    defp compactor_opts(opts) do
      opts
      |> Keyword.get(:compactor_opts, [])
      |> Keyword.merge(journal: CheckinIntake.journal(), name: CheckinIntake.compactor())
    end

    # What follows the journal reads its state from it, and must start
    # again from it whenever the journal does.
    defp supervise(children) do
      Supervisor.init(children,
        strategy: :rest_for_one,
        max_restarts: CheckinIntake.max_restarts(),
        max_seconds: CheckinIntake.max_seconds()
      )
    end
  end

  @doc false
  def max_restarts, do: @max_restarts
  @doc false
  def max_seconds, do: @max_seconds

  # ── Submitting ────────────────────────────────────────────────────────

  @doc """
  Stores one check-in. `params` is the decoded request body:

    * `"queue_key"`: the identity whose reports this one is ordered with.
    * `"arguments"`: the `process_agent_update` arguments, as an object.

  The effective key is the arguments' own `idempotency_key` when there is
  one, and a generated key otherwise. A caller's key is never replaced.
  With a caller's key, sending the same report again is answered as a
  duplicate of the stored one, which keeps the arguments it was first sent
  with; the same key with different content is a conflict. Without one, a
  second send is a new report.

  A report that was parked is the exception: sending it again makes it
  pending again with the arguments just sent, and the receipt says
  `resubmitted`. A report parked because its session had expired is
  rescued this way, by the same key and content under a current session.

  The arguments must carry the caller's own proof, `client_session_id` or
  `continuity_token`. Without one the Python server would infer the caller
  from the connection, which here is the intake's and not the agent's.

  Content is compared as sent, apart from proof and reply format. The
  Python server fills in its defaults first, so a field left out once and
  sent as its default the next time is a conflict here and a replay there.
  Its defaults are not copied: a copy that went stale would report a
  changed report as a duplicate. A conflict loses nothing, since the first
  report is stored.

  Returns `{:ok, receipt}` or `{:error, reason}` with `reason` one of
  `{:invalid, detail}`, `:too_large`, `:key_conflict`, `:draining`, `:full`,
  `:fenced`, `:not_running` and `:unavailable`.
  """
  @spec submit(map()) :: {:ok, map()} | {:error, term()}
  def submit(params) do
    case submit_with_queue_status(params) do
      {:error, {reason, _queue_has_pending}} when reason in [:draining, :full, :fenced, :too_large] ->
        {:error, reason}

      other ->
        other
    end
  end

  @doc """
  Same as `submit/1`, except `:draining`, `:full`, `:fenced`, and `:too_large` refusals return
  `{:error, {:draining | :full | :fenced | :too_large, queue_has_pending}}` so Stage 2 callers know
  whether the queue partition still holds pending items before deciding
  whether direct fallback would violate §4.4 per-identity FIFO order.
  """
  @spec submit_with_queue_status(map()) :: {:ok, map()} | {:error, term()}
  def submit_with_queue_status(params) when is_map(params) do
    if is_nil(Process.whereis(@journal)) do
      {:error, :not_running}
    else
      with {:ok, queue_key} <- queue_key(params),
           {:ok, arguments} <- arguments(params),
           {:ok, delivery_grant} <- optional_delivery_grant(params),
           {:ok, received_at} <- optional_received_at(params),
           :ok <- check_proof(arguments),
           {:ok, key, origin} <- effective_key(arguments),
           :ok <- check_draining_for_origin(origin, queue_key),
           {:ok, canonical} <- canonical(arguments),
           :ok <- check_size_for_queue(canonical, queue_key),
           {:ok, content} <- canonical(Map.drop(arguments, @not_content)) do
        id =
          case origin do
            :caller ->
              "k-" <> hex(:crypto.hash(:sha256, [<<byte_size(queue_key)::32>>, queue_key, key]))

            :generated ->
              "g-" <> hex(:crypto.strong_rand_bytes(24))
          end

        payload =
          if is_binary(delivery_grant),
            do: %{"arguments" => arguments, "delivery_grant" => delivery_grant},
            else: %{"arguments" => arguments}

        effective_received_at = received_at || DateTime.utc_now()

        attrs = %{
          id: id,
          key: key,
          queue_key: queue_key,
          received_at: effective_received_at,
          digest: hex(:crypto.hash(:sha256, content)),
          payload: payload
        }

        append(attrs, origin)
      end
    end
  end

  def submit_with_queue_status(_params), do: {:error, {:invalid, "body must be an object"}}

  # During drain, unkeyed submissions can never match an already-stored report,
  # so refuse them immediately. Caller-keyed submissions proceed to the journal
  # lookup so an idempotent retry of an already-stored report still receives its
  # duplicate receipt while any new write or parked resubmission is refused.
  defp check_draining_for_origin(:generated, queue_key) do
    if draining?() do
      has_pending =
        try do
          Journal.queue_has_pending?(@journal, queue_key)
        catch
          :exit, _ -> true
        end

      {:error, {:draining, has_pending}}
    else
      :ok
    end
  end

  defp check_draining_for_origin(:caller, _queue_key), do: :ok

  defp check_size_for_queue(canonical, queue_key) do
    case check_size(canonical) do
      :ok ->
        :ok

      {:error, :too_large} ->
        has_pending =
          try do
            Journal.queue_has_pending?(@journal, queue_key)
          catch
            :exit, _ -> true
          end

        {:error, {:too_large, has_pending}}
    end
  end

  defp append(attrs, origin, retry? \\ true) do
    case Journal.submit_append(@journal, attrs) do
      {:ok, ordinal} ->
        {:ok, receipt(attrs, origin, ordinal, :new, false, attrs.received_at)}

      {:ok, :duplicate, ordinal, meta} ->
        {:ok,
         receipt(
           attrs,
           origin,
           ordinal,
           :duplicate,
           Map.get(meta, :already_settled, false),
           Map.get(meta, :received_at) || attrs.received_at
         )}

      {:ok, :resubmitted, ordinal} ->
        {:ok, receipt(attrs, origin, ordinal, :resubmitted, false, attrs.received_at)}

      {:error, {:draining, has_pending}} ->
        {:error, {:draining, has_pending}}

      {:error, :draining} ->
        {:error, {:draining, true}}

      {:error, :id_conflict} ->
        {:error, :key_conflict}

      {:error, {:full, has_pending}} ->
        # Full may mean full of history. Take that out and try once more
        # before refusing a report there is room for. With no history a
        # rewrite frees nothing and only holds the journal up, so none is
        # made; the second try still is, because no history now can mean
        # that another caller's rewrite has just made the room.
        if retry? and make_room() == :ok,
          do: append(attrs, origin, false),
          else: {:error, {:full, has_pending}}

      {:error, :full} ->
        if retry? and make_room() == :ok,
          do: append(attrs, origin, false),
          else: {:error, {:full, true}}

      {:error, {:integrity, has_pending}} ->
        {:error, {:fenced, has_pending}}

      {:error, :integrity} ->
        {:error, {:fenced, true}}

      {:error, _reason} ->
        {:error, :unavailable}
    end
  catch
    :exit, {:noproc, _} -> {:error, :not_running}
    :exit, _reason -> {:error, :unavailable}
  end

  # The count waits as long as a rewrite may take: it can queue behind one.
  defp make_room do
    if Compactor.history?(Journal.stats(@journal, 60_000)),
      do: Journal.compact(@journal),
      else: :ok
  end

  defp receipt(attrs, origin, ordinal, arrival, already_settled, received_at) do
    %{
      intake_id: attrs.id,
      idempotency_key: attrs.key,
      key_origin: origin,
      ordinal: ordinal,
      received_at: DateTime.to_iso8601(received_at),
      duplicate: arrival != :new,
      resubmitted: arrival == :resubmitted,
      already_settled: already_settled,
      stored: true,
      accepted_by_server: "not_yet_known"
    }
  end

  defp optional_delivery_grant(%{"delivery_grant" => nil}), do: {:ok, nil}

  defp optional_delivery_grant(%{"delivery_grant" => grant})
       when is_binary(grant) and byte_size(grant) <= @max_delivery_grant_bytes do
    if text?(grant),
      do: {:ok, grant},
      else: {:error, {:invalid, "delivery_grant must not be blank"}}
  end

  defp optional_delivery_grant(%{"delivery_grant" => _other}),
    do:
      {:error,
       {:invalid,
        "delivery_grant must be a non-blank string of at most #{@max_delivery_grant_bytes} bytes"}}

  defp optional_delivery_grant(_params), do: {:ok, nil}

  defp optional_received_at(%{"received_at" => nil}), do: {:ok, nil}

  defp optional_received_at(%{"received_at" => raw}) when is_binary(raw) and byte_size(raw) <= 64 do
    case DateTime.from_iso8601(String.trim(raw)) do
      {:ok, dt, _offset} -> {:ok, dt}
      {:error, _reason} -> {:error, {:invalid, "received_at must be an ISO-8601 timestamp"}}
    end
  end

  defp optional_received_at(%{"received_at" => _other}),
    do: {:error, {:invalid, "received_at must be an ISO-8601 timestamp"}}

  defp optional_received_at(_params), do: {:ok, nil}

  defp queue_key(%{"queue_key" => key})
       when is_binary(key) and key != "" and byte_size(key) <= @max_key_bytes,
       do: {:ok, key}

  defp queue_key(_params),
    do: {:error, {:invalid, "queue_key must be a string of 1 to #{@max_key_bytes} bytes"}}

  defp arguments(%{"arguments" => %{"receipt_only" => _}}),
    do: {:error, {:invalid, "arguments must not carry receipt_only"}}

  defp arguments(%{"arguments" => arguments}) when is_map(arguments), do: {:ok, arguments}
  defp arguments(_params), do: {:error, {:invalid, "arguments must be an object"}}

  defp check_proof(arguments) do
    if Enum.any?(~w(client_session_id continuity_token), &text?(arguments[&1])),
      do: :ok,
      else: {:error, {:invalid, "arguments must carry client_session_id or continuity_token"}}
  end

  defp text?(value), do: is_binary(value) and String.valid?(value) and String.trim(value) != ""

  # The Python server refuses a blank key, so one is refused here first.
  defp effective_key(%{"idempotency_key" => key})
       when is_binary(key) and byte_size(key) <= @max_key_bytes do
    if text?(key),
      do: {:ok, key, :caller},
      else: {:error, {:invalid, "idempotency_key must not be blank"}}
  end

  defp effective_key(%{"idempotency_key" => _other}),
    do: {:error, {:invalid, "idempotency_key must be a string of 1 to #{@max_key_bytes} bytes"}}

  defp effective_key(_arguments),
    do: {:ok, "intake-" <> hex(:crypto.strong_rand_bytes(16)), :generated}

  defp check_size(canonical) do
    limit =
      Application.get_env(:lease_plane, :checkin_intake_max_arguments_bytes) ||
        @default_max_arguments_bytes

    if IO.iodata_length(canonical) <= limit, do: :ok, else: {:error, :too_large}
  end

  # JSON with object keys in byte order, so that the same content always
  # has the same digest whatever order its keys arrived in.
  defp canonical(value) do
    {:ok, encode(value)}
  rescue
    _error -> {:error, {:invalid, "arguments must be JSON"}}
  end

  defp encode(map) when is_map(map) and not is_struct(map) do
    pairs =
      map
      |> Enum.map(fn {k, v} when is_binary(k) -> {k, v} end)
      |> Enum.sort_by(&elem(&1, 0))
      |> Enum.map(fn {k, v} -> [Jason.encode!(k), ?:, encode(v)] end)
      |> Enum.intersperse(?,)

    [?{, pairs, ?}]
  end

  defp encode(list) when is_list(list),
    do: [?[, list |> Enum.map(&encode/1) |> Enum.intersperse(?,), ?]]

  defp encode(scalar)
       when is_binary(scalar) or is_number(scalar) or is_boolean(scalar) or is_nil(scalar),
       do: Jason.encode!(scalar)

  defp hex(bytes), do: Base.encode16(bytes, case: :lower)

  # ── Observing ─────────────────────────────────────────────────────────

  @doc """
  Records one notice about a check-in the Python server is handling. See
  `Observer` for its fields. Returns `:ok` or `{:error, reason}` with
  `reason` one of `{:invalid, detail}`, `:full`, `:fenced`, `:not_running`
  and `:unavailable`.
  """
  @spec notice(term()) :: :ok | {:error, term()}
  def notice(params) when is_map(params) do
    case Observer.notice(@observer, params) do
      :ok -> :ok
      {:error, {:invalid, _detail}} = error -> error
      {:error, :full} -> {:error, :full}
      {:error, :integrity} -> {:error, :fenced}
      {:error, _reason} -> {:error, :unavailable}
    end
  catch
    :exit, {:noproc, _} -> {:error, :not_running}
    :exit, _reason -> {:error, :unavailable}
  end

  def notice(_params), do: {:error, {:invalid, "body must be an object"}}

  # ── Operator tooling (Exit Check 6) ───────────────────────────────────

  @doc """
  Switches a running delivering intake into drain mode: new submissions are
  refused with `:draining` while the forwarder keeps running to drain held
  pending items. Idempotent when already draining.

  Preserves the admission-blocking flag immediately and waits for the journal
  to acknowledge the drain barrier before returning `{:ok, status}`. Returns
  `{:error, :unavailable}` if the journal cannot confirm the barrier.
  """
  @spec drain() :: {:ok, map()} | {:error, :off | :not_running | :unavailable}
  def drain do
    cond do
      not enabled?() ->
        {:error, :off}

      is_nil(Process.whereis(@supervisor)) or is_nil(Process.whereis(@journal)) ->
        {:error, :not_running}

      true ->
        was_draining = draining?()
        Application.put_env(:lease_plane, :checkin_intake_draining, true)

        unless was_draining do
          Logger.warning(
            "checkin intake: drain mode activated; rejecting new submissions while forwarding pending items"
          )
        end

        # Serialize the drain transition through the journal so no in-flight
        # submit can append after drain/0 reports remaining pending counts.
        # Only report success once the journal acknowledges the barrier.
        timeout =
          Application.get_env(:lease_plane, :checkin_intake_drain_timeout_ms) ||
            @default_drain_timeout_ms

        try do
          case Journal.set_draining(@journal, true, timeout) do
            :ok -> {:ok, status()}
            {:error, _reason} -> {:error, :unavailable}
          end
        catch
          :exit, {:noproc, _} -> {:error, :not_running}
          :exit, _reason -> {:error, :unavailable}
        end
    end
  end

  @doc """
  Non-mutating, bounded export of held `pending` and `parked` journal entries.
  Redacts credential keys in exported `payload` arguments without modifying
  the journal.
  """
  @spec export(keyword()) :: {:ok, map()} | {:error, term()}
  def export(opts \\ []) when is_list(opts) do
    cond do
      not enabled?() ->
        {:error, :off}

      is_nil(Process.whereis(@journal)) ->
        {:error, :not_running}

      true ->
        snapshot = Journal.export(@journal, opts)
        entries = Enum.map(snapshot.entries, &format_export_entry/1)

        state =
          cond do
            snapshot.integrity != :ok -> "fenced"
            draining?() -> "draining"
            true -> "running"
          end

        {:ok,
         %{
           exported_at: DateTime.to_iso8601(DateTime.utc_now()),
           state: state,
           draining: draining?(),
           integrity: Atom.to_string(snapshot.integrity),
           damaged_copy_kept: snapshot.damaged_copy_kept,
           total_pending: snapshot.total_pending,
           total_parked: snapshot.total_parked,
           count: length(entries),
           has_more: snapshot.has_more,
           next_after_ordinal: snapshot.next_after_ordinal,
           entries: entries
         }}
    end
  catch
    :exit, {:noproc, _} -> {:error, :not_running}
    :exit, _reason -> {:error, :unavailable}
  end

  @doc """
  Explicitly clears `checkin-intake.fenced` on a running delivering intake
  without losing held `pending`/`parked` items or `.damaged-*` forensic copies.
  """
  @spec clear_fence(map()) :: {:ok, map()} | {:error, term()}
  def clear_fence(params \\ %{})

  def clear_fence(%{"_json" => _}), do: {:error, {:invalid, "body must be an object"}}

  def clear_fence(params) when is_map(params) do
    with :ok <- require_delivering_running(),
         {:ok, reason} <- parse_clear_fence_reason(params) do
      case Journal.clear_fence(@journal, reason: reason) do
        {:ok, result} ->
          current = status()

          integrity =
            case get_in(current, [:journal, :integrity]) do
              atom when is_atom(atom) and not is_nil(atom) -> Atom.to_string(atom)
              _ -> "unknown"
            end

          {:ok,
           %{
             cleared: result.cleared,
             was_fenced: result.was_fenced,
             state: current.state,
             integrity: integrity,
             pending: result.pending,
             parked: result.parked,
             damaged_copy_kept: result.damaged_copy_kept
           }}

        {:error, reason} ->
          {:error, reason}
      end
    end
  catch
    :exit, {:noproc, _} -> {:error, :not_running}
    :exit, _reason -> {:error, :unavailable}
  end

  def clear_fence(_params), do: {:error, {:invalid, "body must be an object"}}

  defp require_delivering_running do
    cond do
      not enabled?() -> {:error, :off}
      is_nil(Process.whereis(@supervisor)) or is_nil(Process.whereis(@journal)) -> {:error, :not_running}
      true -> :ok
    end
  end

  defp parse_clear_fence_reason(params) do
    case Map.get(params, "reason") do
      nil ->
        {:ok, "operator_request"}

      reason when is_binary(reason) ->
        trimmed =
          reason
          |> String.replace(~r/[\r\n\x00-\x1f\x7f]+/, " ")
          |> String.trim()

        cond do
          trimmed == "" ->
            {:error, {:invalid, "reason must not be blank"}}

          byte_size(trimmed) > @max_clear_fence_reason_bytes ->
            {:error,
             {:invalid, "reason must be at most #{@max_clear_fence_reason_bytes} bytes"}}

          true ->
            {:ok, trimmed}
        end

      _other ->
        {:error, {:invalid, "reason must be a string"}}
    end
  end

  defp format_export_entry(%{status: status, item: item, reason: reason, parked_at: parked_at}) do
    {sanitized_payload, redacted} = sanitize_payload(item.payload)

    %{
      intake_id: item.id,
      idempotency_key: item.key,
      queue_key: item.queue_key,
      ordinal: item.ordinal,
      received_at: DateTime.to_iso8601(item.received_at),
      content_digest: item.digest,
      status: Atom.to_string(status),
      reason: reason,
      parked_at: if(parked_at, do: DateTime.to_iso8601(parked_at), else: nil),
      payload: sanitized_payload,
      redacted_fields: redacted |> Map.keys() |> Enum.sort()
    }
  end

  defp sanitize_payload(value), do: sanitize_value(value, [], %{})

  defp sanitize_value(map, path, redacted) when is_map(map) and not is_struct(map) do
    Enum.reduce(map, {%{}, redacted}, fn {k, v}, {acc, seen} ->
      key_str = to_string(k)
      full_path = Enum.reverse([key_str | path]) |> Enum.join(".")

      if Regex.match?(@secret_key_regex, String.trim(key_str)) do
        {Map.put(acc, k, "[REDACTED]"), Map.put(seen, full_path, true)}
      else
        {clean_v, seen} = sanitize_value(v, [key_str | path], seen)
        {Map.put(acc, k, clean_v), seen}
      end
    end)
  end

  defp sanitize_value(list, path, redacted) when is_list(list) do
    {items, seen} =
      Enum.map_reduce(list, redacted, fn elem, seen ->
        sanitize_value(elem, path, seen)
      end)

    {items, seen}
  end

  defp sanitize_value(scalar, _path, redacted), do: {scalar, redacted}

  # ── Status ────────────────────────────────────────────────────────────

  @doc """
  The intake's state for the health route. Never raises and never waits
  longer than #{@status_timeout_ms} ms on either process.

  `state` is `"off"`, `"running"`, `"draining"`, `"observing"`, `"fenced"`
  (the journal found a gap and refuses new items), `"degraded"` (one of its
  two processes did not answer), `"start_failed"` or `"stopped"`.
  """
  @spec status() :: map()
  def status do
    cond do
      not enabled?() and not observing?() ->
        %{enabled: false, state: "off"}

      error = Application.get_env(:lease_plane, :checkin_intake_start_error) ->
        %{enabled: true, state: "start_failed", reason: error}

      is_nil(Process.whereis(@supervisor)) ->
        %{enabled: true, state: "stopped"}

      observing?() ->
        observing_status(ask(&Journal.stats/1, @journal), ask(&Observer.summary/1, @observer))

      true ->
        running_status(ask(&Journal.stats/1, @journal), ask(&Forwarder.stats/1, @forwarder))
    end
  end

  defp running_status(journal, forwarder) do
    draining = draining?()

    state =
      cond do
        is_nil(journal) or is_nil(forwarder) -> "degraded"
        journal.integrity != :ok -> "fenced"
        draining -> "draining"
        true -> "running"
      end

    %{enabled: true, state: state, draining: draining}
    |> Map.merge(journal_status(journal))
    |> Map.put(:forwarder, forwarder)
    |> Map.put(:receipt_lookup, PythonClient.receipt_lookup_state())
  end

  defp observing_status(journal, observed) do
    state =
      cond do
        is_nil(journal) or is_nil(observed) -> "degraded"
        journal.integrity != :ok -> "fenced"
        true -> "observing"
      end

    %{enabled: true, state: state}
    |> Map.merge(journal_status(journal))
    |> Map.put(:observed, observed)
  end

  defp journal_status(nil), do: %{journal: nil}

  defp journal_status(stats) do
    now = DateTime.utc_now()
    threshold = parked_escalation_seconds()

    oldest_pending_age =
      case stats.oldest_pending_at do
        %DateTime{} = at -> max(DateTime.diff(now, at, :second), 0)
        _ -> nil
      end

    oldest_parked_age =
      case stats.oldest_parked_at do
        %DateTime{} = at -> max(DateTime.diff(now, at, :second), 0)
        _ -> nil
      end

    %{
      journal: %{
        pending: stats.pending,
        parked: stats.parked,
        settled_held: stats.settled_held,
        bytes: stats.bytes,
        max_bytes: stats.max_bytes,
        reserve_bytes: stats.reserve_bytes,
        integrity: stats.integrity,
        repaired: stats.repaired,
        damaged_copy_kept: Map.get(stats, :damaged_copy_kept, not is_nil(stats.damaged_copy)),
        oldest_pending_age_seconds: oldest_pending_age,
        oldest_parked_age_seconds: oldest_parked_age,
        parked_escalation_threshold_seconds: threshold,
        parked_escalation_exceeded:
          is_integer(oldest_parked_age) and oldest_parked_age >= threshold
      }
    }
  end

  defp ask(fun, name) do
    task = Task.async(fn -> safe(fun, name) end)

    case Task.yield(task, @status_timeout_ms) || Task.shutdown(task, :brutal_kill) do
      {:ok, result} -> result
      _ -> nil
    end
  end

  defp safe(fun, name) do
    fun.(name)
  catch
    :exit, _reason -> nil
  end

  # ── Start failures ────────────────────────────────────────────────────

  defp dir(opts),
    do: Keyword.get(opts, :dir) || Application.get_env(:lease_plane, :checkin_intake_dir)

  defp start_failed(tag) do
    Logger.error("checkin intake did not start: #{tag}. The lease plane runs without it.")
    Application.put_env(:lease_plane, :checkin_intake_start_error, tag)
    :ok
  end

  # A start error can carry a child's arguments. Only its kind is kept.
  defp reason_tag({:shutdown, {:failed_to_start_child, child, reason}}),
    do: "#{inspect(child)}:#{reason_tag(reason)}"

  # `Supervisor.start_child/2` pairs the reason with the child's spec.
  defp reason_tag({reason, _spec}) when is_tuple(reason), do: reason_tag(reason)
  defp reason_tag({kind, _detail}) when is_atom(kind), do: Atom.to_string(kind)
  defp reason_tag(kind) when is_atom(kind), do: Atom.to_string(kind)
  defp reason_tag(_reason), do: "error"
end
