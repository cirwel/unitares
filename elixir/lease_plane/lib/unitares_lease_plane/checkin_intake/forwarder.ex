defmodule UnitaresLeasePlane.CheckinIntake.Forwarder do
  @moduledoc """
  Delivers journalled check-ins to the Python server and records what
  became of each (`docs/proposals/active/checkin-intake-on-beam-v0.md`
  §4.4).

  One process schedules every delivery:

    * **Order.** Each queue key has its own queue in arrival order, and at
      most one of its items is being delivered at a time. A later item
      for a key never starts before the earlier one is settled. Keys do
      not wait for each other.
    * **A cap.** At most `:max_concurrency` deliveries run at once, across
      all keys, so that a server that has just come back is not handed
      every queue together.
    * **Retries.** An attempt the classifier calls `:retry` is tried again
      with the same key after a capped, jittered backoff. After
      `:max_attempts` the item is parked and its queue moves on.
    * **Ask before recording a refusal.** A final or unrecognised answer
      is followed by a receipt lookup. If the check-in turns out to have
      been accepted, it is recorded as delivered. If the lookup cannot be
      made, the item is retried, not refused.
    * **The same refusal for both** (an expired session, for one) is
      tried `:max_refusals` times, not `:max_attempts`: a wrong proof reads
      the same as a short outage of the session store, so it gets about a
      minute, and then the item is parked under that reason and the queue
      moves on. Sending the report again rescues it (`Journal.append/3`).
    * **"Not found" can come too early.** After an attempt that got no
      answer or one that is retried, and after a restart, the server may
      still be working on the check-in. Until `:unanswered_ms` has passed,
      "not found" is retried.
    * **Assessment is tracked apart from acceptance.** An accepted
      check-in whose assessment is not known to have finished is settled
      as `:accepted_unassessed`.

  The two calls to the Python server are injected as functions, so this
  module holds no transport, URL or credential:

    * `:deliver` takes an item and returns `{:ok, status, body}` or
      `{:error, reason}`, as `Classifier.classify/1` expects.
    * `:lookup` takes an item and returns `{:found, checkpoint_id,
      :completed | :unknown}`, `:not_found`, `:conflict` or
      `{:error, reason}`.

  `UnitaresLeasePlane.CheckinIntake` starts this module with
  `PythonClient` for both calls, and only when the intake is switched on.
  """

  use GenServer

  require Logger

  alias UnitaresLeasePlane.CheckinIntake.{Classifier, Journal}

  @default_max_concurrency 4
  @default_base_backoff_ms 500
  @default_max_backoff_ms 60_000
  @default_max_attempts 20
  @default_max_refusals 8
  # The Python handler's 60 s limit and a margin.
  @default_unanswered_ms 70_000
  # Above the Python handler's own 60 s limit, so that its answer about a
  # slow check-in is heard before the attempt is given up.
  @default_attempt_timeout_ms 90_000
  @default_settle_timeout_ms 15_000
  @max_detail_bytes 256

  # ── Public API ────────────────────────────────────────────────────────

  @doc """
  Starts a forwarder.

  Required: `:journal`, `:deliver`, `:lookup`. Optional: `:name`,
  `:max_concurrency`, `:base_backoff_ms`, `:max_backoff_ms`,
  `:max_attempts`, `:max_refusals`, `:unanswered_ms`, `:attempt_timeout_ms`,
  `:settle_timeout_ms`, and `:observer`, a pid that is sent
  `{:checkin_intake_settled, id, outcome}` after each settlement is
  stored.
  """
  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :name)
    GenServer.start_link(__MODULE__, opts, if(name, do: [name: name], else: []))
  end

  @doc """
  Counts for a health report: `:queued` (not yet started), `:in_flight`,
  `:backing_off` (keys waiting to retry), `:keys`, and `:settled`, a map
  of outcome tag to count since this process started.
  """
  @spec stats(GenServer.server()) :: map()
  def stats(forwarder), do: GenServer.call(forwarder, :stats)

  # ── GenServer ─────────────────────────────────────────────────────────

  @impl true
  def init(opts) do
    journal = Keyword.fetch!(opts, :journal)

    state = %{
      journal: journal,
      deliver: Keyword.fetch!(opts, :deliver),
      lookup: Keyword.fetch!(opts, :lookup),
      observer: Keyword.get(opts, :observer),
      max_concurrency: Keyword.get(opts, :max_concurrency, @default_max_concurrency),
      base_backoff_ms: Keyword.get(opts, :base_backoff_ms, @default_base_backoff_ms),
      max_backoff_ms: Keyword.get(opts, :max_backoff_ms, @default_max_backoff_ms),
      max_attempts: Keyword.get(opts, :max_attempts, @default_max_attempts),
      max_refusals: Keyword.get(opts, :max_refusals, @default_max_refusals),
      unanswered_ms: Keyword.get(opts, :unanswered_ms, @default_unanswered_ms),
      attempt_timeout_ms: Keyword.get(opts, :attempt_timeout_ms, @default_attempt_timeout_ms),
      settle_timeout_ms: Keyword.get(opts, :settle_timeout_ms, @default_settle_timeout_ms),
      journal_pid: nil,
      # queue key => :queue of items, arrival order; the head is the item
      # being worked on when the key is busy.
      queues: %{},
      # ids queued or in flight, so that an item is never held twice
      known: MapSet.new(),
      # keys with a head item that may start now, oldest request first
      ready: :queue.new(),
      # keys whose head item is being delivered or looked up
      busy: MapSet.new(),
      # keys waiting for a backoff timer
      waiting: MapSet.new(),
      # queue key => attempts made on its head item
      attempts: %{},
      # queue key => times its head item and the lookup for it were refused alike
      refusals: %{},
      # queue key => time until which an unanswered attempt on its head item
      # may still be accepted
      open_until: %{},
      # attempt pid => %{timer:, key:, phase:, verdict:}
      in_flight: %{},
      # queue key => an outcome the journal has not yet stored
      unsettled: %{},
      settled: %{}
    }

    # Attempts are linked, so that they die with this process and cannot
    # go on holding a connection after it. Their exits are trapped; the
    # journal's is not survived: this process holds nothing the journal
    # does not, and rebuilds from it when both are started again.
    Process.flag(:trap_exit, true)

    with pid when is_pid(pid) <- GenServer.whereis(journal),
         true <- Process.link(pid),
         {:ok, held} <- subscribe(journal) do
      state = %{state | journal_pid: pid}
      state = Enum.reduce(held, state, &enqueue(&2, &1))
      # An earlier forwarder may have been delivering any of the heads.
      state = state.queues |> Map.keys() |> Enum.reduce(state, &unsettled(&2, &1))
      {:ok, schedule(state)}
    else
      nil ->
        {:stop, {:journal_unavailable, :not_running}}

      {:error, :already_subscribed} ->
        # Another forwarder is delivering from this journal. Two would
        # each deliver every item.
        {:stop, :journal_already_has_a_forwarder}

      {:error, reason} ->
        {:stop, {:journal_unavailable, reason}}
    end
  end

  defp subscribe(journal) do
    Journal.subscribe(journal, self())
  catch
    :exit, _reason -> {:error, :not_running}
  end

  @impl true
  def handle_call(:stats, _from, state) do
    queued =
      Enum.reduce(state.queues, 0, fn {key, queue}, acc ->
        acc + :queue.len(queue) - if(MapSet.member?(state.busy, key), do: 1, else: 0)
      end)

    reply = %{
      queued: queued,
      in_flight: map_size(state.in_flight),
      backing_off: MapSet.size(state.waiting),
      keys: map_size(state.queues),
      settled: state.settled
    }

    {:reply, reply, state}
  end

  @impl true
  def handle_info({:checkin_intake_accepted, item}, state) do
    {:noreply, state |> enqueue(item) |> schedule()}
  end

  def handle_info({:attempt_result, pid, result}, state), do: finish_attempt(state, pid, result)

  # A shutdown reason: stopping with the journal is this process doing
  # its job, not a fault of its own to report.
  def handle_info({:EXIT, pid, reason}, %{journal_pid: pid} = state) do
    {:stop, {:shutdown, {:journal_down, reason}}, state}
  end

  # An attempt that exits after reporting has already been taken out of
  # `in_flight`; one that is still there died without an answer.
  # The reason can hold what the attempt was working on. It is not kept.
  def handle_info({:EXIT, pid, _reason}, state) do
    finish_attempt(state, pid, {:error, :attempt_crashed})
  end

  def handle_info({:attempt_timeout, pid}, state) do
    if Map.has_key?(state.in_flight, pid) do
      Process.unlink(pid)
      Process.exit(pid, :kill)
      finish_attempt(state, pid, {:error, :attempt_timeout})
    else
      {:noreply, state}
    end
  end

  def handle_info({:retry, key}, state) do
    if MapSet.member?(state.waiting, key) do
      state = %{state | waiting: MapSet.delete(state.waiting, key)}

      case Map.fetch(state.unsettled, key) do
        # The outcome is known and only its record is owed. Store it; do
        # not send the check-in to the server again.
        {:ok, outcome} -> {:noreply, state |> settle(key, outcome) |> schedule()}
        :error -> {:noreply, state |> make_ready(key) |> schedule()}
      end
    else
      {:noreply, state}
    end
  end

  def handle_info(_other, state), do: {:noreply, state}

  # A linked process is not taken down by a normal exit, so attempts still
  # running are stopped by hand. Otherwise one could go on delivering an
  # item that a replacement forwarder has started again.
  @impl true
  def terminate(_reason, state) do
    for {pid, _flight} <- state.in_flight do
      Process.unlink(pid)
      Process.exit(pid, :kill)
    end

    :ok
  end

  # A crash report prints the state and the last message. Both can hold
  # check-in payloads, so neither is printed.
  @impl true
  def format_status(status) do
    status
    |> Map.replace(:message, :redacted)
    |> Map.replace_lazy(:reason, &redact_reason/1)
    |> Map.replace(:log, [])
    |> Map.update(:state, nil, fn
      %{queues: queues, in_flight: in_flight} ->
        %{keys: map_size(queues), in_flight: map_size(in_flight)}

      other ->
        other
    end)
  end

  # The exit reason of a crash carries a stacktrace, and the top frame of
  # a clause error holds the arguments, which can be an item. Only the
  # kind of the reason is printed.
  defp redact_reason(reason) when is_atom(reason), do: reason
  defp redact_reason({%module{}, stack}) when is_list(stack), do: {module, :redacted}
  defp redact_reason({kind, _detail}) when is_atom(kind), do: {kind, :redacted}
  defp redact_reason(_reason), do: :redacted

  # ── Queues ────────────────────────────────────────────────────────────

  # Items are told apart by ordinal, not by id: an id can arrive again while
  # the settlement of its earlier arrival is still being tried here.
  defp enqueue(state, item) do
    if MapSet.member?(state.known, item.ordinal) do
      state
    else
      key = item.queue_key
      queue = Map.get(state.queues, key, :queue.new())
      first? = :queue.is_empty(queue)

      state = %{
        state
        | queues: Map.put(state.queues, key, :queue.in(item, queue)),
          known: MapSet.put(state.known, item.ordinal)
      }

      if first?, do: make_ready(state, key), else: state
    end
  end

  defp make_ready(state, key), do: %{state | ready: :queue.in(key, state.ready)}

  defp head(state, key) do
    {:value, item} = :queue.peek(Map.fetch!(state.queues, key))
    item
  end

  # Starts as many ready keys as the cap allows.
  defp schedule(state) do
    if map_size(state.in_flight) < state.max_concurrency do
      case :queue.out(state.ready) do
        {:empty, _} ->
          state

        {{:value, key}, ready} ->
          state = %{state | ready: ready}
          state |> start(key, :deliver, nil) |> schedule()
      end
    else
      state
    end
  end

  # Runs one call to the Python server in its own process, so that a slow
  # or crashing call cannot stall the schedule.
  defp start(state, key, phase, verdict) do
    item = head(state, key)
    fun = if phase == :deliver, do: state.deliver, else: state.lookup
    parent = self()

    pid = spawn_link(fn -> send(parent, {:attempt_result, self(), attempt(fun, item)}) end)
    timer = Process.send_after(self(), {:attempt_timeout, pid}, state.attempt_timeout_ms)

    %{
      state
      | busy: MapSet.put(state.busy, key),
        in_flight:
          Map.put(state.in_flight, pid, %{timer: timer, key: key, phase: phase, verdict: verdict})
    }
  end

  # A call that raises or exits is an attempt that failed, reported by
  # its kind. Left to crash, the process would log its exit reason, which
  # can hold the item and the request's credentials.
  defp attempt(fun, item) do
    fun.(item)
  rescue
    error -> {:error, {:attempt_raised, error.__struct__}}
  catch
    kind, _value -> {:error, {:attempt_raised, kind}}
  end

  defp finish_attempt(state, pid, result) do
    case Map.pop(state.in_flight, pid) do
      {nil, _} ->
        {:noreply, state}

      {flight, in_flight} ->
        Process.cancel_timer(flight.timer)
        state = %{state | in_flight: in_flight}
        {:noreply, state |> handle_result(flight, result) |> schedule()}
    end
  end

  # ── Results ───────────────────────────────────────────────────────────

  defp handle_result(state, %{phase: :deliver, key: key}, result) do
    case classify(result) do
      {:delivered, checkpoint_id, assessment} ->
        settle(state, key, delivered_outcome(checkpoint_id, assessment))

      {:retry, reason} ->
        state |> unsettled(key) |> retry(key, reason)

      {tag, _detail} = verdict when tag in [:final, :park] ->
        # Not the last word: the check-in may have been accepted on an
        # earlier attempt and refused on this replay.
        start(state, key, :lookup, verdict)
    end
  end

  defp handle_result(state, %{phase: :lookup, key: key, verdict: verdict}, result) do
    case result do
      {:found, checkpoint_id, assessment} when is_binary(checkpoint_id) and checkpoint_id != "" ->
        settle(state, key, delivered_outcome(checkpoint_id, assessment))

      :not_found ->
        if may_still_be_accepted?(state, key),
          do: retry(state, key, "not_found_too_early"),
          else: settle(state, key, refusal_outcome(verdict))

      :conflict ->
        settle(state, key, {:refused, "CHECKPOINT_KEY_CONFLICT"})

      {:error, {:lookup_http_status, status}} when status in [400, 413] ->
        # The server refuses this request itself, and the lookup repeats it.
        # Trying again would hold up the queue for the same answer. The
        # item is kept, since an earlier acceptance is not ruled out.
        {_tag, reason} = verdict
        settle(state, key, {:parked, reason})

      {:error, {:lookup_refused_first, reason}} when verdict == {:park, reason} ->
        refusals = Map.get(state.refusals, key, 0) + 1

        # Parked, not refused: an earlier acceptance is not ruled out.
        if refusals >= state.max_refusals,
          do: settle(state, key, {:parked, reason}),
          else: retry(%{state | refusals: Map.put(state.refusals, key, refusals)}, key, reason)

      other ->
        # The lookup could not be made, so nothing is known. Try the
        # delivery again later; do not record a refusal on a guess.
        retry(state, key, "lookup_unavailable:" <> inspect(other))
    end
  end

  # The classifier has a clause for every shape it knows of and a default
  # for the rest. Should it still raise on a reply, that one item is
  # parked; the schedule for every other key is not lost with it.
  defp classify(result) do
    Classifier.classify(result)
  rescue
    error ->
      Logger.error("checkin intake forwarder: classifier raised #{inspect(error.__struct__)}")
      {:park, "classifier_error"}
  end

  defp delivered_outcome(checkpoint_id, :completed), do: {:delivered, checkpoint_id}
  defp delivered_outcome(checkpoint_id, _unknown), do: {:accepted_unassessed, checkpoint_id}

  defp refusal_outcome({:final, code}), do: {:refused, code}
  defp refusal_outcome({:park, reason}), do: {:parked, reason}

  # The head item's last attempt did not say what became of it, so the
  # server may yet accept it. That is no answer at all, and also every
  # answer that is retried: a timeout the server reports ends its wait, not
  # the write behind it. Some of those do rule a write out; counting them
  # too only makes a later refusal wait.
  defp unsettled(state, key),
    do: %{state | open_until: Map.put(state.open_until, key, now_ms() + state.unanswered_ms)}

  defp may_still_be_accepted?(state, key) do
    case Map.fetch(state.open_until, key) do
      {:ok, open_until} -> now_ms() < open_until
      :error -> false
    end
  end

  defp now_ms, do: System.monotonic_time(:millisecond)

  defp retry(state, key, reason) do
    attempts = Map.get(state.attempts, key, 0) + 1

    if attempts >= state.max_attempts do
      settle(state, key, {:parked, "retries_exhausted:" <> reason})
    else
      Process.send_after(self(), {:retry, key}, backoff_ms(state, attempts))

      %{
        state
        | attempts: Map.put(state.attempts, key, attempts),
          busy: MapSet.delete(state.busy, key),
          waiting: MapSet.put(state.waiting, key)
      }
    end
  end

  # Capped doubling with jitter, so that keys that failed together do not
  # all come back together.
  defp backoff_ms(state, attempts) do
    ceiling =
      min(state.max_backoff_ms, state.base_backoff_ms * Integer.pow(2, min(attempts - 1, 20)))

    half = div(ceiling, 2)
    half + :rand.uniform(max(ceiling - half, 1))
  end

  # Records the outcome of the key's head item. The item leaves the queue
  # only once the journal has stored the settlement; if it cannot, the
  # item stays at the head with its outcome, and storing that outcome is
  # tried again later. The check-in itself is not sent again.
  defp settle(state, key, {tag, detail}) do
    item = head(state, key)
    outcome = {tag, bound(detail)}

    case store_settlement(state, item, outcome) do
      # `:unknown_id` for an item this process got from the journal means
      # that an earlier call timed out, was stored after all, and has been
      # compacted away since. Only settled items leave the journal.
      # `:superseded` means the same, and that the id has arrived again:
      # that arrival has its own place in the queue.
      result
      when result in [
             :ok,
             {:error, :already_settled},
             {:error, :already_parked},
             {:error, :unknown_id},
             {:error, :superseded}
           ] ->
        if state.observer, do: send(state.observer, {:checkin_intake_settled, item.id, outcome})
        {_, queue} = :queue.out(Map.fetch!(state.queues, key))

        state = %{
          state
          | known: MapSet.delete(state.known, item.ordinal),
            busy: MapSet.delete(state.busy, key),
            attempts: Map.delete(state.attempts, key),
            refusals: Map.delete(state.refusals, key),
            open_until: Map.delete(state.open_until, key),
            unsettled: Map.delete(state.unsettled, key),
            settled: Map.update(state.settled, tag, 1, &(&1 + 1))
        }

        if :queue.is_empty(queue) do
          %{state | queues: Map.delete(state.queues, key)}
        else
          make_ready(%{state | queues: Map.put(state.queues, key, queue)}, key)
        end

      {:error, reason} ->
        Logger.error("checkin intake forwarder: could not store a settlement: #{inspect(reason)}")
        Process.send_after(self(), {:retry, key}, state.max_backoff_ms)

        %{
          state
          | busy: MapSet.delete(state.busy, key),
            waiting: MapSet.put(state.waiting, key),
            unsettled: Map.put(state.unsettled, key, outcome)
        }
    end
  end

  # A journal that is busy past the call's limit is one more reason the
  # settlement was not stored, not a reason for this process to stop.
  defp store_settlement(state, item, outcome) do
    Journal.settle(
      state.journal,
      Map.take(item, [:id, :ordinal]),
      outcome,
      state.settle_timeout_ms
    )
  catch
    :exit, {:timeout, _call} -> {:error, :journal_timeout}
  end

  defp bound(detail) when byte_size(detail) <= @max_detail_bytes, do: detail

  defp bound(detail),
    do: detail |> binary_part(0, @max_detail_bytes) |> String.replace_invalid("")
end
