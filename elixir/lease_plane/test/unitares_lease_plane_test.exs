defmodule UnitaresLeasePlaneTest do
  use ExUnit.Case, async: false

  import ExUnit.CaptureLog
  import LeaseTestHelpers

  alias UnitaresLeasePlane.Application, as: LeasePlaneApplication

  alias UnitaresLeasePlane.{
    AuditOutboxForwarder,
    HandoffServer,
    LeaseHolder,
    LeaseSupervisor,
    Reaper,
    Repo
  }

  setup do
    surface = unique_surface_id("api")
    on_exit(fn -> cleanup_surface(surface) end)
    {:ok, surface: surface}
  end

  defp wait_until(fun, deadline_ms \\ 1_000, step_ms \\ 20)

  defp wait_until(_fun, deadline_ms, _step_ms) when deadline_ms <= 0, do: false

  defp wait_until(fun, deadline_ms, step_ms) do
    if fun.() do
      true
    else
      Process.sleep(step_ms)
      wait_until(fun, deadline_ms - step_ms, step_ms)
    end
  end

  describe "acquire_local_beam/1" do
    test "spawns a holder, persists the row, and indexes by lease_id", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)

      assert lease.surface_id == ctx.surface
      assert lease.holder_kind == "local_beam"
      assert lease.heartbeat_required == false
      assert lease.original_ttl_s == params.ttl_s
      assert lease.earned_status == "provisional"
      assert lease.released_at == nil

      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)
      assert Process.alive?(pid)
      assert ^lease = LeaseHolder.lease(pid)
    end

    test "idempotent on retry from the same holder", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, _lease1, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, _lease2, :idempotent} = UnitaresLeasePlane.acquire_local_beam(params)
    end

    test "held_by_other when a different holder is active", ctx do
      params_a = local_beam_params(ctx.surface)
      params_b = local_beam_params(ctx.surface, holder_agent_uuid: random_uuid())

      assert {:ok, _lease_a, :new} = UnitaresLeasePlane.acquire_local_beam(params_a)

      assert {:error, :held_by_other, %{held_by_uuid: held_uuid}} =
               UnitaresLeasePlane.acquire_local_beam(params_b)

      assert held_uuid == params_a.holder_agent_uuid
    end
  end

  describe "acquire_remote_heartbeat/1" do
    test "releases an expired row inline before acquiring its replacement", ctx do
      params_a = local_beam_params(ctx.surface, holder_agent_uuid: random_uuid())
      params_b = local_beam_params(ctx.surface, holder_agent_uuid: random_uuid())

      assert {:ok, expired, :new} =
               UnitaresLeasePlane.acquire_remote_heartbeat(params_a)

      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "UPDATE lease_plane.surface_leases " <>
          "SET expires_at = now() - interval '1 second' " <>
          "WHERE surface_id = $1 AND released_at IS NULL",
        [ctx.surface]
      )

      assert {:ok, replacement, :new} =
               UnitaresLeasePlane.acquire_remote_heartbeat(params_b)

      assert replacement.lease_id != expired.lease_id
      assert replacement.holder_agent_uuid == params_b.holder_agent_uuid
      assert {:ok, ^replacement} = UnitaresLeasePlane.status(ctx.surface)

      %{rows: rows} =
        Postgrex.query!(
          UnitaresLeasePlane.DB,
          "SELECT lease_id::text, released_at IS NULL, release_reason " <>
            "FROM lease_plane.surface_leases WHERE surface_id = $1",
          [ctx.surface]
        )

      leases = Map.new(rows, fn [lease_id, active, reason] -> {lease_id, {active, reason}} end)

      assert leases == %{
               expired.lease_id => {false, "reaped_remote_ttl"},
               replacement.lease_id => {true, nil}
             }

      %{rows: [[reap_events]]} =
        Postgrex.query!(
          UnitaresLeasePlane.DB,
          "SELECT count(*) FROM lease_plane.lease_plane_events " <>
            "WHERE surface_id = $1 AND event_type = 'reaped_remote_ttl'",
          [ctx.surface]
        )

      assert reap_events == 1
    end
  end

  describe "release/2" do
    test "release via the holder pid stops the GenServer and writes released_at", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      assert :ok = UnitaresLeasePlane.release(lease.lease_id, "normal")
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000

      assert {:ok, nil} = UnitaresLeasePlane.status(ctx.surface)
    end

    test "kill bypasses terminate/2 — reaper covers the abnormal-exit path", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      Process.exit(pid, :kill)
      assert_receive {:DOWN, ^ref, :process, ^pid, :killed}, 1_000

      # Registry cleanup of dead-pid entries is async relative to our :DOWN —
      # poll briefly until it catches up.
      assert wait_until(fn -> LeaseSupervisor.holder_for(lease.lease_id) == :error end)
    end

    test "graceful exit (:shutdown) writes down_local via terminate/2", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      Process.exit(pid, :shutdown)
      assert_receive {:DOWN, ^ref, :process, ^pid, :shutdown}, 1_000

      assert {:ok, nil} = UnitaresLeasePlane.status(ctx.surface)

      # Inspect the closed row directly — query by surface_id so we don't
      # have to round-trip the lease_id through Postgrex's UUID encoder.
      sql =
        "SELECT release_reason FROM lease_plane.surface_leases " <>
          "WHERE surface_id = $1 AND released_at IS NOT NULL " <>
          "ORDER BY released_at DESC LIMIT 1"

      {:ok, %{rows: [[reason]]}} = Postgrex.query(UnitaresLeasePlane.DB, sql, [ctx.surface])
      assert reason == "down_local"
      _ = lease
    end

    test "falls back to Repo.release and returns :not_found when holder exits after handoff",
         ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      assert {:ok, handoff_id} =
               UnitaresLeasePlane.handoff_offer(lease.lease_id, random_uuid(), 45)

      ref = Process.monitor(pid)
      :ok = :sys.suspend(pid)
      # Real handoff closes the old DB row and casts :handoff_released to pid.
      assert :ok = UnitaresLeasePlane.handoff_accept(handoff_id)
      task = Task.async(fn -> UnitaresLeasePlane.release(lease.lease_id, "normal") end)

      assert wait_until(fn ->
               match?({:message_queue_len, n} when n >= 2, Process.info(pid, :message_queue_len))
             end)

      :ok = :sys.resume(pid)

      assert {:error, :not_found} = Task.await(task, 2_000)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000
    end

    test "falls back to Repo.release when holder exits normally while row is still active", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      :ok = :sys.suspend(pid)
      LeaseHolder.handoff_released(pid)
      task = Task.async(fn -> UnitaresLeasePlane.release(lease.lease_id, "normal") end)

      assert wait_until(fn ->
               match?({:message_queue_len, n} when n >= 2, Process.info(pid, :message_queue_len))
             end)

      :ok = :sys.resume(pid)

      assert :ok = Task.await(task, 2_000)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000
      assert {:ok, nil} = UnitaresLeasePlane.status(ctx.surface)
    end

    test "returns {:error, :timeout} cleanly without falling back when holder call times out",
         ctx do
      prev = Elixir.Application.get_env(:lease_plane, :holder_call_timeout_ms)

      restore_timeout = fn ->
        if is_nil(prev),
          do: Elixir.Application.delete_env(:lease_plane, :holder_call_timeout_ms),
          else: Elixir.Application.put_env(:lease_plane, :holder_call_timeout_ms, prev)
      end

      on_exit(restore_timeout)

      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      Elixir.Application.put_env(:lease_plane, :holder_call_timeout_ms, 50)
      :ok = :sys.suspend(pid)

      try do
        assert {:error, :timeout} = UnitaresLeasePlane.release(lease.lease_id, "normal")
        # Must not run fallback Repo.release while the holder is still alive with the call queued.
        assert {:ok, %{lease_id: lease_id}} = UnitaresLeasePlane.status(ctx.surface)
        assert lease_id == lease.lease_id
      after
        restore_timeout.()
        :ok = :sys.resume(pid)
      end

      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 2_000
    end
  end

  describe "renew/1" do
    test "falls back to Repo.renew and returns :not_found when holder exits after handoff", ctx do
      params = local_beam_params(ctx.surface, ttl_s: 60)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      assert {:ok, handoff_id} =
               UnitaresLeasePlane.handoff_offer(lease.lease_id, random_uuid(), 45)

      ref = Process.monitor(pid)
      :ok = :sys.suspend(pid)
      assert :ok = UnitaresLeasePlane.handoff_accept(handoff_id)
      task = Task.async(fn -> UnitaresLeasePlane.renew(lease.lease_id) end)

      assert wait_until(fn ->
               match?({:message_queue_len, n} when n >= 2, Process.info(pid, :message_queue_len))
             end)

      :ok = :sys.resume(pid)

      assert {:error, :not_found} = Task.await(task, 2_000)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000
    end

    test "falls back to Repo.renew when holder exits normally while row is still active", ctx do
      params = local_beam_params(ctx.surface, ttl_s: 60)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      ref = Process.monitor(pid)
      :ok = :sys.suspend(pid)
      LeaseHolder.handoff_released(pid)
      task = Task.async(fn -> UnitaresLeasePlane.renew(lease.lease_id) end)

      assert wait_until(fn ->
               match?({:message_queue_len, n} when n >= 2, Process.info(pid, :message_queue_len))
             end)

      :ok = :sys.resume(pid)

      assert :ok = Task.await(task, 2_000)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}, 1_000
    end

    test "returns {:error, :timeout} cleanly when holder call times out", ctx do
      prev = Elixir.Application.get_env(:lease_plane, :holder_call_timeout_ms)

      restore_timeout = fn ->
        if is_nil(prev),
          do: Elixir.Application.delete_env(:lease_plane, :holder_call_timeout_ms),
          else: Elixir.Application.put_env(:lease_plane, :holder_call_timeout_ms, prev)
      end

      on_exit(restore_timeout)

      params = local_beam_params(ctx.surface, ttl_s: 60)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert {:ok, pid} = LeaseSupervisor.holder_for(lease.lease_id)

      Elixir.Application.put_env(:lease_plane, :holder_call_timeout_ms, 50)
      :ok = :sys.suspend(pid)

      try do
        assert {:error, :timeout} = UnitaresLeasePlane.renew(lease.lease_id)
      after
        restore_timeout.()
        :ok = :sys.resume(pid)
      end

      # Drain the queued renew before release so teardown stays deterministic.
      assert _ = LeaseHolder.lease(pid)
      assert :ok = UnitaresLeasePlane.release(lease.lease_id, "normal")
    end

    test "extends expires_at by original_ttl_s", ctx do
      params = local_beam_params(ctx.surface, ttl_s: 60)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      original_expiry = lease.expires_at

      Process.sleep(1100)
      assert :ok = UnitaresLeasePlane.renew(lease.lease_id)

      {:ok, refreshed} = UnitaresLeasePlane.status(ctx.surface)
      assert DateTime.compare(refreshed.expires_at, original_expiry) == :gt
      assert refreshed.original_ttl_s == 60
    end

    test "renew on a released lease returns :not_found", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      assert :ok = UnitaresLeasePlane.release(lease.lease_id, "normal")
      Process.sleep(50)

      assert {:error, :not_found} = Repo.renew(lease.lease_id)
    end

    test "renew/3 with substrate persists for local_beam-held leases (regression for 2026-05-04 canary)" do
      # Bug caught by canary smoke test post-PR-322: HTTP /v1/lease/acquire
      # always spawns a local_beam holder via acquire_local_beam, so every
      # SDK-emitted resident substrate update hits LeaseSupervisor.holder_for
      # and would dispatch to LeaseHolder.renew/1 — which has no substrate
      # path. The substrate update was silently dropped (200 OK from renew,
      # but DB unchanged). This test pins the fix: when substrate is
      # provided, renew/3 routes through Repo.renew/3 unconditionally.
      #
      # Uses a fresh resident:/ surface (not ctx.surface, which is dialectic:/
      # via the LeaseTestHelpers default) because migration-034's
      # substrate_state_only_on_resident_kind CHECK forbids substrate writes
      # on non-resident leases.
      surface = "resident:/test_elixir_substrate_renew_#{:erlang.unique_integer([:positive])}"
      on_exit(fn -> cleanup_surface(surface) end)

      params = local_beam_params(surface, ttl_s: 60)
      assert {:ok, _lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)

      {:ok, before} = UnitaresLeasePlane.status(surface)
      assert before.substrate_state == nil
      assert before.substrate_state_observed_at == nil

      observed_at = DateTime.utc_now()

      assert :ok =
               UnitaresLeasePlane.renew(
                 before.lease_id,
                 %{
                   "E" => 0.7,
                   "I" => 0.3,
                   "S" => 0.1,
                   "V" => 0.4,
                   "sensor" => %{"status" => "degraded"}
                 },
                 observed_at
               )

      {:ok, after_renew} = UnitaresLeasePlane.status(surface)
      assert after_renew.substrate_state["E"] == 0.7
      assert after_renew.substrate_state["sensor"]["status"] == "degraded"
      assert DateTime.compare(after_renew.substrate_state_observed_at, observed_at) == :eq
    end

    test "renew/3 without substrate keeps fast-path (LeaseHolder.renew unchanged)", ctx do
      # Sibling test to the regression above. Substrate-less renews continue
      # to use the LeaseHolder fast-path so the existing in-process timer
      # logic stays in effect — the fix only re-routes when substrate is
      # provided.
      params = local_beam_params(ctx.surface, ttl_s: 60)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      original_expiry = lease.expires_at

      Process.sleep(1100)
      assert :ok = UnitaresLeasePlane.renew(lease.lease_id)

      {:ok, refreshed} = UnitaresLeasePlane.status(ctx.surface)
      assert DateTime.compare(refreshed.expires_at, original_expiry) == :gt
      # Substrate stays nil — substrate-less renew doesn't write substrate columns.
      assert refreshed.substrate_state == nil
    end

    test "idempotent re-acquire with substrate UPDATEs the existing row (regression for SDK-resident multi-cycle path)" do
      # SDK-based residents (Vigil/Sentinel/Watcher/Chronicler) use run_once
      # which builds a fresh GovernanceClient per cycle. The client's
      # _substrate_lease_cache resets each cycle, so substrate emission
      # always calls acquire — never renew. Pre-fix, idempotent acquire
      # returned the existing row unchanged, so subsequent cycles' substrate
      # observations were silently dropped. Caught 2026-05-04 multi-resident
      # canary debug: Sentinel had a substrate row from cycle 1 stuck while
      # subsequent cycles ran. Fix: idempotent acquire COALESCE-updates
      # substrate columns when caller provided them.

      surface =
        "resident:/test_elixir_idempotent_substrate_#{:erlang.unique_integer([:positive])}"

      on_exit(fn -> cleanup_surface(surface) end)

      params = local_beam_params(surface, ttl_s: 60)

      params_with_substrate_v1 =
        Map.merge(params, %{
          substrate_state: %{
            "E" => 0.5,
            "I" => 0.5,
            "S" => 0.0,
            "V" => 0.05,
            "sensor" => %{"status" => "healthy"}
          },
          substrate_state_observed_at: DateTime.utc_now()
        })

      assert {:ok, lease, :new} =
               UnitaresLeasePlane.acquire_local_beam(params_with_substrate_v1)

      first_observed_at = lease.substrate_state_observed_at
      assert lease.substrate_state["V"] == 0.05

      # Cycle 2: same holder, same surface, NEW substrate values.
      observed_at_2 = DateTime.add(DateTime.utc_now(), 1, :second)

      params_with_substrate_v2 =
        Map.merge(params, %{
          substrate_state: %{
            "E" => 0.7,
            "I" => 0.3,
            "S" => 0.2,
            "V" => 0.15,
            "sensor" => %{"status" => "degraded"}
          },
          substrate_state_observed_at: observed_at_2
        })

      assert {:ok, refreshed, :idempotent} =
               UnitaresLeasePlane.acquire_local_beam(params_with_substrate_v2)

      # New substrate values overwrote the old (THE BUG WAS: refreshed.substrate_state["V"] == 0.05)
      assert refreshed.substrate_state["V"] == 0.15
      assert refreshed.substrate_state["sensor"]["status"] == "degraded"
      # observed_at advanced
      assert DateTime.compare(refreshed.substrate_state_observed_at, first_observed_at) == :gt

      # SELECT confirms the row in DB matches the response (not a phantom in-memory update)
      {:ok, from_db} = UnitaresLeasePlane.status(surface)
      assert from_db.substrate_state["V"] == 0.15
    end

    test "idempotent re-acquire WITHOUT substrate is unchanged (legacy callers preserved)" do
      surface =
        "resident:/test_elixir_idempotent_no_substrate_#{:erlang.unique_integer([:positive])}"

      on_exit(fn -> cleanup_surface(surface) end)

      params = local_beam_params(surface, ttl_s: 60)
      assert {:ok, _lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)

      # Re-acquire WITHOUT substrate fields — must take the legacy idempotent
      # path that returns the existing row unchanged (no UPDATE, no observable
      # behavior change for callers that never used substrate).
      assert {:ok, refreshed, :idempotent} = UnitaresLeasePlane.acquire_local_beam(params)
      assert refreshed.substrate_state == nil
      assert refreshed.substrate_state_observed_at == nil
    end

    test "update_substrate_on_idempotent release race preserves verified principal from acquire params" do
      rand = :crypto.strong_rand_bytes(6) |> Base.encode16(case: :lower)
      surface = "resident:/test_elixir_race_principal_#{rand}"
      on_exit(fn -> cleanup_surface(surface) end)

      holder = random_uuid()
      observed_at = DateTime.utc_now() |> DateTime.truncate(:second)
      substrate = %{"sensor" => %{"status" => "healthy"}}

      # Seed an issuerless pre-084 row and release it to simulate a reaper race
      # occurring between maybe_existing_active and the idempotent UPDATE.
      assert {:ok, existing, :new} =
               Repo.acquire(%{
                 surface_id: surface,
                 holder_agent_uuid: holder,
                 holder_class: "process_instance",
                 holder_kind: "remote_heartbeat",
                 ttl_s: 60
               })

      assert existing.holder_issuer == nil
      assert existing.holder_subject == nil
      assert :ok = Repo.release(existing.lease_id, "reaped_remote_ttl")

      attested_p = %{
        surface_id: surface,
        holder_agent_uuid: holder,
        holder_issuer: "operator-a",
        holder_subject: holder,
        holder_class: "process_instance",
        holder_kind: "remote_heartbeat",
        ttl_s: 60,
        substrate_state: substrate,
        substrate_state_observed_at: observed_at
      }

      assert {:ok, {:ok, {:ok, replacement, :new}}} =
               Postgrex.transaction(UnitaresLeasePlane.DB, fn conn ->
                 Repo.update_substrate_on_idempotent(
                   conn,
                   attested_p,
                   existing,
                   substrate,
                   observed_at
                 )
               end)

      assert replacement.lease_id != existing.lease_id
      assert replacement.holder_issuer == "operator-a"
      assert replacement.holder_subject == holder
      assert replacement.substrate_state == substrate

      assert {:ok, persisted} = UnitaresLeasePlane.status(surface)
      assert persisted.lease_id == replacement.lease_id
      assert persisted.holder_issuer == "operator-a"
      assert persisted.holder_subject == holder

      # Converse: if an attested lease is released before an unauthenticated
      # fallback retry updates substrate, the replacement row stays unattested.
      assert :ok = Repo.release(replacement.lease_id, "reaped_remote_ttl")

      unattested_p = %{
        surface_id: surface,
        holder_agent_uuid: holder,
        holder_class: "process_instance",
        holder_kind: "remote_heartbeat",
        ttl_s: 60,
        substrate_state: substrate,
        substrate_state_observed_at: observed_at
      }

      assert {:ok, {:ok, {:ok, unattested_replacement, :new}}} =
               Postgrex.transaction(UnitaresLeasePlane.DB, fn conn ->
                 Repo.update_substrate_on_idempotent(
                   conn,
                   unattested_p,
                   replacement,
                   substrate,
                   observed_at
                 )
               end)

      assert unattested_replacement.lease_id != replacement.lease_id
      assert unattested_replacement.holder_issuer == nil
      assert unattested_replacement.holder_subject == nil
    end
  end

  describe "handoff" do
    test "offer and accept transfer active lease to a remote-heartbeat holder", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      to_holder = random_uuid()

      assert {:ok, handoff_id} = UnitaresLeasePlane.handoff_offer(lease.lease_id, to_holder, 45)
      assert :ok = UnitaresLeasePlane.handoff_accept(handoff_id)

      assert {:ok, transferred} = UnitaresLeasePlane.status(ctx.surface)
      assert transferred.lease_id != lease.lease_id
      assert transferred.holder_agent_uuid == to_holder
      assert transferred.holder_kind == "remote_heartbeat"
      assert transferred.heartbeat_required == true
      assert transferred.original_ttl_s == 45

      sql =
        "SELECT release_reason FROM lease_plane.surface_leases " <>
          "WHERE lease_id = $1 AND released_at IS NOT NULL"

      {:ok, %{rows: [[reason]]}} =
        Postgrex.query(UnitaresLeasePlane.DB, sql, [uuid_to_binary(lease.lease_id)])

      assert reason == "handoff"
    end

    test "unknown handoff returns not_found" do
      assert {:error, :not_found} = UnitaresLeasePlane.handoff_accept(random_uuid())
    end

    test "a malformed recipient is refused at offer and pending offers survive", ctx do
      assert {:ok, lease, :new} =
               UnitaresLeasePlane.acquire_local_beam(local_beam_params(ctx.surface))

      assert {:ok, good_id} =
               UnitaresLeasePlane.handoff_offer(lease.lease_id, random_uuid(), 45)

      server = Process.whereis(HandoffServer)

      for bad <- ["not-a-uuid", "", "abcdefghijklmnop", String.duplicate("z", 36), <<0::128>>] do
        assert {:error, :invalid_recipient} =
                 UnitaresLeasePlane.handoff_offer(lease.lease_id, bad, 45)
      end

      assert Process.whereis(HandoffServer) == server
      assert :ok = UnitaresLeasePlane.handoff_accept(good_id)
    end

    test "a malformed lease id is not_found at offer and does not stop the server" do
      server = Process.whereis(HandoffServer)

      assert {:error, :not_found} =
               UnitaresLeasePlane.handoff_offer("not-a-uuid", random_uuid(), 45)

      assert Process.whereis(HandoffServer) == server
    end
  end

  describe "reaper" do
    test "releases expired remote heartbeat leases with reaped_remote_ttl", ctx do
      params = local_beam_params(ctx.surface, ttl_s: 1)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_remote_heartbeat(params)

      Process.sleep(1100)
      assert {:ok, %{reaped: reaped}} = Reaper.perform(%{limit: 100})
      assert reaped >= 1
      assert {:ok, nil} = UnitaresLeasePlane.status(ctx.surface)

      sql =
        "SELECT release_reason FROM lease_plane.surface_leases " <>
          "WHERE lease_id = $1 AND released_at IS NOT NULL"

      {:ok, %{rows: [[reason]]}} =
        Postgrex.query(UnitaresLeasePlane.DB, sql, [uuid_to_binary(lease.lease_id)])

      assert reason == "reaped_remote_ttl"
    end
  end

  describe "audit outbox forwarder" do
    test "projects lease events into audit.tool_usage and marks them forwarded", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, _lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)

      event_id = acquire_event_id(ctx.surface)

      assert {:ok, %{forwarded: 1, failed: 0}} =
               AuditOutboxForwarder.perform(%{limit: 10, surface_id: ctx.surface})

      sql = """
      SELECT tool_name, payload->>'surface_id'
      FROM audit.tool_usage
      WHERE payload->>'lease_event_id' = $1
      """

      {:ok, %{rows: [["lease.acquire", surface_id]]}} =
        Postgrex.query(UnitaresLeasePlane.DB, sql, [event_id])

      assert surface_id == ctx.surface

      {:ok, %{rows: [[forwarded_at]]}} =
        Postgrex.query(
          UnitaresLeasePlane.DB,
          "SELECT forwarded_at FROM lease_plane.lease_plane_events WHERE event_id = $1",
          [uuid_to_binary(event_id)]
        )

      assert %DateTime{} = forwarded_at
    end

    test "§7.2.8 contract — top-level keys present, surface_id un-encoded, §6.1 LIKE works",
         ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, _lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)
      event_id = acquire_event_id(ctx.surface)

      assert {:ok, %{forwarded: 1, failed: 0}} =
               AuditOutboxForwarder.perform(%{limit: 10, surface_id: ctx.surface})

      {:ok, %{rows: [[payload]]}} =
        Postgrex.query(
          UnitaresLeasePlane.DB,
          "SELECT payload FROM audit.tool_usage WHERE payload->>'lease_event_id' = $1",
          [event_id]
        )

      for key <- ~w(surface_id surface_kind lease_id lease_event_id
                     holder_agent_uuid holder_class advisory_mode earned_status) do
        assert Map.has_key?(payload, key),
               "§7.2.8: payload missing top-level key '#{key}'"
      end

      assert payload["surface_id"] == ctx.surface

      refute String.contains?(payload["surface_id"], "%"),
             "§7.2.8: surface_id must not be percent-encoded in audit payload"

      [expected_kind, _] = String.split(ctx.surface, ":", parts: 2)
      assert payload["surface_kind"] == expected_kind

      {:ok, %{rows: [[1]]}} =
        Postgrex.query(
          UnitaresLeasePlane.DB,
          "SELECT 1 FROM audit.tool_usage " <>
            "WHERE payload->>'lease_event_id' = $1 " <>
            "AND payload->>'surface_id' LIKE $2",
          [event_id, expected_kind <> ":%"]
        )
    end
  end

  describe "audit outbox selection ordering" do
    # Regression: 2026-06 partition-gap wedge. 2,199 permanently-failing rows
    # at the head of ORDER BY ts ASC monopolized every LIMIT-100 batch for 11
    # days — zero forwards. Selection now orders by forward_attempts ASC
    # first, so failing rows sink behind fresh work but are still retried
    # once fresher rows drain (self-healing after the underlying repair, no
    # parked/dead-letter state).
    test "failing rows do not head-of-line block fresh rows", ctx do
      insert_event = fn ts_offset_s, attempts ->
        %{rows: [[event_id]]} =
          Postgrex.query!(
            UnitaresLeasePlane.DB,
            """
            INSERT INTO lease_plane.lease_plane_events
              (ts, event_type, surface_id, surface_kind, advisory_mode,
               payload, forward_attempts)
            VALUES (now() - make_interval(secs => $1), 'acquire', $2,
                    'dialectic', true, '{}'::jsonb, $3)
            RETURNING event_id::text
            """,
            [ts_offset_s, ctx.surface, attempts]
          )

        event_id
      end

      poison_old = insert_event.(300, 7)
      poison_older = insert_event.(600, 7)
      fresh = insert_event.(30, 0)

      # A batch smaller than the backlog must pick the fresh row first, even
      # though both poison rows are older.
      assert {:ok, [first]} = Repo.unforwarded_events(1, surface_id: ctx.surface)
      assert first.event_id == fresh

      # Failing rows are deprioritized, not dropped: a batch large enough for
      # everything still includes them, oldest-first within the same attempt
      # count.
      assert {:ok, events} = Repo.unforwarded_events(10, surface_id: ctx.surface)
      assert Enum.map(events, & &1.event_id) == [fresh, poison_older, poison_old]
    end
  end

  describe "status/1" do
    test "returns nil for unknown surface" do
      assert {:ok, nil} = UnitaresLeasePlane.status("test:elixir/never-acquired")
    end

    test "returns the active lease record", ctx do
      params = local_beam_params(ctx.surface)
      assert {:ok, lease, :new} = UnitaresLeasePlane.acquire_local_beam(params)

      {:ok, fetched} = UnitaresLeasePlane.status(ctx.surface)
      assert fetched.lease_id == lease.lease_id
      assert fetched.holder_agent_uuid == lease.holder_agent_uuid
      assert fetched.earned_status == "provisional"
    end
  end

  describe "Application.postgrex_opts/0" do
    test "defaults prod pool_size to 8 with CoDel queue tuning and honours LEASE_PLANE_DB_POOL_SIZE" do
      prod_config = Config.Reader.read!(Path.expand("config/config.exs", File.cwd!()), env: :prod)
      assert prod_config[:lease_plane][:pool_size] == 8

      prev_env = System.get_env("LEASE_PLANE_DB_POOL_SIZE")
      prev_pool = Elixir.Application.get_env(:lease_plane, :pool_size)

      on_exit(fn ->
        if is_nil(prev_env),
          do: System.delete_env("LEASE_PLANE_DB_POOL_SIZE"),
          else: System.put_env("LEASE_PLANE_DB_POOL_SIZE", prev_env)

        if is_nil(prev_pool),
          do: Elixir.Application.delete_env(:lease_plane, :pool_size),
          else: Elixir.Application.put_env(:lease_plane, :pool_size, prev_pool)
      end)

      System.delete_env("LEASE_PLANE_DB_POOL_SIZE")
      Elixir.Application.delete_env(:lease_plane, :pool_size)

      opts = LeasePlaneApplication.postgrex_opts()
      assert Keyword.fetch!(opts, :pool_size) == 8
      assert Keyword.fetch!(opts, :queue_target) == 250
      assert Keyword.fetch!(opts, :queue_interval) == 2_000

      System.put_env("LEASE_PLANE_DB_POOL_SIZE", "12")
      assert Keyword.fetch!(LeasePlaneApplication.postgrex_opts(), :pool_size) == 12

      System.put_env("LEASE_PLANE_DB_POOL_SIZE", "not-a-number")

      log =
        capture_log(fn ->
          assert Keyword.fetch!(LeasePlaneApplication.postgrex_opts(), :pool_size) == 8
        end)

      assert log =~ "LEASE_PLANE_DB_POOL_SIZE"
    end
  end

  defp acquire_event_id(surface_id) do
    {:ok, %{rows: [[event_id]]}} =
      Postgrex.query(
        UnitaresLeasePlane.DB,
        "SELECT event_id::text FROM lease_plane.lease_plane_events WHERE surface_id = $1 AND event_type = 'acquire' ORDER BY ts DESC LIMIT 1",
        [surface_id]
      )

    event_id
  end

  defp uuid_to_binary(
         <<a::binary-size(8), "-", b::binary-size(4), "-", c::binary-size(4), "-",
           d::binary-size(4), "-", e::binary-size(12)>>
       ) do
    Base.decode16!(a <> b <> c <> d <> e, case: :mixed)
  end
end
