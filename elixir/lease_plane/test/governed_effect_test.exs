defmodule UnitaresLeasePlane.AllowGovernanceVeto do
  @moduledoc false
  def check(_env), do: :allow
  def verify_identity_tier(_env), do: {:ok, "strong"}
end

defmodule UnitaresLeasePlane.BlockGovernanceVeto do
  @moduledoc false
  def check(_env), do: {:blocked, "test_block"}
  def verify_identity_tier(_env), do: {:ok, "strong"}
end

defmodule UnitaresLeasePlane.CustodyChangeGovernanceVeto do
  @moduledoc false
  # Deterministic interleaving: the lease was acquired, but execution has not
  # started. Model a release/expiry while the external veto call is in flight.
  def check(env) do
    Process.get(:change_effect_custody).(env)
    :allow
  end

  def verify_identity_tier(_env), do: {:ok, "strong"}
end

defmodule UnitaresLeasePlane.LockAdmissionGovernanceVeto do
  @moduledoc false
  def verify_identity_tier(_env), do: {:ok, "strong"}

  def check(env) do
    {:ok, surface} = UnitaresLeasePlane.Canonicalize.canonicalize(env.surface)
    {:ok, lease} = UnitaresLeasePlane.Repo.status(surface)
    caller = self()
    observer = Process.get(:admission_observer)

    locker =
      spawn_link(fn ->
        parsed =
          UnitaresLeasePlane.Application.parse_database_url(
            Application.fetch_env!(:lease_plane, :database_url)
          )

        {:ok, conn} =
          Postgrex.start_link(
            hostname: parsed.host,
            port: parsed.port,
            username: parsed.username,
            password: parsed.password,
            database: parsed.database
          )

        try do
          Postgrex.transaction(conn, fn conn ->
            Postgrex.query!(
              conn,
              "SELECT lease_id FROM lease_plane.surface_leases WHERE lease_id::text = $1 FOR UPDATE",
              [lease.lease_id]
            )

            %{rows: [[backend]]} = Postgrex.query!(conn, "SELECT pg_backend_pid()", [])
            send(caller, {:admission_locked, self(), backend})

            receive do
              :revoke ->
                Postgrex.query!(
                  conn,
                  "UPDATE lease_plane.surface_leases SET released_at = clock_timestamp(), release_reason = 'forced' WHERE lease_id::text = $1",
                  [lease.lease_id]
                )

              :expire ->
                Postgrex.query!(
                  conn,
                  "UPDATE lease_plane.surface_leases SET expires_at = clock_timestamp() - interval '1 second' WHERE lease_id::text = $1",
                  [lease.lease_id]
                )
            after
              5_000 -> raise "test did not release admission lock"
            end
          end)
        after
          GenServer.stop(conn)
        end
      end)

    receive do
      {:admission_locked, ^locker, backend} ->
        send(observer, {:admission_locked, locker, backend})
    after
      2_000 -> raise "test did not acquire admission lock"
    end

    :allow
  end
end

defmodule UnitaresLeasePlane.FailingEffectFileOps do
  @moduledoc false
  # The commit write fails, and so does the restore: the effect quarantines.
  def read(_path), do: {:error, :enoent}
  def write(_path, _bytes), do: {:error, :eio}
  def rm(_path), do: {:error, :eacces}
end

defmodule UnitaresLeasePlane.MarkFailsEffectRepo do
  @moduledoc false
  # The write lands but its committed mark does not: recovery commits forward.
  defdelegate record_pre_image(id, sha, bytes, existed?), to: UnitaresLeasePlane.EffectRepo
  def mark_committed(_id), do: {:error, :mark_unavailable}
  defdelegate tombstone(id), to: UnitaresLeasePlane.EffectRepo
  defdelegate quarantine(id), to: UnitaresLeasePlane.EffectRepo
end

defmodule UnitaresLeasePlane.GovernedEffectTest do
  # async: false — record_only now durably writes to the live audit.events
  # stream (contract §8). Each persisting test registers cleanup by key.
  use ExUnit.Case, async: false

  alias UnitaresLeasePlane.GovernedEffect

  defp base(overrides \\ %{}) do
    Map.merge(
      %{
        "idempotency_key" => "idem-#{System.unique_integer([:positive])}",
        "custody_mode" => "record_only",
        "effect_type" => "file_write",
        "surface" => "repo://unitares/doc_update",
        "required_leases" => []
      },
      overrides
    )
  end

  # A unique idempotency_key whose durable audit.events row is cleaned up when
  # the test exits. Use for any record_only proposal that is expected to persist.
  defp tracked_key do
    key = "ge-test-#{System.unique_integer([:positive])}"
    on_exit(fn -> LeaseTestHelpers.cleanup_governed_effect(key) end)
    key
  end

  defp tracked_base(overrides \\ %{}) do
    base(Map.merge(%{"idempotency_key" => tracked_key()}, overrides))
  end

  defp sha256(bytes),
    do: :crypto.hash(:sha256, bytes) |> Base.encode16(case: :lower)

  describe "validation" do
    test "missing idempotency_key → schema_invalid detail" do
      assert {:error, detail} = GovernedEffect.handle(Map.delete(base(), "idempotency_key"))
      assert detail =~ "idempotency_key"
    end

    test "invalid custody_mode → schema_invalid" do
      assert {:error, detail} = GovernedEffect.handle(base(%{"custody_mode" => "sideways"}))
      assert detail =~ "custody_mode"
    end

    test "missing effect_type / surface → schema_invalid" do
      assert {:error, _} = GovernedEffect.handle(Map.delete(base(), "effect_type"))
      assert {:error, _} = GovernedEffect.handle(Map.delete(base(), "surface"))
    end

    test "malformed required_leases → schema_invalid" do
      assert {:error, detail} = GovernedEffect.handle(base(%{"required_leases" => [%{"x" => 1}]}))
      assert detail =~ "required_leases"

      assert {:error, detail} =
               GovernedEffect.handle(
                 base(%{"required_leases" => [%{"surface" => "file:///tmp/x", "ttl_s" => "300"}]})
               )

      assert detail =~ "required_leases"
    end

    test "promotion references are bounded non-secret identifiers" do
      oversized = String.duplicate("x", 513)

      body =
        base(%{
          "custody_mode" => "execute",
          "promotion" => %{
            "record_only_effect_id" => "shadow:1",
            "decision_standard_ref" => "docs/decision#rule",
            "approval_ref" => oversized,
            "evidence_refs" => ["evidence:1"]
          }
        })

      assert {:error, detail} = GovernedEffect.handle(body)
      assert detail =~ "approval_ref"

      too_many =
        put_in(
          body,
          ["promotion", "approval_ref"],
          "review:approved"
        )
        |> put_in(["promotion", "evidence_refs"], Enum.map(1..17, &"evidence:#{&1}"))

      assert {:error, detail} = GovernedEffect.handle(too_many)
      assert detail =~ "evidence_refs"

      credential_cases = [
        {"decision_standard_ref", "Bearer secret-value"},
        {"approval_ref", "continuity_token=secret-value"},
        {"evidence_refs", ["ghp_secret-value"]}
      ]

      Enum.each(credential_cases, fn {field, value} ->
        unsafe = put_in(body, ["promotion", field], value)
        assert {:error, detail} = GovernedEffect.handle(unsafe)
        assert detail =~ field
      end)
    end

    test "non-object body → error" do
      assert {:error, _} = GovernedEffect.handle("nope")
    end

    test "an agent_spawn profile payload is closed" do
      spawn = fn payload ->
        GovernedEffect.handle(
          base(%{"effect_type" => "agent_spawn", "surface" => "agent:x", "payload" => payload})
        )
      end

      profile = %{"profile" => "dialectic.reviewer", "vars" => %{"DIALECTIC_SESSION_ID" => "s1"}}

      for extra <- ["cmd", "env", "lineage", "cd"] do
        assert {:error, detail} = spawn.(Map.put(profile, extra, "x"))
        assert detail =~ "unexpected: #{extra}"
      end

      assert {:error, detail} = spawn.(%{profile | "profile" => ""})
      assert detail =~ "payload.profile"

      assert {:error, detail} = spawn.(%{profile | "vars" => %{"N" => 1}})
      assert detail =~ "payload.vars"

      assert {:error, detail} = spawn.(Map.put(profile, "context_sha256", "ABC"))
      assert detail =~ "context_sha256"
    end

    test "a well-formed profile payload passes validation" do
      payload = %{
        "profile" => "dialectic.reviewer",
        "vars" => %{"DIALECTIC_SESSION_ID" => "s1"},
        "context_sha256" => String.duplicate("a", 64)
      }

      assert {:ok, _} =
               GovernedEffect.handle(
                 tracked_base(%{
                   "effect_type" => "agent_spawn",
                   "surface" => "agent:x",
                   "payload" => payload
                 })
               )
    end
  end

  describe "Invariant 7 — credential scrub" do
    test "credential-shaped payload key is rejected" do
      for key <- ~w(client_session_id continuity_token authorization Bearer api_key my_token) do
        assert {:error, detail} =
                 GovernedEffect.handle(base(%{"payload" => %{key => "x"}})),
               "expected #{key} to be rejected"

        assert detail =~ "Invariant 7"
      end
    end

    test "a clean payload is accepted" do
      assert {:ok, _} =
               GovernedEffect.handle(
                 tracked_base(%{"payload" => %{"sha256" => "abc", "summary" => "edit"}})
               )
    end
  end

  describe "execute mode is gated" do
    test "execute → execute_not_implemented" do
      assert {:error, :execute_not_implemented} =
               GovernedEffect.handle(base(%{"custody_mode" => "execute"}))
    end

    test "file_write execute with missing/invalid proposer rejects cleanly (no acquire crash)" do
      Application.put_env(:lease_plane, :execute_file_write_enabled, true)

      body =
        base(%{
          "custody_mode" => "execute",
          "surface" => "file:///tmp/x",
          "required_leases" => [%{"surface" => "file:///tmp/x", "ttl_s" => 300}],
          "payload" => %{"path" => "/tmp/x", "content" => "y"}
        })

      # no proposer → must reject BEFORE Repo.acquire (which would crash on a nil
      # uuid), and a malformed uuid is rejected the same way.
      assert {:error, :proposer_invalid} = GovernedEffect.handle(body)

      assert {:error, :proposer_invalid} =
               GovernedEffect.handle(Map.put(body, "proposer", %{"agent_uuid" => "not-a-uuid"}))
    after
      Application.delete_env(:lease_plane, :execute_file_write_enabled)
    end
  end

  describe "file_write execute outside the allowed roots" do
    setup do
      previous = Application.get_env(:lease_plane, :file_write_allowed_roots)
      on_exit(fn -> restore(:file_write_allowed_roots, previous) end)
      :ok
    end

    defp roots_body(path, surface, key) do
      base(%{
        "idempotency_key" => key,
        "custody_mode" => "execute",
        "surface" => surface,
        "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
        "payload" => %{"path" => path, "content" => "kept\n"},
        "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000ab"}
      })
    end

    test "agreeing surface, lease and path are refused by name, not as a mismatch" do
      path =
        Path.join(System.tmp_dir!(), "unitares-ge-roots-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"
      on_exit(fn -> LeaseTestHelpers.cleanup_surface(canonical(surface)) end)
      set_file_write_flags(true)
      Application.put_env(:lease_plane, :file_write_allowed_roots, [])

      assert {:error, :path_outside_allowed_roots} =
               GovernedEffect.handle(roots_body(path, surface, tracked_key()))

      refute File.exists?(path)
      assert lease_rows(surface) == []
    end

    test "a retry of a committed write still returns its record after the roots are narrowed" do
      path =
        Path.join(System.tmp_dir!(), "unitares-ge-roots-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"

      on_exit(fn ->
        File.rm(path)
        LeaseTestHelpers.cleanup_surface(canonical(surface))
      end)

      set_file_write_flags(true)
      key = tracked_key()

      assert {:ok, first} = GovernedEffect.handle(roots_body(path, surface, key))
      assert File.read!(path) == "kept\n"

      Application.put_env(:lease_plane, :file_write_allowed_roots, [])

      assert {:ok, again} = GovernedEffect.handle(roots_body(path, surface, key))
      assert again.effect_id == first.effect_id

      assert {:error, :path_outside_allowed_roots} =
               GovernedEffect.handle(roots_body(path, surface, tracked_key()))
    end
  end

  describe "record_only result" do
    test "no leases → recorded, uuid effect_id, empty observations, no pending custody" do
      assert {:ok, body} = GovernedEffect.handle(tracked_base())
      assert body.custody_mode == "record_only"
      assert body.status == "recorded"
      assert body.effect_lane == "governed_effect"
      assert body.observations == []
      assert is_nil(body.custody_expires_at)
      refute body.idempotent
      assert body.effect_id =~ ~r/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
    end

    test "effect_id is unique per proposal" do
      {:ok, a} = GovernedEffect.handle(tracked_base())
      {:ok, b} = GovernedEffect.handle(tracked_base())
      refute a.effect_id == b.effect_id
    end
  end

  describe "durable recording (contract §8)" do
    test "a record_only proposal persists one audit.events row tagged effect_lane" do
      key = tracked_key()
      assert {:ok, body} = GovernedEffect.handle(base(%{"idempotency_key" => key}))

      assert [row] = governed_effect_rows(key)
      assert row["effect_lane"] == "governed_effect"
      assert row["effect_id"] == body.effect_id
      assert row["custody_mode"] == "record_only"
      assert row["idempotency_digest"] == body.idempotency_digest
    end

    test "proposer.agent_uuid is stored as attribution; credentials are never stored" do
      key = tracked_key()
      agent = "11111111-2222-3333-4444-555555555555"

      assert {:ok, _} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "proposer" => %{
                     "agent_uuid" => agent,
                     "client_session_id" => "SECRET-cs-token",
                     # §7 proof carried in the proposer object — also a credential.
                     "continuity_token" => "v1.SECRET-continuity-payload.SECRET-sig"
                   },
                   "provenance" => %{"session_id" => "prov-sess-7"}
                 })
               )

      assert {agent_id, session_id, payload_text} = governed_effect_attribution(key)
      assert agent_id == agent
      assert session_id == "prov-sess-7"
      # Invariant 1/7: neither credential may appear anywhere in the durable record.
      refute payload_text =~ "SECRET-cs-token"
      refute payload_text =~ "client_session_id"
      refute payload_text =~ "SECRET-continuity-payload"
      refute payload_text =~ "continuity_token"
    end

    test "a keyed provenance session id is stored only as its audit digest" do
      key = tracked_key()
      keyed = "agent-5e728ecb-123-xjc4uauir6jvdvqxylny"

      assert {:ok, _} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "proposer" => %{"agent_uuid" => "5e728ecb-1234-4abc-8def-0123456789ab"},
                   "provenance" => %{"session_id" => keyed}
                 })
               )

      assert {_agent_id, session_id, payload_text} = governed_effect_attribution(key)
      assert session_id == "csid:96ac49cb17c64d38ad2468be"
      refute payload_text =~ keyed
    end

    test "required leases persist only the surface and ttl allowlist" do
      key = tracked_key()
      surface = "dialectic:/lease-scrub-#{System.unique_integer([:positive])}"

      assert {:ok, _} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "required_leases" => [
                     %{
                       "surface" => surface,
                       "ttl_s" => 300,
                       "authorization" => "Bearer SECRET-lease-field",
                       "unexpected" => "drop-me"
                     }
                   ]
                 })
               )

      assert [row] = governed_effect_rows(key)
      assert row["required_leases"] == [%{"surface" => surface, "ttl_s" => 300}]
      refute Jason.encode!(row) =~ "SECRET-lease-field"
      refute Jason.encode!(row) =~ "drop-me"
    end
  end

  describe "idempotency (contract §4)" do
    test "same key + same digest → idempotent replay of the same effect_id" do
      key = tracked_key()
      body = base(%{"idempotency_key" => key, "payload" => %{"summary" => "x"}})

      assert {:ok, first} = GovernedEffect.handle(body)
      refute first.idempotent

      assert {:ok, second} = GovernedEffect.handle(body)
      assert second.idempotent
      assert second.effect_id == first.effect_id

      # replay does not append a second row
      assert [_one] = governed_effect_rows(key)
    end

    test "same key + different digest → idempotency_conflict" do
      key = tracked_key()

      assert {:ok, _} =
               GovernedEffect.handle(base(%{"idempotency_key" => key, "surface" => "repo://a"}))

      assert {:error, :idempotency_conflict} =
               GovernedEffect.handle(base(%{"idempotency_key" => key, "surface" => "repo://b"}))
    end

    test "a stored row with a NULL idempotency_digest does not crash the retry (CaseClauseError guard)" do
      key = tracked_key()
      # Simulate a corrupt/legacy row: a record_only event for this key whose
      # payload has no idempotency_digest. The lookup must treat it as not-found
      # (persist fresh) rather than returning a digest:nil map that matches no
      # case clause and raises CaseClauseError.
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "INSERT INTO audit.events (ts, event_type, payload) " <>
          "VALUES (now(), 'governed_effect.record_only', ($1::text)::jsonb)",
        [Jason.encode!(%{"idempotency_key" => key, "effect_lane" => "governed_effect"})]
      )

      assert {:ok, body} = GovernedEffect.handle(base(%{"idempotency_key" => key}))
      refute body.idempotent
    end
  end

  describe "record_only -> execute promotion continuity" do
    test "a promoted file_write commits only the exact shadowed bytes and records the receipt" do
      shadow_key = tracked_key()
      execute_key = tracked_key()

      path =
        Path.join(System.tmp_dir!(), "unitares-promotion-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"
      content = "promoted bytes\n"
      proposer = "00000000-0000-0000-0000-0000000000aa"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      assert {:ok, shadow} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => shadow_key,
                   "custody_mode" => "record_only",
                   "effect_type" => "file_write",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{
                     "sha256" => sha256(content),
                     "summary" => "loop-0 reversible file update"
                   },
                   "proposer" => %{
                     "agent_uuid" => proposer,
                     "continuity_token" => "test-strong-shadow-proof"
                   },
                   "provenance" => %{
                     "session_id" => "loop-0-shadow",
                     "verification_source" => "external_test"
                   }
                 })
               )

      assert shadow.fermata["schema"] == "fermata.governed-effect-ir.v0"

      assert {:ok, executed} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "effect_type" => "file_write",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => content},
                   "proposer" => %{"agent_uuid" => proposer},
                   "provenance" => %{"session_id" => "loop-0-execute"},
                   "promotion" => promotion(shadow.effect_id)
                 })
               )

      assert File.read!(path) == content
      assert executed.promotion["record_only_effect_id"] == shadow.effect_id
      assert executed.promotion["payload_sha256"] == sha256(content)
      assert executed.promotion["predecessor_reverified_tier"] == "strong"
      assert executed.promotion["predecessor_proposer_agent_uuid"] == proposer
      assert executed.promotion["continuity_verified"]
      assert executed.fermata["proposal_id"] == shadow.effect_id

      assert [row] = execute_rows(execute_key)
      assert row["status"] == "committed"
      assert row["promotion"]["approval_ref"] == "review:loop-0:approved"
      assert row["fermata"]["intent_sha256"] == executed.fermata["intent_sha256"]

      assert {:ok, stored} = UnitaresLeasePlane.EffectRepo.get_payload(executed.effect_id)
      assert stored.payload_sha256 == sha256(content)
      assert stored.committed_at
    end

    for action <- [:revoke, :expire], retry_key <- [:same, :new] do
      @tag :tmp_dir
      @tag :promotion_custody
      test "#{action} after veto leaves promotion retryable with #{retry_key} key", %{
        tmp_dir: dir
      } do
        set_file_write_flags(true)
        path = Path.join(dir, "promotion.txt")
        surface = canonical("file://" <> path)
        path = String.replace_prefix(surface, "file://", "")
        File.mkdir_p!(Path.dirname(path))
        File.write!(path, "original")

        on_exit(fn ->
          LeaseTestHelpers.cleanup_surface(surface)
          File.rm(path)
        end)

        content = "promoted once"
        proposer = LeaseTestHelpers.random_uuid()
        shadow_key = tracked_key()
        execute_key = tracked_key()
        replacement_key = tracked_key()

        common = %{
          "surface" => surface,
          "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
          "proposer" => %{"agent_uuid" => proposer, "continuity_token" => "strong-test-proof"}
        }

        assert {:ok, shadow} =
                 GovernedEffect.handle(
                   base(
                     Map.merge(common, %{
                       "idempotency_key" => shadow_key,
                       "payload" => %{"sha256" => sha256(content), "summary" => "promotion retry"}
                     })
                   )
                 )

        envelope =
          base(
            Map.merge(common, %{
              "idempotency_key" => execute_key,
              "custody_mode" => "execute",
              "payload" => %{"path" => path, "content" => content},
              "promotion" => promotion(shadow.effect_id)
            })
          )

        Application.put_env(
          :lease_plane,
          :governance_veto_client,
          UnitaresLeasePlane.LockAdmissionGovernanceVeto
        )

        parent = self()

        request =
          Task.async(fn ->
            Process.put(:admission_observer, parent)
            GovernedEffect.handle(envelope)
          end)

        assert_receive {:admission_locked, locker, backend}, 2_000
        # The post-veto read is lock-free. Wait until execution actually reaches
        # durable admission's FOR UPDATE before changing custody in the locker.
        wait_for_admission(backend)
        send(locker, unquote(action))
        expected = if unquote(action) == :revoke, do: :revoked, else: :custody_expired
        assert {:error, ^expected} = Task.await(request)
        assert File.read!(path) == "original"
        assert [refusal] = execute_rows(execute_key)
        assert refusal["custody_check"] == "durable_admission"
        assert {:ok, nil} = UnitaresLeasePlane.EffectRepo.get_payload(refusal["effect_id"])

        Application.put_env(
          :lease_plane,
          :governance_veto_client,
          UnitaresLeasePlane.AllowGovernanceVeto
        )

        retry =
          if unquote(retry_key) == :same,
            do: envelope,
            else: Map.put(envelope, "idempotency_key", replacement_key)

        assert {:ok, result} = GovernedEffect.handle(retry)
        assert result.effect_id == refusal["effect_id"]
        assert File.read!(path) == content

        assert {:ok, %{committed_at: committed}} =
                 UnitaresLeasePlane.EffectRepo.get_payload(result.effect_id)

        assert committed
      end
    end

    test "hash mismatch fails before lease, veto, or file mutation" do
      shadow_key = tracked_key()
      execute_key = tracked_key()

      path =
        Path.join(System.tmp_dir!(), "unitares-promotion-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"
      proposer = "00000000-0000-0000-0000-0000000000aa"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      assert {:ok, shadow} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => shadow_key,
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{
                     "sha256" => sha256("shadowed bytes\n"),
                     "summary" => "mismatch denial case"
                   },
                   "proposer" => %{
                     "agent_uuid" => proposer,
                     "continuity_token" => "test-strong-shadow-proof"
                   }
                 })
               )

      assert {:error, :promotion_mismatch} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "different bytes\n"},
                   "proposer" => %{"agent_uuid" => proposer},
                   "promotion" => promotion(shadow.effect_id)
                 })
               )

      refute File.exists?(path)
      assert execute_rows(execute_key) == []
    end

    test "surface A cannot promote bytes to payload path and lease surface B" do
      shadow_key = tracked_key()
      execute_key = tracked_key()
      proposer = "00000000-0000-0000-0000-0000000000aa"
      content = "same bytes, different target\n"

      path_a =
        Path.join(System.tmp_dir!(), "unitares-promotion-a-#{System.unique_integer([:positive])}")

      path_b =
        Path.join(System.tmp_dir!(), "unitares-promotion-b-#{System.unique_integer([:positive])}")

      surface_a = "file://#{path_a}"
      surface_b = "file://#{path_b}"

      on_exit(fn ->
        File.rm(path_a)
        File.rm(path_b)
      end)

      set_file_write_flags(true)

      assert {:ok, shadow} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => shadow_key,
                   "surface" => surface_a,
                   "required_leases" => [%{"surface" => surface_a, "ttl_s" => 300}],
                   "payload" => %{"sha256" => sha256(content), "summary" => "surface A"},
                   "proposer" => %{
                     "agent_uuid" => proposer,
                     "continuity_token" => "test-strong-shadow-proof"
                   }
                 })
               )

      assert {:error, :surface_path_mismatch} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "surface" => surface_a,
                   "required_leases" => [%{"surface" => surface_b, "ttl_s" => 300}],
                   "payload" => %{"path" => path_b, "content" => content},
                   "proposer" => %{"agent_uuid" => proposer},
                   "promotion" => promotion(shadow.effect_id)
                 })
               )

      refute File.exists?(path_a)
      refute File.exists?(path_b)
      assert execute_rows(execute_key) == []
    end

    test "an unstamped shadow is recorded as unverified but cannot be promoted" do
      shadow_key = tracked_key()
      execute_key = tracked_key()
      proposer = "00000000-0000-0000-0000-0000000000aa"
      content = "unverified shadow\n"

      path =
        Path.join(System.tmp_dir!(), "unitares-unverified-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      assert {:ok, shadow} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => shadow_key,
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"sha256" => sha256(content), "summary" => "no proof"},
                   "proposer" => %{"agent_uuid" => proposer}
                 })
               )

      assert shadow.identity_assurance_tier == "unverified"

      assert {:error, :promotion_predecessor_unverifiable} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => content},
                   "proposer" => %{"agent_uuid" => proposer},
                   "promotion" => promotion(shadow.effect_id)
                 })
               )

      refute File.exists?(path)
      assert execute_rows(execute_key) == []
    end

    test "an unexpected predecessor Fermata receipt field cannot be promoted" do
      shadow_key = tracked_key()
      execute_key = tracked_key()
      proposer = "00000000-0000-0000-0000-0000000000aa"
      content = "tampered receipt\n"

      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-fermata-tamper-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      assert {:ok, shadow} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => shadow_key,
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"sha256" => sha256(content), "summary" => "tamper"},
                   "proposer" => %{
                     "agent_uuid" => proposer,
                     "continuity_token" => "test-strong-shadow-proof"
                   }
                 })
               )

      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "UPDATE audit.events SET payload = " <>
          "jsonb_set(payload, '{fermata,unexpected}', '\"tampered\"'::jsonb) " <>
          "WHERE event_type = 'governed_effect.record_only' AND payload->>'effect_id' = $1",
        [shadow.effect_id]
      )

      assert {:error, :promotion_predecessor_unverifiable} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => content},
                   "proposer" => %{"agent_uuid" => proposer},
                   "promotion" => promotion(shadow.effect_id)
                 })
               )

      refute File.exists?(path)
      assert execute_rows(execute_key) == []
    end

    test "execute idempotency rejects direct-to-promoted and predecessor collisions" do
      direct_key = tracked_key()
      promoted_key = tracked_key()
      reused_predecessor_key = tracked_key()
      shadow_a_key = tracked_key()
      shadow_b_key = tracked_key()
      proposer = "00000000-0000-0000-0000-0000000000aa"
      content = "idempotency-bound promotion\n"

      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-idem-promotion-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      execute_body =
        base(%{
          "custody_mode" => "execute",
          "surface" => surface,
          "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
          "payload" => %{"path" => path, "content" => content},
          "proposer" => %{"agent_uuid" => proposer}
        })

      assert {:ok, _direct} =
               GovernedEffect.handle(Map.put(execute_body, "idempotency_key", direct_key))

      shadow = fn key ->
        GovernedEffect.handle(
          base(%{
            "idempotency_key" => key,
            "surface" => surface,
            "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
            "payload" => %{"sha256" => sha256(content), "summary" => "idempotency"},
            "proposer" => %{
              "agent_uuid" => proposer,
              "continuity_token" => "test-strong-shadow-proof"
            }
          })
        )
      end

      assert {:ok, shadow_a} = shadow.(shadow_a_key)
      assert {:ok, shadow_b} = shadow.(shadow_b_key)

      direct_as_promotion =
        execute_body
        |> Map.put("idempotency_key", direct_key)
        |> Map.put("promotion", promotion(shadow_a.effect_id))

      assert {:error, :idempotency_conflict} = GovernedEffect.handle(direct_as_promotion)

      promoted_a =
        execute_body
        |> Map.put("idempotency_key", promoted_key)
        |> Map.put("promotion", promotion(shadow_a.effect_id))

      assert {:ok, first} = GovernedEffect.handle(promoted_a)
      assert first.promotion["record_only_effect_id"] == shadow_a.effect_id

      assert {:ok, replay} = GovernedEffect.handle(promoted_a)
      assert replay.idempotent
      assert replay.promotion == first.promotion

      promoted_b = Map.put(promoted_a, "promotion", promotion(shadow_b.effect_id))
      assert {:error, :idempotency_conflict} = GovernedEffect.handle(promoted_b)
      assert [_one] = execute_rows(promoted_key)

      reused_predecessor = Map.put(promoted_a, "idempotency_key", reused_predecessor_key)

      assert {:error, :promotion_already_consumed} =
               GovernedEffect.handle(reused_predecessor)

      assert execute_rows(reused_predecessor_key) == []
    end

    test "direct file_write preserves legacy float payload compatibility without a false receipt" do
      execute_key = tracked_key()
      proposer = "00000000-0000-0000-0000-0000000000aa"
      content = "legacy direct payload\n"

      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-direct-float-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"

      on_exit(fn -> File.rm(path) end)
      set_file_write_flags(true)

      assert {:ok, executed} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => execute_key,
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [
                     %{"surface" => surface, "ttl_s" => 300, "extra" => "dropped"}
                   ],
                   "payload" => %{
                     "path" => path,
                     "content" => content,
                     "legacy_ratio" => 1.25
                   },
                   "proposer" => %{"agent_uuid" => proposer}
                 })
               )

      assert File.read!(path) == content
      assert executed.fermata["schema"] == "unitares.fermata-receipt-unavailable.v1"
      assert executed.fermata["reason"] == "float_in_payload"
      refute Map.has_key?(executed.fermata, "intent_sha256")

      assert [row] = execute_rows(execute_key)
      refute Jason.encode!(row) =~ "legacy_ratio"
      refute Jason.encode!(row) =~ "dropped"
    end

    test "missing predecessor and incomplete receipts fail closed" do
      execute_key = tracked_key()
      path = Path.join(System.tmp_dir!(), "unitares-promotion-missing")
      surface = "file://#{path}"

      set_file_write_flags(false)

      incomplete =
        base(%{
          "idempotency_key" => execute_key,
          "custody_mode" => "execute",
          "surface" => surface,
          "payload" => %{"path" => path, "content" => "x"},
          "promotion" => %{"record_only_effect_id" => "missing"}
        })

      assert {:error, detail} = GovernedEffect.handle(incomplete)
      assert detail =~ "decision_standard_ref"

      complete = %{
        incomplete
        | "promotion" => promotion("00000000-0000-0000-0000-000000000000")
      }

      assert {:error, :promotion_predecessor_not_found} = GovernedEffect.handle(complete)
      assert execute_rows(execute_key) == []
    end
  end

  describe "file_write lease custody is returned on completion" do
    for {change, expected} <- [
          {:release, :revoked},
          {:expire, :custody_expired},
          {:replace, :revoked}
        ] do
      @tag :tmp_dir
      @tag :custody_revocation
      @tag custody_change: change, custody_expected: expected
      test "#{change} during the veto refuses execution and preserves the target", %{
        tmp_dir: dir,
        custody_change: change,
        custody_expected: expected
      } do
        path = Path.join(dir, "custody.txt")
        File.write!(path, "original\n")
        surface = canonical("file://#{path}")
        key = tracked_key()
        on_exit(fn -> LeaseTestHelpers.cleanup_surface(surface) end)
        set_file_write_flags(true)

        Process.put(:change_effect_custody, fn _env ->
          {:ok, lease} = UnitaresLeasePlane.Repo.status(surface)
          Process.put(:original_effect_lease_id, lease.lease_id)

          case change do
            :expire ->
              Postgrex.query!(
                UnitaresLeasePlane.DB,
                "UPDATE lease_plane.surface_leases " <>
                  "SET expires_at = clock_timestamp() - interval '1 second' " <>
                  "WHERE lease_id::text = $1",
                [lease.lease_id]
              )

            change ->
              :ok = UnitaresLeasePlane.Repo.release(lease.lease_id, "forced")

              if change == :replace do
                # Even the SAME principal's new lease cannot revive the old
                # effect's custody, or be released by that effect's cleanup.
                {:ok, replacement, :new} =
                  UnitaresLeasePlane.Repo.acquire(%{
                    surface_id: surface,
                    holder_agent_uuid: lease.holder_agent_uuid,
                    holder_kind: "remote_heartbeat",
                    ttl_s: 300
                  })

                Process.put(:replacement_effect_lease_id, replacement.lease_id)
              end
          end
        end)

        Application.put_env(
          :lease_plane,
          :governance_veto_client,
          UnitaresLeasePlane.CustodyChangeGovernanceVeto
        )

        body =
          base(%{
            "idempotency_key" => key,
            "custody_mode" => "execute",
            "surface" => surface,
            "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
            "payload" => %{"path" => path, "content" => "unauthorized\n"},
            "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000ab"}
          })

        put_test_env(:bearer_token, "custody-regression-bearer")

        conn =
          Plug.Test.conn(:post, "/v1/effects", Jason.encode!(body))
          |> Plug.Conn.put_req_header("content-type", "application/json")
          |> Plug.Conn.put_req_header("authorization", "Bearer custody-regression-bearer")
          |> UnitaresLeasePlane.HTTPRouter.call(UnitaresLeasePlane.HTTPRouter.init([]))

        assert conn.status == 409
        assert Jason.decode!(conn.resp_body)["error"] == Atom.to_string(expected)

        assert File.read!(path) == "original\n"
        assert [row] = execute_rows(key)
        assert row["status"] == Atom.to_string(expected)
        assert row["lease_ids"] == [Process.get(:original_effect_lease_id)]

        assert %{rows: [[0]]} =
                 Postgrex.query!(
                   UnitaresLeasePlane.DB,
                   "SELECT count(*) FROM effects.payloads WHERE idempotency_key = $1",
                   [key]
                 )

        if change == :replace do
          assert {:ok, replacement} = UnitaresLeasePlane.Repo.status(surface)
          assert replacement.lease_id == Process.get(:replacement_effect_lease_id)
        else
          # A refusal must not poison the idempotency key: a later request
          # obtains fresh custody and goes through the veto again.
          Application.put_env(
            :lease_plane,
            :governance_veto_client,
            UnitaresLeasePlane.AllowGovernanceVeto
          )

          assert {:ok, _} = GovernedEffect.handle(body)
          assert File.read!(path) == "unauthorized\n"
        end
      end
    end

    # release_all used a release_reason the surface_leases CHECK constraint
    # rejects, and discarded the error: every governed file_write left its
    # leases active until the TTL reaper labelled them reaped_remote_ttl.
    test "a committed file_write releases its lease as 'normal'" do
      path =
        Path.join(System.tmp_dir!(), "unitares-ge-release-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"

      on_exit(fn ->
        File.rm(path)
        LeaseTestHelpers.cleanup_surface(canonical(surface))
      end)

      set_file_write_flags(true)

      assert {:ok, _} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => tracked_key(),
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "released\n"},
                   "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000ab"}
                 })
               )

      assert lease_rows(surface) == [{true, "normal"}]
    end

    test "a governance-blocked file_write still releases its lease as 'normal'" do
      path =
        Path.join(System.tmp_dir!(), "unitares-ge-blocked-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"

      on_exit(fn -> LeaseTestHelpers.cleanup_surface(canonical(surface)) end)

      set_file_write_flags(true)

      Application.put_env(
        :lease_plane,
        :governance_veto_client,
        UnitaresLeasePlane.BlockGovernanceVeto
      )

      assert {:error, :governance_blocked} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => tracked_key(),
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "never written\n"},
                   "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000ac"}
                 })
               )

      refute File.exists?(path)
      assert lease_rows(surface) == [{true, "normal"}]
    end

    test "a quarantined write keeps its lease instead of releasing a dirty surface" do
      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-ge-quarantine-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"

      on_exit(fn -> LeaseTestHelpers.cleanup_surface(canonical(surface)) end)

      set_file_write_flags(true)
      put_test_env(:effect_file_ops, UnitaresLeasePlane.FailingEffectFileOps)

      assert {:error, :rollback_failed} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => tracked_key(),
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "never lands\n"},
                   "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000ae"}
                 })
               )

      assert lease_rows(surface) == [{false, nil}]
    end

    test "a write awaiting its committed mark keeps its lease until recovery" do
      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-ge-markdefer-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"

      on_exit(fn ->
        File.rm(path)
        LeaseTestHelpers.cleanup_surface(canonical(surface))
      end)

      set_file_write_flags(true)
      put_test_env(:effect_repo, UnitaresLeasePlane.MarkFailsEffectRepo)

      assert {:ok, %{result: %{mark_deferred: true}}} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => tracked_key(),
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "landed\n"},
                   "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000af"}
                 })
               )

      assert File.read!(path) == "landed\n"
      assert lease_rows(surface) == [{false, nil}]
    end

    # Same proposer, surface already held (a concurrent effect or a direct
    # lease): acquire returns that row as :idempotent. Sharing it would let the
    # first effect to finish release custody out from under the other.
    test "a surface the proposer already holds is lease_held and its lease is left alone" do
      path =
        Path.join(System.tmp_dir!(), "unitares-ge-preheld-#{System.unique_integer([:positive])}")

      surface = "file://#{path}"
      proposer = "00000000-0000-0000-0000-0000000000ad"

      on_exit(fn -> LeaseTestHelpers.cleanup_surface(canonical(surface)) end)

      assert {:ok, _, :new} =
               UnitaresLeasePlane.Repo.acquire(%{
                 surface_id: canonical(surface),
                 holder_agent_uuid: proposer,
                 holder_kind: "remote_heartbeat",
                 ttl_s: 300
               })

      set_file_write_flags(true)

      assert {:error, :lease_held} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => tracked_key(),
                   "custody_mode" => "execute",
                   "surface" => surface,
                   "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
                   "payload" => %{"path" => path, "content" => "never written\n"},
                   "proposer" => %{"agent_uuid" => proposer}
                 })
               )

      refute File.exists?(path)
      assert lease_rows(surface) == [{false, nil}]
    end

    test "a same-key retry after a pre-admission request crash acquires fresh custody and commits (#2620)" do
      path =
        Path.join(
          System.tmp_dir!(),
          "unitares-ge-crash2620-#{System.unique_integer([:positive])}"
        )

      surface = "file://#{path}"
      proposer = "00000000-0000-0000-0000-0000000000b1"
      key = tracked_key()
      parent = self()

      on_exit(fn ->
        File.rm(path)
        LeaseTestHelpers.cleanup_surface(canonical(surface))
      end)

      set_file_write_flags(true)

      body =
        base(%{
          "idempotency_key" => key,
          "custody_mode" => "execute",
          "surface" => surface,
          "required_leases" => [%{"surface" => surface, "ttl_s" => 300}],
          "payload" => %{"path" => path, "content" => "recovered after pre-admission crash\n"},
          "proposer" => %{"agent_uuid" => proposer}
        })

      Application.put_env(
        :lease_plane,
        :governance_veto_client,
        UnitaresLeasePlane.CustodyChangeGovernanceVeto
      )

      {req_pid, req_ref} =
        spawn_monitor(fn ->
          Process.put(:change_effect_custody, fn _env ->
            send(parent, {:in_veto, self()})

            receive do
              :continue -> :ok
            end
          end)

          GovernedEffect.handle(body)
        end)

      assert_receive {:in_veto, ^req_pid}, 2_000
      assert {:ok, active_lease} = UnitaresLeasePlane.Repo.status(canonical(surface))
      assert is_binary(active_lease.lease_id)

      Process.exit(req_pid, :kill)
      assert_receive {:DOWN, ^req_ref, :process, ^req_pid, :killed}, 2_000

      wait_until_released(surface)
      assert lease_rows(surface) == [{true, "normal"}]

      Application.put_env(
        :lease_plane,
        :governance_veto_client,
        UnitaresLeasePlane.AllowGovernanceVeto
      )

      assert {:ok, committed} = GovernedEffect.handle(body)
      assert committed.ok == true
      assert committed.result.bytes_written == 36
      assert File.read!(path) == "recovered after pre-admission crash\n"
      assert lease_rows(surface) == [{true, "normal"}, {true, "normal"}]
    end
  end

  describe "execute / agent_spawn (first execute slice)" do
    test "fail-closed: agent_spawn execute is execute_not_implemented when the flag is off" do
      # default state — flag unset
      assert {:error, :execute_not_implemented} =
               GovernedEffect.handle(
                 base(%{"custody_mode" => "execute", "effect_type" => "agent_spawn"})
               )
    end

    test "only agent_spawn is wired — other effect_types stay gated even with the flag on" do
      set_execute_flag(true, "http://127.0.0.1:8789")

      assert {:error, :execute_not_implemented} =
               GovernedEffect.handle(
                 base(%{"custody_mode" => "execute", "effect_type" => "file_write"})
               )
    end

    test "FAIL-CLOSED: flag on + governance veto unreachable → governance_blocked (never spawns)" do
      key = tracked_key()
      # Orchestrator reachable-looking, but the §6 governance veto points at a
      # closed port → the veto cannot affirmatively clear the effect → we must
      # NOT spawn. The orchestrator is never even reached.
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:1")

      assert {:error, :governance_blocked} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "custody_mode" => "execute",
                   "effect_type" => "agent_spawn",
                   "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000aa"},
                   "payload" => %{"cmd" => "echo", "args" => ["hi"]}
                 })
               )

      assert [row] = execute_rows(key)
      assert row["custody_mode"] == "execute"
      assert row["status"] == "governance_blocked"
      assert row["effect_lane"] == "governed_effect"
    end

    test "FAIL-CLOSED: an execute agent_spawn with no proposer is governance_blocked (unattributed)" do
      key = tracked_key()
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:8767")

      assert {:error, :governance_blocked} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "custody_mode" => "execute",
                   "effect_type" => "agent_spawn",
                   "payload" => %{"cmd" => "echo"}
                 })
               )
    end

    test "§7: a forwarded continuity_token never leaks into the persisted record" do
      key = tracked_key()
      # Gov veto unreachable → fail-closed regardless of the token (the token's
      # only effect is being forwarded for verification). The point of THIS test
      # is the no-leak invariant: even on the blocked path, the credential must
      # appear nowhere in the durable governance_blocked row.
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:1")

      assert {:error, :governance_blocked} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "custody_mode" => "execute",
                   "effect_type" => "agent_spawn",
                   "proposer" => %{
                     "agent_uuid" => "00000000-0000-0000-0000-0000000000aa",
                     "continuity_token" => "v1.SECRET-s7-payload.SECRET-s7-sig"
                   },
                   "payload" => %{"cmd" => "echo", "args" => ["hi"]}
                 })
               )

      assert [row] = execute_rows(key)
      assert row["status"] == "governance_blocked"
      row_text = Jason.encode!(row)
      refute row_text =~ "SECRET-s7-payload"
      refute row_text =~ "continuity_token"
    end

    test "§8: a forwarded effect_grant never leaks into the persisted record" do
      key = tracked_key()
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:1")

      assert {:error, :governance_blocked} =
               GovernedEffect.handle(
                 base(%{
                   "idempotency_key" => key,
                   "custody_mode" => "execute",
                   "effect_type" => "agent_spawn",
                   "proposer" => %{
                     "agent_uuid" => "00000000-0000-0000-0000-0000000000aa",
                     "effect_grant" => "gnt.v1.SECRET-s8-grant-payload.SECRET-s8-sig"
                   },
                   "payload" => %{"cmd" => "echo", "args" => ["hi"]}
                 })
               )

      assert [row] = execute_rows(key)
      assert row["status"] == "governance_blocked"
      row_text = Jason.encode!(row)
      refute row_text =~ "SECRET-s8-grant-payload"
      refute row_text =~ "effect_grant"
    end

    test "a governance_blocked row does NOT poison its idempotency key — the retry re-runs the veto" do
      key = tracked_key()
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:1")

      body =
        base(%{
          "idempotency_key" => key,
          "custody_mode" => "execute",
          "effect_type" => "agent_spawn",
          "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000aa"},
          "payload" => %{"cmd" => "echo", "args" => ["hi"]}
        })

      assert {:error, :governance_blocked} = GovernedEffect.handle(body)

      # The retry must NOT be answered as an idempotent replay of the refusal
      # ({:ok, %{idempotent: true, execution_id: nil}} would read as success to a
      # producer and evaluate the veto exactly once per key, forever). It must
      # go back through the veto — here still unreachable, so blocked again,
      # with a SECOND durable row.
      assert {:error, :governance_blocked} = GovernedEffect.handle(body)
      assert [_first, _second] = execute_rows(key)
    end

    test "a non-committed prior row with a different digest is not an idempotency_conflict" do
      key = tracked_key()
      set_execute_flag(true, "http://127.0.0.1:8789", "http://127.0.0.1:1")

      blocked = fn payload ->
        GovernedEffect.handle(
          base(%{
            "idempotency_key" => key,
            "custody_mode" => "execute",
            "effect_type" => "agent_spawn",
            "proposer" => %{"agent_uuid" => "00000000-0000-0000-0000-0000000000aa"},
            "payload" => payload
          })
        )
      end

      assert {:error, :governance_blocked} = blocked.(%{"cmd" => "echo", "args" => ["a"]})
      # Different payload → different digest against a mere refusal: this is a
      # fresh proposal, not a conflicting claim on a committed irreversible
      # spawn — it must reach the veto, not 409.
      assert {:error, :governance_blocked} = blocked.(%{"cmd" => "echo", "args" => ["b"]})
    end

    test "orchestrator_spec forwards bounded runtime and cd when named" do
      env = %{
        payload: %{
          "cmd" => "python3",
          "args" => ["-m", "agents.dialectic_reviewer"],
          "env" => %{"A" => "1"},
          "cd" => "/tmp/repo-root",
          "max_runtime_ms" => 4_500_000
        },
        proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa"
      }

      spec = GovernedEffect.orchestrator_spec(env)
      assert spec["cd"] == "/tmp/repo-root"
      assert spec["max_runtime_ms"] == 4_500_000
      assert spec["cmd"] == "python3"
      assert spec["lineage"]["parent_agent_uuid"] == "00000000-0000-0000-0000-0000000000aa"

      no_cd = GovernedEffect.orchestrator_spec(%{env | payload: Map.delete(env.payload, "cd")})
      refute Map.has_key?(no_cd, "cd")

      blank_cd = GovernedEffect.orchestrator_spec(%{env | payload: %{env.payload | "cd" => ""}})
      refute Map.has_key?(blank_cd, "cd")

      invalid_runtime =
        GovernedEffect.orchestrator_spec(%{
          env
          | payload: %{env.payload | "max_runtime_ms" => 0}
        })

      refute Map.has_key?(invalid_runtime, "max_runtime_ms")
    end

    test "orchestrator_spec sends a profile payload as the closed request, without lineage" do
      env = %{
        payload: %{
          "profile" => "dialectic.reviewer",
          "vars" => %{"DIALECTIC_SESSION_ID" => "s1"},
          "context_sha256" => String.duplicate("a", 64)
        },
        proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa"
      }

      assert GovernedEffect.orchestrator_spec(env) == %{
               "profile" => "dialectic.reviewer",
               "vars" => %{"DIALECTIC_SESSION_ID" => "s1"}
             }
    end
  end

  describe "§7 GovernanceVetoClient body forwarding" do
    alias UnitaresLeasePlane.GovernanceVetoClient

    test "the continuity_token is forwarded when present" do
      body =
        GovernanceVetoClient.build_veto_body(%{
          proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
          surface: "agent:x",
          effect_type: "agent_spawn",
          proposer_continuity_token: "v1.payload.sig"
        })

      assert body["proposer_continuity_token"] == "v1.payload.sig"
      assert body["proposer_agent_uuid"] == "00000000-0000-0000-0000-0000000000aa"
    end

    test "the key is OMITTED (not null) when the token is absent or blank" do
      for token <- [nil, ""] do
        body =
          GovernanceVetoClient.build_veto_body(%{
            proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
            surface: "agent:x",
            effect_type: "agent_spawn",
            proposer_continuity_token: token
          })

        refute Map.has_key?(body, "proposer_continuity_token"),
               "token=#{inspect(token)} should be omitted, not sent as null"
      end

      # also when the env never carried the key at all
      body =
        GovernanceVetoClient.build_veto_body(%{
          proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
          surface: "agent:x",
          effect_type: "agent_spawn"
        })

      refute Map.has_key?(body, "proposer_continuity_token")
    end
  end

  describe "§8 effect-binding body forwarding (#1075)" do
    alias UnitaresLeasePlane.GovernanceVetoClient

    test "the grant + content fields are forwarded when a grant is present" do
      body =
        GovernanceVetoClient.build_veto_body(%{
          proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
          surface: "file://sandbox/x",
          effect_type: "file_write",
          custody_mode: "execute",
          idempotency_key: "idem-001",
          payload: %{"path" => "sandbox/x", "bytes" => "hi"},
          proposer_effect_grant: "gnt.v1.payload.sig"
        })

      assert body["proposer_effect_grant"] == "gnt.v1.payload.sig"
      assert body["custody_mode"] == "execute"
      assert body["idempotency_key"] == "idem-001"
      # payload_sha256 must equal the idempotency payload_hash (sha256 of the
      # JSON-encoded payload, lowercase hex) so the grant's psha verifies.
      expected =
        :crypto.hash(:sha256, Jason.encode!(%{"path" => "sandbox/x", "bytes" => "hi"}))
        |> Base.encode16(case: :lower)

      assert body["payload_sha256"] == expected
    end

    test "no binding keys are added when the grant is absent or blank (byte-identical)" do
      for grant <- [nil, ""] do
        env = %{
          proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
          surface: "file://sandbox/x",
          effect_type: "file_write",
          custody_mode: "execute",
          idempotency_key: "idem-001",
          payload: %{"a" => 1},
          proposer_effect_grant: grant
        }

        body = GovernanceVetoClient.build_veto_body(env)

        for k <- ~w(proposer_effect_grant payload_sha256 custody_mode idempotency_key) do
          refute Map.has_key?(body, k),
                 "grant=#{inspect(grant)} should add no binding key #{k}"
        end
      end

      # and when the env never carried the grant key at all
      body =
        GovernanceVetoClient.build_veto_body(%{
          proposer_agent_uuid: "00000000-0000-0000-0000-0000000000aa",
          surface: "file://sandbox/x",
          effect_type: "file_write"
        })

      refute Map.has_key?(body, "proposer_effect_grant")
    end
  end

  defp wait_for_admission(backend, attempts \\ 200)
  defp wait_for_admission(_backend, 0), do: flunk("admission did not wait on the lease lock")

  defp wait_for_admission(backend, attempts) do
    %{rows: [[waiting]]} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))",
        [backend]
      )

    unless waiting do
      Process.sleep(10)
      wait_for_admission(backend, attempts - 1)
    end
  end

  defp wait_until_released(surface, attempts \\ 200)

  defp wait_until_released(_surface, 0),
    do: flunk("pre-admission lease was not released after crash")

  defp wait_until_released(surface, attempts) do
    case UnitaresLeasePlane.Repo.status(canonical(surface)) do
      {:ok, nil} ->
        :ok

      _ ->
        Process.sleep(10)
        wait_until_released(surface, attempts - 1)
    end
  end

  defp promotion(record_only_effect_id) do
    %{
      "record_only_effect_id" => record_only_effect_id,
      "decision_standard_ref" => "docs/evals/loop-0.md#decision-rule",
      "approval_ref" => "review:loop-0:approved",
      "evidence_refs" => ["test:governed-effect-promotion"]
    }
  end

  defp set_file_write_flags(commit?) do
    previous = %{
      execute: Application.get_env(:lease_plane, :execute_file_write_enabled),
      commit: Application.get_env(:lease_plane, :execute_file_write_commit_enabled),
      promotion: Application.get_env(:lease_plane, :governed_effect_promotion_enabled),
      veto: Application.get_env(:lease_plane, :governance_veto_client)
    }

    Application.put_env(:lease_plane, :execute_file_write_enabled, true)
    Application.put_env(:lease_plane, :execute_file_write_commit_enabled, commit?)
    Application.put_env(:lease_plane, :governed_effect_promotion_enabled, true)

    Application.put_env(
      :lease_plane,
      :governance_veto_client,
      UnitaresLeasePlane.AllowGovernanceVeto
    )

    on_exit(fn ->
      restore(:execute_file_write_enabled, previous.execute)
      restore(:execute_file_write_commit_enabled, previous.commit)
      restore(:governed_effect_promotion_enabled, previous.promotion)
      restore(:governance_veto_client, previous.veto)
    end)
  end

  # Toggle the execute flag + orchestrator + governance-veto config for one test,
  # resetting after. `gov_url` defaults to a closed port so the veto fails closed
  # unless a test deliberately points it somewhere reachable.
  defp set_execute_flag(enabled?, url, gov_url \\ "http://127.0.0.1:1") do
    prev_enabled = Application.get_env(:lease_plane, :execute_agent_spawn_enabled)
    prev_url = Application.get_env(:lease_plane, :agent_orchestrator_url)
    prev_bearer = Application.get_env(:lease_plane, :agent_orchestrator_bearer_token)
    prev_gov = Application.get_env(:lease_plane, :governance_url)

    Application.put_env(:lease_plane, :execute_agent_spawn_enabled, enabled?)
    Application.put_env(:lease_plane, :agent_orchestrator_url, url)
    Application.put_env(:lease_plane, :governance_url, gov_url)

    Application.put_env(
      :lease_plane,
      :agent_orchestrator_bearer_token,
      "test-orchestrator-bearer"
    )

    on_exit(fn ->
      restore(:execute_agent_spawn_enabled, prev_enabled)
      restore(:agent_orchestrator_url, prev_url)
      restore(:agent_orchestrator_bearer_token, prev_bearer)
      restore(:governance_url, prev_gov)
    end)
  end

  defp put_test_env(key, value) do
    previous = Application.get_env(:lease_plane, key)
    Application.put_env(:lease_plane, key, value)
    on_exit(fn -> restore(key, previous) end)
  end

  defp restore(key, nil), do: Application.delete_env(:lease_plane, key)
  defp restore(key, val), do: Application.put_env(:lease_plane, key, val)

  # Leases are keyed by the canonical surface (file:// paths resolve symlinks).
  defp canonical(surface) do
    {:ok, canon} = UnitaresLeasePlane.Canonicalize.canonicalize(surface)
    canon
  end

  # {released?, release_reason} for every lease row ever taken on the surface.
  defp lease_rows(surface) do
    %{rows: rows} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT released_at IS NOT NULL, release_reason FROM lease_plane.surface_leases " <>
          "WHERE surface_id = $1",
        [canonical(surface)]
      )

    Enum.map(rows, fn [released, reason] -> {released, reason} end)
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

  # --- audit.events probes (the durable governed-effect sink) ---

  defp governed_effect_rows(key) do
    %{rows: rows} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT payload::text FROM audit.events " <>
          "WHERE event_type = 'governed_effect.record_only' AND payload->>'idempotency_key' = $1",
        [key]
      )

    Enum.map(rows, fn [payload_text] -> Jason.decode!(payload_text) end)
  end

  defp governed_effect_attribution(key) do
    %{rows: [[agent_id, session_id, payload_text]]} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT agent_id, session_id, payload::text FROM audit.events " <>
          "WHERE event_type = 'governed_effect.record_only' AND payload->>'idempotency_key' = $1",
        [key]
      )

    {agent_id, session_id, payload_text}
  end

  describe "idempotency_digest" do
    test "deterministic for identical digest fields" do
      env = %{
        effect_type: "file_write",
        surface: "s",
        custody_mode: "record_only",
        payload: %{"a" => 1}
      }

      assert GovernedEffect.idempotency_digest(env) == GovernedEffect.idempotency_digest(env)
    end

    test "excludes provenance/proposer — extra keys do not change the digest" do
      env = %{effect_type: "file_write", surface: "s", custody_mode: "record_only", payload: %{}}

      with_prov =
        Map.merge(env, %{provenance: %{"session_id" => "z"}, proposer: %{"agent_uuid" => "u"}})

      assert GovernedEffect.idempotency_digest(env) ==
               GovernedEffect.idempotency_digest(with_prov)
    end

    test "differs when payload differs" do
      a = %{
        effect_type: "file_write",
        surface: "s",
        custody_mode: "record_only",
        payload: %{"a" => 1}
      }

      b = %{a | payload: %{"a" => 2}}
      refute GovernedEffect.idempotency_digest(a) == GovernedEffect.idempotency_digest(b)
    end

    test "differs when effect_type or surface differs" do
      a = %{effect_type: "file_write", surface: "s", custody_mode: "record_only", payload: %{}}

      refute GovernedEffect.idempotency_digest(a) ==
               GovernedEffect.idempotency_digest(%{a | effect_type: "repo_commit"})

      refute GovernedEffect.idempotency_digest(a) ==
               GovernedEffect.idempotency_digest(%{a | surface: "s2"})
    end
  end
end
