"""
FastAPI app assembly: create_app() wires config/db/auth/poller/jobs into app.state and
registers every route. run.py is the only thing that actually calls create_app() and
starts uvicorn -- kept separate so tests (or a future CLI) can import create_app()
without also binding a port.
"""

import asyncio
import hmac
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import correlate, games, rules, sweep
from . import state as state_mod
from .actions import ACTIONS
from .auth import COOKIE_NAME, AuthState, require_admin, require_session
from .clients import local_fs
from .clients import jellyfin as jellyfin_client
from .clients.jellyfin import JellyfinAuthError
from .config import Config
from .db import Database
from .jobs import JobRunner
from .poller import Poller

log = logging.getLogger("dashboard.main")

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _asset_version():
    # Cache-busting query param for /static/style.css -- browsers cache static files
    # aggressively, and this app gets edited/restarted far more often than a typical
    # deployed service, so every CSS tweak needs a way to actually reach the browser
    # without a manual hard-refresh. File mtime changes on every edit, which is
    # exactly the signal needed; cheap enough to stat on every render.
    try:
        return int((BASE_DIR / "static" / "style.css").stat().st_mtime)
    except OSError:
        return 0


templates.env.globals["asset_version"] = _asset_version


def _get_or_create_secret(cfg):
    secret_path = cfg.dashboard_config_dir / "session_secret"
    if not secret_path.exists():
        secret_path.write_text(secrets.token_hex(32), encoding="utf-8")
    return secret_path.read_text(encoding="utf-8").strip()


def create_app():
    cfg = Config()
    state_mod.set_reopen_window(cfg.renotify_hours)
    db = Database(str(cfg.db_path))
    auth = AuthState(db, cfg, _get_or_create_secret(cfg))
    poller = Poller(db, cfg)
    jobs = JobRunner(db, cfg)
    poller.jobs = jobs   # the notification sweep starts automatic fix actions through it

    @asynccontextmanager
    async def lifespan(app):
        jobs.reconcile_orphaned()
        await poller.poll_once()   # one synchronous poll before serving, so the
                                    # first page load isn't empty
        poller.start()
        yield
        await poller.stop()

    app = FastAPI(lifespan=lifespan, title="acquisitions dashboard")
    app.state.cfg = cfg
    app.state.db = db
    app.state.auth = auth
    app.state.poller = poller
    app.state.jobs = jobs
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # Every state-changing route here is a POST made by this app's own pages. A
        # browser says where a POST came from (Origin); if that is not this very host,
        # the request was forged from another site -- including a sibling hostname on
        # the same domain, which the cookie's SameSite=Lax does not stop. Requests with
        # no Origin (curl, scripts) carry no browser cookie jar to abuse and pass.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower():
                log.warning(f"refused cross-origin {request.method} {request.url.path} from {origin}")
                return PlainTextResponse("Cross-origin request refused.", status_code=403)
        return await call_next(request)

    def tpl(name, request, **ctx):
        return templates.TemplateResponse(name, {"request": request, "cfg": cfg, **ctx})

    # -----------------------------------------------------------------
    # Auth
    # -----------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        return tpl("login.html", request, error=None)

    @app.post("/login")
    async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
        try:
            cookie_value = await run_in_threadpool(auth.login, username, password)
        except JellyfinAuthError:
            return tpl("login.html", request, error="Invalid username or password.")
        resp = RedirectResponse(url="/", status_code=303)
        # Secure whenever the visitor came in over HTTPS (Caddy says so in
        # X-Forwarded-Proto), so the cookie is never sent in clear text afterwards. The
        # LAN-only plain-HTTP route still gets a working, non-Secure cookie.
        https = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip() == "https"
        resp.set_cookie(COOKIE_NAME, cookie_value, httponly=True, samesite="lax", secure=https,
                        max_age=14 * 86400)
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        cookie_value = request.cookies.get(COOKIE_NAME)
        auth.logout(cookie_value)
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(COOKIE_NAME)
        return resp

    # -----------------------------------------------------------------
    # Index / request list
    # -----------------------------------------------------------------

    def _index_data():
        snap = poller.snapshot
        rows = correlate.build_index(snap) if snap else []
        global_diags = rules.evaluate_global(snap, db, cfg) if snap else []
        health = state_mod.all_source_health(db)
        service_health = correlate.build_service_health(snap, db) if snap else []
        return rows, global_diags, health, service_health

    async def _filtered_rows(request: Request):
        snap = poller.snapshot
        rows = correlate.build_index(snap) if snap else []
        params = request.query_params
        stalled_ids = None
        if params.get("stalled") == "1" and snap:
            stalled_ids = await sweep.run_sweep(snap, cfg, db)
        return correlate.filter_and_sort_index(
            rows, q=params.get("q"), media_type=params.get("type"),
            status=params.get("status"), sort=params.get("sort"), stalled_ids=stalled_ids,
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, session=Depends(require_session)):
        rows = await _filtered_rows(request)
        _, global_diags, health, service_health = _index_data()
        return tpl("index.html", request, rows=rows, global_diags=global_diags, health=health,
                   service_health=service_health, session=session, params=request.query_params)

    @app.get("/partials/requests", response_class=HTMLResponse)
    async def partial_requests(request: Request, session=Depends(require_session)):
        rows = await _filtered_rows(request)
        return tpl("partials/_request_rows.html", request, rows=rows)

    @app.get("/partials/health", response_class=HTMLResponse)
    async def partial_health(request: Request, session=Depends(require_session)):
        _, global_diags, health, service_health = _index_data()
        return tpl("partials/_health.html", request, global_diags=global_diags, health=health, service_health=service_health)

    @app.post("/refresh", response_class=HTMLResponse)
    async def force_refresh(request: Request, session=Depends(require_session)):
        await poller.poll_once()
        _, global_diags, health, service_health = _index_data()
        return tpl("partials/_health.html", request, global_diags=global_diags, health=health, service_health=service_health)

    # -----------------------------------------------------------------
    # Notifications -- the in-app mirror of sweep.py's ntfy pushes (see
    # dashboard/notify.py, dashboard/sweep.py's _flush_pending). Viewable by any
    # signed-in account, same as traces themselves; no fix actions live here so
    # there's no reason to gate it behind require_admin.
    # -----------------------------------------------------------------

    @app.get("/partials/notif-badge", response_class=HTMLResponse)
    async def partial_notif_badge(request: Request, session=Depends(require_session)):
        unread = state_mod.count_unread_notifications(db)
        return tpl("partials/_notif_badge.html", request, unread=unread)

    @app.get("/notifications", response_class=HTMLResponse)
    async def notifications_page(request: Request, session=Depends(require_session)):
        rows = state_mod.list_notifications(db)
        # Visiting the page is what clears the badge -- read_at is set for
        # everything unread at the moment of this view, not per-row on click, so
        # the count next reflects only what's actually new since the last visit.
        state_mod.mark_all_notifications_read(db)
        return tpl("notifications.html", request, rows=rows, session=session)

    # -----------------------------------------------------------------
    # Library completeness -- which shows/movies are missing episodes, distinct
    # from the per-request tracing everything else on this page does. Cheap
    # (already-fetched Snapshot data only); the "why" per show is an on-demand
    # action from this page, not computed for every gap up front -- see
    # correlate.build_library_gaps's own docstring for why.
    # -----------------------------------------------------------------

    @app.get("/library", response_class=HTMLResponse)
    async def library_gaps(request: Request, session=Depends(require_session)):
        snap = poller.snapshot
        series_gaps, movie_gaps = correlate.build_library_gaps(snap) if snap else ([], [])
        return tpl("library.html", request, series_gaps=series_gaps, movie_gaps=movie_gaps,
                   session=session, actions=ACTIONS)

    # -----------------------------------------------------------------
    # Now playing -- who is watching what on Jellyfin, and whether each stream is
    # direct play, a remux or a transcode. Admin-only, page and partial both: it
    # names other household members and what they watch, which a regular account
    # has no business seeing. Fetched live per view (one cheap /Sessions call), not
    # part of the poller's Snapshot -- nothing else needs it and nobody should be
    # polling Jellyfin for it while the page is closed.
    # -----------------------------------------------------------------

    async def _streams_ctx(notice=None, notice_ok=True):
        ctx = await _streams_fetch()
        ctx.update({"notice": notice, "notice_ok": notice_ok})
        return ctx

    async def _streams_fetch():
        if not cfg.jellyfin_api_key:
            return {"streams": [], "error": "JELLYFIN_API_KEY is not set in .env."}
        try:
            streams = await run_in_threadpool(
                jellyfin_client.now_playing, cfg.jellyfin_base, cfg.jellyfin_api_key)
            return {"streams": streams, "error": None}
        except Exception as e:   # one dead API must not 500 the page
            log.warning(f"streams: {e}")
            return {"streams": [], "error": f"Can't reach Jellyfin ({type(e).__name__})."}

    @app.get("/streams", response_class=HTMLResponse)
    async def streams_page(request: Request, session=Depends(require_admin)):
        return tpl("streams.html", request, session=session, **(await _streams_ctx()))

    @app.get("/partials/streams", response_class=HTMLResponse)
    async def partial_streams(request: Request, session=Depends(require_admin)):
        return tpl("partials/_streams.html", request, **(await _streams_ctx()))

    # Remote control, same admin gate. These act on someone else's screen, so every
    # one is logged with who did it. The session id and command are validated in the
    # client (they end up in a URL).

    async def _stream_act(request, who, what, fn, *args):
        try:
            await run_in_threadpool(fn, cfg.jellyfin_base, cfg.jellyfin_api_key, *args)
            log.info(f"streams: {who} -> {what}")
            notice, ok = f"Sent: {what}.", True
            await asyncio.sleep(1)   # let Jellyfin hear back from the client before re-reading
        except ValueError:
            raise HTTPException(status_code=400)
        except Exception as e:
            log.warning(f"streams: {who} -> {what} failed: {e}")
            notice, ok = f"Could not send {what} ({type(e).__name__}). The device may not accept remote control.", False
        return tpl("partials/_streams.html", request, **(await _streams_ctx(notice, ok)))

    @app.post("/streams/{session_id}/playstate/{command}", response_class=HTMLResponse)
    async def stream_playstate(request: Request, session_id: str, command: str, session=Depends(require_admin)):
        return await _stream_act(request, session["username"], command.lower(),
                                 jellyfin_client.playstate, session_id, command)

    @app.post("/streams/{session_id}/message", response_class=HTMLResponse)
    async def stream_message(request: Request, session_id: str, text: str = Form(...),
                             session=Depends(require_admin)):
        text = text.strip()[:300]
        if not text:
            raise HTTPException(status_code=400)
        return await _stream_act(request, session["username"], "message", jellyfin_client.send_message,
                                 session_id, text)

    # -----------------------------------------------------------------
    # Games -- the game fetcher (games.py). Admin-only like every other action:
    # these start real downloads. GG Requestz posts new requests to the hook, which
    # carries its own secret instead of a session (it is a server, not a browser).
    # -----------------------------------------------------------------

    def _games_ctx(notice=None, notice_ok=True):
        return {"rows": games.listing(db), "platforms": games.available_platforms(cfg),
                "platform_names": {s: label for s, label in games.available_platforms(cfg)},
                "notice": notice, "notice_ok": notice_ok,
                "ready": bool(cfg.roms_dir) and cfg.download_mode == "seedbox"}

    @app.get("/games", response_class=HTMLResponse)
    async def games_page(request: Request, session=Depends(require_admin)):
        return tpl("games.html", request, session=session, **_games_ctx())

    @app.get("/partials/games", response_class=HTMLResponse)
    async def partial_games(request: Request, session=Depends(require_admin)):
        return tpl("partials/_games.html", request, **_games_ctx())

    async def _games_do(request, fn, *args, done=None):
        try:
            await run_in_threadpool(fn, *args)
            notice, ok = done, True
        except KeyError:
            raise HTTPException(status_code=404)
        except ValueError as e:
            notice, ok = f"Not done: {e}.", False
        except Exception as e:   # one dead API must not 500 the page
            log.warning(f"games: {fn.__name__} failed: {e}")
            notice, ok = f"Failed: {e}", False
        return tpl("partials/_games.html", request, **_games_ctx(notice, ok))

    @app.post("/games/new", response_class=HTMLResponse)
    async def games_new(request: Request, title: str = Form(...), platform: str = Form(""),
                        session=Depends(require_admin)):
        title = title.strip()
        if not title or not games.valid_slug(cfg, platform):
            return tpl("partials/_games.html", request, **_games_ctx("Give a title and a platform.", False))
        rid = games.create(db, title, platform, requested_by=session["username"])
        return await _games_do(request, games.search, cfg, db, rid, platform)

    @app.post("/games/{rid}/search", response_class=HTMLResponse)
    async def games_search(request: Request, rid: int, platform: str = Form(""), session=Depends(require_admin)):
        if not games.valid_slug(cfg, platform):
            return tpl("partials/_games.html", request, **_games_ctx("Pick a platform.", False))
        return await _games_do(request, games.search, cfg, db, rid, platform)

    @app.post("/games/{rid}/grab", response_class=HTMLResponse)
    async def games_grab(request: Request, rid: int, guid: str = Form(...), session=Depends(require_admin)):
        return await _games_do(request, games.grab, cfg, db, rid, guid, session["username"],
                               done="Sent to the seedbox. It is copied into RomM once it has downloaded and synced.")

    @app.post("/games/{rid}/allow-many", response_class=HTMLResponse)
    async def games_allow_many(request: Request, rid: int, session=Depends(require_admin)):
        r = games.get(db, rid)
        if r is None or r["status"] != "needs_review" or not r["info_hash"]:
            raise HTTPException(status_code=400)
        games._update(db, rid, allow_many=1, status="grabbed", detail="Importing every ROM file")
        return tpl("partials/_games.html", request, **_games_ctx("Will import every ROM file on the next check.", True))

    @app.post("/games/{rid}/dismiss", response_class=HTMLResponse)
    async def games_dismiss(request: Request, rid: int, session=Depends(require_admin)):
        return await _games_do(request, games.dismiss, db, rid, done="Dismissed.")

    @app.post("/hooks/game-request")
    async def game_request_hook(request: Request):
        key = request.query_params.get("key", "")
        if not cfg.games_hook_key or not hmac.compare_digest(key.encode(), cfg.games_hook_key.encode()):
            raise HTTPException(status_code=404)
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=400)
        if not isinstance(payload, dict) or payload.get("type") != "game_request":
            return {"ok": True, "ignored": True}
        have = [s for s, label in games.available_platforms(cfg) if not label.endswith("(new folder)")]
        rid = await run_in_threadpool(games.from_webhook, db, payload, have)
        if rid is None:
            raise HTTPException(status_code=400)
        asyncio.create_task(asyncio.to_thread(games.handle_new_request, cfg, db, rid))
        log.info(f"games: request {rid} received from GG Requestz")
        return {"ok": True, "id": rid}

    # -----------------------------------------------------------------
    # Single request trace
    # -----------------------------------------------------------------

    def _build_trace(request_id):
        snap = poller.snapshot
        if snap is None:
            return None
        trace = correlate.build_trace_detail(request_id, snap, cfg)
        if trace is None:
            return None
        is_seedbox = cfg.download_mode != "local"
        wrapper_summary, _ = local_fs.tail_wrapper_log(cfg.rclone_wrapper_log) if is_seedbox else (None, [])
        return rules.evaluate_trace(trace, snap, db, cfg, is_seedbox, wrapper_summary)

    @app.get("/request/{request_id}", response_class=HTMLResponse)
    async def request_detail(request: Request, request_id: int, session=Depends(require_session)):
        trace = _build_trace(request_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="request not found in current snapshot")
        return tpl("trace.html", request, trace=trace, session=session, actions=ACTIONS)

    @app.get("/partials/request/{request_id}", response_class=HTMLResponse)
    async def partial_request_detail(request: Request, request_id: int, session=Depends(require_session)):
        trace = _build_trace(request_id)
        if trace is None:
            raise HTTPException(status_code=404)
        return tpl("partials/_trace_body.html", request, trace=trace, session=session, actions=ACTIONS)

    @app.get("/api/trace/{request_id}")
    async def api_trace(request_id: int, session=Depends(require_session)):
        trace = _build_trace(request_id)
        if trace is None:
            raise HTTPException(status_code=404)
        # dataclasses aren't directly JSON-serializable (Enum members especially) --
        # this is a debugging aid, not a stable API, so a best-effort default= is fine.
        return JSONResponse(json.loads(json.dumps(trace, default=lambda o: getattr(o, "value", None) or vars(o))))

    # -----------------------------------------------------------------
    # Fix actions
    # -----------------------------------------------------------------

    @app.post("/actions/{action_id}/preview", response_class=HTMLResponse)
    async def action_preview(request: Request, action_id: str, session=Depends(require_admin)):
        if action_id not in ACTIONS:
            raise HTTPException(status_code=404)
        action = ACTIONS[action_id]
        form = await request.form()
        params = {k: v for k, v in form.items()}
        if action.requires_mode and action.requires_mode != cfg.download_mode:
            return tpl("partials/_action_confirm.html", request, action=action, params=params,
                       preview=None, blocked=f"This action needs DOWNLOAD_MODE={action.requires_mode}.")
        preview = action.preview(cfg, poller.snapshot, params)
        return tpl("partials/_action_confirm.html", request, action=action, params=params, preview=preview, blocked=None)

    @app.post("/actions/{action_id}/run", response_class=HTMLResponse)
    async def action_run(request: Request, action_id: str, session=Depends(require_admin)):
        if action_id not in ACTIONS:
            raise HTTPException(status_code=404)
        form = await request.form()
        params = {k: v for k, v in form.items() if not k.startswith("_")}
        job_id = jobs.start_job(action_id, params, session["username"])
        job = jobs.get_job(job_id)
        return tpl("partials/_job.html", request, job=job)

    @app.get("/partials/job/{job_id}", response_class=HTMLResponse)
    async def partial_job(request: Request, job_id: str, session=Depends(require_session)):
        job = jobs.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404)
        return tpl("partials/_job.html", request, job=job)

    # -----------------------------------------------------------------
    # Liveness (no auth -- no sensitive data, just confirms the process is up)
    # -----------------------------------------------------------------

    @app.get("/health")
    async def health():
        return {"ok": True, "last_poll": poller.snapshot.fetched_at if poller.snapshot else None}

    return app
