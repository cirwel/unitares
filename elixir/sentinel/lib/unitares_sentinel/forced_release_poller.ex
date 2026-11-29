defmodule UnitaresSentinel.ForcedReleasePoller do
  @moduledoc """
  Surface 1 cycle worker plus Surface 2 forced-release findings emission and
  Surface 3 Phase A lease advisory.

  Reads the cursor from `CycleState`, queries `lease_plane.lease_plane_events`
  for all three forced-release alarm classes, builds alarms via
  `ForcedReleasePoller.Logic.build_all_alarms/4`, emits each alarm to
  `/api/findings`, then persists the candidate cursor via `CycleState.save/2`.

  Cursor persistence happens after the emit loop in the GenServer path.
  This restores the Python ordering at `agents/sentinel/agent.py:681-699`
  and closes the Surface-1-only pre-emit-persist gap called out by v0.1.3
  §B4. The public `tick/1` API remains an alarm builder/poller for tests and
  explicit callers; the GenServer is the runtime writer that emits and then
  persists.

  First runtime boot is bounded: if both the in-memory cursor and file cursor
  are absent, the GenServer polls from `:first_boot_lookback_seconds` ago
  instead of scanning the full historical `lease_plane_events` table. Explicit
  `tick(prior_cursor: nil)` calls keep their manual "fetch all" semantics.

  Runtime GenServer ticks are wrapped in the advisory lease scope
  `resident:/sentinel_cycle`, matching Python `SentinelAgent.run_cycle/1`.
  Advisory outcomes never gate polling, findings emission, or cursor advance.

  The runtime tick body runs inside a `Task` with a 45s budget by default
  (25s DB poll + up to 15s of bounded finding deliveries + 5s headroom).
  This is the BEAM-side replacement for Python's anyio/asyncio escape hatch:
  no anyio loop exists here, but the cycle still gets a hard runtime bound.

  ## Phase-B promotion scope

  Python feeds `conflict_batch` alarms into `_emit_phase_b_transitions/2`.
  Wave 1 BEAM does not port that evaluator; conflict_batch findings emit,
  but phase-B promotion remains Python/Wave-2 scope.

  ## Tick API

  `tick/1` is the unit of work — call it from the GenServer's tick loop
  OR from tests with explicit options. The GenServer itself is a thin
  scheduler; the testable behavior lives in `tick/1`.

  ## Cursor topology (binding for follow-up PRs)

  This module is **the sole writer** of `forced_release_alarm.last_event_ts`
  during the ad_hoc-only scope. The follow-up PRs that add the
  `lease.deprecation_swept` (deprecation-batch) and `conflict_held_by_other`
  (conflict-batch) query classes **MUST NOT** ship as sibling GenServers
  that independently write the same cursor key.

  The Python reference at `agents/sentinel/forced_release_alarm.py:87`
  (`_poll_inner`) advances **one cursor** across all three classes in a
  single pass — the cursor is `max(ts)` across every row seen. Three
  independent pollers writing one cursor file would mean: poller A
  advances past T, then poller B's next query filters `ts > T`,
  silently skipping any rows older than T that B hadn't yet read.

  Pick one topology before the next PR ships:
    1. **Combined poller** — one GenServer with three SQL passes per
       tick (matches Python parity, simplest).
    2. **Per-class cursor keys** — `forced_release_alarm.last_event_ts`
       becomes `forced_release_alarm.last_event_ts.ad_hoc` etc. Requires
       a Python-compat read shim (Python's `agent.py:663` reads the
       single key — would need to migrate or read the union of keys).
    3. **Coordinator + workers** — fan-out to three workers, fan-in
       on a single cursor advance. Most code; cleanest topology.

  Architect review for #376 made this binding. Whichever path the
  next PR picks, it must be explicit in the RFC before any code lands.
  """

  use GenServer

  require Logger

  # Undelivered alarms carried to the next tick (see run_runtime_tick/1).
  @max_pending_alarms 200
  # At the 3s findings timeout, 5 stalled POSTs cost 15s of the 45s tick.
  @max_deliveries_per_tick 5
  @max_consecutive_failures_before_alarm 3
  @default_http_timeout_ms 8_000
  # Aligned with poller_tick_timeout_ms (45s): Postgrex.transaction/3 enforces
  # timeout: as a single shared DBConnection checkout deadline covering all
  # three queries combined (25s total), leaving 15s for max finding deliveries
  # (5 * 3s) + 5s headroom while avoiding Postgrex's 15s default timeout.
  # Inner Postgrex.query/4 calls pass the same timeout so socket recv does not
  # default back to 15s inside the 25s transaction deadline.
  @db_query_timeout_ms 25_000

  alias UnitaresSentinel.{
    BearerClient,
    CycleState,
    Findings,
    ForcedReleasePoller.Logic,
    LeaseAdvisory,
    LeaseReclaim,
    LeaseStarvation
  }

  @type opts :: [
          prior_cursor: DateTime.t() | nil,
          db: GenServer.server(),
          transport: :db | :http,
          http_get: fun(),
          http_opts: keyword(),
          persist: boolean(),
          state_path: Path.t() | nil,
          emit_findings: boolean(),
          findings_opts: keyword(),
          lease_advisory: boolean(),
          lease_opts: keyword(),
          lease_blocked_alert_after_seconds: pos_integer(),
          lease_blocked_state_path: Path.t() | false | nil,
          max_consecutive_failures: pos_integer(),
          tick_timeout_ms: pos_integer(),
          first_boot_lookback_seconds: non_neg_integer()
        ]

  # ---- Public tick API --------------------------------------------------

  @doc """
  Run one poll cycle.

  Options:
    * `:prior_cursor` — cursor to filter against (`nil` = no filter, fetch all)
    * `:db` — Postgrex registered name (default: `UnitaresSentinel.DB`)
    * `:persist` — when true, write the new cursor via `CycleState.save/2`
       (default: false; the GenServer flips this to true at runtime, tests
       opt in selectively)
    * `:state_path` — explicit shadow path to persist into; only used when
       `:persist` is true and overrides the default config-resolved path

  Returns `{alarms, new_cursor}` where `new_cursor` is `DateTime.t() | nil`.
  """
  @spec tick(opts()) :: {[Logic.alarm()], DateTime.t() | nil}
  def tick(opts \\ []) do
    case poll_cycle(opts) do
      {:ok, alarms, new_cursor} ->
        {alarms, new_cursor}

      {:error, _reason} ->
        {[], Keyword.get(opts, :prior_cursor)}
    end
  end

  @doc false
  def poll_cycle(opts \\ []) do
    prior_cursor = Keyword.get(opts, :prior_cursor)
    persist? = Keyword.get(opts, :persist, false)
    transport = select_transport(opts)

    fetch_result =
      case transport do
        :http ->
          query_all_rows_http(prior_cursor, opts)

        :db ->
          query_all_rows_in_transaction(
            Keyword.get(opts, :db) || UnitaresSentinel.DB,
            prior_cursor
          )
      end

    case fetch_result do
      {:ok, %{ad_hoc: ad_hoc, deprecation: dep, conflict: conf}} ->
        {alarms, new_cursor} =
          Logic.build_all_alarms(ad_hoc, dep, conf, prior_cursor)

        # Persist only on actual advance (not every nil-cursor tick), to avoid
        # needless file writes that would also bump the file's mtime and
        # confuse `mix sentinel.cursor_diff` operators tracking activity.
        # Use DateTime.compare/2 (not `!=`) because two DateTime structs with
        # the same instant but different `:microsecond` precision tuples
        # would compare unequal by struct identity. Architect #3 in PR #378
        # review.
        if persist? and new_cursor != nil and not same_cursor?(new_cursor, prior_cursor) do
          persist_cursor(new_cursor, opts)
        end

        {:ok, alarms, new_cursor}

      {:error, reason} ->
        # v0.1.3 §B6 all-or-nothing cursor advance — covers the `{:error, _}`
        # return class (real DB/HTTP errors: connection drop mid-transaction,
        # HTTP 5xx/401, malformed payload, query-level error).
        # The cursor MUST NOT advance and the persist MUST NOT happen.
        # Returning `{[], prior_cursor}` from `tick/1` preserves both invariants.
        Logger.warning(
          "ForcedReleasePoller.tick: #{transport} poll failed — #{inspect(reason)} — cursor unchanged"
        )

        {:error, reason}
    end
  end

  @doc false
  def select_transport(opts \\ []) do
    cond do
      Keyword.has_key?(opts, :http_get) or Keyword.get(opts, :transport) == :http ->
        :http

      Keyword.get(opts, :db) != nil or Keyword.get(opts, :transport) == :db ->
        :db

      Application.get_env(:unitares_sentinel, :query_transport) in [:http, "http"] ->
        :http

      Application.get_env(:unitares_sentinel, :query_transport) in [:db, "db"] ->
        :db

      Application.get_env(:unitares_sentinel, :start_postgrex, true) == false and
          Process.whereis(UnitaresSentinel.DB) == nil ->
        :http

      true ->
        :db
    end
  end

  # Both call sites guard `new_cursor != nil` first, so only the prior cursor
  # can be nil here.
  defp same_cursor?(_, nil), do: false

  defp same_cursor?(%DateTime{} = a, %DateTime{} = b),
    do: DateTime.compare(a, b) == :eq

  # v0.1.3 §B5 single-Postgrex-connection-per-tick binding. The transaction
  # wrapper checks out one connection from the pool and runs all queries
  # against it. With one query (this PR), the snapshot consistency is
  # trivial; it matters when the next PR adds the deprecation_batch and
  # conflict_batch queries — they MUST share one snapshot to avoid the
  # multi-connection lost-event class (architect #2 in the v0.1.3 council).
  #
  # File I/O (CycleState.save) MUST happen OUTSIDE this function so the
  # connection is returned to the pool before the file write. Holding a
  # DB connection across file I/O is the BEAM-side analogue of the
  # anyio-asyncio coupling pattern documented in CLAUDE.md.
  #
  # v0.1.3 §B5 single-Postgrex-connection-per-tick: all three queries
  # share one snapshot. If ANY query returns {:error, _}, Postgrex.rollback
  # is called → outer transaction returns {:error, _} → §B6 all-or-nothing
  # cursor advance kicks in (no partial advance possible).
  defp query_all_rows_in_transaction(db, prior_cursor) do
    Postgrex.transaction(
      db,
      fn conn ->
        with {:ok, ad_hoc} <- query_forced_rows(conn, prior_cursor),
             {:ok, dep} <- query_deprecation_batch_rows(conn, prior_cursor),
             {:ok, conf} <- query_conflict_batch_rows(conn, prior_cursor) do
          %{ad_hoc: ad_hoc, deprecation: dep, conflict: conf}
        else
          {:error, e} -> Postgrex.rollback(conn, e)
        end
      end,
      timeout: @db_query_timeout_ms
    )
  end

  defp query_forced_rows(conn, prior_cursor) do
    sql = """
    SELECT event_id::text AS event_id,
           ts,
           lease_id::text AS lease_id,
           surface_id,
           surface_kind
    FROM lease_plane.lease_plane_events
    WHERE event_type = 'forced'
      AND ($1::timestamptz IS NULL OR ts > $1)
    ORDER BY ts
    """

    case Postgrex.query(conn, sql, [prior_cursor], timeout: @db_query_timeout_ms) do
      {:ok, %{rows: rows, columns: cols}} -> {:ok, Enum.map(rows, &row_to_map(cols, &1))}
      {:error, _} = err -> err
    end
  end

  # v0.1.3 §B2 asymmetry: filter on `ds.sweep_completed_at`, NOT `e.ts`.
  # Cursor still advances on max(e.last_ts) via Logic.build_deprecation_batch_alarms.
  # Mirrors agents/sentinel/forced_release_alarm.py:113-134.
  defp query_deprecation_batch_rows(conn, prior_cursor) do
    sql = """
    SELECT
      ds.deprecation_id::text AS deprecation_id,
      ds.surface_kind,
      ds.sweep_completed_at,
      count(e.event_id) AS event_count,
      min(e.ts) AS first_ts,
      max(e.ts) AS last_ts
    FROM lease_plane.lease_plane_events e
    JOIN lease_plane.deprecated_schemes ds
      ON ds.deprecation_id::text = e.payload->>'deprecation_id'
    WHERE e.event_type = 'lease.deprecation_swept'
      AND ds.sweep_completed_at IS NOT NULL
      AND ($1::timestamptz IS NULL OR ds.sweep_completed_at > $1)
    GROUP BY ds.deprecation_id, ds.surface_kind, ds.sweep_completed_at
    """

    case Postgrex.query(conn, sql, [prior_cursor], timeout: @db_query_timeout_ms) do
      {:ok, %{rows: rows, columns: cols}} ->
        {:ok, Enum.map(rows, &row_to_map(cols, &1)) |> Enum.map(&coerce_event_count/1)}

      {:error, _} = err ->
        err
    end
  end

  # GROUP BY surface_id within this poll cycle. Mirrors
  # agents/sentinel/forced_release_alarm.py:148-167.
  defp query_conflict_batch_rows(conn, prior_cursor) do
    sql = """
    SELECT
      surface_id,
      surface_kind,
      count(event_id) AS event_count,
      min(ts) AS first_ts,
      max(ts) AS last_ts
    FROM lease_plane.lease_plane_events
    WHERE event_type = 'conflict_held_by_other'
      AND ($1::timestamptz IS NULL OR ts > $1)
    GROUP BY surface_id, surface_kind
    """

    case Postgrex.query(conn, sql, [prior_cursor], timeout: @db_query_timeout_ms) do
      {:ok, %{rows: rows, columns: cols}} ->
        {:ok, Enum.map(rows, &row_to_map(cols, &1)) |> Enum.map(&coerce_event_count/1)}

      {:error, _} = err ->
        err
    end
  end

  # Postgrex returns count() as Decimal — coerce to integer for shape parity
  # with Python's asyncpg int return.
  defp coerce_event_count(%{event_count: %Decimal{} = d} = row) do
    %{row | event_count: Decimal.to_integer(d)}
  end

  defp coerce_event_count(row), do: row

  defp row_to_map(columns, row) do
    columns
    |> Enum.zip(row)
    |> Enum.into(%{}, fn {col, val} -> {String.to_atom(col), val} end)
  end

  defp query_all_rows_http(prior_cursor, opts) do
    http_opts = merge_http_opts(opts)
    base_url = BearerClient.governance_base_url(http_opts)

    url =
      case prior_cursor do
        nil ->
          base_url <> "/v1/lease-plane/alarm-events"

        %DateTime{} = dt ->
          base_url <>
            "/v1/lease-plane/alarm-events?" <>
            URI.encode_query(%{"since" => DateTime.to_iso8601(dt)})
      end

    case BearerClient.get(url, Keyword.put_new(http_opts, :timeout_ms, @default_http_timeout_ms)) do
      {:ok, 200, body} ->
        decode_http_alarm_events(body)

      {:ok, status, body} ->
        {:error, {:http_status, status, body}}

      {:error, _} = err ->
        err
    end
  end

  defp decode_http_alarm_events(body) when is_binary(body) do
    case Jason.decode(body) do
      {:ok,
       %{
         "success" => true,
         "ad_hoc" => ad_hoc_raw,
         "deprecation_batches" => dep_raw,
         "conflict_batches" => conf_raw
       }}
      when is_list(ad_hoc_raw) and is_list(dep_raw) and is_list(conf_raw) ->
        with {:ok, ad_hoc} <- parse_rows(ad_hoc_raw, :ad_hoc, &parse_ad_hoc_row/1),
             {:ok, dep} <- parse_rows(dep_raw, :deprecation_batch, &parse_deprecation_row/1),
             {:ok, conf} <- parse_rows(conf_raw, :conflict_batch, &parse_conflict_row/1) do
          {:ok, %{ad_hoc: ad_hoc, deprecation: dep, conflict: conf}}
        end

      {:ok, other} ->
        {:error, {:invalid_payload, other}}

      {:error, reason} ->
        {:error, {:invalid_json, reason}}
    end
  end

  defp parse_rows(list, class, row_parser) do
    list
    |> Enum.reduce_while({:ok, []}, fn raw, {:ok, acc} ->
      case row_parser.(raw) do
        {:ok, row} -> {:cont, {:ok, [row | acc]}}
        {:error, reason} -> {:halt, {:error, {:invalid_row, class, reason}}}
      end
    end)
    |> case do
      {:ok, parsed} -> {:ok, Enum.reverse(parsed)}
      {:error, _} = err -> err
    end
  end

  defp parse_ad_hoc_row(%{
         "event_id" => event_id,
         "ts" => ts_raw,
         "surface_id" => surface_id,
         "surface_kind" => surface_kind
       } = row)
       when is_binary(event_id) and is_binary(surface_id) and is_binary(surface_kind) do
    lease_id = Map.get(row, "lease_id")

    if (is_nil(lease_id) or is_binary(lease_id)) do
      with {:ok, ts} <- parse_iso_utc(ts_raw) do
        {:ok,
         %{
           event_id: event_id,
           ts: ts,
           lease_id: lease_id,
           surface_id: surface_id,
           surface_kind: surface_kind
         }}
      end
    else
      {:error, {:invalid_lease_id, lease_id}}
    end
  end

  defp parse_ad_hoc_row(other), do: {:error, other}

  defp parse_deprecation_row(%{
         "deprecation_id" => deprecation_id,
         "surface_kind" => surface_kind,
         "sweep_completed_at" => sweep_raw,
         "event_count" => event_count,
         "first_ts" => first_raw,
         "last_ts" => last_raw
       })
       when is_binary(deprecation_id) and is_binary(surface_kind) and is_integer(event_count) and
              event_count >= 0 do
    with {:ok, sweep_completed_at} <- parse_iso_utc(sweep_raw),
         {:ok, first_ts} <- parse_iso_utc(first_raw),
         {:ok, last_ts} <- parse_iso_utc(last_raw) do
      {:ok,
       %{
         deprecation_id: deprecation_id,
         surface_kind: surface_kind,
         sweep_completed_at: sweep_completed_at,
         event_count: event_count,
         first_ts: first_ts,
         last_ts: last_ts
       }}
    end
  end

  defp parse_deprecation_row(other), do: {:error, other}

  defp parse_conflict_row(%{
         "surface_id" => surface_id,
         "surface_kind" => surface_kind,
         "event_count" => event_count,
         "first_ts" => first_raw,
         "last_ts" => last_raw
       })
       when is_binary(surface_id) and is_binary(surface_kind) and is_integer(event_count) and
              event_count >= 0 do
    with {:ok, first_ts} <- parse_iso_utc(first_raw),
         {:ok, last_ts} <- parse_iso_utc(last_raw) do
      {:ok,
       %{
         surface_id: surface_id,
         surface_kind: surface_kind,
         event_count: event_count,
         first_ts: first_ts,
         last_ts: last_ts
       }}
    end
  end

  defp parse_conflict_row(other), do: {:error, other}

  defp parse_iso_utc(raw) when is_binary(raw) do
    case DateTime.from_iso8601(String.trim(raw)) do
      {:ok, dt, _offset} -> {:ok, dt}
      {:error, reason} -> {:error, {:invalid_timestamp, raw, reason}}
    end
  end

  defp parse_iso_utc(other), do: {:error, {:invalid_timestamp, other}}

  defp merge_http_opts(opts) do
    base = Keyword.get(opts, :http_opts, [])

    Enum.reduce(
      [:http_get, :base_url, :url, :env, :bearer_token, :api_token, :timeout_ms, :uds_socket],
      base,
      fn key, acc ->
        case Keyword.fetch(opts, key) do
          {:ok, val} -> Keyword.put_new(acc, key, val)
          :error -> acc
        end
      end
    )
  end

  defp persist_cursor(new_cursor, opts) do
    # Review: reviewer Critical-1 (PR #376). Building from %{} would
    # silently erase any sibling keys in the shadow file — most importantly
    # the v0.1.2 §B3 `runtime: "beam_canonical"` cutover flag. Load the
    # existing state first, then update only the cursor, preserving every
    # other key.
    #
    # OPT-KEY ASYMMETRY (load=:shadow, save=:path) is intentional:
    # `CycleState.load/1` reads BOTH the canonical (Python) file and the
    # shadow (BEAM) file for max-on-boot semantics — `:shadow` overrides
    # the BEAM-side path while canonical resolves from config.
    # `CycleState.save/2` writes ONE file — `:path` is that target. The
    # asymmetry follows the "load is two-file, save is one-file" semantic
    # split in CycleState; harmonizing the keys would force one side or
    # the other to lie about its file-count semantics.
    save_opts =
      case Keyword.get(opts, :state_path) do
        nil -> []
        path -> [path: path]
      end

    load_opts =
      case Keyword.get(opts, :state_path) do
        nil -> []
        path -> [shadow: path]
      end

    existing = CycleState.load(load_opts)
    state = CycleState.update_last_event_ts(existing, DateTime.to_iso8601(new_cursor))

    CycleState.save(state, save_opts)
  end

  # ---- GenServer scheduler ----------------------------------------------

  @doc """
  Start the poller GenServer. Reads cursor from CycleState on init,
  schedules first tick after `:poller_initial_delay_ms`, then ticks
  every `:poller_interval_ms`.

  Both intervals are config-driven so tests can inject short values.
  """
  def start_link(opts \\ []) do
    GenServer.start_link(__MODULE__, opts, name: Keyword.get(opts, :name, __MODULE__))
  end

  @impl true
  def init(opts) do
    db = Keyword.get(opts, :db)

    interval_ms =
      Keyword.get(
        opts,
        :interval_ms,
        Application.get_env(:unitares_sentinel, :poller_interval_ms, 30_000)
      )

    initial_delay_ms =
      Keyword.get(
        opts,
        :initial_delay_ms,
        Application.get_env(:unitares_sentinel, :poller_initial_delay_ms, 1_000)
      )

    jitter_ms =
      Keyword.get(
        opts,
        :jitter_ms,
        Application.get_env(:unitares_sentinel, :poller_jitter_ms, 5_000)
      )

    first_boot_lookback_seconds =
      Keyword.get(
        opts,
        :first_boot_lookback_seconds,
        Application.get_env(:unitares_sentinel, :first_boot_lookback_seconds, 7 * 24 * 60 * 60)
      )

    cursor = load_cursor_from_state()

    # Name the surface HERE rather than letting it default twice, in two places,
    # to the same string. `LeaseAdvisory.acquire_cycle/1` already falls back to
    # `resident:/sentinel_cycle`, so this changes nothing about which lease the
    # poller acquires — what it changes is that `LeaseStarvation.new/1` can now
    # demand a real surface (see `require_surface_id/1` there) instead of quietly
    # sharing one default with FleetFindingEmitter, which would give both
    # residents the same sidecar path and the same finding fingerprint.
    #
    # NOT `Keyword.put_new/3`: that keys on the key being PRESENT, so an explicit
    # `lease_opts: [surface_id: nil]` walked past it into the `fetch!` below,
    # raised inside `init/1`, and crash-looped the supervisor. The defense is
    # value-shaped and lives with the requirement.
    lease_opts =
      opts
      |> Keyword.get(:lease_opts, [])
      |> LeaseStarvation.put_default_surface_id(LeaseAdvisory.cycle_surface_id())

    state = %{
      db: db,
      transport: Keyword.get(opts, :transport),
      http_get: Keyword.get(opts, :http_get),
      http_opts: Keyword.get(opts, :http_opts, []),
      cursor: cursor,
      interval_ms: interval_ms,
      jitter_ms: jitter_ms,
      first_boot_lookback_seconds: first_boot_lookback_seconds,
      max_consecutive_failures:
        Keyword.get(opts, :max_consecutive_failures, @max_consecutive_failures_before_alarm),
      consecutive_failures: 0,
      blind_alarm_delivered?: false,
      emit_findings?:
        Keyword.get(
          opts,
          :emit_findings,
          Application.get_env(:unitares_sentinel, :emit_findings, true)
        ),
      findings_opts: Keyword.get(opts, :findings_opts, []),
      lease_advisory?:
        Keyword.get(
          opts,
          :lease_advisory,
          Application.get_env(:unitares_sentinel, :lease_advisory_enabled, true)
        ),
      lease_opts: lease_opts,
      tick_timeout_ms:
        Keyword.get(
          opts,
          :tick_timeout_ms,
          Application.get_env(:unitares_sentinel, :poller_tick_timeout_ms, 45_000)
        ),
      # v0.1.3 §C2 tick-skip guard. Under self-scheduling (next :tick is
      # only enqueued AFTER the current tick returns), this flag will never
      # actually be true at message-arrival time — BEAM serializes handle_*
      # callbacks per process. The guard exists to defend against external
      # `send(pid, :tick)` from tests or operator scripts that bypass the
      # scheduler discipline. Option 1 of the v0.1.3 §C2 binding.
      running?: false
    }

    # Lease-starvation tracker (2026-07-31 immortal-lease incident). This
    # resident was governance-dark for ~14 of the 16.5 hours preceding the fix,
    # across four separate episodes, and nothing ever alerted. Merged into state
    # so `%{state | lease_blocked_*}` works and the shared module stays ignorant
    # of this GenServer's shape. `LeaseStarvation.new/1` reloads a persisted
    # episode so a restart mid-outage does not buy a fresh threshold of silence.
    state =
      Map.merge(
        state,
        LeaseStarvation.new(
          resident: "ForcedReleasePoller",
          # `fetch!`, not `get`: the surface is resolved above, and a nil here
          # would put both residents on one sidecar file and one fingerprint.
          surface_id: Keyword.fetch!(lease_opts, :surface_id),
          alert_after_seconds: Keyword.get(opts, :lease_blocked_alert_after_seconds),
          state_path: Keyword.get(opts, :lease_blocked_state_path, :derive)
        )
      )

    # Reclaim memory for acquire attempts whose response was lost twice over
    # (2026-08-01 incident): a later held_by_other naming one of these uuids is
    # our own stranded lease, releasable without operator intervention.
    state = Map.merge(state, LeaseReclaim.new())

    Process.send_after(self(), :tick, schedule_delay(initial_delay_ms, jitter_ms))
    {:ok, state}
  end

  @impl true
  def handle_info(:tick, %{running?: true} = state) do
    # v0.1.3 §C2 guard fires: a :tick message arrived while the previous
    # tick body was still executing. Under serialized handle_info this is
    # only reachable when an external sender bypasses the scheduler.
    Logger.warning(
      "ForcedReleasePoller: skipping :tick — previous tick still in flight (mailbox guard)"
    )

    {:noreply, state}
  end

  @impl true
  def handle_info(:tick, state) do
    state = %{state | running?: true}
    lease = acquire_runtime_lease(state)
    # Absorb BEFORE branching: both the blocked path (a failed attempt may
    # contribute a reclaim candidate) and the granted path (a success clears
    # them) update the memory.
    state = LeaseReclaim.absorb(state, lease)

    if lease_enforcement_blocked?(lease) do
      # 2026-07-31: this branch used to log and reschedule, nothing more. This
      # surface was refused on 1,742 of 2,012 tick attempts in one BEAM run —
      # four episodes, the longest 918 ticks (7h41m, overnight) — and NOTHING
      # was raised. launchctl, the live PID and the absence of any crash all
      # read healthy throughout. Count the episode and self-report it.
      state =
        state
        |> LeaseStarvation.record_blocked(lease)
        |> LeaseStarvation.maybe_emit(starvation_opts(state))

      Logger.warning(
        "ForcedReleasePoller: tick skipped by lease enforcement " <>
          "(blocked_ticks=#{state.lease_blocked_streak} " <>
          "alert_after=#{state.lease_blocked_alert_after_seconds}s)"
      )

      schedule_next_tick(state)
      {:noreply, %{state | running?: false}}
    else
      # The lease was granted (or advisory is off / the surface is unenforced):
      # whatever happens below, this tick was NOT starved. Clear HERE, above the
      # `try`, so the {:ok, _} arm, the :timeout arm and the task-exit path share
      # one reset and cannot drift apart — the two residents had the SAME blind
      # spot precisely because the blocked branch was hand-copied and then never
      # revisited. `run_runtime_tick/1` captures this rebound state at
      # `Task.async` time, so the cleared tracker propagates into `next_state`.
      #
      # A runtime timeout means the lease WAS acquired and the DB/analysis work
      # was slow: a different failure with its own warning. Feeding it into the
      # starvation counter would make the finding lie about its cause and point
      # the operator at a force-release that could not help.
      state = LeaseStarvation.clear(state, starvation_opts(state))

      try do
        case await_runtime_tick(state) do
          {:ok, next_state} ->
            schedule_next_tick(next_state)
            {:noreply, next_state}

          :timeout ->
            Logger.warning(
              "ForcedReleasePoller: runtime tick exceeded #{state.tick_timeout_ms}ms — cursor unchanged"
            )

            failures = Map.get(state, :consecutive_failures, 0) + 1
            threshold = Map.get(state, :max_consecutive_failures, @max_consecutive_failures_before_alarm)

            poll_opts =
              [http_opts: Map.get(state, :http_opts, [])]
              |> maybe_put_opt(:db, state.db)
              |> maybe_put_opt(:transport, Map.get(state, :transport))

            blind_delivered? =
              maybe_emit_blind_poller_alarm(state, poll_opts, failures, threshold, :tick_timeout)

            schedule_next_tick(state)

            {:noreply,
             %{
               state
               | running?: false,
                 consecutive_failures: failures,
                 blind_alarm_delivered?: blind_delivered?
             }}
        end
      after
        release_runtime_lease(lease, state)
      end
    end
  end

  defp await_runtime_tick(%{tick_timeout_ms: timeout_ms} = state) do
    task = Task.async(fn -> run_runtime_tick(state) end)

    # Keep task exits observable via Task.yield/2 while letting the caller's
    # `after` cleanup release the advisory lease before propagating the exit.
    Process.unlink(task.pid)

    case Task.yield(task, timeout_ms) || Task.shutdown(task, :brutal_kill) do
      {:ok, next_state} -> {:ok, next_state}
      {:exit, reason} -> exit(reason)
      nil -> :timeout
    end
  end

  defp run_runtime_tick(state) do
    # Review: architect #2 (PR #376). Re-read the file cursor each tick
    # and use max(in-memory, file). Defends against an operator (or a future
    # cursor_repair task) writing the shadow file between ticks; without this,
    # the GenServer would clobber the operator's edit on the next tick.
    file_cursor = load_cursor_from_state()

    effective_prior =
      state.cursor
      |> max_cursor(file_cursor)
      |> apply_first_boot_lookback(state)

    poll_opts =
      [prior_cursor: effective_prior, persist: false, http_opts: Map.get(state, :http_opts, [])]
      |> maybe_put_opt(:db, state.db)
      |> maybe_put_opt(:transport, Map.get(state, :transport))
      |> maybe_put_opt(:http_get, Map.get(state, :http_get))

    case poll_cycle(poll_opts) do
      {:ok, alarms, new_cursor} ->
        now_ms = System.system_time(:millisecond)

        {fresh, conflict_realert} =
          Logic.throttle_conflicts(
            alarms,
            state
            |> Map.get(:conflict_realert, UnitaresSentinel.ReAlert.new())
            |> UnitaresSentinel.ReAlert.prune(now_ms),
            now_ms
          )

        # The cursor advances past every row this tick read, delivered or not, so
        # an alarm whose POST failed would never be rebuilt from the database.
        # Undelivered alarms are carried in memory (bounded, lost on restart like
        # the rest of this GenServer's state) and bypass the throttle, which
        # already admitted them. Delivery order and eviction both go by severity,
        # this tick's alarms ahead of older ones (eviction by severity, then
        # queue age: Findings.cap_queue/2), and at most
        # @max_deliveries_per_tick POSTs are attempted, so a stalled endpoint can
        # neither eat the tick deadline nor push a fresh high alarm out behind a
        # backlog. Governance dedups on fingerprint, so resending one that did land
        # is harmless.
        pending =
          fresh
          |> Logic.order_for_delivery(Map.get(state, :pending_alarms, []))
          |> emit_findings(state)
          |> Findings.cap_queue(@max_pending_alarms)

        if new_cursor != nil and not same_cursor?(new_cursor, effective_prior) do
          persist_cursor(new_cursor, [])
        end

        state
        |> Map.put(:conflict_realert, conflict_realert)
        |> Map.put(:pending_alarms, pending)
        |> Map.merge(%{
          running?: false,
          cursor: new_cursor,
          consecutive_failures: 0,
          blind_alarm_delivered?: false
        })

      {:error, reason} ->
        failures = Map.get(state, :consecutive_failures, 0) + 1
        threshold = Map.get(state, :max_consecutive_failures, @max_consecutive_failures_before_alarm)

        pending =
          state
          |> Map.get(:pending_alarms, [])
          |> emit_findings(state)
          |> Findings.cap_queue(@max_pending_alarms)

        blind_delivered? =
          maybe_emit_blind_poller_alarm(state, poll_opts, failures, threshold, reason)

        state
        |> Map.put(:pending_alarms, pending)
        |> Map.merge(%{
          running?: false,
          consecutive_failures: failures,
          blind_alarm_delivered?: blind_delivered?
        })
    end
  end

  defp maybe_emit_blind_poller_alarm(state, poll_opts, failures, threshold, reason) do
    already_delivered? = Map.get(state, :blind_alarm_delivered?, false)

    cond do
      already_delivered? ->
        true

      failures < threshold ->
        false

      not state.emit_findings? ->
        false

      true ->
        target_label = blind_target_label(poll_opts, state.db)

        blind_alarm = %{
          kind: "poller_blind",
          severity: "high",
          summary:
            "forced-release alarm poller blind after #{failures} consecutive failures: #{inspect(reason)}",
          fingerprint: Findings.compute_fingerprint(["forced_release", "poller_blind", target_label]),
          extra: %{consecutive_failures: failures}
        }

        Findings.post_alarm_result(blind_alarm, state.findings_opts) in [:accepted, :deduped]
    end
  end

  defp blind_target_label(poll_opts, db) do
    case select_transport(poll_opts) do
      :http -> BearerClient.governance_base_url(merge_http_opts(poll_opts))
      :db -> "postgrex:#{inspect(db || UnitaresSentinel.DB)}"
    end
  end

  defp maybe_put_opt(opts, _key, nil), do: opts
  defp maybe_put_opt(opts, key, val), do: Keyword.put(opts, key, val)

  defp schedule_next_tick(state) do
    Process.send_after(self(), :tick, schedule_delay(state.interval_ms, state.jitter_ms))
  end

  defp starvation_opts(%{emit_findings?: emit?, findings_opts: findings_opts}) do
    [emit_findings?: emit?, findings_opts: findings_opts]
  end

  @doc false
  def schedule_delay(base_ms, jitter_ms) when is_integer(base_ms) do
    max(0, base_ms + sample_jitter(jitter_ms))
  end

  defp acquire_runtime_lease(%{lease_advisory?: false}),
    do: %{outcome: :service_unavailable, lease_id: nil}

  defp acquire_runtime_lease(%{lease_opts: lease_opts} = state),
    do: LeaseAdvisory.acquire_cycle(Keyword.merge(lease_opts, LeaseReclaim.acquire_opts(state)))

  defp lease_enforcement_blocked?(%{outcome: :enforcement_blocked}), do: true
  defp lease_enforcement_blocked?(_lease), do: false

  defp release_runtime_lease(_lease, %{lease_advisory?: false}), do: :ok

  defp release_runtime_lease(lease, %{lease_opts: lease_opts}),
    do: LeaseAdvisory.release(lease, lease_opts)

  # Symmetric ±jitter_ms uniform sample. Non-negative result clamp avoids
  # ever scheduling a tick into the past if jitter_ms ever exceeds interval_ms
  # (which would be a config error, but cheap to guard against).
  defp sample_jitter(0), do: 0

  defp sample_jitter(jitter_ms) when is_integer(jitter_ms) and jitter_ms > 0 do
    :rand.uniform(2 * jitter_ms + 1) - jitter_ms - 1
  end

  defp max_cursor(nil, b), do: b
  defp max_cursor(a, nil), do: a

  defp max_cursor(%DateTime{} = a, %DateTime{} = b) do
    if DateTime.compare(a, b) == :gt, do: a, else: b
  end

  defp apply_first_boot_lookback(nil, %{first_boot_lookback_seconds: seconds})
       when is_integer(seconds) and seconds > 0 do
    DateTime.utc_now() |> DateTime.add(-seconds, :second)
  end

  defp apply_first_boot_lookback(cursor, _state), do: cursor

  # Attempts at most @max_deliveries_per_tick of `ordered` and returns what is
  # still undelivered. Within a severity, alarms not attempted this tick go
  # ahead of ones that just failed, so retries rotate through the queue instead
  # of re-trying the same head forever. Accepted and deduped both count as
  # delivered.
  defp emit_findings(_ordered, %{emit_findings?: false}), do: []

  defp emit_findings(ordered, %{findings_opts: findings_opts}) when is_list(ordered) do
    {attempt, rest} = Enum.split(ordered, @max_deliveries_per_tick)

    failed =
      Enum.reject(attempt, fn alarm ->
        Findings.post_alarm_result(alarm, findings_opts) in [:accepted, :deduped]
      end)

    # Stamp everything that stays queued, attempted or not, so eviction by age
    # never mistakes a fresh unattempted alarm for the oldest.
    Logic.order_for_delivery(
      Enum.map(rest, &Findings.stamp_queued/1),
      Enum.map(failed, &Findings.stamp_queued/1)
    )
  end

  defp load_cursor_from_state do
    case CycleState.get_last_event_ts(CycleState.load()) do
      nil ->
        nil

      ts when is_binary(ts) ->
        case DateTime.from_iso8601(ts) do
          {:ok, dt, _} -> dt
          _ -> nil
        end
    end
  rescue
    _ -> nil
  end
end
