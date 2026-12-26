defmodule UnitaresLeasePlane.GovernedEffectIntegrationTest do
  @moduledoc """
  Observe-not-acquire path exercised end-to-end through the HTTP router against
  a real lease row (DB-backed, like http_router_test). Confirms a record_only
  shadow reports `would_block` for a held surface and `ok` for a free one —
  without ever acquiring (the surface stays held by its real holder).
  """
  use ExUnit.Case, async: false

  import Plug.Test
  import Plug.Conn
  import LeaseTestHelpers

  alias UnitaresLeasePlane.HTTPRouter

  @opts HTTPRouter.init([])
  @bearer "test-bearer-token-do-not-use-in-prod"

  setup do
    Application.put_env(:lease_plane, :bearer_token, @bearer)

    Application.put_env(:lease_plane, :identity_verifier, fn holder, proof ->
      if proof == "proof:" <> holder, do: :ok, else: {:error, :invalid}
    end)

    surface = unique_surface_id("effect")

    on_exit(fn ->
      cleanup_surface(surface)
      # record_only proposals now durably persist to audit.events (contract §8);
      # remove this test's rows, keyed off the per-test surface (see itest_key/1).
      cleanup_governed_effect_prefix(itest_key_prefix(surface))
    end)

    {:ok, surface: surface}
  end

  defp post_json(path, body) do
    conn =
      :post
      |> conn(path, Jason.encode!(body))
      |> put_req_header("content-type", "application/json")
      |> put_req_header("authorization", "Bearer #{@bearer}")

    holder = Map.get(body, :holder_agent_uuid)

    conn =
      if holder,
        do: put_req_header(conn, "x-unitares-identity-proof", "proof:" <> holder),
        else: conn

    HTTPRouter.call(conn, @opts)
  end

  defp parsed(conn), do: Jason.decode!(conn.resp_body)

  defp effect_body(surface, overrides \\ %{}) do
    Map.merge(
      %{
        idempotency_key: "#{itest_key_prefix(surface)}#{System.unique_integer([:positive])}",
        custody_mode: "record_only",
        effect_type: "file_write",
        surface: "repo://unitares/doc_update",
        required_leases: [%{surface: surface}]
      },
      overrides
    )
  end

  # Per-test idempotency_key prefix derived from the (unique) lease surface, so
  # setup's on_exit can prefix-delete every key this test minted from audit.events.
  defp itest_key_prefix(surface) do
    hash = :crypto.hash(:md5, surface) |> Base.encode16(case: :lower)
    "ge-itest-#{hash}-"
  end

  test "free surface → would_acquire ok", ctx do
    resp = post_json("/v1/effects", effect_body(ctx.surface))
    assert resp.status == 202
    body = parsed(resp)
    assert body["custody_mode"] == "record_only"
    assert body["status"] == "recorded"
    assert [obs] = body["observations"]
    assert obs["would_acquire"] == "ok"
    assert obs["surface"] == ctx.surface

    # contract §8: the proposal is durably recorded to audit.events end-to-end.
    %{rows: [[effect_lane]]} =
      Postgrex.query!(
        UnitaresLeasePlane.DB,
        "SELECT payload->>'effect_lane' FROM audit.events " <>
          "WHERE event_type = 'governed_effect.record_only' AND payload->>'effect_id' = $1",
        [body["effect_id"]]
      )

    assert effect_lane == "governed_effect"
  end

  test "held surface → would_block names the holder, without acquiring", ctx do
    acq =
      post_json(
        "/v1/lease/acquire",
        Map.put(local_beam_params(ctx.surface), :holder_kind, "local_beam")
      )

    assert acq.status == 200
    holder = parsed(acq)["lease"]["holder_agent_uuid"]

    resp = post_json("/v1/effects", effect_body(ctx.surface))
    assert resp.status == 202
    [obs] = parsed(resp)["observations"]
    assert obs["would_acquire"] == "would_block"
    assert obs["held_by_uuid"] == holder

    # observe-not-acquire: a second observation still reports the SAME holder —
    # the shadow neither stole, replaced, nor released the original lease.
    resp2 = post_json("/v1/effects", effect_body(ctx.surface))
    [obs2] = parsed(resp2)["observations"]
    assert obs2["would_acquire"] == "would_block"
    assert obs2["held_by_uuid"] == holder
  end

  test "execute mode → 501 not_implemented", ctx do
    resp = post_json("/v1/effects", effect_body(ctx.surface, %{custody_mode: "execute"}))
    assert resp.status == 501
    assert parsed(resp)["error"] == "not_implemented"
  end

  test "an execute file_write outside the allowed roots is a 422 that names the setting", ctx do
    previous = %{
      execute: Application.get_env(:lease_plane, :execute_file_write_enabled),
      roots: Application.get_env(:lease_plane, :file_write_allowed_roots)
    }

    Application.put_env(:lease_plane, :execute_file_write_enabled, true)
    Application.put_env(:lease_plane, :file_write_allowed_roots, [])

    on_exit(fn ->
      for {key, value} <- [
            execute_file_write_enabled: previous.execute,
            file_write_allowed_roots: previous.roots
          ] do
        if is_nil(value),
          do: Application.delete_env(:lease_plane, key),
          else: Application.put_env(:lease_plane, key, value)
      end
    end)

    path =
      Path.join(System.tmp_dir!(), "unitares-itest-roots-#{System.unique_integer([:positive])}")

    {:ok, surface} = UnitaresLeasePlane.Canonicalize.canonicalize("file://" <> path)

    resp =
      post_json(
        "/v1/effects",
        effect_body(ctx.surface, %{
          custody_mode: "execute",
          surface: surface,
          required_leases: [%{surface: surface, ttl_s: 300}],
          payload: %{path: path, content: "x"},
          proposer: %{agent_uuid: "00000000-0000-0000-0000-0000000000ab"}
        })
      )

    assert resp.status == 422
    assert parsed(resp)["error"] == "path_outside_allowed_roots"
    assert parsed(resp)["reason"] =~ "UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS"
    refute File.exists?(path)
  end

  test "promotion with an unknown shadow fails 422 before execute dispatch", ctx do
    previous = Application.get_env(:lease_plane, :governed_effect_promotion_enabled)
    Application.put_env(:lease_plane, :governed_effect_promotion_enabled, true)

    on_exit(fn ->
      if is_nil(previous) do
        Application.delete_env(:lease_plane, :governed_effect_promotion_enabled)
      else
        Application.put_env(:lease_plane, :governed_effect_promotion_enabled, previous)
      end
    end)

    resp =
      post_json(
        "/v1/effects",
        effect_body(ctx.surface, %{
          custody_mode: "execute",
          surface: "file:///tmp/promotion-missing",
          payload: %{path: "/tmp/promotion-missing", content: "x"},
          promotion: %{
            record_only_effect_id: "00000000-0000-0000-0000-000000000000",
            decision_standard_ref: "decision:loop-0",
            approval_ref: "review:loop-0:approved",
            evidence_refs: ["evidence:loop-0"]
          }
        })
      )

    assert resp.status == 422
    assert parsed(resp)["error"] == "promotion_predecessor_not_found"
  end

  test "malformed envelope → 422 schema_invalid", ctx do
    resp = post_json("/v1/effects", effect_body(ctx.surface) |> Map.delete(:idempotency_key))
    assert resp.status == 422
    assert parsed(resp)["error"] == "schema_invalid"
  end
end
