"""Locust load test for Flight Watch.

Run (web UI on http://localhost:8089):
    pip install -r loadtest/requirements.txt
    locust -f loadtest/locustfile.py --host http://EXTERNAL_IP

Headless example (100 users, 10 new per second, 5 minutes, CSV results):
    locust -f loadtest/locustfile.py --host http://EXTERNAL_IP \
        --headless -u 100 -r 10 -t 5m --csv results/run1

The flight data source has a daily limit (adsb.lol: 500 requests/day per IP
without a key), so all simulated users share a few watches created once at test
start. With the cache (FLIGHT_CACHE_SECONDS) each shared watch calls the source
at most once per cache window, no matter how many users there are - the load
lands on our pods and database, not on adsb.lol.
Write traffic (create/update/delete) uses short-lived watches that never
call /aircraft, except the delete race below.

Delete race (issue #5, fix 5): a new watch gets /aircraft and DELETE at the
same time. Both answers are correct: /aircraft 200 or 404 (watch deleted
during the fetch), DELETE 204. A 500 on either is the old bug. Each race is
one real flight data fetch, so the number of races per run is capped by
RACE_LIMIT (default 40) to stay inside adsb.lol's daily limit, and spread
out: at most one race every RACE_INTERVAL seconds (default 8, so 40 races
take ~5.5 min). Started all at once, they made adsb.lol answer 503 (issue #5
re-test, 2026-12-03).
"""
import os
import random
import time

import gevent
import requests
from locust import HttpUser, between, events, task

RACE_LIMIT = int(os.getenv("RACE_LIMIT", "40"))
RACE_INTERVAL = float(os.getenv("RACE_INTERVAL", "8"))
races_started = 0
next_race_at = 0.0          # time.monotonic() when the next race may start


def fail_503(resp):
    """Mark a 503 as failed, naming where it came from: our database
    ("database busy, try again") or the flight data source ("flight data
    unavailable: ..."). Both are 503 since issue #5, fix 1."""
    try:
        reason = resp.json().get("error", "")
    except ValueError:                       # not JSON, e.g. from the load balancer
        reason = ""
    if reason.startswith("database busy"):
        resp.failure("503 database busy")
    elif reason.startswith("flight data unavailable"):
        resp.failure("503 flight data source")
    else:
        resp.failure("503 other")

SHARED = [
    {"name": "load LTFM", "kind": "airport", "airport": "LTFM"},
    {"name": "load LTFJ", "kind": "airport", "airport": "LTFJ"},
    {"name": "load Marmara", "kind": "bbox",
     "bbox": {"lamin": 40.0, "lomin": 26.0, "lamax": 41.5, "lomax": 30.0}},
]
shared_ids = []


@events.test_start.add_listener
def create_shared_watches(environment, **_):
    global races_started, next_race_at
    races_started, next_race_at = 0, 0.0      # also for a second run in the web UI
    for body in SHARED:
        r = requests.post(f"{environment.host}/watches", json=body, timeout=10)
        r.raise_for_status()
        shared_ids.append(r.json()["id"])


@events.test_stop.add_listener
def delete_shared_watches(environment, **_):
    for wid in shared_ids:
        requests.delete(f"{environment.host}/watches/{wid}", timeout=10)
    shared_ids.clear()


class WatchUser(HttpUser):
    wait_time = between(0.5, 2)

    @task(5)
    def aircraft(self):
        if not shared_ids:
            return
        wid = random.choice(shared_ids)
        with self.client.get(f"/watches/{wid}/aircraft", name="/watches/{id}/aircraft",
                             catch_response=True) as r:
            if r.status_code == 503:
                fail_503(r)

    @task(3)
    def history(self):
        if shared_ids:
            wid = random.choice(shared_ids)
            self.client.get(f"/watches/{wid}/history?limit=50", name="/watches/{id}/history")

    @task(2)
    def list_watches(self):
        self.client.get("/watches")

    @task(1)
    def write_cycle(self):
        r = self.client.post("/watches", name="/watches [POST]",
                             json={"name": "tmp", "kind": "aircraft", "icao24": "4baa4e"})
        if r.status_code != 201:
            return
        wid = r.json()["id"]
        self.client.put(f"/watches/{wid}", name="/watches/{id} [PUT]",
                        json={"name": "tmp2", "kind": "aircraft", "icao24": "4bb1c2"})
        self.client.delete(f"/watches/{wid}", name="/watches/{id} [DELETE]")

    @task(1)
    def delete_race(self):
        """/aircraft and DELETE on the same watch at the same time (see top)."""
        global races_started, next_race_at
        now = time.monotonic()
        if races_started >= RACE_LIMIT or now < next_race_at:
            return
        races_started += 1
        next_race_at = now + RACE_INTERVAL
        r = self.client.post("/watches", name="/watches [POST race]",
                             json={"name": "race", "kind": "airport", "airport": "LTFM"})
        if r.status_code != 201:
            return
        wid = r.json()["id"]

        def aircraft():
            with self.client.get(f"/watches/{wid}/aircraft", name="race /aircraft",
                                 catch_response=True) as resp:
                if resp.status_code in (200, 404):
                    resp.success()           # 404: deleted during the fetch, correct
                elif resp.status_code == 503:
                    fail_503(resp)

        fetch = gevent.spawn(aircraft)
        gevent.sleep(random.uniform(0, 0.5))   # land in different parts of the fetch
        self.client.delete(f"/watches/{wid}", name="race DELETE")
        fetch.join()
