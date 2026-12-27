defmodule AgentOrchestrator.WriteRunRoutesTest do
  @moduledoc """
  The routes that list, read, await and stop an execution, for an execution
  started from a `write_capable` profile. No write token configured, they
  answer the shared bearer as before. One configured, they answer the shared
  bearer for such an execution exactly as they answer an unknown id, the list
  routes leave it out, and the write token sees everything.
  """
  use ExUnit.Case, async: false

  import Plug.Test
  import Plug.Conn

  alias AgentOrchestrator.AgentRunner
  alias AgentOrchestrator.HTTPRouter
  alias AgentOrchestrator.MemoryIdempotencyLedger
  alias AgentOrchestrator.Profiles

  @moduletag :tmp_dir
  @moduletag :capture_log
  @shared "test-bearer-token"
  @write "test-write-token"
  @unknown "ex-00000000-0000-4000-8000-000000000000"

  # Every route that names one execution: {method, path suffix}.
  @run_routes [
    {:get, "/v1/executions/", ""},
    {:post, "/v1/executions/", "/await"},
    {:delete, "/v1/executions/", ""},
    {:get, "/v1/agents/", ""},
    {:post, "/v1/agents/", "/await"},
    {:delete, "/v1/agents/", ""}
  ]

  defp profile(overrides) do
    Map.merge(
      %{
        "cmd" => "/bin/sh",
        "args" => ["-c", "sleep 5"],
        "env" => %{"inherit" => ["PATH"]},
        "lease" => false,
        "max_runtime_ms" => 10_000,
        "max_output_lines" => 50,
        "max_concurrent" => 4,
        "max_per_hour" => 20
      },
      overrides
    )
  end

  defp profiles(alpha_write_capable) do
    %{
      # Named so that nothing in a name says which profile is write-capable.
      "alpha" => profile(%{"write_capable" => alpha_write_capable}),
      "beta" => profile(%{}),
      # Exits at once, leaving a retained result.
      "gamma" => profile(%{"write_capable" => true, "args" => ["-c", "echo finished"]}),
      "delta" => profile(%{"args" => ["-c", "echo finished"]})
    }
  end

  defp write_profiles(path, alpha_write_capable) do
    File.write!(
      path,
      Jason.encode!(%{
        "schema" => "unitares.orchestrator_profiles.v1",
        "profiles" => profiles(alpha_write_capable)
      })
    )

    File.chmod!(path, 0o600)
  end

  setup %{tmp_dir: dir} do
    MemoryIdempotencyLedger.clear()
    Application.put_env(:agent_orchestrator, :bearer_token, @shared)
    Application.put_env(:agent_orchestrator, :lease_plane_bearer_token, nil)
    Application.delete_env(:agent_orchestrator, :write_bearer_token)

    path = Path.join(dir, "profiles.json")
    write_profiles(path, true)
    File.chmod!(dir, 0o700)
    name = :"write_run_routes_#{System.unique_integer([:positive])}"

    start_supervised!(
      {Profiles,
       name: name, file: path, reload_ms: 60_000, environ: fn -> %{"PATH" => "/bin"} end},
      id: name
    )

    Application.put_env(:agent_orchestrator, :profiles_server, name)

    on_exit(fn ->
      Application.delete_env(:agent_orchestrator, :write_bearer_token)
      Application.delete_env(:agent_orchestrator, :profiles_server)
      Enum.each(AgentOrchestrator.list(), &AgentOrchestrator.stop(&1, :test_cleanup))
    end)

    %{name: name, path: path}
  end

  defp set_write_token(value \\ @write),
    do: Application.put_env(:agent_orchestrator, :write_bearer_token, value)

  defp request(token, method, path, body \\ nil) do
    conn =
      conn(method, path, body && Jason.encode!(body))
      |> put_req_header("content-type", "application/json")
      |> put_req_header("authorization", "Bearer " <> token)
      |> HTTPRouter.call(HTTPRouter.init([]))

    {conn.status, Jason.decode!(conn.resp_body)}
  end

  defp start(token, profile) do
    {201, %{"execution_id" => id}} = request(token, :post, "/v1/agents", %{"profile" => profile})
    id
  end

  # Start a profile that exits at once and wait until only its retained
  # result is left.
  defp start_finished(token, profile) do
    id = start(token, profile)
    {:ok, _result} = AgentOrchestrator.await(id, 5_000)
    wait_until(fn -> id not in AgentOrchestrator.list() end)
    id
  end

  defp wait_until(fun, attempts \\ 100) do
    cond do
      fun.() ->
        :ok

      attempts == 0 ->
        flunk("condition not reached")

      true ->
        Process.sleep(10)
        wait_until(fun, attempts - 1)
    end
  end

  defp body_for(:post), do: %{"timeout_ms" => 5_000}
  defp body_for(_method), do: nil

  describe "no write token configured" do
    test "the shared bearer reads, lists and stops a write-capable execution, as before" do
      id = start(@shared, "alpha")

      assert {200, %{"result" => %{"execution_id" => ^id, "running" => true}}} =
               request(@shared, :get, "/v1/executions/" <> id)

      assert {200, %{"result" => %{"execution_id" => ^id}}} =
               request(@shared, :get, "/v1/agents/" <> id)

      assert {200, %{"executions" => [^id], "count" => 1, "execution_details" => [details]}} =
               request(@shared, :get, "/v1/executions")

      assert details["write_capable"] == true
      assert {200, %{"agents" => [^id], "count" => 1}} = request(@shared, :get, "/v1/agents")

      assert {504, %{"error" => "await_timeout"}} =
               request(@shared, :post, "/v1/executions/#{id}/await", %{"timeout_ms" => 50})

      assert {504, %{"error" => "await_timeout"}} =
               request(@shared, :post, "/v1/agents/#{id}/await", %{"timeout_ms" => 50})

      assert {200, %{"execution_id" => ^id}} = request(@shared, :delete, "/v1/executions/" <> id)
    end

    test "the compatibility stop route stops it too" do
      id = start(@shared, "alpha")
      assert {200, %{"execution_id" => ^id}} = request(@shared, :delete, "/v1/agents/" <> id)
    end

    test "the shared bearer reads and awaits a finished write-capable execution, as before" do
      id = start_finished(@shared, "gamma")

      assert {200, %{"result" => %{"output" => ["finished"], "running" => false}}} =
               request(@shared, :get, "/v1/executions/" <> id)

      assert {200, %{"result" => %{"output" => ["finished"]}}} =
               request(@shared, :post, "/v1/executions/#{id}/await", %{})
    end
  end

  describe "a write token configured, the shared bearer, a write-capable execution" do
    setup do
      set_write_token()
      :ok
    end

    for {method, prefix, suffix} <- @run_routes do
      test "#{method} #{prefix}:id#{suffix} answers as it does for an unknown id" do
        id = start(@write, "alpha")
        method = unquote(method)
        unknown = request(@shared, method, unquote(prefix) <> @unknown <> unquote(suffix))

        started = System.monotonic_time(:millisecond)

        refused =
          request(@shared, method, unquote(prefix) <> id <> unquote(suffix), body_for(method))

        elapsed = System.monotonic_time(:millisecond) - started

        assert {404, %{"ok" => false, "error" => "not_found"}} = refused
        # Nothing in the refusal tells it from the unknown id's answer.
        assert refused == unknown
        # Refused before the route acts: an await does not wait on the run,
        # and a stop leaves it running.
        assert elapsed < 2_000
        assert id in AgentOrchestrator.list()

        assert {200, %{"result" => %{"running" => true}}} =
                 request(@write, :get, "/v1/executions/" <> id)
      end
    end

    for {method, prefix, suffix} <- @run_routes, method != :delete do
      test "#{method} #{prefix}:id#{suffix} answers the same for a finished execution" do
        id = start_finished(@write, "gamma")
        method = unquote(method)
        path = unquote(prefix) <> id <> unquote(suffix)

        assert {404, %{"ok" => false, "error" => "not_found"} = body} =
                 request(@shared, method, path, body_for(method))

        refute Map.has_key?(body, "result")

        assert {200, %{"result" => %{"output" => ["finished"]}}} =
                 request(@write, method, path, body_for(method))
      end
    end

    test "both list routes leave it out, and count without it" do
      hidden = start(@write, "alpha")
      shown = start(@shared, "beta")

      assert {200, %{"executions" => [^shown], "count" => 1, "execution_details" => [details]}} =
               request(@shared, :get, "/v1/executions")

      assert details["execution_id"] == shown
      assert details["write_capable"] == false
      assert {200, %{"agents" => [^shown], "count" => 1}} = request(@shared, :get, "/v1/agents")
      assert hidden in AgentOrchestrator.list()
    end

    test "an execution started before the token was set is held to it afterwards" do
      Application.delete_env(:agent_orchestrator, :write_bearer_token)
      id = start(@shared, "alpha")
      assert {200, _} = request(@shared, :get, "/v1/executions/" <> id)

      set_write_token()
      assert {404, %{"error" => "not_found"}} = request(@shared, :get, "/v1/executions/" <> id)
      assert {200, %{"agents" => []}} = request(@shared, :get, "/v1/agents")
      assert {200, _} = request(@write, :get, "/v1/executions/" <> id)
    end

    test "the execution keeps the attribute it started with when its profile is unmarked", %{
      name: name,
      path: path
    } do
      id = start(@write, "alpha")

      write_profiles(path, false)
      send(name, :reload)
      assert "alpha" not in Profiles.status(name).write_capable

      assert AgentRunner.write_capable?(id) == {:ok, true}
      assert {404, %{"error" => "not_found"}} = request(@shared, :get, "/v1/executions/" <> id)
      assert {404, %{"error" => "not_found"}} = request(@shared, :delete, "/v1/executions/" <> id)
      assert {200, %{"executions" => []}} = request(@shared, :get, "/v1/executions")

      # A start made after the reload is not write-capable, and is not held.
      later = start(@shared, "alpha")
      assert AgentRunner.write_capable?(later) == {:ok, false}
      assert {200, _} = request(@shared, :get, "/v1/executions/" <> later)
    end

    test "an execution marked after it started is not held", %{name: name, path: path} do
      write_profiles(path, false)
      send(name, :reload)
      assert "alpha" not in Profiles.status(name).write_capable
      id = start(@shared, "alpha")

      write_profiles(path, true)
      send(name, :reload)
      assert "alpha" in Profiles.status(name).write_capable

      assert {200, _} = request(@shared, :get, "/v1/executions/" <> id)
      assert {200, %{"agents" => [^id]}} = request(@shared, :get, "/v1/agents")
    end
  end

  describe "a write token configured, everything else" do
    setup do
      set_write_token()
      :ok
    end

    test "the shared bearer keeps every route for an execution that is not write-capable" do
      id = start(@shared, "beta")

      assert {200, %{"result" => %{"execution_id" => ^id}}} =
               request(@shared, :get, "/v1/executions/" <> id)

      assert {200, _} = request(@shared, :get, "/v1/agents/" <> id)

      assert {504, %{"error" => "await_timeout"}} =
               request(@shared, :post, "/v1/executions/#{id}/await", %{"timeout_ms" => 50})

      assert {200, %{"agents" => [^id]}} = request(@shared, :get, "/v1/agents")
      assert {200, %{"execution_id" => ^id}} = request(@shared, :delete, "/v1/executions/" <> id)

      finished = start_finished(@shared, "delta")

      assert {200, %{"result" => %{"output" => ["finished"]}}} =
               request(@shared, :get, "/v1/executions/" <> finished)
    end

    test "a raw spawn through the in-VM API is not write-capable" do
      {:ok, id, _pid} = AgentOrchestrator.run(%{cmd: "/bin/sh", args: ["-c", "sleep 5"]})
      assert AgentRunner.write_capable?(id) == {:ok, false}
      assert {200, _} = request(@shared, :get, "/v1/executions/" <> id)
      assert {200, %{"agents" => [^id]}} = request(@shared, :get, "/v1/agents")
    end

    test "the write token reads, lists, awaits and stops every execution" do
      write_run = start(@write, "alpha")
      other = start(@shared, "beta")
      both = Enum.sort([write_run, other])

      assert {200, %{"executions" => ^both, "count" => 2, "execution_details" => details}} =
               request(@write, :get, "/v1/executions")

      assert Enum.find(details, &(&1["execution_id"] == write_run))["write_capable"] == true
      assert {200, %{"agents" => agents, "count" => 2}} = request(@write, :get, "/v1/agents")
      assert Enum.sort(agents) == both

      assert {200, %{"result" => %{"execution_id" => ^write_run}}} =
               request(@write, :get, "/v1/agents/" <> write_run)

      assert {504, %{"error" => "await_timeout", "execution_id" => ^write_run}} =
               request(@write, :post, "/v1/executions/#{write_run}/await", %{"timeout_ms" => 50})

      assert {504, _} =
               request(@write, :post, "/v1/agents/#{write_run}/await", %{"timeout_ms" => 50})

      assert {200, %{"execution_id" => ^write_run}} =
               request(@write, :delete, "/v1/executions/" <> write_run)

      assert {200, %{"execution_id" => ^other}} =
               request(@write, :delete, "/v1/agents/" <> other)
    end

    test "an unknown id is not found for either token" do
      assert AgentRunner.write_capable?(@unknown) == {:error, :not_found}

      for token <- [@shared, @write], {method, prefix, suffix} <- @run_routes do
        assert {404, %{"error" => "not_found"}} =
                 request(token, method, prefix <> @unknown <> suffix, body_for(method))
      end
    end

    test "a bearer that is neither token is still 401 on these routes" do
      id = start(@write, "alpha")
      assert {401, _} = request("neither", :get, "/v1/executions/" <> id)
      assert {401, _} = request("neither", :get, "/v1/executions")
      assert {401, _} = request("neither", :delete, "/v1/executions/" <> id)
    end
  end
end
