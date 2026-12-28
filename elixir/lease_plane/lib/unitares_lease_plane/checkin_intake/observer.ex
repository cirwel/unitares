defmodule UnitaresLeasePlane.CheckinIntake.Observer do
  @moduledoc """
  Records notices about check-ins that the Python server handles itself
  (stage 1 of `docs/proposals/active/checkin-intake-on-beam-v0.md` §5).

  Nothing here is delivered. The Python server sends one notice when a
  check-in arrives and one with its outcome; both go into a journal of
  their own, in a directory the delivering intake never opens.

  A notice carries no report text, no session id and no agent id. It
  carries the report's size, and the arrival is stored with that many
  empty bytes, so the journal grows as it would if it held the reports.

  ## What the counts mean

  None of them shows a notice that no one sent or that was lost with the
  process holding it. Compare `results.accepted` with the checkpoints the
  ledger recorded over the same time before concluding anything.

  * `arrival`, `outcome`: check-ins that reached the server through a tool
    call, before identity was resolved, and their ends. The server's own
    heartbeats are not among them.
  * `accepted_unassessed`: the ledger has the check-in and its assessment
    did not complete, so its caller may have been told of an error.
    `codes_after_acceptance` says which. This is the case the intake is for.
  * `results.lookup`: calls that asked for an earlier check-in's receipt.
    They are in `arrival` and the sizes, since only the handler can tell.
  * `results.refused` includes failures of the server. Read `codes`.
  * `missing`: jumps in a sender's numbers since this run first heard it.
    `unacknowledged` is what those senders gave up on in the same time, and
    `unacknowledged_before_run` what they had given up on earlier. These
    overlap: a notice stored too slowly is unacknowledged and not missing.
  * `unfinished`: no outcome notice within `:unfinished_after_ms`. The
    server died or the notice was lost; it does not mean a check-in hung.
  * `overlapping`: accepted check-ins that arrived before an earlier one of
    the same identity had ended. Only these can be numbered against their
    arrival, `overlapping_inverted`, and Python's lock decides that order,
    so it says what stage 2 would change and is not a fault. The last
    #{32} of each identity are compared.
  * `arrival_append_ms`: time in this process to store an arrival, one at a
    time. It leaves out the request and any wait for this process.
  * `reply_ms`, `reply_ms_not_accepted`: time to the tool's answer.
    `before_handler_ms`: the part before the check-in's handler, where
    identity is resolved.
  * `arrival_bytes`, `busiest_minute`, `busiest_hour`: what a journal that
    holds reports through an outage would have to take. The bytes in this
    journal say nothing about that, since outcomes clear it.

  Counts cover one run of this process. They are written to a file of
  that run, `observe-summary-<start>.json`, on a timer and at a normal
  stop; a killed process loses what it counted since the last write.
  """

  use GenServer

  require Logger

  alias UnitaresLeasePlane.CheckinIntake.{Compactor, Journal}

  @default_unfinished_after_ms 600_000
  @default_tick_ms 30_000
  @default_max_bytes_per_arrival 262_144

  @recent_per_identity 32
  @max_identities 2_000
  @max_senders 50
  # Each is one synced write, and notices wait behind them.
  @max_expired_per_tick 100

  @bounds_ms [1, 2, 5, 10, 20, 50, 100, 250, 500, 1_000, 5_000, 30_000, 65_000]
  @results ~w(accepted replayed unconfirmed refused raised cancelled lookup)

  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :name)
    GenServer.start_link(__MODULE__, opts, if(name, do: [name: name], else: []))
  end

  @doc """
  Records one notice, given as the decoded request body. Returns after the
  journal has synced it.
  """
  @spec notice(GenServer.server(), map(), timeout()) :: :ok | {:error, term()}
  def notice(observer, params, timeout \\ 15_000) do
    with {:ok, notice} <- parse(params), do: GenServer.call(observer, {:notice, notice}, timeout)
  end

  @doc "The counts of this run."
  @spec summary(GenServer.server(), timeout()) :: map()
  def summary(observer, timeout \\ 5_000), do: GenServer.call(observer, :summary, timeout)

  # ── Reading a notice ──────────────────────────────────────────────────

  defp parse(%{"kind" => "arrival"} = p) do
    with {:ok, base} <- parse_base(p),
         {:ok, bytes} <- count(p, "bytes") do
      {:ok, Map.merge(base, %{kind: :arrival, bytes: bytes})}
    end
  end

  defp parse(%{"kind" => "outcome", "result" => result} = p) when result in @results do
    with {:ok, base} <- parse_base(p),
         {:ok, elapsed} <- count(p, "elapsed_ms"),
         {:ok, before} <- count(p, "before_handler_ms"),
         {:ok, accepted} <- parse_accepted(p, result) do
      {:ok,
       base
       |> Map.merge(%{kind: :outcome, result: result, accepted: accepted, code: short(p["code"])})
       |> Map.merge(%{elapsed_ms: elapsed, before_handler_ms: before})}
    end
  end

  defp parse(_params), do: invalid("kind must be arrival, or outcome with a known result")

  defp parse_base(p) do
    with {:ok, id} <- text(p, "id"),
         {:ok, sender} <- text(p, "sender"),
         {:ok, n} <- count(p, "n"),
         {:ok, unacknowledged} <- count(p, "unacknowledged") do
      {:ok, %{id: id, sender: sender, n: n, unacknowledged: unacknowledged}}
    end
  end

  defp parse_accepted(p, result) when result in ~w(accepted replayed) do
    with {:ok, checkpoint} <- text(p, "checkpoint_id"),
         {:ok, identity} <- count(p, "identity"),
         {:ok, seq} <- count(p, "seq") do
      {:ok,
       %{checkpoint: checkpoint, identity: identity, seq: seq, assessed: p["assessed"] == true}}
    end
  end

  defp parse_accepted(_p, _result), do: {:ok, nil}

  defp text(p, field) do
    case p[field] do
      v when is_binary(v) and v != "" and byte_size(v) <= 64 -> {:ok, v}
      _ -> invalid("#{field} must be a string of 1 to 64 bytes")
    end
  end

  defp count(p, field) do
    case p[field] do
      v when is_integer(v) and v >= 0 and v < 9_223_372_036_854_775_808 -> {:ok, v}
      _ -> invalid("#{field} must be a non-negative integer")
    end
  end

  defp short(code) when is_binary(code) do
    if code =~ ~r/\A[A-Za-z0-9_]{1,64}\z/, do: code, else: "other"
  end

  defp short(_code), do: nil

  defp invalid(detail), do: {:error, {:invalid, detail}}

  # ── GenServer ─────────────────────────────────────────────────────────

  @impl true
  def init(opts) do
    Process.flag(:trap_exit, true)
    journal = Keyword.fetch!(opts, :journal)
    started_at = DateTime.utc_now()

    state = %{
      journal: journal,
      unfinished_after_ms: Keyword.get(opts, :unfinished_after_ms, @default_unfinished_after_ms),
      tick_ms: Keyword.get(opts, :tick_ms, @default_tick_ms),
      max_bytes: Keyword.get(opts, :max_bytes_per_arrival, @default_max_bytes_per_arrival),
      path:
        Path.join(
          Keyword.fetch!(opts, :dir),
          "observe-summary-#{DateTime.to_unix(started_at, :microsecond)}.json"
        ),
      started_at: started_at,
      # Notices taken so far. Places arrivals and outcomes in one order.
      position: 0,
      # id => %{ordinal:, at:, position:}, arrivals with no outcome yet
      open: %{},
      # sender => %{last:, first_unacknowledged:, unacknowledged:, at:}
      senders: %{},
      # {in this run, before it}, of senders no longer followed.
      forgotten: {0, 0},
      # identity => %{recent: [%{ordinal:, seq:, ended:}], at:}
      identities: %{},
      counts: %{},
      results: %{},
      codes: %{},
      codes_after_acceptance: %{},
      append_ms: %{},
      reply_ms: %{},
      reply_ms_not_accepted: %{},
      before_handler_ms: %{},
      bytes: 0,
      largest_bytes: 0,
      minute: new_window(),
      hour: new_window()
    }

    # Arrivals a previous run left without an outcome.
    open =
      Map.new(
        Journal.pending(journal),
        &{&1.id, %{ordinal: &1.ordinal, at: &1.received_at, position: 0}}
      )

    Process.send_after(self(), :tick, state.tick_ms)
    {:ok, %{state | open: open}}
  end

  @impl true
  def handle_call({:notice, notice}, _from, state) do
    state = %{state | position: state.position + 1} |> follow(notice) |> bump(notice.kind)
    {reply, state} = record(notice, state)
    {:reply, reply, if(reply == :ok, do: state, else: bump(state, :not_stored))}
  end

  def handle_call(:summary, _from, state), do: {:reply, render(state), state}

  @impl true
  def handle_info(:tick, state) do
    state = expire(state)
    write_summary(state)
    Process.send_after(self(), :tick, state.tick_ms)
    {:noreply, state}
  end

  def handle_info(_other, state), do: {:noreply, state}

  @impl true
  def terminate(_reason, state), do: write_summary(state)

  # ── Recording ─────────────────────────────────────────────────────────

  defp record(%{kind: :arrival} = notice, state) do
    now = System.os_time(:second)

    state = %{
      state
      | bytes: state.bytes + notice.bytes,
        largest_bytes: max(state.largest_bytes, notice.bytes),
        minute: into_window(state.minute, div(now, 60), notice.bytes),
        hour: into_window(state.hour, div(now, 3600), notice.bytes)
    }

    # The delivering intake would refuse a report this large.
    state = if notice.bytes > state.max_bytes, do: bump(state, :over_size_limit), else: state

    attrs = %{
      id: notice.id,
      key: notice.id,
      # Who sent it is not known until the Python server has resolved it.
      queue_key: "unresolved",
      digest: notice.id,
      payload: %{"padding" => :binary.copy(<<0>>, min(notice.bytes, state.max_bytes))}
    }

    started = System.monotonic_time(:microsecond)

    case append(state.journal, attrs) do
      {:ok, ordinal} ->
        took = (System.monotonic_time(:microsecond) - started) / 1_000
        arrived = %{ordinal: ordinal, at: DateTime.utc_now(), position: state.position}

        {:ok,
         %{
           state
           | open: Map.put(state.open, notice.id, arrived),
             append_ms: observe_ms(state.append_ms, took)
         }}

      {:ok, _known, _ordinal} ->
        {:ok, bump(state, :arrival_repeated)}

      {:error, :full} ->
        {{:error, :full}, bump(state, :journal_full)}

      {:error, reason} ->
        {{:error, tag(reason)}, bump(state, :journal_error)}
    end
  end

  defp record(%{kind: :outcome} = notice, state) do
    state =
      %{
        state
        | results: add(state.results, notice.result),
          before_handler_ms: observe_ms(state.before_handler_ms, notice.before_handler_ms)
      }
      |> count_end(notice)

    case Map.pop(state.open, notice.id) do
      {nil, _open} ->
        {:ok, bump(state, :outcome_without_arrival)}

      {%{ordinal: ordinal} = arrived, open} ->
        case settle(state.journal, notice.id, ordinal, outcome(notice)) do
          :ok -> {:ok, compare_order(%{state | open: open}, notice, arrived)}
          {:error, reason} -> {{:error, tag(reason)}, bump(state, :journal_error)}
        end
    end
  end

  defp count_end(state, %{result: "lookup"}), do: state

  defp count_end(state, %{accepted: nil} = notice) do
    %{
      state
      | codes: add(state.codes, notice.code || notice.result),
        reply_ms_not_accepted: observe_ms(state.reply_ms_not_accepted, notice.elapsed_ms)
    }
  end

  defp count_end(state, notice) do
    state = %{state | reply_ms: observe_ms(state.reply_ms, notice.elapsed_ms)}

    state =
      if notice.result == "accepted" and not notice.accepted.assessed,
        do: bump(state, :accepted_unassessed),
        else: state

    if notice.code,
      do: %{state | codes_after_acceptance: add(state.codes_after_acceptance, notice.code)},
      else: state
  end

  defp outcome(%{accepted: nil} = notice), do: {:refused, notice.code || notice.result}

  defp outcome(%{accepted: a}) do
    kind = if a.assessed, do: :delivered, else: :accepted_unassessed
    {kind, "#{a.checkpoint} identity=#{a.identity} seq=#{a.seq}"}
  end

  # Full may mean full of history, as in `CheckinIntake.submit/1`.
  defp append(journal, attrs, retry? \\ true) do
    with {:error, :full} <- Journal.append(journal, attrs),
         true <- retry?,
         :ok <- make_room(journal) do
      append(journal, attrs, false)
    else
      false -> {:error, :full}
      other -> other
    end
  end

  # With no history there is nothing to free, and the second try is still
  # made: the compactor may have freed it since.
  defp make_room(journal) do
    if Compactor.history?(Journal.stats(journal, 60_000)),
      do: Journal.compact(journal),
      else: :ok
  end

  defp settle(journal, id, ordinal, outcome),
    do: Journal.settle(journal, %{id: id, ordinal: ordinal}, outcome)

  defp tag(reason) when is_atom(reason), do: reason
  defp tag(_reason), do: :unavailable

  # ── Counting ──────────────────────────────────────────────────────────

  defp follow(state, %{sender: sender, n: n, unacknowledged: given_up}) do
    now = System.monotonic_time()

    case state.senders[sender] do
      nil ->
        seen = %{last: n, first_unacknowledged: given_up, unacknowledged: given_up, at: now}
        put_in(state.senders[sender], seen) |> forget_senders()

      %{last: last} = seen when n > last ->
        seen = %{seen | last: n, unacknowledged: max(given_up, seen.unacknowledged), at: now}
        bump(put_in(state.senders[sender], seen), :missing, n - last - 1)

      _not_after ->
        bump(state, :out_of_order)
    end
  end

  # A sender is one run of the Python server, so old ones are finished.
  defp forget_senders(%{senders: senders} = state) when map_size(senders) <= @max_senders,
    do: state

  defp forget_senders(state) do
    {sender, seen} = Enum.min_by(state.senders, fn {_, s} -> s.at end)

    %{
      state
      | senders: Map.delete(state.senders, sender),
        forgotten: add_given_up(seen, state.forgotten)
    }
  end

  defp add_given_up(seen, {in_run, before}),
    do:
      {in_run + seen.unacknowledged - seen.first_unacknowledged,
       before + seen.first_unacknowledged}

  # A replay repeats an old checkpoint, so its number says nothing here.
  defp compare_order(state, %{result: "accepted", accepted: a}, arrived) do
    recent = get_in(state.identities, [a.identity, :recent]) || []

    # Outcomes come one at a time, so an earlier entry ended before this
    # one, and overlaps it if this one had arrived by then.
    overlapping = Enum.filter(recent, &(arrived.position < &1.ended))
    inverted? = Enum.any?(overlapping, &(&1.ordinal < arrived.ordinal != &1.seq < a.seq))

    state = if overlapping == [], do: state, else: bump(state, :overlapping)
    state = if inverted?, do: bump(state, :overlapping_inverted), else: state

    entry = %{ordinal: arrived.ordinal, seq: a.seq, ended: state.position}
    recent = Enum.take([entry | recent], @recent_per_identity)

    put_in(state.identities[a.identity], %{recent: recent, at: System.monotonic_time()})
    |> forget_identities()
  end

  defp compare_order(state, _notice, _arrived), do: state

  defp forget_identities(%{identities: known} = state) when map_size(known) <= @max_identities,
    do: state

  defp forget_identities(state) do
    kept =
      state.identities
      |> Enum.sort_by(fn {_, i} -> i.at end, :desc)
      |> Enum.take(div(@max_identities, 2))
      |> Map.new()

    %{state | identities: kept}
  end

  # An arrival whose outcome was lost, or whose server died, would hold its
  # room in the journal for good.
  defp expire(state) do
    now = DateTime.utc_now()

    state.open
    |> Enum.filter(fn {_, o} ->
      DateTime.diff(now, o.at, :millisecond) >= state.unfinished_after_ms
    end)
    |> Enum.take(@max_expired_per_tick)
    |> Enum.reduce(state, fn {id, %{ordinal: ordinal}}, state ->
      case settle(state.journal, id, ordinal, {:refused, "no_outcome"}) do
        :ok -> bump(%{state | open: Map.delete(state.open, id)}, :unfinished)
        {:error, _reason} -> bump(state, :journal_error)
      end
    end)
  end

  defp new_window, do: %{at: nil, arrivals: 0, bytes: 0, best_arrivals: 0, best_bytes: 0}

  # The most of each in one clock minute or hour; they need not be the same one.
  defp into_window(window, at, bytes) do
    window = if window.at == at, do: window, else: %{window | at: at, arrivals: 0, bytes: 0}
    window = %{window | arrivals: window.arrivals + 1, bytes: window.bytes + bytes}

    %{
      window
      | best_arrivals: max(window.best_arrivals, window.arrivals),
        best_bytes: max(window.best_bytes, window.bytes)
    }
  end

  defp bump(state, name, by \\ 1), do: %{state | counts: add(state.counts, name, by)}
  defp add(map, key, by \\ 1), do: Map.update(map, key, by, &(&1 + by))

  defp observe_ms(histogram, ms) do
    bound = Enum.find(@bounds_ms, :more, &(ms <= &1))
    add(histogram, bound)
  end

  # ── Reporting ─────────────────────────────────────────────────────────

  @count_names ~w(
    arrival outcome not_stored missing out_of_order arrival_repeated
    outcome_without_arrival unfinished over_size_limit journal_full
    journal_error accepted_unassessed overlapping overlapping_inverted
  )a

  defp render(state) do
    {in_run, before} =
      Enum.reduce(state.senders, state.forgotten, fn {_, seen}, sum -> add_given_up(seen, sum) end)

    %{
      started_at: DateTime.to_iso8601(state.started_at),
      counts: Map.new(@count_names, &{&1, Map.get(state.counts, &1, 0)}),
      unacknowledged: in_run,
      unacknowledged_before_run: before,
      senders: map_size(state.senders),
      open: map_size(state.open),
      results: state.results,
      codes: state.codes,
      codes_after_acceptance: state.codes_after_acceptance,
      arrival_bytes: state.bytes,
      largest_bytes: state.largest_bytes,
      busiest_minute: render_window(state.minute),
      busiest_hour: render_window(state.hour),
      arrival_append_ms: render_ms(state.append_ms),
      reply_ms: render_ms(state.reply_ms),
      reply_ms_not_accepted: render_ms(state.reply_ms_not_accepted),
      before_handler_ms: render_ms(state.before_handler_ms)
    }
  end

  defp render_window(window), do: %{arrivals: window.best_arrivals, bytes: window.best_bytes}

  defp render_ms(histogram) do
    Map.new(histogram, fn
      {:more, n} -> {"more", n}
      {bound, n} -> {"le_#{bound}", n}
    end)
  end

  defp write_summary(state) do
    body = state |> render() |> Map.put(:written_at, DateTime.to_iso8601(DateTime.utc_now()))
    temp = state.path <> ".tmp"

    with :ok <- File.write(temp, Jason.encode!(body)),
         :ok <- File.chmod(temp, 0o600),
         :ok <- File.rename(temp, state.path) do
      :ok
    else
      {:error, reason} ->
        Logger.warning("checkin intake: observation summary not written: #{inspect(reason)}")
        :ok
    end
  end
end
