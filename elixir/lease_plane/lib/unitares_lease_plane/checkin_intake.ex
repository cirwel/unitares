defmodule UnitaresLeasePlane.CheckinIntake do
  @moduledoc """
  Entry point of the check-in intake
  (`docs/proposals/active/checkin-intake-on-beam-v0.md` §4.2 and §4.4).

  The intake stores a check-in in its journal before answering, then
  delivers it to the Python server in order and retries until an outcome
  is known. It decides nothing about who the caller is: the Python server
  resolves identity from the stored arguments when the item is delivered.

  It is off unless `UNITARES_CHECKIN_INTAKE=1`. Off means no intake
  process runs and no file is written. Switched on, it also needs
  `UNITARES_CHECKIN_INTAKE_DIR`, the journal's directory; without it the
  intake does not start and `status/0` says so.

  ## Observing

  `UNITARES_CHECKIN_INTAKE=observe` starts a different, smaller tree: a
  journal and an `Observer`, which records notices about check-ins that the
  Python server handles itself. No forwarder runs and `submit/1` stays off,
  so nothing can be delivered. Its files are in the `observe` directory
  under the intake's own, so a later switch to `1` never finds them.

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
  @status_timeout_ms 1_000

  # How a caller proves itself and what reply it asks for. The Python
  # server leaves these out when it compares a repeated key's content
  # (`capture_checkpoint_request`), and so does the digest here: the same
  # report sent again after a rebind is the same report.
  @not_content ~w(
    client_session_id continuity_token api_key require_strong_identity
    response_mode lite include_memory_suggestions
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
  Whether the switch is on for storing and delivering check-ins. Says
  nothing about whether the intake is running.
  """
  def enabled?, do: Application.get_env(:lease_plane, :checkin_intake_enabled, false) == true

  @doc "Whether the switch is set to observe. Never true together with `enabled?/0`."
  def observing?,
    do:
      not enabled?() and
        Application.get_env(:lease_plane, :checkin_intake_observe, false) == true

  @doc """
  Reads the switch and the directory from the environment into the
  application's settings.
  """
  def configure_from_env(env \\ System.get_env()) do
    Application.put_env(
      :lease_plane,
      :checkin_intake_enabled,
      Map.get(env, "UNITARES_CHECKIN_INTAKE") == "1"
    )

    Application.put_env(
      :lease_plane,
      :checkin_intake_observe,
      Map.get(env, "UNITARES_CHECKIN_INTAKE") == "observe"
    )

    case Map.get(env, "UNITARES_CHECKIN_INTAKE_DIR") do
      dir when is_binary(dir) and dir != "" ->
        Application.put_env(:lease_plane, :checkin_intake_dir, dir)

      _ ->
        Application.delete_env(:lease_plane, :checkin_intake_dir)
    end

    :ok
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
        opts
        |> Keyword.get(:journal_opts, [])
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
        opts
        |> Keyword.get(:journal_opts, [])
        |> Keyword.merge(dir: Keyword.fetch!(opts, :dir), name: CheckinIntake.journal())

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
  `{:invalid, detail}`, `:too_large`, `:key_conflict`, `:full`, `:fenced`,
  `:not_running` and `:unavailable`.
  """
  @spec submit(map()) :: {:ok, map()} | {:error, term()}
  def submit(params) when is_map(params) do
    with {:ok, queue_key} <- queue_key(params),
         {:ok, arguments} <- arguments(params),
         :ok <- check_proof(arguments),
         {:ok, key, origin} <- effective_key(arguments),
         {:ok, canonical} <- canonical(arguments),
         :ok <- check_size(canonical),
         {:ok, content} <- canonical(Map.drop(arguments, @not_content)) do
      id =
        case origin do
          :caller ->
            "k-" <> hex(:crypto.hash(:sha256, [<<byte_size(queue_key)::32>>, queue_key, key]))

          :generated ->
            "g-" <> hex(:crypto.strong_rand_bytes(24))
        end

      attrs = %{
        id: id,
        key: key,
        queue_key: queue_key,
        digest: hex(:crypto.hash(:sha256, content)),
        payload: %{"arguments" => arguments}
      }

      append(attrs, origin)
    end
  end

  def submit(_params), do: {:error, {:invalid, "body must be an object"}}

  defp append(attrs, origin, retry? \\ true) do
    case Journal.append(@journal, attrs) do
      {:ok, ordinal} ->
        {:ok, receipt(attrs, origin, ordinal, :new)}

      {:ok, known, ordinal} when known in [:duplicate, :resubmitted] ->
        {:ok, receipt(attrs, origin, ordinal, known)}

      {:error, :id_conflict} ->
        {:error, :key_conflict}

      {:error, :full} ->
        # Full may mean full of history. Take that out and try once more
        # before refusing a report there is room for. With no history a
        # rewrite frees nothing and only holds the journal up, so none is
        # made; the second try still is, because no history now can mean
        # that another caller's rewrite has just made the room.
        if retry? and make_room() == :ok,
          do: append(attrs, origin, false),
          else: {:error, :full}

      {:error, :integrity} ->
        {:error, :fenced}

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

  defp receipt(attrs, origin, ordinal, arrival) do
    %{
      intake_id: attrs.id,
      idempotency_key: attrs.key,
      key_origin: origin,
      ordinal: ordinal,
      duplicate: arrival != :new,
      resubmitted: arrival == :resubmitted,
      stored: true,
      accepted_by_server: "not_yet_known"
    }
  end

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

  # ── Status ────────────────────────────────────────────────────────────

  @doc """
  The intake's state for the health route. Never raises and never waits
  longer than #{@status_timeout_ms} ms on either process.

  `state` is `"off"`, `"running"`, `"observing"`, `"fenced"` (the journal found a gap and
  refuses new items), `"degraded"` (one of its two processes did not
  answer), `"start_failed"` or `"stopped"`.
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
    state =
      cond do
        is_nil(journal) or is_nil(forwarder) -> "degraded"
        journal.integrity != :ok -> "fenced"
        true -> "running"
      end

    %{enabled: true, state: state}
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
    age =
      case stats.oldest_pending_at do
        %DateTime{} = at -> max(DateTime.diff(DateTime.utc_now(), at, :second), 0)
        _ -> nil
      end

    %{
      journal: %{
        pending: stats.pending,
        parked: stats.parked,
        settled_held: stats.settled_held,
        bytes: stats.bytes,
        max_bytes: stats.max_bytes,
        integrity: stats.integrity,
        repaired: stats.repaired,
        damaged_copy_kept: not is_nil(stats.damaged_copy),
        oldest_pending_age_seconds: age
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
