defmodule UnitaresLeasePlane.CheckinIntakeJournalDrill do
  @moduledoc """
  Workload for the journal's node-halt test. It lives in a compiled
  module, not the test file, so a separate Erlang node can load it.
  """

  alias UnitaresLeasePlane.CheckinIntake.Journal

  def item(n) do
    %{
      id: "id-#{n}",
      key: "key-#{n}",
      queue_key: "agent-#{rem(n, 3)}",
      digest: "digest-#{n}",
      payload: %{"n" => n, "text" => String.duplicate("x", 200)}
    }
  end

  @doc """
  Appends `count` items, settles `settle_id`, and returns the ordinals
  that were acknowledged. The journal is left open on purpose.
  """
  def append_and_leave_open(dir, count, settle_id) do
    {:ok, journal} = GenServer.start(Journal, dir: dir)
    results = for n <- 1..count, do: Journal.append(journal, item(n))
    :ok = Journal.settle(journal, settle_id, {:refused, "CHECKPOINT_KEY_CONFLICT"})
    for {:ok, ordinal} <- results, do: ordinal
  end
end
