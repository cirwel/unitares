defmodule UnitaresLeasePlane.CheckinIntake.Classifier do
  @moduledoc """
  Decides what one delivery attempt of a check-in to the Python server
  meant (`docs/proposals/active/checkin-intake-on-beam-v0.md` §4.4).

  The input is the outcome of `POST /v1/tools/call` with
  `name: "process_agent_update"`. The REST route answers HTTP 200 with an
  outer `success: true` for every handler result, including dependency
  failures and refusals, so neither the status nor that flag says what
  happened. The decision is made on the inner `result`, against an
  allowlist:

    * `{:delivered, checkpoint_id, assessment}`: an accepted checkpoint
      receipt is present. Nothing else counts as delivered. `assessment`
      is `:completed` only when this attempt's own assessment returned;
      a replay, a failed or unconfirmed assessment and an abandoned claim
      are all `:unknown`, because the reply does not say whether the
      original assessment finished.
    * `{:final, code}`: a short list of answers that the same request
      will always get.
    * `{:retry, reason}`: named dependency failures and timeouts. Retried
      with the same key.
    * `{:park, reason}`: everything else, including every refusal whose
      cause the body does not settle. Parking is the default on purpose:
      an answer this module does not recognise must never be recorded as
      delivered or as a final refusal.

  A refusal is not the last word. The forwarder asks for the receipt by
  key before it records one, since a check-in can be accepted and then
  refused on replay.
  """

  @type assessment :: :completed | :unknown
  @type verdict ::
          {:delivered, String.t(), assessment()}
          | {:final, String.t()}
          | {:retry, String.t()}
          | {:park, String.t()}

  @type attempt ::
          {:ok, non_neg_integer(), term()}
          | {:error, term()}

  # Answers the same request will always get.
  @final_codes ~w(CHECKPOINT_KEY_CONFLICT)

  # Delivery grant authorization outcomes that must always park for inspection
  # or late verification, never drop silently and never retry indefinitely.
  @park_codes ~w(
    DELIVERY_GRANT_EXPIRED INVALID_DELIVERY_GRANT
    DELIVERY_GRANT_IDENTITY_MISMATCH DELIVERY_GRANT_SUBSTRATE_EXCLUDED
  )

  # Dependency failures. `TIMEOUT` is the 60 s handler limit or an
  # exception whose text says "timed out"; both are retried with the same
  # key. `CHECKPOINT_UNCONFIRMED` is any failure of the accept step.
  # `LOOP_DETECTED` is a cooldown of seconds to minutes, under the enforce
  # posture only.
  @retry_codes ~w(
    CHECKPOINT_UNCONFIRMED LOCK_TIMEOUT REGISTRY_UNAVAILABLE TIMEOUT
    CONNECTION_ERROR DATABASE_ERROR RESOURCE_LOCKED LOOP_DETECTED UNEXPECTED_ERROR
  )

  # Identity refusals that name a server-side fault as their cause.
  @retry_resolution_failures ~w(pg_lookup_exception unusable_result)
  @retry_resume_reasons ~w(substrate_check_unavailable)

  @retry_statuses [500, 502, 503, 504]
  @final_statuses [400, 413]

  @max_detail_bytes 256

  @doc """
  Classifies one attempt. `{:ok, status, body}` carries the decoded JSON
  body (or whatever was received if it did not decode); `{:error, reason}`
  is a transport failure.
  """
  @spec classify(attempt()) :: verdict()
  def classify({:error, reason}), do: {:retry, detail("transport", inspect(reason))}

  def classify({:ok, 200, %{"result" => result}}) when is_map(result), do: classify_result(result)

  def classify({:ok, 200, _body}), do: {:park, "unrecognised_200_body"}

  def classify({:ok, status, body}) when status in @retry_statuses,
    do: {:retry, detail("http_#{status}", outer_error_type(body))}

  def classify({:ok, status, body}) when status in @final_statuses,
    do: {:final, detail("http_#{status}", outer_error_type(body))}

  def classify({:ok, status, body}) when is_integer(status),
    do: {:park, detail("http_#{status}", outer_error_type(body))}

  def classify(_other), do: {:park, "unrecognised_attempt"}

  # ── The inner result ──────────────────────────────────────────────────

  defp classify_result(
         %{"checkpoint" => %{"status" => "accepted", "checkpoint_id" => id}} = result
       )
       when is_binary(id) and id != "" do
    {:delivered, id, assessment(result)}
  end

  defp classify_result(%{"error_code" => code}) when code in @final_codes, do: {:final, code}
  defp classify_result(%{"error_code" => code}) when code in @park_codes, do: {:park, code}
  defp classify_result(%{"error_code" => code}) when code in @retry_codes, do: {:retry, code}

  defp classify_result(%{"status" => "identity_required"} = result) do
    context = Map.get(result, "surface_context")
    context = if is_map(context), do: context, else: %{}

    cond do
      Map.get(context, "identity_resolution_failure") in @retry_resolution_failures ->
        {:retry, detail("identity", Map.get(context, "identity_resolution_failure"))}

      Map.get(context, "resume_rejected_reason") in @retry_resume_reasons ->
        {:retry, detail("identity", Map.get(context, "resume_rejected_reason"))}

      true ->
        # Includes the refusals whose body reads the same for an outage
        # and for a wrong credential.
        {:park,
         detail("identity_required", Map.get(context, "resume_rejected_reason") || "unspecified")}
    end
  end

  # An exception the handler caught before any receipt existed. With no
  # code, or a code this module does not list, it is still a failure of
  # the attempt and not an answer about the check-in.
  defp classify_result(%{"error_type" => "unexpected_error"} = result),
    do: {:retry, detail("unexpected_error", Map.get(result, "error_code") || "uncoded")}

  defp classify_result(%{"error" => "Error executing tool " <> _}),
    do: {:retry, "tool_execution_error"}

  defp classify_result(%{"error_code" => code}) when is_binary(code), do: {:park, bound(code)}

  defp classify_result(%{"error_type" => type}) when is_binary(type),
    do: {:park, detail("error_type", type)}

  defp classify_result(%{"refused" => true}), do: {:park, "refused"}
  defp classify_result(%{"success" => true}), do: {:park, "success_without_checkpoint"}
  defp classify_result(_result), do: {:park, "unrecognised_result"}

  # Only an attempt that ran the assessment and saw it return counts as
  # completed. A replay says "not_repeated" whatever became of the
  # original.
  defp assessment(%{"checkpoint" => checkpoint} = result) do
    status =
      case Map.get(checkpoint, "assessment") do
        %{"status" => status} -> status
        _missing_or_malformed -> nil
      end

    replay? = Map.get(checkpoint, "idempotent_replay") == true
    failed? = Map.has_key?(result, "error_code") or Map.get(result, "success") == false

    if status == "completed" and not replay? and not failed?, do: :completed, else: :unknown
  end

  defp outer_error_type(%{"error_type" => type}) when is_binary(type), do: type
  defp outer_error_type(_body), do: "untyped"

  # The value comes from a reply body, so it can be any JSON.
  defp detail(prefix, value) when is_binary(value), do: bound(prefix <> ":" <> value)
  defp detail(prefix, _not_text), do: prefix <> ":malformed"

  # Details are stored in the journal, which bounds them.
  defp bound(text) do
    if byte_size(text) <= @max_detail_bytes do
      text
    else
      text |> binary_part(0, @max_detail_bytes) |> String.replace_invalid("")
    end
  end
end
