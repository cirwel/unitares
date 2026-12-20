defmodule UnitaresLeasePlane.DialecticLivenessTest do
  @moduledoc """
  Tests for the per-session liveness layer (dialectic-on-BEAM Slice 2): the
  reconciler starts a watcher per active session, and a watcher whose session is
  stuck past the hard timeout fails it via the saga path — but only when the
  `:dialectic_beam_liveness` flag is enabled.
  """
  use ExUnit.Case, async: false

  alias UnitaresLeasePlane.{
    DialecticLiveness,
    DialecticLivenessSupervisor,
    DialecticLivenessReconciler,
    DialecticSaga,
    DB
  }

  import LeaseTestHelpers

  setup do
    prior = Application.get_env(:lease_plane, :dialectic_beam_liveness, false)
    on_exit(fn -> Application.put_env(:lease_plane, :dialectic_beam_liveness, prior) end)
    :ok
  end

  defp session_status(session_id) do
    %{rows: [[status]]} =
      Postgrex.query!(DB, "SELECT status FROM core.dialectic_sessions WHERE session_id = $1", [
        session_id
      ])

    status
  end

  defp resolution(session_id) do
    %{rows: [[json]]} =
      Postgrex.query!(
        DB,
        "SELECT resolution_json FROM core.dialectic_sessions WHERE session_id = $1",
        [session_id]
      )

    json
  end

  defp wait_until(fun, tries \\ 50) do
    cond do
      fun.() ->
        :ok

      tries <= 0 ->
        :timeout

      true ->
        Process.sleep(20)
        wait_until(fun, tries - 1)
    end
  end

  test "reconciler starts a watcher for an active session" do
    session_id = insert_dialectic_session()
    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    assert {:ok, %{}} = DialecticLivenessReconciler.perform(%{})
    # A watcher process now exists for the session.
    assert :gone != DialecticLiveness.snapshot(session_id)
    # ensure_started is idempotent.
    assert :already_started = DialecticLivenessSupervisor.ensure_started(session_id)
  end

  test "watcher fails a stuck session when acting is enabled" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)
    session_id = insert_dialectic_session(reviewer_agent_id: "rev-1")
    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    # hard_timeout_s: 0 -> any age is "stuck"; initial_check_ms: 0 -> act now.
    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)
  end

  test "watcher does NOT write when acting is disabled (default)" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, false)
    session_id = insert_dialectic_session(reviewer_agent_id: "rev-1")
    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    # Give the timer a chance to fire; the session must remain active.
    Process.sleep(120)
    assert session_status(session_id) == "active"
    # The watcher reports stuck in its snapshot even though it didn't act.
    snap = DialecticLiveness.snapshot(session_id)
    assert snap != :gone and snap.stuck == true
  end

  test "watcher self-terminates when the session is already terminal" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)
    session_id = insert_dialectic_session(status: "resolved", phase: "resolved")
    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> DialecticLiveness.snapshot(session_id) == :gone end)
    # Untouched: it was already resolved before the watcher ran.
    assert session_status(session_id) == "resolved"
  end

  test "a message after the liveness read refuses the stale reap" do
    session_id =
      insert_dialectic_session(paused_agent_id: "p", reviewer_agent_id: "r")

    on_exit(fn -> cleanup_dialectic_session(session_id) end)
    assert {:ok, info} = DialecticSaga.get_session_liveness(session_id)

    Postgrex.query!(
      DB,
      "UPDATE core.dialectic_sessions SET transcript_revision = transcript_revision + 1, updated_at = now() WHERE session_id = $1",
      [session_id]
    )

    assert {:error, :session_revision_mismatch} =
             DialecticSaga.resolve(%{
               session_id: session_id,
               paused_agent_id: info.paused_agent_id,
               reviewer_agent_id: info.reviewer_agent_id,
               resolution_payload: %{"action" => "failed", "reason" => "liveness_timeout"},
               status: "failed",
               expected_phase: info.phase,
               expected_transcript_revision: info.transcript_revision,
               expected_awaiting_facilitation: info.awaiting_facilitation
             })

    assert session_status(session_id) == "active"
  end

  test "a facilitation request after the liveness read refuses the stale reap" do
    session_id =
      insert_dialectic_session(
        paused_agent_id: "p",
        reviewer_agent_id: "r",
        awaiting_facilitation: false
      )

    on_exit(fn -> cleanup_dialectic_session(session_id) end)
    assert {:ok, info} = DialecticSaga.get_session_liveness(session_id)

    Postgrex.query!(
      DB,
      "UPDATE core.dialectic_sessions SET awaiting_facilitation = true WHERE session_id = $1",
      [session_id]
    )

    assert {:error, :session_facilitation_mismatch} =
             DialecticSaga.resolve(%{
               session_id: session_id,
               paused_agent_id: info.paused_agent_id,
               reviewer_agent_id: info.reviewer_agent_id,
               resolution_payload: %{"action" => "failed", "reason" => "liveness_timeout"},
               status: "failed",
               expected_phase: info.phase,
               expected_transcript_revision: info.transcript_revision,
               expected_awaiting_facilitation: info.awaiting_facilitation
             })

    assert session_status(session_id) == "active"
  end

  test "same-state activity after the liveness read refuses the stale reap" do
    session_id =
      insert_dialectic_session(paused_agent_id: "p", reviewer_agent_id: "r")

    on_exit(fn -> cleanup_dialectic_session(session_id) end)
    assert {:ok, info} = DialecticSaga.get_session_liveness(session_id)

    Postgrex.query!(
      DB,
      "UPDATE core.dialectic_sessions SET updated_at = updated_at + interval '1 second' WHERE session_id = $1",
      [session_id]
    )

    assert {:error, :session_activity_mismatch} =
             DialecticSaga.resolve(%{
               session_id: session_id,
               paused_agent_id: info.paused_agent_id,
               reviewer_agent_id: info.reviewer_agent_id,
               resolution_payload: %{"action" => "failed", "reason" => "liveness_timeout"},
               status: "failed",
               expected_phase: info.phase,
               expected_transcript_revision: info.transcript_revision,
               expected_awaiting_facilitation: info.awaiting_facilitation,
               expected_updated_at: info.updated_at
             })

    assert session_status(session_id) == "active"
  end

  test "watcher stays alive when activity makes its reap stale" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)

    session_id =
      insert_dialectic_session(paused_agent_id: "p", reviewer_agent_id: "r")

    on_exit(fn ->
      case Registry.lookup(
             UnitaresLeasePlane.DialecticLivenessRegistry,
             session_id
           ) do
        [{pid, _}] ->
          :ok =
            DynamicSupervisor.terminate_child(
              UnitaresLeasePlane.DialecticLivenessSupervisor,
              pid
            )

        [] ->
          :ok
      end

      :ok =
        wait_until(fn ->
          Registry.lookup(
            UnitaresLeasePlane.DialecticLivenessRegistry,
            session_id
          ) == []
        end)

      cleanup_dialectic_session(session_id)
    end)

    parent = self()

    locker =
      Task.async(fn ->
        Postgrex.transaction(DB, fn conn ->
          Postgrex.query!(
            conn,
            "SELECT session_id FROM core.dialectic_sessions WHERE session_id = $1 FOR UPDATE",
            [session_id]
          )

          send(parent, :liveness_row_locked)

          receive do
            :advance_activity ->
              Postgrex.query!(
                conn,
                "UPDATE core.dialectic_sessions SET updated_at = updated_at + interval '1 second' WHERE session_id = $1",
                [session_id]
              )
          after
            2_000 -> raise "timed out waiting to advance liveness activity"
          end
        end)
      end)

    assert_receive :liveness_row_locked, 1_000

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 10_000
      )

    # The watcher reads the old committed frontier, then blocks trying to lock
    # the row for its claim. Commit newer activity underneath that decision.
    Process.sleep(50)
    send(locker.pid, :advance_activity)
    assert {:ok, _} = Task.await(locker, 2_000)
    Process.sleep(100)

    assert session_status(session_id) == "active"
    assert :gone != DialecticLiveness.snapshot(session_id)
  end

  # The reap row is the only artifact that outlives the session. When it said
  # only `liveness_timeout`, every reader reconstructed "the agent walked away"
  # — while the record showed 25 of 26 swept sessions carrying a standing
  # reviewer rejection, all of them stalled on a human step that never came.
  test "a facilitation reap records that it was awaiting a human, and claims no verdict" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)

    session_id =
      insert_dialectic_session(reviewer_agent_id: "rev-1", awaiting_facilitation: true)

    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)

    res = resolution(session_id)
    # unchanged for existing readers
    assert res["action"] == "failed"
    assert res["reason"] == "liveness_timeout"
    # additive context
    assert res["awaiting_facilitation"] == true
    assert res["swept_by"] == "beam_liveness"
    assert res["phase"] == "synthesis"
    assert is_integer(res["inactive_seconds"])
    assert res["note"] =~ "awaiting human facilitation"
    # the sweeper does not read the transcript, so it must not assert a verdict
    assert res["note"] =~ "NOT a reviewer verdict"
  end

  test "an ordinary inactivity reap is distinguishable from a facilitation reap" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)

    session_id =
      insert_dialectic_session(reviewer_agent_id: "rev-1", awaiting_facilitation: false)

    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)

    res = resolution(session_id)
    assert res["awaiting_facilitation"] == false
    refute res["note"] =~ "awaiting human facilitation"
    assert res["note"] =~ "NOT a reviewer verdict"
  end

  # The condition this came from: a sweeper may CARRY a verdict already recorded
  # in the transcript, never form one. And it may not terminate on it — silence
  # after a rejection usually means the agent's session ended, not that it
  # assented.
  test "a reap carries a standing reviewer rejection without terminating on it" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)

    session_id =
      insert_dialectic_session(reviewer_agent_id: "rev-1", awaiting_facilitation: true)

    on_exit(fn -> cleanup_dialectic_session(session_id) end)
    insert_dialectic_message(session_id, "rev-1", "synthesis", agrees: false)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)

    res = resolution(session_id)
    assert res["standing_verdict"] == "reject"
    assert is_integer(res["verdict_message_id"])
    # nobody replied after the rejection — must NOT be recorded as acceptance
    assert res["verdict_acceptance"] == "no_reply"
    # the sweep ended it, not the verdict
    assert res["termination_basis"] == "liveness_sweep"
    assert res["reason"] == "liveness_timeout"
    assert res["note"] =~ "rejection was standing"
  end

  test "a paused-agent reply after the rejection is recorded as accepted or contested" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)

    session_id =
      insert_dialectic_session(
        paused_agent_id: "paused-1",
        reviewer_agent_id: "rev-1",
        awaiting_facilitation: true
      )

    on_exit(fn -> cleanup_dialectic_session(session_id) end)
    insert_dialectic_message(session_id, "rev-1", "synthesis", agrees: false)
    insert_dialectic_message(session_id, "paused-1", "synthesis", agrees: true)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)

    res = resolution(session_id)
    assert res["standing_verdict"] == "reject"
    assert res["verdict_acceptance"] == "accepted"
    # accepted is an OBSERVATION; it still must not resolve the session
    assert res["action"] == "failed"
  end

  test "a session with no rejection records no verdict to carry" do
    Application.put_env(:lease_plane, :dialectic_beam_liveness, true)
    session_id = insert_dialectic_session(reviewer_agent_id: "rev-1")
    on_exit(fn -> cleanup_dialectic_session(session_id) end)

    :started =
      DialecticLivenessSupervisor.ensure_started(session_id,
        hard_timeout_s: 0,
        initial_check_ms: 0,
        check_interval_ms: 50
      )

    assert :ok = wait_until(fn -> session_status(session_id) == "failed" end)

    res = resolution(session_id)
    assert res["standing_verdict"] == "none"
    assert res["verdict_message_id"] == nil
    assert res["verdict_acceptance"] == "not_applicable"
    refute res["note"] =~ "rejection was standing"
  end

  describe "snapshot/1 exit races" do
    test "returns :gone when a live watcher stops normally while :snapshot is queued" do
      session_id = insert_dialectic_session(status: "resolved", phase: "resolved")
      on_exit(fn -> cleanup_dialectic_session(session_id) end)

      :started =
        DialecticLivenessSupervisor.ensure_started(session_id,
          hard_timeout_s: 0,
          initial_check_ms: 60_000,
          check_interval_ms: 60_000
        )

      [{pid, _}] = Registry.lookup(UnitaresLeasePlane.DialecticLivenessRegistry, session_id)
      ref = Process.monitor(pid)

      # Suspend the watcher, queue :check ahead of :snapshot, then resume so
      # the GenServer returns {:stop, :normal, state} before replying to :snapshot.
      :ok = :sys.suspend(pid)
      send(pid, :check)
      task = Task.async(fn -> DialecticLiveness.snapshot(session_id) end)

      assert :ok =
               wait_until(fn ->
                 match?(
                   {:message_queue_len, n} when n >= 2,
                   Process.info(pid, :message_queue_len)
                 )
               end)

      :ok = :sys.resume(pid)

      assert :gone == Task.await(task, 2_000)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000
    end

    for {label, reason} <- [
          {"normal", :normal},
          {"shutdown", :shutdown},
          {"shutdown tuple", {:shutdown, :supervisor_stop}}
        ] do
      test "returns :gone when registered process exits with #{label} during :snapshot" do
        session_id = "test_elixir_snapshot_exit_#{System.unique_integer([:positive])}"
        parent = self()
        exit_reason = unquote(Macro.escape(reason))

        pid =
          spawn(fn ->
            {:ok, _} =
              Registry.register(UnitaresLeasePlane.DialecticLivenessRegistry, session_id, nil)

            send(parent, {:registered, self()})

            receive do
              {:"$gen_call", _from, :snapshot} -> exit(exit_reason)
            end
          end)

        ref = Process.monitor(pid)
        assert_receive {:registered, ^pid}, 1_000

        assert :gone == DialecticLiveness.snapshot(session_id)
        assert_receive {:DOWN, ^ref, :process, ^pid, ^exit_reason}, 1_000
      end
    end

    test "returns :gone on a stale/already-exited pid (:noproc) and unknown session" do
      # spawn_monitor is atomic: a separate spawn + Process.monitor lets the
      # process exit first, and the DOWN then carries :noproc, not :normal.
      {pid, ref} = spawn_monitor(fn -> :ok end)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000

      assert :gone == DialecticLiveness.snapshot_pid(pid)

      assert :gone ==
               DialecticLiveness.snapshot(
                 "test_elixir_missing_#{System.unique_integer([:positive])}"
               )
    end

    test "does not swallow abnormal crash exits during :snapshot" do
      session_id = "test_elixir_snapshot_crash_#{System.unique_integer([:positive])}"
      parent = self()

      pid =
        spawn(fn ->
          {:ok, _} =
            Registry.register(UnitaresLeasePlane.DialecticLivenessRegistry, session_id, nil)

          send(parent, {:registered, self()})

          receive do
            {:"$gen_call", _from, :snapshot} -> exit(:unexpected_boom)
          end
        end)

      ref = Process.monitor(pid)
      assert_receive {:registered, ^pid}, 1_000

      assert {:unexpected_boom, {GenServer, :call, [^pid, :snapshot | _]}} =
               catch_exit(DialecticLiveness.snapshot(session_id))

      assert_receive {:DOWN, ^ref, :process, ^pid, :unexpected_boom}, 1_000
    end
  end
end
