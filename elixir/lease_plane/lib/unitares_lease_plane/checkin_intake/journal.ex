defmodule UnitaresLeasePlane.CheckinIntake.Journal do
  @moduledoc """
  Local append-only journal for the check-in intake
  (`docs/proposals/active/checkin-intake-on-beam-v0.md` §4.3).

  The journal is the intake's first durable store. It is a file, not a
  PostgreSQL table, because holding a report through a PostgreSQL stall is
  the purpose. One process owns the log; every append and settlement is
  written and then synced before its caller is answered, so an `:ok` reply
  means the record reached the operating system's storage barrier.

  ## What the sync covers

  `:disk_log.sync/1` calls `file:sync/1`. On macOS that is a write barrier:
  it covers a killed process and an operating-system crash, not a power
  loss. Callers must not promise more.

  ## Records

  Every record carries a record number that rises by one. After an unclean
  stop `:disk_log` repairs the file and drops bytes it cannot read. Numbers
  that still run without a gap mean only the unsynced tail was lost, which
  no caller was told about. A gap means an acknowledged record is gone: the
  journal then reports `integrity: :gap`, keeps the damaged file beside the
  repaired one, and refuses new items until an operator has looked.

  Record numbers cannot show that the last acknowledged records are
  missing, since what is left still counts up without a gap. A second
  small file, the mark, holds the highest record number that was synced
  before its callers were answered. A mark above the last readable record
  is also a gap.

  If a sync fails while the journal is running, every waiting caller is
  told so, the journal is fenced, and the process stops. A record whose
  sync failed may still be in the file. The next start reads the file and
  treats what it finds as what happened: such an item is held, or such a
  settlement stands, even though its caller was told it failed. Callers
  therefore retry with the same id, which the journal answers as a
  duplicate or as already settled.

  A fenced journal still lists and settles what it holds, so that it can
  be drained. It does not compact, because renumbering would hide the gap.
  The fence is written to its own file, `checkin-intake.fenced`, and holds
  across restarts until cleared via `clear_fence/2` (exposed to operators
  through authenticated `POST /v1/checkin-intake/clear-fence`). Clearing
  the fence rewrites a contiguous journal and mark preserving all held
  `pending` and `parked` items, removes `checkin-intake.fenced`, syncs
  the directory, logs an audit entry, and keeps any `.damaged-*` forensic
  copies untouched on disk.

  ## Started by the intake

  `UnitaresLeasePlane.CheckinIntake` starts this module, and only when the
  intake is switched on.
  """

  use GenServer

  alias UnitaresLeasePlane.UnixSocket

  require Logger

  @default_max_bytes 64 * 1024 * 1024
  @default_reserve_bytes 4 * 1024 * 1024

  # A settlement's detail is a checkpoint id, a reply code or a short
  # reason. Bounding it bounds the settlement record, which admission
  # reserves room for. The largest settlement this module can write, a
  # 128-byte id with the longest tag and a 256-byte detail, is 657 bytes
  # by `record_bytes/1`; a test holds the reserve above that.
  @max_outcome_detail_bytes 256
  @settlement_bytes 768
  # Minimum usable space above `reserve_bytes` so at least one item and
  # its two worst-case settlement records can fit. Bounds below this are
  # refused rather than silently lowering `reserve_bytes`.
  @min_usable_bytes 2 * @settlement_bytes + 512

  @default_export_limit 100
  @max_export_limit 500
  @default_max_export_bytes 2 * 1024 * 1024
  @max_clear_fence_reason_bytes 200

  # OTP `:disk_log` internal format prefixes each record with an 8-byte header
  # (`size` + `magic`), plus a 16-byte MD5 digest (24 bytes total) whenever
  # the serialized term is >= 65,528 bytes (`?MAX_CHUNK_SIZE - ?HEADERSZ`).
  @disk_log_small_header_bytes 8
  @disk_log_big_header_bytes 24
  @disk_log_big_term_threshold 65_528

  def default_max_bytes, do: @default_max_bytes
  def default_reserve_bytes, do: @default_reserve_bytes
  def settlement_bytes, do: @settlement_bytes
  def default_max_export_bytes, do: @default_max_export_bytes

  # The id is repeated in the settlement record, so its limit is part of
  # that bound. The key's limit is the check-in `idempotency_key` limit.
  @field_limits [id: 128, key: 200, queue_key: 200, digest: 128]

  @type outcome ::
          {:delivered, String.t()}
          | {:accepted_unassessed, String.t()}
          | {:refused, String.t()}
          | {:parked, String.t()}

  @type item :: %{
          id: String.t(),
          key: String.t(),
          queue_key: String.t(),
          ordinal: pos_integer(),
          received_at: DateTime.t(),
          digest: String.t(),
          payload: term()
        }

  # ── Public API ────────────────────────────────────────────────────────

  @doc """
  Starts a journal.

  Options: `:dir` (required), `:name`, `:max_bytes`, `:reserve_bytes`.
  `:reserve_bytes` is headroom kept for settlements once new items are
  being refused.
  """
  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :name)
    gen_opts = if name, do: [name: name], else: []
    GenServer.start_link(__MODULE__, opts, gen_opts)
  end

  @doc """
  Stores one item and returns after it is synced.

  `attrs` needs `:id` (at most 128 bytes), `:key` (200), `:queue_key`
  (200), `:digest` (128) and `:payload`;
  `:received_at` defaults to now. Returns `{:ok, ordinal}` for a new item,
  `{:ok, :duplicate, ordinal}` when the id is already held with the same
  digest, and `{:error, :id_conflict}` when it is held with another.

  The same item again while it is parked is `{:ok, :resubmitted, ordinal}`:
  it arrives again, as after `release/3`, and with the payload just sent.
  That is how a report parked for an expired proof gets a current one.
  `{:error, :full}` and `{:error, :integrity}` refuse the item; nothing
  was stored.
  """
  @spec append(GenServer.server(), map(), timeout()) ::
          {:ok, pos_integer()}
          | {:ok, :duplicate | :resubmitted, pos_integer()}
          | {:error, term()}
  def append(journal, attrs, timeout \\ 15_000) do
    GenServer.call(journal, {:append, attrs}, timeout)
  end

  @doc """
  Same as `append/3`, except duplicate matches atomically return
  `{:ok, :duplicate, ordinal, %{already_settled: bool, received_at: DateTime.t() | nil}}`
  in the same GenServer call so callers avoid a second flush or compaction TOCTOU.
  """
  @spec submit_append(GenServer.server(), map(), timeout()) ::
          {:ok, pos_integer()}
          | {:ok, :resubmitted, pos_integer()}
          | {:ok, :duplicate, pos_integer(), map()}
          | {:error, term()}
  def submit_append(journal, attrs, timeout \\ 15_000) do
    GenServer.call(journal, {:submit_append, attrs}, timeout)
  end

  @doc """
  Records the final outcome of an item and returns after it is synced.

  Settling an unknown id is `{:error, :unknown_id}`; settling twice is
  `{:error, :already_settled}`. `{:parked, reason}` is not a final
  outcome: the item's payload is kept (see `parked/1`), and it can be
  settled again with any other outcome. The outcome's detail is at most
  #{256} bytes.

  An id can be stored again once its settled entry has been compacted
  away, and a released item arrives again under the same id. Give the item
  itself (its `:id` and `:ordinal`) to settle that one arrival:
  if the id now belongs to a later one, the answer is
  `{:error, :superseded}` and nothing is recorded. An item is superseded
  only after its own outcome was stored. A bare id settles whichever
  arrival holds it.
  """
  @spec settle(
          GenServer.server(),
          String.t() | %{id: String.t(), ordinal: pos_integer()},
          outcome(),
          timeout()
        ) :: :ok | {:error, term()}
  def settle(journal, id_or_item, outcome, timeout \\ 15_000)

  def settle(journal, %{id: id, ordinal: ordinal}, outcome, timeout),
    do: GenServer.call(journal, {:settle, id, ordinal, outcome}, timeout)

  def settle(journal, id, outcome, timeout),
    do: GenServer.call(journal, {:settle, id, :any, outcome}, timeout)

  @doc """
  Makes `pid` the journal's subscriber and returns the items with no
  settlement, oldest arrival first, as one step.

  From then on every newly stored item is sent to `pid` as
  `{:checkin_intake_accepted, item}`, in arrival order and only after its
  sync. Nothing stored falls between the returned list and the messages.
  There is one subscriber. While it is alive another process is refused
  with `{:error, :already_subscribed}`, since two would each deliver every
  item. A subscriber that exits is dropped, and the same process may
  subscribe again.
  """
  @spec subscribe(GenServer.server(), pid()) :: {:ok, [item()]} | {:error, term()}
  def subscribe(journal, pid) when is_pid(pid), do: GenServer.call(journal, {:subscribe, pid})

  @doc """
  Parked items, oldest arrival first, each as
  `%{item: item, reason: reason, parked_at: time}`.

  A parked item was not delivered and is not known to be refused. The
  journal keeps its payload, through compaction too, until it is settled
  with another outcome or released.
  """
  @spec parked(GenServer.server()) :: [map()]
  def parked(journal), do: GenServer.call(journal, :parked)

  @doc """
  Makes a parked item pending again. It is treated as arriving again: it
  takes a new ordinal, goes to the back of its key's queue, and is
  announced to the subscriber as a newly stored item.
  """
  @spec release(GenServer.server(), String.t(), timeout()) :: :ok | {:error, term()}
  def release(journal, id, timeout \\ 15_000),
    do: GenServer.call(journal, {:release, id}, timeout)

  @doc "Items with no settlement, oldest arrival first."
  @spec pending(GenServer.server()) :: [item()]
  def pending(journal), do: GenServer.call(journal, :pending)

  @doc """
  Counts and state for a health report: `:pending`, `:parked`, `:settled_held`,
  `:replaced_held` (earlier arrivals of items released or resubmitted
  since; compaction drops them), `:bytes`, `:max_bytes`, `:reserve_bytes`,
  `:oldest_pending_at`, `:oldest_parked_at`, `:integrity`
  (`:ok | :gap`), `:repaired` (whether the last open repaired the file) and
  `:damaged_copy` (path of the retained damaged file, or nil).
  """
  @spec stats(GenServer.server(), timeout()) :: map()
  def stats(journal, timeout \\ 5_000), do: GenServer.call(journal, :stats, timeout)

  @doc "Returns `:pending`, `:settled`, `:parked`, or `:unknown` for an item id."
  @spec item_state(GenServer.server(), String.t(), timeout()) ::
          :pending | :settled | :parked | :unknown
  def item_state(journal, id, timeout \\ 5_000) when is_binary(id),
    do: GenServer.call(journal, {:item_state, id}, timeout)

  @doc "Returns true when `queue_key` currently has at least one pending item."
  @spec queue_has_pending?(GenServer.server(), String.t(), timeout()) :: boolean()
  def queue_has_pending?(journal, queue_key, timeout \\ 5_000) when is_binary(queue_key),
    do: GenServer.call(journal, {:queue_has_pending, queue_key}, timeout)

  @doc """
  Non-mutating, bounded export of held `pending` and `parked` entries in
  ascending arrival-ordinal order.

  Options: `:limit` (1..#{@max_export_limit}, default #{@default_export_limit}),
  `:max_bytes` (per-page payload byte cap, default #{@default_max_export_bytes};
  at least one matching entry is always emitted to guarantee cursor forward
  progress), `:after_ordinal` (non-negative integer, default 0), `:status`
  (`:all | :pending | :parked`, default `:all`), `:timeout` (default 15_000).
  """
  @spec export(GenServer.server(), keyword()) :: map()
  def export(journal, opts \\ []) when is_list(opts) do
    timeout = Keyword.get(opts, :timeout, 15_000)
    GenServer.call(journal, {:export, opts}, timeout)
  end

  @doc """
  Sets whether the journal refuses new appends (`:draining`) while still
  allowing settlements, reads, exports, and compaction. Flushes pending
  writes first so any call serialized after this sees a happens-before barrier.
  """
  @spec set_draining(GenServer.server(), boolean(), timeout()) :: :ok | {:error, term()}
  def set_draining(journal, draining?, timeout \\ 5_000) when is_boolean(draining?) do
    GenServer.call(journal, {:set_draining, draining?}, timeout)
  end

  @doc """
  Explicitly clears a journal fence (`checkin-intake.fenced`) after an
  operator has inspected any damaged copy.

  Rewrites the live journal cleanly with contiguous record numbers while
  preserving all held `pending` and `parked` entries and the arrival
  high-water mark, updates both slots of `checkin-intake.mark`, removes
  `checkin-intake.fenced` and syncs the directory. Any `.damaged-*`
  forensic copies on disk are never deleted.

  Safe across restarts: a subsequent reopen sees a contiguous journal, a
  matching mark, and no fence file.
  """
  @spec clear_fence(GenServer.server(), keyword()) :: {:ok, map()} | {:error, term()}
  def clear_fence(journal, opts \\ []) when is_list(opts) do
    reason = Keyword.get(opts, :reason, "operator_request")
    timeout = Keyword.get(opts, :timeout, 60_000)
    GenServer.call(journal, {:clear_fence, reason}, timeout)
  end

  @doc """
  Rewrites the file without settled items. Appends wait while it runs.
  """
  @spec compact(GenServer.server(), timeout()) :: :ok | {:error, term()}
  def compact(journal, timeout \\ 60_000), do: GenServer.call(journal, :compact, timeout)

  # ── GenServer ─────────────────────────────────────────────────────────

  @impl true
  def init(opts) do
    Process.flag(:trap_exit, true)
    dir = Keyword.fetch!(opts, :dir)

    max_bytes = Keyword.get(opts, :max_bytes, @default_max_bytes)
    reserve_bytes = Keyword.get(opts, :reserve_bytes, @default_reserve_bytes)
    draining_opt = Keyword.get(opts, :draining, false)
    draining_fn = if is_function(draining_opt, 0), do: draining_opt, else: nil
    draining = if draining_fn, do: draining_fn.() == true, else: draining_opt == true

    state = %{
      dir: dir,
      path: Path.join(dir, "checkin-intake.journal"),
      log: nil,
      max_bytes: max_bytes,
      reserve_bytes: reserve_bytes,
      next_n: 1,
      next_ordinal: 1,
      # id => %{ordinal:, digest:, settled?:}
      index: %{},
      # ordinal => item, unsettled only
      pending: %{},
      # ordinal => %{item:, reason:, at:}. A parked item was not delivered
      # and is not known to be refused; its payload is kept until someone
      # settles it with another outcome or releases it.
      parked: %{},
      # Arrivals in the file that a release or resubmission has replaced.
      replaced: 0,
      integrity: :ok,
      draining: draining,
      draining_fn: draining_fn,
      # False only when a gap was seen and could not be written down.
      fence_recorded: true,
      repaired: false,
      damaged_copy: nil,
      bytes: 0,
      lock_port: nil,
      # Set when a sync has failed; the process stops straight after.
      broken: nil,
      subscriber: nil,
      mark_path: Path.join(dir, "checkin-intake.mark"),
      mark_io: nil,
      mark_slot: 0,
      # Highest record number confirmed in the mark file when it was opened.
      mark: 0,
      waiting: [],
      flush_scheduled: false
    }

    with :ok <- validate_bounds(max_bytes, reserve_bytes),
         :ok <- prepare_dir(dir),
         {:ok, lock_port} <- acquire_ownership(dir, 20) do
      state = %{state | lock_port: lock_port}

      with :ok <- await_log_closed(state.path, 100),
           {:ok, state} <- open_mark(state),
           {:ok, state} <- open_and_load(state) do
        {:ok, state}
      else
        {:error, reason} ->
          # The log first: whoever takes the lock next must find it closed.
          _ = :disk_log.close(log_name(state.path, :read_write))
          UnixSocket.release_lifetime_lock(lock_port)
          {:stop, {:journal_open_failed, reason}}
      end
    else
      {:error, reason} -> {:stop, {:journal_open_failed, reason}}
    end
  end

  @impl true
  def handle_call({:append, attrs}, from, state),
    do: do_append(attrs, from, state, false)

  def handle_call({:submit_append, attrs}, from, state),
    do: do_append(attrs, from, state, true)

  def handle_call({:settle, id, arrival, outcome}, from, state) do
    case Map.fetch(state.index, id) do
      :error ->
        {:reply, {:error, :unknown_id}, state}

      {:ok, %{ordinal: ordinal}} when arrival != :any and ordinal != arrival ->
        reply_after_sync(state, from, {:error, :superseded})

      {:ok, %{settled?: true}} ->
        reply_after_sync(state, from, {:error, :already_settled})

      {:ok, _} when not state.fence_recorded ->
        # A settlement would carry the numbering and the mark past a gap
        # that nothing on disk records. Hold everything as it is.
        {:reply, {:error, :fence_not_recorded}, state}

      {:ok, %{settled?: :parked}} when elem(outcome, 0) == :parked ->
        reply_after_sync(state, from, {:error, :already_parked})

      {:ok, %{ordinal: ordinal} = entry} ->
        at = DateTime.utc_now()
        record = {:v1, :settle, state.next_n, id, outcome, at}
        before = {id, entry, Map.get(state.pending, ordinal), Map.get(state.parked, ordinal)}

        with :ok <- validate_outcome(outcome),
             :ok <- check_settlement_room(state, record),
             :ok <- :disk_log.log(state.log, record) do
          state =
            apply_outcome(
              %{state | bytes: state.bytes + record_bytes(record), next_n: state.next_n + 1},
              id,
              entry,
              outcome,
              at
            )

          {:noreply, await_flush(state, from, :ok, {:restore, before})}
        else
          {:error, reason} -> {:reply, {:error, reason}, state}
        end
    end
  end

  def handle_call({:release, id}, from, state) do
    case Map.fetch(state.index, id) do
      {:ok, %{settled?: :parked, ordinal: ordinal} = entry} when state.fence_recorded ->
        # A released item arrives again: it takes a new ordinal and goes
        # to the back of its key's queue. Its place is then the same
        # whether the forwarder hears of it now or reads it after a
        # restart.
        new_ordinal = state.next_ordinal
        record = {:v1, :release, state.next_n, id, new_ordinal, DateTime.utc_now()}
        %{item: item} = parked = Map.fetch!(state.parked, ordinal)
        item = %{item | ordinal: new_ordinal}

        with :ok <- check_settlement_room(state, record),
             :ok <- :disk_log.log(state.log, record) do
          state = %{
            state
            | bytes: state.bytes + record_bytes(record),
              next_n: state.next_n + 1,
              next_ordinal: new_ordinal + 1,
              replaced: state.replaced + 1,
              index: Map.put(state.index, id, %{entry | settled?: false, ordinal: new_ordinal}),
              parked: Map.delete(state.parked, ordinal),
              pending: Map.put(state.pending, new_ordinal, item)
          }

          undo = {:unrelease, id, entry, parked, new_ordinal}
          {:noreply, await_flush(state, from, :ok, undo, item)}
        else
          {:error, reason} -> {:reply, {:error, reason}, state}
        end

      {:ok, %{settled?: :parked}} ->
        {:reply, {:error, :fence_not_recorded}, state}

      {:ok, _} ->
        reply_after_sync(state, from, {:error, :not_parked})

      :error ->
        {:reply, {:error, :unknown_id}, state}
    end
  end

  # Reads report what is on disk, so they flush first. If that fails the
  # journal is stopping, and the caller sees it exit.
  def handle_call(read, _from, state) when read in [:parked, :pending, :stats] do
    case flush(state) do
      %{broken: nil} = state ->
        {:reply, read(read, state), state}

      %{broken: reason} = state ->
        {:stop, {:sync_failed, reason}, state}
    end
  end

  def handle_call({:item_state, id}, _from, state) do
    case flush(state) do
      %{broken: nil} = state ->
        status =
          case Map.get(state.index, id) do
            %{settled?: false} -> :pending
            %{settled?: :parked} -> :parked
            %{settled?: true} -> :settled
            nil -> :unknown
          end

        {:reply, status, state}

      %{broken: reason} = state ->
        {:stop, {:sync_failed, reason}, state}
    end
  end

  def handle_call({:queue_has_pending, queue_key}, _from, state) do
    case flush(state) do
      %{broken: nil} = state ->
        {:reply, pending_for_queue?(state, queue_key), state}

      %{broken: reason} = state ->
        {:stop, {:sync_failed, reason}, state}
    end
  end

  def handle_call({:export, opts}, _from, state) do
    case flush(state) do
      %{broken: nil} = state ->
        {:reply, build_export(state, opts), state}

      %{broken: reason} = state ->
        {:stop, {:sync_failed, reason}, state}
    end
  end

  def handle_call({:set_draining, draining?}, _from, state) do
    case flush(state) do
      %{broken: nil} = state ->
        {:reply, :ok, %{state | draining: draining?}}

      %{broken: reason} = state ->
        {:stop, {:sync_failed, reason}, {:error, {:sync_failed, reason}}, state}
    end
  end

  def handle_call({:clear_fence, reason}, _from, state) do
    state = flush(state)

    cond do
      state.broken != nil ->
        err = {:sync_failed, state.broken}
        {:stop, err, {:error, err}, state}

      state.integrity == :ok and not File.exists?(fence_path(state)) ->
        reply = %{
          cleared: false,
          was_fenced: false,
          pending: map_size(state.pending),
          parked: map_size(state.parked),
          damaged_copy_kept: damaged_copy_present?(state)
        }

        {:reply, {:ok, reply}, state}

      true ->
        clear_fence_now(state, reason)
    end
  end

  def handle_call({:subscribe, pid}, _from, state) do
    # Items still waiting for their sync are not in the reply's past: they
    # are announced when that sync succeeds. Flush first, so that the
    # returned list and the later messages do not overlap.
    state = flush(state)

    case state do
      %{broken: reason} when reason != nil ->
        {:stop, {:sync_failed, reason}, {:error, {:sync_failed, reason}}, state}

      %{subscriber: {other, _ref}} when other != pid ->
        # Its replacement can ask before the notice of its exit is here.
        if Process.alive?(other),
          do: {:reply, {:error, :already_subscribed}, state},
          else: subscribe_now(state, pid)

      _free_or_same ->
        subscribe_now(state, pid)
    end
  end

  def handle_call(:compact, _from, state) do
    # Anything written so far must be on disk, and its callers answered,
    # before the file is replaced.
    state = flush(state)

    cond do
      state.broken != nil ->
        reason = {:sync_failed, state.broken}
        {:stop, reason, {:error, reason}, state}

      state.integrity == :ok ->
        compact_now(state)

      true ->
        # Rewriting the file would renumber what survived and hide the gap.
        {:reply, {:error, :integrity}, state}
    end
  end

  # The new arrival is one ordinary accept record under the same id, which
  # replay takes as replacing the parked one. It keeps the time the report
  # first arrived.
  defp do_append(attrs, from, state, with_meta?) do
    with {:ok, attrs} <- validate(attrs),
         :new <- lookup(state, attrs),
         :ok <- check_not_draining(state),
         :ok <- check_integrity(state) do
      item = %{
        id: attrs.id,
        key: attrs.key,
        queue_key: attrs.queue_key,
        ordinal: state.next_ordinal,
        received_at: Map.get(attrs, :received_at) || DateTime.utc_now(),
        digest: attrs.digest,
        payload: attrs.payload
      }

      record = {:v1, :accept, state.next_n, item}

      with :ok <- check_room(state, record),
           :ok <- :disk_log.log(state.log, record) do
        state = %{
          state
          | bytes: state.bytes + record_bytes(record),
            next_n: state.next_n + 1,
            next_ordinal: state.next_ordinal + 1,
            index:
              Map.put(state.index, item.id, %{
                ordinal: item.ordinal,
                digest: item.digest,
                settled?: false
              }),
            pending: Map.put(state.pending, item.ordinal, item)
        }

        {:noreply, await_flush(state, from, {:ok, item.ordinal}, {:append, item}, item)}
      else
        {:error, :full} ->
          reply =
            if with_meta?,
              do: {:error, {:full, pending_for_queue?(state, attrs.queue_key)}},
              else: {:error, :full}

          {:reply, reply, state}

        {:error, reason} ->
          {:reply, {:error, {:write_failed, reason}}, state}
      end
    else
      {:duplicate, %{settled?: :parked} = entry} ->
        resubmit(state, from, attrs, entry, with_meta?)

      {:duplicate, entry} ->
        reply =
          if with_meta? do
            stored_received_at =
              case Map.get(state.pending, entry.ordinal) do
                %{received_at: %DateTime{} = dt} -> dt
                _ -> nil
              end

            {:ok, :duplicate, entry.ordinal,
             %{already_settled: entry.settled? == true, received_at: stored_received_at}}
          else
            {:ok, :duplicate, entry.ordinal}
          end

        reply_after_sync(state, from, reply)

      {:error, :id_conflict} = err ->
        reply_after_sync(state, from, err)

      {:error, :draining} ->
        reply =
          if with_meta?,
            do: {:error, {:draining, pending_for_queue?(state, attrs.queue_key)}},
            else: {:error, :draining}

        {:reply, reply, state}

      {:error, :integrity} ->
        reply =
          if with_meta?,
            do: {:error, {:integrity, pending_for_queue?(state, attrs.queue_key)}},
            else: {:error, :integrity}

        {:reply, reply, state}

      {:error, _} = err ->
        {:reply, err, state}
    end
  end

  defp resubmit(state, from, attrs, entry, with_meta?) do
    with :ok <- check_not_draining(state),
         :ok <- check_integrity(state) do
      %{item: held} = parked = Map.fetch!(state.parked, entry.ordinal)
      item = %{held | ordinal: state.next_ordinal, payload: attrs.payload}
      record = {:v1, :accept, state.next_n, item}

      with :ok <- check_room(state, record),
           :ok <- :disk_log.log(state.log, record) do
        state =
          apply_record(
            %{state | bytes: state.bytes + record_bytes(record), next_n: state.next_n + 1},
            record
          )

        undo = {:unrelease, item.id, entry, parked, item.ordinal}
        {:noreply, await_flush(state, from, {:ok, :resubmitted, item.ordinal}, undo, item)}
      else
        {:error, :full} ->
          reply =
            if with_meta?,
              do: {:error, {:full, pending_for_queue?(state, attrs.queue_key)}},
              else: {:error, :full}

          {:reply, reply, state}

        {:error, reason} ->
          {:reply, {:error, {:write_failed, reason}}, state}
      end
    else
      {:error, :draining} ->
        reply =
          if with_meta?,
            do: {:error, {:draining, pending_for_queue?(state, attrs.queue_key)}},
            else: {:error, :draining}

        {:reply, reply, state}

      {:error, :integrity} ->
        reply =
          if with_meta?,
            do: {:error, {:integrity, pending_for_queue?(state, attrs.queue_key)}},
            else: {:error, :integrity}

        {:reply, reply, state}
    end
  end

  defp pending_for_queue?(state, queue_key) do
    Enum.any?(state.pending, fn {_ordinal, item} -> item.queue_key == queue_key end)
  end

  defp subscribe_now(state, pid) do
    if state.subscriber, do: Process.demonitor(elem(state.subscriber, 1), [:flush])
    ref = Process.monitor(pid)
    {:reply, {:ok, pending_items(state)}, %{state | subscriber: {pid, ref}}}
  end

  defp compact_now(state) do
    case do_compact(state) do
      {:ok, state} ->
        {:reply, :ok, state}

      {:error, reason, state} ->
        # Memory may no longer match the file that is in place. Stop, and
        # let the next start read the truth from disk.
        {:stop, {:compaction_failed, reason}, {:error, reason}, state}
    end
  end

  defp clear_fence_now(state, reason) do
    # Order matters for crash safety:
    # 1. Rewrite the journal cleanly with contiguous record numbers while
    #    keeping all pending and parked items and preserving .damaged-* copies.
    # 2. Rewrite and sync both slots of the mark file to the new last record
    #    number (clearing any corrupted or empty mark).
    # 3. Only after both journal and mark are durable, remove the fence file
    #    and sync the directory.
    # A crash before step 3 leaves checkin-intake.fenced on disk so the
    # journal stays fenced and clear_fence can be retried cleanly.
    case rewrite_clean(state) do
      {:ok, state} ->
        case reset_mark(state, state.next_n - 1) do
          {:ok, state} ->
            case remove_fence(state) do
              :ok ->
                state = %{state | integrity: :ok, fence_recorded: true, repaired: false}
                damaged_kept = damaged_copy_present?(state)

                Logger.warning(
                  "checkin intake journal: operator cleared fence " <>
                    "(reason=#{inspect(sanitize_reason(reason))}, " <>
                    "pending=#{map_size(state.pending)}, " <>
                    "parked=#{map_size(state.parked)}, " <>
                    "damaged_copy_kept=#{damaged_kept})"
                )

                reply = %{
                  cleared: true,
                  was_fenced: true,
                  pending: map_size(state.pending),
                  parked: map_size(state.parked),
                  damaged_copy_kept: damaged_kept
                }

                {:reply, {:ok, reply}, state}

              {:error, rm_reason} ->
                Logger.error(
                  "checkin intake journal: could not remove fence file: #{inspect(rm_reason)}"
                )

                {:reply, {:error, {:fence_remove_failed, rm_reason}}, state}
            end

          {:error, mark_reason} ->
            state = fence(state, {:mark_after_clear_fence, mark_reason})
            {:stop, {:clear_fence_failed, mark_reason}, {:error, mark_reason}, state}
        end

      {:error, rewrite_reason, state} ->
        {:stop, {:clear_fence_failed, rewrite_reason}, {:error, rewrite_reason}, state}
    end
  end

  defp damaged_copy_present?(state) do
    not is_nil(state.damaged_copy) or damaged_copy_on_disk?(state)
  end

  defp damaged_copy_on_disk?(state) do
    prefix = Path.basename(state.path) <> ".damaged-"

    case File.ls(state.dir) do
      {:ok, names} -> Enum.any?(names, &String.starts_with?(&1, prefix))
      {:error, _} -> false
    end
  end

  defp remove_fence(state) do
    with :ok <- rm_if_exists(fence_path(state)),
         :ok <- sync_dir(state.dir) do
      :ok
    end
  end

  defp rm_if_exists(path) do
    case File.rm(path) do
      :ok -> :ok
      {:error, :enoent} -> :ok
      {:error, reason} -> {:error, reason}
    end
  end

  defp sanitize_reason(reason) when is_binary(reason) do
    reason
    |> String.replace(~r/[\r\n\x00-\x1f\x7f]+/, " ")
    |> String.trim()
    |> case do
      "" ->
        "operator_request"

      text when byte_size(text) <= @max_clear_fence_reason_bytes ->
        text

      text ->
        text
        |> binary_part(0, @max_clear_fence_reason_bytes)
        |> String.replace_invalid("")
    end
  end

  defp sanitize_reason(_), do: "operator_request"

  @impl true
  def handle_info(:flush, state) do
    case flush(state) do
      %{broken: nil} = state -> {:noreply, state}
      %{broken: reason} = state -> {:stop, {:sync_failed, reason}, state}
    end
  end

  def handle_info({:DOWN, ref, :process, pid, _reason}, %{subscriber: {pid, ref}} = state) do
    {:noreply, %{state | subscriber: nil}}
  end

  # The helper holding the directory lock went away, so this process can
  # no longer claim to be the only writer.
  def handle_info({port, {:exit_status, status}}, %{lock_port: port} = state) do
    {:stop, {:lock_lost, status}, %{state | lock_port: nil}}
  end

  def handle_info({:EXIT, port, reason}, %{lock_port: port} = state) do
    {:stop, {:lock_lost, reason}, %{state | lock_port: nil}}
  end

  def handle_info(_other, state), do: {:noreply, state}

  # Without the lock another process may own the files by now. Nothing more
  # is written, the mark above all, and callers still waiting get no
  # success: they see this process exit.
  @impl true
  def terminate(_reason, %{lock_port: nil}), do: :ok

  def terminate(_reason, state) do
    if state.log do
      _ = flush(state)
      _ = :disk_log.close(state.log)
    end

    if state.mark_io, do: :file.close(state.mark_io)
    UnixSocket.release_lifetime_lock(state.lock_port)

    :ok
  end

  defp read(:pending, state), do: pending_items(state)

  defp read(:parked, state) do
    state.parked
    |> Enum.sort_by(&elem(&1, 0))
    |> Enum.map(fn {_, %{item: item, reason: reason, at: at}} ->
      %{item: item, reason: reason, parked_at: at}
    end)
  end

  defp read(:stats, state) do
    # By arrival time, not ordinal: a released item keeps its time and takes
    # a new ordinal.
    oldest_pending =
      state.pending
      |> Enum.map(fn {_ordinal, item} -> item.received_at end)
      |> Enum.min(DateTime, fn -> nil end)

    oldest_parked =
      state.parked
      |> Enum.map(fn {_ordinal, %{at: at}} -> at end)
      |> Enum.min(DateTime, fn -> nil end)

    %{
      pending: map_size(state.pending),
      settled_held: Enum.count(state.index, fn {_, e} -> e.settled? == true end),
      replaced_held: state.replaced,
      parked: map_size(state.parked),
      bytes: state.bytes,
      max_bytes: state.max_bytes,
      reserve_bytes: state.reserve_bytes,
      oldest_pending_at: oldest_pending,
      oldest_parked_at: oldest_parked,
      integrity: state.integrity,
      repaired: state.repaired,
      damaged_copy: state.damaged_copy,
      damaged_copy_kept: damaged_copy_present?(state)
    }
  end

  defp build_export(state, opts) do
    limit =
      case Keyword.get(opts, :limit, @default_export_limit) do
        n when is_integer(n) and n > 0 -> min(n, @max_export_limit)
        _ -> @default_export_limit
      end

    max_bytes =
      case Keyword.get(opts, :max_bytes, @default_max_export_bytes) do
        n when is_integer(n) and n > 0 -> n
        _ -> @default_max_export_bytes
      end

    after_ordinal =
      case Keyword.get(opts, :after_ordinal, 0) do
        n when is_integer(n) and n >= 0 -> n
        _ -> 0
      end

    status_filter =
      case Keyword.get(opts, :status, :all) do
        s when s in [:all, :pending, :parked] -> s
        _ -> :all
      end

    # Sort lightweight {ordinal, kind} pairs first so skipped entries never
    # allocate export maps or traverse payloads.
    pending_keys =
      if status_filter in [:all, :pending] do
        for {ordinal, _} <- state.pending, ordinal > after_ordinal, do: {ordinal, :pending}
      else
        []
      end

    parked_keys =
      if status_filter in [:all, :parked] do
        for {ordinal, _} <- state.parked, ordinal > after_ordinal, do: {ordinal, :parked}
      else
        []
      end

    ordered = Enum.sort_by(pending_keys ++ parked_keys, &elem(&1, 0))
    {entries, has_more} = take_export_page(ordered, state, limit, max_bytes)

    next_after_ordinal =
      if has_more and entries != [],
        do: List.last(entries).item.ordinal,
        else: nil

    %{
      entries: entries,
      total_pending: map_size(state.pending),
      total_parked: map_size(state.parked),
      has_more: has_more,
      next_after_ordinal: next_after_ordinal,
      integrity: state.integrity,
      damaged_copy: state.damaged_copy,
      damaged_copy_kept: damaged_copy_present?(state)
    }
  end

  defp take_export_page(ordered, state, limit, max_bytes) do
    do_take_export_page(ordered, state, limit, max_bytes, 0, 0, [])
  end

  defp do_take_export_page([], _state, _limit, _max_bytes, _count, _acc_bytes, acc),
    do: {Enum.reverse(acc), false}

  defp do_take_export_page(_rest, _state, limit, _max_bytes, count, _acc_bytes, acc)
       when count >= limit,
       do: {Enum.reverse(acc), true}

  defp do_take_export_page([{ordinal, kind} | rest], state, limit, max_bytes, count, acc_bytes, acc) do
    entry = fetch_export_entry(state, ordinal, kind)
    entry_bytes = :erlang.external_size(entry.item)

    if count > 0 and acc_bytes + entry_bytes > max_bytes do
      {Enum.reverse(acc), true}
    else
      do_take_export_page(
        rest,
        state,
        limit,
        max_bytes,
        count + 1,
        acc_bytes + entry_bytes,
        [entry | acc]
      )
    end
  end

  defp fetch_export_entry(state, ordinal, :pending) do
    %{status: :pending, item: Map.fetch!(state.pending, ordinal), reason: nil, parked_at: nil}
  end

  defp fetch_export_entry(state, ordinal, :parked) do
    %{item: item, reason: reason, at: at} = Map.fetch!(state.parked, ordinal)
    %{status: :parked, item: item, reason: reason, parked_at: at}
  end

  defp pending_items(state) do
    state.pending |> Enum.sort_by(fn {ordinal, _} -> ordinal end) |> Enum.map(&elem(&1, 1))
  end

  # A crash report prints the state and the last message. Both can hold
  # check-in payloads, so neither is printed.
  @impl true
  def format_status(status) do
    status
    |> Map.replace(:message, :redacted)
    |> Map.replace_lazy(:reason, &redact_reason/1)
    |> Map.replace(:log, [])
    |> Map.update(:state, nil, fn
      %{pending: pending, integrity: integrity, path: path} ->
        %{pending: map_size(pending), integrity: integrity, path: path}

      other ->
        other
    end)
  end

  # The exit reason of a crash carries a stacktrace, and the top frame of
  # a clause error holds the arguments, which can be an item. Only the
  # kind of the reason is printed.
  defp redact_reason(reason) when is_atom(reason), do: reason
  defp redact_reason({%module{}, stack}) when is_list(stack), do: {module, :redacted}
  defp redact_reason({kind, _detail}) when is_atom(kind), do: {kind, :redacted}
  defp redact_reason(_reason), do: :redacted

  # ── Group commit ──────────────────────────────────────────────────────

  # Callers are answered only after the sync. Requests that arrive while
  # one is pending share the next sync. `undo` says how to take the record
  # back out of memory if that sync fails.
  defp await_flush(state, from, reply, undo, announce \\ nil) do
    unless state.flush_scheduled, do: send(self(), :flush)

    %{
      state
      | waiting: [{from, reply, undo, announce} | state.waiting],
        flush_scheduled: true
    }
  end

  # An answer that describes what is already held. The record it refers to
  # may still be waiting for its sync; the answer then waits for the same
  # one, and fails with it.
  defp reply_after_sync(%{waiting: []} = state, _from, reply), do: {:reply, reply, state}
  defp reply_after_sync(state, from, reply), do: {:noreply, await_flush(state, from, reply, nil)}

  defp flush(%{waiting: []} = state), do: %{state | flush_scheduled: false}

  defp flush(state) do
    waiting = state.waiting
    state = %{state | waiting: [], flush_scheduled: false}

    result =
      with :ok <- :disk_log.sync(state.log) do
        write_mark(state, state.next_n - 1)
      end

    case result do
      {:ok, state} ->
        for {from, reply, _undo, announce} <- Enum.reverse(waiting) do
          announce(state, announce)
          GenServer.reply(from, reply)
        end

        state

      {:error, reason} ->
        # Not confirmed on disk. The callers are told so, the journal is
        # fenced so that new items are refused until an operator has
        # looked, and the process then stops (see the callers of this
        # function). Memory and the file may no longer agree: a record can
        # be in the file although its caller was told it failed. The next
        # start reads the file, and the file is the truth.
        Logger.error("checkin intake journal: sync failed: #{inspect(reason)}")

        for {from, _reply, _undo, _announce} <- Enum.reverse(waiting),
            do: GenServer.reply(from, {:error, {:sync_failed, reason}})

        # Newest first, so that each record is taken back out on top of
        # the state it was written onto.
        state = Enum.reduce(waiting, state, fn {_, _, undo, _}, st -> undo(st, undo) end)
        %{fence(state, {:sync_failed, reason}) | broken: reason}
    end
  end

  # Tells the subscriber about a newly stored item, once it is synced. An
  # item settled in the same batch has nothing left to deliver.
  defp announce(%{subscriber: {pid, _ref}} = state, %{ordinal: ordinal} = item)
       when is_map_key(state.pending, ordinal),
       do: send(pid, {:checkin_intake_accepted, item})

  defp announce(_state, _nothing), do: :ok

  defp undo(state, nil), do: state

  defp undo(state, {:append, item}) do
    %{
      state
      | index: Map.delete(state.index, item.id),
        pending: Map.delete(state.pending, item.ordinal)
    }
  end

  # Puts an item back exactly as it was before a settlement or release.
  defp undo(state, {:restore, {id, entry, pending_item, parked_entry}}) do
    put_or_delete = fn map, value ->
      if value, do: Map.put(map, entry.ordinal, value), else: Map.delete(map, entry.ordinal)
    end

    %{
      state
      | index: Map.put(state.index, id, entry),
        pending: put_or_delete.(state.pending, pending_item),
        parked: put_or_delete.(state.parked, parked_entry)
    }
  end

  defp undo(state, {:unrelease, id, entry, parked, new_ordinal}) do
    %{
      state
      | index: Map.put(state.index, id, entry),
        replaced: state.replaced - 1,
        pending: Map.delete(state.pending, new_ordinal),
        parked: Map.put(state.parked, entry.ordinal, parked)
    }
  end

  # What a settlement does to memory, for a new record and for replay
  # alike. Parking keeps the payload; any other outcome lets it go.
  defp apply_outcome(state, id, entry, {:parked, reason}, at) do
    item = Map.get(state.pending, entry.ordinal) || get_in(state.parked, [entry.ordinal, :item])

    %{
      state
      | index: Map.put(state.index, id, %{entry | settled?: :parked}),
        pending: Map.delete(state.pending, entry.ordinal),
        parked: Map.put(state.parked, entry.ordinal, %{item: item, reason: reason, at: at})
    }
  end

  defp apply_outcome(state, id, entry, _outcome, _at) do
    %{
      state
      | index: Map.put(state.index, id, %{entry | settled?: true}),
        pending: Map.delete(state.pending, entry.ordinal),
        parked: Map.delete(state.parked, entry.ordinal)
    }
  end

  # ── The fence ────────────────────────────────────────────────────────

  # Once a gap has been seen it is written down in its own file. Later
  # records would otherwise carry the numbering and the mark past the gap,
  # and the next start would read the journal as healthy.
  defp fence_path(state), do: Path.join(state.dir, "checkin-intake.fenced")

  defp fence(state, reason) do
    path = fence_path(state)

    if not File.exists?(path) do
      body = "#{DateTime.to_iso8601(DateTime.utc_now())} #{inspect(reason)}\n"

      with {:ok, io} <- :file.open(path, [:write, :binary, :raw]),
           :ok <- :file.write(io, body),
           :ok <- :file.sync(io),
           :ok <- :file.close(io),
           :ok <- File.chmod(path, 0o600),
           :ok <- sync_dir(state.dir) do
        %{state | integrity: :gap}
      else
        error ->
          Logger.error(
            "checkin intake journal: could not write the fence file: #{inspect(error)}"
          )

          %{state | integrity: :gap, fence_recorded: false}
      end
    else
      %{state | integrity: :gap}
    end
  end

  # ── The mark ──────────────────────────────────────────────────────────

  # A second small file records the highest record number that has been
  # synced and is about to be acknowledged. Record numbers alone cannot
  # show that the last acknowledged records are missing, because what is
  # left still counts up without a gap; a mark higher than the last
  # readable record can.
  #
  # Two fixed slots are written in turn, each with a checksum, so that a
  # write cut short spoils one slot and leaves the previous mark readable.

  @mark_slot_bytes 12

  defp open_mark(state) do
    existed? = File.exists?(state.mark_path)

    with {:ok, io} <- :file.open(state.mark_path, [:read, :write, :binary, :raw]),
         :ok <- File.chmod(state.mark_path, 0o600),
         :ok <- if(existed?, do: :ok, else: sync_dir(state.dir)),
         # A mark that is missing beside a journal that is there is judged
         # like one that is empty.
         {:ok, mark, slot} <- read_mark(io, existed? or File.exists?(state.path)) do
      {:ok, %{state | mark_io: io, mark: mark, mark_slot: slot}}
    end
  end

  # Returns the highest valid mark and the slot to write next. A mark file
  # that exists with content but has no valid slot cannot vouch for
  # anything; that is reported as the highest possible mark, which fences
  # the journal.
  defp read_mark(io, existed?) do
    case :file.pread(io, 0, 2 * @mark_slot_bytes) do
      :eof when existed? ->
        # A mark file that was there already and is empty. Whether that is
        # damage depends on whether the journal holds anything a mark
        # should have vouched for; `replay/2` decides.
        {:ok, :empty, 0}

      :eof ->
        {:ok, 0, 0}

      {:ok, data} ->
        slots =
          for {slot, offset} <- [{0, 0}, {1, @mark_slot_bytes}],
              byte_size(data) >= offset + @mark_slot_bytes,
              <<n::unsigned-64, crc::unsigned-32>> = binary_part(data, offset, @mark_slot_bytes),
              crc == :erlang.crc32(<<n::unsigned-64>>),
              do: {n, slot}

        case Enum.max(slots, fn -> nil end) do
          {n, slot} -> {:ok, n, 1 - slot}
          nil when existed? -> {:ok, :unreadable, 0}
          nil -> {:ok, 0, 0}
        end

      {:error, reason} ->
        {:error, {:mark_unreadable, reason}}
    end
  end

  defp write_mark(state, n) do
    data = <<n::unsigned-64, :erlang.crc32(<<n::unsigned-64>>)::unsigned-32>>

    with :ok <- :file.pwrite(state.mark_io, state.mark_slot * @mark_slot_bytes, data),
         :ok <- :file.sync(state.mark_io) do
      {:ok, %{state | mark_slot: 1 - state.mark_slot, mark: n}}
    else
      {:error, reason} -> {:error, {:mark_write_failed, reason}}
    end
  end

  # Rewrites both slots with `n` so a previously unreadable or half-corrupted
  # mark file is completely valid after operator fence clearing.
  defp reset_mark(state, n) do
    data = <<n::unsigned-64, :erlang.crc32(<<n::unsigned-64>>)::unsigned-32>>

    with :ok <- :file.pwrite(state.mark_io, 0, data),
         :ok <- :file.sync(state.mark_io),
         :ok <- :file.pwrite(state.mark_io, @mark_slot_bytes, data),
         :ok <- :file.sync(state.mark_io) do
      {:ok, %{state | mark_slot: 0, mark: n}}
    else
      {:error, reason} -> {:error, {:mark_write_failed, reason}}
    end
  end

  # ── Append checks ─────────────────────────────────────────────────────

  @required [:id, :key, :queue_key, :digest, :payload]

  defp validate(attrs) when is_map(attrs) do
    missing = Enum.reject(@required, &Map.has_key?(attrs, &1))

    cond do
      missing != [] ->
        {:error, {:missing, missing}}

      not Enum.all?(@field_limits, fn {field, limit} ->
        bounded_binary?(Map.get(attrs, field), limit)
      end) ->
        {:error, :invalid_field}

      true ->
        {:ok, attrs}
    end
  end

  defp validate(_), do: {:error, :invalid_item}

  defp bounded_binary?(v, limit), do: is_binary(v) and v != "" and byte_size(v) <= limit

  defp lookup(state, attrs) do
    case Map.fetch(state.index, attrs.id) do
      :error ->
        :new

      {:ok, %{digest: digest} = entry} when digest == attrs.digest ->
        {:duplicate, entry}

      {:ok, _} ->
        {:error, :id_conflict}
    end
  end

  defp validate_bounds(max_bytes, reserve_bytes) do
    cond do
      not (is_integer(max_bytes) and max_bytes > 0) ->
        {:error, {:invalid_bounds, :max_bytes}}

      not (is_integer(reserve_bytes) and reserve_bytes >= 0) ->
        {:error, {:invalid_bounds, :reserve_bytes}}

      max_bytes - reserve_bytes < @min_usable_bytes ->
        {:error, {:invalid_bounds, :reserve_exceeds_max_bytes}}

      true ->
        :ok
    end
  end

  defp check_not_draining(%{draining: true}), do: {:error, :draining}

  defp check_not_draining(%{draining_fn: fun}) when is_function(fun, 0) do
    if fun.() == true, do: {:error, :draining}, else: :ok
  end

  defp check_not_draining(_), do: :ok

  defp check_integrity(%{integrity: :ok}), do: :ok
  defp check_integrity(_), do: {:error, :integrity}

  defp check_room(state, record) do
    # Exact serialized bytes of this record (matches `:disk_log` on-disk
    # framing), plus room for the settlement of it and of everything already
    # held, so that a full journal can always be drained even under high
    # entry counts and worst-case 256-byte settlement details.
    needed = record_bytes(record)
    # Each held item may yet be parked and then given a final outcome:
    # two settlement records. A parked item has one of those behind it,
    # but reserving two for it as well keeps the sum simple and safe.
    # Releasing and parking the same item over and over is not reserved
    # for; it runs into the bound, and compaction folds that history away.
    held = map_size(state.pending) + map_size(state.parked)
    settlements = (held + 1) * 2 * @settlement_bytes

    if state.bytes + needed + settlements > state.max_bytes - state.reserve_bytes do
      {:error, :full}
    else
      :ok
    end
  end

  # Admission reserves room for every settlement, so this only refuses
  # when records have piled up some other way, such as settlements retried
  # against a sync that keeps failing.
  defp check_settlement_room(state, record) do
    if state.bytes + record_bytes(record) > state.max_bytes, do: {:error, :full}, else: :ok
  end

  defp validate_outcome({tag, detail})
       when tag in [:delivered, :accepted_unassessed, :refused, :parked] and is_binary(detail) and
              byte_size(detail) <= @max_outcome_detail_bytes,
       do: :ok

  defp validate_outcome(_), do: {:error, :invalid_outcome}

  # ── Open, repair, load ────────────────────────────────────────────────

  defp prepare_dir(dir) do
    dir = Path.expand(dir)
    created = missing_components(dir, [])

    with :ok <- File.mkdir_p(dir),
         :ok <- File.chmod(dir, 0o700) do
      # A directory made just now exists durably only once its parent has
      # been synced.
      Enum.reduce_while(created, :ok, fn path, :ok ->
        case sync_dir(Path.dirname(path)) do
          :ok -> {:cont, :ok}
          {:error, reason} -> {:halt, {:error, {:dir_sync_failed, reason}}}
        end
      end)
    end
  end

  # The directories that `mkdir_p` is about to create, outermost first.
  defp missing_components(path, acc) do
    if File.exists?(path) or Path.dirname(path) == path do
      acc
    else
      missing_components(Path.dirname(path), [path | acc])
    end
  end

  # Loading is done by this module, not by `:disk_log`'s own repair, so
  # that the damaged file can be kept and so that a file that was closed
  # cleanly but is unreadable in places is handled the same way as one
  # that was not closed.
  # One writer per directory. Two would hand out the same record numbers
  # and ordinals. The lock is a kernel `flock` held by a helper for this
  # process's lifetime; a previous owner that has just died may take a
  # moment to let go, so a busy lock is retried briefly.
  defp acquire_ownership(dir, tries) do
    case UnixSocket.acquire_lifetime_lock(Path.join(dir, "checkin-intake.lock")) do
      {:ok, port} ->
        {:ok, port}

      {:error, :eaddrinuse} when tries > 0 ->
        Process.sleep(50)
        acquire_ownership(dir, tries - 1)

      {:error, :eaddrinuse} ->
        {:error, :already_owned}

      {:error, reason} ->
        {:error, {:lock_failed, reason}}
    end
  end

  # `:disk_log` runs a log in a process of its own, which closes it some
  # time after a killed owner is gone. Opening the name before that would
  # join the old log, and read as a clean file one that is not.
  defp await_log_closed(path, tries) do
    case :disk_log.info(log_name(path, :read_write)) do
      {:error, :no_such_log} ->
        :ok

      _open when tries > 0 ->
        Process.sleep(20)
        await_log_closed(path, tries - 1)

      _open ->
        {:error, :log_still_open}
    end
  end

  # A new or renamed file is only as durable as its directory entry.
  defp sync_dir(dir) do
    with {:ok, io} <- :file.open(dir, [:read, :raw, :directory]) do
      result = :file.sync(io)
      _ = :file.close(io)
      result
    end
  end

  defp sync_file(path) do
    with {:ok, io} <- :file.open(path, [:read, :write, :raw]) do
      result = :file.sync(io)
      _ = :file.close(io)
      result
    end
  end

  defp open_and_load(state) do
    if File.exists?(state.path) do
      with {:ok, records, badbytes} <- read_file(state.path),
           {:ok, clean?} <- closed_cleanly?(state.path) do
        if clean? and badbytes == 0 do
          with {:ok, log} <- open_log(state.path, :read_write, false) do
            finish_open(%{state | log: log}, records)
          end
        else
          rebuild(state, records)
        end
      end
    else
      with {:ok, log} <- open_log(state.path, :read_write, false) do
        finish_open(%{state | log: log}, [])
      end
    end
  end

  # Read-only opens never repair, and their chunks report unreadable
  # bytes instead of failing.
  defp read_file(path) do
    with {:ok, log} <- open_log(path, :read_only, false) do
      result = read_all(log, :start, [], 0)
      _ = :disk_log.close(log)
      result
    end
  end

  defp read_all(log, cont, acc, bad) do
    case :disk_log.chunk(log, cont) do
      :eof -> {:ok, Enum.reverse(acc), bad}
      {:error, reason} -> {:error, reason}
      {cont, terms} -> read_all(log, cont, Enum.reverse(terms) ++ acc, bad)
      {cont, terms, badbytes} -> read_all(log, cont, Enum.reverse(terms) ++ acc, bad + badbytes)
    end
  end

  defp closed_cleanly?(path) do
    case open_log(path, :read_write, false) do
      {:ok, log} ->
        _ = :disk_log.close(log)
        {:ok, true}

      {:error, {:need_repair, log}} ->
        _ = :disk_log.close(log)
        {:ok, false}

      {:error, reason} ->
        {:error, reason}
    end
  end

  # Keeps the file as found, then writes a fresh one holding every record
  # that could be read, with its original number, and puts it in place.
  defp rebuild(state, records) do
    copy = state.path <> ".damaged-" <> Integer.to_string(System.os_time(:millisecond))
    tmp = state.path <> ".rebuild"
    _ = File.rm(tmp)
    known = Enum.filter(records, &known_record?/1)

    # A gap is written down before the damaged file is replaced: the
    # replacement holds only what could be read, and a stop right after the
    # rename would leave it reading as healthy.
    with :ok <- record_gap(%{state | repaired: true}, records),
         {:ok, _} <- File.copy(state.path, copy),
         :ok <- File.chmod(copy, 0o600),
         :ok <- sync_file(copy),
         {:ok, tmp_log} <- open_log(tmp, :read_write, false),
         :ok <- File.chmod(tmp, 0o600),
         :ok <- log_terms(tmp_log, known),
         :ok <- :disk_log.sync(tmp_log),
         :ok <- :disk_log.close(tmp_log),
         :ok <- File.rename(tmp, state.path),
         :ok <- sync_dir(state.dir),
         {:ok, log} <- open_log(state.path, :read_write, false) do
      state = %{state | log: log, repaired: true, damaged_copy: copy}
      # An unknown record is one this code cannot account for.
      finish_open(state, records)
    end
  end

  defp record_gap(state, records) do
    case replay(state, records) do
      %{integrity: :gap} = judged ->
        if fence(judged, :found_at_open).fence_recorded,
          do: :ok,
          else: {:error, :fence_not_recorded}

      _healthy ->
        :ok
    end
  end

  defp log_terms(_log, []), do: :ok
  defp log_terms(log, terms), do: :disk_log.log_terms(log, terms)

  defp log_name(path, mode), do: {__MODULE__, path, mode}

  defp open_log(path, mode, repair) do
    :disk_log.open(
      name: log_name(path, mode),
      file: String.to_charlist(path),
      type: :halt,
      format: :internal,
      mode: mode,
      repair: repair
    )
  end

  defp finish_open(state, records) do
    with :ok <- File.chmod(state.path, 0o600) do
      state = replay(%{state | bytes: file_bytes(state.path)}, records)

      # A gap is written down before anything else is written. A base
      # record written first would number the journal past the old mark,
      # and a stop just then would leave it reading as healthy.
      state = if state.integrity == :gap, do: fence(state, :found_at_open), else: state

      cond do
        not state.fence_recorded ->
          # A journal that starts with a gap it cannot write down does not
          # start: a later restart could read it as healthy.
          {:error, :fence_not_recorded}

        state.integrity == :gap ->
          Logger.error(
            "checkin intake journal: acknowledged records are missing; " <>
              "refusing new items. Damaged copy: #{inspect(state.damaged_copy)}"
          )

          ensure_base(state, records)

        state.repaired ->
          # An unclean stop that lost nothing acknowledged: the copy has
          # no further use.
          _ = File.rm(state.damaged_copy)
          start_healthy(%{state | damaged_copy: nil}, records)

        true ->
          start_healthy(state, records)
      end
    end
  end

  # A healthy journal starts with its mark at its last record. The mark
  # can be behind after a stop between a compaction's rename and its own
  # mark write, and a stale mark would not notice a later loss.
  defp refresh_mark(state), do: write_mark(state, state.next_n - 1)

  defp start_healthy(state, records) do
    with {:ok, state} <- ensure_base(state, records), do: refresh_mark(state)
  end

  defp ensure_base(state, []) do
    with {:ok, state} <- write_base(state),
         :ok <- sync_dir(state.dir),
         do: {:ok, state}
  end

  defp ensure_base(state, _records), do: {:ok, state}

  defp write_base(state) do
    record = {:v1, :base, state.next_n, state.next_ordinal}

    with :ok <- :disk_log.log(state.log, record),
         :ok <- :disk_log.sync(state.log) do
      {:ok, %{state | next_n: state.next_n + 1, bytes: state.bytes + record_bytes(record)}}
    end
  end

  # Rebuilds memory from the records and checks that record numbers run
  # without a gap.
  defp replay(state, records) do
    {state, last_n, gap?} =
      Enum.reduce(records, {state, nil, false}, fn record, {st, last_n, gap?} ->
        if known_record?(record) do
          n = record_number(record)

          gap? =
            gap? or (last_n != nil and n != last_n + 1) or (last_n == nil and not base?(record))

          {apply_record(st, record), n, gap?}
        else
          {st, last_n, true}
        end
      end)

    # A file that had to be rebuilt and yielded nothing has lost its base
    # record, and with it the arrival high-water mark. The exception is a
    # journal whose mark has never been written: nothing was ever
    # acknowledged from it, so it is a first start that was cut short, and
    # it starts again as new.
    gap? = gap? or (records == [] and state.repaired and state.mark not in [:empty, 0])

    # Records the mark vouches for must all be readable.
    gap? =
      gap? or
        case state.mark do
          :unreadable -> true
          # Every acknowledgement writes the mark first, so an empty mark
          # beside a journal with anything past its first base record is
          # damage. A later base record is the work of a compaction.
          :empty -> Enum.any?(records, &(known_record?(&1) and not first_base?(&1)))
          mark -> mark > (last_n || 0)
        end

    # A fence written earlier holds until an operator removes it.
    gap? = gap? or File.exists?(fence_path(state))

    # Never reuse a number the mark has vouched for.
    highest = max(last_n || 0, if(is_integer(state.mark), do: state.mark, else: 0))
    next_n = if highest > 0, do: highest + 1, else: state.next_n
    %{state | next_n: next_n, integrity: if(gap?, do: :gap, else: :ok)}
  end

  defp known_record?({:v1, :base, n, o}) when is_integer(n) and is_integer(o), do: true

  defp known_record?({:v1, :accept, n, %{id: _, ordinal: _, digest: _}}) when is_integer(n),
    do: true

  defp known_record?({:v1, :settle, n, _, {tag, detail}, _})
       when is_integer(n) and is_atom(tag) and is_binary(detail),
       do: true

  defp known_record?({:v1, :release, n, _, o, _}) when is_integer(n) and is_integer(o), do: true
  defp known_record?(_), do: false

  defp base?({:v1, :base, _, _}), do: true
  defp base?(_), do: false

  defp first_base?({:v1, :base, n, _}), do: n == 1
  defp first_base?(_), do: false

  defp record_number({:v1, :base, n, _}), do: n
  defp record_number({:v1, :accept, n, _}), do: n
  defp record_number({:v1, :settle, n, _, _, _}), do: n
  defp record_number({:v1, :release, n, _, _, _}), do: n

  defp apply_record(state, {:v1, :base, _n, next_ordinal}) do
    %{state | next_ordinal: max(state.next_ordinal, next_ordinal)}
  end

  defp apply_record(state, {:v1, :accept, _n, item}) do
    # An id accepted while it is parked was sent again: the new arrival
    # takes the parked one's place.
    {parked, replaced} =
      case Map.fetch(state.index, item.id) do
        {:ok, %{settled?: :parked, ordinal: ordinal}} ->
          {Map.delete(state.parked, ordinal), state.replaced + 1}

        _new ->
          {state.parked, state.replaced}
      end

    %{
      state
      | next_ordinal: max(state.next_ordinal, item.ordinal + 1),
        parked: parked,
        replaced: replaced,
        index:
          Map.put(state.index, item.id, %{
            ordinal: item.ordinal,
            digest: item.digest,
            settled?: false
          }),
        pending: Map.put(state.pending, item.ordinal, item)
    }
  end

  defp apply_record(state, {:v1, :settle, _n, id, outcome, at}) do
    case Map.fetch(state.index, id) do
      {:ok, entry} ->
        apply_outcome(state, id, entry, outcome, at)

      :error ->
        # A settlement whose item was compacted away or lost. Nothing to do.
        state
    end
  end

  defp apply_record(state, {:v1, :release, _n, id, new_ordinal, _at}) do
    with {:ok, %{settled?: :parked} = entry} <- Map.fetch(state.index, id),
         {:ok, %{item: item}} <- Map.fetch(state.parked, entry.ordinal) do
      %{
        state
        | next_ordinal: max(state.next_ordinal, new_ordinal + 1),
          replaced: state.replaced + 1,
          index: Map.put(state.index, id, %{entry | settled?: false, ordinal: new_ordinal}),
          parked: Map.delete(state.parked, entry.ordinal),
          pending: Map.put(state.pending, new_ordinal, %{item | ordinal: new_ordinal})
      }
    else
      _ -> state
    end
  end

  # ── Compaction ────────────────────────────────────────────────────────

  # Writes a replacement holding the arrival high-water mark and every
  # unsettled item, syncs it, and renames it over the journal. A stop
  # before the rename leaves the old file; a stop after it leaves the new
  # one. Both hold every unsettled item. A settlement lost this way means a
  # redelivery, which the receiver's idempotency key absorbs.
  defp do_compact(state) do
    case rewrite_clean(state) do
      {:ok, state} ->
        case write_mark(state, state.next_n - 1) do
          {:ok, state} -> {:ok, state}
          {:error, reason} -> {:error, reason, fence(state, {:mark_after_compaction, reason})}
        end

      {:error, reason, state} ->
        Logger.error("checkin intake journal: compaction failed: #{inspect(reason)}")
        {:error, reason, state}
    end
  end

  defp rewrite_clean(state) do
    tmp = state.path <> ".compact"
    _ = File.rm(tmp)
    # Pending items are kept, and so are parked ones, each followed by the
    # record that parked it. Only items with a final outcome are dropped.
    kept =
      Enum.map(state.pending, fn {ordinal, item} -> {ordinal, item, nil} end) ++
        Enum.map(state.parked, fn {ordinal, parked} -> {ordinal, parked.item, parked} end)

    kept = Enum.sort_by(kept, &elem(&1, 0))

    # Record numbers carry on from the old file. Whichever file is in
    # place after a stop, its last record number is at least the mark.
    base_n = state.next_n

    {body, _next} =
      Enum.flat_map_reduce(kept, base_n + 1, fn
        {_ordinal, item, nil}, n ->
          {[{:v1, :accept, n, item}], n + 1}

        {_ordinal, item, parked}, n ->
          {[
             {:v1, :accept, n, item},
             {:v1, :settle, n + 1, item.id, {:parked, parked.reason}, parked.at}
           ], n + 2}
      end)

    records = [{:v1, :base, base_n, state.next_ordinal} | body]

    with {:ok, tmp_log} <- open_log(tmp, :read_write, false),
         :ok <- File.chmod(tmp, 0o600),
         :ok <- :disk_log.log_terms(tmp_log, records),
         :ok <- :disk_log.sync(tmp_log),
         :ok <- :disk_log.close(tmp_log),
         :ok <- :disk_log.close(state.log),
         :ok <- File.rename(tmp, state.path),
         :ok <- sync_dir(state.dir),
         {:ok, log} <- open_log(state.path, :read_write, false) do
      index =
        Map.new(kept, fn {_ordinal, item, parked} ->
          {item.id,
           %{
             ordinal: item.ordinal,
             digest: item.digest,
             settled?: if(parked, do: :parked, else: false)
           }}
        end)

      {:ok,
       %{
         state
         | log: log,
           next_n: base_n + length(records),
           index: index,
           replaced: 0,
           bytes: file_bytes(state.path)
       }}
    else
      error ->
        reason =
          case error do
            {:error, r} -> r
            other -> other
          end

        {:error, reason, state}
    end
  end

  # The owner keeps its own count: the file's size when opened, plus an
  # estimate for each record written since. It is a bound, not an audit.
  defp file_bytes(path) do
    case File.stat(path) do
      {:ok, %{size: size}} -> size
      _ -> 0
    end
  end

  defp record_bytes(record) do
    size = :erlang.external_size(record)

    header =
      if size >= @disk_log_big_term_threshold,
        do: @disk_log_big_header_bytes,
        else: @disk_log_small_header_bytes

    size + header
  end
end
