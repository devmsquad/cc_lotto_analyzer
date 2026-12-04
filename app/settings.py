"""Settings from the environment (.env next to the app is read when python-dotenv is installed)."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
try:  # optional
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except Exception:  # noqa: BLE001
    pass


def _bool(name: str, default: bool) -> bool:
    return str(os.getenv(name, str(default))).strip().lower() in {"1", "true", "yes", "on"}


DATA_DIR = Path(os.getenv("ANALYZER_DATA_DIR", str(BASE_DIR / "data"))).resolve()
JOBS_DIR = DATA_DIR / "jobs"
LOG_DIR = Path(os.getenv("ANALYZER_LOG_DIR", str(BASE_DIR / "logs"))).resolve()
LOG_KEEP_DAYS = int(os.getenv("ANALYZER_LOG_KEEP_DAYS", "30") or 30)
LOG_LEVEL = os.getenv("ANALYZER_LOG_LEVEL", "INFO").strip().upper() or "INFO"
JOB_TTL_HOURS = float(os.getenv("ANALYZER_JOB_TTL_HOURS", "24"))
WORKERS = int(os.getenv("ANALYZER_WORKERS", "0") or 0)              # 0 = CPU count - 1
# 1 Dec 2026: upload / analyze-db wait this long for the result; a longer analysis goes on in the background and
# the request answers 202 PROCESSING_STARTED (Cloudflare closes a request after 100 s with error 524).
SYNC_WAIT_SECONDS = max(1.0, float(os.getenv("ANALYZER_SYNC_WAIT_SECONDS", "25") or 25))
MAX_PARALLEL_RUNS = max(1, int(os.getenv("ANALYZER_MAX_PARALLEL_RUNS", "1") or 1))
MAX_UPLOAD_MB = float(os.getenv("ANALYZER_MAX_UPLOAD_MB", "200"))
PAGE_SIZE = 2000
MAX_PAGE_SIZE = 5000

# defaults of the old upload form
DEFAULT_BUDGET = 10_000_000.0
# price of one line (AED) when the sale row has no entry_price_aed (cc_lotto default: AED 5 per entry)
DEFAULT_ENTRY_PRICE = float(os.getenv("ANALYZER_DEFAULT_ENTRY_PRICE", "5") or 5)

# game when an upload does not send `game` and the file has several games (empty = ask the client)
DEFAULT_GAME = os.getenv("ANALYZER_DEFAULT_GAME", "").strip()

# cc_lotto database (read only) for POST /api/analyze-db/
LOTTO_DATABASE_URL = os.getenv("LOTTO_DATABASE_URL", "").strip()
DB_GAMES = [g.strip() for g in os.getenv("ANALYZER_DB_GAMES", "fun5,lucky3,4ball,xtreme6").split(",") if g.strip()]

# JWT (RS256), same tokens as the old Django service: public key of the issuer
JWT_PUBLIC_KEY_PATH = os.getenv("JWT_PUBLIC_KEY_PATH", str(BASE_DIR / "rsa-keys" / "public_key.pem"))
JWT_ALGORITHMS = [a.strip() for a in os.getenv("JWT_ALGORITHMS", "RS256").split(",") if a.strip()]
AUTH_DISABLED = _bool("AUTH_DISABLED", False)                       # local testing only

CORS_ALLOW_ORIGINS = [o.strip() for o in os.getenv(
    "CORS_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",") if o.strip()]
