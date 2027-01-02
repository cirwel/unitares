defmodule UnitaresLeasePlane.CheckinIntake.JournalTest do
  use ExUnit.Case, async: true

  import Bitwise

  alias UnitaresLeasePlane.CheckinIntake.Journal
  alias UnitaresLeasePlane.CheckinIntakeJournalDrill, as: Drill

  setup do
    dir =
      Path.join(
        System.tmp_dir!(),
        "checkin-intake-journal-#{System.unique_integer([:positive])}-#{System.os_time(:nanosecond)}"
      )

    on_exit(fn -> File.rm_rf!(dir) end)
    %{dir: dir}
  end

  defp start(dir, opts \\ []) do
    {:ok, pid} = GenServer.start(Journal, [dir: dir] ++ opts)

    # A test that fails before its own stop must not leave the journal,
    # its file handles and its lock helper behind. Exit hooks run newest
    # first, so this runs before the directory is removed.
    on_exit(fn ->
      if Process.alive?(pid) do
        ref = Process.monitor(pid)
        Process.exit(pid, :kill)

        receive do
          {:DOWN, ^ref, :process, ^pid, _} -> :ok
        after
          5_000 -> :ok
        end
      end
    end)

    pid
  end

  defp stop(pid), do: GenServer.stop(pid)

  # Kills the owner. `:disk_log` runs the log in its own process and closes
  # it when the owner dies, so this is a crashed owner, not a crashed node.
  defp kill(pid) do
    ref = Process.monitor(pid)
    Process.exit(pid, :kill)
    assert_receive {:DOWN, ^ref, :process, ^pid, :killed}, 5_000
  end

  # Makes the next durability step fail: the mark file handle is closed
  # underneath the journal.
  defp break_sync(journal) do
    :sys.replace_state(journal, fn state ->
      :ok = :file.close(state.mark_io)
      state
    end)
  end

  defp await_sync_failure(journal) do
    ref = Process.monitor(journal)
    assert_receive {:DOWN, ^ref, :process, ^journal, reason}, 5_000
    assert match?({:sync_failed, _}, reason) or reason == :noproc
    wait_until(fn -> not Process.alive?(journal) end)
  end

  # A caller that was still queued when the journal stopped sees an exit,
  # not an answer.
  defp safely(fun) do
    fun.()
  catch
    :exit, _ -> {:error, :journal_stopped}
  end

  defp wait_until(fun, tries \\ 500) do
    cond do
      fun.() -> :ok
      tries == 0 -> flunk("condition not reached")
      true -> Process.sleep(10) && wait_until(fun, tries - 1)
    end
  end

  # Runs a function in a separate Erlang node that is then halted without
  # flushing or closing anything: the nearest thing to `kill -9` on the
  # service. Returns what it returned before the halt.
  defp in_node_then_halt(module, function, args) do
    {:ok, peer, node} =
      :peer.start(%{connection: :standard_io, args: [~c"-pa" | :code.get_path()]})

    result = :peer.call(peer, module, function, args, 30_000)
    _ = catch_exit(:peer.call(peer, :erlang, :halt, [0, [flush: false]], 5_000))
    wait_until(fn -> not Process.alive?(peer) end)
    _ = node
    result
  end

  defp item(n, overrides \\ %{}) do
    Map.merge(
      %{
        id: "id-#{n}",
        key: "key-#{n}",
        queue_key: "agent-#{rem(n, 3)}",
        digest: "digest-#{n}",
        payload: %{"n" => n, "text" => String.duplicate("x", 200)}
      },
      overrides
    )
  end

  defp path(dir), do: Path.join(dir, "checkin-intake.journal")

  defp mode(file), do: File.stat!(file).mode &&& 0o777

  test "items survive a clean restart in arrival order and ordinals continue", %{dir: dir} do
    j = start(dir)
    assert {:ok, 1} = Journal.append(j, item(1))
    assert {:ok, 2} = Journal.append(j, item(2))
    assert {:ok, 3} = Journal.append(j, item(3))
    stop(j)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-1", "id-2", "id-3"]
    assert Enum.map(Journal.pending(j), & &1.ordinal) == [1, 2, 3]
    assert {:ok, 4} = Journal.append(j, item(4))
    assert %{integrity: :ok, repaired: false, pending: 4} = Journal.stats(j)
    stop(j)
  end

  test "a settled item is not pending after a restart, and cannot be settled twice", %{dir: dir} do
    j = start(dir)
    {:ok, _} = Journal.append(j, item(1))
    {:ok, _} = Journal.append(j, item(2))
    assert :ok = Journal.settle(j, "id-1", {:delivered, "checkpoint-a"})
    assert {:error, :already_settled} = Journal.settle(j, "id-1", {:refused, "X"})
    assert {:error, :unknown_id} = Journal.settle(j, "nope", {:refused, "X"})
    assert {:error, :invalid_outcome} = Journal.settle(j, "id-2", {:lost, "X"})
    stop(j)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-2"]
    assert %{pending: 1, settled_held: 1} = Journal.stats(j)
    stop(j)
  end

  test "the same id is a duplicate with the same digest and a conflict with another", %{dir: dir} do
    j = start(dir)
    assert {:ok, 1} = Journal.append(j, item(1))
    assert {:ok, :duplicate, 1} = Journal.append(j, item(1))
    assert {:error, :id_conflict} = Journal.append(j, item(1, %{digest: "other"}))
    assert length(Journal.pending(j)) == 1

    # Still a duplicate after settlement and restart: the id is remembered
    # until compaction.
    :ok = Journal.settle(j, "id-1", {:delivered, "c"})
    stop(j)
    j = start(dir)
    assert {:ok, :duplicate, 1} = Journal.append(j, item(1))
    stop(j)
  end

  test "malformed items are refused and store nothing", %{dir: dir} do
    j = start(dir)
    assert {:error, {:missing, [:payload]}} = Journal.append(j, Map.delete(item(1), :payload))
    assert {:error, :invalid_field} = Journal.append(j, item(1, %{id: ""}))
    assert {:error, :invalid_item} = Journal.append(j, "not a map")

    for {field, limit} <- [id: 128, key: 200, queue_key: 200, digest: 128] do
      assert {:error, :invalid_field} =
               Journal.append(j, item(1, %{field => String.duplicate("a", limit + 1)}))
    end

    assert Journal.pending(j) == []
    stop(j)
  end

  test "a full journal refuses new items by name and still takes settlements", %{dir: dir} do
    j = start(dir, max_bytes: 6_000, reserve_bytes: 2_000)

    results = for n <- 1..40, do: Journal.append(j, item(n))
    accepted = Enum.count(results, &match?({:ok, _}, &1))
    assert accepted > 0
    assert {:error, :full} in results
    # Once full, it stays full: no later item slipped in.
    first_full = Enum.find_index(results, &(&1 == {:error, :full}))
    assert Enum.all?(Enum.drop(results, first_full), &(&1 == {:error, :full}))

    assert :ok = Journal.settle(j, "id-1", {:delivered, "c"})
    assert length(Journal.pending(j)) == accepted - 1
    stop(j)
  end

  test "a full journal can always be drained within its bound", %{dir: dir} do
    j = start(dir, max_bytes: 20_000, reserve_bytes: 0)

    accepted =
      for n <- 1..200, match?({:ok, _}, Journal.append(j, item(n))), do: "id-#{n}"

    assert length(accepted) > 5
    assert {:error, :full} = Journal.append(j, item(999))
    detail = String.duplicate("r", 256)
    for id <- accepted, do: assert(:ok = Journal.settle(j, id, {:parked, detail}))
    assert Journal.pending(j) == []
    stats = Journal.stats(j)
    assert stats.bytes <= stats.max_bytes
    assert File.stat!(path(dir)).size <= stats.max_bytes
    stop(j)
  end

  test "the longest allowed id, tag and detail still settle inside the reserved room",
       %{dir: dir} do
    j = start(dir, max_bytes: 20_000, reserve_bytes: 0)
    long = fn n -> String.pad_leading("#{n}", 128, "i") end

    accepted =
      for n <- 1..200,
          match?({:ok, _}, Journal.append(j, item(n, %{id: long.(n)}))),
          do: long.(n)

    assert length(accepted) > 5
    assert {:error, :full} = Journal.append(j, item(999))
    detail = String.duplicate("r", 256)

    for id <- accepted,
        do: assert(:ok = Journal.settle(j, id, {:accepted_unassessed, detail}))

    assert File.stat!(path(dir)).size <= 20_000
    assert Journal.stats(j).bytes <= 20_000
    stop(j)
  end

  test "a journal directory created several levels deep survives a restart", %{dir: dir} do
    deep = Path.join([dir, "a", "b", "c"])
    j = start(deep)
    {:ok, 1} = Journal.append(j, item(1))
    assert mode(deep) == 0o700
    stop(j)

    j = start(deep)
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-1"]
    stop(j)
  end

  test "an oversized settlement detail is refused and the item stays pending", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))

    assert {:error, :invalid_outcome} =
             Journal.settle(j, "id-1", {:parked, String.duplicate("r", 257)})

    assert Enum.map(Journal.pending(j), & &1.id) == ["id-1"]
    stop(j)
  end

  @tag capture_log: true
  test "a failed sync stops the journal even when the fence cannot be written", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    break_sync(j)
    File.chmod!(dir, 0o500)
    on_exit(fn -> File.chmod(dir, 0o700) end)

    assert {:error, {:sync_failed, _}} = Journal.append(j, item(2))
    await_sync_failure(j)
    refute File.exists?(Path.join(dir, "checkin-intake.fenced"))
    File.chmod!(dir, 0o700)

    # It starts again from the file, and still holds what it acknowledged.
    j = start(dir)
    assert "id-1" in Enum.map(Journal.pending(j), & &1.id)
    stop(j)
  end

  test "every acknowledged item survives the owner being killed", %{dir: dir} do
    j = start(dir)
    for n <- 1..25, do: {:ok, _} = Journal.append(j, item(n))
    :ok = Journal.settle(j, "id-7", {:refused, "CHECKPOINT_KEY_CONFLICT"})
    kill(j)

    j = start(dir)
    ids = Enum.map(Journal.pending(j), & &1.id)
    assert ids == for(n <- 1..25, n != 7, do: "id-#{n}")
    stats = Journal.stats(j)
    assert stats.integrity == :ok
    assert stats.damaged_copy == nil
    assert {:ok, 26} = Journal.append(j, item(26))
    stop(j)
  end

  test "every acknowledged item survives the whole node halting without a close", %{dir: dir} do
    acked = in_node_then_halt(Drill, :append_and_leave_open, [dir, 25, "id-7"])

    assert acked == Enum.to_list(1..25)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.id) == for(n <- 1..25, n != 7, do: "id-#{n}")
    stats = Journal.stats(j)
    # The file was not closed, so it was rebuilt; nothing acknowledged was
    # missing, so the copy is not kept.
    assert stats.repaired
    assert stats.integrity == :ok
    assert stats.damaged_copy == nil
    assert {:ok, 26} = Journal.append(j, item(26))
    stop(j)

    # And the rebuilt file opens cleanly next time.
    j = start(dir)
    assert %{repaired: false, integrity: :ok, pending: 25} = Journal.stats(j)
    stop(j)
  end

  test "concurrent appends all get distinct ordinals and all survive a kill", %{dir: dir} do
    j = start(dir)

    results =
      1..60
      |> Task.async_stream(fn n -> Journal.append(j, item(n)) end, max_concurrency: 60)
      |> Enum.map(fn {:ok, r} -> r end)

    ordinals = for {:ok, o} <- results, do: o
    assert length(ordinals) == 60
    assert Enum.sort(ordinals) == Enum.to_list(1..60)
    kill(j)

    j = start(dir)
    assert length(Journal.pending(j)) == 60
    assert Journal.stats(j).integrity == :ok
    stop(j)
  end

  test "a torn tail loses only the tail and is reported as a repair", %{dir: dir} do
    j = start(dir)
    for n <- 1..10, do: {:ok, _} = Journal.append(j, item(n))
    kill(j)

    # A write that stopped part-way: half a record at the end of the file.
    File.write!(path(dir), <<1, 2, 3, 4, 5, 6, 7, 8, 9>>, [:append])

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.id) == for(n <- 1..10, do: "id-#{n}")
    stats = Journal.stats(j)
    assert stats.repaired
    assert stats.integrity == :ok
    assert stats.damaged_copy == nil
    assert {:ok, 11} = Journal.append(j, item(11))
    stop(j)
  end

  @tag capture_log: true
  test "damage in the middle is a gap: new items are refused and the damaged file is kept",
       %{dir: dir} do
    j = start(dir)
    for n <- 1..30, do: {:ok, _} = Journal.append(j, item(n))
    kill(j)

    # Overwrite a stretch in the middle of the file.
    file = path(dir)
    size = File.stat!(file).size
    {:ok, io} = :file.open(file, [:read, :write, :binary])
    {:ok, _} = :file.position(io, div(size, 2))
    :ok = :file.write(io, :binary.copy(<<0>>, 700))
    :ok = :file.close(io)

    j = start(dir)
    stats = Journal.stats(j)
    assert stats.repaired
    assert stats.integrity == :gap
    assert is_binary(stats.damaged_copy)
    assert File.exists?(stats.damaged_copy)
    assert mode(stats.damaged_copy) == 0o600

    # What could be read is still there to deliver, and can be settled.
    pending = Journal.pending(j)
    assert length(pending) > 0
    assert length(pending) < 30
    assert {:error, :integrity} = Journal.append(j, item(99))
    assert :ok = Journal.settle(j, hd(pending).id, {:parked, "integrity"})
    stop(j)
  end

  @tag capture_log: true
  test "losing the last acknowledged record is a gap, even though numbers still run", %{dir: dir} do
    j = start(dir)
    for n <- 1..10, do: {:ok, _} = Journal.append(j, item(n))
    stop(j)

    # Cut the end off the file: the last acknowledged records are gone and
    # what is left still counts up without a break.
    file = path(dir)
    size = File.stat!(file).size
    {:ok, io} = :file.open(file, [:read, :write, :binary])
    {:ok, _} = :file.position(io, size - 400)
    :ok = :file.truncate(io)
    :ok = :file.close(io)

    j = start(dir)
    stats = Journal.stats(j)
    assert stats.integrity == :gap
    pending = Journal.pending(j)
    assert length(pending) < 10
    assert {:error, :integrity} = Journal.append(j, item(99))

    # Draining what survived writes new records past the gap. The fence
    # must still hold afterwards.
    for held <- pending, do: :ok = Journal.settle(j, held.id, {:parked, "integrity"})
    assert Journal.pending(j) == []
    stop(j)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert {:error, :integrity} = Journal.append(j, item(99))
    assert {:error, :integrity} = Journal.compact(j)
    assert File.exists?(Path.join(dir, "checkin-intake.fenced"))
    assert mode(Path.join(dir, "checkin-intake.fenced")) == 0o600
    stop(j)
  end

  @tag capture_log: true
  test "an emptied mark beside a journal with acknowledged items fences it", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    stop(j)

    File.write!(Path.join(dir, "checkin-intake.mark"), "")

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-1"]
    stop(j)
  end

  @tag capture_log: true
  test "a missing mark beside a journal with acknowledged items fences it", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    stop(j)

    File.rm!(Path.join(dir, "checkin-intake.mark"))

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert {:error, :integrity} = Journal.append(j, item(2))
    stop(j)
  end

  @tag capture_log: true
  test "a journal that vanished while its mark survived is fenced, and stays fenced",
       %{dir: dir} do
    j = start(dir)
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    stop(j)

    File.rm!(path(dir))

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert File.exists?(Path.join(dir, "checkin-intake.fenced"))
    assert {:error, :integrity} = Journal.append(j, item(9))
    stop(j)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    stop(j)
  end

  @tag capture_log: true
  test "a mark left behind is brought up to date at start, so a later loss is still seen",
       %{dir: dir} do
    j = start(dir)
    for n <- 1..6, do: {:ok, _} = Journal.append(j, item(n))
    stop(j)

    # Put the mark back to an early value, as a stop between a
    # compaction's rename and its mark write would leave it.
    stale = <<2::unsigned-64, :erlang.crc32(<<2::unsigned-64>>)::unsigned-32>>
    File.write!(Path.join(dir, "checkin-intake.mark"), stale)

    j = start(dir)
    assert Journal.stats(j).integrity == :ok
    stop(j)

    # Now the end of the journal is lost.
    file = path(dir)
    {:ok, io} = :file.open(file, [:read, :write, :binary])
    {:ok, _} = :file.position(io, File.stat!(file).size - 400)
    :ok = :file.truncate(io)
    :ok = :file.close(io)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    stop(j)
  end

  test "an empty mark beside a journal that acknowledged nothing is not damage", %{dir: dir} do
    j = start(dir)
    stop(j)
    File.write!(Path.join(dir, "checkin-intake.mark"), "")

    j = start(dir)
    assert Journal.stats(j).integrity == :ok
    assert {:ok, 1} = Journal.append(j, item(1))
    stop(j)
  end

  test "parking and releasing one item over and over runs into the bound; compaction makes room",
       %{dir: dir} do
    j = start(dir, max_bytes: 8_000, reserve_bytes: 0)
    {:ok, 1} = Journal.append(j, item(1))

    cycle = fn ->
      with :ok <- Journal.settle(j, "id-1", {:parked, "again"}), do: Journal.release(j, "id-1")
    end

    results = for _ <- 1..200, do: cycle.()
    assert {:error, :full} in results
    assert Journal.stats(j).bytes <= 8_000

    # Whichever state it stopped in, the item is still held with its payload.
    held = Journal.pending(j) ++ Enum.map(Journal.parked(j), & &1.item)
    assert [%{id: "id-1", payload: payload}] = held
    assert payload == item(1).payload

    :ok = Journal.compact(j)
    assert cycle.() in [:ok, {:error, :already_parked}]
    stop(j)
  end

  @tag capture_log: true
  test "settlements racing a failed sync: none reports success, and the file decides", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    break_sync(j)

    tasks =
      for _ <- 1..4,
          do: Task.async(fn -> safely(fn -> Journal.settle(j, "id-1", {:delivered, "c"}) end) end)

    results = Task.await_many(tasks, 15_000)

    # None may report a settlement, or a prior settlement, that was not
    # confirmed on disk.
    assert Enum.all?(results, &match?({:error, _}, &1))
    refute {:error, :already_settled} in results
    await_sync_failure(j)

    # The record may or may not be in the file. Either way the next start
    # is consistent, and settling again ends in the same place.
    j = start(dir)
    assert Journal.settle(j, "id-1", {:delivered, "c"}) in [:ok, {:error, :already_settled}]
    assert Journal.pending(j) == []
    stop(j)
  end

  test "a second settlement racing a successful first is told so after the sync", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    tasks = for _ <- 1..6, do: Task.async(fn -> Journal.settle(j, "id-1", {:delivered, "c"}) end)
    results = Task.await_many(tasks, 15_000)
    assert Enum.count(results, &(&1 == :ok)) == 1
    assert Enum.count(results, &(&1 == {:error, :already_settled})) == 5
    stop(j)
  end

  @tag capture_log: true
  test "after a failed sync on a settlement, later transitions and a restart stay consistent",
       %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    {:ok, 2} = Journal.append(j, item(2))
    break_sync(j)

    assert {:error, {:sync_failed, _}} = Journal.settle(j, "id-1", {:delivered, "c"})
    await_sync_failure(j)

    # The settlement may be in the file although its caller was told it
    # failed. The file is the truth: id-1 is settled or it is pending with
    # its payload, never something in between.
    j = start(dir)
    assert Journal.stats(j).integrity == :gap

    case Enum.map(Journal.pending(j), & &1.id) do
      ["id-2"] ->
        assert {:error, :already_settled} = Journal.settle(j, "id-1", {:parked, "late"})

      ["id-1", "id-2"] ->
        assert hd(Journal.pending(j)).payload == item(1).payload
        assert :ok = Journal.settle(j, "id-1", {:parked, "late"})
        assert [%{item: %{id: "id-1", payload: payload}}] = Journal.parked(j)
        assert payload == item(1).payload
        assert :ok = Journal.release(j, "id-1")
    end

    stop(j)

    # And once more from the file.
    j = start(dir)
    for held <- Journal.pending(j), do: assert(is_map(held.payload))
    for %{item: held} <- Journal.parked(j), do: assert(is_map(held.payload))
    stop(j)
  end

  @tag capture_log: true
  test "a fenced journal refuses to compact, so the gap cannot be renumbered away", %{dir: dir} do
    j = start(dir)
    for n <- 1..10, do: {:ok, _} = Journal.append(j, item(n))
    stop(j)

    file = path(dir)
    {:ok, io} = :file.open(file, [:read, :write, :binary])
    {:ok, _} = :file.position(io, File.stat!(file).size - 400)
    :ok = :file.truncate(io)
    :ok = :file.close(io)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert {:error, :integrity} = Journal.compact(j)
    stop(j)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert {:error, :integrity} = Journal.append(j, item(99))
    stop(j)
  end

  @tag capture_log: true
  test "a mark file with no readable slot fences the journal", %{dir: dir} do
    j = start(dir)
    {:ok, _} = Journal.append(j, item(1))
    stop(j)

    File.write!(Path.join(dir, "checkin-intake.mark"), :binary.copy(<<255>>, 24))

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert Enum.map(Journal.pending(j), & &1.id) == ["id-1"]
    stop(j)
  end

  @tag capture_log: true
  test "a failed sync tells every waiting caller, stops the journal and leaves it fenced",
       %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    break_sync(j)

    tasks = for _ <- 1..3, do: Task.async(fn -> safely(fn -> Journal.append(j, item(2)) end) end)
    results = Task.await_many(tasks, 15_000)
    assert Enum.all?(results, &match?({:error, _}, &1))
    assert Enum.any?(results, &match?({:error, {:sync_failed, _}}, &1))
    await_sync_failure(j)

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    assert File.exists?(Path.join(dir, "checkin-intake.fenced"))
    assert {:error, :integrity} = Journal.append(j, item(3))

    # What was acknowledged is held. The item whose sync failed may be in
    # the file; if so it is held once, and a retry is a duplicate of it.
    ids = Enum.map(Journal.pending(j), & &1.id)
    assert "id-1" in ids
    assert ids -- ["id-1", "id-2"] == []
    assert ids == Enum.uniq(ids)
    assert {:ok, :duplicate, 1} = Journal.append(j, item(1))
    stop(j)
  end

  # Holds the journal, queues `calls` in order, and lets it go, so that all
  # of them are handled before the sync they share.
  defp in_one_batch(journal, calls, between \\ fn -> :ok end) do
    :sys.suspend(journal)

    tasks =
      for {call, n} <- Enum.with_index(calls, 1) do
        task = Task.async(fn -> safely(fn -> call.() end) end)
        wait_until(fn -> Process.info(journal, :message_queue_len) == {:message_queue_len, n} end)
        task
      end

    between.()
    :sys.resume(journal)
    Task.await_many(tasks, 15_000)
  end

  @tag capture_log: true
  test "no answer or read reports a record whose sync then fails", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    {:ok, 2} = Journal.append(j, item(2))
    :ok = Journal.settle(j, "id-2", {:parked, "x"})
    break_sync(j)

    results =
      in_one_batch(j, [
        fn -> Journal.append(j, item(3)) end,
        fn -> Journal.append(j, item(3)) end,
        fn -> Journal.append(j, %{item(3) | digest: "other"}) end,
        fn -> Journal.release(j, "id-2") end,
        fn -> Journal.release(j, "id-2") end,
        fn -> Journal.pending(j) end
      ])

    assert {writes, [{:error, :journal_stopped}]} = Enum.split(results, -1)
    assert Enum.all?(writes, &match?({:error, {:sync_failed, _}}, &1))

    await_sync_failure(j)
  end

  @tag capture_log: true
  test "each read waits for the records before it", %{dir: dir} do
    for read <- [:pending, :parked, :stats] do
      dir = Path.join(dir, "#{read}")
      j = start(dir)
      break_sync(j)

      assert [{:error, {:sync_failed, _}}, {:error, :journal_stopped}] =
               in_one_batch(j, [
                 fn -> Journal.append(j, item(1)) end,
                 fn -> apply(Journal, read, [j]) end
               ])

      await_sync_failure(j)
    end
  end

  @tag capture_log: true
  test "a journal that lost its lock writes nothing more and reports no success", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    mark = File.read!(Path.join(dir, "checkin-intake.mark"))
    ref = Process.monitor(j)
    port = :sys.get_state(j).lock_port

    # The append is handled first, then the loss of the lock, and only then
    # would the sync come.
    lose_lock = fn -> send(j, {port, {:exit_status, 1}}) end
    results = in_one_batch(j, [fn -> Journal.append(j, item(2)) end], lose_lock)

    assert results == [{:error, :journal_stopped}]
    assert_receive {:DOWN, ^ref, :process, ^j, {:lock_lost, 1}}, 5_000
    assert File.read!(Path.join(dir, "checkin-intake.mark")) == mark
  end

  # Something in the way of the fence file: a link that leads nowhere.
  defp block_fence(dir),
    do: File.ln_s!(Path.join(dir, "nowhere/x"), Path.join(dir, "checkin-intake.fenced"))

  defp log_info(dir), do: :disk_log.info({Journal, path(dir), :read_write})

  @tag capture_log: true
  test "a damaged file is not replaced before its gap is written down", %{dir: dir} do
    j = start(dir)
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    stop(j)
    # An acknowledged record cut off the end.
    file = path(dir)
    File.write!(file, binary_part(File.read!(file), 0, File.stat!(file).size - 200))
    damaged = File.read!(file)
    block_fence(dir)

    assert {:error, {:journal_open_failed, :fence_not_recorded}} =
             GenServer.start(Journal, dir: dir)

    assert File.read!(file) == damaged

    File.rm!(Path.join(dir, "checkin-intake.fenced"))
    j = start(dir)
    assert %{integrity: :gap, pending: 2} = Journal.stats(j)
    stop(j)
  end

  @tag capture_log: true
  test "a start that fails after opening the log closes it before letting go of the lock",
       %{dir: dir} do
    for _ <- 1..20 do
      File.rm_rf!(dir)
      j = start(dir)
      {:ok, _} = Journal.append(j, item(1))
      stop(j)
      File.rm!(path(dir))
      block_fence(dir)

      assert {:error, {:journal_open_failed, :fence_not_recorded}} =
               GenServer.start(Journal, dir: dir)

      assert log_info(dir) == {:error, :no_such_log}
    end
  end

  @tag capture_log: true
  test "a start waits for the previous owner's log to close", %{dir: dir} do
    j = start(dir)
    {:ok, _} = Journal.append(j, item(1))
    stop(j)

    # A log still open under the name, as just after an owner was killed.
    test = self()

    holder =
      spawn(fn ->
        {:ok, _} =
          :disk_log.open(
            name: {Journal, path(dir), :read_write},
            file: String.to_charlist(path(dir)),
            type: :halt,
            format: :internal
          )

        send(test, :open)
        Process.sleep(300)
      end)

    assert_receive :open, 5_000
    j = start(dir)
    refute Process.alive?(holder)
    assert %{integrity: :ok, pending: 1} = Journal.stats(j)
    stop(j)
  end

  @tag capture_log: true
  test "an emptied mark beside a journal compacted to nothing fences it", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    :ok = Journal.settle(j, "id-1", {:delivered, "c"})
    :ok = Journal.compact(j)
    stop(j)
    File.write!(Path.join(dir, "checkin-intake.mark"), "")

    j = start(dir)
    assert Journal.stats(j).integrity == :gap
    stop(j)
  end

  test "a duplicate sent alongside its first copy is answered after the same sync", %{dir: dir} do
    j = start(dir)
    tasks = for _ <- 1..20, do: Task.async(fn -> Journal.append(j, item(1)) end)
    results = Task.await_many(tasks, 15_000)
    assert Enum.count(results, &(&1 == {:ok, 1})) == 1
    assert Enum.count(results, &(&1 == {:ok, :duplicate, 1})) == 19
    assert length(Journal.pending(j)) == 1
    stop(j)
  end

  test "compaction drops settled items, keeps pending ones and the ordinal high-water mark",
       %{dir: dir} do
    j = start(dir)
    for n <- 1..40, do: {:ok, _} = Journal.append(j, item(n))
    for n <- 1..35, do: :ok = Journal.settle(j, "id-#{n}", {:delivered, "c-#{n}"})
    before = Journal.stats(j).bytes

    assert :ok = Journal.compact(j)
    stats = Journal.stats(j)
    assert stats.bytes < before
    assert stats.pending == 5
    assert stats.settled_held == 0
    assert Enum.map(Journal.pending(j), & &1.ordinal) == [36, 37, 38, 39, 40]
    assert {:ok, 41} = Journal.append(j, item(41))
    assert :ok = Journal.settle(j, "id-36", {:delivered, "c"})
    stop(j)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.ordinal) == [37, 38, 39, 40, 41]
    assert Journal.stats(j).integrity == :ok
    assert {:ok, 42} = Journal.append(j, item(42))
    stop(j)
  end

  test "compacting an empty journal keeps the high-water mark", %{dir: dir} do
    j = start(dir)
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    for n <- 1..3, do: :ok = Journal.settle(j, "id-#{n}", {:delivered, "c"})
    assert :ok = Journal.compact(j)
    stop(j)

    j = start(dir)
    assert Journal.pending(j) == []
    assert {:ok, 4} = Journal.append(j, item(4))
    stop(j)
  end

  test "appends made while a compaction is queued are kept", %{dir: dir} do
    j = start(dir)
    for n <- 1..20, do: {:ok, _} = Journal.append(j, item(n))
    for n <- 1..10, do: :ok = Journal.settle(j, "id-#{n}", {:delivered, "c"})

    tasks =
      [Task.async(fn -> Journal.compact(j) end)] ++
        for n <- 21..40, do: Task.async(fn -> Journal.append(j, item(n)) end)

    results = Task.await_many(tasks, 30_000)
    assert hd(results) == :ok
    assert Enum.all?(tl(results), &match?({:ok, _}, &1))
    stop(j)

    j = start(dir)
    assert length(Journal.pending(j)) == 30
    assert Journal.stats(j).integrity == :ok
    stop(j)
  end

  test "a second journal on the same directory is refused and changes nothing", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))

    Process.flag(:trap_exit, true)

    assert {:error, {:journal_open_failed, :already_owned}} =
             GenServer.start(Journal, dir: dir)

    # The first owner is unaffected.
    assert {:ok, 2} = Journal.append(j, item(2))
    stop(j)

    # Once it has stopped, the directory can be owned again.
    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.ordinal) == [1, 2]
    stop(j)
  end

  @tag capture_log: true
  test "a compaction that cannot finish stops the journal and loses nothing", %{dir: dir} do
    j = start(dir)
    for n <- 1..10, do: {:ok, _} = Journal.append(j, item(n))
    for n <- 1..4, do: :ok = Journal.settle(j, "id-#{n}", {:delivered, "c"})

    # Something sits where the replacement file would be written.
    blocker = path(dir) <> ".compact"
    File.mkdir_p!(blocker)
    File.write!(Path.join(blocker, "x"), "x")

    ref = Process.monitor(j)
    assert {:error, _} = Journal.compact(j)
    assert_receive {:DOWN, ^ref, :process, ^j, {:compaction_failed, _}}, 5_000
    File.rm_rf!(blocker)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.id) == for(n <- 5..10, do: "id-#{n}")
    assert Journal.stats(j).integrity == :ok
    assert {:ok, 11} = Journal.append(j, item(11))
    assert :ok = Journal.compact(j)
    stop(j)
  end

  test "a subscriber gets what is held and then each new item once, in order", %{dir: dir} do
    j = start(dir)
    for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n))
    :ok = Journal.settle(j, "id-2", {:delivered, "c"})

    assert {:ok, held} = Journal.subscribe(j, self())
    assert Enum.map(held, & &1.id) == ["id-1", "id-3"]
    refute_receive {:checkin_intake_accepted, _}, 50

    tasks = for n <- 4..23, do: Task.async(fn -> Journal.append(j, item(n)) end)
    # await_many returns results in task order, even if item 4 reaches the journal later.
    assert [{:ok, item_four_ordinal} | _] = Task.await_many(tasks, 15_000)

    announced =
      for _ <- 4..23 do
        assert_receive {:checkin_intake_accepted, item}, 5_000
        item.ordinal
      end

    assert announced == Enum.to_list(4..23)

    # A duplicate is not announced again.
    assert {:ok, :duplicate, ^item_four_ordinal} = Journal.append(j, item(4))
    refute_receive {:checkin_intake_accepted, _}, 50
    stop(j)
  end

  test "a subscriber that exits is dropped, and a new one takes over", %{dir: dir} do
    j = start(dir)
    test = self()

    first =
      spawn(fn ->
        send(test, {:first_got, Journal.subscribe(j, self())})
        Process.sleep(:infinity)
      end)

    assert_receive {:first_got, {:ok, []}}, 5_000

    # While the first is alive, nobody else may subscribe; it may again.
    assert {:error, :already_subscribed} = Journal.subscribe(j, self())
    ref = Process.monitor(first)
    Process.exit(first, :kill)
    assert_receive {:DOWN, ^ref, :process, ^first, :killed}, 5_000
    {:ok, 1} = Journal.append(j, item(1))
    assert {:ok, [%{id: "id-1"}]} = Journal.subscribe(j, self())
    assert {:ok, [%{id: "id-1"}]} = Journal.subscribe(j, self())
    {:ok, 2} = Journal.append(j, item(2))
    assert_receive {:checkin_intake_accepted, %{id: "id-2"}}, 5_000
    stop(j)
  end

  @tag capture_log: true
  test "a dead subscriber whose exit is not yet known does not keep a new one out", %{dir: dir} do
    j = start(dir)
    {dead, ref} = spawn_monitor(fn -> :ok end)
    assert_receive {:DOWN, ^ref, :process, ^dead, _}, 5_000
    :sys.replace_state(j, &%{&1 | subscriber: {dead, make_ref()}})

    assert {:ok, []} = Journal.subscribe(j, self())
    {:ok, 1} = Journal.append(j, item(1))
    assert_receive {:checkin_intake_accepted, %{id: "id-1"}}, 5_000
    stop(j)
  end

  test "an item settled in the batch that stored it is not announced", %{dir: dir} do
    j = start(dir)
    {:ok, []} = Journal.subscribe(j, self())

    assert [{:ok, 1}, :ok, {:ok, 2}] =
             in_one_batch(j, [
               fn -> Journal.append(j, item(1)) end,
               fn -> Journal.settle(j, "id-1", {:refused, "X"}) end,
               fn -> Journal.append(j, item(2)) end
             ])

    assert_receive {:checkin_intake_accepted, %{id: "id-2"}}, 5_000
    refute_received {:checkin_intake_accepted, _}
    stop(j)
  end

  test "the oldest pending arrival is a released item's own time", %{dir: dir} do
    j = start(dir)
    early = ~U[2026-01-01 00:00:00Z]
    {:ok, 1} = Journal.append(j, item(1, %{received_at: early}))
    {:ok, 2} = Journal.append(j, item(2, %{received_at: ~U[2026-01-02 00:00:00Z]}))
    :ok = Journal.settle(j, "id-1", {:parked, "x"})
    :ok = Journal.release(j, "id-1")
    assert Journal.stats(j).oldest_pending_at == early
    stop(j)
  end

  test "a crash report does not print held payloads", %{dir: dir} do
    j = start(dir)
    {:ok, _} = Journal.append(j, Map.put(item(1), :payload, %{"secret" => "do-not-print-me"}))

    log =
      ExUnit.CaptureLog.capture_log(fn ->
        # An abnormal stop prints the state and the last message.
        :ok = GenServer.stop(j, :simulated_crash)
      end)

    assert log =~ "simulated_crash"
    refute log =~ "do-not-print-me"
  end

  test "a parked item keeps its payload through restart and compaction until it is resolved",
       %{dir: dir} do
    j = start(dir)
    for n <- 1..4, do: {:ok, _} = Journal.append(j, item(n))
    :ok = Journal.settle(j, "id-1", {:delivered, "c"})
    :ok = Journal.settle(j, "id-2", {:parked, "retries_exhausted:TIMEOUT"})
    :ok = Journal.settle(j, "id-3", {:parked, "AGENT_PAUSED"})
    assert {:error, :already_parked} = Journal.settle(j, "id-2", {:parked, "again"})

    check = fn j ->
      assert Enum.map(Journal.pending(j), & &1.id) == ["id-4"]

      assert [
               %{item: %{id: "id-2", payload: p2}, reason: "retries_exhausted:TIMEOUT"},
               %{item: %{id: "id-3"}, reason: "AGENT_PAUSED", parked_at: %DateTime{}}
             ] = Journal.parked(j)

      assert p2 == item(2).payload
      assert %{pending: 1, parked: 2} = Journal.stats(j)
    end

    check.(j)
    :ok = Journal.compact(j)
    check.(j)
    stop(j)

    j = start(dir)
    check.(j)

    # A parked id is still known: other content under it is a conflict.
    assert {:error, :id_conflict} = Journal.append(j, %{item(2) | digest: "other"})

    # Resolving one with a final outcome lets its payload go.
    :ok = Journal.settle(j, "id-2", {:delivered, "found-later"})
    assert {:error, :already_settled} = Journal.settle(j, "id-2", {:refused, "X"})
    assert Enum.map(Journal.parked(j), & &1.item.id) == ["id-3"]
    :ok = Journal.compact(j)
    stop(j)

    j = start(dir)
    assert Enum.map(Journal.parked(j), & &1.item.id) == ["id-3"]
    assert Journal.stats(j).integrity == :ok
    stop(j)
  end

  test "settling an item does not touch a later arrival of its id", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    first = %{id: "id-1", ordinal: 1}
    :ok = Journal.settle(j, first, {:delivered, "c"})
    assert {:error, :already_settled} = Journal.settle(j, first, {:delivered, "c"})
    :ok = Journal.compact(j)
    assert {:error, :unknown_id} = Journal.settle(j, first, {:delivered, "c"})

    {:ok, 2} = Journal.append(j, %{item(1) | digest: "other"})
    assert {:error, :superseded} = Journal.settle(j, first, {:delivered, "c"})
    assert [%{id: "id-1", ordinal: 2}] = Journal.pending(j)
    assert :ok = Journal.settle(j, %{first | ordinal: 2}, {:refused, "X"})
    stop(j)
  end

  test "releasing a parked item makes it pending again and announces it", %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    {:ok, 2} = Journal.append(j, item(2))
    :ok = Journal.settle(j, "id-1", {:parked, "x"})
    assert {:ok, [%{id: "id-2"}]} = Journal.subscribe(j, self())

    assert {:error, :not_parked} = Journal.release(j, "id-2")
    assert {:error, :unknown_id} = Journal.release(j, "nope")
    assert :ok = Journal.release(j, "id-1")
    # Released means arriving again: a new ordinal, behind what is held.
    assert_receive {:checkin_intake_accepted, %{id: "id-1", ordinal: 3}}, 5_000
    assert Enum.map(Journal.pending(j), &{&1.id, &1.ordinal}) == [{"id-2", 2}, {"id-1", 3}]
    assert Journal.parked(j) == []
    assert {:ok, 4} = Journal.append(j, item(4))
    stop(j)

    # The same order is read back after a restart, and after compaction.
    j = start(dir)
    order = [{"id-2", 2}, {"id-1", 3}, {"id-4", 4}]
    assert Enum.map(Journal.pending(j), &{&1.id, &1.ordinal}) == order
    :ok = Journal.compact(j)
    assert Enum.map(Journal.pending(j), &{&1.id, &1.ordinal}) == order
    assert {:ok, 5} = Journal.append(j, item(5))
    stop(j)

    j = start(dir)
    assert Enum.map(Journal.pending(j), & &1.ordinal) == [2, 3, 4, 5]
    assert Journal.parked(j) == []
    stop(j)
  end

  @tag capture_log: true
  test "parking calls racing a failed sync: none reports success, and the payload survives",
       %{dir: dir} do
    j = start(dir)
    {:ok, 1} = Journal.append(j, item(1))
    break_sync(j)

    tasks =
      for _ <- 1..4,
          do: Task.async(fn -> safely(fn -> Journal.settle(j, "id-1", {:parked, "x"}) end) end)

    results = Task.await_many(tasks, 15_000)
    assert Enum.all?(results, &match?({:error, _}, &1))
    refute {:error, :already_parked} in results
    await_sync_failure(j)

    # Pending or parked, as the file has it; held once, with its payload.
    j = start(dir)
    held = Journal.pending(j) ++ Enum.map(Journal.parked(j), & &1.item)
    assert [%{id: "id-1", payload: payload}] = held
    assert payload == item(1).payload
    stop(j)
  end

  test "parked items count toward the bound and can still be resolved inside it", %{dir: dir} do
    j = start(dir, max_bytes: 20_000, reserve_bytes: 0)

    accepted =
      for n <- 1..200, match?({:ok, _}, Journal.append(j, item(n))), do: "id-#{n}"

    for id <- accepted,
        do: assert(:ok = Journal.settle(j, id, {:parked, String.duplicate("r", 256)}))

    assert {:error, :full} = Journal.append(j, item(999))

    for id <- accepted,
        do:
          assert(:ok = Journal.settle(j, id, {:accepted_unassessed, String.duplicate("c", 256)}))

    assert Journal.stats(j).bytes <= 20_000
    assert File.stat!(path(dir)).size <= 20_000
    stop(j)
  end

  test "the directory is 0700 and the journal 0600, also after compaction", %{dir: dir} do
    j = start(dir)
    {:ok, _} = Journal.append(j, item(1))
    assert mode(dir) == 0o700
    assert mode(path(dir)) == 0o600
    :ok = Journal.compact(j)
    assert mode(path(dir)) == 0o600
    stop(j)
  end

  test "stats report the oldest pending arrival", %{dir: dir} do
    j = start(dir)
    assert Journal.stats(j).oldest_pending_at == nil
    t1 = ~U[2026-12-24 02:30:00Z]
    t2 = ~U[2026-12-24 02:31:00Z]
    {:ok, _} = Journal.append(j, item(1, %{received_at: t1}))
    {:ok, _} = Journal.append(j, item(2, %{received_at: t2}))
    assert Journal.stats(j).oldest_pending_at == t1
    :ok = Journal.settle(j, "id-1", {:accepted_unassessed, "c"})
    assert Journal.stats(j).oldest_pending_at == t2
    stop(j)
  end

  test "an unusable directory stops the journal with a named reason", %{dir: dir} do
    File.mkdir_p!(dir)
    blocker = Path.join(dir, "file")
    File.write!(blocker, "x")
    Process.flag(:trap_exit, true)

    assert {:error, {:journal_open_failed, _}} =
             GenServer.start(Journal, dir: Path.join(blocker, "sub"))
  end

  describe "a first start that was cut short" do
    test "a journal file with no records and a mark never written starts as new" do
      dir =
        Path.join(
          System.tmp_dir!(),
          "checkin-intake-firststart-#{System.unique_integer([:positive])}"
        )

      File.mkdir_p!(dir)
      on_exit(fn -> File.rm_rf!(dir) end)
      path = Path.join(dir, "checkin-intake.journal")

      # What is on disk if the process dies after creating both files and
      # before the base record: an open, empty log and an empty mark.
      {:ok, log} =
        :disk_log.open(
          name: make_ref(),
          file: String.to_charlist(path <> ".making"),
          type: :halt,
          format: :internal
        )

      File.cp!(path <> ".making", path)
      :ok = :disk_log.close(log)
      File.rm!(path <> ".making")
      File.write!(Path.join(dir, "checkin-intake.mark"), "")

      {:ok, journal} = GenServer.start(Journal, dir: dir)
      stats = Journal.stats(journal)
      assert stats.integrity == :ok
      refute File.exists?(Path.join(dir, "checkin-intake.fenced"))

      assert {:ok, 1} =
               Journal.append(journal, %{
                 id: "a",
                 key: "k",
                 queue_key: "q",
                 digest: "d",
                 payload: %{}
               })

      GenServer.stop(journal)
    end
  end

  describe "a parked item sent again" do
    defp report(id, payload),
      do: %{id: id, key: "k", queue_key: "q", digest: "d", payload: payload}

    test "arrives again with the new payload, through a kill and compaction", %{dir: dir} do
      j = start(dir)
      {:ok, 1} = Journal.append(j, report("a", "old"))
      {:ok, 2} = Journal.append(j, report("b", "other"))
      [%{received_at: first} | _] = Journal.pending(j)
      :ok = Journal.settle(j, "a", {:parked, "identity_required"})

      assert {:ok, :resubmitted, 3} = Journal.append(j, report("a", "new"))
      # Pending once more, so the same again is an ordinary duplicate.
      assert {:ok, :duplicate, 3} = Journal.append(j, report("a", "newer"))
      assert %{pending: 2, parked: 0, replaced_held: 1} = Journal.stats(j)

      held = fn j -> Enum.map(Journal.pending(j), &{&1.id, &1.ordinal, &1.payload}) end
      expected = [{"b", 2, "other"}, {"a", 3, "new"}]
      assert held.(j) == expected
      kill(j)

      j = start(dir)
      assert held.(j) == expected
      assert List.last(Journal.pending(j)).received_at == first
      assert %{parked: 0, replaced_held: 1, integrity: :ok} = Journal.stats(j)
      :ok = Journal.compact(j)
      assert %{replaced_held: 0, pending: 2} = Journal.stats(j)
      stop(j)

      j = start(dir)
      assert held.(j) == expected
      # A late settlement of the arrival it replaced does not touch it.
      assert {:error, :superseded} = Journal.settle(j, %{id: "a", ordinal: 1}, {:refused, "x"})
      assert :ok = Journal.settle(j, %{id: "a", ordinal: 3}, {:delivered, "cp"})
      assert {:ok, :duplicate, 3} = Journal.append(j, report("a", "newest"))
    end

    test "with other content is still a conflict", %{dir: dir} do
      j = start(dir)
      {:ok, 1} = Journal.append(j, report("a", "old"))
      :ok = Journal.settle(j, "a", {:parked, "x"})
      assert {:error, :id_conflict} = Journal.append(j, %{report("a", "new") | digest: "e"})
      assert %{parked: 1, pending: 0} = Journal.stats(j)
    end
  end

  describe "reserve math, bounds validation, and disk compaction" do
    test "default reserve_bytes is 4 MiB and default max_bytes is 64 MiB", %{dir: dir} do
      assert Journal.default_reserve_bytes() == 4 * 1024 * 1024
      assert Journal.default_max_bytes() == 64 * 1024 * 1024

      j = start(dir)
      stats = Journal.stats(j)
      assert stats.reserve_bytes == 4 * 1024 * 1024
      assert stats.max_bytes == 64 * 1024 * 1024
      stop(j)
    end

    test "invalid bounds fail explicitly and never silently lower reserve_bytes", %{dir: dir} do
      Process.flag(:trap_exit, true)

      for bad_opts <- [
            [max_bytes: 0, reserve_bytes: 0],
            [max_bytes: -1, reserve_bytes: 0],
            [max_bytes: 20_000, reserve_bytes: -1],
            [max_bytes: 20_000, reserve_bytes: 20_000],
            [max_bytes: 20_000, reserve_bytes: 19_000],
            # Small max_bytes with default 4 MiB reserve must fail rather than lowering reserve.
            [max_bytes: 2 * 1024 * 1024]
          ] do
        assert {:error, {:journal_open_failed, {:invalid_bounds, _}}} =
                 GenServer.start(Journal, [dir: dir] ++ bad_opts)
      end
    end

    test "high entry count with worst-case fields and worst-case settlements stays inside max_bytes",
         %{dir: dir} do
      # Large enough for many entries with max-length id/key/queue_key/digest,
      # with reserve_bytes: 0 so per-entry settlement reservation alone must hold.
      max_bytes = 250_000
      j = start(dir, max_bytes: max_bytes, reserve_bytes: 0)

      max_item = fn n ->
        %{
          id: String.pad_leading("#{n}", 128, "i"),
          key: String.pad_leading("#{n}", 200, "k"),
          queue_key: String.pad_leading("#{rem(n, 10)}", 200, "q"),
          digest: String.pad_leading("#{n}", 128, "d"),
          payload: %{"n" => n}
        }
      end

      accepted =
        for n <- 1..300,
            attrs = max_item.(n),
            match?({:ok, _}, Journal.append(j, attrs)),
            do: attrs.id

      assert length(accepted) >= 80
      assert {:error, :full} = Journal.append(j, max_item.(9999))

      park_detail = String.duplicate("p", 256)
      final_detail = String.duplicate("f", 256)

      # Every held entry gets parked (1st worst-case settlement) and then
      # finally settled (2nd worst-case settlement).
      for id <- accepted do
        assert :ok = Journal.settle(j, id, {:parked, park_detail})
        assert :ok = Journal.settle(j, id, {:accepted_unassessed, final_detail})
      end

      stats = Journal.stats(j)
      actual_size = File.stat!(path(dir)).size
      assert stats.pending == 0
      assert stats.parked == 0
      assert stats.bytes <= max_bytes
      assert actual_size <= max_bytes
      assert actual_size == stats.bytes
      stop(j)
    end

    test "large records (>= 65,528 bytes) account for 24-byte OTP disk_log framing exactly",
         %{dir: dir} do
      max_bytes = 300_000
      j = start(dir, max_bytes: max_bytes, reserve_bytes: 0)
      big = %{"response_text" => String.duplicate("a", 70_000)}

      accepted =
        for n <- 1..10,
            match?({:ok, _}, Journal.append(j, item(n, %{payload: big}))),
            do: "id-#{n}"

      assert length(accepted) >= 3
      assert {:error, :full} = Journal.append(j, item(99, %{payload: big}))

      stats = Journal.stats(j)
      actual_before_settle = File.stat!(path(dir)).size
      assert actual_before_settle == stats.bytes

      detail = String.duplicate("r", 256)

      for id <- accepted do
        assert :ok = Journal.settle(j, id, {:parked, detail})
        assert :ok = Journal.settle(j, id, {:accepted_unassessed, detail})
      end

      final_stats = Journal.stats(j)
      actual_after_settle = File.stat!(path(dir)).size
      assert actual_after_settle == final_stats.bytes
      assert actual_after_settle <= max_bytes
      stop(j)
    end

    test "compaction physically reclaims disk space across multi-cycle long-running churn",
         %{dir: dir} do
      j = start(dir)
      big_payload = %{"response_text" => String.duplicate("a", 8_192)}

      # Keep one parked item and one pending item across all churn cycles so
      # compaction must preserve live work while reclaiming settled space.
      {:ok, 1} = Journal.append(j, item(1, %{payload: %{"keep" => "parked"}}))
      :ok = Journal.settle(j, "id-1", {:parked, "keep_me"})

      for cycle <- 1..4 do
        base = cycle * 100

        for i <- 1..30 do
          n = base + i
          {:ok, _} = Journal.append(j, item(n, %{payload: big_payload}))
          :ok = Journal.settle(j, "id-#{n}", {:delivered, "cp-#{n}"})
        end

        before_disk = File.stat!(path(dir)).size
        assert before_disk > 200_000

        assert :ok = Journal.compact(j)

        after_disk = File.stat!(path(dir)).size
        stats = Journal.stats(j)
        # Settled records are physically removed from disk, not merely ignored.
        assert after_disk < div(before_disk, 10)
        assert after_disk == stats.bytes
        assert stats.settled_held == 0
        assert stats.parked == 1
        refute File.exists?(path(dir) <> ".compact")
      end

      stop(j)

      # Reopening after repeated compactions is completely clean.
      j = start(dir)
      stats = Journal.stats(j)
      assert stats.integrity == :ok
      assert stats.repaired == false
      assert stats.parked == 1
      assert [%{item: %{id: "id-1", payload: %{"keep" => "parked"}}}] = Journal.parked(j)
      stop(j)
    end
  end

  describe "oldest_parked_at, export, and clear_fence" do
    test "stats track oldest_parked_at across parking, compaction, restart, and resolution",
         %{dir: dir} do
      j = start(dir)
      assert Journal.stats(j).oldest_parked_at == nil

      {:ok, 1} = Journal.append(j, item(1))
      {:ok, 2} = Journal.append(j, item(2))
      :ok = Journal.settle(j, "id-1", {:parked, "first"})
      Process.sleep(15)
      :ok = Journal.settle(j, "id-2", {:parked, "second"})

      [%{parked_at: t1}, %{parked_at: t2}] = Journal.parked(j)
      assert DateTime.compare(t1, t2) in [:lt, :eq]
      assert Journal.stats(j).oldest_parked_at == t1

      :ok = Journal.compact(j)
      assert Journal.stats(j).oldest_parked_at == t1
      stop(j)

      j = start(dir)
      assert Journal.stats(j).oldest_parked_at == t1
      :ok = Journal.settle(j, "id-1", {:delivered, "cp-1"})
      assert Journal.stats(j).oldest_parked_at == t2
      :ok = Journal.release(j, "id-2")
      assert Journal.stats(j).oldest_parked_at == nil
      stop(j)
    end

    test "export returns bounded, cursor-paginated pending and parked entries without mutating",
         %{dir: dir} do
      j = start(dir)
      for n <- 1..5, do: {:ok, _} = Journal.append(j, item(n))
      :ok = Journal.settle(j, "id-2", {:parked, "AGENT_PAUSED"})
      :ok = Journal.settle(j, "id-3", {:delivered, "cp-3"})
      :ok = Journal.settle(j, "id-4", {:parked, "TIMEOUT"})

      page1 = Journal.export(j, limit: 2)
      assert page1.total_pending == 2
      assert page1.total_parked == 2
      assert page1.has_more == true
      assert page1.next_after_ordinal == 2
      assert Enum.map(page1.entries, &{&1.item.id, &1.status, &1.reason}) == [
               {"id-1", :pending, nil},
               {"id-2", :parked, "AGENT_PAUSED"}
             ]

      page2 = Journal.export(j, limit: 2, after_ordinal: page1.next_after_ordinal)
      assert page2.has_more == false
      assert page2.next_after_ordinal == nil
      assert Enum.map(page2.entries, &{&1.item.id, &1.status, &1.reason}) == [
               {"id-4", :parked, "TIMEOUT"},
               {"id-5", :pending, nil}
             ]

      parked_only = Journal.export(j, status: :parked)
      assert Enum.map(parked_only.entries, & &1.item.id) == ["id-2", "id-4"]

      pending_only = Journal.export(j, status: :pending)
      assert Enum.map(pending_only.entries, & &1.item.id) == ["id-1", "id-5"]

      # Non-mutating: counts and entries are untouched.
      assert %{pending: 2, parked: 2} = Journal.stats(j)
      stop(j)
    end

    test "export enforces per-page byte cap while guaranteeing at least one entry per page",
         %{dir: dir} do
      j = start(dir)
      large = %{"response_text" => String.duplicate("x", 4_000)}
      for n <- 1..3, do: {:ok, _} = Journal.append(j, item(n, %{payload: large}))

      # Tight byte cap smaller than 2 items forces 1 item per page even with limit: 100.
      p1 = Journal.export(j, limit: 100, max_bytes: 5_000)
      assert length(p1.entries) == 1
      assert p1.has_more == true
      assert p1.next_after_ordinal == 1

      # Cap smaller than a single item still emits 1 entry so pagination never stalls.
      p2 = Journal.export(j, limit: 100, max_bytes: 100, after_ordinal: p1.next_after_ordinal)
      assert Enum.map(p2.entries, & &1.item.id) == ["id-2"]
      assert p2.has_more == true
      assert p2.next_after_ordinal == 2

      p3 = Journal.export(j, limit: 100, max_bytes: 100, after_ordinal: p2.next_after_ordinal)
      assert Enum.map(p3.entries, & &1.item.id) == ["id-3"]
      assert p3.has_more == false
      assert p3.next_after_ordinal == nil
      stop(j)
    end

    test "set_draining serializes append refusal inside the journal while allowing idempotent duplicates",
         %{dir: dir} do
      j = start(dir)
      {:ok, 1} = Journal.append(j, item(1))
      {:ok, 2} = Journal.append(j, item(2))
      :ok = Journal.settle(j, "id-2", {:parked, "AGENT_PAUSED"})
      assert :ok = Journal.set_draining(j, true)
      # New items and parked resubmissions are refused while draining.
      assert {:error, :draining} = Journal.append(j, item(3))
      assert {:error, :draining} = Journal.append(j, item(2))
      # Retrying an already-stored item with matching digest returns duplicate,
      # and mismatched content returns id_conflict, without writing to disk.
      assert {:ok, :duplicate, 1} = Journal.append(j, item(1))
      assert {:error, :id_conflict} = Journal.append(j, item(1, %{digest: "other"}))
      # Settlements and reads still work while draining.
      assert :ok = Journal.settle(j, "id-1", {:delivered, "cp-1"})
      assert Journal.pending(j) == []
      stop(j)
    end

    @tag capture_log: true
    test "clear_fence recovers cleanly from corruption, preserves damaged copy and held items, and survives restart",
         %{dir: dir} do
      j = start(dir)
      for n <- 1..25, do: {:ok, _} = Journal.append(j, item(n))
      :ok = Journal.settle(j, "id-1", {:parked, "keep_parked"})
      kill(j)

      # Corrupt the middle of the journal to force a genuine gap + damaged copy.
      file = path(dir)
      size = File.stat!(file).size
      {:ok, io} = :file.open(file, [:read, :write, :binary])
      {:ok, _} = :file.position(io, div(size, 2))
      :ok = :file.write(io, :binary.copy(<<0>>, 700))
      :ok = :file.close(io)

      j = start(dir)
      stats = Journal.stats(j)
      assert stats.integrity == :gap
      damaged_copy = stats.damaged_copy
      assert is_binary(damaged_copy) and File.exists?(damaged_copy)
      surviving_pending = Enum.map(Journal.pending(j), & &1.id)
      surviving_parked = Enum.map(Journal.parked(j), & &1.item.id)
      assert "id-1" in surviving_parked

      log =
        ExUnit.CaptureLog.capture_log(fn ->
          assert {:ok,
                  %{
                    cleared: true,
                    was_fenced: true,
                    damaged_copy_kept: true
                  }} = Journal.clear_fence(j, reason: "inspected damaged copy")
        end)

      assert log =~ "operator cleared fence"
      assert log =~ "inspected damaged copy"
      refute File.exists?(Path.join(dir, "checkin-intake.fenced"))
      # Forensic damaged copy is strictly preserved.
      assert File.exists?(damaged_copy)
      assert Journal.stats(j).integrity == :ok
      assert Enum.map(Journal.pending(j), & &1.id) == surviving_pending
      assert Enum.map(Journal.parked(j), & &1.item.id) == surviving_parked

      # New appends and compaction work again.
      assert {:ok, new_ord} = Journal.append(j, item(99))
      assert :ok = Journal.compact(j)
      # Idempotent when already clear.
      assert {:ok, %{cleared: false, was_fenced: false}} = Journal.clear_fence(j)
      stop(j)

      # Restart-safe: stays clean and does NOT re-fence on reopen.
      j = start(dir)
      assert Journal.stats(j).integrity == :ok
      refute File.exists?(Path.join(dir, "checkin-intake.fenced"))
      assert File.exists?(damaged_copy)
      assert Enum.map(Journal.pending(j), & &1.id) == surviving_pending ++ ["id-99"]
      assert Enum.map(Journal.parked(j), & &1.item.id) == surviving_parked
      assert Enum.any?(Journal.pending(j), &(&1.ordinal == new_ord))
      stop(j)
    end

    @tag capture_log: true
    test "clear_fence recovers from an unreadable mark file across restart", %{dir: dir} do
      j = start(dir)
      {:ok, 1} = Journal.append(j, item(1))
      stop(j)

      File.write!(Path.join(dir, "checkin-intake.mark"), :binary.copy(<<255>>, 24))

      j = start(dir)
      assert Journal.stats(j).integrity == :gap
      assert {:ok, %{cleared: true, was_fenced: true}} = Journal.clear_fence(j)
      assert Journal.stats(j).integrity == :ok
      stop(j)

      j = start(dir)
      assert Journal.stats(j).integrity == :ok
      assert Enum.map(Journal.pending(j), & &1.id) == ["id-1"]
      stop(j)
    end
  end
end
