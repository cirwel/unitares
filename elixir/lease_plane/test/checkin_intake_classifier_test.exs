defmodule UnitaresLeasePlane.CheckinIntake.ClassifierTest do
  # Bodies follow the shapes the Python server builds for
  # `POST /v1/tools/call` with `name: "process_agent_update"`:
  # `src/http_routes/tools.py`, `src/services/checkpoint_service.py`,
  # `src/services/update_workflow_service.py`,
  # `src/mcp_handlers/identity_bootstrap.py`,
  # `src/mcp_handlers/error_handling.py`.
  use ExUnit.Case, async: true

  alias UnitaresLeasePlane.CheckinIntake.Classifier

  @checkpoint_id "0d1c8a52-5c1e-4b7e-9c55-3a0f6f0f2a11"

  defp ok(result),
    do: {:ok, 200, %{"name" => "process_agent_update", "result" => result, "success" => true}}

  defp receipt(overrides \\ %{}) do
    Map.merge(
      %{
        "schema" => "checkpoint.acceptance.v1",
        "status" => "accepted",
        "checkpoint_id" => @checkpoint_id,
        "event_id" => @checkpoint_id,
        "identity_id" => 41,
        "seq" => 1,
        "idempotent_replay" => false,
        "acceptance_retry_idempotent" => true,
        "assessment" => %{"assessor" => "eisv-sync-v1", "status" => "completed"}
      },
      overrides
    )
  end

  defp identity_required(surface_context) do
    %{
      "status" => "identity_required",
      "tool" => "process_agent_update",
      "refused" => true,
      "hint" => "…",
      "rollout_flag" => "STRICT_IDENTITY_REQUIRED",
      "surface_context" => Map.merge(%{"transport_surface" => "rest_tool_call"}, surface_context)
    }
  end

  describe "delivered: only an accepted checkpoint receipt" do
    test "an assessed success" do
      body = %{"success" => true, "_mode" => "compact", "checkpoint" => receipt()}
      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :completed}
    end

    test "a success in a mode with no agent_id or decision keys" do
      body = %{
        "success" => true,
        "_mode" => "mirror",
        "verdict" => %{},
        "checkpoint" => receipt()
      }

      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :completed}
    end

    test "a replay is delivered, and says nothing about the original assessment" do
      body = %{
        "success" => true,
        "assessment_repeated" => false,
        "message" => "Returning the original accepted checkpoint; assessment was not repeated.",
        "checkpoint" =>
          receipt(%{
            "idempotent_replay" => true,
            "assessment" => %{"status" => "not_repeated"}
          })
      }

      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    test "a replay whose receipt still reads completed is not taken as assessed" do
      body = %{"success" => true, "checkpoint" => receipt(%{"idempotent_replay" => true})}
      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    for {code, status} <- [
          {"CHECKPOINT_ASSESSMENT_FAILED", "failed"},
          {"CHECKPOINT_ASSESSMENT_FAILED", "unconfirmed"},
          {"CHECKPOINT_ASSESSMENT_NOT_CLAIMED", "started"},
          {"CHECKPOINT_FOLLOWUP_FAILED", "not_requested"}
        ] do
      test "#{code} with assessment #{status} is accepted but not assessed" do
        body = %{
          "success" => false,
          "error_code" => unquote(code),
          "error" => "…",
          "assessment_repeated" => false,
          "checkpoint" => receipt(%{"assessment" => %{"status" => unquote(status)}})
        }

        assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
      end
    end

    test "a lost completion acknowledgement is accepted with the assessment unknown" do
      body = %{
        "success" => true,
        "checkpoint" => receipt(%{"assessment" => %{"status" => "unconfirmed"}})
      }

      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    test "a server with no assessor: accepted, nothing assessed" do
      body = %{
        "success" => true,
        "assessor" => "none",
        "message" => "Checkpoint recorded.",
        "checkpoint" =>
          receipt(%{"assessment" => %{"assessor" => "none", "status" => "not_requested"}})
      }

      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    test "a serialization failure that kept the receipt" do
      body = %{
        "success" => false,
        "error" => "Response serialization failed",
        "checkpoint" => receipt()
      }

      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    test "a receipt whose assessment is missing or malformed is accepted, assessment unknown" do
      for bad <- [nil, "unexpected", 7, [], %{"state" => "completed"}] do
        body = %{"success" => true, "checkpoint" => receipt(%{"assessment" => bad})}
        assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
      end

      body = %{"success" => true, "checkpoint" => Map.delete(receipt(), "assessment")}
      assert Classifier.classify(ok(body)) == {:delivered, @checkpoint_id, :unknown}
    end

    test "a receipt without a usable id is not a delivery" do
      for bad <- [nil, "", 7] do
        body = %{"success" => true, "checkpoint" => receipt(%{"checkpoint_id" => bad})}
        assert {:park, _} = Classifier.classify(ok(body))
      end
    end
  end

  describe "final: answers the same request always gets" do
    test "a key conflict" do
      body = %{
        "success" => false,
        "error_code" => "CHECKPOINT_KEY_CONFLICT",
        "checkpoint" => nil,
        "assessment_repeated" => false
      }

      assert Classifier.classify(ok(body)) == {:final, "CHECKPOINT_KEY_CONFLICT"}
    end

    test "a malformed or oversized request" do
      assert Classifier.classify({:ok, 400, %{"success" => false, "error_type" => "KeyError"}}) ==
               {:final, "http_400:KeyError"}

      assert Classifier.classify(
               {:ok, 413, %{"success" => false, "error" => "Request body too large"}}
             ) ==
               {:final, "http_413:untyped"}
    end
  end

  describe "retry: dependency failures and timeouts" do
    test "an unconfirmed acceptance" do
      body = %{
        "success" => false,
        "error_code" => "CHECKPOINT_UNCONFIRMED",
        "checkpoint" => %{"schema" => "checkpoint.acceptance.v1", "status" => "unconfirmed"}
      }

      assert Classifier.classify(ok(body)) == {:retry, "CHECKPOINT_UNCONFIRMED"}
    end

    for code <-
          ~w(LOCK_TIMEOUT REGISTRY_UNAVAILABLE CONNECTION_ERROR DATABASE_ERROR RESOURCE_LOCKED LOOP_DETECTED UNEXPECTED_ERROR) do
      test "#{code}" do
        body = %{"success" => false, "error_code" => unquote(code), "error" => "…"}
        assert Classifier.classify(ok(body)) == {:retry, unquote(code)}
      end
    end

    test "the 60 s handler timeout, which carries no receipt even if one was committed" do
      body = %{
        "success" => false,
        "error_code" => "TIMEOUT",
        "outcome" => "unknown",
        "operation" => "write"
      }

      assert Classifier.classify(ok(body)) == {:retry, "TIMEOUT"}
    end

    test "an unexpected error, with or without an inferred code" do
      uncoded = %{
        "success" => false,
        "error_type" => "unexpected_error",
        "error" => "An unexpected error occurred: boom"
      }

      assert Classifier.classify(ok(uncoded)) == {:retry, "unexpected_error:uncoded"}

      # A code inferred from the exception text does not turn a failed
      # attempt into an answer about the check-in.
      coded = Map.put(uncoded, "error_code", "INVALID_PARAM")
      assert Classifier.classify(ok(coded)) == {:retry, "unexpected_error:INVALID_PARAM"}
    end

    test "SERVER_MISCONFIGURED wire shape from core.py retries as a server setting fault" do
      body = %{
        "success" => false,
        "error" => "The server is misconfigured: invalid UNITARES_POLICY_ACTUATION",
        "error_code" => "SERVER_MISCONFIGURED",
        "error_category" => "system_error",
        "error_type" => "unexpected_error"
      }

      assert Classifier.classify(ok(body)) == {:retry, "unexpected_error:SERVER_MISCONFIGURED"}
    end

    test "the decorator's catch-all" do
      body = %{"success" => false, "error" => "Error executing tool 'process_agent_update': boom"}
      assert Classifier.classify(ok(body)) == {:retry, "tool_execution_error"}
    end

    test "an identity refusal that names a server-side fault" do
      pg =
        identity_required(%{
          "identity_resolution" => "failed",
          "identity_resolution_failure" => "pg_lookup_exception"
        })

      assert Classifier.classify(ok(pg)) == {:retry, "identity:pg_lookup_exception"}

      unusable =
        identity_required(%{
          "identity_resolution" => "failed",
          "identity_resolution_failure" => "unusable_result"
        })

      assert Classifier.classify(ok(unusable)) == {:retry, "identity:unusable_result"}

      substrate = identity_required(%{"resume_rejected_reason" => "substrate_check_unavailable"})

      assert Classifier.classify(ok(substrate)) ==
               {:retry, "identity:substrate_check_unavailable"}
    end

    test "server errors and transport failures" do
      for status <- [500, 502, 503, 504] do
        assert {:retry, "http_" <> _} =
                 Classifier.classify(
                   {:ok, status, %{"success" => false, "error_type" => "RuntimeError"}}
                 )
      end

      assert {:retry, "transport:" <> _} = Classifier.classify({:error, :econnrefused})

      assert {:retry, "transport:" <> _} =
               Classifier.classify({:error, {:failed_connect, [:timeout]}})
    end
  end

  describe "park: everything the body does not settle" do
    test "identity refusals that read the same for an outage and a wrong credential" do
      for reason <- ~w(stable_session_id_rejected resume_failed) do
        body = identity_required(%{"resume_rejected_reason" => reason})
        assert Classifier.classify(ok(body)) == {:park, "identity_required:#{reason}"}
      end
    end

    test "identity refusals that are the caller's" do
      assert Classifier.classify(ok(identity_required(%{}))) ==
               {:park, "identity_required:unspecified"}

      for reason <- ~w(fingerprint_mismatch token_mismatch substrate_anchored_uuid_requires_uds) do
        body = identity_required(%{"resume_rejected_reason" => reason})
        assert Classifier.classify(ok(body)) == {:park, "identity_required:#{reason}"}
      end
    end

    test "an identity refusal with a malformed context" do
      body = Map.put(identity_required(%{}), "surface_context", "not a map")
      assert Classifier.classify(ok(body)) == {:park, "identity_required:unspecified"}
    end

    test "strict refusals that carry success true" do
      body = %{
        "success" => true,
        "status" => "identity_required",
        "refused" => true,
        "rollout_flag" => "STRICT_IDENTITY_REQUIRED",
        "surface_context" => %{"transport_surface" => "process_agent_update"}
      }

      assert {:park, "identity_required:" <> _} = Classifier.classify(ok(body))
    end

    for code <- ~w(AGENT_PAUSED AGENT_ARCHIVED AGENT_DELETED SESSION_ERROR CHECKPOINT_REFUSED
                   CHECKIN_ASSESSOR_CONFIG_ERROR SERVER_MISCONFIGURED AUTHENTICATION_FAILED
                   STRONG_IDENTITY_REQUIRED INVALID_PARAM SOME_FUTURE_CODE) do
      test "#{code}" do
        body = %{"success" => false, "error_code" => unquote(code), "error" => "…"}
        assert Classifier.classify(ok(body)) == {:park, unquote(code)}
      end
    end

    test "AUTHENTICATION_FAILED and STRONG_IDENTITY_REQUIRED P2 wire shapes park under their codes" do
      auth_failed = %{
        "success" => false,
        "error" => "Authentication failed: bad session",
        "error_code" => "AUTHENTICATION_FAILED",
        "error_category" => "auth_error",
        "error_type" => "authentication_error"
      }

      assert Classifier.classify(ok(auth_failed)) == {:park, "AUTHENTICATION_FAILED"}

      strong_identity = %{
        "success" => false,
        "error" => "process_agent_update requires strong identity assurance for this call",
        "error_code" => "STRONG_IDENTITY_REQUIRED",
        "error_category" => "auth_error"
      }

      assert Classifier.classify(ok(strong_identity)) == {:park, "STRONG_IDENTITY_REQUIRED"}
    end

    test "DELIVERY_GRANT_EXPIRED and delivery grant authorization errors always park" do
      expired = %{
        "success" => false,
        "error" => "Check-in delivery grant expired before delivery",
        "error_code" => "DELIVERY_GRANT_EXPIRED",
        "error_category" => "authorization_error",
        "details" => %{"error_type" => "delivery_grant_expired"}
      }

      assert Classifier.classify(ok(expired)) == {:park, "DELIVERY_GRANT_EXPIRED"}

      for code <- ~w(
            INVALID_DELIVERY_GRANT
            DELIVERY_GRANT_IDENTITY_MISMATCH
            DELIVERY_GRANT_SUBSTRATE_EXCLUDED
          ) do
        body = %{
          "success" => false,
          "error_code" => code,
          "error_category" => "authorization_error"
        }

        assert Classifier.classify(ok(body)) == {:park, code}
      end
    end

    test "refusals with no code" do
      loop = %{
        "success" => false,
        "error_type" => "loop_detected",
        "error" => "Self-monitoring loop detected: …"
      }

      assert Classifier.classify(ok(loop)) == {:park, "error_type:loop_detected"}

      validation = %{
        "success" => false,
        "error_type" => "validation_error",
        "error" => "Validation error: …"
      }

      assert Classifier.classify(ok(validation)) == {:park, "error_type:validation_error"}

      uncoded = %{
        "success" => false,
        "error" => "an uncoded refusal from an older server"
      }

      assert Classifier.classify(ok(uncoded)) == {:park, "unrecognised_result"}
    end

    test "success with no receipt is never a delivery" do
      assert Classifier.classify(ok(%{"success" => true})) ==
               {:park, "success_without_checkpoint"}

      unconfirmed = %{"success" => true, "checkpoint" => %{"status" => "unconfirmed"}}
      assert Classifier.classify(ok(unconfirmed)) == {:park, "success_without_checkpoint"}
    end

    test "authorization answers" do
      assert Classifier.classify({:ok, 401, %{"success" => false, "error" => "Unauthorized"}}) ==
               {:park, "http_401:untyped"}

      assert Classifier.classify(
               {:ok, 403, %{"success" => false, "error_type" => "AgentTokenUnbound"}}
             ) ==
               {:park, "http_403:AgentTokenUnbound"}
    end

    test "bodies that are not the expected shape" do
      assert Classifier.classify({:ok, 200, %{"result" => nil, "success" => false}}) ==
               {:park, "unrecognised_200_body"}

      assert Classifier.classify({:ok, 200, %{"result" => "a string", "success" => true}}) ==
               {:park, "unrecognised_200_body"}

      assert Classifier.classify({:ok, 200, "not json"}) == {:park, "unrecognised_200_body"}
      assert Classifier.classify({:ok, 204, nil}) == {:park, "http_204:untyped"}
      assert Classifier.classify(:nonsense) == {:park, "unrecognised_attempt"}
      assert Classifier.classify(ok(%{})) == {:park, "unrecognised_result"}
    end
  end

  test "a detail that is not text does not raise" do
    for value <- [%{"a" => 1}, ["a"], 7] do
      assert Classifier.classify(ok(%{"error_type" => "unexpected_error", "error_code" => value})) ==
               {:retry, "unexpected_error:malformed"}

      assert Classifier.classify(ok(identity_required(%{"resume_rejected_reason" => value}))) ==
               {:park, "identity_required:malformed"}
    end
  end

  test "every detail fits the journal's settlement bound" do
    long = String.duplicate("é", 400)

    verdicts = [
      Classifier.classify({:error, long}),
      Classifier.classify({:ok, 500, %{"error_type" => long}}),
      Classifier.classify(ok(%{"error_type" => long})),
      Classifier.classify(ok(%{"error_code" => long})),
      Classifier.classify(ok(identity_required(%{"resume_rejected_reason" => long})))
    ]

    for {_tag, detail} <- verdicts do
      assert byte_size(detail) <= 256
      assert String.valid?(detail)
    end
  end
end
