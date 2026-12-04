"""A watch deleted while /aircraft stores its snapshots (issue #5, fix 5), and
starting the app without the database (issue #5, fix 2).

The /aircraft tests use a SQLite file with foreign keys switched on, so the
database refuses snapshots of a missing watch the way PostgreSQL does. On Cloud
SQL, pg8000 reports that refusal as a plain DatabaseError, not IntegrityError;
test_pg8000_style_error_is_404 imitates that.

The row lock in DELETE only takes effect on PostgreSQL (SQLite ignores
FOR UPDATE), so here we only check that DELETE asks for it.
"""
import pg8000
import pytest
from sqlalchemy import event, text
from sqlalchemy.dialects.postgresql.pg8000 import PGDialect_pg8000
from sqlalchemy.exc import DBAPIError, IntegrityError

from app import create_app, flightdata
from app.models import AircraftSnapshot, Watch, db

STATE = {"icao24": "4baa4e", "callsign": "THY7AB", "lat": 41.26, "lon": 28.74,
         "altitude": 3200.0, "velocity": 140.0}


@pytest.fixture
def app(tmp_path, monkeypatch):
    """App on a SQLite file with foreign keys enforced, no flight data cache."""
    monkeypatch.setattr(flightdata, "get_states", lambda watch: [dict(STATE)])
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'race.db'}",
                      "TESTING": True, "FLIGHT_CACHE_SECONDS": 0})
    with app.app_context():
        event.listen(db.engine, "connect",
                     lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
        db.engine.dispose()          # reconnect so the listener applies
    return app


def new_watch(client):
    """Create an airport watch and return its id."""
    return client.post("/watches", json={"name": "IST", "kind": "airport",
                                         "airport": "LTFM"}).get_json()["id"]


def delete_from_other_connection(watch_id):
    """What a DELETE request running at the same time would do."""
    with db.engine.begin() as other:
        other.execute(text("DELETE FROM watches WHERE id = :id"), {"id": watch_id})


def pg8000_foreign_key_error():
    """The exception SQLAlchemy raises on Cloud SQL for a foreign key violation:
    pg8000 gives a plain DatabaseError (code 23503), so it is not IntegrityError."""
    orig = pg8000.exceptions.DatabaseError(
        {"S": "ERROR", "C": "23503", "M": "insert or update on table \"aircraft_snapshots\" "
                                          "violates foreign key constraint"})
    err = DBAPIError.instance("INSERT INTO aircraft_snapshots ...", {}, orig,
                              pg8000.dbapi.Error, dialect=PGDialect_pg8000())
    assert not isinstance(err, IntegrityError)   # the whole point of this helper
    return err


def test_aircraft_for_watch_deleted_meanwhile_is_404(app, monkeypatch):
    """Real foreign key error (SQLite): the watch disappears during the fetch → 404."""
    client = app.test_client()
    wid = new_watch(client)

    def fetch_while_someone_deletes(watch):
        """Another request deletes the watch during our fetch."""
        delete_from_other_connection(watch.id)
        return [dict(STATE)]

    monkeypatch.setattr(flightdata, "get_states", fetch_while_someone_deletes)
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 404 and r.get_json() == {"error": "watch not found"}


def test_pg8000_style_error_is_404(app, monkeypatch):
    """Same race with the error type Cloud SQL gives (plain DatabaseError) → 404."""
    client = app.test_client()
    wid = new_watch(client)

    def commit_like_cloud_sql():
        """The watch was deleted meanwhile; PostgreSQL refuses our snapshots."""
        delete_from_other_connection(wid)
        raise pg8000_foreign_key_error()

    monkeypatch.setattr(db.session, "commit", commit_like_cloud_sql)
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 404 and r.get_json() == {"error": "watch not found"}


def test_database_error_with_existing_watch_stays_500(app, monkeypatch):
    """If the watch still exists, the error is a real problem and is not hidden."""
    client = app.test_client()
    wid = new_watch(client)

    def failing_commit():
        raise pg8000_foreign_key_error()

    monkeypatch.setattr(db.session, "commit", failing_commit)
    assert client.get(f"/watches/{wid}/aircraft").status_code == 500


def test_other_integrity_errors_stay_500(app, monkeypatch):
    """A real integrity error (NOT NULL column) with the watch present → 500."""
    client = app.test_client()
    wid = new_watch(client)
    monkeypatch.setattr(flightdata, "get_states",
                        lambda watch: [dict(STATE, icao24=None)])
    assert client.get(f"/watches/{wid}/aircraft").status_code == 500


def test_delete_locks_the_watch_row(app):
    """DELETE reads the watch with SELECT ... FOR UPDATE, then removes everything."""
    client = app.test_client()
    wid = new_watch(client)
    client.get(f"/watches/{wid}/aircraft")

    locked = []

    @event.listens_for(db.session, "do_orm_execute")
    def remember_locks(state):
        if state.is_select and state.statement._for_update_arg is not None:
            locked.append(state.statement)

    try:
        assert client.delete(f"/watches/{wid}").status_code == 204
    finally:
        event.remove(db.session, "do_orm_execute", remember_locks)
    assert locked, "DELETE did not lock the watch row"
    with app.app_context():
        assert db.session.get(Watch, wid) is None
        assert AircraftSnapshot.query.filter_by(watch_id=wid).count() == 0


def test_foreign_keys_are_on(app):
    """Guard for the tests above: the database really refuses orphan snapshots."""
    with app.app_context():
        db.session.add(AircraftSnapshot(watch_id=999, **STATE))
        with pytest.raises(IntegrityError):
            db.session.commit()


def test_postgres_app_starts_without_database():
    """On PostgreSQL, starting the app doesn't connect (issue #5, fix 2).
    Port 1 has no database; before the fix create_app() failed here."""
    app = create_app({"SQLALCHEMY_DATABASE_URI": "postgresql+pg8000://u:p@127.0.0.1:1/x"})
    assert app.test_client().get("/healthz").status_code == 200


def test_init_db_command_creates_tables(tmp_path):
    """`flask init-db` creates both tables in an empty database."""
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'init.db'}"})
    with app.app_context():
        db.drop_all()
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code == 0 and "tables ready" in result.output
    with app.app_context():
        names = set(db.inspect(db.engine).get_table_names())
    assert {"watches", "aircraft_snapshots"} <= names


def test_no_connection_held_during_flight_data_fetch(app, monkeypatch):
    """While /aircraft waits for the flight data source, it holds no database
    connection, so a slow source can't use up the small pool (issue #5)."""
    client = app.test_client()
    wid = new_watch(client)
    seen = []

    def slow_source(watch):
        """Read the watch like a real source does, then count pool connections
        in use. (Reading an expired watch would take a connection again.)"""
        kind, box = watch.kind, (watch.lamin, watch.airport)
        seen.append((kind, db.engine.pool.checkedout()))
        return [dict(STATE)]

    monkeypatch.setattr(flightdata, "get_states", slow_source)
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 200 and len(r.get_json()) == 1
    assert seen == [("airport", 0)]   # watch fields readable, no connection in use


def test_watch_deleted_right_after_commit_is_200(app, monkeypatch):
    """The watch is deleted just after our snapshots are saved: we still answer
    with what we fetched instead of a 500 (issue #5, rare ObjectDeletedError)."""
    client = app.test_client()
    wid = new_watch(client)
    real_commit = db.session.commit

    def commit_then_someone_deletes():
        real_commit()
        with db.engine.begin() as other:   # what DELETE /watches/<id> does
            other.execute(text("DELETE FROM aircraft_snapshots WHERE watch_id = :id"), {"id": wid})
            other.execute(text("DELETE FROM watches WHERE id = :id"), {"id": wid})

    monkeypatch.setattr(db.session, "commit", commit_then_someone_deletes)
    r = client.get(f"/watches/{wid}/aircraft")
    assert r.status_code == 200 and r.get_json()[0]["icao24"] == STATE["icao24"]
