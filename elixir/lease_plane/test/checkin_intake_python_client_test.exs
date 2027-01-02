defmodule UnitaresLeasePlane.CheckinIntake.PythonClientTest do
  use ExUnit.Case, async: false

  alias UnitaresLeasePlane.CheckinIntake.PythonClient

  defmodule Stub do
    @moduledoc false
    import Plug.Conn

    def init(opts), do: opts

    def call(%{method: "GET"} = conn, _opts) do
      send(
        :persistent_term.get({__MODULE__, :test}),
        {:listing, conn.request_path, conn.query_string}
      )

      {status, reply} = :persistent_term.get({__MODULE__, :tools})
      send_resp(conn, status, reply)
    end

    def call(conn, _opts) do
      {:ok, body, conn} = read_body(conn)
      test = :persistent_term.get({__MODULE__, :test})

      send(
        test,
        {:request, conn.request_path, get_req_header(conn, "authorization"), body,
         %{
           intake: get_req_header(conn, "x-unitares-checkin-intake"),
           intake_bearer: get_req_header(conn, "x-unitares-intake-bearer"),
           received_at: get_req_header(conn, "x-unitares-checkin-received-at")
         }}
      )

      case :persistent_term.get({__MODULE__, :reply}) do
        {:sleep, ms, status, reply} ->
          Process.sleep(ms)
          send_resp(conn, status, reply)

        {status, reply} ->
          send_resp(conn, status, reply)
      end
    end
  end

  setup do
    :ok = PythonClient.ensure_profile()
    :persistent_term.put({Stub, :test}, self())
    :persistent_term.put({Stub, :reply}, {200, ~s({"result":{}})})
    tools(["idempotency_key", "receipt_only"])
    Application.delete_env(:lease_plane, :checkin_intake_receipt_lookup)
    on_exit(fn -> Application.delete_env(:lease_plane, :checkin_intake_receipt_lookup) end)

    server =
      start_supervised!({Bandit, plug: Stub, ip: {127, 0, 0, 1}, port: 0, startup_log: false})

    {:ok, {_ip, port}} = ThousandIsland.listener_info(server)
    {:ok, opts: [url: "http://127.0.0.1:#{port}/", token: "stub-token"]}
  end

  test "a caller that is killed takes its request with it" do
    {:ok, listen} = :gen_tcp.listen(0, [:binary, active: false, ip: {127, 0, 0, 1}])
    {:ok, port} = :inet.port(listen)
    opts = [url: "http://127.0.0.1:#{port}", timeout_ms: 60_000]

    caller = spawn(fn -> PythonClient.deliver(item(%{"response_text" => "x"}), opts) end)
    {:ok, socket} = :gen_tcp.accept(listen, 5_000)
    {:ok, "POST " <> _} = :gen_tcp.recv(socket, 0, 5_000)
    Process.exit(caller, :kill)

    # The server never answers; the connection is closed from the far side.
    assert closed?(socket)
    :gen_tcp.close(listen)
  end

  defp closed?(socket) do
    case :gen_tcp.recv(socket, 0, 5_000) do
      {:ok, _rest_of_request} -> closed?(socket)
      {:error, reason} -> reason == :closed
    end
  end

  defp tools(parameters) do
    listing = %{
      "tools" => [
        %{
          "type" => "function",
          "function" => %{
            "name" => "other",
            "parameters" => %{"properties" => %{"receipt_only" => %{}}}
          }
        },
        %{
          "type" => "function",
          "function" => %{
            "name" => "process_agent_update",
            "parameters" => %{"type" => "object", "properties" => Map.new(parameters, &{&1, %{}})}
          }
        }
      ]
    }

    :persistent_term.put({Stub, :tools}, {200, Jason.encode!(listing)})
  end

  defp item(arguments, key \\ "key-1"),
    do: %{id: "i", key: key, queue_key: "q", payload: %{"arguments" => arguments}}

  defp reply(status \\ 200, body),
    do: :persistent_term.put({Stub, :reply}, {status, Jason.encode!(body)})

  defp request do
    assert_receive {:request, path, auth, body, _intake_headers}, 5_000
    {path, auth, Jason.decode!(body)}
  end

  defp request_with_headers do
    assert_receive {:request, path, auth, body, intake_headers}, 5_000
    {path, auth, Jason.decode!(body), intake_headers}
  end

  describe "deliver/2" do
    test "posts the stored arguments with the effective key and the bearer", %{opts: opts} do
      reply(%{"result" => %{"checkpoint" => %{"status" => "accepted", "checkpoint_id" => "c1"}}})

      assert {:ok, 200, %{"result" => %{"checkpoint" => %{"checkpoint_id" => "c1"}}}} =
               PythonClient.deliver(
                 item(%{"response_text" => "x", "idempotency_key" => "other"}),
                 opts
               )

      assert {"/v1/tools/call", ["Bearer stub-token"], sent} = request()
      assert sent["name"] == "process_agent_update"
      assert sent["arguments"] == %{"response_text" => "x", "idempotency_key" => "key-1"}
    end

    test "never sends a delivery as a lookup", %{opts: opts} do
      PythonClient.deliver(item(%{"receipt_only" => true, "a" => 1}), opts)
      {_, _, sent} = request()
      refute Map.has_key?(sent["arguments"], "receipt_only")
    end

    test "passes the status and a body that is not JSON through", %{opts: opts} do
      :persistent_term.put({Stub, :reply}, {502, "bad gateway"})
      assert {:ok, 502, "bad gateway"} = PythonClient.deliver(item(%{}), opts)
    end

    test "reports only the kind of a transport failure" do
      assert {:error, :failed_connect} =
               PythonClient.deliver(item(%{"secret" => "s"}),
                 url: "http://127.0.0.1:1",
                 connect_timeout_ms: 500
               )
    end

    test "a slow reply past the limit is a timeout", %{opts: opts} do
      :persistent_term.put({Stub, :reply}, {:sleep, 600, 200, "{}"})

      assert {:error, :timeout} =
               PythonClient.deliver(item(%{}), Keyword.put(opts, :timeout_ms, 100))
    end

    test "a client whose process is gone reports that, without the request", %{opts: opts} do
      :ok = :inets.stop(:httpc, PythonClient.profile())
      on_exit(fn -> PythonClient.ensure_profile() end)

      log =
        ExUnit.CaptureLog.capture_log(fn ->
          assert {:error, :http_client_down} =
                   PythonClient.deliver(item(%{"secret" => "s3cret-argument"}), opts)

          assert {:error, {:lookup_capability_unknown, :http_client_down}} =
                   PythonClient.lookup(item(%{}), opts)
        end)

      refute log =~ "s3cret-argument"
      refute log =~ "stub-token"
      :ok = PythonClient.ensure_profile()
    end

    test "an item without stored arguments is refused before any request", %{opts: opts} do
      assert {:error, :malformed_item} = PythonClient.deliver(%{key: "k", payload: "x"}, opts)
      refute_receive {:request, _, _, _, _}, 100
    end

    test "forwards opaque delivery_grant and internal intake headers on deliver and lookup",
         %{opts: opts} do
      reply(%{"result" => %{"checkpoint" => %{"status" => "accepted", "checkpoint_id" => "c1"}}})
      received = ~U[2027-01-02 14:00:00Z]

      grant_item = %{
        id: "i-grant",
        key: "key-grant",
        queue_key: "agent-1",
        received_at: received,
        payload: %{
          "arguments" => %{"response_text" => "hello", "client_session_id" => "s1"},
          "delivery_grant" => "cdg.v1.opaque-payload.opaque-sig"
        }
      }

      opts_with_intake = Keyword.put(opts, :intake_token, "intake-secret-123")
      assert {:ok, 200, _} = PythonClient.deliver(grant_item, opts_with_intake)

      assert {"/v1/tools/call", ["Bearer stub-token"], sent, hdrs} = request_with_headers()
      assert sent["arguments"]["delivery_grant"] == "cdg.v1.opaque-payload.opaque-sig"
      assert sent["arguments"]["idempotency_key"] == "key-grant"
      assert hdrs.intake == ["1"]
      assert hdrs.intake_bearer == ["intake-secret-123"]
      assert hdrs.received_at == ["2027-01-02T14:00:00Z"]

      reply(%{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_NOT_FOUND"
        }
      })

      assert :not_found = PythonClient.lookup(grant_item, opts_with_intake)
      assert {"/v1/tools/call", ["Bearer stub-token"], lookup_sent, lookup_hdrs} = request_with_headers()
      assert lookup_sent["arguments"]["delivery_grant"] == "cdg.v1.opaque-payload.opaque-sig"
      assert lookup_sent["arguments"]["receipt_only"] == true
      assert lookup_hdrs.intake == ["1"]
      assert lookup_hdrs.intake_bearer == ["intake-secret-123"]

      # Stage 0 items without delivery_grant MUST NOT send intake headers even when
      # intake_token is configured, preserving Stage 0 and flag-off compatibility.
      stage0_item = item(%{"response_text" => "stage0 plain"})
      reply(%{"result" => %{"ok" => true}})
      assert {:ok, 200, _} = PythonClient.deliver(stage0_item, opts_with_intake)
      assert {"/v1/tools/call", ["Bearer stub-token"], s0_sent, s0_hdrs} = request_with_headers()
      refute Map.has_key?(s0_sent["arguments"], "delivery_grant")
      assert s0_hdrs.intake == []
      assert s0_hdrs.intake_bearer == []
      assert s0_hdrs.received_at == []
    end

    test "slow deliveries do not queue behind each other", %{opts: opts} do
      :persistent_term.put({Stub, :reply}, {:sleep, 400, 200, ~s({"result":{}})})
      started = System.monotonic_time(:millisecond)

      results =
        1..6
        |> Enum.map(fn n ->
          Task.async(fn -> PythonClient.deliver(item(%{"n" => n}), opts) end)
        end)
        |> Task.await_many(10_000)

      elapsed = System.monotonic_time(:millisecond) - started
      assert Enum.all?(results, &match?({:ok, 200, _}, &1))
      # Six in a row would take 2400 ms.
      assert elapsed < 1_500
    end
  end

  describe "lookup/2" do
    test "asks with receipt_only and the effective key", %{opts: opts} do
      reply(%{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_NOT_FOUND"
        }
      })

      assert :not_found = PythonClient.lookup(item(%{"response_text" => "x"}), opts)
      {_, _, sent} = request()

      assert sent["arguments"] == %{
               "response_text" => "x",
               "idempotency_key" => "key-1",
               "receipt_only" => true
             }
    end

    test "reads the tool listing before every lookup, so a rolled-back server is not sent one", %{
      opts: opts
    } do
      reply(%{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_NOT_FOUND"
        }
      })

      assert PythonClient.receipt_lookup_state() == "not_checked"
      assert :not_found = PythonClient.lookup(item(%{}), opts)
      assert_receive {:listing, "/v1/tools", "mode=full"}
      assert_receive {:request, _, _, _, _}
      assert PythonClient.receipt_lookup_state() == "supported"

      # The server is replaced by one that does not know the parameter.
      tools(["idempotency_key"])
      assert {:error, :lookup_unsupported} = PythonClient.lookup(item(%{}), opts)
      assert_receive {:listing, _, _}
      refute_receive {:request, _, _, _, _}, 100
      assert PythonClient.receipt_lookup_state() == "not_supported"
    end

    test "sends nothing to a server that does not declare receipt_only", %{opts: opts} do
      tools(["idempotency_key", "response_text"])

      assert {:error, :lookup_unsupported} =
               PythonClient.lookup(item(%{"response_text" => "x"}), opts)

      assert_receive {:listing, _, _}
      refute_receive {:request, _, _, _, _}, 100
      assert PythonClient.receipt_lookup_state() == "not_supported"

      # Within the recheck window the answer is remembered: no listing, no request.
      assert {:error, :lookup_unsupported} = PythonClient.lookup(item(%{}), opts)
      refute_receive {:listing, _, _}, 100
      refute_receive {:request, _, _, _, _}, 50
    end

    test "a no is asked again once the window has passed, so an updated server is found", %{
      opts: opts
    } do
      tools([])
      assert {:error, :lookup_unsupported} = PythonClient.lookup(item(%{}), opts)
      {base, :unsupported, at} = Application.get_env(:lease_plane, :checkin_intake_receipt_lookup)

      Application.put_env(
        :lease_plane,
        :checkin_intake_receipt_lookup,
        {base, :unsupported, at - 61_000}
      )

      tools(["receipt_only"])

      reply(%{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_NOT_FOUND"
        }
      })

      assert :not_found = PythonClient.lookup(item(%{}), opts)
    end

    test "a listing that cannot be read sends nothing and remembers nothing", %{opts: opts} do
      for bad <- [{503, "down"}, {200, "not json"}, {200, ~s({"tools":"x"})}] do
        :persistent_term.put({Stub, :tools}, bad)
        assert {:error, {:lookup_capability_unknown, _}} = PythonClient.lookup(item(%{}), opts)
        refute_receive {:request, _, _, _}, 50
        assert PythonClient.receipt_lookup_state() == "not_checked"
      end
    end

    test "a yes for one server is not carried to another address", %{opts: opts} do
      reply(%{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_NOT_FOUND"
        }
      })

      assert :not_found = PythonClient.lookup(item(%{}), opts)

      assert {:error, {:lookup_capability_unknown, :failed_connect}} =
               PythonClient.lookup(item(%{}), url: "http://127.0.0.1:1", connect_timeout_ms: 500)
    end
  end

  describe "read_lookup/1" do
    defp found(assessment) do
      {:ok, 200,
       %{
         "result" => %{
           "receipt_only" => true,
           "success" => true,
           "checkpoint" => %{
             "status" => "accepted",
             "checkpoint_id" => "c9",
             "assessment" => assessment
           }
         }
       }}
    end

    test "a receipt whose assessment returned is found and completed" do
      assert {:found, "c9", :completed} =
               PythonClient.read_lookup(found(%{"status" => "completed"}))
    end

    test "any other assessment status is found and unknown" do
      for status <- ["started", "not_claimed", "failed", "not_requested"] do
        assert {:found, "c9", :unknown} = PythonClient.read_lookup(found(%{"status" => status}))
      end

      assert {:found, "c9", :unknown} = PythonClient.read_lookup(found("malformed"))
    end

    test "a key bound to other content is a conflict" do
      body = %{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_KEY_CONFLICT"
        }
      }

      assert :conflict = PythonClient.read_lookup({:ok, 200, body})
    end

    test "an unreadable ledger is an error, never not-found" do
      body = %{
        "result" => %{
          "receipt_only" => true,
          "success" => false,
          "error_code" => "CHECKPOINT_LOOKUP_UNAVAILABLE"
        }
      }

      assert {:error, {:lookup_refused, "CHECKPOINT_LOOKUP_UNAVAILABLE"}} =
               PythonClient.read_lookup({:ok, 200, body})
    end

    test "a reply that does not say it was a lookup is never believed" do
      # What a server that does not know receipt_only would answer: a
      # check-in reply, here even an accepted one.
      accepted = %{
        "result" => %{
          "success" => true,
          "checkpoint" => %{"status" => "accepted", "checkpoint_id" => "c1"}
        }
      }

      assert {:error, {:lookup_not_answered, "uncoded"}} =
               PythonClient.read_lookup({:ok, 200, accepted})

      not_found = %{"result" => %{"success" => false, "error_code" => "CHECKPOINT_NOT_FOUND"}}

      assert {:error, {:lookup_refused_first, "CHECKPOINT_NOT_FOUND"}} =
               PythonClient.read_lookup({:ok, 200, not_found})

      refused = %{"result" => %{"status" => "identity_required"}}

      # Named exactly as the classifier names the delivery's own refusal.
      assert {:error, {:lookup_refused_first, "identity_required:unspecified"}} =
               PythonClient.read_lookup({:ok, 200, refused})

      fault =
        put_in(refused, ["result", "surface_context"], %{
          "identity_resolution_failure" => "pg_lookup_exception"
        })

      assert {:error, {:lookup_not_answered, "identity_required"}} =
               PythonClient.read_lookup({:ok, 200, fault})
    end

    test "a found receipt without an accepted checkpoint id is unrecognised" do
      body = %{
        "result" => %{
          "receipt_only" => true,
          "success" => true,
          "checkpoint" => %{"status" => "accepted"}
        }
      }

      assert {:error, :lookup_unrecognised} = PythonClient.read_lookup({:ok, 200, body})
    end

    test "other statuses, transport errors and odd shapes are errors" do
      assert {:error, {:lookup_http_status, 503}} = PythonClient.read_lookup({:ok, 503, %{}})
      assert {:error, :timeout} = PythonClient.read_lookup({:error, :timeout})
      assert {:error, {:lookup_http_status, 200}} = PythonClient.read_lookup({:ok, 200, "text"})
      assert {:error, :lookup_unrecognised} = PythonClient.read_lookup(:nonsense)
    end
  end
end
