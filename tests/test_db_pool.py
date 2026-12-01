"""Connection pool limits and the 503 answer when the database is full (issue #5)."""
import pytest
from sqlalchemy import exc as sa_exc

from app import create_app, flightdata, pool_options


@pytest.fixture
def client(monkeypatch):
    """App on in-memory SQLite (no pool limits), without a flight data source."""
    monkeypatch.setattr(flightdata, "get_states", lambda w: [])
    app = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:", "TESTING": True,
                      "FLIGHT_CACHE_SECONDS": 0})
    return app.test_client()


def test_pool_defaults(monkeypatch):
    for name in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    opts = pool_options()
    assert (opts["pool_size"], opts["max_overflow"], opts["pool_timeout"]) == (2, 0, 10.0)
    assert opts["pool_pre_ping"] is True


def test_pool_from_env(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "3")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "2.5")
    opts = pool_options()
    assert (opts["pool_size"], opts["max_overflow"], opts["pool_timeout"]) == (3, 1, 2.5)


def test_k8s_budget_fits_cloud_sql():
    """maxReplicas x workers x pool must stay within the ~14 usable connections."""
    import yaml
    deploy = yaml.safe_load(open("k8s/deployment.yaml"))
    hpa = yaml.safe_load(open("k8s/hpa.yaml"))
    env = {e["name"]: e.get("value") for e in deploy["spec"]["template"]["spec"]["containers"][0]["env"]}
    per_worker = int(env["DB_POOL_SIZE"]) + int(env["DB_MAX_OVERFLOW"])
    total = hpa["spec"]["maxReplicas"] * int(env["WEB_CONCURRENCY"]) * per_worker
    assert total <= 14, f"{total} connections at full scale-out"


def _raise(error):
    def fail(watch):
        raise error
    return fail


def test_pool_timeout_is_503(client, monkeypatch):
    wid = client.post("/watches", json={"name": "a", "kind": "aircraft", "icao24": "abcdef"}).get_json()["id"]
    monkeypatch.setattr(flightdata, "get_states", _raise(sa_exc.TimeoutError("QueuePool limit reached")))
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert r.get_json() == {"error": "database busy, try again"}


def test_too_many_connections_is_503(client, monkeypatch):
    wid = client.post("/watches", json={"name": "a", "kind": "aircraft", "icao24": "abcdef"}).get_json()["id"]
    orig = Exception({"C": "53300", "M": "remaining connection slots are reserved"})
    monkeypatch.setattr(flightdata, "get_states", _raise(sa_exc.DatabaseError("connect", {}, orig)))
    assert client.get(f"/watches/{wid}/aircraft").status_code == 503


def test_other_database_errors_stay_500(client, monkeypatch):
    wid = client.post("/watches", json={"name": "a", "kind": "aircraft", "icao24": "abcdef"}).get_json()["id"]
    orig = Exception({"C": "23503", "M": "violates foreign key constraint"})
    monkeypatch.setattr(flightdata, "get_states", _raise(sa_exc.IntegrityError("insert", {}, orig)))
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 500 and r.get_json() == {"error": "internal server error"}
