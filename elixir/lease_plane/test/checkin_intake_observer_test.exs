defmodule UnitaresLeasePlane.CheckinIntakeObserverTest do
  @moduledoc """
  Observing check-ins the Python server handles: what is recorded, what is
  counted, and that nothing can be delivered (stage 1 of
  `docs/proposals/active/checkin-intake-on-beam-v0.md`).
  """

  use ExUnit.Case, async: false
  import Plug.Test
  import Plug.Conn

  alias UnitaresLeasePlane.{CheckinIntake, HTTPRouter}
  alias UnitaresLeasePlane.CheckinIntake.{Journal, Observer}

  @opts HTTPRouter.init([])
  @bearer "test-bearer-token-do-not-use-in-prod"
  @env_keys [
    :checkin_intake_enabled,
    :checkin_intake_observe,
    :checkin_intake_draining,
    :checkin_intake_dir,
    :checkin_intake_start_error,
    :checkin_intake_parked_escalation_seconds,
    :checkin_intake_max_bytes,
    :checkin_intake_reserve_bytes
  ]

  setup do
    Application.put_env(:lease_plane, :bearer_token, @bearer)
    previous = Enum.map(@env_keys, &{&1, Application.get_env(:lease_plane, &1)})
    Enum.each(@env_keys, &Application.delete_env(:lease_plane, &1))
    dir = Path.join(System.tmp_dir!(), "checkin-observe-#{System.unique_integer([:positive])}")
    {:ok, parent} = Supervisor.start_link([], strategy: :one_for_one)

    on_exit(fn ->
      if Process.alive?(parent) do
        ref = Process.monitor(parent)
        Process.exit(parent, :shutdown)
        assert_receive {:DOWN, ^ref, _, _, _}, 5_000
      end

      File.rm_rf!(dir)

      for {key, value} <- previous do
        if is_nil(value),
          do: Application.delete_env(:lease_plane, key),
          else: Application.put_env(:lease_plane, key, value)
      end
    end)

    {:ok, parent: parent, dir: dir}
  end

  defp observe(parent, dir, opts \\ []) do
    CheckinIntake.configure_from_env(%{
      "UNITARES_CHECKIN_INTAKE" => "observe",
      "UNITARES_CHECKIN_INTAKE_DIR" => dir
    })

    CheckinIntake.start_under(parent, opts)
  end

  defp arrival(id, n, extra \\ %{}) do
    Map.merge(
      %{
        "kind" => "arrival",
        "id" => id,
        "sender" => "s",
        "n" => n,
        "unacknowledged" => 0,
        "bytes" => 100
      },
      extra
    )
  end

  defp accepted(id, n, seq, extra \\ %{}) do
    Map.merge(
      %{
        "kind" => "outcome",
        "id" => id,
        "sender" => "s",
        "n" => n,
        "unacknowledged" => 0,
        "elapsed_ms" => 40,
        "before_handler_ms" => 3,
        "result" => "accepted",
        "checkpoint_id" => "cp-#{id}",
        "identity" => 7,
        "seq" => seq,
        "assessed" => true
      },
      extra
    )
  end

  defp send!(notices), do: Enum.each(notices, &assert(CheckinIntake.notice(&1) == :ok))
  defp counts, do: CheckinIntake.status().observed.counts

  defp post(path, body) do
    :post
    |> conn(path, Jason.encode!(body))
    |> put_req_header("content-type", "application/json")
    |> put_req_header("authorization", "Bearer " <> @bearer)
    |> HTTPRouter.call(@opts)
  end

  describe "the switch" do
    test "observe starts a journal and an observer, and nothing that delivers",
         %{parent: parent, dir: dir} do
      observe(parent, dir)

      assert %{enabled: true, state: "observing"} = CheckinIntake.status()
      assert Process.whereis(CheckinIntake.journal())
      assert Process.whereis(CheckinIntake.observer())
      refute Process.whereis(CheckinIntake.forwarder())
      refute CheckinIntake.enabled?()

      # A report sent for delivery is refused, not stored, and delivering
      # operator routes (drain, export, clear-fence) stay 404 in observe mode.
      body = %{"queue_key" => "a", "arguments" => %{"client_session_id" => "x"}}
      assert post("/v1/checkin-intake/submit", body).status == 404
      assert post("/v1/checkin-intake/drain", %{}).status == 404
      assert post("/v1/checkin-intake/clear-fence", %{}).status == 404

      export_resp =
        :get
        |> conn("/v1/checkin-intake/export")
        |> put_req_header("authorization", "Bearer " <> @bearer)
        |> HTTPRouter.call(@opts)

      assert export_resp.status == 404
      assert CheckinIntake.status().journal.pending == 0
    end

    test "delivering refuses notices, and never sees what was observed",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1)])
      CheckinIntake.stop_under(parent)

      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "1",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir
      })

      test = self()

      deliver = fn item ->
        send(test, {:delivered, item})
        {:retry, "x"}
      end

      CheckinIntake.start_under(parent, deliver: deliver, lookup: deliver)

      assert %{state: "running", journal: %{pending: 0}} = CheckinIntake.status()
      assert post("/v1/checkin-intake/notice", arrival("b", 2)).status == 404
      refute_receive {:delivered, _}, 200
    end

    test "off: the route is absent and no process runs", %{parent: parent, dir: dir} do
      CheckinIntake.configure_from_env(%{"UNITARES_CHECKIN_INTAKE_DIR" => dir})
      CheckinIntake.start_under(parent)
      assert post("/v1/checkin-intake/notice", arrival("a", 1)).status == 404
      assert CheckinIntake.status() == %{enabled: false, state: "off"}
      refute File.exists?(dir)
    end
  end

  describe "recording" do
    test "an arrival is held at the report's size until its outcome", %{parent: parent, dir: dir} do
      observe(parent, dir)
      before = CheckinIntake.status().journal.bytes

      assert post("/v1/checkin-intake/notice", arrival("a", 1, %{"bytes" => 50_000})).status ==
               202

      assert %{pending: 1, bytes: bytes} = CheckinIntake.status().journal
      assert bytes - before >= 50_000

      send!([accepted("a", 2, 1)])
      assert %{pending: 0, settled_held: 1} = CheckinIntake.status().journal

      assert %{results: %{"accepted" => 1}, open: 0, largest_bytes: 50_000} =
               CheckinIntake.status().observed
    end

    test "a refusal keeps its code, and an unusual code is not repeated",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      refused = %{"result" => "refused", "code" => "AGENT_ARCHIVED"}
      odd = %{"result" => "refused", "code" => "free text with a secret"}

      send!([
        arrival("a", 1),
        accepted("a", 2, 0, refused),
        arrival("b", 3),
        accepted("b", 4, 0, odd)
      ])

      assert CheckinIntake.status().observed.codes == %{"AGENT_ARCHIVED" => 1, "other" => 1}
    end

    test "a receipt lookup is counted as one, and as nothing else", %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1), accepted("a", 2, 0, %{"result" => "lookup"})])

      assert %{results: results, codes: codes, reply_ms: reply, reply_ms_not_accepted: other} =
               CheckinIntake.status().observed

      assert {results, codes, reply, other} == {%{"lookup" => 1}, %{}, %{}, %{}}
      assert CheckinIntake.status().journal.pending == 0
    end

    test "malformed notices are refused and counted nowhere", %{parent: parent, dir: dir} do
      observe(parent, dir)

      for bad <- [
            %{},
            %{"kind" => "other"},
            arrival("a", -1),
            arrival("", 1),
            arrival("a", 1, %{"bytes" => "9"}),
            accepted("a", 1, 1, %{"result" => "guess"}),
            accepted("a", 1, 1, %{"checkpoint_id" => String.duplicate("x", 65)})
          ] do
        assert post("/v1/checkin-intake/notice", bad).status == 422
      end

      assert %{arrival: 0, outcome: 0} = counts()
    end

    test "settled history never fills the journal", %{parent: parent, dir: dir} do
      observe(parent, dir, journal_opts: [max_bytes: 60_000, reserve_bytes: 5_000])

      for i <- 1..20 do
        send!([
          arrival("r#{i}", 2 * i - 1, %{"bytes" => 10_000}),
          accepted("r#{i}", 2 * i, i)
        ])
      end

      assert %{arrival: 20, outcome: 20, journal_full: 0, not_stored: 0} = counts()
    end

    test "periodic 25% threshold compaction shrinks the observe journal file on disk before max_bytes",
         %{parent: parent, dir: dir} do
      # max_bytes = 200_000 -> default 25% compaction threshold = 50_000 bytes.
      # Suspend the Compactor during writes so peak disk size (>50 KB, <200 KB)
      # is measured deterministically without racing the 25 ms tick, then resume
      # and verify the default 25% Compactor physically shrinks the file on disk.
      observe(
        parent,
        dir,
        journal_opts: [max_bytes: 200_000, reserve_bytes: 10_000],
        compactor_opts: [interval_ms: 25]
      )

      compactor = Process.whereis(CheckinIntake.compactor())
      assert is_pid(compactor)
      :sys.suspend(compactor)

      log_path = Path.join([dir, "observe", "checkin-intake.journal"])

      try do
        for i <- 1..8 do
          send!([
            arrival("c#{i}", 2 * i - 1, %{"bytes" => 10_000}),
            accepted("c#{i}", 2 * i, i)
          ])
        end

        peak_disk_bytes = File.stat!(log_path).size
        assert peak_disk_bytes > 50_000
        assert peak_disk_bytes < 200_000
        :sys.resume(compactor)

        # Wait for the periodic Compactor tick in observe mode to compact settled history.
        deadline = System.monotonic_time(:millisecond) + 3_000

        compacted =
          Stream.repeatedly(fn ->
            stats = CheckinIntake.status().journal
            disk_size = File.stat!(log_path).size

            if stats.settled_held == 0 and disk_size < 10_000 do
              {:ok, stats, disk_size}
            else
              if System.monotonic_time(:millisecond) > deadline do
                {:timeout, stats, disk_size}
              else
                Process.sleep(20)
                :retry
              end
            end
          end)
          |> Enum.find(&(&1 != :retry))

        assert {:ok, stats, shrunk_disk_bytes} = compacted
        assert stats.pending == 0
        assert stats.settled_held == 0
        assert stats.bytes < 10_000
        assert shrunk_disk_bytes < peak_disk_bytes
        assert shrunk_disk_bytes < 10_000
        assert %{arrival: 8, outcome: 8, journal_full: 0, not_stored: 0} = counts()
      after
        if Process.alive?(compactor), do: :sys.resume(compactor)
      end
    end

    test "a journal full of unfinished arrivals refuses, and says so",
         %{parent: parent, dir: dir} do
      observe(parent, dir, journal_opts: [max_bytes: 30_000, reserve_bytes: 5_000])
      send!([arrival("a", 1, %{"bytes" => 20_000})])
      full = arrival("b", 2, %{"bytes" => 20_000})
      assert post("/v1/checkin-intake/notice", full).status == 503
      assert %{journal_full: 1, not_stored: 1} = counts()
    end
  end

  describe "counting" do
    test "a jump in a sender's numbers is a loss; its start is not",
         %{parent: parent, dir: dir} do
      observe(parent, dir)

      send!([
        arrival("a", 41, %{"unacknowledged" => 10}),
        arrival("b", 45, %{"unacknowledged" => 13}),
        arrival("c", 44)
      ])

      send!([arrival("d", 1, %{"sender" => "t", "unacknowledged" => 2})])

      assert %{missing: 3, out_of_order: 1} = counts()
      # What a sender gave up on before this run is not this run's.
      assert %{unacknowledged: 3, unacknowledged_before_run: 12} = CheckinIntake.status().observed
    end

    test "senders no longer followed keep their counts", %{parent: parent, dir: dir} do
      observe(parent, dir)

      for i <- 1..60 do
        send!([
          arrival("a#{i}", 1, %{"sender" => "s#{i}", "unacknowledged" => 1}),
          arrival("b#{i}", 2, %{"sender" => "s#{i}", "unacknowledged" => 3})
        ])
      end

      assert %{senders: 50, unacknowledged: 120, unacknowledged_before_run: 60} =
               CheckinIntake.status().observed
    end

    test "overlapping check-ins numbered against their arrival are counted, per identity",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1), arrival("b", 2), arrival("c", 3), arrival("d", 4)])

      send!([
        # b arrived after a and was numbered before it.
        accepted("b", 5, 1),
        accepted("a", 6, 2),
        # Another identity has its own numbers.
        accepted("c", 7, 1, %{"identity" => 8}),
        # A replay repeats an old number.
        accepted("d", 8, 1, %{"result" => "replayed"})
      ])

      assert %{overlapping: 1, overlapping_inverted: 1} = counts()
    end

    test "check-ins that follow each other are not counted as compared",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1), accepted("a", 2, 1), arrival("b", 3), accepted("b", 4, 2)])
      assert %{overlapping: 0, overlapping_inverted: 0} = counts()
    end

    test "accepted without an assessment is its own count, with the caller's error",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      timed_out = %{"assessed" => false, "code" => "TIMEOUT", "elapsed_ms" => 60_020}
      send!([arrival("a", 1), accepted("a", 2, 1, timed_out)])
      send!([arrival("b", 3), accepted("b", 4, 2)])

      assert %{
               results: %{"accepted" => 2},
               counts: %{accepted_unassessed: 1},
               codes_after_acceptance: %{"TIMEOUT" => 1},
               codes: codes,
               reply_ms: %{"le_50" => 1, "le_65000" => 1},
               before_handler_ms: %{"le_5" => 2}
             } = CheckinIntake.status().observed

      assert codes == %{}
    end

    test "sizes and the busiest minute and hour count what was sent, whole",
         %{parent: parent, dir: dir} do
      observe(parent, dir, observer_opts: [max_bytes_per_arrival: 1_000])
      send!([arrival("a", 1, %{"bytes" => 5_000}), arrival("b", 2, %{"bytes" => 400})])

      assert %{
               arrival_bytes: 5_400,
               largest_bytes: 5_000,
               busiest_hour: %{arrivals: hour, bytes: _},
               busiest_minute: %{bytes: minute_bytes},
               counts: %{over_size_limit: 1}
             } = CheckinIntake.status().observed

      # The two may fall either side of a minute.
      assert hour in 1..2 and minute_bytes >= 5_000
    end

    test "a backlog of unfinished arrivals is closed a part at a time",
         %{parent: parent, dir: dir} do
      observe(parent, dir, observer_opts: [unfinished_after_ms: 0, tick_ms: 60_000])
      for i <- 1..150, do: send!([arrival("a#{i}", i)])
      send(CheckinIntake.observer(), :tick)
      assert %{unfinished: 100} = counts()
      send(CheckinIntake.observer(), :tick)
      assert %{unfinished: 150} = counts()
    end

    test "an arrival with no outcome is closed after the limit, and a late one is counted",
         %{parent: parent, dir: dir} do
      observe(parent, dir, observer_opts: [unfinished_after_ms: 0, tick_ms: 20])
      send!([arrival("a", 1)])
      Process.sleep(200)
      assert %{unfinished: 1} = counts()
      assert CheckinIntake.status().journal.pending == 0

      send!([accepted("a", 2, 1)])
      assert %{outcome_without_arrival: 1} = counts()
    end
  end

  describe "restarts" do
    test "an arrival held by a killed journal still takes its outcome",
         %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1)])
      old = Process.whereis(CheckinIntake.observer())
      Process.exit(Process.whereis(CheckinIntake.journal()), :kill)
      await_new(old)

      send!([accepted("a", 2, 1)])
      assert %{outcome: 1, outcome_without_arrival: 0} = counts()
      assert %{pending: 0, settled_held: 1} = CheckinIntake.status().journal
    end

    test "each run leaves its counts in a private file", %{parent: parent, dir: dir} do
      observe(parent, dir)
      send!([arrival("a", 1), accepted("a", 2, 1)])
      CheckinIntake.stop_under(parent)

      assert [path] = Path.wildcard(Path.join(dir, "observe/observe-summary-*.json"))
      assert Bitwise.band(File.stat!(path).mode, 0o777) == 0o600
      written = path |> File.read!() |> Jason.decode!()

      assert %{"counts" => %{"arrival" => 1, "outcome" => 1}, "reply_ms" => %{"le_50" => 1}} =
               written
    end
  end

  test "with no observer running the notice is refused, not raised", %{dir: dir} do
    CheckinIntake.configure_from_env(%{
      "UNITARES_CHECKIN_INTAKE" => "observe",
      "UNITARES_CHECKIN_INTAKE_DIR" => dir
    })

    assert CheckinIntake.notice(arrival("a", 1)) == {:error, :not_running}
    assert post("/v1/checkin-intake/notice", arrival("a", 1)).status == 503
    assert CheckinIntake.status() == %{enabled: true, state: "stopped"}
  end

  test "a gap in the journal refuses arrivals", %{parent: parent, dir: dir} do
    observe(parent, dir)
    send!([arrival("a", 1)])
    CheckinIntake.stop_under(parent)
    File.write!(Path.join(dir, "observe/checkin-intake.fenced"), "gap")
    observe(parent, dir)

    assert CheckinIntake.status().state == "fenced"
    assert CheckinIntake.notice(arrival("b", 2)) == {:error, :fenced}
    assert is_map(Observer.summary(CheckinIntake.observer()))
    assert Journal.stats(CheckinIntake.journal()).integrity == :gap
  end

  defmodule JustCompacted do
    @moduledoc "A journal that was full, and was compacted before its counts are read."
    use GenServer
    def init(tries), do: {:ok, tries}
    def handle_call(:pending, _from, tries), do: {:reply, [], tries}

    def handle_call(:stats, _from, tries),
      do: {:reply, %{settled_held: 0, replaced_held: 0}, tries}

    def handle_call({:append, _attrs}, _from, 0), do: {:reply, {:error, :full}, 1}
    def handle_call({:append, _attrs}, _from, tries), do: {:reply, {:ok, tries}, tries + 1}
  end

  test "an arrival found full just before the compactor frees room is stored", %{dir: dir} do
    File.mkdir_p!(dir)
    {:ok, journal} = GenServer.start_link(JustCompacted, 0)
    {:ok, observer} = Observer.start_link(journal: journal, dir: dir)
    assert Observer.notice(observer, arrival("a", 1)) == :ok
    assert %{journal_full: 0, not_stored: 0} = Observer.summary(observer).counts
    GenServer.stop(observer)
  end

  defp await_new(old, tries \\ 200) do
    case Process.whereis(CheckinIntake.observer()) do
      pid when is_pid(pid) and pid != old ->
        :ok

      _ when tries > 0 ->
        Process.sleep(10)
        await_new(old, tries - 1)

      _ ->
        flunk("the observer did not come back")
    end
  end
end
