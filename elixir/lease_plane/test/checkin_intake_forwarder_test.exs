defmodule UnitaresLeasePlane.CheckinIntake.ForwarderTest do
  use ExUnit.Case, async: true

  alias UnitaresLeasePlane.CheckinIntake.{Forwarder, Journal}

  setup do
    dir =
      Path.join(
        System.tmp_dir!(),
        "checkin-intake-forwarder-#{System.unique_integer([:positive])}-#{System.os_time(:nanosecond)}"
      )

    {:ok, journal} = GenServer.start(Journal, dir: dir)

    # Stop the journal before its files are removed. A forwarder stops
    # with its journal, and takes its delivery attempts with it.
    on_exit(fn ->
      stop_and_wait(journal)
      File.rm_rf!(dir)
    end)

    %{dir: dir, journal: journal}
  end

  defp stop_and_wait(pid) do
    ref = Process.monitor(pid)
    Process.exit(pid, :kill)

    receive do
      {:DOWN, ^ref, :process, ^pid, _} -> :ok
    after
      5_000 -> :ok
    end
  end

  defp item(n, key \\ "agent-a") do
    %{
      id: "id-#{n}",
      key: "key-#{n}",
      queue_key: key,
      digest: "digest-#{n}",
      payload: %{"n" => n}
    }
  end

  defp accepted(id, assessment \\ "completed") do
    {:ok, 200,
     %{
       "success" => true,
       "result" => %{
         "success" => true,
         "checkpoint" => %{
           "status" => "accepted",
           "checkpoint_id" => "cp-" <> id,
           "idempotent_replay" => false,
           "assessment" => %{"status" => assessment}
         }
       }
     }}
  end

  defp coded(code) do
    {:ok, 200, %{"success" => true, "result" => %{"success" => false, "error_code" => code}}}
  end

  # A scripted Python server. `script` maps an item id to the list of
  # answers its successive delivery attempts get; the last one repeats.
  # Every call is reported to the test process.
  defp scripted(script, lookups \\ %{}) do
    test = self()
    {:ok, agent} = Agent.start_link(fn -> %{} end)

    deliver = fn item ->
      n =
        Agent.get_and_update(agent, fn seen ->
          {Map.get(seen, item.id, 0), Map.update(seen, item.id, 1, &(&1 + 1))}
        end)

      send(test, {:deliver, item.id, n})
      answers = Map.get(script, item.id, [accepted(item.id)])

      case Enum.at(answers, n, List.last(answers)) do
        fun when is_function(fun, 0) -> fun.()
        answer -> answer
      end
    end

    lookup = fn item ->
      send(test, {:lookup, item.id})
      Map.get(lookups, item.id, :not_found)
    end

    {deliver, lookup}
  end

  defp start_forwarder(journal, {deliver, lookup}, opts \\ []) do
    {:ok, pid} =
      GenServer.start(
        Forwarder,
        [
          journal: journal,
          deliver: deliver,
          lookup: lookup,
          observer: self(),
          base_backoff_ms: 1,
          max_backoff_ms: 5
        ] ++ opts
      )

    pid
  end

  defp settled(id) do
    assert_receive {:checkin_intake_settled, ^id, outcome}, 5_000
    outcome
  end

  test "delivers an item stored after it started, and settles it in the journal", %{journal: j} do
    f = start_forwarder(j, scripted(%{}))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert Journal.pending(j) == []
    assert %{settled: %{delivered: 1}, queued: 0, in_flight: 0} = Forwarder.stats(f)
  end

  test "picks up what the journal already held when it starts", %{journal: j} do
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    start_forwarder(j, scripted(%{}))
    for n <- 1..3, do: assert(settled("id-#{n}") == {:delivered, "cp-id-#{n}"})
    assert Journal.pending(j) == []
  end

  test "one key's items are delivered one at a time, in arrival order", %{journal: j} do
    test = self()

    # Each delivery waits to be released, so an out-of-order or
    # overlapping start would be seen.
    slow = fn item ->
      send(test, {:started, item.id, self()})

      receive do
        :go -> accepted(item.id)
      end
    end

    start_forwarder(j, {slow, fn _ -> :not_found end}, max_concurrency: 8)
    for n <- 1..4, do: {:ok, _} = Journal.append(j, item(n))

    for n <- 1..4 do
      id = "id-#{n}"
      assert_receive {:started, ^id, pid}, 5_000
      refute_receive {:started, _, _}, 50
      send(pid, :go)
      assert settled(id) == {:delivered, "cp-" <> id}
    end
  end

  test "keys do not wait for each other", %{journal: j} do
    test = self()

    deliver = fn item ->
      send(test, {:started, item.id, self()})

      receive do
        :go -> accepted(item.id)
      end
    end

    start_forwarder(j, {deliver, fn _ -> :not_found end}, max_concurrency: 8)
    {:ok, _} = Journal.append(j, item(1, "agent-a"))
    {:ok, _} = Journal.append(j, item(2, "agent-b"))
    assert_receive {:started, "id-1", a}, 5_000
    assert_receive {:started, "id-2", b}, 5_000

    # The later key finishes first.
    send(b, :go)
    assert settled("id-2") == {:delivered, "cp-id-2"}
    send(a, :go)
    assert settled("id-1") == {:delivered, "cp-id-1"}
  end

  test "no more than the cap run at once", %{journal: j} do
    test = self()

    deliver = fn item ->
      send(test, {:started, item.id, self()})

      receive do
        :go -> accepted(item.id)
      end
    end

    start_forwarder(j, {deliver, fn _ -> :not_found end}, max_concurrency: 2)
    for n <- 1..5, do: {:ok, _} = Journal.append(j, item(n, "agent-#{n}"))

    assert_receive {:started, _, p1}, 5_000
    assert_receive {:started, _, p2}, 5_000
    refute_receive {:started, _, _}, 100

    send(p1, :go)
    assert_receive {:started, _, p3}, 5_000
    refute_receive {:started, _, _}, 100
    for p <- [p2, p3], do: send(p, :go)
    assert_receive {:started, _, p4}, 5_000
    assert_receive {:started, _, p5}, 5_000
    for p <- [p4, p5], do: send(p, :go)
    for n <- 1..5, do: assert({:delivered, _} = settled("id-#{n}"))
  end

  test "a dependency failure is retried with the same item until it is accepted", %{journal: j} do
    script = %{
      "id-1" => [
        coded("LOCK_TIMEOUT"),
        {:error, :econnrefused},
        coded("TIMEOUT"),
        accepted("id-1")
      ]
    }

    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:delivered, "cp-id-1"}
    for n <- 0..3, do: assert_received({:deliver, "id-1", ^n})
    refute_received {:lookup, _}
  end

  test "a later item waits behind one that is being retried", %{journal: j} do
    script = %{
      "id-1" => [coded("REGISTRY_UNAVAILABLE"), coded("REGISTRY_UNAVAILABLE"), accepted("id-1")]
    }

    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    {:ok, _} = Journal.append(j, item(2))
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert settled("id-2") == {:delivered, "cp-id-2"}

    # id-2 was not attempted until id-1 had been delivered three times.
    order =
      for _ <- 1..4 do
        assert_received {:deliver, id, n}
        {id, n}
      end

    assert order == [{"id-1", 0}, {"id-1", 1}, {"id-1", 2}, {"id-2", 0}]
  end

  test "an accepted check-in whose assessment did not finish is settled as unassessed", %{
    journal: j
  } do
    script = %{"id-1" => [accepted("id-1", "failed")]}
    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:accepted_unassessed, "cp-id-1"}
  end

  test "a final answer is recorded as a refusal only after the receipt lookup finds nothing",
       %{journal: j} do
    script = %{"id-1" => [coded("CHECKPOINT_KEY_CONFLICT")]}
    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:refused, "CHECKPOINT_KEY_CONFLICT"}
    assert_received {:lookup, "id-1"}
  end

  test "a refusal on replay is recorded as delivered when the receipt exists", %{journal: j} do
    # Accepted on an earlier attempt whose reply was lost; the agent was
    # then paused, so the replay is refused.
    script = %{"id-1" => [coded("AGENT_PAUSED")]}
    lookups = %{"id-1" => {:found, "cp-original", :unknown}}
    start_forwarder(j, scripted(script, lookups))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:accepted_unassessed, "cp-original"}
  end

  test "an answer nobody recognises is parked, and the next item proceeds", %{journal: j} do
    script = %{"id-1" => [{:ok, 200, %{"result" => %{"something" => "new"}, "success" => true}}]}
    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    {:ok, _} = Journal.append(j, item(2))
    assert settled("id-1") == {:parked, "unrecognised_result"}
    assert settled("id-2") == {:delivered, "cp-id-2"}
  end

  test "a parked item keeps its payload and is delivered again when released", %{journal: j} do
    {:ok, calls} = Agent.start_link(fn -> 0 end)

    deliver = fn item ->
      n = Agent.get_and_update(calls, &{&1, &1 + 1})
      if n == 0, do: coded("AGENT_PAUSED"), else: accepted(item.id)
    end

    start_forwarder(j, {deliver, fn _ -> :not_found end})
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:parked, "AGENT_PAUSED"}

    assert [%{item: %{id: "id-1", payload: %{"n" => 1}}, reason: "AGENT_PAUSED"}] =
             Journal.parked(j)

    :ok = Journal.compact(j)
    assert [%{item: %{id: "id-1", payload: %{"n" => 1}}}] = Journal.parked(j)

    :ok = Journal.release(j, "id-1")
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert Journal.parked(j) == []
    assert Journal.pending(j) == []
  end

  test "a second forwarder on the same journal does not start", %{journal: j} do
    f = start_forwarder(j, scripted(%{}))
    Process.flag(:trap_exit, true)

    assert {:error, :journal_already_has_a_forwarder} =
             GenServer.start(Forwarder,
               journal: j,
               deliver: fn _ -> flunk("a second forwarder delivered") end,
               lookup: fn _ -> :not_found end
             )

    # The first is unaffected.
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert Process.alive?(f)
  end

  test "a released item goes behind its key's queue, live and after a restart alike",
       %{journal: j} do
    test = self()

    # id-1 is parked on its first attempt; everything else waits to be let go.
    deliver = fn item ->
      send(test, {:started, item.id, self()})

      receive do
        {:answer, answer} -> answer
      end
    end

    f = start_forwarder(j, {deliver, fn _ -> :not_found end})
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    assert_receive {:started, "id-1", p}, 5_000
    send(p, {:answer, coded("AGENT_PAUSED")})
    assert settled("id-1") == {:parked, "AGENT_PAUSED"}
    assert_receive {:started, "id-2", p2}, 5_000

    # Released while id-2 is in flight and id-3 is queued.
    :ok = Journal.release(j, "id-1")
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-2", "id-3", "id-1"]

    # Stop the forwarder; a new one must work in that same order.
    :ok = GenServer.stop(f)
    _ = p2
    start_forwarder(j, {deliver, fn _ -> :not_found end})

    for id <- ["id-2", "id-3", "id-1"] do
      assert_receive {:started, ^id, pid}, 5_000
      refute_receive {:started, _, _}, 50
      send(pid, {:answer, accepted(id)})
      assert settled(id) == {:delivered, "cp-" <> id}
    end
  end

  test "when the lookup cannot be made the item is retried, not refused", %{journal: j} do
    {:ok, calls} = Agent.start_link(fn -> 0 end)
    test = self()

    deliver = fn item ->
      n = Agent.get_and_update(calls, &{&1, &1 + 1})
      send(test, {:deliver, item.id, n})
      if n < 2, do: coded("AGENT_PAUSED"), else: accepted(item.id)
    end

    lookup = fn _item -> {:error, :unavailable} end
    start_forwarder(j, {deliver, lookup})
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert_received {:deliver, "id-1", 2}
  end

  test "an item that keeps failing is parked after the attempt limit and its queue moves on",
       %{journal: j} do
    script = %{"id-1" => [coded("DATABASE_ERROR")]}
    start_forwarder(j, scripted(script), max_attempts: 4)
    {:ok, _} = Journal.append(j, item(1))
    {:ok, _} = Journal.append(j, item(2))
    assert settled("id-1") == {:parked, "retries_exhausted:DATABASE_ERROR"}
    assert settled("id-2") == {:delivered, "cp-id-2"}
    for n <- 0..3, do: assert_received({:deliver, "id-1", ^n})
    refute_received {:deliver, "id-1", 4}
  end

  test "a delivery call that never answers is given up and retried", %{journal: j} do
    {:ok, calls} = Agent.start_link(fn -> 0 end)
    test = self()

    deliver = fn item ->
      n = Agent.get_and_update(calls, &{&1, &1 + 1})
      send(test, {:attempt, n, self()})
      if n == 0, do: Process.sleep(:infinity), else: accepted(item.id)
    end

    start_forwarder(j, {deliver, fn _ -> :not_found end}, attempt_timeout_ms: 50)
    {:ok, _} = Journal.append(j, item(1))
    assert_receive {:attempt, 0, hung}, 5_000
    ref = Process.monitor(hung)
    assert settled("id-1") == {:delivered, "cp-id-1"}
    # The hung call was killed, not left running.
    assert_receive {:DOWN, ^ref, :process, ^hung, :killed}, 5_000
  end

  test "attempts die with the forwarder", %{journal: j} do
    test = self()

    hang = fn _item ->
      send(test, {:attempt, self()})
      Process.sleep(:infinity)
    end

    f = start_forwarder(j, {hang, fn _ -> :not_found end})
    {:ok, _} = Journal.append(j, item(1))
    assert_receive {:attempt, pid}, 5_000
    ref = Process.monitor(pid)
    Process.exit(f, :kill)
    assert_receive {:DOWN, ^ref, :process, ^pid, _}, 5_000
    # The journal outlives the forwarder and still holds the item.
    assert [%{id: "id-1"}] = Journal.pending(j)
  end

  test "attempts are stopped when the forwarder is stopped normally", %{journal: j} do
    test = self()

    hang = fn _item ->
      send(test, {:attempt, self()})
      Process.sleep(:infinity)
    end

    f = start_forwarder(j, {hang, fn _ -> :not_found end})
    {:ok, _} = Journal.append(j, item(1))
    assert_receive {:attempt, pid}, 5_000
    ref = Process.monitor(pid)
    :ok = GenServer.stop(f)
    assert_receive {:DOWN, ^ref, :process, ^pid, :killed}, 5_000
    assert [%{id: "id-1"}] = Journal.pending(j)
  end

  test "the forwarder stops when its journal does", %{journal: j} do
    f = start_forwarder(j, scripted(%{}))
    ref = Process.monitor(f)
    Process.exit(j, :kill)
    assert_receive {:DOWN, ^ref, :process, ^f, {:shutdown, {:journal_down, :killed}}}, 5_000
  end

  test "a crash report does not print queued payloads", %{journal: j} do
    f = start_forwarder(j, {fn _ -> Process.sleep(:infinity) end, fn _ -> :not_found end})
    {:ok, _} = Journal.append(j, Map.put(item(1), :payload, %{"secret" => "do-not-print-me"}))

    # An abnormal stop prints the state and the last message.
    log = ExUnit.CaptureLog.capture_log(fn -> :ok = GenServer.stop(f, :simulated_crash) end)
    assert log =~ "simulated_crash"
    refute log =~ "do-not-print-me"
  end

  @tag capture_log: true
  test "a delivery call that crashes or exits is a failed attempt, not a stuck queue", %{
    journal: j
  } do
    script = %{
      "id-1" => [fn -> raise "boom" end, fn -> exit(:gone) end, accepted("id-1")]
    }

    start_forwarder(j, scripted(script))
    {:ok, _} = Journal.append(j, item(1))
    assert settled("id-1") == {:delivered, "cp-id-1"}
  end

  test "an item is not delivered twice when the journal reports it twice", %{journal: j} do
    {:ok, _} = Journal.append(j, item(1))

    f =
      start_forwarder(j, scripted(%{"id-1" => [fn -> Process.sleep(50) && accepted("id-1") end]}))

    [held] = Journal.pending(j)
    send(f, {:checkin_intake_accepted, held})
    send(f, {:checkin_intake_accepted, held})
    assert settled("id-1") == {:delivered, "cp-id-1"}
    assert_received {:deliver, "id-1", 0}
    refute_received {:deliver, "id-1", 1}
  end

  test "nothing is lost when the forwarder is killed mid-delivery and started again", %{
    journal: j
  } do
    test = self()

    hang = fn item ->
      send(test, {:started, item.id})
      Process.sleep(:infinity)
    end

    {:ok, f} =
      GenServer.start(Forwarder,
        journal: j,
        deliver: hang,
        lookup: fn _ -> :not_found end,
        observer: self()
      )

    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    assert_receive {:started, "id-1"}, 5_000

    ref = Process.monitor(f)
    Process.exit(f, :kill)
    assert_receive {:DOWN, ^ref, :process, ^f, :killed}, 5_000
    assert length(Journal.pending(j)) == 3

    start_forwarder(j, scripted(%{}))
    for n <- 1..3, do: assert(settled("id-#{n}") == {:delivered, "cp-id-#{n}"})
    assert Journal.pending(j) == []
  end

  test "many keys with failures: every item ends settled exactly once, in order per key",
       %{journal: j} do
    keys = for k <- 1..6, do: "agent-#{k}"
    items = for n <- 1..60, do: item(n, Enum.at(keys, rem(n, 6)))

    # Every third item fails twice before it is accepted.
    script =
      for %{id: id} <- items,
          rem(String.to_integer(String.trim_leading(id, "id-")), 3) == 0,
          into: %{} do
        {id, [coded("LOCK_TIMEOUT"), {:error, :timeout}, accepted(id)]}
      end

    start_forwarder(j, scripted(script), max_concurrency: 3)
    for i <- items, do: {:ok, _} = Journal.append(j, i)

    order =
      for _ <- items do
        assert_receive {:checkin_intake_settled, id, {:delivered, _}}, 10_000
        id
      end

    assert Enum.sort(order) == Enum.sort(Enum.map(items, & &1.id))
    refute_receive {:checkin_intake_settled, _, _}, 100

    by_key = Map.new(items, &{&1.id, &1.queue_key})

    for key <- keys do
      mine =
        for id <- order, by_key[id] == key, do: String.to_integer(String.trim_leading(id, "id-"))

      assert mine == Enum.sort(mine)
    end

    assert Journal.pending(j) == []
  end

  describe "what a failed attempt or a crash may show" do
    import ExUnit.CaptureLog

    test "a call that raises is retried by its kind; nothing of the item is logged or stored", %{
      journal: journal
    } do
      test = self()
      {:ok, counter} = Agent.start_link(fn -> 0 end)

      deliver = fn item ->
        if Agent.get_and_update(counter, &{&1, &1 + 1}) == 0 do
          raise ArgumentError, "bearer s3cret-token payload #{inspect(item.payload)}"
        else
          send(test, :second_attempt)
          accepted(item.id)
        end
      end

      log =
        capture_log(fn ->
          {:ok, _} =
            Journal.append(journal, Map.put(item(1), :payload, %{"private" => "s3cret-payload"}))

          {:ok, forwarder} =
            Forwarder.start_link(
              journal: journal,
              deliver: deliver,
              lookup: fn _ -> :not_found end,
              observer: test,
              base_backoff_ms: 5,
              max_backoff_ms: 10
            )

          assert_receive :second_attempt, 2_000
          assert_receive {:checkin_intake_settled, "id-1", {:delivered, "cp-id-1"}}, 2_000
          GenServer.stop(forwarder)
        end)

      refute log =~ "s3cret"
    end

    test "a call that keeps raising is parked with a reason that names only the kind", %{
      journal: journal
    } do
      deliver = fn item -> raise "s3cret #{inspect(item.payload)}" end

      {:ok, _} =
        Journal.append(journal, Map.put(item(1), :payload, %{"private" => "s3cret-payload"}))

      log =
        capture_log(fn ->
          {:ok, forwarder} =
            Forwarder.start_link(
              journal: journal,
              deliver: deliver,
              lookup: fn _ -> :not_found end,
              observer: self(),
              base_backoff_ms: 1,
              max_backoff_ms: 2,
              max_attempts: 3
            )

          assert_receive {:checkin_intake_settled, "id-1", {:parked, reason}}, 2_000
          assert reason =~ "attempt_raised"
          assert reason =~ "RuntimeError"
          refute reason =~ "s3cret"
          GenServer.stop(forwarder)
        end)

      refute log =~ "s3cret"
    end

    test "format_status keeps only the kind of an exit reason" do
      stack = [{Forwarder, :enqueue, [%{}, %{payload: %{"private" => "s3cret-payload"}}], []}]

      for module <- [Forwarder, Journal] do
        shown =
          module.format_status(%{
            message: {:checkin_intake_accepted, %{payload: "s3cret-payload"}},
            reason:
              {%FunctionClauseError{module: Forwarder, function: :enqueue, arity: 2}, stack},
            log: [{:in, {:checkin_intake_accepted, %{payload: "s3cret-payload"}}}],
            state: :unrecognised
          })

        refute inspect(shown) =~ "s3cret"
        assert shown.reason == {FunctionClauseError, :redacted}
        assert module.format_status(%{reason: :shutdown}).reason == :shutdown

        assert module.format_status(%{reason: {:shutdown, {:journal_down, "s3cret"}}}).reason ==
                 {:shutdown, :redacted}

        assert module.format_status(%{reason: {"s3cret", 1}}).reason == :redacted
      end
    end
  end

  test "a lookup that finds a receipt without an id has found nothing", %{journal: journal} do
    {:ok, 1} = Journal.append(journal, item(1))

    {:ok, _} =
      Forwarder.start_link(
        journal: journal,
        deliver: fn _ -> coded("CHECKPOINT_KEY_CONFLICT") end,
        lookup: fn _ -> {:found, "", :completed} end,
        max_attempts: 1,
        observer: self()
      )

    assert_receive {:checkin_intake_settled, "id-1", {:parked, "retries_exhausted:" <> _}}, 3_000
  end

  test "a request the server always refuses is parked at once", %{journal: journal} do
    test = self()
    {:ok, 1} = Journal.append(journal, item(1))
    {:ok, 2} = Journal.append(journal, item(2))

    deliver = fn item ->
      send(test, {:sent, item.id})
      if item.id == "id-1", do: {:ok, 413, "too large"}, else: accepted(item.id)
    end

    {:ok, _} =
      Forwarder.start_link(
        journal: journal,
        deliver: deliver,
        lookup: fn _ -> {:error, {:lookup_http_status, 413}} end,
        observer: self()
      )

    assert_receive {:checkin_intake_settled, "id-1", {:parked, "http_413" <> _}}, 3_000
    assert_receive {:checkin_intake_settled, "id-2", {:delivered, _}}, 3_000
    assert_received {:sent, "id-1"}
    refute_received {:sent, "id-1"}
  end

  test "a journal that is not running stops the start with a named reason" do
    Process.flag(:trap_exit, true)
    dead = spawn(fn -> :ok end)
    Process.sleep(20)

    for journal <- [:no_such_intake_journal, dead] do
      assert {:error, {:journal_unavailable, :not_running}} =
               Forwarder.start_link(
                 journal: journal,
                 deliver: fn _ -> :ok end,
                 lookup: fn _ -> :not_found end
               )
    end
  end

  test "a journal that cannot be read stops the start with a named reason" do
    defmodule BrokenJournal do
      @moduledoc false
      use GenServer
      def init(nil), do: {:ok, nil}

      def handle_call({:subscribe, _pid}, _from, state),
        do: {:reply, {:error, {:sync_failed, :einval}}, state}
    end

    Process.flag(:trap_exit, true)
    {:ok, journal} = GenServer.start(BrokenJournal, nil)

    assert {:error, {:journal_unavailable, {:sync_failed, :einval}}} =
             Forwarder.start_link(
               journal: journal,
               deliver: fn _ -> :ok end,
               lookup: fn _ -> :not_found end
             )
  end

  describe "a settlement the journal cannot store" do
    defmodule RefusingJournal do
      @moduledoc false
      use GenServer

      def init({items, refusals, test}),
        do: {:ok, %{items: items, refusals: refusals, test: test}}

      def handle_call({:subscribe, _pid}, _from, state), do: {:reply, {:ok, state.items}, state}

      def handle_call({:settle, id, _ordinal, outcome}, _from, %{refusals: 0} = state) do
        send(state.test, {:stored, id, outcome})
        {:reply, :ok, state}
      end

      def handle_call({:settle, id, _ordinal, _outcome}, _from, state) do
        send(state.test, {:refused, id})
        {:reply, {:error, :full}, %{state | refusals: state.refusals - 1}}
      end
    end

    test "stored late and compacted away does not hold up the queue", %{journal: journal} do
      # The real journal: it is held while the settlement call times out,
      # then stores that settlement and compacts it away.
      test = self()

      deliver = fn item ->
        send(test, {:sent, item.id})
        if item.id == "id-1", do: :sys.suspend(journal)
        accepted(item.id)
      end

      ExUnit.CaptureLog.capture_log(fn ->
        {:ok, _} = Journal.append(journal, item(1))
        {:ok, _} = Journal.append(journal, item(2))

        {:ok, forwarder} =
          Forwarder.start_link(
            journal: journal,
            deliver: deliver,
            lookup: fn _ -> :not_found end,
            settle_timeout_ms: 50,
            max_backoff_ms: 300
          )

        assert_receive {:sent, "id-1"}, 2_000
        Process.sleep(150)
        :sys.resume(journal)
        :ok = Journal.compact(journal)
        assert {:error, :unknown_id} = Journal.settle(journal, "id-1", {:refused, "probe"})

        assert_receive {:sent, "id-2"}, 3_000
        GenServer.stop(forwarder)
      end)

      refute_received {:sent, "id-1"}
    end

    for how <- [:compacted, :released] do
      @how how
      test "stored late is not applied to a later arrival of the id (#{how})", %{
        journal: journal
      } do
        test = self()

        # The first arrival is refused for good or parked; the second is
        # accepted.
        deliver = fn item ->
          send(test, {:sent, item.id, item.ordinal})

          if item.ordinal == 1 do
            :sys.suspend(journal)
            raise "no reply"
          else
            accepted(item.id)
          end
        end

        ExUnit.CaptureLog.capture_log(fn ->
          {:ok, 1} = Journal.append(journal, item(1))

          {:ok, forwarder} =
            Forwarder.start_link(
              journal: journal,
              deliver: deliver,
              lookup: fn _ -> :not_found end,
              max_attempts: 1,
              settle_timeout_ms: 50,
              max_backoff_ms: 600,
              observer: self()
            )

          assert_receive {:sent, "id-1", 1}, 2_000
          Process.sleep(150)
          :sys.resume(journal)

          # The late settlement, a parking, is stored by now, and its
          # retry is still to come.
          assert [%{item: %{id: "id-1", ordinal: 1}}] = Journal.parked(journal)

          case @how do
            :released ->
              :ok = Journal.release(journal, "id-1")

            :compacted ->
              :ok = Journal.settle(journal, "id-1", {:refused, "by hand"})
              :ok = Journal.compact(journal)
              {:ok, 2} = Journal.append(journal, %{item(1) | digest: "other"})
          end

          refute_received {:checkin_intake_settled, _, _}
          assert_receive {:checkin_intake_settled, "id-1", {:parked, _}}, 3_000
          assert_receive {:sent, "id-1", 2}, 3_000
          assert_receive {:checkin_intake_settled, "id-1", {:delivered, "cp-id-1"}}, 3_000
          assert Journal.parked(journal) == [] and Journal.pending(journal) == []
          GenServer.stop(forwarder)
        end)
      end
    end

    test "is tried again by itself; the check-in is not sent to the server a second time" do
      test = self()
      first = item(1) |> Map.merge(%{ordinal: 1, received_at: DateTime.utc_now()})
      second = item(2) |> Map.merge(%{ordinal: 2, received_at: DateTime.utc_now()})
      {:ok, journal} = GenServer.start_link(RefusingJournal, {[first, second], 3, test})

      deliver = fn item ->
        send(test, {:sent, item.id})
        accepted(item.id)
      end

      ExUnit.CaptureLog.capture_log(fn ->
        {:ok, forwarder} =
          Forwarder.start_link(
            journal: journal,
            deliver: deliver,
            lookup: fn _ -> :not_found end,
            base_backoff_ms: 1,
            max_backoff_ms: 5
          )

        # Wait without taking messages out of the mailbox: their order is
        # what the test reads.
        stored? = fn ->
          {:messages, held} = Process.info(self(), :messages)
          Enum.any?(held, &match?({:stored, "id-2", {:delivered, "cp-id-2"}}, &1))
        end

        assert Enum.any?(1..300, fn _ -> stored?.() || (Process.sleep(10) && false) end)
        GenServer.stop(forwarder)
      end)

      {:messages, messages} = Process.info(self(), :messages)
      assert {:stored, "id-1", {:delivered, "cp-id-1"}} in messages
      assert Enum.count(messages, &(&1 == {:sent, "id-1"})) == 1
      assert Enum.count(messages, &(&1 == {:sent, "id-2"})) == 1
      assert Enum.count(messages, &(&1 == {:refused, "id-1"})) == 3

      # The second report was not sent before the first was stored.
      stored_first = Enum.find_index(messages, &match?({:stored, "id-1", _}, &1))
      sent_second = Enum.find_index(messages, &(&1 == {:sent, "id-2"}))
      assert is_integer(stored_first) and is_integer(sent_second) and sent_second > stored_first
    end
  end

  describe "a refusal the lookup meets too" do
    @refused {:ok, 200, %{"success" => true, "result" => %{"status" => "identity_required"}}}
    @refused_first {:error, {:lookup_refused_first, "identity_required:unspecified"}}

    test "is parked under its own reason after a few tries, and the queue moves on", %{journal: j} do
      calls = scripted(%{"id-1" => [@refused]}, %{"id-1" => @refused_first})
      start_forwarder(j, calls, max_refusals: 3, unanswered_ms: 0)
      {:ok, _} = Journal.append(j, item(1))
      {:ok, _} = Journal.append(j, item(2))

      assert settled("id-1") == {:parked, "identity_required:unspecified"}
      assert settled("id-2") == {:delivered, "cp-id-2"}
      assert_received {:deliver, "id-1", 2}
      refute_received {:deliver, "id-1", 3}
    end

    test "that passes is delivered", %{journal: j} do
      calls = scripted(%{"id-1" => [@refused, accepted("id-1")]}, %{"id-1" => @refused_first})
      start_forwarder(j, calls, max_refusals: 3)
      {:ok, _} = Journal.append(j, item(1))
      assert settled("id-1") == {:delivered, "cp-id-1"}
    end

    test "sent again with a new proof, a parked report is delivered", %{journal: j} do
      test = self()

      deliver = fn item ->
        send(test, {:proof, item.payload["proof"]})
        if item.payload["proof"] == "new", do: accepted(item.id), else: @refused
      end

      start_forwarder(j, {deliver, fn _ -> @refused_first end}, max_refusals: 2)
      {:ok, _} = Journal.append(j, %{item(1) | payload: %{"proof" => "old"}})
      assert {:parked, _} = settled("id-1")
      {:ok, :resubmitted, 2} = Journal.append(j, %{item(1) | payload: %{"proof" => "new"}})
      assert settled("id-1") == {:delivered, "cp-id-1"}
      assert Journal.parked(j) == []
    end
  end

  describe "not found while an earlier attempt may still be accepted" do
    test "is asked again after an attempt with no answer", %{journal: j} do
      calls = scripted(%{"id-1" => [{:error, :closed}, coded("AGENT_PAUSED")]})
      started = System.monotonic_time(:millisecond)
      start_forwarder(j, calls, unanswered_ms: 150, max_attempts: 10_000)
      {:ok, _} = Journal.append(j, item(1))
      assert settled("id-1") == {:parked, "AGENT_PAUSED"}
      assert System.monotonic_time(:millisecond) - started >= 150
    end

    # The server's own timeout ends its wait, not the write behind it, and a
    # gateway or database error does not say how far the write had got.
    for {name, first} <- [
          {"a timeout the server reports", quote(do: coded("TIMEOUT"))},
          {"a database error", quote(do: coded("DATABASE_ERROR"))},
          {"a gateway error", quote(do: {:ok, 504, %{}})}
        ] do
      test "is asked again after #{name}", %{journal: j} do
        calls = scripted(%{"id-1" => [unquote(first), coded("AGENT_PAUSED")]})
        started = System.monotonic_time(:millisecond)
        start_forwarder(j, calls, unanswered_ms: 150, max_attempts: 10_000)
        {:ok, _} = Journal.append(j, item(1))
        assert settled("id-1") == {:parked, "AGENT_PAUSED"}
        assert System.monotonic_time(:millisecond) - started >= 150
      end
    end

    test "is asked again for what was held at the start", %{journal: j} do
      {:ok, _} = Journal.append(j, item(1))
      started = System.monotonic_time(:millisecond)
      calls = scripted(%{"id-1" => [coded("AGENT_PAUSED")]})
      start_forwarder(j, calls, unanswered_ms: 150, max_attempts: 10_000)
      assert settled("id-1") == {:parked, "AGENT_PAUSED"}
      assert System.monotonic_time(:millisecond) - started >= 150
    end

    test "is believed at once otherwise", %{journal: j} do
      calls = scripted(%{"id-1" => [coded("AGENT_PAUSED")]})
      start_forwarder(j, calls)
      {:ok, _} = Journal.append(j, item(1))
      assert settled("id-1") == {:parked, "AGENT_PAUSED"}
      refute_received {:deliver, "id-1", 1}
    end
  end
end
