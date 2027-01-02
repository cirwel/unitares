defmodule UnitaresLeasePlane.CheckinIntake.PythonClient do
  @moduledoc """
  The two calls the check-in intake makes to the Python server
  (`docs/proposals/active/checkin-intake-on-beam-v0.md` §4.4).

  Both are `POST /v1/tools/call` with `name: "process_agent_update"`:

    * `deliver/2` sends a stored check-in with its effective key. It
      returns what `Classifier.classify/1` takes and decides nothing
      itself.
    * `lookup/2` sends the same arguments with `receipt_only: true`, which
      asks whether a checkpoint already exists for that identity, key and
      content, and accepts nothing.

  ## A lookup is only believed when the server says it was one

  A server that does not know `receipt_only` would treat the lookup as a
  check-in. Its reply would then be about a new attempt, not about what
  was stored before. Every answer is therefore read only when the reply
  carries `receipt_only: true`. Without it the lookup is an error, which
  the forwarder treats as "nothing is known".

  ## A lookup is only sent to a server that declares it

  Such a server would also run the request as a check-in, which could
  accept one. Before a lookup the client reads the server's tool
  listing (`GET /v1/tools?mode=full`) and sends nothing unless
  `process_agent_update` declares `receipt_only` there. It reads the
  listing again before every lookup, so a server that is rolled back is
  not sent one.

  ## Transport

  Requests go through `:httpc` under their own profile with
  `connection: close`, so that a check-in that takes a minute cannot hold
  a connection another request is queued behind, here or in the lease
  plane's other clients. The request limit is above the Python handler's
  own 60 s limit, so that its answer about a slow check-in is heard.

  Arguments and reply bodies are never logged.
  """

  @profile :unitares_checkin_intake
  alias UnitaresLeasePlane.CheckinIntake.Classifier

  @tool "process_agent_update"
  @default_timeout_ms 75_000
  @default_connect_timeout_ms 2_000
  @capability_key :checkin_intake_receipt_lookup
  @capability_recheck_ms 60_000

  @type item :: %{
          required(:key) => String.t(),
          required(:payload) => term(),
          optional(any()) => any()
        }

  @doc "The `:httpc` profile these requests use. The supervisor starts it."
  def profile, do: @profile

  @doc """
  Starts the `:httpc` profile if it is not running. Safe to call again.
  """
  @spec ensure_profile() :: :ok | {:error, term()}
  def ensure_profile do
    case :inets.start(:httpc, profile: @profile) do
      {:ok, _pid} -> :ok
      {:error, {:already_started, _pid}} -> :ok
      {:error, reason} -> {:error, reason}
    end
  end

  @doc """
  Delivers one stored check-in. Returns `{:ok, status, body}` with the
  decoded JSON body, or the raw body if it did not decode, and
  `{:error, reason}` when no reply was received.

  Options: `:url`, `:token`, `:timeout_ms`, `:connect_timeout_ms`. The
  first two default to the lease plane's governance settings.
  """
  @spec deliver(item(), keyword()) :: {:ok, non_neg_integer(), term()} | {:error, term()}
  def deliver(item, opts \\ []) do
    with {:ok, arguments} <- arguments(item) do
      post(Map.delete(arguments, "receipt_only"), opts, intake_headers(item, opts))
    end
  end

  @doc """
  Asks whether a checkpoint exists for the item's identity, key and
  content. Returns `{:found, checkpoint_id, :completed | :unknown}`,
  `:not_found`, `:conflict`, or `{:error, reason}` when nothing is known.
  """
  @spec lookup(item(), keyword()) ::
          {:found, String.t(), :completed | :unknown} | :not_found | :conflict | {:error, term()}
  def lookup(item, opts \\ []) do
    with {:ok, arguments} <- arguments(item),
         :ok <- ensure_receipt_lookup(opts) do
      arguments
      |> Map.put("receipt_only", true)
      |> post(opts, intake_headers(item, opts))
      |> read_lookup()
    end
  end

  @doc """
  What is known about the server's receipt lookup, for the health report:
  `"supported"` or `"not_supported"`, as of the last lookup, or
  `"not_checked"`.
  """
  def receipt_lookup_state do
    case Application.get_env(:lease_plane, @capability_key) do
      {_base, :supported, _at} -> "supported"
      {_base, :unsupported, _at} -> "not_supported"
      _ -> "not_checked"
    end
  end

  # A server that does not declare `receipt_only` passes the parameter
  # through and runs the request as a check-in. So the server's own tool
  # listing is read before every lookup, and the lookup is sent only when
  # the listing declares the parameter. A yes is never remembered: the
  # server may be rolled back while this node keeps running. Lookups are
  # rare (one after a refusal), so the extra read costs little. A no is
  # remembered for 60 s.
  #
  # What is left is a server replaced between the listing and the request
  # that follows it at once, on the same address.
  defp ensure_receipt_lookup(opts) do
    with {:ok, base} <- base_url(opts) do
      now = System.monotonic_time(:millisecond)

      case Application.get_env(:lease_plane, @capability_key) do
        {^base, :unsupported, at} when now - at < @capability_recheck_ms ->
          {:error, :lookup_unsupported}

        _ ->
          case declares_receipt_only(base, opts) do
            {:ok, true} ->
              Application.put_env(:lease_plane, @capability_key, {base, :supported, now})
              :ok

            {:ok, false} ->
              Application.put_env(:lease_plane, @capability_key, {base, :unsupported, now})
              {:error, :lookup_unsupported}

            {:error, reason} ->
              {:error, {:lookup_capability_unknown, reason}}
          end
      end
    end
  end

  defp declares_receipt_only(base, opts) do
    request = {String.to_charlist(base <> "/v1/tools?mode=full"), headers(opts)}

    http_opts = [
      timeout: min(Keyword.get(opts, :timeout_ms, @default_timeout_ms), 15_000),
      connect_timeout: Keyword.get(opts, :connect_timeout_ms, @default_connect_timeout_ms),
      autoredirect: false
    ]

    case request(:get, request, http_opts) do
      {:ok, {{_version, 200, _reason}, _headers, response}} ->
        case Jason.decode(response) do
          {:ok, %{"tools" => tools}} when is_list(tools) -> {:ok, Enum.any?(tools, &declares?/1)}
          _ -> {:error, :tool_listing_unreadable}
        end

      {:ok, {{_version, status, _reason}, _headers, _response}} ->
        {:error, {:tool_listing_status, status}}

      {:error, reason} ->
        {:error, transport_reason(reason)}
    end
  end

  defp declares?(%{
         "function" => %{
           "name" => @tool,
           "parameters" => %{"properties" => %{"receipt_only" => _}}
         }
       }),
       do: true

  defp declares?(_tool), do: false

  @doc false
  # Public for its tests: the reading of a lookup reply, apart from the
  # transport.
  def read_lookup({:ok, 200, %{"result" => %{"receipt_only" => true} = result}}) do
    case result do
      %{"success" => true, "checkpoint" => %{"status" => "accepted", "checkpoint_id" => id}}
      when is_binary(id) and id != "" ->
        {:found, id, assessment(result["checkpoint"])}

      %{"success" => false, "error_code" => "CHECKPOINT_NOT_FOUND"} ->
        :not_found

      %{"success" => false, "error_code" => "CHECKPOINT_KEY_CONFLICT"} ->
        :conflict

      %{"error_code" => code} when is_binary(code) ->
        {:error, {:lookup_refused, bound(code)}}

      _other ->
        {:error, :lookup_unrecognised}
    end
  end

  def read_lookup({:ok, 200, %{"result" => result}}) when is_map(result) do
    # Either the server does not know `receipt_only`, or the request was
    # refused before the lookup ran. Neither says anything about the
    # checkpoint. A refusal is named as the delivery's own would be, so
    # that the forwarder can tell the same refusal from a passing fault.
    case Classifier.classify({:ok, 200, %{"success" => true, "result" => result}}) do
      {:park, reason} -> {:error, {:lookup_refused_first, reason}}
      _other -> {:error, {:lookup_not_answered, reply_code(result)}}
    end
  end

  def read_lookup({:ok, status, _body}) when is_integer(status),
    do: {:error, {:lookup_http_status, status}}

  def read_lookup({:error, reason}), do: {:error, reason}
  def read_lookup(_other), do: {:error, :lookup_unrecognised}

  # ── Internals ─────────────────────────────────────────────────────────

  # The effective key is fixed when the item is stored. Every attempt and
  # every lookup carries it, whatever the stored arguments say. An optional
  # opaque `delivery_grant` stored alongside arguments is forwarded untouched
  # (Criterion 8: BEAM never parses or verifies delivery grants).
  defp arguments(%{key: key, payload: %{"arguments" => arguments} = payload})
       when is_binary(key) and is_map(arguments) do
    base = Map.put(arguments, "idempotency_key", key)

    with_grant =
      case Map.get(payload, "delivery_grant") do
        grant when is_binary(grant) and grant != "" -> Map.put(base, "delivery_grant", grant)
        _ -> base
      end

    {:ok, with_grant}
  end

  defp arguments(_item), do: {:error, :malformed_item}

  # Only a lookup whose assessment is recorded as returned counts as
  # completed, as in `Classifier`.
  defp assessment(%{"assessment" => %{"status" => "completed"}}), do: :completed
  defp assessment(_checkpoint), do: :unknown

  defp reply_code(%{"error_code" => code}) when is_binary(code), do: bound(code)
  defp reply_code(%{"status" => status}) when is_binary(status), do: bound(status)
  defp reply_code(_result), do: "uncoded"

  defp bound(text) when byte_size(text) <= 64, do: text
  defp bound(text), do: text |> binary_part(0, 64) |> String.replace_invalid("")

  defp post(arguments, opts, extra_headers) do
    with {:ok, base} <- base_url(opts),
         {:ok, body} <- Jason.encode(%{"name" => @tool, "arguments" => arguments}) do
      request = {
        String.to_charlist(base <> "/v1/tools/call"),
        headers(opts) ++ extra_headers,
        ~c"application/json",
        body
      }

      http_opts = [
        timeout: Keyword.get(opts, :timeout_ms, @default_timeout_ms),
        connect_timeout: Keyword.get(opts, :connect_timeout_ms, @default_connect_timeout_ms),
        autoredirect: false
      ]

      case request(:post, request, http_opts) do
        {:ok, {{_version, status, _reason}, _headers, response}} ->
          {:ok, status, decode(response)}

        {:error, reason} ->
          {:error, transport_reason(reason)}
      end
    else
      {:error, %Jason.EncodeError{}} -> {:error, :arguments_not_json}
      {:error, %Protocol.UndefinedError{}} -> {:error, :arguments_not_json}
      {:error, reason} -> {:error, reason}
    end
  end

  # `:httpc` runs a request in a process of its own, which goes on when the
  # caller is killed. An attempt that is stopped must not leave its request
  # open beside the one that replaces it, so a guard makes the request on
  # the caller's behalf and cancels it when the caller goes away.
  defp request(method, request, http_opts) do
    caller = self()
    tag = make_ref()
    {guard, monitor} = spawn_monitor(fn -> guard(caller, tag, method, request, http_opts) end)

    result =
      receive do
        {^tag, {:ok, id}} -> await_reply(id, http_opts)
        {^tag, {:error, reason}} -> {:error, reason}
        {:DOWN, ^monitor, :process, ^guard, _reason} -> {:error, :http_client_down}
      end

    send(guard, {tag, :done})
    Process.demonitor(monitor, [:flush])
    result
  end

  defp guard(caller, tag, method, request, http_opts) do
    monitor = Process.monitor(caller)
    result = start_request(method, request, http_opts, caller)
    send(caller, {tag, result})

    with {:ok, id} <- result do
      receive do
        {^tag, :done} -> :ok
        {:DOWN, ^monitor, :process, ^caller, _reason} -> :ok
      end

      # Does nothing to a request that has been answered.
      :httpc.cancel_request(id, @profile)
    end
  catch
    _kind, _reason -> :ok
  end

  # If the profile's process is gone, `:httpc.request/5` exits, and the
  # exit reason holds the whole request: the bearer and the arguments.
  # The exit is caught here so that neither reaches a log or a caller.
  defp start_request(method, request, http_opts, receiver) do
    options = [body_format: :binary, sync: false, receiver: receiver]
    :httpc.request(method, request, http_opts, options, @profile)
  catch
    :exit, _reason -> {:error, :http_client_down}
  end

  # `:httpc` keeps the time itself and reports a timeout. The limit here is
  # for a client that goes away without a word.
  defp await_reply(id, http_opts) do
    receive do
      {:http, {^id, {:error, reason}}} -> {:error, reason}
      {:http, {^id, {_status_line, _headers, _body} = reply}} -> {:ok, reply}
    after
      http_opts[:timeout] + http_opts[:connect_timeout] + 1_000 -> {:error, :http_client_down}
    end
  end

  defp decode(response) do
    case Jason.decode(response) do
      {:ok, decoded} -> decoded
      {:error, _reason} -> response
    end
  end

  # `:httpc` errors can carry the request, and so the arguments. Only the
  # kind of failure is kept.
  defp transport_reason(reason) when is_atom(reason), do: reason
  defp transport_reason({:failed_connect, _details}), do: :failed_connect
  defp transport_reason({kind, _details}) when is_atom(kind), do: kind
  defp transport_reason(_reason), do: :transport_error

  defp base_url(opts) do
    case Keyword.get(opts, :url) || Application.get_env(:lease_plane, :governance_url) do
      url when is_binary(url) and byte_size(url) > 0 -> {:ok, String.trim_trailing(url, "/")}
      _ -> {:error, :governance_url_unset}
    end
  end

  defp headers(opts) do
    token = Keyword.get(opts, :token) || Application.get_env(:lease_plane, :governance_api_token)

    auth =
      if is_binary(token) and token != "",
        do: [{~c"authorization", String.to_charlist("Bearer " <> token)}],
        else: []

    [{~c"connection", ~c"close"} | auth]
  end

  defp has_delivery_grant?(%{payload: %{"delivery_grant" => grant}})
       when is_binary(grant) and grant != "",
       do: true

  defp has_delivery_grant?(_item), do: false

  # Only Stage 2 items carrying a Python-signed `delivery_grant` send internal
  # intake delivery headers; Stage 0 items without a grant keep the original
  # plain `/v1/tools/call` contract so Stage 0 rigs and flag-off servers never
  # fail with 403 DELIVERY_GRANT_FORBIDDEN.
  defp intake_headers(item, opts) do
    intake_token =
      Keyword.get(opts, :intake_token) || Application.get_env(:lease_plane, :bearer_token)

    if has_delivery_grant?(item) and is_binary(intake_token) and intake_token != "" do
      base = [
        {~c"x-unitares-checkin-intake", ~c"1"},
        {~c"x-unitares-intake-bearer", String.to_charlist(intake_token)}
      ]

      case Map.get(item, :received_at) do
        %DateTime{} = dt ->
          base ++ [{~c"x-unitares-checkin-received-at", String.to_charlist(DateTime.to_iso8601(dt))}]

        _ ->
          base
      end
    else
      []
    end
  end
end
