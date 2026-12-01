"""HTTP layer with FastAPI's TestClient and real RS256 tokens (skipped when fastapi/httpx are not installed)."""
import io
import json
import time

import pytest

fastapi = pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

import jwt  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from app import service, settings  # noqa: E402
from tests.helpers import csv_bytes, make_rows  # noqa: E402
from tests.test_db_source import fake_query, seed_rows  # noqa: E402


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    folder = tmp_path_factory.mktemp("keys")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    (folder / "public_key.pem").write_bytes(pub)
    settings.JWT_PUBLIC_KEY_PATH = str(folder / "public_key.pem")
    settings.AUTH_DISABLED = False
    settings.JOBS_DIR = tmp_path_factory.mktemp("jobs")
    from app import auth, main

    auth._public_key.cache_clear()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())

    def token(sub="u1", exp=3600):
        now = int(time.time())
        return jwt.encode({"sub": sub, "iat": now, "exp": now + exp, "userName": sub}, pem, algorithm="RS256")

    c = TestClient(main.app)
    c.token = token
    return c


def h(client, sub="u1"):
    return {"Authorization": f"Bearer {client.token(sub)}"}


def test_auth_required(client):
    r = client.post("/api/filter/", json={})
    assert r.status_code == 401 and r.json()["code"] == "NOT_AUTHENTICATED"
    r = client.post("/api/filter/", json={}, headers={"Authorization": f"Bearer {client.token(exp=-10)}"})
    assert r.status_code == 401 and "expired" in r.json()["message"].lower()


def test_health_and_games(client):
    assert client.get("/api/health/").json()["data"]["status"] == "healthy"
    games = client.get("/api/games/", headers=h(client)).json()["data"]["games"]
    assert {g["game"] for g in games} == {"fun5", "lucky3", "4ball", "xtreme6", "power7"}


def test_file_flow_fun5(client):
    files = {"customer_file": ("orders.csv", io.BytesIO(csv_bytes(make_rows("fun5", 500))), "text/csv")}
    r = client.post("/api/upload/", files=files, data={"budget": "9000", "straight_5_payout": "40000"},
                    headers=h(client))
    body = r.json()
    assert r.status_code == 200 and body["code"] == "PROCESSING_COMPLETE" and body["data"]["count"] == 100_000
    assert body["data"]["next"].endswith("/api/filter/?page=2")
    r = client.post("/api/filter/", content=json.dumps({"straight_5_type": "atleast", "straight_5_value": 1}),
                    headers={**h(client), "Content-Type": "text/plain"})
    assert r.status_code == 200 and r.json()["data"]["count"] > 0
    combo = r.json()["data"]["results"][0]["combo_str"]
    assert client.get(f"/api/winners/{combo}/straight/5/", headers=h(client)).json()["data"]["total_winners"] >= 1
    assert client.get(f"/api/winners/{combo}/chance_2/", headers=h(client)).status_code == 200
    r = client.get(f"/api/download-all/{combo}/", headers=h(client))
    assert r.headers["content-type"].startswith("text/csv")
    r = client.get("/api/filter/?page=1", headers=h(client, "u2"))
    assert r.status_code == 400 and r.json()["code"] == "PROCESSING_NOT_COMPLETE"


def test_db_flow(client, monkeypatch):
    tables = seed_rows()
    orig = service.analyze_db
    monkeypatch.setattr(service, "analyze_db",
                        lambda user, body, **k: orig(user, body, query_factory=lambda: fake_query(tables)))
    r = client.post("/api/analyze-db/", json={"game": "xtreme6", "draw_date": "2026-11-30"}, headers=h(client))
    assert r.status_code == 200 and r.json()["data"]["count"] == 177_100
    r = client.post("/api/analyze-db/", json={"game": "power7", "draw_date": "2026-11-30"}, headers=h(client))
    assert r.status_code == 400 and r.json()["errors"][0]["field"] == "game"


def test_bad_upload(client):
    files = {"customer_file": ("orders.txt", io.BytesIO(b"x"), "text/plain")}
    r = client.post("/api/upload/", files=files, headers=h(client))
    assert r.status_code == 400 and r.json()["code"] == "VALIDATION_ERROR"
