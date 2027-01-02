defmodule UnitaresLeasePlane.SpawnProfileListTest.Orchestrator do
  @moduledoc false
  # Stands in for the agent orchestrator: reports every spawn request to the
  # test process and answers 201 with a fresh execution id.
  import Plug.Conn

  def init(test_pid), do: test_pid

  def call(conn, test_pid) do
    {:ok, body, conn} = read_body(conn)
    send(test_pid, {:orchestrator_request, conn.request_path, Jason.decode!(body)})
    execution_id = "exec-#{System.unique_integer([:positive])}"

    conn
    |> put_resp_content_type("application/json")
    |> send_resp(201, Jason.encode!(%{ok: true, execution_id: execution_id}))
  end
end

defmodule UnitaresLeasePlane.SpawnProfileListTest.Veto do
  @moduledoc false
  # Allows every effect and reports that it was asked.
  def check(_env) do
    case Application.get_env(:lease_plane, :spawn_profile_list_test_pid) do
      pid when is_pid(pid) -> send(pid, :veto_checked)
      _ -> :ok
    end

    :allow
  end

  def verify_identity_tier(_env), do: {:ok, "strong"}
end

defmodule UnitaresLeasePlane.SpawnProfileListTest do
  @moduledoc """
  A governed `agent_spawn` that names a launch profile is forwarded only when
  `UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES` lists the profile. These tests pin
  how the list is parsed, its default, where the refusal sits (before the veto
  and the orchestrator, after the retry lookup), and the HTTP reply.
  """
  use ExUnit.Case, async: false

  import ExUnit.CaptureLog
  import Plug.Conn
  import Plug.Test

  alias UnitaresLeasePlane.GovernedEffect
  alias UnitaresLeasePlane.GovernedEffect.SpawnProfiles
  alias UnitaresLeasePlane.HTTPRouter
  alias UnitaresLeasePlane.SpawnProfileListTest.{Orchestrator, Veto}

  @env_key :governed_effect_spawn_profiles
  @var "UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES"
  @reviewer "dialectic.reviewer"
  @other "example.other"
  @bearer "test-bearer-token-do-not-use-in-prod"

  describe "parse/1" do
    test "an unset variable is the reviewer profile alone" do
      assert SpawnProfiles.parse(nil) == [@reviewer]
      assert SpawnProfiles.default() == [@reviewer]
    end

    test "a set variable is exactly the names it holds" do
      assert SpawnProfiles.parse("example.one") == ["example.one"]

      assert SpawnProfiles.parse(" example.one ,example-two,, example.one ,") ==
               ["example.one", "example-two"]
    end

    test "a variable set to empty or to separators lists nothing" do
      for raw <- ["", " ", ",", " , ,, "] do
        assert capture_log(fn -> assert SpawnProfiles.parse(raw) == [] end) == ""
      end
    end

    test "an entry that is not a profile name is dropped with one warning each" do
      log =
        capture_log(fn ->
          assert SpawnProfiles.parse("Example.Upper,two words,example.one,*") == ["example.one"]
        end)

      assert length(String.split(log, "ignoring entry")) == 4
      assert log =~ ~s("Example.Upper")
      assert log =~ ~s("two words")
      assert log =~ ~s("*")
      assert log =~ @var
    end

    test "a bad entry never falls back to the default" do
      capture_log(fn -> assert SpawnProfiles.parse("not a name") == [] end)
    end
  end

  describe "boot_warnings/2" do
    test "one warning when agent_spawn execution is on and the list is empty" do
      assert [warning] = SpawnProfiles.boot_warnings(true, [])
      assert warning =~ @var
      assert warning =~ "spawn_profile_not_allowed"
    end

    test "none when execution is off or a profile is listed" do
      assert SpawnProfiles.boot_warnings(false, []) == []
      assert SpawnProfiles.boot_warnings(true, [@reviewer]) == []
    end
  end

  describe "allowed?/1" do
    setup :restore_list

    test "without a configured list the default applies" do
      Application.delete_env(:lease_plane, @env_key)
      assert SpawnProfiles.allowed?(@reviewer)
      refute SpawnProfiles.allowed?(@other)
      refute SpawnProfiles.allowed?(nil)
    end

    test "a configured value that is not a list allows nothing" do
      Application.put_env(:lease_plane, @env_key, @reviewer)
      refute SpawnProfiles.allowed?(@reviewer)
    end
  end

  describe "GovernedEffect.handle" do
    setup [:restore_list, :execute_against_stub]

    test "the default list forwards the reviewer profile" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(nil))

      assert {:ok, %{idempotent: false, execution_id: execution_id}} =
               GovernedEffect.handle(spawn_body(@reviewer))

      assert is_binary(execution_id)
      assert_received :veto_checked

      assert_received {:orchestrator_request, "/v1/agents",
                       %{"profile" => @reviewer, "vars" => %{"EXAMPLE" => "1"}}}
    end

    test "the default list refuses another name before the veto and the orchestrator" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(nil))
      body = spawn_body(@other)

      assert {:error, :spawn_profile_not_allowed} = GovernedEffect.handle(body)

      refute_received :veto_checked
      refute_received {:orchestrator_request, _, _}
      assert execute_rows(body["idempotency_key"]) == []
    end

    test "a set list is honoured" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(@other))

      assert {:ok, %{idempotent: false}} = GovernedEffect.handle(spawn_body(@other))
      assert_received {:orchestrator_request, "/v1/agents", %{"profile" => @other}}

      assert {:error, :spawn_profile_not_allowed} = GovernedEffect.handle(spawn_body(@reviewer))
      refute_received {:orchestrator_request, _, _}
    end

    test "a list set to empty refuses every profile" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(""))

      for profile <- [@reviewer, @other] do
        assert {:error, :spawn_profile_not_allowed} = GovernedEffect.handle(spawn_body(profile))
      end

      refute_received :veto_checked
      refute_received {:orchestrator_request, _, _}
    end

    test "a committed spawn's retry returns its record after the list is narrowed" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(nil))
      body = spawn_body(@reviewer)

      assert {:ok, %{idempotent: false, execution_id: execution_id, effect_id: effect_id}} =
               GovernedEffect.handle(body)

      assert_received {:orchestrator_request, "/v1/agents", _}

      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(""))

      assert {:ok, %{idempotent: true, execution_id: ^execution_id, effect_id: ^effect_id}} =
               GovernedEffect.handle(body)

      # Answered from the stored record: nothing new went to the orchestrator.
      refute_received {:orchestrator_request, _, _}

      # The same profile under a new key is a new spawn, and is refused.
      assert {:error, :spawn_profile_not_allowed} = GovernedEffect.handle(spawn_body(@reviewer))
      refute_received {:orchestrator_request, _, _}
    end

    test "a payload without a profile is not subject to the list" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(""))

      body = spawn_body(@reviewer, %{"payload" => %{"cmd" => "echo", "args" => ["hi"]}})

      assert {:ok, %{idempotent: false}} = GovernedEffect.handle(body)
      assert_received {:orchestrator_request, "/v1/agents", %{"cmd" => "echo"} = spec}
      refute Map.has_key?(spec, "profile")
    end
  end

  describe "POST /v1/effects" do
    setup [:restore_list, :execute_against_stub]

    setup do
      previous = Application.get_env(:lease_plane, :bearer_token)
      Application.put_env(:lease_plane, :bearer_token, @bearer)
      on_exit(fn -> restore(:bearer_token, previous) end)
    end

    test "a profile off the list is a 422 that names the variable" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(nil))

      resp = post_effect(spawn_body(@other))

      assert resp.status == 422
      reply = Jason.decode!(resp.resp_body)
      assert reply["ok"] == false
      assert reply["error"] == "spawn_profile_not_allowed"
      assert reply["reason"] =~ @var
      refute_received {:orchestrator_request, _, _}
    end

    test "a listed profile is accepted and forwarded" do
      Application.put_env(:lease_plane, @env_key, SpawnProfiles.parse(nil))

      resp = post_effect(spawn_body(@reviewer))

      assert resp.status == 202
      assert is_binary(Jason.decode!(resp.resp_body)["execution_id"])
      assert_received {:orchestrator_request, "/v1/agents", %{"profile" => @reviewer}}
    end
  end

  # ---- helpers ----

  defp restore_list(_ctx) do
    previous = Application.fetch_env(:lease_plane, @env_key)

    on_exit(fn ->
      case previous do
        :error -> Application.delete_env(:lease_plane, @env_key)
        {:ok, value} -> Application.put_env(:lease_plane, @env_key, value)
      end
    end)

    :ok
  end

  # agent_spawn execution on, pointed at a local stand-in orchestrator, with a
  # veto that allows everything and reports each call to the test process.
  defp execute_against_stub(_ctx) do
    server =
      start_supervised!(
        {Bandit, plug: {Orchestrator, self()}, ip: {127, 0, 0, 1}, port: 0, startup_log: false}
      )

    {:ok, {_ip, port}} = ThousandIsland.listener_info(server)

    settings = [
      execute_agent_spawn_enabled: true,
      agent_orchestrator_url: "http://127.0.0.1:#{port}",
      agent_orchestrator_bearer_token: "test-orchestrator-bearer",
      governance_veto_client: Veto,
      spawn_profile_list_test_pid: self()
    ]

    previous = for {key, _} <- settings, do: {key, Application.get_env(:lease_plane, key)}
    for {key, value} <- settings, do: Application.put_env(:lease_plane, key, value)
    on_exit(fn -> for {key, value} <- previous, do: restore(key, value) end)

    :ok
  end

  defp restore(key, nil), do: Application.delete_env(:lease_plane, key)
  defp restore(key, value), do: Application.put_env(:lease_plane, key, value)

  defp spawn_body(profile, overrides \\ %{}) do
    key = "ge-spawn-profile-test-#{System.unique_integer([:positive])}"
    on_exit(fn -> LeaseTestHelpers.cleanup_governed_effect(key) end)

    Map.merge(
      %{
        "idempotency_key" => key,
        "custody_mode" => "execute",
        "effect_type" => "agent_spawn",
        "surface" => "agent:spawn-profile-test",
        "required_leases" => [],
        "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000aa"},
        "payload" => %{"profile" => profile, "vars" => %{"EXAMPLE" => "1"}}
      },
      overrides
    )
  end

  defp post_effect(body) do
    :post
    |> conn("/v1/effects", Jason.encode!(body))
    |> put_req_header("content-type", "application/json")
    |> put_req_header("authorization", "Bearer #{@bearer}")
    |> HTTPRouter.call(HTTPRouter.init([]))
  end

  defp execute_rows(key) do
    %{rows: rows} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT payload::text FROM audit.events " <>
          "WHERE event_type = 'governed_effect.execute' AND payload->>'idempotency_key' = $1",
        [key]
      )

    Enum.map(rows, fn [payload_text] -> Jason.decode!(payload_text) end)
  end
end
