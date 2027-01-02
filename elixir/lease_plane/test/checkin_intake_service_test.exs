defmodule UnitaresLeasePlane.CheckinIntakeServiceTest do
  @moduledoc """
  The intake as a whole: the switch, the route, the health report, and
  what the lease plane does when the intake fails (exit checks 5 and 6 of
  `docs/proposals/active/checkin-intake-on-beam-v0.md`).
  """

  use ExUnit.Case, async: false
  import Plug.Test
  import Plug.Conn
  import ExUnit.CaptureLog

  alias UnitaresLeasePlane.{CheckinIntake, HTTPRouter}
  alias UnitaresLeasePlane.CheckinIntake.Journal

  @opts HTTPRouter.init([])
  @bearer "test-bearer-token-do-not-use-in-prod"
  @env_keys [
    :checkin_intake_enabled,
    :checkin_intake_observe,
    :checkin_intake_draining,
    :checkin_intake_dir,
    :checkin_intake_start_error,
    :checkin_intake_max_arguments_bytes,
    :checkin_intake_drain_timeout_ms,
    :checkin_intake_parked_escalation_seconds,
    :checkin_intake_max_bytes,
    :checkin_intake_reserve_bytes
  ]

  setup do
    Application.put_env(:lease_plane, :bearer_token, @bearer)
    previous = Enum.map(@env_keys, &{&1, Application.get_env(:lease_plane, &1)})
    Enum.each(@env_keys, &Application.delete_env(:lease_plane, &1))

    dir =
      Path.join(System.tmp_dir!(), "checkin-intake-service-#{System.unique_integer([:positive])}")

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

  defp on(dir) do
    Application.put_env(:lease_plane, :checkin_intake_enabled, true)
    Application.put_env(:lease_plane, :checkin_intake_dir, dir)
  end

  defp await_queued(pid, count, tries \\ 200) do
    {:message_queue_len, queued} = Process.info(pid, :message_queue_len)

    cond do
      queued >= count ->
        :ok

      tries == 0 ->
        flunk("only #{queued} of #{count} calls reached the journal")

      true ->
        Process.sleep(10)
        await_queued(pid, count, tries - 1)
    end
  end

  # Delivery and lookup that report to the test and answer as told.
  defp start(parent, extra \\ []) do
    test = self()

    deliver = fn item ->
      send(test, {:delivered, item})

      {:ok, 200,
       %{
         "result" => %{
           "success" => true,
           "checkpoint" => %{
             "status" => "accepted",
             "checkpoint_id" => "cp-" <> item.id,
             "assessment" => %{"status" => "completed"}
           }
         }
       }}
    end

    opts =
      [
        deliver: deliver,
        lookup: fn _ -> :not_found end,
        forwarder_opts: [
          observer: test,
          base_backoff_ms: 10,
          max_backoff_ms: 20,
          max_attempts: 10_000
        ]
      ]
      |> Keyword.merge(extra)

    CheckinIntake.start_under(parent, opts)
  end

  defp call(method, path, body \\ nil) do
    conn =
      if body,
        do:
          conn(method, path, Jason.encode!(body))
          |> put_req_header("content-type", "application/json"),
        else: conn(method, path)

    resp = conn |> put_req_header("authorization", "Bearer #{@bearer}") |> HTTPRouter.call(@opts)
    {resp.status, Jason.decode!(resp.resp_body)}
  end

  # Every report carries a proof; most of these tests are not about it.
  defp submit(queue_key, arguments),
    do:
      call(:post, "/v1/checkin-intake/submit", %{
        "queue_key" => queue_key,
        "arguments" => Map.put_new(arguments, "client_session_id", "s0")
      })

  defp health do
    {200, body} = call(:get, "/v1/health")
    body
  end

  defp lease_route_answers do
    {status, body} = call(:get, "/v1/lease/status")
    assert status == 422 and body["error"] == "schema_invalid"
  end

  describe "the switch" do
    test "off: nothing runs, nothing is written, the route is absent", %{parent: parent, dir: dir} do
      Application.put_env(:lease_plane, :checkin_intake_dir, dir)
      assert :ok = start(parent)

      assert Supervisor.which_children(parent) == []
      assert Process.whereis(CheckinIntake.journal()) == nil
      refute File.exists?(dir)
      assert {404, %{"error" => "not_found"}} = submit("a", %{"x" => 1})
      assert health()["checkin_intake"] == %{"enabled" => false, "state" => "off"}
      assert {404, %{"error" => "not_found"}} = call(:post, "/v1/checkin-intake/drain")
      assert {404, %{"error" => "not_found"}} = call(:get, "/v1/checkin-intake/export")
      assert {404, %{"error" => "not_found"}} = call(:post, "/v1/checkin-intake/clear-fence")
    end

    test "configure_from_env reads the two variables", %{dir: dir} do
      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "1",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir
      })

      assert CheckinIntake.enabled?()
      assert Application.get_env(:lease_plane, :checkin_intake_dir) == dir

      CheckinIntake.configure_from_env(%{"UNITARES_CHECKIN_INTAKE" => "true"})
      refute CheckinIntake.enabled?()
      assert Application.get_env(:lease_plane, :checkin_intake_dir) == nil
    end

    test "on without a directory: does not start, and says so", %{parent: parent} do
      Application.put_env(:lease_plane, :checkin_intake_enabled, true)
      assert capture_log(fn -> assert :ok = start(parent) end) =~ "did not start"

      assert health()["checkin_intake"] == %{
               "enabled" => true,
               "state" => "start_failed",
               "reason" => "directory_not_set"
             }

      assert {503, %{"error" => "intake_not_running"}} = submit("a", %{"x" => 1})
      lease_route_answers()
    end

    test "a journal that cannot open does not fail its parent", %{parent: parent, dir: dir} do
      File.write!(dir, "a file where the directory should be")
      on(dir)
      assert capture_log(fn -> assert :ok = start(parent) end) =~ "did not start"

      assert Process.alive?(parent)
      assert %{"state" => "start_failed", "reason" => reason} = health()["checkin_intake"]
      assert reason =~ "Journal"
      refute reason =~ dir
      lease_route_answers()
    end

    test "stop_under stops it and a later start works", %{parent: parent, dir: dir} do
      on(dir)
      start(parent)
      assert health()["checkin_intake"]["state"] == "running"
      CheckinIntake.stop_under(parent)
      assert health()["checkin_intake"]["state"] == "stopped"
      start(parent)
      assert health()["checkin_intake"]["state"] == "running"
    end
  end

  describe "submitting" do
    setup %{parent: parent, dir: dir} do
      on(dir)
      start(parent)
      :ok
    end

    test "a report is stored, acknowledged, delivered with its key and settled" do
      assert {202, receipt} =
               submit("agent-a", %{"response_text" => "did a thing", "idempotency_key" => "mine"})

      assert %{
               "ok" => true,
               "stored" => true,
               "duplicate" => false,
               "idempotency_key" => "mine",
               "key_origin" => "caller",
               "accepted_by_server" => "not_yet_known"
             } = receipt

      id = receipt["intake_id"]

      assert_receive {:delivered,
                      %{
                        id: ^id,
                        key: "mine",
                        queue_key: "agent-a",
                        payload: %{"arguments" => %{"response_text" => "did a thing"}}
                      }},
                     2_000

      assert_receive {:checkin_intake_settled, ^id, {:delivered, _}}, 2_000

      status = health()["checkin_intake"]
      assert status["state"] == "running"
      assert status["journal"]["pending"] == 0
      assert status["forwarder"]["settled"] == %{"delivered" => 1}
      assert status["receipt_lookup"] in ["not_checked", "supported", "not_supported"]
    end

    test "without a key one is generated, and a second send is a new report" do
      assert {202, first} = submit("agent-a", %{"response_text" => "x"})
      assert {202, second} = submit("agent-a", %{"response_text" => "x"})
      assert first["key_origin"] == "generated"
      assert "intake-" <> _ = first["idempotency_key"]
      assert first["intake_id"] != second["intake_id"]
      assert first["idempotency_key"] != second["idempotency_key"]
      assert_receive {:delivered, %{key: key}}, 2_000
      assert key == first["idempotency_key"]
    end

    test "the same key and content again is the stored report, delivered once" do
      arguments = %{
        "response_text" => "x",
        "idempotency_key" => "k1",
        "nested" => %{"b" => [1, %{"z" => 1, "a" => 2}], "a" => nil}
      }

      assert {202, first} = submit("agent-a", arguments)
      assert {202, again} = submit("agent-a", arguments)
      assert again["duplicate"] == true
      assert again["intake_id"] == first["intake_id"]
      assert again["ordinal"] == first["ordinal"]
      assert_receive {:delivered, _}, 2_000
      refute_receive {:delivered, _}, 200
    end

    test "the same key with other content is a conflict; under another identity it is not" do
      assert {202, _} = submit("agent-a", %{"response_text" => "x", "idempotency_key" => "k1"})

      assert {409, %{"error" => "key_conflict"}} =
               submit("agent-a", %{"response_text" => "y", "idempotency_key" => "k1"})

      assert {202, %{"duplicate" => false}} =
               submit("agent-b", %{"response_text" => "y", "idempotency_key" => "k1"})
    end

    test "keys that differ only in where a NUL byte falls do not collide" do
      assert {202, a} = submit("a", %{"response_text" => "x", "idempotency_key" => <<0, ?b>>})
      assert {202, b} = submit(<<?a, 0>>, %{"response_text" => "y", "idempotency_key" => "b"})
      assert a["intake_id"] != b["intake_id"]
    end

    test "the same report under a new proof or reply format is the stored report" do
      report = %{"response_text" => "x", "idempotency_key" => "k1"}
      assert {202, first} = submit("agent-a", Map.put(report, "client_session_id", "s1"))

      for change <- [
            %{"client_session_id" => "s2"},
            %{"continuity_token" => "t"},
            %{"response_mode" => "full", "lite" => true}
          ] do
        assert {202, again} = submit("agent-a", Map.merge(report, change))
        assert again["duplicate"] and again["intake_id"] == first["intake_id"]
      end

      assert {409, _} = submit("agent-a", Map.put(report, "complexity", 0.9))
    end

    test "a report with no proof of its caller is refused" do
      for proof <- [%{}, %{"client_session_id" => " "}, %{"continuity_token" => nil}] do
        assert {422, _} =
                 call(:post, "/v1/checkin-intake/submit", %{
                   "queue_key" => "a",
                   "arguments" => Map.put(proof, "response_text", "x")
                 })
      end

      assert {202, _} = submit("a", %{"continuity_token" => "t", "client_session_id" => nil})
    end

    test "malformed requests are refused and nothing is stored" do
      for body <- [
            %{"arguments" => %{}},
            %{"queue_key" => "", "arguments" => %{}},
            %{"queue_key" => String.duplicate("q", 201), "arguments" => %{}},
            %{"queue_key" => "a", "arguments" => "text"},
            %{"queue_key" => "a", "arguments" => %{"receipt_only" => true}},
            %{"queue_key" => "a", "arguments" => %{"receipt_only" => false}},
            %{
              "queue_key" => "a",
              "arguments" => %{"client_session_id" => "s", "idempotency_key" => 7}
            },
            %{
              "queue_key" => "a",
              "arguments" => %{"client_session_id" => "s", "idempotency_key" => " \t"}
            },
            %{
              "queue_key" => "a",
              "arguments" => %{
                "client_session_id" => "s",
                "idempotency_key" => String.duplicate("k", 201)
              }
            }
          ] do
        assert {422, %{"error" => "schema_invalid"}} =
                 call(:post, "/v1/checkin-intake/submit", body)
      end

      assert health()["checkin_intake"]["journal"]["pending"] == 0
      refute_receive {:delivered, _}, 100
    end

    test "arguments over the limit are refused" do
      Application.put_env(:lease_plane, :checkin_intake_max_arguments_bytes, 100)

      assert {413, %{"error" => "arguments_too_large"}} =
               submit("a", %{"response_text" => String.duplicate("x", 200)})

      assert {202, _} = submit("a", %{"response_text" => "short"})
    end

    test "the route needs the bearer" do
      resp =
        conn(:post, "/v1/checkin-intake/submit", "{}")
        |> put_req_header("content-type", "application/json")
        |> HTTPRouter.call(@opts)

      assert resp.status == 401
    end
  end

  describe "order and recovery" do
    test "a report parked for an expired session is delivered when sent again under a new one",
         %{parent: parent, dir: dir} do
      on(dir)

      refused =
        {:ok, 200, %{"success" => true, "result" => %{"status" => "identity_required"}}}

      deliver = fn %{payload: %{"arguments" => arguments}} ->
        if arguments["client_session_id"] == "new",
          do:
            {:ok, 200,
             %{
               "result" => %{
                 "success" => true,
                 "checkpoint" => %{
                   "status" => "accepted",
                   "checkpoint_id" => "cp",
                   "assessment" => %{"status" => "completed"}
                 }
               }
             }},
          else: refused
      end

      start(parent,
        deliver: deliver,
        lookup: fn _ -> CheckinIntake.PythonClient.read_lookup(refused) end,
        forwarder_opts: [
          observer: self(),
          base_backoff_ms: 1,
          max_backoff_ms: 2,
          max_refusals: 2
        ]
      )

      report = %{"response_text" => "x", "idempotency_key" => "rescue"}
      assert {202, first} = submit("agent-a", Map.put(report, "client_session_id", "old"))
      assert %{"duplicate" => false, "resubmitted" => false, "intake_id" => id} = first

      assert_receive {:checkin_intake_settled, ^id, {:parked, "identity_required:unspecified"}},
                     2_000

      assert {202, again} = submit("agent-a", Map.put(report, "client_session_id", "new"))
      assert %{"duplicate" => true, "resubmitted" => true, "intake_id" => ^id} = again
      assert_receive {:checkin_intake_settled, ^id, {:delivered, "cp"}}, 2_000
      assert %{"parked" => 0, "pending" => 0} = health()["checkin_intake"]["journal"]
    end

    test "one identity's reports are delivered in arrival order, one at a time", %{
      parent: parent,
      dir: dir
    } do
      on(dir)
      test = self()

      deliver = fn item ->
        send(test, {:began, item.payload["arguments"]["n"]})
        Process.sleep(30)
        send(test, {:ended, item.payload["arguments"]["n"]})

        {:ok, 200,
         %{"result" => %{"checkpoint" => %{"status" => "accepted", "checkpoint_id" => "c"}}}}
      end

      start(parent, deliver: deliver)
      for n <- 1..5, do: assert({202, _} = submit("agent-a", %{"n" => n}))

      events =
        for _ <- 1..10 do
          assert_receive {kind, n} when kind in [:began, :ended], 2_000
          {kind, n}
        end

      assert events == Enum.flat_map(1..5, &[{:began, &1}, {:ended, &1}])
    end

    test "a report held while the server fails is delivered after the journal is killed and restarted",
         %{parent: parent, dir: dir} do
      on(dir)
      test = self()
      up = :atomics.new(1, [])

      deliver = fn item ->
        if :atomics.get(up, 1) == 1 do
          send(test, {:delivered, item.id})

          {:ok, 200,
           %{
             "result" => %{
               "checkpoint" => %{
                 "status" => "accepted",
                 "checkpoint_id" => "c",
                 "assessment" => %{"status" => "completed"}
               }
             }
           }}
        else
          {:error, :failed_connect}
        end
      end

      start(parent, deliver: deliver)
      assert {202, %{"intake_id" => id}} = submit("agent-a", %{"n" => 1})
      assert health()["checkin_intake"]["journal"]["pending"] == 1

      journal = Process.whereis(CheckinIntake.journal())
      ref = Process.monitor(journal)
      Process.exit(journal, :kill)
      assert_receive {:DOWN, ^ref, _, _, _}, 2_000

      :atomics.put(up, 1, 1)
      assert_receive {:delivered, ^id}, 5_000
      assert_receive {:checkin_intake_settled, ^id, {:delivered, "c"}}, 2_000
      assert Process.whereis(CheckinIntake.journal()) != journal
      assert health()["checkin_intake"]["state"] == "running"
    end
  end

  describe "over the network" do
    defmodule Server do
      @moduledoc false
      import Plug.Conn

      def init(opts), do: opts

      # Refuses the first delivery of each key with a dependency failure,
      # accepts the second, and answers lookups from what it accepted.
      def call(%{method: "GET"} = conn, _opts), do: send_resp(conn, 200, ~s({"tools":[]}))

      def call(conn, _opts) do
        {:ok, body, conn} = read_body(conn)
        arguments = Jason.decode!(body)["arguments"]
        key = arguments["idempotency_key"]
        table = :persistent_term.get({__MODULE__, :table})
        seen = :ets.update_counter(table, key, 1, {key, 0})

        result =
          cond do
            arguments["receipt_only"] == true ->
              %{
                "receipt_only" => true,
                "success" => false,
                "error_code" => "CHECKPOINT_NOT_FOUND"
              }

            seen == 1 ->
              %{"success" => false, "error_code" => "DATABASE_ERROR"}

            true ->
              %{
                "success" => true,
                "checkpoint" => %{
                  "status" => "accepted",
                  "checkpoint_id" => "cp-" <> key,
                  "assessment" => %{"status" => "completed"}
                }
              }
          end

        send_resp(
          conn,
          200,
          Jason.encode!(%{
            "name" => "process_agent_update",
            "success" => true,
            "result" => result
          })
        )
      end
    end

    test "the default wiring delivers through HTTP and retries a dependency failure", %{
      parent: parent,
      dir: dir
    } do
      table = :ets.new(:intake_server, [:public])
      :persistent_term.put({Server, :table}, table)

      server =
        start_supervised!({Bandit, plug: Server, ip: {127, 0, 0, 1}, port: 0, startup_log: false})

      {:ok, {_ip, port}} = ThousandIsland.listener_info(server)

      previous = Application.get_env(:lease_plane, :governance_url)
      Application.put_env(:lease_plane, :governance_url, "http://127.0.0.1:#{port}")

      on_exit(fn ->
        if previous,
          do: Application.put_env(:lease_plane, :governance_url, previous),
          else: Application.delete_env(:lease_plane, :governance_url)
      end)

      on(dir)
      # No :deliver or :lookup: the tree's own client is used.
      CheckinIntake.start_under(parent,
        forwarder_opts: [observer: self(), base_backoff_ms: 10, max_backoff_ms: 20]
      )

      assert {202, %{"intake_id" => id}} =
               submit("agent-a", %{"response_text" => "x", "idempotency_key" => "net-1"})

      assert_receive {:checkin_intake_settled, ^id, {:delivered, "cp-net-1"}}, 5_000
      assert :ets.lookup(table, "net-1") == [{"net-1", 2}]
    end
  end

  describe "settled history" do
    alias UnitaresLeasePlane.CheckinIntake.Compactor

    test "due?/2 needs something settled, a healthy journal and a file past the share" do
      stats = %{integrity: :ok, settled_held: 3, replaced_held: 0, bytes: 250, max_bytes: 1_000}
      assert Compactor.due?(stats, 25)
      refute Compactor.due?(%{stats | bytes: 249}, 25)
      refute Compactor.due?(%{stats | settled_held: 0}, 25)
      assert Compactor.due?(%{stats | settled_held: 0, replaced_held: 1}, 25)
      refute Compactor.due?(%{stats | integrity: :gap}, 25)
      refute Compactor.due?(nil, 25)
    end

    test "delivered reports never fill the journal", %{parent: parent, dir: dir} do
      on(dir)
      # Room for a handful of reports; forty are sent one after another.
      start(parent,
        journal_opts: [max_bytes: 8_000, reserve_bytes: 1_000],
        compactor_opts: [interval_ms: 3_600_000]
      )

      for n <- 1..40 do
        assert {202, %{"intake_id" => id}} =
                 submit("agent-a", %{"response_text" => String.duplicate("x", 300), "n" => n})

        assert_receive {:checkin_intake_settled, ^id, {:delivered, _}}, 2_000
      end

      assert health()["checkin_intake"]["journal"]["pending"] == 0
    end

    test "a report found full just before another rewrite frees room is stored", %{
      parent: parent,
      dir: dir
    } do
      on(dir)

      start(parent,
        journal_opts: [max_bytes: 8_000, reserve_bytes: 1_000],
        compactor_opts: [interval_ms: 3_600_000]
      )

      for n <- 1..5 do
        assert {202, %{"intake_id" => id}} =
                 submit("agent-a", %{"response_text" => String.duplicate("x", 300), "n" => n})

        assert_receive {:checkin_intake_settled, ^id, {:delivered, _}}, 2_000
      end

      # Hold the journal still, so that the report is found full first and
      # someone else's rewrite then runs before the report asks again.
      journal = Process.whereis(CheckinIntake.journal())
      :sys.suspend(journal)

      # Fits an empty journal, and does not fit beside the settled reports.
      report =
        Task.async(fn ->
          submit("agent-a", %{"response_text" => String.duplicate("y", 4_000)})
        end)

      await_queued(journal, 1)
      rewrite = Task.async(fn -> Journal.compact(CheckinIntake.journal()) end)
      await_queued(journal, 2)
      :sys.resume(journal)

      assert Task.await(rewrite) == :ok
      assert {202, _} = Task.await(report)
    end

    test "the compactor removes settled records on its own", %{parent: parent, dir: dir} do
      on(dir)

      start(parent,
        journal_opts: [max_bytes: 8_000, reserve_bytes: 1_000],
        compactor_opts: [interval_ms: 25, threshold_percent: 10]
      )

      for n <- 1..4 do
        assert {202, %{"intake_id" => id}} = submit("agent-a", %{"n" => n})
        assert_receive {:checkin_intake_settled, ^id, {:delivered, _}}, 2_000
      end

      held = fn -> Journal.stats(CheckinIntake.journal()).settled_held end
      Enum.find(1..80, fn _ -> held.() == 0 || (Process.sleep(25) && false) end)
      assert held.() == 0
    end

    test "a compactor that is killed comes back without disturbing the journal", %{
      parent: parent,
      dir: dir
    } do
      on(dir)
      start(parent)
      journal = Process.whereis(CheckinIntake.journal())
      compactor = Process.whereis(CheckinIntake.compactor())
      ref = Process.monitor(compactor)
      Process.exit(compactor, :kill)
      assert_receive {:DOWN, ^ref, _, _, _}, 2_000
      Process.sleep(50)
      assert Process.whereis(CheckinIntake.journal()) == journal
      assert is_pid(Process.whereis(CheckinIntake.compactor()))
    end
  end

  describe "isolation" do
    test "an intake that keeps dying stops for good and the lease plane goes on", %{
      parent: parent,
      dir: dir
    } do
      on(dir)
      start(parent)
      supervisor = Process.whereis(CheckinIntake.supervisor())
      ref = Process.monitor(supervisor)

      capture_log(fn ->
        Enum.reduce_while(1..40, nil, fn _, _ ->
          receive do
            {:DOWN, ^ref, _, _, _} -> {:halt, :down}
          after
            0 ->
              case Process.whereis(CheckinIntake.journal()) do
                nil -> Process.sleep(20)
                pid -> Process.exit(pid, :kill)
              end

              Process.sleep(30)
              {:cont, nil}
          end
        end)
      end)

      refute Process.alive?(supervisor)
      assert Process.alive?(parent)
      assert Supervisor.which_children(parent) == []
      assert health()["checkin_intake"] == %{"enabled" => true, "state" => "stopped"}
      assert {503, %{"error" => "intake_not_running"}} = submit("a", %{"x" => 1})
      lease_route_answers()
    end

    test "a full journal refuses new reports and still reports its state", %{
      parent: parent,
      dir: dir
    } do
      on(dir)

      start(parent,
        deliver: fn _ -> {:error, :failed_connect} end,
        journal_opts: [max_bytes: 6_000, reserve_bytes: 1_000]
      )

      statuses =
        for n <- 1..30,
            do: elem(submit("agent-#{n}", %{"response_text" => String.duplicate("x", 300)}), 0)

      assert 202 in statuses
      assert List.last(statuses) == 503
      # Nothing is settled, so a rewrite would free nothing: none is made.
      path = Path.join(dir, "checkin-intake.journal")
      inode = File.stat!(path).inode
      assert {503, %{"error" => "intake_full"}} = submit("agent-z", %{"response_text" => "x"})
      assert File.stat!(path).inode == inode

      status = health()["checkin_intake"]
      assert status["state"] == "running"
      assert status["journal"]["pending"] == Enum.count(statuses, &(&1 == 202))
      assert is_integer(status["journal"]["oldest_pending_age_seconds"])
      lease_route_answers()
    end

    test "a forwarder that does not answer is reported as degraded, within the time limit", %{
      parent: parent,
      dir: dir
    } do
      on(dir)
      start(parent)
      :sys.suspend(CheckinIntake.forwarder())
      started = System.monotonic_time(:millisecond)
      status = health()["checkin_intake"]
      assert System.monotonic_time(:millisecond) - started < 2_500
      assert status["state"] == "degraded"
      assert status["forwarder"] == nil
      assert status["journal"]["pending"] == 0
      :sys.resume(CheckinIntake.forwarder())
    end

    test "a fenced journal is reported and refuses new reports", %{parent: parent, dir: dir} do
      File.mkdir_p!(dir)
      File.write!(Path.join(dir, "checkin-intake.fenced"), "test")
      on(dir)
      capture_log(fn -> start(parent) end)

      if Journal.stats(CheckinIntake.journal()).integrity == :gap do
        assert health()["checkin_intake"]["state"] == "fenced"
        assert {503, %{"error" => "intake_fenced"}} = submit("a", %{"x" => 1})
      else
        flunk("the fence file was not honoured")
      end
    end
  end

  describe "Exit Check 6: drain, export, and clear-fence tooling" do
    test "UNITARES_CHECKIN_INTAKE=drain boots draining, refuses new submits, and drains held pending items",
         %{parent: parent, dir: dir} do
      # Seed pending items in a first run where delivery cannot succeed yet.
      on(dir)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)
      assert {202, %{"intake_id" => id1}} = submit("agent-a", %{"response_text" => "held-1"})
      assert {202, %{"intake_id" => id2}} = submit("agent-b", %{"response_text" => "held-2"})
      assert health()["checkin_intake"]["journal"]["pending"] == 2
      CheckinIntake.stop_under(parent)

      # Reboot in drain mode with a working downstream server.
      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "drain",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir
      })

      assert CheckinIntake.enabled?()
      assert CheckinIntake.draining?()
      refute CheckinIntake.observing?()

      start(parent)

      # New submissions are refused with 503 intake_draining.
      assert {503, %{"ok" => false, "error" => "intake_draining"}} =
               submit("agent-c", %{"response_text" => "new-during-drain"})

      # Pre-existing pending items still drain cleanly via the forwarder.
      assert_receive {:checkin_intake_settled, ^id1, {:delivered, _}}, 2_000
      assert_receive {:checkin_intake_settled, ^id2, {:delivered, _}}, 2_000

      status = health()["checkin_intake"]
      assert status["state"] == "draining"
      assert status["draining"] == true
      assert status["journal"]["pending"] == 0
      assert status["journal"]["parked"] == 0
    end

    test "runtime POST /v1/checkin-intake/drain stops new submits while draining in-flight and queued items",
         %{parent: parent, dir: dir} do
      on(dir)
      test = self()
      gate = :atomics.new(1, [])

      deliver = fn item ->
        if :atomics.get(gate, 1) == 1 do
          send(test, {:delivered, item.id})

          {:ok, 200,
           %{
             "result" => %{
               "success" => true,
               "checkpoint" => %{
                 "status" => "accepted",
                 "checkpoint_id" => "cp-" <> item.id,
                 "assessment" => %{"status" => "completed"}
               }
             }
           }}
        else
          {:error, :failed_connect}
        end
      end

      start(parent, deliver: deliver)
      assert {202, %{"intake_id" => id}} = submit("agent-a", %{"response_text" => "queued"})
      assert health()["checkin_intake"]["state"] == "running"
      assert health()["checkin_intake"]["draining"] == false

      # Activate drain at runtime (works without JSON body/content-type too).
      assert {200, drain_resp} =
               capture_log(fn ->
                 send(test, {:drain_resp, call(:post, "/v1/checkin-intake/drain")})
               end)
               |> then(fn _log ->
                 assert_receive {:drain_resp, r}
                 r
               end)

      assert drain_resp["ok"] == true
      assert drain_resp["draining"] == true
      assert drain_resp["state"] == "draining"
      assert drain_resp["pending"] == 1
      assert drain_resp["parked"] == 0

      # Idempotent on repeated calls.
      assert {200, %{"ok" => true, "draining" => true}} = call(:post, "/v1/checkin-intake/drain")

      # New submits (unkeyed or with a new key) are refused immediately with 503 intake_draining.
      assert {503, %{"error" => "intake_draining"}} = submit("agent-a", %{"response_text" => "no"})

      assert {503, %{"error" => "intake_draining"}} =
               submit("agent-a", %{"response_text" => "no", "idempotency_key" => "fresh-key"})

      # Downstream recovers: held item drains to completion while still draining.
      :atomics.put(gate, 1, 1)
      assert_receive {:delivered, ^id}, 2_000
      assert_receive {:checkin_intake_settled, ^id, {:delivered, _}}, 2_000

      status = health()["checkin_intake"]
      assert status["state"] == "draining"
      assert status["draining"] == true
      assert status["journal"]["pending"] == 0
    end

    test "idempotent retry of an already-stored caller key still returns duplicate 202 during drain",
         %{parent: parent, dir: dir} do
      on(dir)

      park_b = fn item ->
        if item.queue_key == "agent-b",
          do:
            {:ok, 200,
             %{"success" => true, "result" => %{"success" => false, "error_code" => "AGENT_PAUSED"}}},
          else: {:error, :failed_connect}
      end

      start(parent, deliver: park_b)

      report_a = %{"response_text" => "already held", "idempotency_key" => "k-held"}
      report_b = %{"response_text" => "parked held", "idempotency_key" => "k-parked"}
      assert {202, first_a} = submit("agent-a", report_a)
      assert {202, %{"intake_id" => id_b}} = submit("agent-b", report_b)
      assert_receive {:checkin_intake_settled, ^id_b, {:parked, "AGENT_PAUSED"}}, 2_000

      capture_log(fn ->
        assert {200, %{"ok" => true, "draining" => true}} = call(:post, "/v1/checkin-intake/drain")
      end)

      # Retrying the already-stored pending report returns its duplicate receipt.
      assert {202, retry_a} = submit("agent-a", report_a)
      assert retry_a["duplicate"] == true
      assert retry_a["intake_id"] == first_a["intake_id"]
      assert retry_a["ordinal"] == first_a["ordinal"]

      # Same key with different content is still a conflict (no write).
      assert {409, %{"error" => "key_conflict"}} =
               submit("agent-a", %{report_a | "response_text" => "mutated"})

      # Parked resubmission (which would write a new arrival) is refused during drain.
      assert {503, %{"error" => "intake_draining"}} = submit("agent-b", report_b)

      # New caller key is refused during drain.
      assert {503, %{"error" => "intake_draining"}} =
               submit("agent-a", %{"response_text" => "brand new", "idempotency_key" => "k-new"})

      # Supervised journal-only restart after runtime drain preserves drain state:
      # fresh caller-keyed submits remain refused while already-stored duplicates still succeed.
      old_journal = Process.whereis(CheckinIntake.journal())
      ref = Process.monitor(old_journal)
      Process.exit(old_journal, :kill)
      assert_receive {:DOWN, ^ref, _, _, _}, 2_000

      restarted =
        Enum.find_value(1..200, fn _ ->
          case Process.whereis(CheckinIntake.journal()) do
            pid when is_pid(pid) and pid != old_journal -> pid
            _ -> Process.sleep(10) && nil
          end
        end)

      assert is_pid(restarted)
      assert health()["checkin_intake"]["state"] == "draining"
      assert health()["checkin_intake"]["draining"] == true

      assert {503, %{"error" => "intake_draining"}} =
               submit("agent-a", %{"response_text" => "after restart", "idempotency_key" => "k-after-kill"})

      assert {202, retry_after_kill} = submit("agent-a", report_a)
      assert retry_after_kill["duplicate"] == true
      assert retry_after_kill["intake_id"] == first_a["intake_id"]
    end

    test "POST /v1/checkin-intake/drain returns 503 intake_unavailable if journal barrier times out",
         %{parent: parent, dir: dir} do
      on(dir)
      Application.put_env(:lease_plane, :checkin_intake_drain_timeout_ms, 50)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)
      journal = Process.whereis(CheckinIntake.journal())
      :sys.suspend(journal)

      try do
        # Even a keyed submit queued ahead of set_draining sees draining_fn once processed.
        keyed_ahead =
          Task.async(fn ->
            submit("a", %{"response_text" => "queued ahead", "idempotency_key" => "k-ahead"})
          end)

        await_queued(journal, 1)

        capture_log(fn ->
          assert {503, %{"ok" => false, "error" => "intake_unavailable"}} =
                   call(:post, "/v1/checkin-intake/drain")
        end)

        # Admission-blocking flag stays set so new unkeyed submits are blocked immediately.
        assert CheckinIntake.draining?()
        assert {503, %{"error" => "intake_draining"}} = submit("a", %{"response_text" => "x"})

        :sys.resume(journal)
        assert {503, %{"error" => "intake_draining"}} = Task.await(keyed_ahead, 5_000)
        assert health()["checkin_intake"]["journal"]["pending"] == 0
      after
        :sys.resume(journal)
      end

      # Once the journal is responsive again, repeating drain confirms the barrier.
      assert {200, %{"ok" => true, "draining" => true, "state" => "draining"}} =
               call(:post, "/v1/checkin-intake/drain")
    end

    test "GET /v1/checkin-intake/export exports pending and parked entries with credentials redacted and without mutating",
         %{parent: parent, dir: dir} do
      on(dir)
      test = self()
      gate = :atomics.new(1, [])

      deliver = fn item ->
        cond do
          item.queue_key == "agent-b" ->
            {:ok, 200,
             %{
               "success" => true,
               "result" => %{"success" => false, "error_code" => "AGENT_PAUSED"}
             }}

          :atomics.get(gate, 1) == 1 ->
            send(test, {:delivered_args, item.id, item.payload["arguments"]})

            {:ok, 200,
             %{
               "result" => %{
                 "success" => true,
                 "checkpoint" => %{
                   "status" => "accepted",
                   "checkpoint_id" => "cp-" <> item.id,
                   "assessment" => %{"status" => "completed"}
                 }
               }
             }}

          true ->
            {:error, :failed_connect}
        end
      end

      start(parent, deliver: deliver)

      assert {202, %{"intake_id" => id1}} =
               submit("agent-a", %{
                 "response_text" => "pending report",
                 "max_tokens" => 512,
                 "client_session_id" => "secret-session-1",
                 "continuity_token" => "secret-token-1",
                 "api_key" => "secret-api-key-1",
                 "mcp_session_id" => "secret-mcp-session",
                 "delivery_grant" => "secret-delivery-grant",
                 "nested" => %{
                   "X-API-Key" => "secret-nested-api",
                   "client_secret" => "secret-nested-client",
                   "cookie" => "secret-cookie",
                   "safe_note" => "visible"
                 },
                 "idempotency_key" => "k-1"
               })

      assert {202, %{"intake_id" => id2}} =
               submit("agent-b", %{
                 "response_text" => "parked report",
                 "client_session_id" => "secret-session-2",
                 "idempotency_key" => "k-2"
               })

      assert_receive {:checkin_intake_settled, ^id2, {:parked, "AGENT_PAUSED"}}, 2_000

      assert {200, exported} = call(:get, "/v1/checkin-intake/export?limit=1")
      assert exported["ok"] == true
      assert exported["total_pending"] == 1
      assert exported["total_parked"] == 1
      assert exported["count"] == 1
      assert exported["has_more"] == true
      assert is_integer(exported["next_after_ordinal"])

      [first] = exported["entries"]
      assert first["intake_id"] == id1
      assert first["idempotency_key"] == "k-1"
      assert first["queue_key"] == "agent-a"
      assert first["status"] == "pending"
      assert first["reason"] == nil
      assert first["parked_at"] == nil
      assert is_binary(first["received_at"])
      assert is_binary(first["content_digest"])
      assert first["payload"]["arguments"]["response_text"] == "pending report"
      assert first["payload"]["arguments"]["max_tokens"] == 512
      assert first["payload"]["arguments"]["idempotency_key"] == "k-1"
      assert first["payload"]["arguments"]["nested"]["safe_note"] == "visible"
      assert first["payload"]["arguments"]["client_session_id"] == "[REDACTED]"
      assert first["payload"]["arguments"]["continuity_token"] == "[REDACTED]"
      assert first["payload"]["arguments"]["api_key"] == "[REDACTED]"
      assert first["payload"]["arguments"]["mcp_session_id"] == "[REDACTED]"
      assert first["payload"]["arguments"]["delivery_grant"] == "[REDACTED]"
      assert first["payload"]["arguments"]["nested"]["X-API-Key"] == "[REDACTED]"
      assert first["payload"]["arguments"]["nested"]["client_secret"] == "[REDACTED]"
      assert first["payload"]["arguments"]["nested"]["cookie"] == "[REDACTED]"
      assert "arguments.api_key" in first["redacted_fields"]
      assert "arguments.client_session_id" in first["redacted_fields"]
      assert "arguments.continuity_token" in first["redacted_fields"]
      assert "arguments.mcp_session_id" in first["redacted_fields"]
      assert "arguments.delivery_grant" in first["redacted_fields"]
      assert "arguments.nested.X-API-Key" in first["redacted_fields"]
      assert "arguments.nested.client_secret" in first["redacted_fields"]
      assert "arguments.nested.cookie" in first["redacted_fields"]

      # Secrets never appear anywhere in the serialized export body.
      raw = Jason.encode!(exported)
      refute raw =~ "secret-"

      # Second page via cursor.
      cursor = exported["next_after_ordinal"]
      assert {200, page2} = call(:get, "/v1/checkin-intake/export?limit=10&after_ordinal=#{cursor}")
      assert page2["has_more"] == false
      assert [second] = page2["entries"]
      assert second["intake_id"] == id2
      assert second["status"] == "parked"
      assert second["reason"] == "AGENT_PAUSED"
      assert is_binary(second["parked_at"])
      assert second["payload"]["arguments"]["response_text"] == "parked report"
      assert second["payload"]["arguments"]["client_session_id"] == "[REDACTED]"

      # Status filtering & query validation.
      assert {200, %{"count" => 1, "entries" => [%{"intake_id" => ^id2}]}} =
               call(:get, "/v1/checkin-intake/export?status=parked")

      assert {422, %{"error" => "schema_invalid"}} =
               call(:get, "/v1/checkin-intake/export?limit=0")

      assert {422, %{"error" => "schema_invalid"}} =
               call(:get, "/v1/checkin-intake/export?limit=501")

      assert {422, %{"error" => "schema_invalid"}} =
               call(:get, "/v1/checkin-intake/export?after_ordinal=-1")

      assert {422, %{"error" => "schema_invalid"}} =
               call(:get, "/v1/checkin-intake/export?status=settled")

      # Non-mutating: stored pending item still carries its real credentials for delivery!
      :atomics.put(gate, 1, 1)
      assert_receive {:delivered_args, ^id1, delivered_args}, 2_000
      assert delivered_args["client_session_id"] == "secret-session-1"
      assert delivered_args["continuity_token"] == "secret-token-1"
      assert_receive {:checkin_intake_settled, ^id1, {:delivered, _}}, 2_000
      assert health()["checkin_intake"]["journal"]["parked"] == 1
    end

    test "POST /v1/checkin-intake/clear-fence clears fence safely, keeps damaged copy and held items, and persists across restart",
         %{parent: parent, dir: dir} do
      on(dir)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)

      ids =
        for n <- 1..20 do
          assert {202, %{"intake_id" => id}} =
                   submit("agent-#{n}", %{"response_text" => "held-#{n}"})

          id
        end

      CheckinIntake.stop_under(parent)

      # Corrupt the middle of the journal so reopen creates a genuine gap +
      # fence + .damaged-* forensic copy while keeping surviving held items.
      journal_file = Path.join(dir, "checkin-intake.journal")
      size = File.stat!(journal_file).size
      {:ok, io} = :file.open(journal_file, [:read, :write, :binary])
      {:ok, _} = :file.position(io, div(size, 2))
      :ok = :file.write(io, :binary.copy(<<0>>, 700))
      :ok = :file.close(io)

      capture_log(fn -> start(parent, deliver: fn _ -> {:error, :failed_connect} end) end)
      assert health()["checkin_intake"]["state"] == "fenced"
      assert health()["checkin_intake"]["journal"]["damaged_copy_kept"] == true
      surviving_count = health()["checkin_intake"]["journal"]["pending"]
      assert surviving_count > 0 and surviving_count < length(ids)
      [damaged_copy] = Path.wildcard(Path.join(dir, "checkin-intake.journal.damaged-*"))

      # Even after a restart while fenced, damaged_copy_kept stays true.
      CheckinIntake.stop_under(parent)
      capture_log(fn -> start(parent, deliver: fn _ -> {:error, :failed_connect} end) end)
      assert health()["checkin_intake"]["state"] == "fenced"
      assert health()["checkin_intake"]["journal"]["damaged_copy_kept"] == true

      assert {503, %{"error" => "intake_fenced"}} = submit("agent-z", %{"response_text" => "blocked"})

      # Export still works while fenced and reports damaged_copy_kept: true.
      assert {200, %{"state" => "fenced", "integrity" => "gap", "damaged_copy_kept" => true}} =
               call(:get, "/v1/checkin-intake/export")

      # Bad reason (blank, control-char-only, non-object) rejected with 422.
      assert {422, %{"error" => "schema_invalid"}} =
               call(:post, "/v1/checkin-intake/clear-fence", %{"reason" => "   "})

      assert {422, %{"error" => "schema_invalid"}} =
               call(:post, "/v1/checkin-intake/clear-fence", %{"reason" => "\x00\n"})

      assert {422, %{"error" => "schema_invalid"}} =
               call(:post, "/v1/checkin-intake/clear-fence", [1, 2])

      # Authenticated clear-fence clears the fence and logs an audit entry.
      log =
        capture_log(fn ->
          assert {200, cleared} =
                   call(:post, "/v1/checkin-intake/clear-fence", %{
                     "reason" => "operator verified damaged file"
                   })

          assert cleared["ok"] == true
          assert cleared["cleared"] == true
          assert cleared["was_fenced"] == true
          assert cleared["state"] == "running"
          assert cleared["integrity"] == "ok"
          assert cleared["damaged_copy_kept"] == true
          assert cleared["pending"] == surviving_count
        end)

      assert log =~ "operator cleared fence"
      assert log =~ "operator verified damaged file"
      refute File.exists?(Path.join(dir, "checkin-intake.fenced"))
      assert File.exists?(damaged_copy)
      assert health()["checkin_intake"]["state"] == "running"
      assert health()["checkin_intake"]["journal"]["damaged_copy_kept"] == true

      # New submissions succeed again and survive restart cleanly.
      assert {202, _} = submit("agent-z", %{"response_text" => "after-clear"})

      # Calling clear-fence without a body when already clear succeeds idempotently
      # and still reports damaged_copy_kept: true while the forensic copy is on disk.
      assert {200,
              %{
                "ok" => true,
                "cleared" => false,
                "was_fenced" => false,
                "damaged_copy_kept" => true
              }} = call(:post, "/v1/checkin-intake/clear-fence")

      CheckinIntake.stop_under(parent)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)
      assert health()["checkin_intake"]["state"] == "running"
      assert health()["checkin_intake"]["journal"]["pending"] == surviving_count + 1
      assert health()["checkin_intake"]["journal"]["damaged_copy_kept"] == true
      assert File.exists?(damaged_copy)
      refute File.exists?(Path.join(dir, "checkin-intake.fenced"))
    end

    test "fenced + draining keeps state fenced, refuses submits as draining, and transitions to draining on clear-fence",
         %{parent: parent, dir: dir} do
      File.mkdir_p!(dir)
      File.write!(Path.join(dir, "checkin-intake.fenced"), "gap")

      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "drain",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir
      })

      capture_log(fn -> start(parent) end)

      status = health()["checkin_intake"]
      assert status["state"] == "fenced"
      assert status["draining"] == true
      assert {503, %{"error" => "intake_draining"}} = submit("a", %{"response_text" => "x"})

      capture_log(fn ->
        assert {200, %{"cleared" => true, "state" => "draining"}} =
                 call(:post, "/v1/checkin-intake/clear-fence")
      end)

      assert health()["checkin_intake"]["state"] == "draining"
      assert health()["checkin_intake"]["draining"] == true
      assert {503, %{"error" => "intake_draining"}} = submit("a", %{"response_text" => "x"})

      # stop_under + start_under preserves drain mode.
      CheckinIntake.stop_under(parent)
      start(parent)
      assert health()["checkin_intake"]["state"] == "draining"
      assert {503, %{"error" => "intake_draining"}} = submit("a", %{"response_text" => "x"})
    end

    test "POST /v1/checkin-intake/drain succeeds when forwarder is degraded and blocks new submits",
         %{parent: parent, dir: dir} do
      on(dir)
      start(parent)
      :sys.suspend(CheckinIntake.forwarder())

      try do
        capture_log(fn ->
          assert {200, %{"ok" => true, "draining" => true, "state" => "degraded"}} =
                   call(:post, "/v1/checkin-intake/drain")
        end)

        assert {503, %{"error" => "intake_draining"}} = submit("a", %{"response_text" => "x"})
      after
        :sys.resume(CheckinIntake.forwarder())
      end
    end

    test "drain, export, and clear-fence require lease-plane bearer auth and return 503 when stopped",
         %{parent: parent, dir: dir} do
      on(dir)
      # Stopped (not started yet): 503 intake_not_running with valid bearer.
      assert {503, %{"error" => "intake_not_running"}} = call(:post, "/v1/checkin-intake/drain")
      assert {503, %{"error" => "intake_not_running"}} = call(:get, "/v1/checkin-intake/export")
      assert {503, %{"error" => "intake_not_running"}} = call(:post, "/v1/checkin-intake/clear-fence")

      start(parent)

      for {method, path} <- [
            {:post, "/v1/checkin-intake/drain"},
            {:get, "/v1/checkin-intake/export"},
            {:post, "/v1/checkin-intake/clear-fence"}
          ] do
        unauthed = conn(method, path) |> HTTPRouter.call(@opts)
        assert unauthed.status == 401

        wrong =
          conn(method, path)
          |> put_req_header("authorization", "Bearer wrong-token")
          |> HTTPRouter.call(@opts)

        assert wrong.status == 401
      end
    end
  end

  describe "§7.5 parked escalation and reserve configuration" do
    test "/v1/health surfaces oldest_parked_age_seconds and 7-day escalation without deleting parked work",
         %{parent: parent, dir: dir} do
      on(dir)

      park_deliver = fn _ ->
        {:ok, 200,
         %{"success" => true, "result" => %{"success" => false, "error_code" => "AGENT_PAUSED"}}}
      end

      start(parent, deliver: park_deliver)

      # Empty journal: no parked items, default 7-day (604_800 s) threshold.
      j_health = health()["checkin_intake"]["journal"]
      assert j_health["reserve_bytes"] == 4 * 1024 * 1024
      assert j_health["oldest_parked_age_seconds"] == nil
      assert j_health["parked_escalation_threshold_seconds"] == 604_800
      assert j_health["parked_escalation_exceeded"] == false

      assert {202, %{"intake_id" => id}} = submit("agent-a", %{"response_text" => "aged work"})
      assert_receive {:checkin_intake_settled, ^id, {:parked, "AGENT_PAUSED"}}, 2_000

      # Freshly parked: below 7-day threshold.
      j_health = health()["checkin_intake"]["journal"]
      assert is_integer(j_health["oldest_parked_age_seconds"])
      assert j_health["parked_escalation_exceeded"] == false

      # Backdate parked timestamp past 7 days (604_800 s) to verify exact default boundary.
      eight_days_ago = DateTime.add(DateTime.utc_now(), -(604_800 + 300), :second)

      :sys.replace_state(CheckinIntake.journal(), fn st ->
        parked =
          Map.new(st.parked, fn {ord, entry} -> {ord, %{entry | at: eight_days_ago}} end)

        %{st | parked: parked}
      end)

      j_health = health()["checkin_intake"]["journal"]
      assert j_health["oldest_parked_age_seconds"] >= 604_800
      assert j_health["parked_escalation_exceeded"] == true

      # Alerting ONLY: compaction and health checks NEVER delete aged parked work.
      assert :ok = Journal.compact(CheckinIntake.journal())
      assert health()["checkin_intake"]["journal"]["parked"] == 1
      assert {200, %{"total_parked" => 1, "entries" => [%{"intake_id" => ^id}]}} =
               call(:get, "/v1/checkin-intake/export?status=parked")

      # Custom threshold via env var overrides 7-day default.
      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "1",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir,
        "UNITARES_CHECKIN_INTAKE_PARKED_ESCALATION_SECONDS" => "900000"
      })

      j_health = health()["checkin_intake"]["journal"]
      assert j_health["parked_escalation_threshold_seconds"] == 900_000
      assert j_health["parked_escalation_exceeded"] == false
    end

    test "UNITARES_CHECKIN_INTAKE_RESERVE_BYTES never silently lowers below 4 MiB and invalid max_bytes fails start cleanly",
         %{parent: parent, dir: dir} do
      log =
        capture_log(fn ->
          CheckinIntake.configure_from_env(%{
            "UNITARES_CHECKIN_INTAKE" => "1",
            "UNITARES_CHECKIN_INTAKE_DIR" => dir,
            "UNITARES_CHECKIN_INTAKE_RESERVE_BYTES" => "1024",
            "UNITARES_CHECKIN_INTAKE_PARKED_ESCALATION_SECONDS" => "0"
          })
        end)

      assert log =~ "UNITARES_CHECKIN_INTAKE_RESERVE_BYTES"
      assert log =~ "UNITARES_CHECKIN_INTAKE_PARKED_ESCALATION_SECONDS"
      assert CheckinIntake.parked_escalation_seconds() == 604_800
      assert Application.get_env(:lease_plane, :checkin_intake_reserve_bytes) == nil

      # Setting max_bytes below the 4 MiB reserve fails intake start rather
      # than lowering reserve_bytes, while leaving the lease plane alive.
      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "1",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir,
        "UNITARES_CHECKIN_INTAKE_MAX_BYTES" => "1048576"
      })

      assert capture_log(fn -> assert :ok = start(parent) end) =~ "did not start"
      assert %{"state" => "start_failed"} = health()["checkin_intake"]
      lease_route_answers()
    end

    test "submit persists opaque delivery_grant and received_at, forwards opaquely, redacts in export, and reports already_settled",
         %{parent: parent, dir: dir} do
      CheckinIntake.configure_from_env(%{
        "UNITARES_CHECKIN_INTAKE" => "1",
        "UNITARES_CHECKIN_INTAKE_DIR" => dir
      })

      test = self()

      deliver = fn item ->
        send(test, {:delivered_grant_item, item})

        case item.key do
          "k-park-grant" ->
            {:ok, 200,
             %{
               "result" => %{
                 "success" => false,
                 "error_code" => "DELIVERY_GRANT_EXPIRED",
                 "error_category" => "authorization_error"
               }
             }}

          _ ->
            {:ok, 200,
             %{
               "result" => %{
                 "success" => true,
                 "checkpoint" => %{
                   "status" => "accepted",
                   "checkpoint_id" => "cp-" <> item.id,
                   "assessment" => %{"status" => "completed"}
                 }
               }
             }}
        end
      end

      assert :ok =
               start(parent,
                 deliver: deliver,
                 lookup: fn _ -> :not_found end,
                 forwarder_opts: [observer: self(), unanswered_ms: 0, base_backoff_ms: 10]
               )

      grant = "cdg.v1.opaque-not-parsed-by-beam.deadbeef"
      received_at = "2027-01-02T14:00:00Z"

      # Oversized or blank delivery_grant / invalid received_at rejected 422.
      for bad <- [
            %{"delivery_grant" => "  "},
            %{"delivery_grant" => String.duplicate("a", 8_193)},
            %{"delivery_grant" => 123},
            %{"received_at" => "not-a-timestamp"}
          ] do
        body =
          Map.merge(
            %{
              "queue_key" => "agent-g",
              "arguments" => %{"client_session_id" => "s1", "response_text" => "bad"}
            },
            bad
          )

        assert {422, %{"error" => "schema_invalid"}} = call(:post, "/v1/checkin-intake/submit", body)
      end

      # Valid submit with opaque delivery_grant and received_at succeeds.
      assert {202, ok_receipt} =
               call(:post, "/v1/checkin-intake/submit", %{
                 "queue_key" => "agent-g",
                 "delivery_grant" => grant,
                 "received_at" => received_at,
                 "arguments" => %{
                   "client_session_id" => "s1",
                   "idempotency_key" => "k-ok-grant",
                   "response_text" => "ok"
                 }
               })

      assert ok_receipt["received_at"] == received_at
      assert ok_receipt["already_settled"] == false
      ok_id = ok_receipt["intake_id"]

      assert_receive {:delivered_grant_item, %{id: ^ok_id, payload: payload, received_at: dt}}, 2_000
      assert payload["delivery_grant"] == grant
      assert DateTime.to_iso8601(dt) == received_at
      assert_receive {:checkin_intake_settled, ^ok_id, {:delivered, _}}, 2_000

      # Duplicate submit after settlement reports duplicate: true and already_settled: true.
      assert {202, dup_receipt} =
               call(:post, "/v1/checkin-intake/submit", %{
                 "queue_key" => "agent-g",
                 "delivery_grant" => "cdg.v1.fresh-grant.sig",
                 "arguments" => %{
                   "client_session_id" => "s1",
                   "idempotency_key" => "k-ok-grant",
                   "response_text" => "ok"
                 }
               })

      assert dup_receipt["duplicate"] == true
      assert dup_receipt["already_settled"] == true

      # Expired grant parks cleanly and export redacts top-level delivery_grant.
      assert {202, park_receipt} =
               call(:post, "/v1/checkin-intake/submit", %{
                 "queue_key" => "agent-g",
                 "delivery_grant" => "cdg.v1.secret-expired-grant.sig999",
                 "received_at" => received_at,
                 "arguments" => %{
                   "client_session_id" => "s1",
                   "idempotency_key" => "k-park-grant",
                   "response_text" => "expired"
                 }
               })

      park_id = park_receipt["intake_id"]
      assert_receive {:checkin_intake_settled, ^park_id, {:parked, "DELIVERY_GRANT_EXPIRED"}}, 2_000

      assert {200, %{"total_parked" => 1, "entries" => [entry]}} =
               call(:get, "/v1/checkin-intake/export?status=parked")

      assert entry["intake_id"] == park_id
      assert entry["reason"] == "DELIVERY_GRANT_EXPIRED"
      assert entry["payload"]["delivery_grant"] == "[REDACTED]"
      assert "delivery_grant" in entry["redacted_fields"]
      refute Jason.encode!(entry) =~ "secret-expired-grant"
    end

    test "503 intake_draining and intake_full report queue_has_pending per queue_key",
         %{parent: parent, dir: dir} do
      on(dir)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)

      # Queue one pending item for agent-busy; agent-idle has no pending items.
      assert {202, _} =
               submit("agent-busy", %{
                 "client_session_id" => "s-busy",
                 "idempotency_key" => "k-busy-1",
                 "response_text" => "held item"
               })

      assert {200, %{"ok" => true, "draining" => true}} = call(:post, "/v1/checkin-intake/drain")

      # Caller-keyed and unkeyed submits for agent-busy report queue_has_pending: true.
      assert {503, %{"error" => "intake_draining", "queue_has_pending" => true}} =
               submit("agent-busy", %{
                 "client_session_id" => "s-busy",
                 "idempotency_key" => "k-busy-2",
                 "response_text" => "second"
               })

      assert {503, %{"error" => "intake_draining", "queue_has_pending" => true}} =
               submit("agent-busy", %{
                 "client_session_id" => "s-busy",
                 "response_text" => "unkeyed second"
               })

      # Idle queue reports queue_has_pending: false so Stage 2 can safely fail open.
      assert {503, %{"error" => "intake_draining", "queue_has_pending" => false}} =
               submit("agent-idle", %{
                 "client_session_id" => "s-idle",
                 "idempotency_key" => "k-idle-1",
                 "response_text" => "idle report"
               })
    end

    test "503 intake_fenced reports queue_has_pending per queue_key", %{parent: parent, dir: dir} do
      on(dir)
      start(parent, deliver: fn _ -> {:error, :failed_connect} end)

      # Queue one pending item for agent-fenced-busy, then fence the journal.
      assert {202, _} =
               submit("agent-fenced-busy", %{
                 "client_session_id" => "s-fb",
                 "idempotency_key" => "k-fb-1",
                 "response_text" => "held behind fence"
               })

      CheckinIntake.stop_under(parent)
      File.write!(Path.join(dir, "checkin-intake.fenced"), "gap")
      capture_log(fn -> start(parent, deliver: fn _ -> {:error, :failed_connect} end) end)

      assert {503, %{"error" => "intake_fenced", "queue_has_pending" => true}} =
               submit("agent-fenced-busy", %{
                 "client_session_id" => "s-fb",
                 "idempotency_key" => "k-fb-2",
                 "response_text" => "blocked behind held item"
               })

      assert {503, %{"error" => "intake_fenced", "queue_has_pending" => false}} =
               submit("agent-fenced-idle", %{
                 "client_session_id" => "s-fi",
                 "idempotency_key" => "k-fi-1",
                 "response_text" => "idle queue while fenced"
               })
    end
  end
end
