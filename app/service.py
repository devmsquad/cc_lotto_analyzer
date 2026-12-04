"""Everything the API does, without HTTP (tested directly in tests/).

One current analysis per user (JWT `sub`), on disk under ANALYZER_DATA_DIR/jobs/<user>/ (works with several
uvicorn workers, survives restarts; replaces the Django session):

    progress.json        live progress (read by the SSE endpoint)
    current.json         {"run": <id>} - which analysis is the current one (switched atomically)
    runs/<id>/           one finished analysis, never changed except its filter view:
        meta.json        game, source, payouts, budget, current filter + its view file, timings, invalid rows
        numbers.npy / flags.npy / details.json   the analysed lines
        counts.npy       every draw x every tier: winning lines            (int32)
        payout.npy       every draw: total payout   winners.npy  every draw: total winning lines
        view-<id>.npy    draw indexes of the current filter, in the current order

A new analysis is written to a new runs/<id>/ and only then made current, so a request that reads while the
same user uploads again (another tab, another worker) sees the old result or the new one, never half of each.
Old runs / views are removed a few minutes later. If an analysis fails, the previous one stays current.
"""

from __future__ import annotations

import csv
import hashlib
import logging
import io
import json
import os
import shutil
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from app import db_source, filters, parsing, settings
from app.engine import Engine, engine_for, payout_vector
from app.games import GAMES, Game, get_game


log = logging.getLogger("draw_analyzer")


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, errors: Optional[List[Dict[str, str]]] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.errors = status, code, message, errors or []


_run_slots = threading.BoundedSemaphore(settings.MAX_PARALLEL_RUNS)
_user_locks: Dict[str, threading.Lock] = {}
_user_locks_guard = threading.Lock()


def _lock(user: str) -> threading.Lock:
    with _user_locks_guard:
        return _user_locks.setdefault(user, threading.Lock())


def user_key(subject: str) -> str:
    return hashlib.sha256(str(subject).encode()).hexdigest()[:24]


def _dir(user: str) -> Path:
    return settings.JOBS_DIR / user


def _tmp(path: Path) -> Path:
    return path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp{path.suffix}")


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp(path)
    tmp.write_text(json.dumps(data, default=str))
    os.replace(tmp, path)


def _save_npy(path: Path, arr: np.ndarray) -> None:
    tmp = _tmp(path)
    np.save(tmp, arr)
    os.replace(tmp, path)


KEEP_OLD_SECONDS = 300      # old runs / filter views stay this long for requests still reading them


class _Replaced(Exception):
    """a file of the analysis vanished while reading (a newer analysis / clear replaced it)"""


def run_dir(user: str) -> Optional[Path]:
    try:
        run = json.loads((_dir(user) / "current.json").read_text())["run"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return _dir(user) / "runs" / str(run)


def _meta(user: str) -> Dict[str, Any]:
    folder = run_dir(user)
    if folder is None:
        return {}
    try:
        meta = json.loads((folder / "meta.json").read_text())
    except (OSError, ValueError):
        return {}
    meta["_run"] = str(folder)
    return meta


def _load(meta: Dict[str, Any], name: str, mmap: bool = True) -> np.ndarray:
    try:
        return np.load(Path(meta["_run"]) / f"{name}.npy", mmap_mode="r" if mmap else None)
    except FileNotFoundError:
        raise _Replaced() from None


def _view(meta: Dict[str, Any]) -> np.ndarray:
    return _load(meta, meta.get("view", "view-0.npy").removesuffix(".npy"))


def _save_meta(meta: Dict[str, Any]) -> None:
    _write_json(Path(meta["_run"]) / "meta.json", {k: v for k, v in meta.items() if k != "_run"})


def _prune(folder: Path, keep: set, pattern: str = "*") -> None:
    limit = time.time() - KEEP_OLD_SECONDS
    for p in folder.glob(pattern):
        try:
            if p.name not in keep and p.stat().st_mtime < limit:
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink()
        except OSError:
            pass


def _reading(fn):
    """public read functions: a run replaced / cleared while reading -> a clean answer, never a 500"""
    import functools

    @functools.wraps(fn)
    def wrapper(user, *args, **kwargs):
        for attempt in (1, 2):
            try:
                return fn(user, *args, **kwargs)
            except (_Replaced, FileNotFoundError):
                if attempt == 2 or run_dir(user) is None:
                    break
        if run_dir(user) is None:
            raise ServiceError(400, "PROCESSING_NOT_COMPLETE",
                               "Processing is not yet complete. Please upload and process data first.")
        raise ServiceError(409, "RESULTS_REPLACED", "A new analysis replaced these results; please reload.")
    return wrapper


# --------------------------------------------------------------------------- progress

LATEST_FILE = "latest_progress.json"
IDLE = {"status": "idle", "percentage": 0.0, "message": "Not started", "total_combinations": 0,
        "processed_combinations": 0, "current_batch": 0, "total_batches": 0}


def set_progress(user: str, base: Optional[Dict[str, Any]] = None, **values: Any) -> None:
    current = dict(base) if base is not None else (read_progress(user) or {})
    current.update(values, timestamp=time.time())
    _write_json(_dir(user) / "progress.json", current)
    _write_json(settings.JOBS_DIR / LATEST_FILE, {**current, "user": user})


def read_progress(user: Optional[str]) -> Optional[Dict[str, Any]]:
    path = (_dir(user) / "progress.json") if user else (settings.JOBS_DIR / LATEST_FILE)
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- games / payouts

# --------------------------------------------------------------------------- payouts saved in cc_lotto
# 1 Dec 2026: the payouts come from the cc_lotto database (what the admin saved in game_settings); a payout
# the admin never saved, and every payout when the database is not set or cannot be read, is the code default.
# Read fresh on every call (no cache), so a payout the admin saves is used at once; the last good read is kept
# only as a fallback for the moment the database cannot be reached.

_saved_lock = threading.Lock()
_saved_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def saved_payouts(query_factory: Optional["QueryFactory"] = None) -> Dict[str, Any]:
    """{"loaded": bool, "payouts": {game: {cc_lotto field: value}}, "updated_at", "error"}"""
    if not settings.LOTTO_DATABASE_URL and query_factory is None:
        return {"loaded": False, "payouts": {}, "updated_at": None, "error": "LOTTO_DATABASE_URL is not set"}
    now = time.monotonic()
    with _saved_lock:
        cached = _saved_cache["value"]
    try:
        q = (query_factory or _default_query)()
        try:
            found = db_source.load_saved_payouts(q)
        finally:
            getattr(q, "close", lambda: None)()
        value = {"loaded": True, "payouts": (found or {}).get("payouts", {}),
                 "updated_at": (found or {}).get("updated_at"), "error": None if found else "no payouts saved in cc_lotto yet"}
    except Exception as exc:  # noqa: BLE001 - the analyzer still works with the code defaults
        detail = exc.message if isinstance(exc, ServiceError) else f"{type(exc).__name__}: {_hide_password(str(exc))}"
        log.warning("saved payouts not read from the lotto database: %s", detail)
        value = {"loaded": False, "payouts": {}, "updated_at": None, "error": detail}
        if cached is not None and cached.get("loaded"):
            value = dict(cached, error=f"last read kept; now: {detail}")      # keep the last good values
    with _saved_lock:
        _saved_cache.update(at=now, value=value)
    return value


def base_payouts(game: Game, saved: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, float], Dict[str, str]]:
    """(payout per tier, where each came from: "database" | "default")."""
    payouts = {t: float(game.default_payouts.get(t, 0.0)) for t in game.tiers}
    source = {t: "default" for t in game.tiers}
    stored = ((saved or {}).get("payouts") or {}).get(game.name) or {}
    # same field names and order as cc_lotto applies them (see read_payouts)
    for field_name, tier in sorted(game.legacy_payout_fields.items()):
        if field_name in stored and tier in payouts:
            try:
                value = float(stored[field_name])
            except (TypeError, ValueError):
                continue
            if value >= 0 and value == value:
                payouts[tier], source[tier] = value, "database"
    return payouts, source


def games_info(saved: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    saved = saved if saved is not None else saved_payouts()
    out = []
    for g in GAMES.values():
        payouts, source = base_payouts(g, saved)
        out.append({
            "game": g.name, "title": g.title, "family": g.family, "numbers_per_line": g.size,
            "numbers": "digits 0-9" if g.family == "digit" else f"1..{g.pool_max}, all different",
            "total_draws": engine_for(g.name).total_draws, "tiers": list(g.tiers),
            "tier_labels": {t: g.tier_label(t) for t in g.tiers},
            "default_payouts": payouts,                       # what an analysis uses when no payout is sent
            "payout_source": "database" if "database" in source.values() else "default",
            "payout_sources": source,
            "code_default_payouts": g.default_payouts,
            "payout_fields": list(dict.fromkeys([f"payout_{t}" for t in g.tiers] + sorted(g.legacy_payout_fields))),
            "products": list(g.products)})
    return out


def _number(value: Any, name: str, default: float, errors: List[Dict[str, str]], positive: bool = False) -> float:
    if value in (None, ""):
        return default
    try:
        v = float(value)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError
    except (TypeError, ValueError):
        errors.append({"field": name, "message": "A valid number is required."})
        return default
    if positive and v <= 0:
        errors.append({"field": name, "message": "Budget must be greater than 0" if name == "budget"
                       else "Must be greater than 0"})
    elif v < 0:
        errors.append({"field": name, "message": "Ensure this value is greater than or equal to 0."})
    return v


def read_payouts(game: Game, form: Dict[str, Any], errors: List[Dict[str, str]],
                 base: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    payouts = dict(base) if base is not None else {t: float(game.default_payouts.get(t, 0.0)) for t in game.tiers}
    # old names; sorted so the cc_lotto alias (straight_payout, match_m_payout) wins over straight_5_payout /
    # chance_s_payout, exactly as cc_lotto applies them
    for field_name, tier in sorted(game.legacy_payout_fields.items()):
        if form.get(field_name) not in (None, ""):
            payouts[tier] = _number(form[field_name], field_name, payouts[tier], errors)
    for tier in game.tiers:                                               # generic names win
        name = f"payout_{tier}"
        if form.get(name) not in (None, ""):
            payouts[tier] = _number(form[name], name, payouts[tier], errors)
    return payouts


def _common_form(game: Game, form: Dict[str, Any], errors) -> Tuple[float, Dict[str, float], int]:
    budget = _number(form.get("budget"), "budget", settings.DEFAULT_BUDGET, errors, positive=True)
    payouts = read_payouts(game, form, errors, base_payouts(game, saved_payouts())[0])
    page = 1
    if form.get("page") not in (None, ""):
        try:
            page = max(1, int(form["page"]))
        except (TypeError, ValueError):
            errors.append({"field": "page", "message": "A valid integer is required."})
    return budget, payouts, page


# --------------------------------------------------------------------------- rows

def build_rows(game: Game, eng: Engine, indexes: np.ndarray, counts, payout, winners,
               payouts: Dict[str, float], budget: float) -> List[Dict[str, Any]]:
    numbers = eng.draw_numbers(indexes)
    rows = []
    for k, idx in enumerate(indexes):
        c = {t: int(v) for t, v in zip(game.tiers, counts[idx])}
        amounts = {t: c[t] * float(payouts[t]) for t in game.tiers}
        total = float(payout[idx])
        row: Dict[str, Any] = {"combo_str": ",".join(str(int(v)) for v in numbers[k]), "game": game.name,
                               "total_payout": total, "total_winners": int(winners[idx]),
                               "within_budget": total <= budget, "counts": c, "amounts": amounts}
        if game.family == "pool":                                   # old Power 7 shape
            row["match_counts"] = c
            row["amounts"] = {t: amounts[t] for t in game.tiers}    # "7".."3"
        else:                                                       # old Match5_9 shape
            n = game.size
            row["straight_results"] = {f"{n}_count": c["straight"], f"{n}_count_amnt": amounts["straight"]}
            row["rumble_results"] = {f"{n}_count": c["rumble"], f"{n}_count_amnt": amounts["rumble"]}
            row["chance_results"] = {}
            for m in range(n, 0, -1):
                row["chance_results"][f"{m}_count"] = c[f"chance_{m}"]
                row["chance_results"][f"{m}_count_amnt"] = amounts[f"chance_{m}"]
        rows.append(row)
    return rows


def _page(user: str, meta: Dict[str, Any], page: int, page_size: int):
    game, eng = get_game(meta["game"]), engine_for(meta["game"])
    view = _view(meta)
    total = int(len(view))
    pages = -(-total // page_size) if total else 0
    if total and not 1 <= page <= pages:
        raise ServiceError(404, "PAGE_NOT_FOUND", "Page not found")
    chosen = np.asarray(view[(page - 1) * page_size: page * page_size]) if total else np.zeros(0, dtype=np.int64)
    rows = build_rows(game, eng, chosen, _load(meta, "counts"), _load(meta, "payout"), _load(meta, "winners"),
                      meta["payouts"], meta["budget"])
    return rows, total, pages


def _metadata(meta: Dict[str, Any], total: int, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"game": meta.get("game"), "source": meta.get("source"),
            "processing_time": meta.get("processing_time", 0), "processing_type": "CPU (counting)",
            "processing_method": "CPU", "cuda_accelerated": False, "filter_time": meta.get("filter_time", 0),
            "total_combinations": total, "original_count": meta.get("original_count"),
            # 4 Dec 2026: sales (AED) of the analysed game: file = row amounts, database = entry_price_aed
            "total_sales": meta.get("total_sales"),
            "payouts": meta.get("payouts", {}), "budget": meta.get("budget"),
            "sort_order": meta.get("sort_order", "asc"), "storage_type": "disk",
            "filtering_method": "vectorized (all draws)", **(extra or {})}


# --------------------------------------------------------------------------- analyse

def _analyse(user: str, game: Game, budget: float, payouts: Dict[str, float], page: int, page_size: int,
             load_lines: Callable[[], parsing.Lines], source: Dict[str, Any]) -> Dict[str, Any]:
    if not _run_slots.acquire(blocking=False):
        set_progress(user, IDLE, status="queued", message="Waiting for another analysis to finish")
        _run_slots.acquire()
    try:
        with _lock(user):
            return _run(user, game, budget, payouts, page, page_size, load_lines, source)
    finally:
        _run_slots.release()


def _run(user, game, budget, payouts, page, page_size, load_lines, source) -> Dict[str, Any]:
    started = time.time()
    cleanup_old_jobs()
    eng = engine_for(game.name)
    set_progress(user, IDLE, status="starting", message="Reading the tickets...",
                 total_combinations=eng.total_draws, total_batches=max(1, -(-eng.total_draws // 400_000)))
    log.info("analysis start user=%s game=%s source=%s", user, game.name, source)
    try:
        lines = load_lines()
    except (parsing.FileFormatError, db_source.DBSourceError) as exc:
        set_progress(user, status="error", message=str(exc))
        log.warning("analysis failed user=%s game=%s: %s", user, game.name, exc)
        raise ServiceError(400, "INVALID_SOURCE", str(exc)) from None
    if not len(lines.numbers0):
        msg = (f"No valid {game.title} lines found. Please check the file / the date."
               if lines.source == "file" else f"No {game.title} lines in the database for this choice.")
        set_progress(user, status="error", message=msg)
        log.warning("analysis failed user=%s game=%s: %s (invalid rows %s)", user, game.name, msg, lines.invalid_rows)
        raise ServiceError(400, "NO_VALID_COUPONS", msg, [
            {"field": "source", "message": f"row {s['row']}: {s['reason']}"} for s in lines.invalid_samples[:20]])

    def on_progress(done: int, total: int) -> None:
        set_progress(user, status="processing", percentage=round(done * 100.0 / total, 1),
                     processed_combinations=done, current_batch=-(-done // 400_000),
                     message=f"Processed {done:,} of {total:,} combinations")

    counts = eng.count_all(lines.numbers0, lines.flags, workers=settings.WORKERS, progress=on_progress)
    payout = counts.astype(np.float64) @ payout_vector(game, payouts)
    winners = counts.sum(axis=1, dtype=np.int64).astype(np.int32)      # <= 3 x lines
    if counts.size and int(counts.max()) <= np.iinfo(np.uint16).max:   # Power 7: 373 MB -> 186 MB on disk
        counts = counts.astype(np.uint16)
    view = filters.order_of(np.arange(eng.total_draws, dtype=np.int64), payout, "asc").astype(np.int32)

    run_id = f"{time.time_ns()}-{os.getpid()}-{threading.get_ident()}"
    folder = _dir(user) / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, arr in (("numbers", lines.numbers0), ("flags", lines.flags), ("counts", counts),
                      ("payout", payout), ("winners", winners), ("view-0", view)):
        _save_npy(folder / f"{name}.npy", arr)
    _write_json(folder / "details.json", {"rows": lines.details})
    processing_time = time.time() - started
    meta = {"game": game.name, "source": source, "budget": budget, "payouts": payouts,
            "rows_read": lines.rows_read, "game_rows": lines.game_rows, "lines": int(len(lines.numbers0)),
            "invalid_rows": lines.invalid_rows, "invalid_samples": lines.invalid_samples,
            "other_products": lines.other_products, "tables_read": lines.tables_read,
            "total_sales": round(float(lines.total_sales), 2),
            "processing_time": processing_time, "filter_time": 0, "original_count": eng.total_draws,
            "sort_order": "asc", "filters": None, "processing_complete": True, "created_at": time.time(),
            "view": "view-0.npy", "_run": str(folder)}
    _save_meta(meta)
    previous = run_dir(user)
    _write_json(_dir(user) / "current.json", {"run": run_id})          # the switch
    _prune(_dir(user) / "runs", {run_id, previous.name if previous else ""})
    log.info("analysis done user=%s game=%s lines=%s invalid=%s draws=%s time=%.2fs", user, game.name,
             meta["lines"], lines.invalid_rows, eng.total_draws, processing_time)
    set_progress(user, status="completed", percentage=100.0, processed_combinations=eng.total_draws,
                 message=f"Processing completed in {processing_time:.2f} seconds")

    if page > -(-eng.total_draws // page_size):
        page = 1
    rows, total, pages = _page(user, meta, page, page_size)
    return {"count": total, "results": rows, "page": page, "total_pages": pages,
            "metadata": _metadata(meta, total, {
                "lines": meta["lines"], "tickets": meta["lines"], "rows_read": lines.rows_read,
                "game_rows": lines.game_rows, "invalid_rows": lines.invalid_rows,
                "invalid_samples": lines.invalid_samples, "other_products": lines.other_products,
                "tables_read": lines.tables_read, "draws_without_winner": int((winners == 0).sum())}),
            "progress": read_progress(user)}


def _pick_game(filename: str, data: Any, requested: Any) -> Game:
    if requested not in (None, ""):
        try:
            return get_game(str(requested))
        except KeyError as exc:
            raise ServiceError(400, "VALIDATION_ERROR", "Validation failed",
                               [{"field": "game", "message": str(exc.args[0])}]) from None
    try:
        found = parsing.products_in_file(filename, data)
    except parsing.FileFormatError as exc:
        raise ServiceError(400, "INVALID_SOURCE", str(exc)) from None
    known = [g for g in found if not g.startswith("other:")]
    if len(known) == 1:
        return GAMES[known[0]]
    if not known:
        raise ServiceError(400, "NO_VALID_COUPONS", "No supported game in the file. Products found: "
                           + ", ".join(sorted(k.split(":", 1)[1] for k in found)) if found else "The file has no rows.")
    raise ServiceError(400, "GAME_REQUIRED", "The file has several games; send `game` = one of: "
                       + ", ".join(f"{g} ({found[g]} rows)" for g in sorted(known)),
                       [{"field": "game", "message": "required for this file"}])


def upload(user: str, filename: str, data: bytes, form: Dict[str, Any], page_size: int = settings.PAGE_SIZE):
    errors: List[Dict[str, str]] = []
    if not filename or not filename.lower().endswith((".xlsx", ".csv")):
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed",
                           [{"field": "customer_file", "message": "Only .xlsx and .csv files are supported."}])
    if len(data) > settings.MAX_UPLOAD_MB * 1024 * 1024:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed",
                           [{"field": "customer_file", "message": f"File is larger than {settings.MAX_UPLOAD_MB:g} MB."}])
    requested = form.get("game") or settings.DEFAULT_GAME or None
    if requested not in (None, ""):                  # check the form before reading the file
        game = _pick_game(filename, None, requested)
        budget, payouts, page = _common_form(game, form, errors)
        if errors:
            raise ServiceError(400, "VALIDATION_ERROR", "Validation failed", errors)
    try:
        table = parsing.read_table(filename, data)   # read once: game detection + parsing
    except parsing.FileFormatError as exc:
        raise ServiceError(400, "INVALID_SOURCE", str(exc)) from None
    game = _pick_game(filename, table, requested)
    budget, payouts, page = _common_form(game, form, errors)
    if errors:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed", errors)
    return _analyse(user, game, budget, payouts, page, page_size,
                    lambda: parsing.parse_file(game, filename, table), {"type": "file", "filename": filename})


def _date(value: Any, name: str, errors) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        errors.append({"field": name, "message": "Use YYYY-MM-DD."})
        return None


def _datetime(value: Any, name: str, errors) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        v = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return v if v.tzinfo else v.replace(tzinfo=db_source.DUBAI)
    except ValueError:
        errors.append({"field": name, "message": "Use ISO date-time, e.g. 2026-11-30T21:00:00+04:00."})
        return None


QueryFactory = Callable[[], db_source.Query]


def _hide_password(text: str) -> str:
    """postgresql://user:SECRET@host -> postgresql://user:***@host ; password=SECRET -> password=***"""
    import re

    text = re.sub(r"(://[^:/@\s]+:)[^@\s]*@", r"\1***@", text)
    return re.sub(r"(password\s*=\s*)('[^']*'|\S+)", r"\1***", text, flags=re.I)


def _default_query() -> db_source.Query:
    if not settings.LOTTO_DATABASE_URL:
        raise ServiceError(503, "DB_NOT_CONFIGURED", "LOTTO_DATABASE_URL is not set on the analyzer server.")
    try:
        return db_source.psycopg_query(settings.LOTTO_DATABASE_URL)
    except Exception as exc:  # noqa: BLE001
        log.error("cannot connect to the lotto database: %s: %s", type(exc).__name__, _hide_password(str(exc)))
        raise ServiceError(503, "DB_UNAVAILABLE", f"Cannot connect to the lotto database: {type(exc).__name__}") from None


def analyze_db(user: str, body: Any, page_size: int = settings.PAGE_SIZE,
               query_factory: Optional[QueryFactory] = None) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed",
                           [{"field": "body", "message": "JSON object expected."}])
    errors: List[Dict[str, str]] = []
    try:
        game = get_game(str(body.get("game") or ""))
    except KeyError as exc:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed",
                           [{"field": "game", "message": str(exc.args[0])}]) from None
    if game.name not in settings.DB_GAMES:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed", [{
            "field": "game", "message": f"{game.title} is not in the lotto database; upload a file. "
                                        f"Database games: {', '.join(settings.DB_GAMES)}"}])
    draw = _date(body.get("draw_date"), "draw_date", errors)
    start = _datetime(body.get("start_datetime"), "start_datetime", errors)
    end = _datetime(body.get("end_datetime"), "end_datetime", errors)
    if not errors and (draw is None) == (start is None or end is None):
        errors.append({"field": "draw_date", "message": "Give draw_date, or start_datetime and end_datetime."})
    budget, payouts, page = _common_form(game, body, errors)
    if errors:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed", errors)
    factory = query_factory or _default_query
    source = {"type": "database", "draw_date": draw.isoformat() if draw else None,
              "start_datetime": start.isoformat() if start else None, "end_datetime": end.isoformat() if end else None}

    def load() -> parsing.Lines:
        q = factory()
        try:
            return db_source.load_lines(game, q, draw_date=draw, start=start, end=end)
        finally:
            getattr(q, "close", lambda: None)()

    return _analyse(user, game, budget, payouts, page, page_size, load, source)


# --------------------------------------------------------------------------- filter / pages

def _require(user: str) -> Dict[str, Any]:
    meta = _meta(user)
    if not meta.get("processing_complete"):
        raise ServiceError(400, "PROCESSING_NOT_COMPLETE",
                           "Processing is not yet complete. Please upload and process data first.")
    return meta


@_reading
def apply_filter(user: str, body: Any, page_size: int = settings.PAGE_SIZE) -> Dict[str, Any]:
    meta = _require(user)
    game = get_game(meta["game"])
    try:
        f = filters.validate(game, body)
    except filters.FilterError as exc:
        raise ServiceError(400, "VALIDATION_ERROR", "Validation failed", exc.errors) from None
    with _lock(user):
        started = time.time()
        payout = np.asarray(_load(meta, "payout"))
        mask = filters.mask_for(game, f, np.asarray(_load(meta, "counts")), payout, np.asarray(_load(meta, "winners")),
                                meta["budget"], payout_vector(game, meta["payouts"]))
        view = filters.order_of(np.flatnonzero(mask), payout, f["sort_order"]).astype(np.int32)
        name = f"view-{time.time_ns()}-{os.getpid()}.npy"
        _save_npy(Path(meta["_run"]) / name, view)
        old_view = meta.get("view")
        meta.update(filters=f, sort_order=f["sort_order"], filter_time=time.time() - started, view=name)
        _save_meta(meta)                                                # view + its filter switch together
        _prune(Path(meta["_run"]), {name, old_view or ""}, "view-*.npy")
    rows, total, pages = _page(user, meta, 1, page_size)
    return {"count": total, "results": rows, "page": 1, "total_pages": pages,
            "metadata": _metadata(meta, total, {"active_filters": filters.describe(f)})}


@_reading
def get_page(user: str, page: int, page_size: int = settings.PAGE_SIZE) -> Dict[str, Any]:
    meta = _require(user)
    page_size = max(1, min(int(page_size or settings.PAGE_SIZE), settings.MAX_PAGE_SIZE))
    rows, total, pages = _page(user, meta, page, page_size)
    return {"count": total, "results": rows, "page": page, "total_pages": pages, "metadata": _metadata(meta, total)}


# --------------------------------------------------------------------------- winners

def _tiers_for(game: Game, part: Any, match: Any = None) -> List[str]:
    """Which tiers a winners request means:
       pool:  "3".."7"                       digit: "straight", "rumble", "chance" (all chance tiers),
              "chance_4", or Match5_9 style part="chance" + match="4" / part="straight" + match="5"."""
    p = str(part if part is not None else "").strip().lower()
    m = str(match if match is not None else "").strip().lower()
    if game.family == "pool":
        if p in game.tiers and not m:
            return [p]
    else:
        if p in game.tiers and not m:
            return [p]
        if p == "chance" and not m:
            return [t for t in game.tiers if t.startswith("chance_")]
        if p in ("straight", "rumble") and m in ("", str(game.size)):
            return [p]
        if p == "chance" and f"chance_{m}" in game.tiers:
            return [f"chance_{m}"]
    raise ServiceError(400, "INVALID_MATCH_TYPE", f"{game.title}: match type must be one of {', '.join(game.tiers)}"
                       + (" (or straight / rumble / chance + match count)" if game.family == "digit" else ""))


def _winning_lines(user: str, combo: str, tiers: Optional[List[str]]):
    meta = _require(user)
    game, eng = get_game(meta["game"]), engine_for(meta["game"])
    try:
        draw = eng.parse_draw(combo)
    except ValueError as exc:
        raise ServiceError(400, "INVALID_COMBINATION", str(exc)) from None
    numbers0, flags = _load(meta, "numbers", mmap=False), _load(meta, "flags", mmap=False)
    details = json.loads((Path(meta["_run"]) / "details.json").read_text())["rows"]
    res = eng.line_results(numbers0, flags, draw)               # (lines, tiers)
    wanted = tiers or list(game.tiers)
    hits = []                                                    # (line, tier) in file order
    for i in np.flatnonzero(res[:, [game.tiers.index(t) for t in wanted]].any(axis=1)):
        for t in wanted:
            if res[i, game.tiers.index(t)]:
                hits.append((int(i), t))
    _fill_db_details(game, [details[i] for i in {i for i, _ in hits}])
    return meta, game, draw, details, hits


def _fill_db_details(game: Game, rows: List[Dict[str, Any]]) -> None:
    """Database runs keep only table + id per line; read ticket / POS / store of the winning lines now."""
    need: Dict[str, List[Dict[str, Any]]] = {}
    for d in rows:
        if "_id" in d and "order_id" not in d:
            need.setdefault(d["_table"], []).append(d)
    if not need:
        return
    q = _default_query()
    try:
        for table, items in need.items():
            found = db_source.load_details(q, game, table, [d["_id"] for d in items])
            for d in items:
                row = found.get(int(d["_id"]))
                full = db_source.detail_of(game, row or {}, d.get("numbers", ""))
                if row is None:
                    full["order_id"] = f"(line {d['_id']} no longer in {table})"
                d.update(full)
    except ServiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.error("winner details not read from the lotto database: %s: %s", type(exc).__name__, _hide_password(str(exc)))
        raise ServiceError(503, "DB_UNAVAILABLE", f"Cannot read ticket details from the lotto database: {type(exc).__name__}") from None
    finally:
        getattr(q, "close", lambda: None)()


def _matching(game: Game, draw: List[int], line_numbers: str, tier: str) -> str:
    if game.family == "pool":
        return ",".join(str(v) for v in sorted(set(draw) & {int(x) for x in line_numbers.split(",")}))
    if tier in ("straight", "rumble"):
        return ",".join(str(v) for v in draw)
    m = int(tier.split("_")[1])
    return ",".join(str(v) for v in draw[-m:])


@_reading
def winners(user: str, combo: str, part: Any, match: Any = None) -> Dict[str, Any]:
    meta = _require(user)
    game = get_game(meta["game"])
    tiers = _tiers_for(game, part, match)
    meta, game, draw, details, hits = _winning_lines(user, combo, tiers)
    out = []
    for serial, (i, t) in enumerate(hits, start=1):
        d = details[i]
        out.append({"sl_no": serial, "pos_no": d.get("pos_no"), "order_id": d.get("order_id"),
                    "product_name": d.get("product_name"), "store_name": d.get("store_name"),
                    "seller_name": d.get("seller_name"), "seller_mobile": d.get("seller_mobile"),
                    "numbers": d.get("numbers"), "game_type": t.split("_")[0] if game.family == "digit" else "match",
                    "match_type": game.tier_label(t), "tier": t,
                    "matches": int(t) if game.family == "pool" else (game.size if t in ("straight", "rumble") else int(t.split("_")[1])),
                    "payout": float(meta["payouts"][t]), "matching_numbers": _matching(game, draw, d.get("numbers", ""), t)})
    shown = tiers[0] if len(tiers) == 1 else str(part)
    return {"winners": out, "game": game.name, "game_type": str(part), "match_type": int(shown) if shown.isdigit() else shown,
            "combination": combo, "total_winners": len(out)}


CSV_HEADER = ["Sl.No", "TICKET ID", "SELLER FIRST NAME", "SELLER LAST NAME", "SELLER MOBILE", "COUPONS",
              "STRAIGHT AMOUNT", "RUMBLE AMOUNT", "CHANCE AMOUNT", "WINNER TYPE", "WINNING AMOUNT", "MATCHING NUMBER"]


def _csv(meta, game, draw, details, hits, sort_by_amount: bool) -> str:
    rows = []
    for i, t in hits:
        d = details[i]
        label = game.tier_label(t) if game.family == "digit" else f"{t} Match Prize"
        rows.append([d.get("order_id"), d.get("store_name"), d.get("seller_name"), d.get("seller_mobile"),
                     d.get("numbers"), d.get("straight_amount") or 0, d.get("rumble_amount") or 0,
                     d.get("chance_amount") or 0, label, meta["payouts"][t], _matching(game, draw, d.get("numbers", ""), t)])
    if sort_by_amount:                     # highest prize first; equal prizes keep the order of the lines
        rows.sort(key=lambda r: -float(r[9]))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for serial, r in enumerate(rows, start=1):
        w.writerow([serial] + r)
    return buf.getvalue()


@_reading
def winners_csv(user: str, combo: str, part: Any, match: Any = None) -> Tuple[str, str]:
    meta = _require(user)
    game = get_game(meta["game"])
    tiers = _tiers_for(game, part, match)
    meta, game, draw, details, hits = _winning_lines(user, combo, tiers)
    label = "_".join(str(x) for x in (part, match) if x not in (None, ""))
    return f"winners_{label}_matches_{combo}.csv", _csv(meta, game, draw, details, hits, False)


@_reading
def all_winners_csv(user: str, combo: str) -> Tuple[str, str]:
    meta, game, draw, details, hits = _winning_lines(user, combo, None)
    return f"all_winners_{combo}.csv", _csv(meta, game, draw, details, hits, True)


# --------------------------------------------------------------------------- sessions / housekeeping

def clear(user: str) -> List[str]:
    folder = _dir(user)
    with _lock(user):
        removed = sorted(p.name for p in folder.glob("*")) if folder.exists() else []
        shutil.rmtree(folder, ignore_errors=True)
    return removed


def clear_all() -> int:
    if not settings.JOBS_DIR.exists():
        return 0
    n = 0
    for folder in settings.JOBS_DIR.iterdir():
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            n += 1
    return n


def cleanup_old_jobs() -> None:
    if not settings.JOBS_DIR.exists():
        return
    limit = time.time() - settings.JOB_TTL_HOURS * 3600
    for folder in settings.JOBS_DIR.iterdir():
        try:
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
