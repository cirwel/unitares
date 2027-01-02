defmodule AgentOrchestrator.WriteProfileTokenTest.FlipAtAdmission do
  @moduledoc false
  # Stands in for the profiles server on the HTTP surface. It forwards every
  # call, and before the first admission it runs `flip` (which rewrites the
  # profiles file) and has the real server reload: a reload that lands after
  # a request was prepared and write-checked, and before it is admitted.
  use GenServer

  def start_link(opts), do: GenServer.start_link(__MODULE__, opts, name: opts[:name])

  @impl true
  def init(opts), do: {:ok, %{real: opts[:real], flip: opts[:flip]}}

  @impl true
  def handle_call({:admit, _, _, _} = call, _from, %{flip: flip} = state) when flip != nil do
    flip.()
    send(state.real, :reload)
    {:reply, GenServer.call(state.real, call), %{state | flip: nil}}
  end

  def handle_call(call, _from, state), do: {:reply, GenServer.call(state.real, call), state}

  @impl true
  def handle_cast(cast, state) do
    GenServer.cast(state.real, cast)
    {:noreply, state}
  end
end

defmodule AgentOrchestrator.WriteProfileTokenTest do
  @moduledoc """
  The optional write token (`AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN`) and the
  `write_capable` profile attribute, over the HTTP surface: unset, every
  profile starts with the shared bearer; set, a write-capable profile starts
  only for the write token, and the refusal comes before admission and before
  a keyed retry is replayed.
  """
  use ExUnit.Case, async: false

  import Plug.Test
  import Plug.Conn

  alias AgentOrchestrator.HTTPAuth
  alias AgentOrchestrator.HTTPRouter
  alias AgentOrchestrator.MemoryIdempotencyLedger
  alias AgentOrchestrator.Profiles

  @moduletag :tmp_dir
  @moduletag :capture_log
  @shared "test-bearer-token"
  @write "test-write-token"
  @variable "AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN"
  @bearers ["AGENT_ORCHESTRATOR_BEARER_TOKEN", @variable]
  @print_names "env | grep -E '^(PATH|AGENT_ORCHESTRATOR_(WRITE_)?BEARER_TOKEN)=' | cut -d= -f1"

  defp profile(overrides) do
    Map.merge(
      %{
        "cmd" => "/bin/sh",
        "args" => ["-c", "sleep 5"],
        "env" => %{"inherit" => ["PATH"]},
        "lease" => false,
        "max_runtime_ms" => 10_000,
        "max_output_lines" => 50,
        "max_concurrent" => 1,
        "max_per_hour" => 3
      },
      overrides
    )
  end

  defp document(profiles),
    do: Jason.encode!(%{"schema" => "unitares.orchestrator_profiles.v1", "profiles" => profiles})

  setup %{tmp_dir: dir} do
    MemoryIdempotencyLedger.clear()
    Application.put_env(:agent_orchestrator, :bearer_token, @shared)
    Application.put_env(:agent_orchestrator, :lease_plane_bearer_token, nil)
    Application.delete_env(:agent_orchestrator, :write_bearer_token)

    path = Path.join(dir, "profiles.json")

    File.write!(
      path,
      document(%{
        # Named so that nothing in a name says which profile is write-capable.
        "alpha" => profile(%{"write_capable" => true}),
        "beta" => profile(%{}),
        "gamma" => profile(%{"write_capable" => false}),
        # Prints the names (never the values) of PATH and of either bearer in
        # its environment.
        "delta" => profile(%{"args" => ["-c", @print_names]})
      })
    )

    File.chmod!(path, 0o600)
    File.chmod!(dir, 0o700)
    name = :"write_profiles_#{System.unique_integer([:positive])}"

    start_supervised!(
      {Profiles, name: name, file: path, reload_ms: 60_000, environ: &System.get_env/0},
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

  # From now on, a reload marks or unmarks `profile` just before admission.
  defp flip_at_admission(name, path, profile, write_capable) do
    proxy = :"flip_#{System.unique_integer([:positive])}"

    flip = fn ->
      File.write!(
        path,
        document(%{
          "alpha" => profile(%{"write_capable" => true}),
          "beta" => profile(%{}),
          "gamma" => profile(%{"write_capable" => false}),
          profile => profile(%{"write_capable" => write_capable})
        })
      )
    end

    start_supervised!(
      {AgentOrchestrator.WriteProfileTokenTest.FlipAtAdmission,
       name: proxy, real: name, flip: flip},
      id: proxy
    )

    Application.put_env(:agent_orchestrator, :profiles_server, proxy)
  end

  defp set_write_token(value \\ @write),
    do: Application.put_env(:agent_orchestrator, :write_bearer_token, value)

  defp post(token, profile, key \\ nil) do
    conn =
      conn(:post, "/v1/agents", Jason.encode!(%{"profile" => profile}))
      |> put_req_header("content-type", "application/json")
      |> put_req_header("authorization", "Bearer " <> token)

    conn = if key, do: put_req_header(conn, "idempotency-key", key), else: conn
    conn = HTTPRouter.call(conn, HTTPRouter.init([]))
    {conn.status, Jason.decode!(conn.resp_body)}
  end

  defp get(token, path) do
    conn =
      conn(:get, path)
      |> put_req_header("authorization", "Bearer " <> token)
      |> HTTPRouter.call(HTTPRouter.init([]))

    {conn.status, Jason.decode!(conn.resp_body)}
  end

  defp stop(id) do
    AgentOrchestrator.stop(id, :test_cleanup)
    Process.sleep(50)
  end

  describe "the attribute" do
    test "is read from the file, false when absent, and refused unless a boolean" do
      assert {:ok, profiles} =
               Profiles.parse(
                 document(%{"a" => profile(%{"write_capable" => true}), "b" => profile(%{})})
               )

      assert profiles["a"].write_capable == true
      assert profiles["b"].write_capable == false

      for bad <- ["true", 1, nil, "yes"] do
        assert {:error, "profile a: write_capable must be true or false"} =
                 Profiles.parse(document(%{"a" => profile(%{"write_capable" => bad})}))
      end
    end

    test "leaves the profile's digest alone, so marking one keeps its keyed retries" do
      {:ok, marked} = Profiles.parse(document(%{"a" => profile(%{"write_capable" => true})}))
      {:ok, plain} = Profiles.parse(document(%{"a" => profile(%{})}))
      assert marked["a"].digest == plain["a"].digest
      # The admission revision does move with it, and is the digest otherwise.
      refute marked["a"].revision == plain["a"].revision
      assert plain["a"].revision == plain["a"].digest
    end

    test "a change of the attribute alone is a changed profile at admission", %{
      name: name,
      path: path
    } do
      {:ok, unmarked} = Profiles.prepare(name, %{"profile" => "beta"})
      {:ok, marked} = Profiles.prepare(name, %{"profile" => "alpha"})

      File.write!(
        path,
        document(%{"alpha" => profile(%{}), "beta" => profile(%{"write_capable" => true})})
      )

      send(name, :reload)

      assert {:error, :profile_changed, _} =
               Profiles.admit(name, "beta", unmarked.revision, "ex-flip-1")

      assert {:error, :profile_changed, _} =
               Profiles.admit(name, "alpha", marked.revision, "ex-flip-2")

      # The retry digest is the same before and after, in both directions.
      assert {:ok, %{digest: beta, write_capable: true}} =
               Profiles.prepare(name, %{"profile" => "beta"})

      assert {:ok, %{digest: alpha, write_capable: false}} =
               Profiles.prepare(name, %{"profile" => "alpha"})

      assert beta == unmarked.digest and alpha == marked.digest
    end

    test "is reported by prepare and by status, by attribute", %{name: name} do
      assert {:ok, %{write_capable: true}} = Profiles.prepare(name, %{"profile" => "alpha"})
      assert {:ok, %{write_capable: false}} = Profiles.prepare(name, %{"profile" => "beta"})
      assert {:ok, %{write_capable: false}} = Profiles.prepare(name, %{"profile" => "gamma"})
      assert %{write_capable: ["alpha"]} = Profiles.status(name)
    end
  end

  describe "no write token configured" do
    test "the shared bearer starts a write-capable profile, as before" do
      assert {201, %{"profile" => "alpha", "execution_id" => id}} = post(@shared, "alpha")
      stop(id)
      assert {201, _} = post(@shared, "beta")
      assert {200, %{"write_token" => "unset"}} = get(@shared, "/v1/health")
      assert {200, %{"profiles" => %{"write_capable" => ["alpha"]}}} = get(@shared, "/v1/health")
    end

    test "an empty or blank value is no token at all" do
      # Three: the profile admits three starts an hour.
      for blank <- ["", " \t\n", nil] do
        set_write_token(blank)
        assert HTTPAuth.write_token() == nil
        assert {201, %{"execution_id" => id}} = post(@shared, "alpha")
        stop(id)
        # A blank value is not a credential either.
        assert {401, _} = get(blank || "", "/v1/health")
      end
    end
  end

  describe "a write token configured" do
    setup do
      set_write_token()
      :ok
    end

    test "the shared bearer is refused for a write-capable profile, by typed error" do
      assert {403, body} = post(@shared, "alpha")
      assert body["ok"] == false
      assert body["error"] == "write_profile_requires_write_token"
      assert body["reason"] =~ @variable
      refute Map.has_key?(body, "execution_id")
      refute body["reason"] =~ @write
      assert AgentOrchestrator.list() == []
    end

    test "the shared bearer still starts the profiles that are not write-capable" do
      assert {201, %{"profile" => "beta"}} = post(@shared, "beta")
      assert {201, %{"profile" => "gamma"}} = post(@shared, "gamma")
    end

    test "the write token starts a write-capable profile" do
      assert {201, %{"profile" => "alpha", "execution_id" => id}} = post(@write, "alpha")
      assert id in AgentOrchestrator.list()
    end

    test "the write token is accepted wherever the shared bearer is" do
      assert {201, %{"profile" => "beta"}} = post(@write, "beta")
      assert {200, %{"write_token" => "set"}} = get(@write, "/v1/health")
      assert {200, _} = get(@write, "/v1/executions")
      assert {200, %{"write_token" => "set"}} = get(@shared, "/v1/health")
    end

    test "a bearer that is neither token is still 401" do
      assert {401, _} = post("nope", "alpha")
      assert {401, _} = get(@write <> "x", "/v1/health")
    end

    test "a refusal takes no slot and charges nothing" do
      # max_concurrent is 1 and max_per_hour 3: four refusals would exhaust
      # either if a refused request reached admission.
      for _ <- 1..4, do: assert({403, _} = post(@shared, "alpha"))
      assert {201, _} = post(@write, "alpha")
    end

    test "a keyed retry of a write-capable start is not replayed to the shared bearer" do
      assert {201, %{"execution_id" => id}} = post(@write, "alpha", "key-w")

      assert {403, body} = post(@shared, "alpha", "key-w")
      assert body["error"] == "write_profile_requires_write_token"
      refute Map.has_key?(body, "execution_id")
      refute Jason.encode!(body) =~ id

      # The key is untouched: its holder still replays.
      assert {200, %{"execution_id" => ^id, "idempotent" => true}} =
               post(@write, "alpha", "key-w")
    end

    test "a refused keyed request reserves nothing under its key" do
      assert {403, _} = post(@shared, "alpha", "key-fresh")
      assert {201, %{"idempotent" => false}} = post(@write, "alpha", "key-fresh")
    end

    test "a start made before the token was set is not replayed to the shared bearer" do
      Application.delete_env(:agent_orchestrator, :write_bearer_token)
      assert {201, %{"execution_id" => id}} = post(@shared, "alpha", "key-old")
      assert {200, %{"execution_id" => ^id}} = post(@shared, "alpha", "key-old")

      set_write_token()
      assert {403, body} = post(@shared, "alpha", "key-old")
      refute Map.has_key?(body, "execution_id")
      assert {200, %{"execution_id" => ^id}} = post(@write, "alpha", "key-old")
    end

    test "the key of a write-capable start conflicts, without its id, under another profile" do
      assert {201, %{"execution_id" => id}} = post(@write, "alpha", "key-x")
      assert {409, body} = post(@shared, "beta", "key-x")
      assert body["error"] == "idempotency_conflict"
      refute Jason.encode!(body) =~ id
    end

    test "a token no header can carry refuses the profile for every caller" do
      set_write_token("line\nbreak")
      assert {403, _} = post(@shared, "alpha")
      assert {201, _} = post(@shared, "beta")
    end

    test "the scheme is case-insensitive for the write token too" do
      conn =
        conn(:post, "/v1/agents", Jason.encode!(%{"profile" => "alpha"}))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "bearer " <> @write)
        |> HTTPRouter.call(HTTPRouter.init([]))

      assert conn.status == 201
    end

    test "no shared bearer configured is still 503, whatever is presented" do
      Application.delete_env(:agent_orchestrator, :bearer_token)
      assert {503, _} = post(@write, "alpha")
      Application.put_env(:agent_orchestrator, :bearer_token, @shared)
    end
  end

  describe "a reload that changes the attribute between the write check and admission" do
    setup do
      set_write_token()
      :ok
    end

    test "unmarked to marked: the shared bearer's request is refused as changed, nothing starts",
         %{name: name, path: path} do
      flip_at_admission(name, path, "beta", true)

      # Prepared and write-checked while beta is unmarked; marked by admission.
      assert {409, body} = post(@shared, "beta")
      assert body["error"] == "profile_changed"
      refute Map.has_key?(body, "execution_id")
      assert AgentOrchestrator.list() == []
      assert %{write_capable: ["alpha", "beta"]} = Profiles.status(name)

      # The retry meets the write check on the profile as now loaded.
      assert {403, %{"error" => "write_profile_requires_write_token"}} = post(@shared, "beta")
      assert AgentOrchestrator.list() == []
      assert {201, _} = post(@write, "beta")
    end

    test "unmarked to marked, keyed: nothing starts and the key is not spent", %{
      name: name,
      path: path
    } do
      flip_at_admission(name, path, "beta", true)

      assert {409, %{"error" => "profile_changed"}} = post(@shared, "beta", "key-flip")
      assert AgentOrchestrator.list() == []
      assert {403, _} = post(@shared, "beta", "key-flip")
      assert AgentOrchestrator.list() == []
      assert {201, %{"idempotent" => false}} = post(@write, "beta", "key-flip")
    end

    test "marked to unmarked: the request is refused as changed, and a retry starts", %{
      name: name,
      path: path
    } do
      flip_at_admission(name, path, "alpha", false)

      assert {409, %{"error" => "profile_changed"}} = post(@write, "alpha", "key-back")
      assert AgentOrchestrator.list() == []
      assert %{write_capable: []} = Profiles.status(name)

      # Unmarked now, so either bearer starts it; the same key is a new start.
      assert {201, %{"execution_id" => id, "idempotent" => false}} =
               post(@shared, "alpha", "key-back")

      assert {200, %{"execution_id" => ^id}} = post(@write, "alpha", "key-back")
    end

    test "a keyed start made before the profile was marked still replays to the write token", %{
      name: name,
      path: path
    } do
      assert {201, %{"execution_id" => id}} = post(@shared, "beta", "key-kept")

      File.write!(
        path,
        document(%{"alpha" => profile(%{}), "beta" => profile(%{"write_capable" => true})})
      )

      send(name, :reload)
      assert {403, _} = post(@shared, "beta", "key-kept")

      assert {200, %{"execution_id" => ^id, "idempotent" => true}} =
               post(@write, "beta", "key-kept")
    end
  end

  describe "the tokens stay with the orchestrator" do
    setup do
      saved =
        for name <- @bearers, do: {name, System.get_env(name)}

      on_exit(fn ->
        Enum.each(saved, fn
          {name, nil} -> System.delete_env(name)
          {name, value} -> System.put_env(name, value)
        end)
      end)

      System.put_env("AGENT_ORCHESTRATOR_BEARER_TOKEN", @shared)
      System.put_env(@variable, @write)
      set_write_token()
      :ok
    end

    test "a profile-launched child gets neither bearer from the orchestrator's environment" do
      # The profiles server reads the real environment, which holds both.
      assert Enum.all?(@bearers, &is_binary(System.get_env(&1)))
      assert {201, %{"execution_id" => id}} = post(@shared, "delta")
      assert {:ok, %{exit_status: 0, output: names}} = AgentOrchestrator.await(id, 5_000)
      assert names == ["PATH"]
    end

    test "a profile that names either bearer is refused when the file is read" do
      for bearer <- @bearers,
          {where, overrides} <- [
            {"inherited", %{"env" => %{"inherit" => ["PATH", bearer]}}},
            {"fixed", %{"env" => %{"inherit" => ["PATH"], "set" => %{bearer => "value"}}}},
            {"secret name",
             %{"env" => %{"inherit" => ["PATH"], "secrets" => %{bearer => "HOME"}}}},
            {"secret source",
             %{"env" => %{"inherit" => ["PATH"], "secrets" => %{"OTHER_NAME" => bearer}}}},
            {"caller variable", %{"vars" => %{bearer => %{"max_bytes" => 64}}}}
          ] do
        assert {:error, reason} = Profiles.parse(document(%{"a" => profile(overrides)})),
               "#{bearer} as #{where} was accepted"

        assert reason =~ bearer
        assert reason =~ "never reaches a child"
      end
    end

    test "a child gets neither bearer from a spawn's own env or secrets" do
      # Below profile validation: the runner drops both names whatever the
      # spawn's env or secrets say, and still passes the other variables.
      {:ok, id, _pid} =
        AgentOrchestrator.run(%{
          cmd: "/bin/sh",
          args: ["-c", "env | cut -d= -f1"],
          lease: false,
          env: [{"AGENT_ORCHESTRATOR_BEARER_TOKEN", "from-the-request"}, {"KEPT_PLAIN", "1"}],
          secret_env: fn -> [{@variable, "from-a-secret"}, {"KEPT_SECRET", "kept-secret"}] end
        })

      assert {:ok, %{exit_status: 0, output: names}} = AgentOrchestrator.await(id, 5_000)
      assert "KEPT_PLAIN" in names
      assert "KEPT_SECRET" in names
      for bearer <- @bearers, do: refute(bearer in names)
    end

    test "health, a refusal and the log name the variable and never its value" do
      log =
        ExUnit.CaptureLog.capture_log(fn ->
          for token <- [@shared, @write] do
            conn =
              conn(:get, "/v1/health")
              |> put_req_header("authorization", "Bearer " <> token)
              |> HTTPRouter.call(HTTPRouter.init([]))

            assert conn.status == 200
            refute conn.resp_body =~ @write
            refute conn.resp_body =~ @shared
          end

          assert {403, body} = post(@shared, "alpha")
          refute Jason.encode!(body) =~ @write
          assert {201, %{"execution_id" => id}} = post(@write, "alpha")
          stop(id)
        end)

      refute log =~ @write
      refute log =~ @shared
    end
  end

  describe "the started log line" do
    # Keep the end-of-line assertions strict even when the terminal enables ANSI resets.
    test "names the profile of a profile spawn, and nothing of its request" do
      log =
        ExUnit.CaptureLog.capture_log([colors: [enabled: false]], fn ->
          assert {201, %{"execution_id" => id}} = post(@shared, "beta")
          stop(id)
        end)

      assert log =~ ~r/ started os_pid=\d+ lease=none cmd=\/bin\/sh profile=beta\n/
    end

    test "is unchanged for a spawn with no profile" do
      log =
        ExUnit.CaptureLog.capture_log([colors: [enabled: false]], fn ->
          {:ok, id, _pid} = AgentOrchestrator.run(%{cmd: "sleep", args: ["5"]})
          stop(id)
        end)

      assert log =~ ~r/ started os_pid=\d+ lease=none cmd=sleep\n/
      refute log =~ "profile="
    end
  end
end
