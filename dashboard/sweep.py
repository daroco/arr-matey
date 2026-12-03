"""
Concurrent, real-diagnosis sweep across every matched request -- the actual work
behind both main.py's on-demand "stalled only" filter and poller.py's background
notification sweep, factored out once so the two can't drift out of sync with each
other (they need to agree on what counts as "stalled").
"""

import asyncio
import json
import logging
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import correlate, rules
from . import state as state_mod
from .actions.extract_actions import BLOCKED_PREFIX, BUSY_PREFIX
from .clients import local_fs
from .notify import notify_ntfy

log = logging.getLogger("dashboard.sweep")

# Bounds how many concurrent deep traces run at once -- unbounded gather() over
# ~150 requests would mean 150 simultaneous history/episode calls against a
# home-lab Sonarr/Radarr/Prowlarr, closer to a self-inflicted DoS than a filter.
CONCURRENCY = 8

SEVERITY_RANK = {"ok": 0, "info": 1, "warning": 2, "error": 3}


async def run_sweep(snap, cfg, db, *, notify=False, jobs=None):
    """Evaluates every matched request's real diagnoses concurrently (bounded).
    Returns the set of request ids with at least one open (non-OK) diagnosis --
    what the "stalled only" filter renders.

    notify=True additionally persists every diagnosis via state.py's
    upsert_diagnosis()/clear_diagnosis() and fires an ntfy push for genuinely NEW
    diagnoses (first time seen, or re-firing after a previous clear) -- never a
    repeat push for something already known and still open, and diagnoses that stop
    firing get cleared so a later re-occurrence is treated as fresh again rather
    than staying silently "already notified" forever.

    Grouped and batched by CATEGORY (the diagnosis headline: "No seeders", "Import
    failed", ...), one push per category per sweep listing every title it hit. This
    replaced an earlier per-title grouping: that one already stopped the per-diagnosis
    flood (a season pack spans several attempts that each trip the same rule --
    Magic School Bus alone fired 8 pushes for one stuck show before batching at all),
    but a sweep that finds the same problem across six shows still produced six pushes
    that read identically. One "No seeders (6)" push naming the six shows is what a
    person actually wants to see on their phone. A title that trips two different
    rules appears in both category pushes; repeats of one title within a category
    (several attempts of one show) collapse to an (xN) suffix.

    Clearing is gated on the sweep's inputs being trustworthy. The "stops firing ->
    clear -> fires again -> notify again" cycle is correct when the condition really
    went away and came back, and wrong when the rule only went quiet because Sonarr
    timed out during this poll (empty queue in the snapshot) or a trace raised. That
    second case produced the same "No seeders: Arrested Development" push 23 times in
    two days on the NAS while Sonarr was struggling. So: if any source failed in this
    poll, or any request failed to trace, nothing is cleared this sweep -- open
    diagnoses simply wait for a clean sweep to confirm or clear them.

    jobs (the JobRunner, background sweep only): lets the sweep FIX what it can instead
    of only reporting it -- see the automatic extraction section below. A diagnosis
    handed to an automatic fix is still recorded, but does not push."""
    candidate_ids = correlate.matched_request_ids(snap)
    is_seedbox = cfg.download_mode != "local"
    wrapper_summary, _ = local_fs.tail_wrapper_log(cfg.rclone_wrapper_log) if is_seedbox else (None, [])
    sem = asyncio.Semaphore(CONCURRENCY)
    stalled_ids = set()
    touched_keys = set()
    trace_failures = 0
    # Serialises the diagnosis writes the eight trace workers make -- SQLite only ever
    # has one writer anyway, so letting them queue here instead of on the WAL lock
    # keeps them from burning their busy_timeout against each other.
    write_lock = threading.Lock()
    # headline -> {"severity": str, "titles": [(title, request_id), ...]}, flushed to
    # one push (and one in-app notification row) per headline/category.
    pending = defaultdict(lambda: {"severity": "info", "titles": []})
    auto_started = set()   # one automatic fix per archive per sweep

    async def handle_diagnosis(scope_type, scope_key, d, title, request_id):
        touched_keys.add((scope_type, scope_key, d.rule_id))
        if not notify:
            return
        auto_params, auto_handled = _should_auto_extract(cfg, jobs, d)
        if auto_params is not None:
            key = json.dumps(auto_params, sort_keys=True)
            if key not in auto_started:
                auto_started.add(key)
                _start_auto_extract(cfg, db, jobs, auto_params, title, request_id)
        if auto_handled:
            # Deliberately before the upsert: a diagnosis recorded now would no longer be
            # "new" on the day automatic handling lets go of it, and would never push.
            return
        detail_json = json.dumps({"headline": d.headline, "detail": d.detail})
        def upsert():
            with write_lock:
                return state_mod.upsert_diagnosis(db, scope_type, scope_key, d.rule_id, d.severity.value, detail_json)
        _id, _first_seen, is_new = await asyncio.to_thread(upsert)
        if is_new and d.severity.value != "ok":
            group = pending[d.headline]
            if SEVERITY_RANK[d.severity.value] > SEVERITY_RANK[group["severity"]]:
                group["severity"] = d.severity.value
            group["titles"].append((title, request_id))

    async def check(request_id):
        # One slow/failed source must not take the whole sweep down -- same
        # guard() principle snapshot.py already applies to the background poller.
        async with sem:
            try:
                trace = await asyncio.to_thread(correlate.build_trace_detail, request_id, snap, cfg)
            except Exception:
                nonlocal trace_failures
                trace_failures += 1
                log.warning(f"sweep: request {request_id} failed to trace, skipping", exc_info=True)
                return
            if trace is None:
                return
            trace = rules.evaluate_trace(trace, snap, db, cfg, is_seedbox, wrapper_summary)
            problems = list(trace.diagnoses) + [d for att in trace.attempts.values() for d in att.diagnoses]
            for d in trace.diagnoses:
                await handle_diagnosis("request", str(request_id), d, trace.title, request_id)
            for att in trace.attempts.values():
                for d in att.diagnoses:
                    await handle_diagnosis("attempt", att.download_id, d, trace.title, request_id)
            if any(d.severity.value != "ok" for d in problems):
                stalled_ids.add(request_id)

    await asyncio.gather(*[check(rid) for rid in candidate_ids])

    if notify:
        await asyncio.to_thread(_flush_pending, cfg, db, pending)
        unhealthy = await asyncio.to_thread(_unhealthy_sources, db)
        if trace_failures or unhealthy:
            log.warning(f"sweep: not clearing untouched diagnoses -- inputs unreliable "
                        f"({trace_failures} trace failure(s), failing sources: {unhealthy or 'none'})")
        else:
            await asyncio.to_thread(_clear_untouched, db, touched_keys)

    return stalled_ids


# --- automatic extraction -------------------------------------------------------------
# rules.py's unextracted_archive diagnosis used to mean "push a notification, wait for a
# person to click Extract". The click added nothing: the action is the same every time
# and safe to repeat. So the background sweep now runs it itself, and only speaks up
# when it could not -- including when extract_actions' safety check refuses an archive
# that holds an executable.
AUTO_EXTRACT_RULE = "unextracted_archive"
AUTO_EXTRACT_ACTION = "local_extract_archive"
AUTO_EXTRACT_USER = "auto"
# One at a time: each is a multi-GB 7-Zip run against the same disks. Created on first
# use, not at import: on Python 3.9 an asyncio.Lock binds to whatever event loop is
# current when it is constructed, which at import time is not uvicorn's.
_extract_lock = None


def _get_extract_lock():
    global _extract_lock
    if _extract_lock is None:
        _extract_lock = asyncio.Lock()
    return _extract_lock
_extract_tasks = set()   # strong refs, or the event loop may GC a running task


# A failed unpack is retried on later sweeps, up to this many failures in total. The
# common cause is timing, not a bad archive: the torrent is complete on the seedbox but
# rclone has only brought down some of the .r00/.r01 volumes so far, and the next sweep
# finds the rest. A safety-check refusal is never retried.
AUTO_EXTRACT_MAX_FAILURES = 3
# After a successful unpack the import is Sonarr/Radarr's job and can take a while (a
# cross-volume copy of a large movie). The diagnosis stays quiet for this long; if the
# archive rule is still firing after that, the unpack did not fix it and a person hears.
AUTO_EXTRACT_SETTLE_HOURS = 2


def _failures(runs):
    # "Already extracting" is a refused duplicate, not an attempt that failed.
    return sum(1 for r in runs
               if r["status"] == "failed" and not (r["error_text"] or "").startswith(BUSY_PREFIX))


def _settling(runs):
    """True while the newest successful unpack is recent enough to still be importing."""
    done = [r["finished_at"] for r in runs if r["status"] == "ok" and r["finished_at"]]
    if not done:
        return False
    try:
        finished = datetime.fromisoformat(max(done))
    except ValueError:
        return False
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - finished < timedelta(hours=AUTO_EXTRACT_SETTLE_HOURS)


def _gave_up(runs):
    """True once automatic attempts on this archive should stop for good."""
    return (any((r["error_text"] or "").startswith(BLOCKED_PREFIX) for r in runs)
            or _failures(runs) >= AUTO_EXTRACT_MAX_FAILURES)


def _should_auto_extract(cfg, jobs, d):
    """(params, handled): params is the action to run automatically now, or None.
    handled says the sweep owns this diagnosis and it must not push on its own --
    true while an attempt is running or more retries are still coming.

    Stops for good after a success, after a safety-check refusal, and after
    AUTO_EXTRACT_MAX_FAILURES failed attempts, so nothing loops here forever. After a
    refusal or the last failure _auto_extract has already pushed, so the diagnosis stays
    owned (quiet). After a success it stays quiet for AUTO_EXTRACT_SETTLE_HOURS and is
    then released: handle_diagnosis has not recorded it while it was owned, so if the
    rule is still firing it is news and gets its normal push."""
    if jobs is None or not cfg.auto_extract or d.rule_id != AUTO_EXTRACT_RULE:
        return None, False
    params = next((p for a, p in d.suggested_actions if a == AUTO_EXTRACT_ACTION), None)
    if params is None:
        return None, False
    runs = jobs.runs(AUTO_EXTRACT_ACTION, params)
    if any(r["status"] in ("pending", "running") for r in runs):
        return None, True
    if any(r["status"] == "ok" for r in runs):
        return None, _settling(runs)
    if _gave_up(runs):
        return None, True
    return params, True


async def _auto_extract(cfg, db, jobs, params, title, request_id, job_id):
    async with _get_extract_lock():
        log.info(f"auto-extract: starting {params['torrent_name']} ({title})")
        row = await jobs.run_created(job_id, AUTO_EXTRACT_ACTION, params)
    ok = row["status"] == "ok"
    outcome = (row["result_text"] if ok else row["error_text"]) or row["status"]
    log.info(f"auto-extract: {params['torrent_name']} -> {row['status']}: {outcome.splitlines()[0]}")
    runs = jobs.runs(AUTO_EXTRACT_ACTION, params)
    if not ok and (not _gave_up(runs) or any(r["status"] == "ok" for r in runs)):
        return   # a later sweep tries again (or it already worked); nothing to tell anyone
    blocked = (row["error_text"] or "").startswith(BLOCKED_PREFIX)
    if ok:
        headline = "Extracted automatically"
    else:
        headline = "Archive blocked, not extracted" if blocked else "Automatic extraction failed"
    message = f"{title}: {outcome.splitlines()[0]}"
    if not ok:
        # Success is silent on the phone (that is the point); a refusal or a final
        # failure is the one case that still needs a person.
        await asyncio.to_thread(
            notify_ntfy, cfg.ntfy_server, cfg.ntfy_topic, f"Dashboard: {headline}"[:200],
            message[:1000], cfg.ntfy_token,
        )
    await asyncio.to_thread(
        lambda: state_mod.insert_notification(
            db, title=title, request_id=request_id, severity="info" if ok else "error",
            headline=headline, message=message,
        )
    )


def _start_auto_extract(cfg, db, jobs, params, title, request_id):
    # The run is recorded before the task even starts waiting for the lock: a queued
    # archive with no row looks untouched to the next sweep, which would queue it again.
    job_id = jobs.create_job(AUTO_EXTRACT_ACTION, params, AUTO_EXTRACT_USER)
    task = asyncio.create_task(_auto_extract(cfg, db, jobs, params, title, request_id, job_id))
    _extract_tasks.add(task)

    def done(t):
        _extract_tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.error("auto-extract task crashed", exc_info=t.exception())
    task.add_done_callback(done)


def _flush_pending(cfg, db, pending):
    for headline, group in pending.items():
        titles = [t for t, _ in group["titles"]]
        counts = Counter(titles)
        unique = list(dict.fromkeys(titles))   # de-dupe, keep first-seen order
        parts = [f"{t} (x{counts[t]})" if counts[t] > 1 else t for t in unique]
        msg_title = f"Dashboard: {headline}" + (f" ({len(unique)})" if len(unique) > 1 else "")
        message = "; ".join(parts)
        notify_ntfy(cfg.ntfy_server, cfg.ntfy_topic, msg_title[:200], message[:1000], cfg.ntfy_token)
        # In-app notification list mirrors this exactly, independent of whether ntfy
        # is even configured (NTFY_TOPIC blank is a real, supported setup -- see
        # notify.py -- and the in-app list should still work on its own). The row can
        # only link back to a request when the category hit exactly one title; a
        # multi-title push names them all in the message instead.
        request_ids = {rid for _, rid in group["titles"] if rid is not None}
        state_mod.insert_notification(
            db, title=unique[0] if len(unique) == 1 else f"{len(unique)} titles",
            request_id=next(iter(request_ids)) if len(request_ids) == 1 else None,
            severity=group["severity"], headline=msg_title[len("Dashboard: "):], message=message,
        )


def _unhealthy_sources(db):
    """Sources whose most recent poll failed (snapshot.guard records this). A snapshot
    built while e.g. Sonarr was timing out has an empty queue/history for it, which
    makes every Sonarr-backed rule go silent -- not because anything resolved."""
    rows = db.conn.execute(
        "SELECT source FROM source_health WHERE consecutive_failures > 0 AND source != '__poll__'"
    ).fetchall()
    return [r["source"] for r in rows]


def _clear_untouched(db, touched_keys):
    rows = db.conn.execute(
        "SELECT DISTINCT scope_type, scope_key, rule_id FROM diagnosis WHERE cleared_at IS NULL"
    ).fetchall()
    for row in rows:
        key = (row["scope_type"], row["scope_key"], row["rule_id"])
        if key not in touched_keys:
            state_mod.clear_diagnosis(db, *key)
