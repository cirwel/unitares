defmodule UnitaresLeasePlane.CheckinIntake.PythonClientTest do
  use ExUnit.Case, async: false

  alias UnitaresLeasePlane.CheckinIntake.PythonClient

  defmodule Stub do
    @moduledoc false
    import Plug.Conn

    def init(opts), do: opts

    def call(conn, _opts) do
      {:ok, body, conn} = read_body(conn)
      test = :persistent_term.get({__MODULE__, :test})
      send(test, {:request, conn.request_path, get_req_header(conn, "authorization"), body})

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

    server =
      start_supervised!({Bandit, plug: Stub, ip: {127, 0, 0, 1}, port: 0, startup_log: false})

    {:ok, {_ip, port}} = ThousandIsland.listener_info(server)
    {:ok, opts: [url: "http://127.0.0.1:#{port}/", token: "stub-token"]}
  end

  defp item(arguments, key \\ "key-1"),
    do: %{id: "i", key: key, queue_key: "q", payload: %{"arguments" => arguments}}

  defp reply(status \\ 200, body),
    do: :persistent_term.put({Stub, :reply}, {status, Jason.encode!(body)})

  defp request do
    assert_receive {:request, path, auth, body}, 5_000
    {path, auth, Jason.decode!(body)}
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

    test "an item without stored arguments is refused before any request", %{opts: opts} do
      assert {:error, :malformed_item} = PythonClient.deliver(%{key: "k", payload: "x"}, opts)
      refute_receive {:request, _, _, _}, 100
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

      assert {:error, {:lookup_not_answered, "CHECKPOINT_NOT_FOUND"}} =
               PythonClient.read_lookup({:ok, 200, not_found})

      refused = %{"result" => %{"status" => "identity_required"}}

      assert {:error, {:lookup_not_answered, "identity_required"}} =
               PythonClient.read_lookup({:ok, 200, refused})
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
