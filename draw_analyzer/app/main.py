"""Draw Analyzer - FastAPI, every draw game (fun5, lucky3, 4ball, xtreme6, power7).

Tickets come from an uploaded order export (.xlsx/.csv, POST /api/upload/) or straight from the cc_lotto
database (POST /api/analyze-db/). Replaces the Django Match5_9 and the Power 7 GPU analyzers.

Same URLs and the same response envelope as before, so the frontend keeps working:
    {"success", "message", "code", "status", "data", "errors": [{"field", "message"}]}

Run:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import logging_setup, service, settings
from app.auth import AuthError, current_user, optional_user
from app.engine import engine_for
from app.games import GAMES

logging_setup.install()      # logs\out-<date>.log, logs\error-<date>.log; makes the data / logs folders

app = FastAPI(title="Draw Analyzer", version="3.0.0",
              description="Every possible draw of a game scored against the tickets (file or database); filters over all draws.")
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ALLOW_ORIGINS, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])


def envelope(data: Any, message: str, code: str, status: int = 200, errors=None, success: Optional[bool] = None):
    return JSONResponse({"success": status < 400 if success is None else success, "message": message, "code": code,
                         "status": status, "data": data, "errors": errors or []}, status_code=status)


@app.exception_handler(service.ServiceError)
async def _service_error(_: Request, exc: service.ServiceError):
    return envelope(None, exc.message, exc.code, exc.status, exc.errors)


@app.exception_handler(AuthError)
async def _auth_error(_: Request, exc: AuthError):
    resp = envelope(None, exc.message, "NOT_AUTHENTICATED", 401)
    resp.headers["WWW-Authenticate"] = 'Bearer realm="api"'
    return resp


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(p) for p in e.get("loc", [])[1:]) or "body", "message": e.get("msg", "")}
              for e in exc.errors()]
    return envelope(None, "Validation failed", "VALIDATION_ERROR", 400, errors)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException):
    return envelope(None, str(exc.detail), "NOT_FOUND" if exc.status_code == 404 else "ERROR", exc.status_code)


@app.exception_handler(Exception)
async def _unexpected(_: Request, exc: Exception):  # never send a stack trace to the client
    import logging

    logging.getLogger("draw_analyzer").error("unhandled error: %s", exc, exc_info=(type(exc), exc, exc.__traceback__))
    return envelope(None, "An unexpected error occurred. Please try again.", "SERVER_ERROR", 500)


def _links(request: Request, page: int, pages: int):
    base = str(request.url.replace(query=None)).replace("/api/upload/", "/api/filter/").replace("/api/analyze-db/", "/api/filter/")
    nxt = f"{base}?page={page + 1}" if page < pages else None
    prev = f"{base}?page={page - 1}" if page > 1 else None
    return nxt, prev


def _paged(request: Request, result: Dict[str, Any]) -> Dict[str, Any]:
    nxt, prev = _links(request, result["page"], result["total_pages"])
    data = {"count": result["count"], "next": nxt, "previous": prev, "results": result["results"],
            "metadata": {**result["metadata"], "current_page": result["page"], "total_pages": result["total_pages"],
                         "page_size": len(result["results"])}}
    if "progress" in result:
        data["progress"] = result["progress"]
    return data


# --------------------------------------------------------------------------- main API

@app.get("/api/games/")
async def games(user: str = Depends(current_user)):
    saved = await run_in_threadpool(service.saved_payouts)
    return envelope({"games": service.games_info(saved), "database_games": settings.DB_GAMES,
                     "database_configured": bool(settings.LOTTO_DATABASE_URL),
                     "saved_payouts": {"loaded": saved["loaded"], "updated_at": saved["updated_at"],
                                       "error": saved["error"]}}, "Games", "GAMES")


# --------------------------------------------------------------------------- long analyses (1 Dec 2026)
# An analysis runs in this pool. The request waits SYNC_WAIT_SECONDS: done by then -> the full result as before;
# still running -> 202 PROCESSING_STARTED at once and the analysis goes on. The client follows
# /api/progress/?token=... (SSE) or GET /api/analysis-status/, then reads the result with GET /api/filter/?page=1.
_ANALYSES = ThreadPoolExecutor(max_workers=max(4, settings.MAX_PARALLEL_RUNS * 4), thread_name_prefix="analysis")
_log = logging.getLogger("draw_analyzer")


def _log_background_end(user: str, fut: Future) -> None:
    exc = fut.exception()
    if exc is not None and not isinstance(exc, service.ServiceError):
        _log.error("background analysis failed user=%s", user, exc_info=(type(exc), exc, exc.__traceback__))


async def _run_analysis(request: Request, user: str, done_message: str, fn, *args):
    fut = _ANALYSES.submit(fn, *args)
    try:
        result = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(fut)), timeout=settings.SYNC_WAIT_SECONDS)
    except asyncio.TimeoutError:
        fut.add_done_callback(lambda f: _log_background_end(user, f))
        return envelope({"progress": service.read_progress(user) or dict(service.IDLE),
                         "progress_url": "/api/progress/?token=<token>", "status_url": "/api/analysis-status/",
                         "result_url": "/api/filter/?page=1"},
                        "Analysis is running. Follow /api/progress/ (or /api/analysis-status/) and read the result "
                        "with GET /api/filter/?page=1 when status is completed.", "PROCESSING_STARTED", 202)
    return envelope(_paged(request, result), done_message, "PROCESSING_COMPLETE")


@app.get("/api/analysis-status/")
async def analysis_status(user: str = Depends(current_user)):
    """Progress of this user's latest analysis as plain JSON (no SSE). result_ready = GET /api/filter/ has it."""
    current = service.read_progress(user) or dict(service.IDLE)
    status = current.get("status")
    return envelope({"progress": current, "result_ready": status == "completed", "failed": status == "error",
                     "error": current.get("message") if status == "error" else None},
                    "Analysis status", "ANALYSIS_STATUS")


@app.post("/api/upload/")
async def upload(request: Request, user: str = Depends(current_user)):
    """multipart: customer_file + optional game, budget, page, payout_<tier> (or the old payout names)."""
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        return envelope(None, "Send multipart/form-data with customer_file.", "INVALID_CONTENT_TYPE", 400)
    upload_file = form.get("customer_file")
    if upload_file is None or not hasattr(upload_file, "read"):
        return envelope(None, "Validation failed", "VALIDATION_ERROR", 400,
                        [{"field": "customer_file", "message": "No file was submitted."}])
    data = await upload_file.read()
    fields = {k: v for k, v in form.items() if isinstance(v, str)}
    return await _run_analysis(
        request, user, "File uploaded and processing completed successfully - all combinations available for filtering",
        service.upload, user, upload_file.filename or "", data, fields)


@app.post("/api/analyze-db/")
async def analyze_db(request: Request, user: str = Depends(current_user)):
    """JSON: {"game": "fun5", "draw_date": "2026-11-30"}  or  {"game", "start_datetime", "end_datetime"}
    + optional budget, page, payout_<tier>."""
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return envelope(None, "Invalid JSON in request body", "INVALID_JSON", 400)
    return await _run_analysis(request, user, "Database tickets analysed - all combinations available for filtering",
                               service.analyze_db, user, body)


@app.get("/api/progress/{sleep_time}/")
@app.get("/api/progress/")
async def progress(sleep_time: int = 1, user: Optional[str] = Depends(optional_user)):
    """Server-Sent Events. EventSource cannot send headers: pass ?token=<jwt> to see your own run;
    without a token the latest run is shown (old behaviour)."""
    sleep_time = max(1, min(int(sleep_time), 60))

    async def events():
        last = None
        started = time.time()
        while True:
            current = service.read_progress(user) or dict(service.IDLE)
            key = (current.get("percentage"), current.get("status"), current.get("message"))
            if key != last:
                last = key
                payload = {k: current.get(k) for k in ("percentage", "message", "status", "current_batch",
                                                       "total_batches", "processed_combinations")}
                payload.update(timestamp=time.time(), sleep_time=sleep_time)
                yield f"data: {json.dumps(payload)}\n\n"
            if current.get("status") in ("completed", "error") or time.time() - started > 3600:
                break
            await asyncio.sleep(sleep_time)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/filter/")
async def filter_post(request: Request, user: str = Depends(current_user)):
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        if "multipart" in (request.headers.get("content-type") or ""):
            return envelope(None, "Filter endpoint expects JSON data, not file upload. Use /api/upload/ for file uploads.",
                            "INVALID_CONTENT_TYPE", 400)
        return envelope(None, "Invalid JSON in request body", "INVALID_JSON", 400)
    result = await run_in_threadpool(service.apply_filter, user, body)
    return envelope(_paged(request, result), "Filtered results retrieved successfully", "FILTER_SUCCESS")


@app.get("/api/filter/")
async def filter_get(request: Request, page: int = 1, page_size: int = settings.PAGE_SIZE,
                     user: str = Depends(current_user)):
    result = await run_in_threadpool(service.get_page, user, page, page_size)
    return envelope(_paged(request, result), "Filtered results retrieved successfully", "FILTER_SUCCESS")


@app.get("/api/winners/{combo}/{part}/{match}/")
@app.get("/api/winners/{combo}/{part}/")
async def show_winners(combo: str, part: str, match: Optional[str] = None, user: str = Depends(current_user)):
    """power7/xtreme6: /api/winners/1,2,3,4,5,6,7/5/      digit games: /api/winners/1,2,3,4,5/straight/
    or the Match5_9 form /api/winners/1,2,3,4,5/chance/3/ (also chance_3)."""
    data = await run_in_threadpool(service.winners, user, combo, part, match)
    return envelope(data, f"Found {data['total_winners']} winners ({data['match_type']})", "WINNERS_FOUND")


def _csv(name_and_text):
    name, text = name_and_text
    return Response(text, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/download/{combo}/{part}/{match}/")
@app.get("/api/download/{combo}/{part}/")
async def download_winners(combo: str, part: str, match: Optional[str] = None, user: str = Depends(current_user)):
    return _csv(await run_in_threadpool(service.winners_csv, user, combo, part, match))


@app.get("/api/download-all/{combo}/")
async def download_all_winners(combo: str, user: str = Depends(current_user)):
    return _csv(await run_in_threadpool(service.all_winners_csv, user, combo))


@app.post("/api/session/clear/")
async def clear_session(user: str = Depends(current_user)):
    removed = await run_in_threadpool(service.clear, user)
    return envelope({"session_keys_cleared": removed, "session_flushed": True}, "Session cleared successfully",
                    "SESSION_CLEARED")


@app.post("/api/sessions/clear-all/")
async def clear_all_sessions(user: str = Depends(current_user)):
    n = await run_in_threadpool(service.clear_all)
    return envelope({"sessions_cleared": n}, f"Cleared {n} sessions", "ALL_SESSIONS_CLEARED")


# --------------------------------------------------------------------------- health (no auth)

@app.get("/api/live/")
async def live():
    return envelope({"status": "alive"}, "Service is alive", "LIVE")


@app.get("/api/health/")
@app.get("/api/ready/")
async def health():
    ok = True
    try:
        settings.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        probe = settings.JOBS_DIR / ".probe"
        probe.write_text("ok")
        probe.unlink()
    except OSError:
        ok = False
    data = {"status": "healthy" if ok else "unhealthy", "storage_writable": ok, "games": {g: engine_for(g).total_draws for g in GAMES},
            "database_configured": bool(settings.LOTTO_DATABASE_URL), "auth": "disabled" if settings.AUTH_DISABLED else "jwt"}
    return envelope(data, "Healthy" if ok else "Storage not writable", "HEALTHY" if ok else "UNHEALTHY",
                    200 if ok else 503)


@app.get("/api/status/")
@app.get("/api/health/database/")
async def status():
    import shutil

    import psutil

    disk = shutil.disk_usage(settings.DATA_DIR if settings.DATA_DIR.exists() else settings.BASE_DIR)
    mem = psutil.virtual_memory()
    data = {"cpu_count": psutil.cpu_count(), "workers": settings.WORKERS or max(1, (psutil.cpu_count() or 2) - 1),
            "memory_available_gb": round(mem.available / 2**30, 1), "disk_free_gb": round(disk.free / 2**30, 1),
            "processing": "CPU (counting)", "games": {g: engine_for(g).total_draws for g in GAMES}}
    return envelope(data, "Status", "STATUS")
