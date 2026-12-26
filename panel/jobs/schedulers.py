"""Background schedulers, watchdogs and thread bootstrap (extracted from app.py).

Data-fetcher loop, snapshot reader, DB/Telegram backup scheduler, health
watchdog, usage-snapshot rollup worker (+ its legacy-table data migration),
pulse scheduler, and the role-aware ``ensure_background_threads_started``.
"""
import concurrent.futures
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import and_, inspect, or_, text

from panel.adapters.xui import persist_detected_panel_type, server_is_v3
from panel.core import fetch_sequence, memory_probe, panel_limits, refresh_policy, snapshot_model
from panel.core.redis_client import (
    GLOBAL_REFRESH_LOCK,
    GLOBAL_SERVER_DATA,
    fetch_guard,
    get_server_revision,
    load_snapshot_from_redis,
    publish_snapshot_to_redis,
    redis_enabled,
)
from panel.extensions import db
from panel.jobs.messaging import (
    _notification_bot_for_reseller,
    depletion_event_worker,
    sms_bot_worker,
    sms_status_worker,
    telegram_announcement_worker,
    telegram_depletion_worker,
    whatsapp_bot_worker,
)
from panel.services import depletion_pipeline, telemetry_state
from panel.services.lifecycle import invalidation_outbox_worker
from panel.jobs.refresh import (
    _apply_client_fences,
    _backoff_get,
    _backoff_record_failure,
    _backoff_record_success,
    _backoff_should_skip,
    _block_signature,
    _check_server_reachable,
    _fetch_and_update_server_data_inner,
    _recompute_cached_client,
    _recompute_global_stats_from_server_statuses,
    _set_snap_progress,
    fetch_and_update_server_data,
    refresh_queue_worker,
)
from panel.models import (
    Admin,
    HealthLog,
    PulseRun,
    PulseTemplate,
    Server,
    SystemMigration,
    SystemSetting,
    UsageCounterState,
    UsageDaily,
    UsageHourly,
    get_pulse_settings,
)
from panel.services.usage_intelligence import record_inferred_reset
from panel.services.backup import (
    TELEGRAM_BACKUP_DEFAULT_INTERVAL_MINUTES,
    TELEGRAM_BACKUP_MAX_INTERVAL_MINUTES,
    _create_database_backup_file,
    _get_system_setting_value,
    _parse_int,
    _parse_iso_datetime,
    _run_telegram_backup,
    _set_system_setting_value,
)

BACKGROUND_THREADS_STARTED = False

def _run_snapshot_with_progress():
    """Background thread: fetch servers one-by-one with progress, then snapshot."""
    from app import _get_panel_ui_lang, app, fetch_worker, get_server_password, process_inbounds  # deferred: app-level helper, avoids circular import
    global _SNAPSHOT_PROGRESS
    is_fa = False
    try:
        with app.app_context():
            is_fa = _get_panel_ui_lang() == 'fa'
    except Exception:
        pass

    def _msg(en, fa):
        return fa if is_fa else en

    try:
        with app.app_context():
            servers = Server.query.filter_by(enabled=True).all()
            total = len(servers)
            _set_snap_progress({
                'step': 0, 'total': total,
                'message': _msg(f'Fetching {total} server(s)…', f'در حال دریافت {total} سرور…'),
                'message_fa': f'در حال دریافت {total} سرور…',
                'fetched_fresh': False,
            })

            cache_was_empty = not bool(GLOBAL_SERVER_DATA.get('inbounds'))

            admin_user = Admin.query.filter(
                or_(Admin.is_superadmin == True, Admin.role == 'superadmin')
            ).first()
            if not admin_user:
                admin_user = SimpleNamespace(role='superadmin', id=0, is_superadmin=True)

            for i, srv in enumerate(servers, 1):
                _set_snap_progress({
                    'step': i,
                    'current_server': srv.name,
                    'message': _msg(
                        f'Fetching server {i}/{total}: {srv.name}',
                        f'دریافت سرور {i} از {total}: {srv.name}',
                    ),
                })
                try:
                    revision_before = get_server_revision(srv.id)
                    srv_dict = {
                        'id': srv.id, 'name': srv.name, 'host': srv.host,
                        'username': srv.username, 'password': get_server_password(srv),
                        'api_token': srv.api_token,  # v3 Bearer auth (else cookie login → 403)
                        'panel_type': srv.panel_type, 'sub_port': srv.sub_port,
                        'sub_path': srv.sub_path, 'json_path': srv.json_path,
                        # The transport policy is per server, and the fetcher reads it off
                        # the dict it is handed: leaving it out silently refused every
                        # plaintext panel whose operator had explicitly allowed it.
                        'allow_insecure': bool(getattr(srv, 'allow_insecure', False)),
                    }
                    srv_id, inbounds, online_index, status_payload, status_error, error, detected_type = fetch_worker(srv_dict)
                    if get_server_revision(srv.id) != revision_before:
                        app.logger.info(
                            'Discarded stale snapshot fetch for server %s after a concurrent mutation',
                            srv.id,
                        )
                        load_snapshot_from_redis(force=True)
                        continue
                    if not error:
                        if not isinstance(inbounds, list):
                            inbounds = []
                        processed, stats = process_inbounds(inbounds, srv, admin_user, '*', {}, online_index=online_index)
                        is_normalized = server_is_v3(srv)
                        if is_normalized:
                            processed, _ = snapshot_model.normalize_retained_block(
                                processed, srv.id)
                        existing = GLOBAL_SERVER_DATA.get('inbounds') or []
                        without = [ib for ib in existing if int(ib.get('server_id', -1)) != int(srv.id)]
                        GLOBAL_SERVER_DATA['inbounds'] = without + list(processed or [])
                        normalized = set(GLOBAL_SERVER_DATA.get('normalized_server_ids') or set())
                        (normalized.add if is_normalized else normalized.discard)(int(srv.id))
                        GLOBAL_SERVER_DATA['normalized_server_ids'] = normalized
                        indexes = dict(GLOBAL_SERVER_DATA.get('normalized_indexes') or {})
                        if is_normalized:
                            indexes[int(srv.id)] = snapshot_model.build_retained_index(processed)
                        else:
                            indexes.pop(int(srv.id), None)
                        GLOBAL_SERVER_DATA['normalized_indexes'] = indexes
                        GLOBAL_SERVER_DATA['last_update'] = datetime.utcnow().isoformat()
                        publish_snapshot_to_redis(
                            [srv.id], expected_server_revisions={srv.id: revision_before},
                        )
                except Exception:
                    pass  # keep going for other servers

            inbounds = GLOBAL_SERVER_DATA.get('inbounds') or []
            if not inbounds:
                _set_snap_progress({
                    'status': 'error',
                    'error': _msg(
                        'Fetched all servers but got no inbounds. Check that servers are online and enabled.',
                        'همه سرورها بررسی شدند اما اینباندی یافت نشد. مطمئن شوید سرورها آنلاین و فعال هستند.',
                    ),
                })
                return

            _set_snap_progress({
                'step': total,
                'message': _msg('Taking usage snapshot…', 'در حال ثبت اسنپ‌شات مصرف…'),
            })
            _take_usage_snapshots()

            inbound_count = len(inbounds)
            _set_snap_progress({
                'status': 'done',
                'inbound_count': inbound_count,
                'fetched_fresh': cache_was_empty,
                'message': _msg(
                    f'Done! Snapshot recorded for {inbound_count} inbound(s).{" (cache was empty — fetched fresh data first)" if cache_was_empty else ""}',
                    f'انجام شد! اسنپ‌شات برای {inbound_count} اینباند ثبت شد.{" (کش خالی بود — ابتدا داده‌ها دریافت شدند)" if cache_was_empty else ""}',
                ),
                'error': None,
            })
    except Exception as exc:
        _set_snap_progress({
            'status': 'error',
            'error': str(exc),
        })











































def inject_version():
    from app import APP_VERSION  # deferred: app-level helper, avoids circular import
    maintenance_notice = None
    try:
        status = get_usage_migration_status()
        if status.get('required'):
            maintenance_notice = status
    except Exception:
        # Requests must remain available while an older schema is bootstrapping.
        db.session.rollback()
    return dict(app_version=APP_VERSION, maintenance_notice=maintenance_notice)






def _bootstrap_sweep_once():
    """One recovery sweep: discovery plus a first coherent snapshot.

    Runs in its own thread so it can never delay the per-server loop (see
    ``background_data_fetcher``). It keeps its reachability bookkeeping - the sweep is the
    only path that writes ``servers_status`` for a panel that FAILED - so it is not
    optional, only non-blocking.
    """
    from app import app  # deferred: app-level helper, avoids circular import
    try:
        with app.app_context():
            fetch_and_update_global_data(force=False)
    except Exception:
        try:
            with app.app_context():
                app.logger.warning('Bootstrap fetch failed', exc_info=True)
        except Exception:
            pass


def background_data_fetcher():
    """The automatic fetch loop: per-server scheduling, with a recovery sweep beside it.

    Historically this was one loop of "collect every due panel, fetch the batch, wait for
    the batch, sleep, repeat". That shape made the CYCLE length the effective interval of
    the one panel the operator was watching, and ordering or batching the same batch
    cannot change it: the next start of a HOT panel still waited for the rest of the
    fan-out. ``run_per_server_scheduler`` is the shape that does change it, and this
    function only owns the startup sequence.

    Startup order matters, and used to be wrong: the recovery sweep ran FIRST and the
    scheduler only started after it finished, so a sweep against a slow or hanging panel
    delayed every panel's cadence - including one an operator had just opened - and could
    stall it indefinitely. The loop is the timing authority, so it starts first; the sweep
    runs beside it in its own thread, purely to fill the snapshot and to record
    reachability for the panels that fail. The overlap is bounded by the panel concurrency
    cap and made harmless by the fetch ticket/revision guards, and it lasts one sweep.
    """
    from app import GLOBAL_SERVER_DATA, app  # deferred: app-level helper, avoids circular import
    ensure_background_threads_started()
    # Warm the dedicated process from the previous Redis snapshot so failed or
    # backoff-skipped panels retain their last good server block.
    try:
        load_snapshot_from_redis(force=True)
    except Exception:
        pass
    # Cross-process wake: a dashboard in a web worker marks a panel HOT and publishes a
    # nudge; this subscription turns that into "the loop re-evaluates now" instead of
    # "the loop re-evaluates when its current sleep expires".
    try:
        refresh_policy.start_wake_listener()
    except Exception:
        app.logger.warning('Refresh wake listener could not start', exc_info=True)
    # The loop first: it is the timing authority, and a sweep that runs before it delays
    # every panel's cadence until the sweep finishes. The recovery sweep runs beside it.
    try:
        threading.Thread(target=_bootstrap_sweep_once, name='eve-bootstrap-sweep',
                         daemon=True).start()
    except Exception:
        # No thread available: run it inline rather than losing the reachability pass.
        _bootstrap_sweep_once()
    run_per_server_scheduler()


def _scheduler_server_rows():
    """The enabled, visible panels the scheduler may dispatch, freshest from the DB."""
    servers = Server.query.filter_by(enabled=True).filter(
        (Server.hidden == False) | (Server.hidden == None)).all()
    return [{'id': int(s.id)} for s in servers]


#: Scheduler tick and DB discovery cadence.
#:
#: The tick is how often the loop re-evaluates while it is waiting: it bounds the
#: latency of a cross-process wake (a nudge is noticed within one tick) and the delay
#: before a freed worker is reused. It is deliberately short -- the loop is idle-waiting
#: on an event, not spinning on work -- and the discovery cadence keeps the enabled set
#: fresh without a database read per tick.
SCHEDULER_TICK_SECONDS = 0.05
SCHEDULER_DISCOVERY_SECONDS = 15.0
# New reads wait while an account operation runs (it needs the processor), for at most
# this long in a row so a stuck panel cannot freeze the dashboard.
SCHEDULER_OPERATION_HOLD_SECONDS = 30.0
SCHEDULER_HELD_WAIT_SECONDS = 0.25
#: A tick that fails (an unreachable database, a half-migrated schema) must not be
#: retried at the tick rate: a 50 ms retry is 20 failed queries and 20 log lines per
#: second, forever. The delay doubles per consecutive failure up to this ceiling and
#: resets on the first tick that works.
SCHEDULER_ERROR_BACKOFF_MAX_SECONDS = 30.0

_scheduler_lock = threading.Lock()
_scheduler_stats = {}


def _scheduler_reset_metrics(workers=None):
    with _scheduler_lock:
        _scheduler_stats.clear()
        _scheduler_stats.update({
            'dispatched': 0, 'completed': 0, 'errors': 0, 'stale_discarded': 0,
            'capacity_rejections': 0, 'saturation_events': 0,
            'tick_errors': 0, 'consecutive_tick_errors': 0,
            'max_inflight': 0, 'max_due_i_wait': 0,
            'queue_delay_ms_max': 0.0, 'queue_delay_ms_total': 0.0,
            'wake_consumed': 0, 'started_at': time.time(),
            'workers': (panel_limits.refresh_worker_limit() if workers is None
                        else int(workers)),
        })


def _scheduler_note_saturation(inflight_now, due_total):
    with _scheduler_lock:
        _scheduler_stats['saturation_events'] = _scheduler_stats.get('saturation_events', 0) + 1
        _scheduler_stats['max_inflight'] = max(
            _scheduler_stats.get('max_inflight', 0), inflight_now)
        _scheduler_stats['max_due_i_wait'] = max(
            _scheduler_stats.get('max_due_i_wait', 0), due_total)


def _scheduler_record_completion(sid, *, error=None, stale=False):
    delay = None
    try:
        delay = refresh_policy.server_sync_state(sid).get('scheduler_queue_delay_ms')
    except Exception:
        delay = None
    with _scheduler_lock:
        _scheduler_stats['completed'] = _scheduler_stats.get('completed', 0) + 1
        if error:
            _scheduler_stats['errors'] = _scheduler_stats.get('errors', 0) + 1
        if stale:
            _scheduler_stats['stale_discarded'] = _scheduler_stats.get('stale_discarded', 0) + 1
        if isinstance(delay, (int, float)):
            _scheduler_stats['queue_delay_ms_total'] = (
                _scheduler_stats.get('queue_delay_ms_total', 0.0) + float(delay))
            _scheduler_stats['queue_delay_ms_max'] = max(
                _scheduler_stats.get('queue_delay_ms_max', 0.0), float(delay))


def scheduler_metrics() -> dict:
    """Scheduling evidence: throughput, saturation and how late dispatches were.

    This is the answer to "is the two-second cadence actually being met, and if not,
    why": ``queue_delay_ms_avg`` is time a due panel spent waiting for a free worker,
    ``saturation_events`` counts the ticks where more panels were due than there were
    workers, and ``modes``/``health`` come from the policy. A worker-starved install
    shows up here instead of hiding behind the word "polling".
    """
    with _scheduler_lock:
        stats = dict(_scheduler_stats)
    dispatched = int(stats.get('dispatched') or 0)
    total_delay = float(stats.get('queue_delay_ms_total') or 0.0)
    stats['queue_delay_ms_avg'] = round(total_delay / dispatched, 3) if dispatched else 0.0
    stats['queue_delay_ms_max'] = round(float(stats.get('queue_delay_ms_max') or 0.0), 3)
    if not stats.get('workers'):
        # The loop records the worker count it actually ran with; the environment value
        # is only the fallback for a metric read before the loop ever started.
        stats['workers'] = panel_limits.refresh_worker_limit()
    try:
        stats['panel_concurrency_limit'] = panel_limits.concurrency_limit()
        stats['panel_in_flight'] = panel_limits.panel_metrics().get('in_flight', 0)
        stats['panel_max_in_flight'] = panel_limits.panel_metrics().get('max_in_flight', 0)
    except Exception:
        pass
    stats['tick_seconds'] = SCHEDULER_TICK_SECONDS
    return stats


class _OperationReadGate:
    """Whether new reads are held for running account operations.

    Once the cap is reached reads stay released until those operations have finished.
    """

    def __init__(self, busy, clock=time.monotonic):
        self._busy = busy
        self._clock = clock
        self._since = None

    def held(self) -> bool:
        if not self._busy():
            self._since = None
            return False
        now = self._clock()
        if self._since is None:
            self._since = now
        return now - self._since < SCHEDULER_OPERATION_HOLD_SECONDS


def run_per_server_scheduler(*, fetch_callable=None, server_rows=None, duration=None,
                             stop_event=None, worker_limit=None, bootstrap_rows=True):
    """Dispatch each due panel on its own clock, independent of every other panel.

    The shape, which is the whole point of this function:

        due server ----► dispatch (free worker) ----► fetch ONE server ----► commit
             ▲                                                                  │
             └──────────── next_due = completion + that server's cadence ◄──────┘

    There is no batch and no barrier: a completed read frees its worker and the very
    next tick dispatches whatever is due, so the number of OTHER panels changes how long
    a panel waits for a FREE worker (which is measured and reported as queue delay),
    never when it is scheduled. One read in flight per server is enforced by the policy
    (``inflight``) and again by ``panel_limits.coalesce`` for callers outside this loop.

    ``fetch_callable``/``server_rows``/``duration``/``stop_event`` exist so the benchmark
    and the tests drive the real loop instead of a re-implementation of it.
    """
    fetch_one = fetch_callable or fetch_and_update_server_data
    if server_rows is None:
        # The real loop: discover the enabled set from the database (and re-read it
        # periodically, so a panel added or disabled while running is picked up).
        rows_provider = _scheduler_server_rows
    elif callable(server_rows):
        rows_provider = server_rows
    else:
        rows_provider = lambda: list(server_rows)
    workers = int(worker_limit or panel_limits.refresh_worker_limit())
    deadline = None if duration is None else time.monotonic() + float(duration)
    stop = stop_event or threading.Event()
    inflight = {}
    cached_rows = []
    rows_read_at = 0.0
    from app import app as scheduler_app  # deferred: app-level object, avoids an import cycle
    from panel.services import client_mutation_queue  # deferred: avoids an import cycle
    gate = _OperationReadGate(lambda: client_mutation_queue.mutation_running())

    _scheduler_reset_metrics(workers)
    tick_failures = 0
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, workers), thread_name_prefix='eve-fetch')
    try:
        while not stop.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                # A dispatch tick reads the database (the enabled set, the revisions) and
                # records telemetry, so it owns an application context. It is taken per
                # tick rather than held for the process's life: a long-lived context
                # would also keep a long-lived session, and this loop outlives any
                # request.
                with scheduler_app.app_context():
                    now = time.time()
                    if bootstrap_rows and (not cached_rows
                                           or (now - rows_read_at) >= SCHEDULER_DISCOVERY_SECONDS):
                        cached_rows = list(rows_provider() or [])
                        rows_read_at = now
                        refresh_policy.retain_servers(
                            row.get('id') for row in cached_rows if isinstance(row, dict))
                    # Held servers are not skipped or failed: they simply stay due.
                    held = gate.held()
                    free = max(0, workers - len(inflight))
                    if free and not held:
                        plan = refresh_policy.scheduler_plan(
                            cached_rows, now=now, limit=free)
                        due_total = len(refresh_policy.scheduler_plan(cached_rows, now=now))
                        if due_total > free:
                            _scheduler_note_saturation(len(inflight), due_total)
                        for sid in plan:
                            if sid in inflight:
                                continue
                            try:
                                if _backoff_should_skip(sid, now):
                                    # The fetch layer owns its own retry ladder; mirroring
                                    # the window here keeps the loop from waking for a
                                    # panel it would only skip again.
                                    refresh_policy.defer_server_until(
                                        sid, (_backoff_get(sid) or {}).get('next_allowed_at'))
                                    continue
                            except Exception:
                                continue
                            inflight[sid] = _scheduler_dispatch(pool, fetch_one, sid)
                            if len(inflight) >= workers:
                                break
                    timeout = _scheduler_next_timeout(inflight, cached_rows)
                    if held:
                        # Due servers would otherwise bring the loop back every tick.
                        timeout = max(timeout, SCHEDULER_HELD_WAIT_SECONDS)
                    done = _scheduler_wait(set(inflight.values()), timeout, stop)
                    now_after = time.time()
                    for sid in [s for s, fut in inflight.items() if fut in done]:
                        future = inflight.pop(sid)
                        released_probe = _scheduler_finish(sid, future, now=now_after)
                        del future
                        if released_probe:
                            cycle_id, counts = released_probe
                            counts = dict(counts or {})
                            counts['inflight_work'] = 0
                            memory_probe.record(
                                cycle_id, 'after_worker_result_release', counts=counts)
                            memory_probe.schedule_settled(
                                cycle_id, counts=counts, delay=30.0)
                    # A nudge or a completion can make another panel due immediately; the
                    # loop never sleeps "for the cycle" to find that out.
                    if not done and _scheduler_consume_wake():
                        continue
                tick_failures = 0
            except Exception:
                tick_failures += 1
                with _scheduler_lock:
                    _scheduler_stats['tick_errors'] = (
                        _scheduler_stats.get('tick_errors', 0) + 1)
                    _scheduler_stats['consecutive_tick_errors'] = tick_failures
                try:
                    with scheduler_app.app_context():
                        scheduler_app.logger.exception(
                            'Per-server scheduler tick failed (%d in a row)', tick_failures)
                except Exception:
                    pass
                # Back off instead of spinning: an unreachable database would otherwise be
                # retried (and logged) twenty times a second for as long as the process
                # lives. Capped, and reset by the first tick that succeeds.
                delay = min(SCHEDULER_ERROR_BACKOFF_MAX_SECONDS,
                            SCHEDULER_TICK_SECONDS * (2 ** min(tick_failures, 10)))
                stop.wait(delay)
    finally:
        # A stop request must not hang behind the slowest panel read in flight: the reads
        # that are still running finish on their own (they hold no schedule of ours), and
        # the loop is the thing that has to be interruptible.
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:      # Python < 3.9 has no cancel_futures
            pool.shutdown(wait=False)
    return scheduler_metrics()


def _scheduler_dispatch(pool, fetch_one, sid):
    """Start one panel read and return its future, marking the server in flight."""
    queued_at = time.time()
    try:
        ticket = fetch_sequence.begin(sid)
    except Exception:
        ticket = None
    try:
        revision_before = get_server_revision(sid)
    except Exception:
        revision_before = 0
    refresh_policy.note_fetch_started(sid, now=queued_at, queued_at=queued_at)
    with _scheduler_lock:
        _scheduler_stats['dispatched'] = _scheduler_stats.get('dispatched', 0) + 1

    def _run():
        # Each worker owns its app context: the fetch reads the database and the
        # snapshot, and a pooled thread does not inherit the caller's context.
        try:
            from app import app
            with app.app_context():
                return fetch_one(sid)
        except panel_limits.PanelBusy as exc:
            # The process-wide panel cap refused a slot: the panel is fine and we simply
            # could not start it. Recording that as a panel failure would put a healthy
            # panel into backoff because the INSTALL is busy, which is exactly the
            # self-inflicted outage the capacity report exists to avoid.
            return {'server_id': sid, 'busy': True, 'error': str(exc),
                    'changed': False, 'block': None}
        except Exception as exc:
            return {'server_id': sid, 'error': str(exc) or 'fetch_failed',
                    'changed': False, 'block': None}

    future = pool.submit(_run)
    future.scheduler_ticket = ticket
    future.scheduler_revision = revision_before
    future.scheduler_started_at = queued_at
    return future


def _scheduler_finish(sid, future, *, now=None):
    """Apply one completed read for ONE server and reschedule only that server."""
    moment = time.time() if now is None else float(now)
    started_at = getattr(future, 'scheduler_started_at', moment)
    ticket = getattr(future, 'scheduler_ticket', None)
    revision_before = getattr(future, 'scheduler_revision', None)
    duration_ms = int(max(0.0, moment - float(started_at)) * 1000)
    try:
        result = future.result()
    except Exception as exc:
        result = {'server_id': sid, 'error': str(exc) or 'fetch_failed',
                  'changed': False, 'block': None}
    if not isinstance(result, dict):
        result = {'server_id': sid, 'changed': False, 'block': None}
    probe_cycle = result.get('_memory_probe_cycle')
    probe_counts = result.get('_memory_probe_counts')
    error = result.get('error')
    changed = bool(result.get('changed'))
    if result.get('busy'):
        # Not a panel failure: reschedule on the normal cadence and count it as a
        # capacity event, so the doctor page shows pressure instead of fake failures.
        with _scheduler_lock:
            _scheduler_stats['capacity_rejections'] = (
                _scheduler_stats.get('capacity_rejections', 0) + 1)
        refresh_policy.note_server_result(
            sid, outcome='CAPACITY_DEFERRED', now=moment, duration_ms=duration_ms)
        _scheduler_record_completion(sid, error=None)
        return

    # Ordering barrier: a slow read that started before a newer one must not commit.
    if ticket is not None:
        try:
            if not fetch_sequence.accept(sid, ticket):
                refresh_policy.note_server_result(
                    sid, outcome='SUPERSEDED', now=moment, duration_ms=duration_ms)
                _scheduler_record_completion(sid, error=None, stale=True)
                return
        except Exception:
            pass

    try:
        if error:
            _backoff_record_failure(sid, error)
            refresh_policy.note_server_result(
                sid, False, now=moment, duration_ms=duration_ms, error=error)
            _scheduler_record_completion(sid, error=error)
            return
        _backoff_record_success(sid)
        publish_needed = bool(changed)
        if publish_needed and revision_before is not None:
            try:
                if get_server_revision(sid) != revision_before:
                    # A mutation won the race: the panel data is real but this snapshot
                    # copy is stale, so it is not published over the newer revision.
                    publish_needed = False
            except Exception:
                pass
        if publish_needed:
            publishing = time.perf_counter()
            try:
                if publish_snapshot_to_redis(
                        [sid], expected_server_revisions={sid: revision_before}):
                    refresh_policy.note_snapshot_publish(sid, now=moment)
                    refresh_policy.sync_event('sync.server.redis_publish', server_id=sid,
                                              duration_ms=round((time.perf_counter() - publishing) * 1000, 1))
            except Exception:
                pass
        if probe_cycle:
            memory_probe.record(
                probe_cycle, 'after_redis_publish', counts=probe_counts)
        block = result.get('block')
        if block:
            recording = time.perf_counter()
            _record_fetch_transitions(sid, block)
            refresh_policy.sync_event('sync.server.sms_ledger', server_id=sid,
                                      duration_ms=round((time.perf_counter() - recording) * 1000, 1))
        refresh_policy.note_server_result(
            sid, True, now=moment, duration_ms=duration_ms, changed=changed)
        try:
            from panel.core import snapshot_delta
            refresh_policy.note_server_revisions(
                sid,
                server_revision=get_server_revision(sid),
                snapshot_revision=snapshot_delta.current_revision(GLOBAL_SERVER_DATA))
        except Exception:
            pass
        _scheduler_record_completion(sid, error=None)
        if probe_cycle:
            return probe_cycle, probe_counts
    except Exception:
        try:
            from app import app
            with app.app_context():
                app.logger.exception('Failed to apply fetch result for server %s', sid)
        except Exception:
            pass
        try:
            refresh_policy.note_server_result(
                sid, False, now=moment, duration_ms=duration_ms,
                error='apply_failed')
        except Exception:
            pass


def _scheduler_consume_wake() -> bool:
    """Test-and-clear the wake event, counting it as evidence the nudge arrived."""
    if refresh_policy.consume_wake():
        with _scheduler_lock:
            _scheduler_stats['wake_consumed'] = _scheduler_stats.get('wake_consumed', 0) + 1
        return True
    return False


def _scheduler_next_timeout(inflight, rows):
    """How long this tick may wait: until the next due panel, bounded by the wake slice."""
    due_in = refresh_policy.next_server_due_in()
    if due_in is None:
        return refresh_policy.max_wake_slice()
    # Never sleep past the earliest due panel; never sleep so long that a nudge costs
    # more than the slice (the wait loop also watches the wake event).
    return min(refresh_policy.max_wake_slice(), max(SCHEDULER_TICK_SECONDS, due_in))


def _scheduler_wait(futures, timeout, stop):
    """Wait for a completion, the next tick, or a wake nudge -- whichever is first."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return set()
        if not futures:
            # Nothing running: sleep in ticks so a nudge is acted on within one tick.
            if _scheduler_consume_wake():
                return set()
            stop.wait(min(SCHEDULER_TICK_SECONDS, remaining))
            continue
        done, _ = concurrent.futures.wait(
            futures, timeout=min(SCHEDULER_TICK_SECONDS, remaining),
            return_when=concurrent.futures.FIRST_COMPLETED)
        if done:
            return done
        if _scheduler_consume_wake():
            return set()
    return set()


def snapshot_reader_worker():
    """Runs in workers that DON'T fetch (Redis mode). Pulls the shared snapshot
    from Redis into local memory so requests are served fast & in-process.
    Only decompresses when the snapshot version actually changed."""
    # Prime immediately so the worker has data without waiting a full interval.
    try:
        load_snapshot_from_redis(force=True)
    except Exception:
        pass
    while True:
        try:
            load_snapshot_from_redis()
        except Exception:
            pass
        time.sleep(10)


def _record_fetch_transitions(server_id, inbounds):
    """Turn one fresh panel read into durable state transitions.

    This is the whole point of the pipeline: the read that just happened is the
    authoritative observation, so the transition is computed HERE, in the same moment
    the dashboard copy is produced -- not by a scan that may run half an hour later
    from a snapshot that has moved on.

    `inbounds` is the processed block list `process_inbounds()` returned, i.e. the
    exact rows the snapshot is about to hold. Passing the INBOUND list (not a
    hand-built wrapper) is what keeps this honest: the same rows feed the dashboard
    and the ledger, so the two cannot describe different states.

    Bookkeeping never blocks the snapshot. A ledger failure is logged and the fetch
    result is still published; the reconciliation pass repairs the gap on its next
    run.
    """
    from app import app  # deferred: app-level helper, avoids circular import
    if not depletion_pipeline.detection_enabled():
        return
    try:
        observations = depletion_pipeline.observations_from_inbounds(
            inbounds or [], server_id=server_id)
        if not observations:
            return
        counts = telemetry_state.record_observations(
            server_id, observations, source='transition')
        if counts.get('events_created'):
            depletion_pipeline.note_detection()
        if counts.get('events_created') or counts.get('errors'):
            app.logger.info(
                '[telemetry] server %s: %s transition(s), %s notification(s) queued, %s error(s)',
                server_id, counts.get('transitions'), counts.get('events_created'),
                counts.get('errors'))
    except Exception:
        app.logger.warning(
            '[telemetry] transition recording failed for server %s', server_id,
            exc_info=True)



def fetch_and_update_global_data(force: bool = False, server_ids=None, progress_callback=None,
                                 wait_seconds: float = 0.0, periodic: bool = False) -> bool:
    """Fetch the enabled panels and update the shared snapshot.

    The panel I/O runs WITHOUT GLOBAL_REFRESH_LOCK: the lock only covers the short
    in-memory commits, so a reader is never blocked for the duration of a fan-out.
    GLOBAL_FETCH_LOCK still guarantees one fan-out at a time; when another fetch
    holds it, the call returns False immediately (or waits up to wait_seconds).

    ``periodic=True`` marks the automatic loop's cycle, the only caller that honours
    the per-server cadence (``panel/core/refresh_policy.py``). A manual refresh, a
    targeted repair, and the usage-rollup warm-up always fetch what they ask for --
    operator intent outranks the poll schedule.
    """
    with fetch_guard(wait_seconds) as owns_fetch:
        if not owns_fetch:
            return False
        _fetch_and_update_global_data_inner(
            force, server_ids, progress_callback, periodic=periodic)
        return True


def _fetch_and_update_global_data_inner(force=False, server_ids=None, progress_callback=None,
                                        periodic=False):
    """Body of fetch_and_update_global_data; the caller owns the fetch guard."""
    from app import _utc_iso_now, app, fetch_worker, get_server_password, process_inbounds  # deferred: app-level helper, avoids circular import
    probe_cycles = {}
    probe_counts = {}
    try:
        with GLOBAL_REFRESH_LOCK:
            GLOBAL_SERVER_DATA['is_updating'] = True

        servers_q = Server.query.filter_by(enabled=True).filter(
            (Server.hidden == False) | (Server.hidden == None))
        if server_ids:
            try:
                ids = [int(x) for x in (server_ids or [])]
                servers_q = servers_q.filter(Server.id.in_(ids))
            except Exception:
                pass

        servers = servers_q.all()

        def _snapshot_counts():
            rows = GLOBAL_SERVER_DATA.get('inbounds') or []
            memberships = sum(len(row.get('clients') or []) for row in rows
                              if isinstance(row, dict))
            retained = {row.get('server_id') for row in rows if isinstance(row, dict)}
            return {'servers': len(servers), 'inbounds': len(rows),
                    'client_memberships': memberships, 'processed_client_rows': memberships,
                    'inflight_work': 0, 'retained_server_results': len(retained)}

        def _raw_counts(rows):
            clients = 0
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                settings = row.get('settings')
                if isinstance(settings, str):
                    try:
                        settings = json.loads(settings)
                    except Exception:
                        settings = {}
                if isinstance(settings, dict) and isinstance(settings.get('clients'), list):
                    clients += len(settings['clients'])
                elif isinstance(row.get('clientStats'), list):
                    clients += len(row['clientStats'])
            return clients

        now_ts = time.time()
        skipped_ids = set()
        deferred_ids = set()
        if not server_ids:
            # A targeted fetch is a subset; only the full set may prune the schedule.
            refresh_policy.retain_servers(int(s.id) for s in servers)
        if not force:
            for s in servers:
                try:
                    sid = int(s.id)
                except (TypeError, ValueError):
                    continue
                if periodic and not server_ids and not refresh_policy.server_due(sid, now=now_ts):
                    # Polled recently enough for its own cadence (Phase 10).
                    deferred_ids.add(sid)
                    continue
                try:
                    if _backoff_should_skip(sid, now_ts):
                        skipped_ids.add(sid)
                        # Mirror the fetch layer's backoff window so this panel is not
                        # immediately "due" again in a cycle that would only skip it.
                        refresh_policy.defer_server_until(
                            sid, (_backoff_get(sid) or {}).get('next_allowed_at'))
                except Exception:
                    continue

        if servers and not skipped_ids and all(
                int(s.id) in deferred_ids for s in servers):
            # Every enabled panel was polled recently enough for its own cadence:
            # publishing here would only fake a fresh snapshot and hide the panel
            # whose turn it actually is.
            return

        server_dicts = [{
            'id': s.id, 'name': s.name, 'host': s.host,
            'username': s.username, 'password': get_server_password(s),
            # Pass the (encrypted) v3 API token through so the concurrent
            # fetch_worker authenticates v3 panels with the Bearer token.
            # Without it server_is_v3() is False → cookie login → 403 on v3.
            'api_token': s.api_token,
            'panel_type': s.panel_type, 'sub_port': s.sub_port,
            'sub_path': s.sub_path, 'json_path': s.json_path,
            # See above: the per-server transport policy has to travel WITH the server
            # into fetch_worker, or an allowed plaintext panel is refused anyway.
            'allow_insecure': bool(getattr(s, 'allow_insecure', False)),
        } for s in servers
            if int(s.id) not in skipped_ids and int(s.id) not in deferred_ids]
        # One fan-out per cycle, ordered by urgency and bounded in size. The cadence is
        # only real if the loop comes back to a HOT panel before the idle panels it
        # shares the worker pool with: a whole-install sweep made the cycle length the
        # effective interval of the one panel the operator was watching. Panels left out
        # here stay due for the next cycle, which starts as soon as this one ends.
        #
        # Only the automatic cycle is bounded. A manual refresh, a targeted repair and
        # the messaging warm-up name a set and must get ALL of it: operator intent
        # outranks the poll schedule, and a silently truncated "Refresh" is worse than
        # a slow one.
        if periodic and not server_ids:
            due_count = len(server_dicts)
            server_dicts = refresh_policy.prioritize_fetch_batch(server_dicts, now=now_ts)
            if len(server_dicts) < due_count:
                try:
                    refresh_policy.sync_event(
                        'sync.cycle.bounded', level='debug',
                        due=due_count, reading=len(server_dicts),
                        hot=sum(1 for srv in server_dicts
                                if refresh_policy.server_mode(
                                    int(srv['id']), now=now_ts) == 'hot'))
                except Exception:
                    pass
        refresh_revisions = {
            int(s['id']): get_server_revision(int(s['id'])) for s in server_dicts
        }

        if progress_callback:
            try:
                progress_callback('started', {
                    'total': len(servers),
                    'servers': [{'id': int(s.id), 'name': s.name, 'state': (
                        'skipped' if int(s.id) in skipped_ids else 'pending')}
                        for s in servers],
                })
            except Exception:
                app.logger.exception('Failed to initialize refresh progress')

        # Release the database read lock before starting long-running network I/O
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

        # ── Seed working maps from the current cache so partial updates MERGE ──
        # (a warm refresh keeps every server's data on screen and replaces it
        #  server-by-server; a cold start fills in progressively from empty).
        with GLOBAL_REFRESH_LOCK:
            existing_inbounds = list(GLOBAL_SERVER_DATA.get('inbounds') or [])
        existing_by_server = defaultdict(list)
        for inbound in existing_inbounds:
            try:
                sid = int(inbound.get('server_id', -1))
                if sid > 0:
                    existing_by_server[sid].append(inbound)
            except Exception:
                continue

        with GLOBAL_REFRESH_LOCK:
            existing_statuses = list(GLOBAL_SERVER_DATA.get('servers_status') or [])
        status_map = {}
        for st in existing_statuses:
            try:
                if isinstance(st, dict) and 'server_id' in st:
                    status_map[int(st.get('server_id'))] = st
            except Exception:
                continue

        admin_user = Admin.query.filter(or_(Admin.is_superadmin == True, Admin.role == 'superadmin')).first()
        if not admin_user:
            admin_user = SimpleNamespace(role='superadmin', id=0, is_superadmin=True)

        now_iso = _utc_iso_now()
        new_by_server = dict(existing_by_server)
        normalized_server_ids = set(
            GLOBAL_SERVER_DATA.get('normalized_server_ids') or set())
        normalized_indexes = dict(GLOBAL_SERVER_DATA.get('normalized_indexes') or {})
        servers_by_id = {int(s.id): s for s in servers}
        server_order = [int(s.id) for s in servers]

        def _commit_snapshot():
            """Publish the current (possibly partial) state to GLOBAL_SERVER_DATA
            so the dashboard renders servers as they finish instead of blocking on
            the slowest panel. Cheap relative to the network fetches it follows.

            A server whose revision moved while this cycle was in flight is taken from
            the live snapshot: this cycle's copy of it is stale, and publishing the
            cycle's view would revert an operator's edit (the fetch result is already
            discarded by ``_apply_result`` for the same reason).
            """
            with GLOBAL_REFRESH_LOCK:
                live_by_server = defaultdict(list)
                for inbound in (GLOBAL_SERVER_DATA.get('inbounds') or []):
                    try:
                        live_sid = int(inbound.get('server_id', -1))
                    except Exception:
                        continue
                    if live_sid > 0:
                        live_by_server[live_sid].append(inbound)
            flat = []
            for _sid in server_order:
                if get_server_revision(_sid) != refresh_revisions.get(_sid, 0):
                    flat.extend(live_by_server.get(_sid, []))
                else:
                    flat.extend(new_by_server.get(_sid, []))
            statuses = [status_map.get(_sid) or {"server_id": _sid, "success": False, "error": "No data"}
                        for _sid in server_order]
            stats = _recompute_global_stats_from_server_statuses(statuses)
            with GLOBAL_REFRESH_LOCK:
                GLOBAL_SERVER_DATA['inbounds'] = flat
                GLOBAL_SERVER_DATA['stats'] = stats
                GLOBAL_SERVER_DATA['servers_status'] = statuses
                GLOBAL_SERVER_DATA['last_update'] = _utc_iso_now()
                GLOBAL_SERVER_DATA['normalized_server_ids'] = set(normalized_server_ids)
                GLOBAL_SERVER_DATA['normalized_indexes'] = dict(normalized_indexes)

        def _apply_result(sid, res, ticket=None, duration_ms=None):
            # Ordering barrier FIRST: a panel that answered slowly must not overwrite
            # a newer read of the same panel. Comparing wall-clock stamps cannot do
            # this -- they are written at apply time (see panel/core/fetch_sequence.py)
            # -- and the failure mode is not cosmetic: a stale "2 GB remaining"
            # applied after a fresh "ended" reverts the ledger, and the next read then
            # opens a SECOND depletion event for one logical depletion.
            if not fetch_sequence.accept(sid, ticket):
                app.logger.info(
                    'Discarded out-of-order fetch result for server %s (ticket %s <= %s)',
                    sid, ticket, fetch_sequence.last_accepted(sid))
                return False
            expected_revision = refresh_revisions.get(sid, 0)
            if get_server_revision(sid) != expected_revision:
                app.logger.info(
                    'Discarded stale background refresh for server %s after a concurrent mutation',
                    sid,
                )
                # The panel answered; only this snapshot copy is stale. Reschedule the
                # next poll so the loop does not treat the panel as still in flight.
                refresh_policy.note_server_result(
                    sid, True, duration_ms=duration_ms)
                return False
            _, inbounds, online_index, status_payload, status_error, error, detected_type = res
            if error:
                _backoff_record_failure(sid, error)
                refresh_policy.note_server_result(
                    sid, False, duration_ms=duration_ms, error=error)
                st = status_map.get(sid) or {"server_id": sid}
                # Keep cached stats if present to avoid UI dropping counts.
                if isinstance(st.get('stats'), dict) and st.get('stats'):
                    st['success'] = True
                else:
                    st['success'] = False
                st['error'] = error
                st['reachable'] = False
                st['reachable_error'] = error
                st['reachable_checked_at'] = now_iso
                st['panel_status_error'] = (status_error or error)
                st['panel_status_checked_at'] = now_iso
                if status_payload:
                    st['xui_version'] = status_payload.get('xui_version')
                    st['xray_version'] = status_payload.get('xray_version')
                    st['xray_state'] = status_payload.get('xray_state')
                    st['xray_core'] = status_payload.get('xray_core')
                    st['online_count'] = status_payload.get('online_count')
                status_map[sid] = st
                return True  # keep existing inbounds block (if any)

            _backoff_record_success(sid)
            srv = servers_by_id.get(sid)
            if srv is not None and persist_detected_panel_type(srv, detected_type):
                app.logger.info("Detected panel type for server %s as %s", sid, detected_type)
            if not isinstance(inbounds, list):
                inbounds = []
            processed, stats = process_inbounds(inbounds, srv, admin_user, '*', {}, online_index=online_index)
            # A verified EVE mutation holds its read-back against a lagging aggregate
            # read for a few seconds (panel/core/refresh_policy.py: client fences).
            if processed:
                _apply_client_fences(sid, processed)
            is_normalized = bool(srv is not None and server_is_v3(srv))
            if is_normalized:
                processed, normalized_block = snapshot_model.normalize_retained_block(
                    processed, sid)
                normalized_server_ids.add(sid)
                normalized_indexes[sid] = snapshot_model.build_retained_index(processed)
                probe_counts[sid] = {
                    'inbounds': len(processed),
                    'client_entities': len(normalized_block.get('clients') or {}),
                    'client_memberships': sum(
                        len(item.get('client_refs') or [])
                        for item in normalized_block.get('inbounds') or []),
                    'processed_client_rows': sum(
                        len(item.get('client_refs') or [])
                        for item in normalized_block.get('inbounds') or []),
                    'inflight_work': 1,
                    'retained_server_results': len(new_by_server),
                }
            else:
                normalized_server_ids.discard(sid)
                normalized_indexes.pop(sid, None)
                probe_counts[sid] = {
                    'inbounds': len(processed or []),
                    'legacy_client_rows': sum(
                        len(item.get('clients') or []) for item in processed or []),
                    'processed_client_rows': sum(
                        len(item.get('clients') or []) for item in processed or []),
                    'inflight_work': 1,
                    'retained_server_results': len(new_by_server),
                }
            previous_signature = _block_signature(existing_by_server.get(sid) or [])
            changed = _block_signature(processed) != previous_signature
            new_by_server[sid] = list(processed or [])
            refresh_policy.note_server_result(
                sid, True, duration_ms=duration_ms, changed=changed)
            _record_fetch_transitions(sid, processed)

            st = status_map.get(sid) or {"server_id": sid}
            status_payload = status_payload or {}
            st.update({
                "server_id": sid,
                "success": True,
                "stats": stats,
                "panel_type": getattr(srv, 'panel_type', None),
                "reachable": True,
                "reachable_error": None,
                "reachable_checked_at": now_iso,
                "error": None,
                "xui_version": status_payload.get('xui_version'),
                "xray_version": status_payload.get('xray_version'),
                "xray_state": status_payload.get('xray_state'),
                "xray_core": status_payload.get('xray_core'),
                "online_count": status_payload.get('online_count'),
                "panel_status_error": status_error if status_error else None,
                "panel_status_checked_at": now_iso
            })
            status_map[sid] = st
            return True

        # Backoff-skipped servers: mark unreachable up-front (keep their cached inbounds).
        for sid in skipped_ids:
            info = _backoff_get(sid)
            st = status_map.get(sid) or {"server_id": sid}
            st['reachable'] = False
            st['reachable_error'] = (info.get('last_error') or 'Backoff')
            st['reachable_checked_at'] = now_iso
            st['backoff_until'] = int(info.get('next_allowed_at', 0) or 0)
            status_map[sid] = st

        # Publish the seed/skip state immediately so a cold load shows structure fast.
        _commit_snapshot()

        # Fetch concurrently and commit after EACH server completes → the grid
        # fills in progressively instead of waiting for the whole fan-out.
        pending_ids = {int(s['id']) for s in server_dicts}
        last_publish = 0.0
        dirty_server_ids = set()

        def _publish_dirty():
            nonlocal last_publish
            with GLOBAL_REFRESH_LOCK:
                publishable = {
                    sid for sid in dirty_server_ids
                    if get_server_revision(sid) == refresh_revisions.get(sid, 0)
                }
                if not publishable:
                    dirty_server_ids.clear()
                    last_publish = time.time()
                    return
                expected = {sid: refresh_revisions.get(sid, 0) for sid in publishable}
                if publish_snapshot_to_redis(
                        publishable, expected_server_revisions=expected):
                    dirty_server_ids.difference_update(publishable)
                    for sid in publishable:
                        refresh_policy.note_snapshot_publish(sid)
                    refresh_policy.sync_event(
                        'sync.server.publish', level='debug',
                        servers=len(publishable),
                        server_ids=','.join(str(sid) for sid in sorted(publishable))[:200])
                    for sid in publishable:
                        if sid in probe_cycles:
                            memory_probe.record(
                                probe_cycles[sid], 'after_redis_publish',
                                counts=probe_counts.get(sid))
                else:
                    # A CAS failure means at least one mutation won the race. Drop
                    # those stale candidates; successful panel data is fetched again
                    # on the next refresh cycle.
                    for sid in list(publishable):
                        if get_server_revision(sid) != expected[sid]:
                            dirty_server_ids.discard(sid)
            last_publish = time.time()

        if server_dicts:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=panel_limits.refresh_worker_limit()) as executor:
                fetch_tickets = {}
                fetch_started = {}
                future_to_id = {}
                for srv in server_dicts:
                    srv_id = int(srv['id'])
                    probe_cycles[srv_id] = memory_probe.begin_cycle()
                    memory_probe.record(
                        probe_cycles[srv_id], 'idle_before_fetch',
                        counts=_snapshot_counts())
                    # Take the ticket BEFORE the read starts: the result is applied
                    # under this ticket, so an older read that returns late loses.
                    fetch_tickets[srv_id] = fetch_sequence.begin(srv_id)
                    fetch_started[srv_id] = time.time()
                    refresh_policy.note_fetch_started(srv_id)
                    future_to_id[executor.submit(fetch_worker, srv)] = srv_id
                for future in concurrent.futures.as_completed(future_to_id):
                    sid = future_to_id[future]
                    pending_ids.discard(sid)
                    try:
                        res = future.result()
                        if not (isinstance(res, tuple) and len(res) >= 7):
                            res = (sid, None, None, None, None, "Timeout", 'auto')
                    except Exception as e:
                        res = (sid, None, None, None, None, str(e) or "Timeout", 'auto')
                    raw_inbounds = res[1] if isinstance(res, tuple) and len(res) > 1 else None
                    memory_probe.record(
                        probe_cycles[sid], 'after_panel_fetch',
                        counts={'servers': 1,
                                'inbounds': len(raw_inbounds) if isinstance(raw_inbounds, list) else 0,
                                'raw_client_rows': _raw_counts(raw_inbounds),
                                'inflight_work': 1,
                                'retained_server_results': len(new_by_server)})
                    duration_ms = None
                    try:
                        duration_ms = int(
                            (time.time() - fetch_started.get(sid, time.time())) * 1000)
                    except Exception:
                        duration_ms = None
                    try:
                        applied = _apply_result(
                            sid, res, ticket=fetch_tickets.get(sid),
                            duration_ms=duration_ms)
                    except Exception:
                        app.logger.exception("Failed to apply fetch result for server %s", sid)
                        applied = False
                    memory_probe.record(
                        probe_cycles[sid], 'after_process_inbounds',
                        counts=probe_counts.get(sid))
                    _commit_snapshot()
                    memory_probe.record(
                        probe_cycles[sid], 'after_snapshot_commit',
                        counts=probe_counts.get(sid))
                    if progress_callback:
                        try:
                            srv = servers_by_id.get(sid)
                            progress_callback('server_done', {
                                'id': sid,
                                'name': getattr(srv, 'name', None) or f'Server {sid}',
                                'state': 'error' if res[5] else 'success',
                                'error': res[5] or None,
                            })
                        except Exception:
                            app.logger.exception('Failed to store refresh progress for server %s', sid)
                    if applied:
                        dirty_server_ids.add(sid)
                    nowt = time.time()
                    if nowt - last_publish >= 1.0:
                        _publish_dirty()
                    res = None
            future_to_id.clear()
            future = None
            raw_inbounds = None

        # Defensive: any server that never produced a result → timeout entry.
        for sid in list(pending_ids):
            _apply_result(sid, (sid, None, None, None, None, "Timeout", 'auto'))

        # Final authoritative commit + publish to the other workers (no-op w/o Redis).
        _commit_snapshot()
        _publish_dirty()
        for sid, cycle_id in probe_cycles.items():
            released_counts = dict(probe_counts.get(sid) or {})
            released_counts['inflight_work'] = 0
            memory_probe.record(
                cycle_id, 'after_worker_result_release', counts=released_counts)
            memory_probe.schedule_settled(
                cycle_id, counts=released_counts, delay=30.0)

    except Exception as e:
        app.logger.error("Background fetch error: %s", e)
    finally:
        with GLOBAL_REFRESH_LOCK:
            GLOBAL_SERVER_DATA['is_updating'] = False

def run_scheduler():
    from app import _cleanup_old_backups, _get_app_tzinfo, _parse_bool, app  # deferred: app-level helper, avoids circular import
    while True:
        with app.app_context():
            try:
                freq_setting = db.session.get(SystemSetting, 'backup_frequency')
                if freq_setting and freq_setting.value != 'disabled':
                    last_backup = db.session.get(SystemSetting, 'last_auto_backup')
                    
                    should_backup = False
                    now = datetime.now()
                    
                    if not last_backup:
                        should_backup = True
                    else:
                        last_time = datetime.fromisoformat(last_backup.value)
                        if freq_setting.value == 'daily' and (now - last_time) > timedelta(days=1):
                            should_backup = True
                        elif freq_setting.value == 'weekly' and (now - last_time) > timedelta(weeks=1):
                            should_backup = True
                        elif freq_setting.value == 'monthly' and (now - last_time) > timedelta(days=30):
                            should_backup = True
                            
                    if should_backup:
                        try:
                            filename = _create_database_backup_file('auto')
                        except Exception as e:
                            app.logger.error("Auto backup failed: %s", e)
                            filename = None

                        if filename:
                            # Update last backup time
                            if not last_backup:
                                last_backup = SystemSetting(key='last_auto_backup', value=now.isoformat())
                                db.session.add(last_backup)
                            else:
                                last_backup.value = now.isoformat()
                            db.session.commit()
                            app.logger.info("Auto backup created: %s", filename)

                # Backup retention cleanup (delete files older than N days)
                try:
                    if _parse_bool(_get_system_setting_value('backup_retention_enabled', 'false')):
                        rdays = _parse_int(_get_system_setting_value('backup_retention_days', '14'), 14, min_value=1, max_value=3650)
                        last_clean = _parse_iso_datetime(_get_system_setting_value('backup_last_cleanup', ''))
                        # run at most once every 6 hours
                        if (not last_clean) or (datetime.utcnow() - last_clean) >= timedelta(hours=6):
                            res = _cleanup_old_backups(rdays)
                            _set_system_setting_value('backup_last_cleanup', datetime.utcnow().isoformat())
                            db.session.commit()
                            if res.get('deleted'):
                                app.logger.info("[Backup retention] Deleted %s old backup(s), freed %s bytes", res['deleted'], res['freed_bytes'])
                except Exception as _ce:
                    app.logger.error("Backup retention error: %s", _ce)

                # Data retention: prune operational logs once a day, in bounded
                # batches, resuming through the system_migrations ledger.
                try:
                    from panel.services import retention as _retention
                    last_retention = _parse_iso_datetime(
                        _get_system_setting_value('retention_last_run', ''))
                    if ((not last_retention) or
                            (datetime.utcnow() - last_retention) >= timedelta(hours=24)):
                        summary = _retention.run(batch_size=500, max_batches=20)
                        _set_system_setting_value('retention_last_run',
                                                  datetime.utcnow().isoformat())
                        db.session.commit()
                        deleted = int(summary.get('deleted') or 0)
                        if deleted:
                            app.logger.info("[Retention] Deleted %s expired row(s): %s",
                                            deleted, sorted(
                                                name for name, item in
                                                (summary.get('policies') or {}).items()
                                                if item.get('deleted')))
                except Exception as _re:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass
                    app.logger.error("Data retention error: %s", _re)

                # Telegram backups
                tg_enabled = _parse_bool(_get_system_setting_value('telegram_backup_enabled', 'false'))
                if tg_enabled:
                    # Normalize any parsed datetime to naive-UTC for safe arithmetic
                    def _naive_utc(dt):
                        if not dt:
                            return None
                        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt

                    schedule_mode = (_get_system_setting_value('telegram_backup_schedule_mode', 'interval') or 'interval').strip().lower()
                    now_utc = datetime.utcnow()
                    last_run_dt = _naive_utc(_parse_iso_datetime(_get_system_setting_value('telegram_backup_last_run', '')))
                    last_attempt_dt = _naive_utc(_parse_iso_datetime(_get_system_setting_value('telegram_backup_last_attempt', '')))
                    # Retry throttle: never re-attempt more than once per 15 min on failure
                    attempt_ok = (not last_attempt_dt) or ((now_utc - last_attempt_dt) >= timedelta(minutes=15))
                    should_run = False

                    if schedule_mode == 'daily':
                        # Fire once per day at a fixed local time (server timezone).
                        daily_time = (_get_system_setting_value('telegram_backup_daily_time', '00:00') or '00:00').strip()
                        try:
                            th, tm = (int(x) for x in daily_time.split(':'))
                        except Exception:
                            th, tm = 0, 0
                        try:
                            tz_local = _get_app_tzinfo()
                        except Exception:
                            tz_local = timezone(timedelta(hours=3, minutes=30))
                        now_local = datetime.now(tz_local)
                        target_today = now_local.replace(hour=th, minute=tm, second=0, microsecond=0)
                        last_local = None
                        if last_run_dt:
                            last_local = last_run_dt.replace(tzinfo=timezone.utc).astimezone(tz_local)
                        already_done_today = bool(last_local and last_local.date() == now_local.date()
                                                  and last_local >= target_today)
                        if now_local >= target_today and not already_done_today and attempt_ok:
                            should_run = True
                    else:
                        tg_interval = _parse_int(
                            _get_system_setting_value('telegram_backup_interval_minutes', str(TELEGRAM_BACKUP_DEFAULT_INTERVAL_MINUTES)),
                            TELEGRAM_BACKUP_DEFAULT_INTERVAL_MINUTES,
                            min_value=1,
                            max_value=TELEGRAM_BACKUP_MAX_INTERVAL_MINUTES
                        )
                        if not last_run_dt:
                            should_run = attempt_ok
                        elif (now_utc - last_run_dt) >= timedelta(minutes=tg_interval) and attempt_ok:
                            should_run = True

                    if should_run:
                        # Record attempt time first so a failure doesn't trigger a
                        # per-minute retry storm (next try is throttled to +15 min).
                        try:
                            _set_system_setting_value('telegram_backup_last_attempt', datetime.utcnow().isoformat())
                            db.session.commit()
                        except Exception:
                            pass
                        result = _run_telegram_backup(trigger='scheduled')
                        if not result.get('success'):
                            app.logger.warning("Telegram backup failed: %s", result.get('error'))
                            
            except Exception as e:
                app.logger.error("Scheduler error: %s", e)
            
        time.sleep(60) # Check every minute

def update_session_lifetime():
    from app import app  # deferred: app-level helper, avoids circular import
    with app.app_context():
        try:
            # Check if table exists first to avoid error on fresh install
            inspector = inspect(db.engine)
            if 'system_settings' in inspector.get_table_names():
                setting = db.session.get(SystemSetting, 'session_timeout_hours')
                if setting:
                    hours = int(setting.value)
                    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=hours)
                    app.logger.info("Session lifetime updated to %s hours", hours)
        except Exception as e:
            app.logger.error("Error updating session lifetime: %s", e)


# ---------------------------------------------------------------------------
# Health Watchdog – background self-healing loop
# ---------------------------------------------------------------------------
HEALTH_CHECK_INTERVAL = 60  # seconds between checks

# Critical static files that must exist
_CRITICAL_STATIC_FILES = [
    'style.css',
    'tailwind.generated.css',
    'jquery-3.6.0.min.js',
    'jalalidatepicker.min.css',
    'jalalidatepicker.min.js',
]

def _health_check_db():
    """Verify DB connectivity. Auto-heal by recycling the connection pool."""
    from app import _add_health_log  # deferred: app-level helper, avoids circular import
    try:
        db.session.execute(text('SELECT 1'))
        db.session.rollback()
        return True, None
    except Exception as exc:
        error_msg = str(exc)
        # Auto-heal: dispose the pool so new connections are created
        try:
            db.session.rollback()
            db.engine.dispose()
            _add_health_log('warning', 'db', 'Database connection lost – pool recycled',
                            action_taken='Disposed connection pool and recycled',
                            details={'error': error_msg}, resolved=True)
            return False, error_msg
        except Exception as heal_exc:
            _add_health_log('critical', 'db', f'Database unreachable and auto-heal failed: {error_msg}',
                            action_taken=f'Heal attempt failed: {heal_exc}',
                            details={'error': error_msg, 'heal_error': str(heal_exc)})
            return False, error_msg


def _project_root():
    """Repo/app root (panel/jobs/ -> panel/ -> root)."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _health_check_static_files():
    """Ensure critical static files exist on disk."""
    from app import _add_health_log  # deferred: app-level helper, avoids circular import
    static_dir = os.path.join(_project_root(), 'static')
    missing = []
    for fname in _CRITICAL_STATIC_FILES:
        fpath = os.path.join(static_dir, fname)
        if not os.path.isfile(fpath):
            missing.append(fname)
    if missing:
        _add_health_log('error', 'static',
                        f'Missing critical static files: {", ".join(missing)}',
                        details={'missing': missing})
        return False, missing
    return True, None


def _health_check_disk():
    """Warn if disk usage is above 90%."""
    from app import _add_health_log  # deferred: app-level helper, avoids circular import
    try:
        usage = shutil.disk_usage(_project_root())
        pct = (usage.used / usage.total) * 100
        if pct > 95:
            _add_health_log('critical', 'disk',
                            f'Disk nearly full: {pct:.1f}% used',
                            details={'used_pct': round(pct, 1),
                                     'free_gb': round(usage.free / (1024**3), 2)})
            return False, pct
        elif pct > 90:
            _add_health_log('warning', 'disk',
                            f'Disk usage high: {pct:.1f}% used',
                            details={'used_pct': round(pct, 1),
                                     'free_gb': round(usage.free / (1024**3), 2)})
            return False, pct
        return True, round(pct, 1)
    except Exception as exc:
        return True, str(exc)  # non-fatal


def _health_check_servers():
    """Check reachability of enabled servers, log any that are down."""
    from app import _add_health_log  # deferred: app-level helper, avoids circular import
    try:
        servers = Server.query.filter_by(enabled=True).all()
    except Exception:
        return True, None  # if we can't query, the DB check will catch it
    down_servers = []
    for srv in servers:
        ok, err = _check_server_reachable(srv, timeout_sec=3.0)
        if not ok:
            down_servers.append({'id': srv.id, 'name': srv.name or srv.host, 'error': err})
    if down_servers:
        names = ', '.join(s['name'] for s in down_servers)
        _add_health_log('warning', 'server',
                        f'{len(down_servers)} server(s) unreachable: {names}',
                        details={'servers': down_servers})
        return False, down_servers
    return True, None


# TLS certificate monitoring is expensive relative to the 60 s health tick
# (it opens sockets), so it runs at most once per configured interval.
_CERT_CHECK_STATE = {'last_run': 0.0, 'summary': None}


def _tls_probe_targets():
    """https panel endpoints to probe: the public panel URL and each server."""
    from app import _public_base_url  # deferred: app-level helper
    targets = []
    try:
        public = (_public_base_url() or '').strip()
        if public.lower().startswith('https://'):
            targets.append(public)
    except Exception:
        pass
    try:
        for srv in Server.query.filter_by(enabled=True).all():
            host = (getattr(srv, 'host', '') or '').strip()
            if host.lower().startswith('https://'):
                targets.append(host)
    except Exception:
        pass
    return targets


def _certificate_alert_message(items):
    """Build a short, secret-free health-log message for unhealthy certs."""
    parts = []
    for item in items[:5]:
        label = item.get('host') or item.get('path') or 'certificate'
        if item.get('state') == 'expired':
            parts.append(f'{label}: expired')
        elif item.get('days_remaining') is not None:
            parts.append(f"{label}: {item['days_remaining']} day(s) left ({item.get('state')})")
        else:
            parts.append(f"{label}: {item.get('error_code') or item.get('state')}")
    suffix = '' if len(items) <= 5 else f' (+{len(items) - 5} more)'
    return 'TLS certificate attention needed: ' + ', '.join(parts) + suffix


def _unhealthy_certificate_items(report):
    """Flatten the report into the entries an operator has to act on."""
    items = []
    local = report.get('local') or {}
    if local.get('path') and local.get('state') in ('warning', 'critical', 'expired', 'error'):
        items.append({
            'scope': 'panel',
            'path': local.get('path'),
            'state': local.get('state'),
            'days_remaining': local.get('days_remaining'),
            'error_code': local.get('error_code'),
        })
    for entry in report.get('endpoints') or []:
        if entry.get('state') in ('warning', 'critical', 'expired', 'error'):
            items.append({
                'scope': 'panel-endpoint',
                'host': entry.get('host'),
                'port': entry.get('port'),
                'state': entry.get('state'),
                'days_remaining': entry.get('days_remaining'),
                'error_code': entry.get('error_code'),
            })
    return items


def _health_check_certificates(force=False):
    """Check the panel certificate and https panel endpoints for expiry.

    Never breaks the health cycle: any failure is a non-fatal detail. One
    HealthLog row (category 'tls') is written only when at least one
    certificate needs attention.
    """
    from app import (  # deferred: app-level helpers, avoids circular import
        _add_health_log, _autodetect_ssl_paths, _get_system_setting_value,
    )
    from panel.services import certificates

    now = time.monotonic()
    interval = certificates.check_interval_seconds()
    if not force and (now - float(_CERT_CHECK_STATE.get('last_run') or 0.0)) < interval:
        return True, _CERT_CHECK_STATE.get('summary')
    _CERT_CHECK_STATE['last_run'] = now
    try:
        cert_path = (_get_system_setting_value('ssl_cert_path', '') or '').strip()
        if not cert_path:
            cert_path, _key_path = _autodetect_ssl_paths()
        report = certificates.get_tls_report(
            refresh=True, cert_path=cert_path or None, endpoints=_tls_probe_targets(),
        )
    except Exception as exc:
        return True, str(exc)[:200]
    _CERT_CHECK_STATE['summary'] = report.get('summary')
    items = _unhealthy_certificate_items(report)
    if not items:
        return True, report.get('summary')
    level = 'critical' if any(
        item.get('state') in ('critical', 'expired') for item in items
    ) else 'warning'
    try:
        _add_health_log(level, 'tls', _certificate_alert_message(items),
                        details={'certificates': items})
    except Exception:
        pass
    return False, items


def _run_single_health_cycle(force_certificates=False):
    """Execute one full health-check cycle. Returns summary dict."""
    results = {}
    results['db'] = _health_check_db()
    results['static'] = _health_check_static_files()
    results['disk'] = _health_check_disk()
    results['servers'] = _health_check_servers()
    results['tls'] = _health_check_certificates(force=force_certificates)
    return results


def health_watchdog():
    """Long-running watchdog daemon – runs health checks every HEALTH_CHECK_INTERVAL seconds."""
    from app import _add_health_log, app  # deferred: app-level helper, avoids circular import
    with app.app_context():
        _add_health_log('info', 'general', 'Health watchdog started',
                        details={'interval_seconds': HEALTH_CHECK_INTERVAL})
        while True:
            try:
                time.sleep(HEALTH_CHECK_INTERVAL)
                _run_single_health_cycle()
                # One bounded memory sample per tick (the module throttles to a minute and
                # trims the ring to a hard cap): the trend is what separates "retained
                # snapshot" from "a leak", and it must not become a leak itself.
                try:
                    from panel.core import memory_report
                    memory_report.record_sample()
                except Exception:
                    pass
                # Prune old logs – keep last 500
                try:
                    count = HealthLog.query.count()
                    if count > 500:
                        cutoff = (HealthLog.query
                                  .order_by(HealthLog.id.desc())
                                  .offset(500)
                                  .first())
                        if cutoff:
                            HealthLog.query.filter(HealthLog.id <= cutoff.id).delete()
                            db.session.commit()
                except Exception:
                    db.session.rollback()
            except Exception as exc:
                app.logger.error("[HealthWatchdog] Error in cycle: %s", exc)
                try:
                    time.sleep(30)
                except Exception:
                    pass


_USAGE_HOURLY_RETENTION_HOURS = 48
_USAGE_DAILY_RETENTION_DAYS = 365
_USAGE_LEGACY_MIGRATION_KEY = 'usage_rollup_migration_v1'
_USAGE_LEGACY_MIGRATION_ID = 'usage-snapshots-to-rollups-v1'
_USAGE_TEHRAN_OFFSET = timedelta(hours=3, minutes=30)


def _usage_tehran_date(value: datetime):
    return (value + _USAGE_TEHRAN_OFFSET).date()


def _seconds_until_next_usage_hour(value=None):
    local = (value or datetime.utcnow()) + _USAGE_TEHRAN_OFFSET
    next_hour = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return max(1, int((next_hour - local).total_seconds()))


def _coerce_usage_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed.replace(tzinfo=None)


def _usage_account_points(inbounds):
    """Collapse v3's repeated account across inbounds to one canonical counter."""
    points = {}
    for inbound in inbounds or []:
        try:
            server_id = int(inbound.get('server_id'))
        except (TypeError, ValueError):
            continue
        tag = (inbound.get('remark') or inbound.get('tag') or '').strip() or f"inbound-{inbound.get('id', '')}"
        for client in inbound.get('clients') or []:
            sub_id = str(client.get('subId') or client.get('id') or '').strip()
            if not sub_id:
                continue
            up = max(0, int(client.get('up') or 0))
            down = max(0, int(client.get('down') or 0))
            total = up + down
            try:
                limit = int(client.get('totalGB') or 0) or None
            except (TypeError, ValueError):
                limit = None
            if limit and limit > 9_223_372_036_854_775_807:
                limit = None
            point = {
                'server_id': server_id, 'sub_id': sub_id, 'inbound_tag': tag,
                'upload_bytes': up, 'download_bytes': down, 'total_bytes': total,
                'remaining_bytes': max(limit - total, 0) if limit else None,
                'volume_limit_bytes': limit, 'client': client,
            }
            key = (server_id, sub_id)
            previous = points.get(key)
            if previous is None or (total, tag) > (previous['total_bytes'], previous['inbound_tag']):
                points[key] = point
    return points


def _usage_delta(current, previous):
    current = max(0, int(current or 0))
    previous = max(0, int(previous or 0))
    return current - previous if current >= previous else current


def _inferred_reset_from_counter(point, now):
    """Record a counter decrease as telemetry, never as a renewal (RFP section 33).

    A counter can move for reasons that are not a commercial renewal at all (one inbound
    reset, the canonical inbound changing, a panel restart). The collector therefore
    records an unverified ``inferred_reset`` signal, which the analytics layer ignores as
    a cycle boundary - only the explicit, verified mutation path opens a cycle. The
    business-event writer also skips the signal when a verified renewal was recorded
    moments ago, so one real renewal does not become two events.
    """
    client = point.get('client') or {}
    try:
        expiry_ts = int(client.get('expiryTimestamp') or client.get('expiryTime') or 0)
    except (TypeError, ValueError):
        expiry_ts = 0
    new_expiry_at = None
    unlimited_time = expiry_ts == 0
    if expiry_ts > 0:
        new_expiry_at = datetime.utcfromtimestamp(expiry_ts / 1000)
    return record_inferred_reset(
        server_id=point['server_id'],
        sub_id=point['sub_id'],
        client_uuid=str(point.get('client_uuid') or client.get('id') or '') or None,
        volume_bytes=point['volume_limit_bytes'],
        new_expiry_at=new_expiry_at,
        is_unlimited_volume=(point['volume_limit_bytes'] is None),
        is_unlimited_time=unlimited_time,
        renewed_at=now,
    )


def _collect_usage_rollups():
    """Update bounded hourly/daily aggregates without appending raw samples."""
    from app import app  # deferred: avoids circular import
    inbounds = GLOBAL_SERVER_DATA.get('inbounds') or []
    if not inbounds:
        app.logger.info('[UsageRollup] cache empty; skipping collection')
        return False
    now = datetime.utcnow()
    bucket_at = now.replace(minute=0, second=0, microsecond=0)
    usage_date = _usage_tehran_date(now)
    points = _usage_account_points(inbounds)
    if not points:
        return False

    if db.engine.dialect.name == 'postgresql':
        locked = db.session.execute(text('SELECT pg_try_advisory_xact_lock(73519041)')).scalar()
        if not locked:
            db.session.rollback()
            return False

    states = {(r.server_id, r.sub_id): r for r in UsageCounterState.query.all()}
    hourly = {(r.server_id, r.sub_id): r for r in UsageHourly.query.filter_by(bucket_at=bucket_at).all()}
    daily = {(r.server_id, r.sub_id): r for r in UsageDaily.query.filter_by(usage_date=usage_date).all()}
    reset_signal_count = 0

    for key, point in points.items():
        state = states.get(key)
        if state is None:
            state = UsageCounterState(
                server_id=point['server_id'], sub_id=point['sub_id'],
                inbound_tag=point['inbound_tag'], upload_bytes=point['upload_bytes'],
                download_bytes=point['download_bytes'], total_bytes=point['total_bytes'],
                remaining_bytes=point['remaining_bytes'], volume_limit_bytes=point['volume_limit_bytes'],
                observed_at=now,
            )
            db.session.add(state)
            states[key] = state
            delta_up = delta_down = 0
            opening_up, opening_down = point['upload_bytes'], point['download_bytes']
        else:
            delta_up = _usage_delta(point['upload_bytes'], state.upload_bytes)
            delta_down = _usage_delta(point['download_bytes'], state.download_bytes)
            opening_up, opening_down = state.upload_bytes, state.download_bytes
            if point['total_bytes'] < int(state.total_bytes or 0) and int(state.total_bytes or 0) > 0:
                # Telemetry signal only: an explicit verified renewal is what opens a
                # recommendation cycle (RFP sections 5 and 33).
                if _inferred_reset_from_counter(point, now) is not None:
                    reset_signal_count += 1

        hour = hourly.get(key)
        if hour is None:
            hour = UsageHourly(
                server_id=point['server_id'], sub_id=point['sub_id'], inbound_tag=point['inbound_tag'],
                bucket_at=bucket_at, upload_bytes=delta_up, download_bytes=delta_down,
                remaining_bytes=point['remaining_bytes'], volume_limit_bytes=point['volume_limit_bytes'],
                sample_count=1, updated_at=now,
            )
            db.session.add(hour)
            hourly[key] = hour
        else:
            hour.upload_bytes += delta_up
            hour.download_bytes += delta_down
            hour.inbound_tag = point['inbound_tag']
            hour.remaining_bytes = point['remaining_bytes']
            hour.volume_limit_bytes = point['volume_limit_bytes']
            hour.sample_count += 1
            hour.updated_at = now

        day = daily.get(key)
        if day is None:
            day = UsageDaily(
                server_id=point['server_id'], sub_id=point['sub_id'], inbound_tag=point['inbound_tag'],
                usage_date=usage_date, upload_bytes=delta_up, download_bytes=delta_down,
                opening_upload_bytes=opening_up, opening_download_bytes=opening_down,
                closing_upload_bytes=point['upload_bytes'], closing_download_bytes=point['download_bytes'],
                remaining_bytes=point['remaining_bytes'], volume_limit_bytes=point['volume_limit_bytes'],
                sample_count=1, first_observed_at=now, last_observed_at=now,
            )
            db.session.add(day)
            daily[key] = day
        else:
            day.upload_bytes += delta_up
            day.download_bytes += delta_down
            day.inbound_tag = point['inbound_tag']
            day.closing_upload_bytes = point['upload_bytes']
            day.closing_download_bytes = point['download_bytes']
            day.remaining_bytes = point['remaining_bytes']
            day.volume_limit_bytes = point['volume_limit_bytes']
            day.sample_count += 1
            day.last_observed_at = now

        state.inbound_tag = point['inbound_tag']
        state.upload_bytes = point['upload_bytes']
        state.download_bytes = point['download_bytes']
        state.total_bytes = point['total_bytes']
        state.remaining_bytes = point['remaining_bytes']
        state.volume_limit_bytes = point['volume_limit_bytes']
        state.observed_at = now

    UsageHourly.query.filter(UsageHourly.bucket_at < now - timedelta(hours=_USAGE_HOURLY_RETENTION_HOURS)).delete(synchronize_session=False)
    UsageDaily.query.filter(UsageDaily.usage_date < usage_date - timedelta(days=_USAGE_DAILY_RETENTION_DAYS)).delete(synchronize_session=False)
    UsageCounterState.query.filter(UsageCounterState.observed_at < now - timedelta(days=30)).delete(synchronize_session=False)
    db.session.commit()
    app.logger.info('[UsageRollup] updated accounts=%s inferred_resets=%s', len(points), reset_signal_count)
    return True


def _take_usage_snapshots():
    return _collect_usage_rollups()


def _legacy_usage_table_name():
    try:
        tables = set(inspect(db.engine).get_table_names())
        if 'usage_snapshots' in tables:
            return 'usage_snapshots'
        if 'usage_snapshots_legacy' in tables:
            return 'usage_snapshots_legacy'
    except Exception:
        pass
    return None


def _legacy_usage_table_exists():
    return bool(_legacy_usage_table_name())


def _usage_migration_record(create=True):
    record = SystemMigration.query.filter_by(migration_id=_USAGE_LEGACY_MIGRATION_ID).first()
    if record is None and create:
        record = SystemMigration(migration_id=_USAGE_LEGACY_MIGRATION_ID, status='pending', phase='preflight')
        db.session.add(record)
        db.session.commit()
    return record


def get_usage_migration_status():
    """Return a JSON-safe status for the maintenance CLI and diagnostics."""
    table_name = _legacy_usage_table_name()
    record = _usage_migration_record(create=False)
    return {
        'migrationId': _USAGE_LEGACY_MIGRATION_ID,
        'required': bool(table_name),
        'sourceTable': table_name,
        'status': record.status if record else ('pending' if table_name else 'complete'),
        'phase': record.phase if record else None,
        'processedRows': int(record.processed_rows or 0) if record else 0,
        'totalRows': int(record.total_rows) if record and record.total_rows is not None else None,
        'lastError': record.last_error if record else None,
        'startedAt': record.started_at.isoformat() if record and record.started_at else None,
        'updatedAt': record.updated_at.isoformat() if record and record.updated_at else None,
        'finishedAt': record.finished_at.isoformat() if record and record.finished_at else None,
    }


def _migrate_legacy_usage_snapshots_v248():
    """Stream raw legacy rows into rollups, then remove the obsolete table."""
    from app import app  # deferred: avoids circular import
    if not _legacy_usage_table_exists():
        _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'complete')
        db.session.commit()
        return
    app.logger.info('[UsageRollup] migrating legacy usage_snapshots...')
    _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'running')
    UsageHourly.query.delete(synchronize_session=False)
    UsageDaily.query.delete(synchronize_session=False)
    UsageCounterState.query.delete(synchronize_session=False)
    db.session.commit()

    sql = text('''
        SELECT server_id, sub_id, inbound_tag, recorded_at,
               upload_bytes, download_bytes, total_bytes,
               remaining_bytes, volume_limit_bytes
        FROM usage_snapshots
        ORDER BY server_id, sub_id, recorded_at, total_bytes DESC, id DESC
    ''')
    now = datetime.utcnow()
    hourly_cutoff = now - timedelta(hours=_USAGE_HOURLY_RETENTION_HOURS)
    daily_batch, hourly_batch, state_batch = [], [], []
    current_key = current_ts = None
    prev_up = prev_down = None
    day_acc = hour_acc = last_point = None
    processed = 0

    def flush_batches(force=False):
        wrote = False
        for batch in (daily_batch, hourly_batch, state_batch):
            if batch and (force or len(batch) >= 1000):
                db.session.bulk_save_objects(batch)
                batch.clear()
                wrote = True
        if wrote:
            db.session.commit()

    def finish_hour():
        nonlocal hour_acc
        if hour_acc:
            hourly_batch.append(UsageHourly(**hour_acc))
            hour_acc = None

    def finish_day():
        nonlocal day_acc
        if day_acc:
            daily_batch.append(UsageDaily(**day_acc))
            day_acc = None

    def finish_account():
        if current_key is None:
            return
        finish_hour()
        finish_day()
        if last_point:
            state_batch.append(UsageCounterState(
                server_id=current_key[0], sub_id=current_key[1], inbound_tag=last_point['tag'],
                upload_bytes=last_point['up'], download_bytes=last_point['down'],
                total_bytes=last_point['up'] + last_point['down'],
                remaining_bytes=last_point['remaining'], volume_limit_bytes=last_point['limit'],
                observed_at=last_point['ts'],
            ))
        flush_batches()

    with db.engine.connect().execution_options(stream_results=True) as conn:
        result = conn.execute(sql)
        while True:
            rows = result.fetchmany(5000)
            if not rows:
                break
            processed += len(rows)
            if processed % 1_000_000 < len(rows):
                app.logger.info('[UsageRollup] migrated %s legacy rows', f'{processed:,}')
            for row in rows:
                key = (int(row[0]), str(row[1]))
                ts = _coerce_usage_datetime(row[3])
                if key != current_key:
                    finish_account()
                    current_key, current_ts = key, None
                    prev_up = prev_down = None
                    day_acc = hour_acc = last_point = None
                if ts == current_ts:
                    continue
                current_ts = ts
                up, down = int(row[4] or 0), int(row[5] or 0)
                delta_up = _usage_delta(up, prev_up) if prev_up is not None else 0
                delta_down = _usage_delta(down, prev_down) if prev_down is not None else 0
                day = _usage_tehran_date(ts)
                hour = ts.replace(minute=0, second=0, microsecond=0)
                tag = row[2]

                if day_acc is None or day_acc['usage_date'] != day:
                    finish_day()
                    day_acc = dict(
                        server_id=key[0], sub_id=key[1], inbound_tag=tag, usage_date=day,
                        upload_bytes=0, download_bytes=0,
                        opening_upload_bytes=(prev_up if prev_up is not None else up),
                        opening_download_bytes=(prev_down if prev_down is not None else down),
                        closing_upload_bytes=up, closing_download_bytes=down,
                        remaining_bytes=row[7], volume_limit_bytes=row[8], sample_count=0,
                        first_observed_at=ts, last_observed_at=ts,
                    )
                day_acc['upload_bytes'] += delta_up
                day_acc['download_bytes'] += delta_down
                day_acc['closing_upload_bytes'] = up
                day_acc['closing_download_bytes'] = down
                day_acc['remaining_bytes'] = row[7]
                day_acc['volume_limit_bytes'] = row[8]
                day_acc['inbound_tag'] = tag
                day_acc['sample_count'] += 1
                day_acc['last_observed_at'] = ts

                if ts >= hourly_cutoff:
                    if hour_acc is None or hour_acc['bucket_at'] != hour:
                        finish_hour()
                        hour_acc = dict(
                            server_id=key[0], sub_id=key[1], inbound_tag=tag, bucket_at=hour,
                            upload_bytes=0, download_bytes=0, remaining_bytes=row[7],
                            volume_limit_bytes=row[8], sample_count=0, updated_at=ts,
                        )
                    hour_acc['upload_bytes'] += delta_up
                    hour_acc['download_bytes'] += delta_down
                    hour_acc['remaining_bytes'] = row[7]
                    hour_acc['volume_limit_bytes'] = row[8]
                    hour_acc['inbound_tag'] = tag
                    hour_acc['sample_count'] += 1
                    hour_acc['updated_at'] = ts

                prev_up, prev_down = up, down
                last_point = {'tag': tag, 'up': up, 'down': down, 'remaining': row[7], 'limit': row[8], 'ts': ts}
    finish_account()
    flush_batches(force=True)
    with db.engine.begin() as conn:
        conn.execute(text('DROP TABLE usage_snapshots'))
    _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'complete')
    db.session.commit()
    app.logger.info('[UsageRollup] legacy migration complete; raw table dropped')


def _migrate_legacy_usage_snapshots(finalize=True, batch_accounts=10):
    """Convert raw snapshots in resumable batches, validate, then reclaim them."""
    from app import app  # deferred: avoids circular import
    source_table = _legacy_usage_table_name()
    if not source_table:
        _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'complete')
        record = _usage_migration_record(create=False)
        if record and record.status != 'complete':
            record.status = 'complete'
            record.phase = 'cleanup_complete'
            record.finished_at = datetime.utcnow()
        db.session.commit()
        return get_usage_migration_status()

    lock_fd = None
    try:
        import fcntl
        from panel.core.runtime_files import open_private_lock
        lock_fd = open_private_lock('usage-migration.lock')
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            app.logger.info('[UsageRollup] migration already running in another process')
            lock_fd.close()
            return get_usage_migration_status()
    except (ImportError, OSError):
        if lock_fd:
            lock_fd.close()
        lock_fd = None

    record = _usage_migration_record()
    try:
        try:
            cursor = json.loads(record.cursor_json or '{}')
        except Exception:
            cursor = {}
        cursor_server = cursor.get('server_id')
        cursor_sub = cursor.get('sub_id')

        if not cursor and not int(record.processed_rows or 0):
            # A pre-ledger 2.4.8 attempt may have left partial targets behind.
            UsageHourly.query.delete(synchronize_session=False)
            UsageDaily.query.delete(synchronize_session=False)
            UsageCounterState.query.delete(synchronize_session=False)
            record.total_rows = int(db.session.execute(
                text(f'SELECT COUNT(*) FROM {source_table}')
            ).scalar() or 0)
            db.session.commit()

        record.status = 'running'
        record.phase = 'backfill'
        record.started_at = record.started_at or datetime.utcnow()
        record.last_error = None
        _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'running')
        db.session.commit()
        app.logger.info('[UsageRollup] migrating %s; resume=%s', source_table, cursor or "start")

        hourly_cutoff = datetime.utcnow() - timedelta(hours=_USAGE_HOURLY_RETENTION_HOURS)
        daily_cutoff = _usage_tehran_date(datetime.utcnow()) - timedelta(days=_USAGE_DAILY_RETENTION_DAYS)
        while True:
            params = {'limit': max(1, min(int(batch_accounts), 1000))}
            where = ''
            if cursor_server is not None:
                where = ('WHERE (server_id > :cursor_server OR '
                         '(server_id = :cursor_server AND sub_id > :cursor_sub))')
                params.update(cursor_server=cursor_server, cursor_sub=cursor_sub)
            keys = db.session.execute(text(f'''
                SELECT server_id, sub_id FROM {source_table} {where}
                GROUP BY server_id, sub_id
                ORDER BY server_id, sub_id
                LIMIT :limit
            '''), params).fetchall()
            if not keys:
                break

            last_server, last_sub = int(keys[-1][0]), str(keys[-1][1])
            range_params = {'last_server': last_server, 'last_sub': last_sub}
            lower = ''
            if cursor_server is not None:
                lower = ('AND (server_id > :cursor_server OR '
                         '(server_id = :cursor_server AND sub_id > :cursor_sub))')
                range_params.update(cursor_server=cursor_server, cursor_sub=cursor_sub)
            rows = db.session.execute(text(f'''
                SELECT server_id, sub_id, inbound_tag, recorded_at,
                       upload_bytes, download_bytes, total_bytes,
                       remaining_bytes, volume_limit_bytes
                FROM {source_table}
                WHERE (server_id < :last_server OR
                       (server_id = :last_server AND sub_id <= :last_sub))
                  {lower}
                ORDER BY server_id, sub_id, recorded_at, total_bytes DESC, id DESC
            '''), range_params).fetchall()

            for model in (UsageHourly, UsageDaily, UsageCounterState):
                conditions = [and_(model.server_id == int(k[0]), model.sub_id == str(k[1])) for k in keys]
                model.query.filter(or_(*conditions)).delete(synchronize_session=False)

            daily_batch, hourly_batch, state_batch = [], [], []
            current_key = current_ts = None
            prev_up = prev_down = None
            day_acc = hour_acc = last_point = None

            def finish_hour():
                nonlocal hour_acc
                if hour_acc:
                    hourly_batch.append(UsageHourly(**hour_acc))
                    hour_acc = None

            def finish_day():
                nonlocal day_acc
                if day_acc:
                    daily_batch.append(UsageDaily(**day_acc))
                    day_acc = None

            def finish_account():
                if current_key is None:
                    return
                finish_hour()
                finish_day()
                if last_point:
                    state_batch.append(UsageCounterState(
                        server_id=current_key[0], sub_id=current_key[1], inbound_tag=last_point['tag'],
                        upload_bytes=last_point['up'], download_bytes=last_point['down'],
                        total_bytes=last_point['up'] + last_point['down'],
                        remaining_bytes=last_point['remaining'], volume_limit_bytes=last_point['limit'],
                        observed_at=last_point['ts'],
                    ))

            for row in rows:
                key = (int(row[0]), str(row[1]))
                ts = _coerce_usage_datetime(row[3])
                if key != current_key:
                    finish_account()
                    current_key, current_ts = key, None
                    prev_up = prev_down = None
                    day_acc = hour_acc = last_point = None
                if ts == current_ts:
                    continue
                current_ts = ts
                up, down = int(row[4] or 0), int(row[5] or 0)
                delta_up = _usage_delta(up, prev_up) if prev_up is not None else 0
                delta_down = _usage_delta(down, prev_down) if prev_down is not None else 0
                day = _usage_tehran_date(ts)
                hour = ts.replace(minute=0, second=0, microsecond=0)
                tag = row[2]

                if day >= daily_cutoff:
                    if day_acc is None or day_acc['usage_date'] != day:
                        finish_day()
                        day_acc = dict(
                            server_id=key[0], sub_id=key[1], inbound_tag=tag, usage_date=day,
                            upload_bytes=0, download_bytes=0,
                            opening_upload_bytes=(prev_up if prev_up is not None else up),
                            opening_download_bytes=(prev_down if prev_down is not None else down),
                            closing_upload_bytes=up, closing_download_bytes=down,
                            remaining_bytes=row[7], volume_limit_bytes=row[8], sample_count=0,
                            first_observed_at=ts, last_observed_at=ts,
                        )
                    day_acc['upload_bytes'] += delta_up
                    day_acc['download_bytes'] += delta_down
                    day_acc['closing_upload_bytes'] = up
                    day_acc['closing_download_bytes'] = down
                    day_acc['remaining_bytes'] = row[7]
                    day_acc['volume_limit_bytes'] = row[8]
                    day_acc['inbound_tag'] = tag
                    day_acc['sample_count'] += 1
                    day_acc['last_observed_at'] = ts

                if ts >= hourly_cutoff:
                    if hour_acc is None or hour_acc['bucket_at'] != hour:
                        finish_hour()
                        hour_acc = dict(
                            server_id=key[0], sub_id=key[1], inbound_tag=tag, bucket_at=hour,
                            upload_bytes=0, download_bytes=0, remaining_bytes=row[7],
                            volume_limit_bytes=row[8], sample_count=0, updated_at=ts,
                        )
                    hour_acc['upload_bytes'] += delta_up
                    hour_acc['download_bytes'] += delta_down
                    hour_acc['remaining_bytes'] = row[7]
                    hour_acc['volume_limit_bytes'] = row[8]
                    hour_acc['inbound_tag'] = tag
                    hour_acc['sample_count'] += 1
                    hour_acc['updated_at'] = ts

                prev_up, prev_down = up, down
                last_point = {'tag': tag, 'up': up, 'down': down,
                              'remaining': row[7], 'limit': row[8], 'ts': ts}

            finish_account()
            db.session.bulk_save_objects(daily_batch)
            db.session.bulk_save_objects(hourly_batch)
            db.session.bulk_save_objects(state_batch)
            record.cursor_json = json.dumps({'server_id': last_server, 'sub_id': last_sub})
            record.processed_rows = int(record.processed_rows or 0) + len(rows)
            record.updated_at = datetime.utcnow()
            db.session.commit()
            cursor_server, cursor_sub = last_server, last_sub
            app.logger.info('[UsageRollup] progress %s/%s rows', f'{record.processed_rows:,}', f'{record.total_rows or 0:,}')

        record.phase = 'validation'
        db.session.commit()
        source_rows = int(db.session.execute(text(f'SELECT COUNT(*) FROM {source_table}')).scalar() or 0)
        source_accounts = int(db.session.execute(text(f'''
            SELECT COUNT(*) FROM (
                SELECT server_id, sub_id FROM {source_table} GROUP BY server_id, sub_id
            ) AS legacy_accounts
        ''')).scalar() or 0)
        target_accounts = int(UsageCounterState.query.count())
        if int(record.processed_rows or 0) != source_rows:
            raise RuntimeError(f'row validation failed: source={source_rows}, processed={record.processed_rows}')
        if target_accounts < source_accounts:
            raise RuntimeError(f'account validation failed: source={source_accounts}, target={target_accounts}')

        record.status = 'ready'
        record.phase = 'validated'
        record.details_json = json.dumps({'sourceRows': source_rows, 'sourceAccounts': source_accounts,
                                          'targetAccounts': target_accounts})
        db.session.commit()
        if finalize:
            with db.engine.begin() as conn:
                conn.execute(text(f'DROP TABLE {source_table}'))
            record.status = 'complete'
            record.phase = 'cleanup_complete'
            record.finished_at = datetime.utcnow()
            _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'complete')
            db.session.commit()
            app.logger.info('[UsageRollup] validation passed; legacy source dropped')
        return get_usage_migration_status()
    except Exception as exc:
        db.session.rollback()
        record = _usage_migration_record()
        record.status = 'failed'
        record.last_error = str(exc)[:4000]
        record.updated_at = datetime.utcnow()
        _set_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, 'failed')
        db.session.commit()
        raise
    finally:
        if lock_fd:
            try:
                import fcntl
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fd.close()


def usage_snapshot_worker():
    """Singleton daemon maintaining compact hourly and daily usage rollups."""
    from app import _add_health_log, app  # deferred: app-level helper, avoids circular import
    app.logger.info('[UsageRollup] singleton worker started (PID=%s)', os.getpid())
    # Give the post-update systemd unit first chance to own the migration. Old
    # updater scripts do not install that unit, so this becomes their fallback.
    try:
        with app.app_context():
            maintenance_needed = _legacy_usage_table_exists()
    except Exception:
        maintenance_needed = False
    if maintenance_needed:
        time.sleep(15)
    while True:
        try:
            with app.app_context():
                if (_get_system_setting_value(_USAGE_LEGACY_MIGRATION_KEY, '') == 'complete'
                        and not _legacy_usage_table_exists()):
                    break
                _migrate_legacy_usage_snapshots()
                if not _legacy_usage_table_exists():
                    break
        except Exception as exc:
            app.logger.error('[UsageRollup] legacy migration failed: %s', exc)
            try:
                with app.app_context():
                    db.session.rollback()
            except Exception:
                pass
        # If systemd owns the migration lock, do not let live collection write
        # into the same rollup tables. Retry until maintenance finishes.
        time.sleep(30)

    waited = 0
    while waited < 600 and not GLOBAL_SERVER_DATA.get('inbounds'):
        time.sleep(30)
        waited += 30
    if not GLOBAL_SERVER_DATA.get('inbounds'):
        try:
            with app.app_context():
                # The fetch acquires its own guard for the duration of the I/O.
                fetch_and_update_global_data(force=True)
        except Exception as exc:
            app.logger.error('[UsageRollup] initial fetch failed: %s', exc)

    while True:
        try:
            with app.app_context():
                _collect_usage_rollups()
            # Align collection to Tehran hour boundaries. In particular, the
            # 00:00 sample closes the previous day with minimal attribution skew.
            time.sleep(_seconds_until_next_usage_hour())
        except Exception as exc:
            app.logger.error('[UsageRollup] worker error: %s', exc)
            try:
                with app.app_context():
                    db.session.rollback()
                    _add_health_log('warning', 'snapshot', 'Usage rollup failed', details={'error': str(exc)})
            except Exception:
                pass
            time.sleep(60)


# File handles kept open so fcntl locks are held for the process lifetime.
_SINGLETON_LOCK_FDS = {}
# Why a singleton lock could not be used (permissions, read-only dir). Reported by
# worker_inventory() so an operator can see that the fail-open path was taken.
_SINGLETON_ERRORS = {}

def _claim_singleton(name):
    """Try to claim exclusive ownership of a singleton background thread.

    A non-blocking fcntl exclusive lock on a runtime file means:
    - only one gunicorn worker wins (returns True);
    - if that worker dies, the OS releases the lock automatically;
    - the others return False and skip starting the thread.

    A lock file that cannot be created or flocked at all (read-only directory,
    permissions, no locks available) is a deployment fault rather than contention:
    losing the worker would silently disable backups and automation, so it fails
    open and records the reason for the doctor payload. Platforms without fcntl
    (Windows development) always fail open.
    """
    try:
        from app import app  # deferred: avoids circular import
        import fcntl as _fcntl
        from panel.core.runtime_files import open_private_lock
    except ImportError:
        return True

    try:
        fh = open_private_lock('%s.lock' % name, 'w')
    except (IOError, OSError) as exc:
        _SINGLETON_ERRORS[name] = 'lock file unavailable: %s' % exc
        _warn_singleton(app, name, exc)
        return True

    try:
        _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except (IOError, OSError) as exc:
        fh.close()
        if getattr(exc, 'errno', None) in (errno.EAGAIN, errno.EACCES):
            # Another worker already holds the lock
            return False
        _SINGLETON_ERRORS[name] = 'flock failed: %s' % exc
        _warn_singleton(app, name, exc)
        return True

    fh.write(str(os.getpid()))
    fh.flush()
    _SINGLETON_LOCK_FDS[name] = fh  # keep open — releasing closes the lock
    try:
        app.logger.info("[Singleton] PID %s owns %s", os.getpid(), name)
    except Exception:
        pass
    return True


def _warn_singleton(app, name, exc):
    try:
        app.logger.warning(
            '[Singleton] %s cannot use its lock file (%s); running it anyway.', name, exc)
    except Exception:
        pass


# Process-local inventory of the background workers this process started. It is
# what /api/doctor reports, so an operator can see which process owns which
# singleton instead of guessing from the logs.
_WORKER_REGISTRY = {}
_WORKER_REGISTRY_LOCK = threading.Lock()


def _record_worker(name, info):
    with _WORKER_REGISTRY_LOCK:
        _WORKER_REGISTRY[name] = info


def _start_worker(name, target, *, singleton=False):
    """Start one background worker and record it in the process inventory.

    A singleton worker another process owns is recorded as skipped; a worker
    whose thread cannot start is recorded as failed. Returns True when a thread
    was actually started.
    """
    from app import app  # deferred: avoids circular import
    if singleton and not _claim_singleton(name):
        _record_worker(name, {"state": "skipped", "singleton": True,
                              "reason": "owned by another process"})
        try:
            app.logger.info("[Singleton] %s already owned by another worker, skipping.", name)
        except Exception:
            pass
        return False
    try:
        thread = threading.Thread(target=target, name="eve-%s" % name, daemon=True)
        thread.start()
    except Exception as exc:
        _record_worker(name, {"state": "failed", "singleton": bool(singleton),
                              "error": str(exc)[:200]})
        try:
            app.logger.error("Failed to start %s thread: %s", name, exc)
        except Exception:
            pass
        return False
    _record_worker(name, {
        "state": "started",
        "singleton": bool(singleton),
        "thread": thread.name,
        "started_at": datetime.utcnow().isoformat() + "Z",
    })
    try:
        app.logger.info("[Worker] started %s%s", name, " (singleton)" if singleton else "")
    except Exception:
        pass
    return True


def worker_inventory():
    """Background workers and singleton locks of this process (diagnostics)."""
    try:
        from app import PROCESS_ROLE  # deferred: app-level constant
        role = PROCESS_ROLE
    except Exception:
        role = "unknown"
    alive_names = {thread.name for thread in threading.enumerate() if thread.is_alive()}
    with _WORKER_REGISTRY_LOCK:
        workers = {name: dict(info) for name, info in _WORKER_REGISTRY.items()}
    for info in workers.values():
        info["alive"] = bool(info.get("thread")) and info["thread"] in alive_names
    return {
        "pid": os.getpid(),
        "process_role": role,
        "threads_started": bool(BACKGROUND_THREADS_STARTED),
        "singletons_owned": sorted(_SINGLETON_LOCK_FDS),
        "singleton_errors": dict(_SINGLETON_ERRORS),
        "workers": workers,
    }

# ---------------------------------------------------------------------------
# Eve Pulse scheduler – drains queued probe runs and fires scheduled probes.
# Runs inside the background process only (started by
# ensure_background_threads_started); tests call pulse_scheduler_tick()
# directly with DISABLE_BACKGROUND_THREADS set.
# ---------------------------------------------------------------------------
PULSE_WORKER_POLL_SECONDS = 30


def _pulse_maybe_alert(run):
    """Send the Telegram alert when a finished run crosses the thresholds."""
    from app import _pulse_send_telegram_alert  # deferred: keeps patch('app._pulse_send_telegram_alert') working
    settings = get_pulse_settings(create=False)
    summary = run.summary()
    down = int(summary.get('down') or 0)
    degraded = int(summary.get('degraded') or 0)
    alert_down = down > 0 and (settings.alert_on_down if settings else True)
    alert_degraded = degraded > 0 and bool(settings and settings.alert_on_degraded)
    if not (alert_down or alert_degraded):
        return

    offenders = [rec for rec in run.results if rec.verdict in ('down', 'degraded')]
    offenders.sort(key=lambda rec: (rec.verdict != 'down', -(rec.loss_pct or 0)))
    lines = [
        f'📡 Pulse alert — {run.server_name or "server"} (run #{run.id})',
        f"healthy: {int(summary.get('healthy') or 0)} | degraded: {degraded} | down: {down}",
    ]
    for rec in offenders[:5]:
        parts = [f'{rec.config_label or "?"}: {rec.verdict}']
        if rec.latency_avg_ms is not None:
            parts.append(f'{rec.latency_avg_ms:.0f}ms')
        if rec.loss_pct is not None:
            parts.append(f'loss {rec.loss_pct:.0f}%')
        if rec.error:
            parts.append(str(rec.error)[:80])
        lines.append('• ' + ' | '.join(parts))
    _pulse_send_telegram_alert(run, '\n'.join(lines))


def _pulse_send_telegram_alert(run, text):
    """Deliver a pulse alert to every enabled global admin via the central bot."""
    from app import _telegram_bot_api_client, app  # deferred: app-level helper, avoids circular import
    if not (text or '').strip():
        return
    bot = _notification_bot_for_reseller(None)
    if bot is None:
        return
    api = _telegram_bot_api_client(bot)
    for admin in Admin.query.filter_by(enabled=True).all():
        role = str(admin.role or '').lower()
        if not (admin.is_superadmin or role in ('admin', 'superadmin')):
            continue
        try:
            chat_id = int(str(admin.telegram_id or '').strip())
            if chat_id <= 0:
                continue
        except (TypeError, ValueError):
            continue
        try:
            api.send_message(chat_id, text)
        except Exception as exc:
            app.logger.warning('[pulse] alert to admin %s failed: %s', admin.id, exc)


def pulse_scheduler_tick(now=None):
    """One scheduler pass: enqueue due scheduled runs, then drain the queue.

    Called by pulse_scheduler_worker (background thread) and directly by tests.
    Web-triggered runs are queued as status='queued' PulseRun rows so the web
    worker never blocks on probing.
    """
    from app import _pulse_enqueue_targets, _pulse_maybe_alert, app  # deferred: app-level helper, avoids circular import
    import pulse_runner  # lazy: pulse_runner imports app
    now = now or datetime.utcnow()

    # Reusable templates are the explicit scheduler: every saved target is
    # enqueued in its stored order, with its exact config selection.
    for template in PulseTemplate.query.filter_by(schedule_enabled=True).all():
        interval = max(5, int(template.interval_minutes or 60))
        due = (template.last_run_at is None
               or (now - template.last_run_at) >= timedelta(minutes=interval))
        if not due or not template.targets():
            continue
        _pulse_enqueue_targets(
            template.targets(), profile=template.profile, vantage=template.vantage,
            sites=template.sites(), triggered_by='schedule', template_name=template.name,
            download_bytes=template.download_bytes or 10_000_000,
            upload_bytes=template.upload_bytes or 2_000_000)
        template.last_run_at = now
        db.session.commit()

    settings = get_pulse_settings(create=False)
    if settings and settings.enabled:
        interval = max(5, int(settings.interval_minutes or 60))
        due = (settings.last_run_at is None
               or (now - settings.last_run_at) >= timedelta(minutes=interval))
        if due:
            if settings.server_id:
                target = db.session.get(Server, settings.server_id)
                targets = [target] if target and target.enabled else []
            else:
                targets = Server.query.filter_by(enabled=True).all()
            for server in targets:
                db.session.add(PulseRun(
                    server_id=server.id,
                    server_name=server.name,
                    scope='inbound' if settings.inbound_id else 'server',
                    profile=settings.profile or 'quick',
                    vantage='local',
                    status='queued',
                    triggered_by='schedule',
                    params_json=json.dumps({
                        'inbound_id': settings.inbound_id,
                        'limit': settings.probe_limit or 10,
                        'sites': settings.sites(),
                    }, ensure_ascii=False),
                ))
            settings.last_run_at = now
            db.session.commit()

    # Drain the queue sequentially — one probe run at a time. Remote runs
    # (vantage 'agent:<name>') are claimed by their agents instead.
    while True:
        run = (PulseRun.query.filter_by(status='queued', vantage='local')
               .order_by(PulseRun.created_at.asc(), PulseRun.id.asc())
               .first())
        if run is None:
            break
        run.status = 'running'
        db.session.commit()
        try:
            pulse_runner.execute_queued_run(run)
        except Exception as exc:
            db.session.rollback()
            run.status = 'failed'
            run.error = str(exc)
            run.finished_at = datetime.utcnow()
            db.session.commit()
        if run.status == 'done' and run.triggered_by in ('web', 'schedule'):
            try:
                _pulse_maybe_alert(run)
            except Exception as exc:
                app.logger.warning('[pulse] telegram alert failed: %s', exc)


def pulse_scheduler_worker():
    """Long-running loop: pulse queue drain + scheduled probes."""
    from app import app  # deferred: app-level helper, avoids circular import
    while True:
        try:
            with app.app_context():
                pulse_scheduler_tick()
        except Exception as exc:
            app.logger.error('[pulse] scheduler tick failed: %s', exc)
        time.sleep(PULSE_WORKER_POLL_SECONDS)


def _security_maintenance_fallback_worker():
    """Run post-update maintenance when an older updater did not start systemd."""
    from app import app  # deferred: avoids circular import
    time.sleep(30)  # let eve-maintenance.service claim the ledger first
    try:
        with app.app_context():
            record = SystemMigration.query.filter_by(
                migration_id='encrypt_sensitive_values_v1',
            ).first()
            if record and record.status in {'running', 'complete'}:
                return
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        result = subprocess.run(
            [sys.executable, os.path.join(project_root, 'maintenance.py'),
             'run', '--skip-schema-migrations'],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=3600,
        )
        if result.returncode != 0:
            app.logger.error('[MaintenanceFallback] failed: %s', (result.stderr or '')[-2000:])
        else:
            app.logger.info('[MaintenanceFallback] sensitive-data migration completed.')
    except Exception as exc:
        app.logger.error('[MaintenanceFallback] failed: %s', exc)


def alloc_probe_watcher():
    """Run one operator-requested allocator diagnostic in THIS process.

    The request arrives through Redis and is consumed exactly once, so this loop is a no-op
    unless an operator asked for a probe: it is explicit, not automatic, and it never traces
    or trims continuously. See panel/core/alloc_probe.py for why the experiment has to run in
    the background process rather than in a web worker.
    """
    from app import app  # deferred: avoids circular import
    interval = 5.0
    while True:
        ran = False
        try:
            from panel.core import alloc_probe
            interval = float(alloc_probe.WATCH_INTERVAL_SECONDS)
            ran = alloc_probe.watch_once()
        except Exception:
            try:
                app.logger.warning('[AllocProbe] watcher tick failed', exc_info=True)
            except Exception:
                pass
        try:
            time.sleep(1.0 if ran else interval)
        except Exception:
            pass


def ensure_background_threads_started():
    """Start background threads once per process.

    Dedicated web processes only read Redis snapshots. The background process
    owns refresh, scheduling and automation threads. ``combined`` retains the
    singleton-lock behavior used by development and legacy installations.
    """
    from app import PROCESS_ROLE, app  # deferred: app-level helper, avoids circular import
    global BACKGROUND_THREADS_STARTED
    if BACKGROUND_THREADS_STARTED:
        return
    BACKGROUND_THREADS_STARTED = True

    # Dedicated Gunicorn web processes only deserialize the shared snapshot.
    # Panel fan-out, scheduled jobs and automations belong to the background
    # process so request-serving workers do not inherit their memory peaks.
    if PROCESS_ROLE == 'web':
        _start_worker('snapshot_reader', snapshot_reader_worker)
        if redis_enabled():
            app.logger.info('[ProcessRole] web worker reads snapshots from Redis.')
        else:
            app.logger.info('[ProcessRole] Redis unavailable; snapshot reader will keep retrying.')
        return

    _start_worker('security_maintenance_fallback',
                  _security_maintenance_fallback_worker, singleton=True)

    # Singleton: only one worker runs the scheduler (auto-backup, etc.)
    _start_worker('scheduler', run_scheduler, singleton=True)
    from panel.services.client_mutation_queue import client_mutation_worker
    _start_worker('client_mutation_queue', client_mutation_worker, singleton=True)
    from panel.services.machine_events import machine_worker
    from panel.services.machine_security import configured_secret
    if configured_secret('EVE_MACHINE_PHONE_PEPPER') or configured_secret('EVE_MACHINE_SERVICE_KEY_SECRET'):
        _start_worker('machine_integration', machine_worker, singleton=True)

    # Data fetching:
    #  - Redis ON  : ONE worker (singleton) fetches+processes+publishes; the
    #                other workers only read the shared snapshot from Redis.
    #                → panels hit once, processing done once (not per-worker).
    #  - Redis OFF : fall back to every worker fetching into its own RAM cache.
    if redis_enabled():
        if _start_worker('data_fetcher', background_data_fetcher, singleton=True):
            app.logger.info("[Redis] this worker is the data fetcher (singleton).")
            _start_worker('refresh_queue_worker', refresh_queue_worker)
            from panel.services.xui_live import configured_servers, run_xui_live
            if configured_servers():
                _start_worker('xui_live', run_xui_live)
        elif PROCESS_ROLE == 'combined':
            _start_worker('snapshot_reader', snapshot_reader_worker)
            app.logger.info("[Redis] this worker reads the shared snapshot.")
    else:
        # Per-worker: every worker fetches server data into its own memory cache
        _start_worker('data_fetcher', background_data_fetcher)

    # Singleton: only one worker runs health watchdog (DB logs, notifications)
    _start_worker('health_watchdog', health_watchdog, singleton=True)
    from panel.services.xui_recovery import worker as xui_recovery_worker
    _start_worker('xui_recovery', xui_recovery_worker, singleton=True)

    # Operator-triggered, one-shot allocator diagnostic (panel/core/alloc_probe.py). It does
    # nothing at all unless an operator requests a probe through Redis, runs it exactly once,
    # and publishes a bounded result: the background process is the one under investigation,
    # so the experiment has to execute here rather than in a web worker.
    _start_worker('alloc_probe_watcher', alloc_probe_watcher, singleton=True)

    # Singleton: only one worker runs usage snapshots — no race conditions, no dedup needed
    _start_worker('snapshot_worker', usage_snapshot_worker, singleton=True)

    # Singleton: only one worker runs the WhatsApp near-depletion bot scanner
    _start_worker('whatsapp_bot_worker', whatsapp_bot_worker, singleton=True)

    # Singleton: only one worker runs the SMS near-depletion bot scanner
    _start_worker('sms_bot_worker', sms_bot_worker, singleton=True)

    # Singleton: only one worker runs the Telegram near-depletion bot scanner
    _start_worker('telegram_depletion_worker', telegram_depletion_worker, singleton=True)

    # Singleton: durable targeted Telegram announcement queue.
    _start_worker('telegram_announcement_worker', telegram_announcement_worker, singleton=True)

    # Singleton: reconcile queued GMweb tasks and persist their terminal status.
    _start_worker('sms_status_worker', sms_status_worker, singleton=True)

    # Singleton: deliver depletion NOTIFICATION EVENTS as they happen. This is the
    # low-latency sender the transition pipeline needs: the fetch that observed the
    # transition wrote a durable row, and this loop delivers it in seconds instead of
    # waiting up to 30 minutes for the next scan. It does no panel I/O, so a 5s tick
    # costs one indexed query that usually returns nothing.
    _start_worker('depletion_event_worker', depletion_event_worker, singleton=True)

    # Singleton: drain the durable lifecycle-invalidation outbox. A renewal that
    # could not reach the SMS gateway leaves a row in the database, so this loop
    # finishes the job after any transient outage -- and after a process restart.
    _start_worker('lifecycle_invalidation_worker', invalidation_outbox_worker,
                  singleton=True)

    # Singleton: pulse health-check queue worker (web-triggered + scheduled probes).
    _start_worker('pulse_scheduler', pulse_scheduler_worker, singleton=True)

    # Singleton: finish OPTIONAL activation for renewals whose config is already
    # applied but whose client is not enabled everywhere yet (a slow node, or a
    # nodePending write). Activation only: it never re-adds days/volume, never
    # re-charges and never re-sends the renewal message -- that is exactly what makes
    # the renewal resumable after the browser was answered.
    from panel.jobs.renew_activation import renew_activation_worker  # deferred: light import
    _start_worker('renew_activation', renew_activation_worker, singleton=True)

    # Singleton: BNQO link status/detection engine + retention rollup.
    from panel.jobs.bnqo import bnqo_scheduler_worker  # deferred: keeps module import light
    _start_worker('bnqo_scheduler', bnqo_scheduler_worker, singleton=True)

    # Singleton: server reachability from Iran and abroad (opt-in setting).
    from panel.jobs.reachability import reachability_worker  # deferred: keeps module import light
    _start_worker('reachability', reachability_worker, singleton=True)

if not os.environ.get('DISABLE_BACKGROUND_THREADS'):
    # Start threads on module import (works under gunicorn as well)
    ensure_background_threads_started()
