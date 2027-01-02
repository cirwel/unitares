defmodule AgentOrchestrator.GeneratedProfilesTest do
  @moduledoc """
  The profiles file `scripts/ops/orchestrator-profiles.py` writes
  (inference-hosts-config-v0 step 4b). `test/fixtures/generated_profiles.json`
  is its output for placeholder paths; `tests/test_orchestrator_profiles.py`
  keeps the two in step. Here the fixture must load, its requests must be
  checked as the generator intends, and each host profile must run its real
  client end to end against a stand-in CLI.
  """
  use ExUnit.Case, async: false

  import Plug.Test
  import Plug.Conn

  alias AgentOrchestrator.HTTPRouter
  alias AgentOrchestrator.MemoryIdempotencyLedger
  alias AgentOrchestrator.Profiles

  @moduletag :tmp_dir
  @token "test-bearer-token"
  @fixture Path.expand("fixtures/generated_profiles.json", __DIR__)
  @support Path.expand("../../../src/mcp_handlers/support", __DIR__)
  @clients %{
    "host.claude" => "claude_cli_client.py",
    "host.codex" => "codex_app_server_client.py",
    "host.antigravity" => "antigravity_cli_client.py",
    "host.hermes" => "hermes_cli_client.py",
    "host.muse" => "muse_cli_client.py",
    "host.grok" => "grok_cli_client.py",
    "host.opencode" => "opencode_cli_client.py"
  }
  @council ["council.claude", "council.codex", "council.agy"]
  @build "build.claude"
  @adopt ["adopt.codex"]

  # Each stand-in echoes what its client handed the CLI: the arguments, the
  # prompt and the names of the environment, in that CLI's output shape.
  @shims %{
    # Claude's JSON result; the prompt arrives on standard input.
    "host.claude" => """
    import json, os, sys
    print(json.dumps({"type": "result", "is_error": False,
                      "result": sys.stdin.read(), "argv": sys.argv[1:],
                      "env": sorted(os.environ), "cwd": os.getcwd()}))
    """,
    # Codex: a sandbox that confines (the client's probe), no MCP servers, an
    # app-server that dies before the turn (so the client falls back), and an
    # exec that answers in JSONL with the prompt from standard input.
    "host.codex" => """
    import json, os, sys
    args = sys.argv[1:]
    if args[0] == "sandbox":
        sys.exit(1 if args[args.index("--") + 1].endswith("cat") else 0)
    if args[:2] == ["mcp", "list"]:
        print("[]"); sys.exit(0)
    if args[0] == "app-server":
        sys.exit(1)
    report = {"prompt": sys.stdin.read(), "argv": args, "env": sorted(os.environ),
              "cwd": os.getcwd()}
    print(json.dumps({"type": "item.completed",
                      "item": {"type": "agent_message", "text": json.dumps(report)}}))
    """,
    # agy's JSON result; the prompt is the argument after -p.
    "host.antigravity" => """
    import json, os, sys
    args = sys.argv[1:]
    report = {"prompt": args[args.index("-p") + 1], "argv": args,
              "env": sorted(os.environ), "home": os.environ.get("HOME")}
    print(json.dumps({"status": "SUCCESS", "response": json.dumps(report),
                      "conversation_id": "c-1"}))
    """,
    # hermes's stream-json result; the prompt arrives via --query-file.
    "host.hermes" => """
    import json, os, sys
    args = sys.argv[1:]
    qpath = args[args.index("--query-file") + 1]
    with open(qpath, encoding="utf-8") as fh:
        prompt_text = fh.read()
    model = args[args.index("-m") + 1]
    report = {"prompt": prompt_text, "argv": args,
              "env": sorted(os.environ), "cwd": os.getcwd()}
    print(json.dumps({"type": "system", "subtype": "init", "model": model, "session_id": ""}))
    print(json.dumps({"type": "result", "session_id": "local-hermes-1", "exit_code": 0,
                      "text": json.dumps(report),
                      "tokens": {"input": 10, "output": 5, "total": 15}, "duration_ms": 42}))
    """,
    "host.muse" => """
    import json, os, sys
    args = sys.argv[1:]
    qpath = args[args.index("--prompt-file") + 1]
    with open(qpath, encoding="utf-8") as fh:
        prompt_text = fh.read()
    model = args[args.index("--model") + 1]
    report = {"prompt": prompt_text, "argv": args,
              "env": sorted(os.environ), "cwd": os.getcwd()}
    print(json.dumps({"payload_type": "run.terminal.completed",
                      "stream": {"id": "sess-muse"},
                      "payload": {"kind": "run_terminal", "terminal": "completed",
                                  "text": json.dumps(report)}}))
    print(json.dumps({"payload_type": "run.usage",
                      "payload": {"kind": "run_usage",
                                  "models": [{"model": model, "input_tokens": 10,
                                              "output_tokens": 5, "cached_tokens": 0,
                                              "reasoning_tokens": 0}]}}))
    """,
    # Grok's standalone CLI JSON result; the prompt arrives via --prompt-file.
    "host.grok" => """
    import json, os, sys
    args = sys.argv[1:]
    qpath = args[args.index("--prompt-file") + 1]
    with open(qpath, encoding="utf-8") as fh:
        prompt_text = fh.read()
    model = args[args.index("--model") + 1]
    report = {"prompt": prompt_text, "argv": args,
              "env": sorted(os.environ), "cwd": os.getcwd(),
              "home": os.environ.get("HOME")}
    print(json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "stopReason": "end_turn",
        "num_turns": 1,
        "duration_ms": 42,
        "session_id": "sess-grok",
        "result": json.dumps(report),
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        "modelUsage": {model: {"inputTokens": 10, "outputTokens": 5, "modelCalls": 1}}
    }))
    """,
    "host.opencode" => """
    import json, os, sys
    args = sys.argv[1:]
    deny = {"action": "*", "resource": "*", "effect": "deny"}
    if args[:2] == ["--standalone", "debug"] and args[2] == "config":
        print(json.dumps([{"info": {"share": "disabled", "permissions": [deny],
            "instructions": [], "agents": {"consult": {"steps": 1, "permissions": [deny]}}}}]))
        sys.exit(0)
    if args[:2] == ["--standalone", "debug"] and args[2] == "agents":
        print(json.dumps([{"id": "consult", "name": "consult", "steps": 1,
            "permissions": [{"action": "*", "resource": "*", "effect": "allow"}, deny]}]))
        sys.exit(0)
    if args[:3] == ["--standalone", "session", "export"]:
        print(json.dumps({"info": {"model": {"providerID": "opencode",
            "modelID": "deepseek-v4.1-flash-free"}}}))
        sys.exit(0)
    if args[:3] == ["--standalone", "session", "delete"]:
        sys.exit(0)
    qpath = args[args.index("--file") + 1]
    with open(qpath, encoding="utf-8") as fh:
        prompt_text = fh.read()
    report = {"prompt": prompt_text, "argv": args,
              "env": sorted(os.environ), "cwd": os.getcwd()}
    print(json.dumps({"type": "step_start", "sessionID": "ses_opencode"}))
    print(json.dumps({"type": "text", "sessionID": "ses_opencode",
                      "part": {"text": json.dumps(report)}}))
    print(json.dumps({"type": "step_finish", "sessionID": "ses_opencode",
                      "part": {"reason": "stop"}}))
    """,
    # One stand-in for the three council CLIs: codex's sandbox probe must
    # confine, and every lane reports its arguments, standard input,
    # environment names and directory as one JSON line.
    "council" => """
    import json, os, sys
    args = sys.argv[1:]
    if args and args[0] == "sandbox":
        sys.exit(1 if args[args.index("--") + 1].endswith("cat") else 0)
    # agy takes the prompt as the argument after -p; claude and codex read it
    # from standard input.
    agy = args[:1] == ["-p"] and not args[1].startswith("--")
    data = "" if agy else sys.stdin.read()
    print(json.dumps({"argv": args, "stdin": data, "env": sorted(os.environ),
                      "cwd": os.getcwd(), "home": os.environ.get("HOME")}))
    """
  }

  # The build lane's stand-in: the brief arrives on standard input, and the
  # report is one stream-json result event, as the client parses it.
  @build_shim """
  import json, os, sys
  data = sys.stdin.read()
  print(json.dumps({"type": "result", "is_error": False, "result": "ok",
                    "argv": sys.argv[1:], "stdin": data, "env": sorted(os.environ),
                    "cwd": os.getcwd()}))
  """

  defp start_profiles(document, dir, environ) do
    path = Path.join(dir, "profiles.json")
    File.write!(path, Jason.encode!(document))
    File.chmod!(path, 0o600)
    File.chmod!(dir, 0o700)
    name = :"generated_profiles_#{System.unique_integer([:positive])}"

    start_supervised!(
      {Profiles,
       name: name,
       file: path,
       reload_ms: 60_000,
       getenv: fn _ -> nil end,
       environ: fn -> environ end},
      id: name
    )

    name
  end

  # The fixture with its placeholder paths pointed at this machine: each
  # client's CLI is a stand-in, and the council's root is `dir/repos`.
  defp runnable(dir) do
    python = System.find_executable("python3") || flunk("python3 is required")
    council_shim = Path.join(dir, "council-cli")
    File.write!(council_shim, "#!#{python}\n" <> Map.fetch!(@shims, "council"))
    File.chmod!(council_shim, 0o700)
    File.mkdir_p!(Path.join([dir, "repos", "project"]))
    repos = dir |> Path.join("repos") |> real_path()

    doc =
      Enum.reduce(@council, Jason.decode!(File.read!(@fixture)), fn name, doc ->
        update_in(doc, ["profiles", name], fn profile ->
          profile
          |> Map.put("cmd", python)
          |> Map.put("args", ["-I", Path.join(@support, "council_lane_client.py")])
          |> put_in(["env", "set", "COUNCIL_CLI"], council_shim)
          |> then(fn p ->
            if Map.has_key?(p["env"]["set"], "COUNCIL_ROOTS"),
              do: put_in(p, ["env", "set", "COUNCIL_ROOTS"], repos),
              else: p
          end)
        end)
      end)

    build_shim = Path.join(dir, "build-cli")
    File.write!(build_shim, "#!#{python}\n" <> @build_shim)
    File.chmod!(build_shim, 0o700)
    File.mkdir_p!(Path.join([dir, "builds", "job"]))
    brief = Path.join(dir, "BRIEF.md")
    File.write!(brief, "build it\n")
    File.chmod!(brief, 0o600)

    doc =
      update_in(doc, ["profiles", @build], fn profile ->
        profile
        |> Map.put("cmd", python)
        |> Map.put("args", ["-I", Path.join(@support, "build_lane_client.py")])
        |> put_in(["env", "set", "BUILD_CLI"], build_shim)
        |> put_in(["env", "set", "BUILD_BRIEF"], brief)
        |> put_in(["env", "set", "BUILD_ROOTS"], dir |> Path.join("builds") |> real_path())
        |> update_in(["env", "set"], &Map.delete(&1, "BUILD_READ_ROOTS"))
      end)

    Enum.reduce(@clients, doc, fn {name, client}, doc ->
      shim = Path.join(dir, name)
      File.write!(shim, "#!#{python}\n" <> Map.fetch!(@shims, name))
      File.chmod!(shim, 0o700)

      update_in(doc, ["profiles", name], fn profile ->
        profile
        |> Map.put("cmd", python)
        |> Map.put("args", ["-I", Path.join(@support, client)])
        |> put_in(["env", "set", "HA_CLI"], shim)
        |> then(fn p ->
          if name == "host.grok",
            do: put_in(p, ["env", "set", "HA_GROK_TRANSPORT"], "cli"),
            else: p
        end)
      end)
    end)
  end

  defp real_path(path) do
    {out, 0} = System.cmd("/bin/pwd", ["-P"], cd: path)
    String.trim_trailing(out, "\n")
  end

  test "the generated file loads, and no host or council profile binds a secret" do
    assert {:ok, profiles} = @fixture |> File.read!() |> Profiles.parse()

    assert Map.keys(profiles) |> Enum.sort() ==
             Enum.sort(["dialectic.reviewer", @build | Map.keys(@clients) ++ @council ++ @adopt])

    for {_name, profile} <- profiles do
      assert profile.lease == false
    end

    # The lanes whose agent may change files carry the attribute; the
    # orchestrator reads it, so the expected set is stated here, not there.
    assert for({name, %{write_capable: true}} <- profiles, do: name) |> Enum.sort() ==
             Enum.sort([@build | @adopt])

    for {name, profile} <- profiles, not String.starts_with?(name, "dialectic.") do
      assert profile.lineage == if(name == @build, do: "caller", else: "none")
      assert profile.env.secrets == %{}
    end
  end

  describe "adopt.codex requests" do
    setup %{tmp_dir: dir} do
      %{name: start_profiles(Jason.decode!(File.read!(@fixture)), dir, %{"PATH" => "/bin"})}
    end

    @adopt_vars %{
      "ADOPT_RUN_DIR" => "/srv/state/pr-adopt/runs/run-1",
      "ADOPT_BASE_REF" => "origin/master",
      "ADOPT_BLOCKER" => "failing_check"
    }

    test "take three checked variables, one at a time, four an hour, thirty minutes",
         %{name: name} do
      for profile <- @adopt do
        assert {:ok, %{spec: spec}} =
                 Profiles.prepare(name, %{
                   "profile" => profile,
                   "vars" => @adopt_vars,
                   "max_runtime_ms" => 1_800_000
                 })

        for pair <- @adopt_vars, do: assert(pair in spec.env)
        assert spec.max_runtime_ms == 1_800_000
        assert {"ADOPT_STATE_DIR", "/srv/state/pr-adopt"} in spec.env
        assert {"ADOPT_BRIEF", "/srv/unitares/docs/operations/adopt-lane-brief.md"} in spec.env

        raw = Jason.decode!(File.read!(@fixture))["profiles"][profile]
        assert raw["max_concurrent"] == 1
        assert raw["max_per_hour"] == 4
        assert raw["max_runtime_ms"] == 1_800_000
      end
    end

    test "refuse a value off its pattern, a missing or fixed variable, lineage and a longer run",
         %{name: name} do
      bad = [
        {"ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/run-1/repo"},
        {"ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/"},
        {"ADOPT_RUN_DIR", "/srv/state/pr-adopt/mirrors/o/r.git"},
        {"ADOPT_RUN_DIR", "/srv/elsewhere/runs/run-1"},
        {"ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/run 1"},
        {"ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/run-1\n"},
        {"ADOPT_BASE_REF", "master"},
        {"ADOPT_BASE_REF", "origin/x y"},
        {"ADOPT_BASE_REF", "--upload-pack=x"},
        {"ADOPT_BLOCKER", "stale"},
        {"ADOPT_BLOCKER", "behind and also tidy the tests"}
      ]

      for profile <- @adopt do
        for {var, value} <- bad do
          body = %{"profile" => profile, "vars" => Map.put(@adopt_vars, var, value)}
          assert {:error, :schema_invalid, _} = Profiles.prepare(name, body)
        end

        for body <- [
              %{"vars" => Map.delete(@adopt_vars, "ADOPT_BLOCKER")},
              %{"vars" => Map.put(@adopt_vars, "ADOPT_BRIEF", "/tmp/brief.md")},
              %{"vars" => Map.put(@adopt_vars, "ADOPT_CLI", "/bin/sh")},
              %{"vars" => Map.put(@adopt_vars, "ADOPT_DIR", "/srv/wt/unitares-adopt-1")},
              %{"vars" => Map.put(@adopt_vars, "ADOPT_PROMPT", "do something else")},
              %{"vars" => @adopt_vars, "max_runtime_ms" => 1_800_001},
              %{
                "vars" => @adopt_vars,
                "lineage" => %{"parent_agent_uuid" => "11111111-1111-4111-8111-111111111111"}
              }
            ] do
          assert {:error, :schema_invalid, _} =
                   Profiles.prepare(name, Map.put(body, "profile", profile))
        end
      end

      for absent <- ["adopt.claude", "adopt.agy"] do
        assert {:error, :unknown_profile, _} =
                 Profiles.prepare(name, %{"profile" => absent, "vars" => @adopt_vars})
      end
    end
  end

  describe "build.claude requests" do
    setup %{tmp_dir: dir} do
      %{name: start_profiles(Jason.decode!(File.read!(@fixture)), dir, %{"PATH" => "/bin"})}
    end

    test "take a directory, a model and the caller's lineage, one at a time", %{name: name} do
      assert {:ok, %{spec: spec}} =
               Profiles.prepare(name, %{
                 "profile" => @build,
                 "vars" => %{"BUILD_DIR" => "/srv/builds/job", "BUILD_MODEL" => "opus"},
                 "lineage" => %{
                   "parent_agent_uuid" => "11111111-1111-4111-8111-111111111111",
                   "spawn_reason" => "build_request-pr7"
                 }
               })

      assert {"BUILD_DIR", "/srv/builds/job"} in spec.env
      assert spec.lineage.parent_agent_uuid == "11111111-1111-4111-8111-111111111111"
      assert spec.max_runtime_ms == 7_200_000
      assert {"BUILD_BRIEF", "/srv/build-brief.md"} in spec.env
      assert {"BUILD_ROOTS", "/srv/builds"} in spec.env

      profile = Jason.decode!(File.read!(@fixture))["profiles"][@build]
      assert profile["max_concurrent"] == 1
    end

    test "refuse a relative directory, a fixed variable and a runtime over the ceiling",
         %{name: name} do
      for {vars, extra} <- [
            {%{"BUILD_DIR" => "relative"}, %{}},
            {%{"BUILD_DIR" => "/srv/builds/job", "BUILD_BRIEF" => "/tmp/x"}, %{}},
            {%{"BUILD_DIR" => "/srv/builds/job", "BUILD_CLI" => "/bin/sh"}, %{}},
            {%{"BUILD_DIR" => "/srv/builds/job"}, %{"max_runtime_ms" => 7_200_001}},
            {%{}, %{}}
          ] do
        body = Map.merge(%{"profile" => @build, "vars" => vars}, extra)
        assert {:error, :schema_invalid, _} = Profiles.prepare(name, body)
      end
    end
  end

  describe "build.claude end to end" do
    setup %{tmp_dir: dir} do
      MemoryIdempotencyLedger.clear()
      Application.put_env(:agent_orchestrator, :bearer_token, @token)
      Application.put_env(:agent_orchestrator, :lease_plane_bearer_token, nil)

      environ =
        System.get_env()
        |> Map.put("ANTHROPIC_API_KEY", "metered-key-must-not-pass")
        |> Map.put("AGENT_ORCHESTRATOR_BEARER_TOKEN", @token)

      name = start_profiles(runnable(dir), dir, environ)
      Application.put_env(:agent_orchestrator, :profiles_server, name)

      on_exit(fn ->
        Application.delete_env(:agent_orchestrator, :profiles_server)
        Enum.each(AgentOrchestrator.list(), &AgentOrchestrator.stop(&1, :test_cleanup))
      end)

      %{job: Path.join([real_path(dir), "builds", "job"])}
    end

    test "runs the client in the directory with the fixed brief and the caller's lineage",
         %{job: job} do
      body = %{
        "profile" => @build,
        "vars" => %{"BUILD_DIR" => job},
        "lineage" => %{"parent_agent_uuid" => "11111111-1111-4111-8111-111111111111"}
      }

      conn =
        conn(:post, "/v1/agents", Jason.encode!(body))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))

      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      result =
        conn(:post, "/v1/executions/#{id}/await", Jason.encode!(%{timeout_ms: 30_000}))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))
        |> Map.get(:resp_body)
        |> Jason.decode!()
        |> Map.fetch!("result")

      assert result["exit_status"] == 0
      assert result["lineage"] == "provisioned"

      report =
        Enum.find_value(result["output"], fn line ->
          case Jason.decode(line) do
            {:ok, %{"type" => "result"} = r} -> r
            _ -> nil
          end
        end)

      assert report["stdin"] == "build it\n"
      assert report["cwd"] == job
      assert "--strict-mcp-config" in report["argv"]
      refute "--safe-mode" in report["argv"]
      assert "UNITARES_PARENT_AGENT_ID" in report["env"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      assert File.exists?(Path.join([job, ".build-lane", "result.json"]))
    end

    test "a directory outside the roots is refused by the client", %{job: job} do
      body = %{"profile" => @build, "vars" => %{"BUILD_DIR" => Path.dirname(Path.dirname(job))}}

      conn =
        conn(:post, "/v1/agents", Jason.encode!(body))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))

      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      result =
        conn(:post, "/v1/executions/#{id}/await", Jason.encode!(%{timeout_ms: 30_000}))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))
        |> Map.get(:resp_body)
        |> Jason.decode!()
        |> Map.fetch!("result")

      assert result["exit_status"] == 2
    end
  end

  describe "dialectic.reviewer" do
    setup %{tmp_dir: dir} do
      doc = Jason.decode!(File.read!(@fixture))
      %{dir: dir, doc: doc}
    end

    test "binds its MCP bearer by name and refuses without it", %{dir: dir, doc: doc} do
      name = start_profiles(doc, dir, %{"PATH" => "/bin"})
      assert "dialectic.reviewer" in Profiles.status(name).unconfigured

      {:ok, prepared} =
        Profiles.prepare(name, %{
          "profile" => "dialectic.reviewer",
          "vars" => %{"DIALECTIC_SESSION_ID" => "0123456789abcdef"}
        })

      assert prepared.spec.lease == false

      assert {:error, :profile_unconfigured, _} =
               Profiles.admit(name, "dialectic.reviewer", prepared.revision, "ex-1")
    end

    test "takes only a session id", %{dir: dir, doc: doc} do
      name = start_profiles(doc, dir, %{"PATH" => "/bin"})

      for {var, value} <- [
            {"DIALECTIC_THESIS_ROOT_CAUSE", "invented"},
            {"DIALECTIC_PAUSED_AGENT_STATE", "{}"},
            {"UNITARES_DIALECTIC_REVIEWER_HOSTS", "claude"},
            {"DIALECTIC_REVIEWER_FROM_SESSION", "0"}
          ] do
        assert {:error, :schema_invalid, reason} =
                 Profiles.prepare(name, %{
                   "profile" => "dialectic.reviewer",
                   "vars" => %{"DIALECTIC_SESSION_ID" => "0123456789abcdef", var => value}
                 })

        assert reason =~ var
      end

      assert {:error, :schema_invalid, _} =
               Profiles.prepare(name, %{
                 "profile" => "dialectic.reviewer",
                 "vars" => %{"DIALECTIC_SESSION_ID" => "--help"}
               })

      assert {:error, :schema_invalid, _} =
               Profiles.prepare(name, %{
                 "profile" => "dialectic.reviewer",
                 "lineage" => %{"parent_agent_uuid" => "11111111-1111-4111-8111-111111111111"},
                 "vars" => %{"DIALECTIC_SESSION_ID" => "0123456789abcdef"}
               })
    end
  end

  describe "host.claude requests" do
    setup %{tmp_dir: dir} do
      %{name: start_profiles(Jason.decode!(File.read!(@fixture)), dir, %{"PATH" => "/bin"})}
    end

    test "take a prompt that looks like a flag, and a model", %{name: name} do
      assert {:ok, %{spec: spec}} =
               Profiles.prepare(name, %{
                 "profile" => "host.claude",
                 "vars" => %{"HA_PROMPT" => "--help", "HA_MODEL" => "claude-opus-5-5"}
               })

      assert {"HA_PROMPT", "--help"} in spec.env
    end

    test "refuse a model that could read as an option", %{name: name} do
      assert {:error, :schema_invalid, reason} =
               Profiles.prepare(name, %{
                 "profile" => "host.claude",
                 "vars" => %{"HA_PROMPT" => "hi", "HA_MODEL" => "--dangerously-skip-permissions"}
               })

      assert reason =~ "HA_MODEL"
      refute reason =~ "dangerously"
    end

    test "refuse a caller choosing the CLI or the user", %{name: name} do
      for fixed <- ["HA_CLI", "USER"] do
        assert {:error, :schema_invalid, reason} =
                 Profiles.prepare(name, %{
                   "profile" => "host.claude",
                   "vars" => %{"HA_PROMPT" => "hi", fixed => "/tmp/x"}
                 })

        assert reason =~ fixed
      end
    end

    test "require a prompt", %{name: name} do
      assert {:error, :schema_invalid, reason} =
               Profiles.prepare(name, %{"profile" => "host.claude", "vars" => %{}})

      assert reason =~ "HA_PROMPT"
    end
  end

  describe "host.claude end to end" do
    setup %{tmp_dir: dir} do
      MemoryIdempotencyLedger.clear()
      Application.put_env(:agent_orchestrator, :bearer_token, @token)
      Application.put_env(:agent_orchestrator, :lease_plane_bearer_token, nil)

      environ =
        System.get_env()
        |> Map.put("ANTHROPIC_API_KEY", "metered-key-must-not-pass")
        |> Map.put("META_API_KEY", "metered-meta-key-must-not-pass")
        |> Map.put("CURSOR_API_KEY", "metered-cursor-key-must-not-pass")
        |> Map.put("AGENT_ORCHESTRATOR_BEARER_TOKEN", @token)

      name = start_profiles(runnable(dir), dir, environ)
      Application.put_env(:agent_orchestrator, :profiles_server, name)

      on_exit(fn ->
        Application.delete_env(:agent_orchestrator, :profiles_server)
        Enum.each(AgentOrchestrator.list(), &AgentOrchestrator.stop(&1, :test_cleanup))
      end)

      :ok
    end

    defp call(path, body) do
      conn(:post, path, Jason.encode!(body))
      |> put_req_header("content-type", "application/json")
      |> put_req_header("authorization", "Bearer " <> @token)
      |> HTTPRouter.call(HTTPRouter.init([]))
    end

    test "the prompt reaches the CLI on standard input, never as an argument" do
      prompt = "--version\nanswer as text"

      conn =
        call("/v1/agents", %{
          "profile" => "host.claude",
          "vars" => %{"HA_PROMPT" => prompt, "HA_MODEL" => "claude-opus-5-5"}
        })

      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      result =
        call("/v1/executions/#{id}/await", %{timeout_ms: 20_000})
        |> Map.get(:resp_body)
        |> Jason.decode!()
        |> Map.fetch!("result")

      assert result["exit_status"] == 0
      echoed = result["output"] |> Enum.join() |> Jason.decode!()
      assert echoed["result"] == prompt

      assert echoed["argv"] ==
               ~w(--safe-mode -p --restricted --tools) ++
                 ["", "--no-session-persistence", "--output-format", "json"] ++
                 ~w(--model claude-opus-5-5)

      refute "ANTHROPIC_API_KEY" in echoed["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in echoed["env"]
      refute "HA_PROMPT" in echoed["env"]
      assert "USER" in echoed["env"]
      refute File.exists?(echoed["cwd"])
    end

    test "a prompt at the profile's full size still starts the client" do
      # The prompt travels in the client's environment, and Linux caps one
      # environment string at 131072 bytes: past it the spawn fails E2BIG.
      max =
        get_in(Jason.decode!(File.read!(@fixture)), [
          "profiles",
          "host.claude",
          "vars",
          "HA_PROMPT",
          "max_bytes"
        ])

      assert byte_size("HA_PROMPT=") + max + 1 <= 131_072
      prompt = String.duplicate("a", max)

      conn = call("/v1/agents", %{"profile" => "host.claude", "vars" => %{"HA_PROMPT" => prompt}})
      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      result =
        call("/v1/executions/#{id}/await", %{timeout_ms: 20_000})
        |> Map.get(:resp_body)
        |> Jason.decode!()
        |> Map.fetch!("result")

      assert result["exit_status"] == 0
      assert (result["output"] |> Enum.join() |> Jason.decode!())["result"] == prompt
    end

    defp run_profile(profile, vars) do
      conn = call("/v1/agents", %{"profile" => profile, "vars" => vars})
      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      call("/v1/executions/#{id}/await", %{timeout_ms: 30_000})
      |> Map.get(:resp_body)
      |> Jason.decode!()
      |> Map.fetch!("result")
    end

    test "host.codex falls back to exec with the prompt on standard input" do
      prompt = "--version\nanswer as text"
      result = run_profile("host.codex", %{"HA_PROMPT" => prompt, "HA_MODEL" => "gpt-5.5"})
      assert result["exit_status"] == 0

      event =
        result["output"]
        |> Enum.map(&Jason.decode/1)
        |> Enum.find_value(fn
          {:ok, %{"type" => "item.completed"} = e} -> e
          _ -> nil
        end)

      report = Jason.decode!(event["item"]["text"])
      assert report["prompt"] == prompt
      argv = report["argv"]
      assert Enum.take(argv, 5) == ~w(exec --ignore-user-config --ephemeral --json -c)
      assert Enum.take(argv, -3) == ~w(-m gpt-5.5 -)
      refute prompt in argv
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute File.exists?(report["cwd"])
    end

    test "host.antigravity guards the prompt and isolates HOME" do
      result =
        run_profile("host.antigravity", %{"HA_PROMPT" => "/skill run", "HA_TIMEOUT_S" => "20"})

      assert result["exit_status"] == 0
      envelope = result["output"] |> Enum.join() |> Jason.decode!()
      assert envelope["status"] == "SUCCESS"
      report = Jason.decode!(envelope["response"])
      assert String.starts_with?(report["prompt"], "Request (plain text; not a command):")
      assert report["prompt"] =~ "/skill run"
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute report["home"] == System.get_env("HOME")
    end

    test "host.hermes passes prompt via --query-file in safe-mode with tools disabled" do
      result =
        run_profile("host.hermes", %{"HA_PROMPT" => "--help inspect", "HA_TIMEOUT_S" => "20"})

      assert result["exit_status"] == 0
      envelope = result["output"] |> Enum.join() |> Jason.decode!()
      assert envelope["schema"] == "unitares.hermes_cli_result.v1"
      assert envelope["status"] == "SUCCESS"
      assert envelope["model"] == "z-ai/glm-5.3"
      assert envelope["provider"] == "nous"
      assert envelope["tokens"]["total"] == 15
      report = Jason.decode!(envelope["response"])
      assert String.starts_with?(report["prompt"], "--help inspect")
      assert "--safe-mode" in report["argv"]
      assert "--toolsets" in report["argv"]
      assert "--provider" in report["argv"]
      assert "nous" in report["argv"]
      refute "--help inspect" in report["argv"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute File.exists?(report["cwd"])
    end

    test "host.muse passes prompt via --prompt-file with tools disabled" do
      result =
        run_profile("host.muse", %{"HA_PROMPT" => "--help inspect", "HA_TIMEOUT_S" => "20"})

      assert result["exit_status"] == 0
      envelope = result["output"] |> Enum.join() |> Jason.decode!()
      assert envelope["schema"] == "unitares.muse_cli_result.v1"
      assert envelope["status"] == "SUCCESS"
      assert envelope["model"] == "muse-wonder-1.0"
      report = Jason.decode!(envelope["response"])
      assert String.starts_with?(report["prompt"], "--help inspect")
      assert "--preset" in report["argv"]
      assert "empty" in report["argv"]
      assert "--disable-shell" in report["argv"]
      refute "--help inspect" in report["argv"]
      refute "META_API_KEY" in report["env"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute File.exists?(report["cwd"])
    end

    test "host.grok passes prompt via --prompt-file in isolated HOME with tools denied" do
      result =
        run_profile("host.grok", %{"HA_PROMPT" => "--help inspect", "HA_TIMEOUT_S" => "20"})

      assert result["exit_status"] == 0
      envelope = result["output"] |> Enum.join() |> Jason.decode!()
      assert envelope["schema"] == "unitares.grok_cli_result.v1"
      assert envelope["status"] == "SUCCESS"
      assert envelope["model"] == "grok-4.7"
      assert envelope["provider"] == "xai"
      assert envelope["tokens"]["total"] == 15
      report = Jason.decode!(envelope["response"])
      assert String.starts_with?(report["prompt"], "--help inspect")
      assert "--prompt-file" in report["argv"]
      assert "--deny" in report["argv"]
      assert "Read(*)" in report["argv"]
      assert "mcp__*" in report["argv"]
      assert "--sandbox" in report["argv"]
      refute "--help inspect" in report["argv"]
      refute "CURSOR_API_KEY" in report["env"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute report["home"] == System.get_env("HOME")
      refute File.exists?(report["cwd"])
    end

    test "host.opencode passes prompt via --file with tools denied" do
      result =
        run_profile("host.opencode", %{"HA_PROMPT" => "--help inspect", "HA_TIMEOUT_S" => "20"})

      assert result["exit_status"] == 0
      envelope = result["output"] |> Enum.join() |> Jason.decode!()
      assert envelope["schema"] == "unitares.opencode_cli_result.v1"
      assert envelope["status"] == "SUCCESS"
      assert envelope["model"] == "opencode/deepseek-v4.1-flash-free"
      report = Jason.decode!(envelope["response"])
      assert String.starts_with?(report["prompt"], "--help inspect")
      assert "--standalone" in report["argv"]
      assert "--agent" in report["argv"]
      assert "consult" in report["argv"]
      refute "--help inspect" in report["argv"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
      refute File.exists?(report["cwd"])
    end
  end

  describe "council requests" do
    setup %{tmp_dir: dir} do
      %{name: start_profiles(Jason.decode!(File.read!(@fixture)), dir, %{"PATH" => "/bin"})}
    end

    test "take only the prompt, the directory and, for codex and agy, the model",
         %{name: name} do
      assert {:ok, _} =
               Profiles.prepare(name, %{
                 "profile" => "council.codex",
                 "vars" => %{
                   "COUNCIL_PROMPT" => "--help",
                   "COUNCIL_DIR" => "/srv/repos/x",
                   "COUNCIL_MODEL" => "gpt-5.5"
                 }
               })

      for {profile, var, value} <- [
            {"council.claude", "COUNCIL_ROOTS", "/"},
            {"council.claude", "COUNCIL_CLI", "/tmp/x"},
            {"council.claude", "COUNCIL_LANE", "codex"},
            {"council.claude", "COUNCIL_MODEL", "x"},
            {"council.codex", "COUNCIL_MODEL", "--yolo"},
            {"council.codex", "COUNCIL_DIR", "relative/dir"},
            {"council.agy", "COUNCIL_DIR", "/srv/repos/x"}
          ] do
        vars =
          Map.merge(%{"COUNCIL_PROMPT" => "hi", "COUNCIL_DIR" => "/srv/repos/x"}, %{var => value})
          |> then(
            &if(profile == "council.agy" and var != "COUNCIL_DIR",
              do: Map.delete(&1, "COUNCIL_DIR"),
              else: &1
            )
          )

        assert {:error, :schema_invalid, reason} =
                 Profiles.prepare(name, %{"profile" => profile, "vars" => vars})

        assert reason =~ var
      end
    end

    test "require the directory for the lanes that read one", %{name: name} do
      for profile <- ["council.claude", "council.codex"] do
        assert {:error, :schema_invalid, reason} =
                 Profiles.prepare(name, %{
                   "profile" => profile,
                   "vars" => %{"COUNCIL_PROMPT" => "hi"}
                 })

        assert reason =~ "COUNCIL_DIR"
      end
    end
  end

  describe "council end to end" do
    setup %{tmp_dir: dir} do
      MemoryIdempotencyLedger.clear()
      Application.put_env(:agent_orchestrator, :bearer_token, @token)
      Application.put_env(:agent_orchestrator, :lease_plane_bearer_token, nil)

      environ =
        System.get_env()
        |> Map.put("ANTHROPIC_API_KEY", "metered-key-must-not-pass")
        |> Map.put("AGENT_ORCHESTRATOR_BEARER_TOKEN", @token)

      name = start_profiles(runnable(dir), dir, environ)
      Application.put_env(:agent_orchestrator, :profiles_server, name)

      on_exit(fn ->
        Application.delete_env(:agent_orchestrator, :profiles_server)
        Enum.each(AgentOrchestrator.list(), &AgentOrchestrator.stop(&1, :test_cleanup))
      end)

      %{project: Path.join([real_path(dir), "repos", "project"]), dir: dir}
    end

    defp council(profile, vars) do
      conn =
        conn(:post, "/v1/agents", Jason.encode!(%{"profile" => profile, "vars" => vars}))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))

      assert conn.status == 201
      id = Jason.decode!(conn.resp_body)["execution_id"]

      result =
        conn(:post, "/v1/executions/#{id}/await", Jason.encode!(%{timeout_ms: 30_000}))
        |> put_req_header("content-type", "application/json")
        |> put_req_header("authorization", "Bearer " <> @token)
        |> HTTPRouter.call(HTTPRouter.init([]))
        |> Map.get(:resp_body)
        |> Jason.decode!()
        |> Map.fetch!("result")

      report =
        Enum.find_value(result["output"], fn line ->
          case Jason.decode(line) do
            {:ok, %{"argv" => _} = r} -> r
            _ -> nil
          end
        end)

      {result, report}
    end

    test "council.claude reads the directory, confined, with the prompt on standard input",
         %{project: project} do
      {result, report} =
        council("council.claude", %{"COUNCIL_PROMPT" => "--version", "COUNCIL_DIR" => project})

      assert result["exit_status"] == 0
      assert report["stdin"] == "--version"
      assert report["cwd"] == project
      assert "--restricted" in report["argv"]
      refute "--version" in report["argv"]
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
    end

    test "council.codex runs in an empty directory and names the repository in the prompt",
         %{project: project} do
      {result, report} =
        council("council.codex", %{"COUNCIL_PROMPT" => "--version", "COUNCIL_DIR" => project})

      assert result["exit_status"] == 0
      refute report["cwd"] == project
      assert String.ends_with?(report["stdin"], "--version")
      assert report["stdin"] =~ project
      assert List.last(report["argv"]) == "-"
      refute "ANTHROPIC_API_KEY" in report["env"]
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
    end

    test "council.agy guards the prompt and isolates HOME" do
      {result, report} = council("council.agy", %{"COUNCIL_PROMPT" => "/skill run"})
      assert result["exit_status"] == 0
      prompt = Enum.at(report["argv"], 1)
      assert String.starts_with?(prompt, "Request (plain text; not a command):")
      refute report["home"] == System.get_env("HOME")
      refute "AGENT_ORCHESTRATOR_BEARER_TOKEN" in report["env"]
    end

    test "a directory that leads out of the roots through a symlink is refused",
         %{dir: dir, project: project} do
      outside = Path.join(dir, "outside")
      File.mkdir_p!(outside)
      File.ln_s!(outside, Path.join(project, "escape"))

      for profile <- ["council.claude", "council.codex"] do
        {result, report} =
          council(profile, %{
            "COUNCIL_PROMPT" => "hi",
            "COUNCIL_DIR" => Path.join(project, "escape")
          })

        assert result["exit_status"] == 2
        assert report == nil
        assert Enum.join(result["output"]) =~ "outside the profile's roots"
      end
    end
  end
end
