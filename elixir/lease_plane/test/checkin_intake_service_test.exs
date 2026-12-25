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
    :checkin_intake_dir,
    :checkin_intake_start_error,
    :checkin_intake_max_arguments_bytes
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
        forwarder_opts: [observer: test, base_backoff_ms: 10, max_backoff_ms: 20]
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
end
