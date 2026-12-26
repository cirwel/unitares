defmodule UnitaresLeasePlane.CheckinIntake.Compactor do
  @moduledoc """
  Keeps the intake's journal from filling up with settled history.

  The journal counts every record in its file against its size limit,
  settled ones too, and only `Journal.compact/1` takes them out. This
  process asks for the journal's counts on a timer and compacts when the
  file is past a share of its limit and holds history: items settled, or
  earlier arrivals of items sent again.

  Compaction forgets settled ids. A caller that sends a settled report
  again with its own key is then stored and delivered again, and the
  Python server answers that delivery as a replay of the checkpoint it
  already has.

  A fenced journal refuses to compact; that is left as it is.
  """

  use GenServer

  require Logger

  alias UnitaresLeasePlane.CheckinIntake.Journal

  @default_interval_ms 60_000
  # Share of the limit, in percent, past which settled records are removed.
  @default_threshold_percent 25

  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :name)
    GenServer.start_link(__MODULE__, opts, if(name, do: [name: name], else: []))
  end

  @doc """
  Whether `stats` call for compaction at `threshold_percent`.
  """
  def due?(
        %{integrity: :ok, bytes: bytes, max_bytes: max} = stats,
        threshold_percent
      ),
      do: history?(stats) and bytes * 100 >= max * threshold_percent

  def due?(_stats, _threshold_percent), do: false

  @doc "Whether compaction would drop anything."
  def history?(%{settled_held: settled, replaced_held: replaced}), do: settled + replaced > 0

  @impl true
  def init(opts) do
    state = %{
      journal: Keyword.fetch!(opts, :journal),
      interval_ms: Keyword.get(opts, :interval_ms, @default_interval_ms),
      threshold_percent: Keyword.get(opts, :threshold_percent, @default_threshold_percent)
    }

    schedule(state)
    {:ok, state}
  end

  @impl true
  def handle_info(:check, state) do
    check(state)
    schedule(state)
    {:noreply, state}
  end

  def handle_info(_other, state), do: {:noreply, state}

  defp schedule(state), do: Process.send_after(self(), :check, state.interval_ms)

  # The journal may be restarting or busy. Either way the next tick asks
  # again; this process has nothing of its own to lose.
  defp check(state) do
    if due?(Journal.stats(state.journal), state.threshold_percent) do
      case Journal.compact(state.journal) do
        :ok ->
          :ok

        {:error, reason} ->
          Logger.warning("checkin intake: compaction refused: #{inspect(reason)}")
      end
    end
  catch
    :exit, _reason -> :ok
  end
end
