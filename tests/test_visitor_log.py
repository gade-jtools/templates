"""The proof for phase 3: a third template, YAML alone, runs on the kernel as it is.

It runs as its own server, started with SPEC_PATHS, on its own tenant (visitor-test), so
the app under test elsewhere and its tenants never see it.
"""
import json
import os
import socket
import subprocess
import sys
import time

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from kernel import spec
from kernel.config import settings
from kernel.engine import Engine
from kernel.main import SPEC

from .conftest import CREDS, ROOT, _stack_up

FOLDER = ROOT / "templates/visitor_log"
TENANT, DB = "visitor-test", "tenant_visitor_test"
USERS = {"host1": "host", "host2": "host", "reception1": "reception"}
ENV = {**os.environ, "SPEC_PATHS": str(FOLDER / "template.yaml")}
VISIT = {"visitor": "Ada Lovelace", "company": "Analytical Engines", "expected_at": "2026-12-22T10:00:00+00:00"}


def db():
    return psycopg.connect(settings.dsn(DB), row_factory=dict_row)


@pytest.fixture(scope="module")
def call():
    """call(user, method, path, json) against the visitor log's own server."""
    if not _stack_up():
        pytest.skip("local stack not running (docker compose up -d)")

    def run(*args):
        subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=ENV, check=True, capture_output=True)
    run("scripts.create_tenant", TENANT, "Visitor log test tenant")
    run("scripts.apply_spec", TENANT)
    with db() as c:
        c.execute("TRUNCATE visit, timers, notifications, email_outbox CASCADE")
    have = json.loads(CREDS.read_text()).get(TENANT, {}) if CREDS.exists() else {}
    for username, role in USERS.items():
        if username not in have:
            run("scripts.dev_user", TENANT, username, role)
    passwords = json.loads(CREDS.read_text())[TENANT]

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "kernel.main:app", "--port", str(port)],
                              cwd=ROOT, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            pytest.fail("the visitor log's server did not start")
        tokens = {u: httpx.post(
            f"{settings.keycloak_url}/realms/t-{TENANT}/protocol/openid-connect/token",
            data={"grant_type": "password", "client_id": settings.client_id, "username": u,
                  "password": passwords[u]["password"]}).raise_for_status().json()["access_token"] for u in USERS}

        def request(user, method, path, body=None):
            return httpx.request(method, f"{base}/api{path}", json=body,
                                 headers={"Authorization": f"Bearer {tokens[user]}"})
        yield request
    finally:
        server.terminate()
        server.wait(timeout=10)


def expect(call, user="host1"):
    r = call(user, "POST", "/visit", VISIT)
    assert r.status_code == 201, r.text
    return r.json()


def move(call, user, visit, name, **fields):
    return call(user, "POST", f"/visit/{visit['id']}/moves/{name}", {"version": visit["version"], **fields})


def test_it_is_yaml_alone_and_not_loaded_by_default():
    assert [p.name for p in FOLDER.iterdir() if p.name != "__pycache__"] == ["template.yaml"]
    assert "visit" not in SPEC.entities


def test_the_app_takes_its_name_roles_and_screens(call):
    s = call("reception1", "GET", "/_spec").json()
    assert call("reception1", "GET", "/config").json()["name"] == "Visitor log"
    assert s["roles"] == ["reception"] and set(s["forms"]) == {"front_desk"}
    assert set(call("host1", "GET", "/_spec").json()["forms"]) == {"expect_visitor", "my_visitors"}


def test_a_visit_from_expected_to_signed_out(call):
    visit = expect(call)
    assert visit["status"] == "expected" and visit["host"] == call("host1", "GET", "/me").json()["user_id"]
    assert move(call, "host1", visit, "sign_in", badge="7").status_code == 403
    r = move(call, "reception1", visit, "sign_in")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["badge"]

    visit = move(call, "reception1", visit, "sign_in", badge="7").raise_for_status().json()
    assert visit["status"] == "signed_in" and visit["allowed_moves"] == ["sign_out"]
    visit = move(call, "reception1", visit, "sign_out").raise_for_status().json()
    assert visit["status"] == "signed_out" and visit["allowed_moves"] == []
    history = call("host1", "GET", f"/visit/{visit['id']}/history").json()["items"]
    assert [h["after"]["move"] for h in history if h["action"] == "visit.moved"] == ["sign_in", "sign_out"]


def test_hosts_see_only_their_own_visitors(call):
    visit = expect(call)
    assert call("host1", "GET", f"/visit/{visit['id']}").status_code == 200
    assert call("host2", "GET", f"/visit/{visit['id']}").status_code == 404


def test_reception_is_told_of_visitors_and_of_long_visits(call):
    visit = expect(call)
    visit = move(call, "reception1", visit, "sign_in", badge="8").raise_for_status().json()
    with db() as c:
        c.execute("UPDATE timers SET due_at = now() - interval '1 minute' WHERE entity_id = %s", (visit["id"],))
        Engine(spec.load(FOLDER / "template.yaml")).run_due_timers(c)
    told = [n["message"] for n in call("reception1", "GET", "/notifications").json()["items"]
            if n["entity_id"] == visit["id"]]
    assert told == [f"{visit['number']} \u201cAda Lovelace\u201d is still signed in",
                    f"{visit['number']} \u201cAda Lovelace\u201d is expected"]
