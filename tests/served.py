"""A spec running as its own server on its own tenant, so the app under test elsewhere never sees it."""
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg import sql

from kernel.config import settings

from .conftest import CREDS, ROOT, _stack_up


@contextmanager
def served(slug: str, title: str, path: Path, users: dict[str, str], tables: list[str]):
    """Set the test tenant up, empty its `tables`, and give request(user, method, path, json)."""
    assert slug.endswith("-test"), "only test tenants are ever emptied"
    if not _stack_up():
        pytest.skip("local stack not running (docker compose up -d)")
    env = {**os.environ, "SPEC_PATHS": str(path)}

    def run(*args):
        subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=env, check=True, capture_output=True)
    run("scripts.create_tenant", slug, title)
    run("scripts.apply_spec", slug)
    with psycopg.connect(settings.dsn("tenant_" + slug.replace("-", "_"))) as c:
        c.execute(sql.SQL("TRUNCATE {} CASCADE").format(sql.SQL(", ").join(
            map(sql.Identifier, [*tables, "timers", "notifications", "email_outbox"]))))
    have = json.loads(CREDS.read_text()).get(slug, {}) if CREDS.exists() else {}
    for username, role in users.items():
        if username not in have:
            run("scripts.dev_user", slug, username, role)
    passwords = json.loads(CREDS.read_text())[slug]

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "kernel.main:app", "--port", str(port)],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            pytest.fail(f"the server for {slug} did not start")
        tokens = {u: httpx.post(
            f"{settings.keycloak_url}/realms/t-{slug}/protocol/openid-connect/token",
            data={"grant_type": "password", "client_id": settings.client_id, "username": u,
                  "password": passwords[u]["password"]}).raise_for_status().json()["access_token"] for u in users}

        def request(user, method, path, body=None):
            return httpx.request(method, f"{base}/api{path}", json=body,
                                 headers={"Authorization": f"Bearer {tokens[user]}"})
        yield request
    finally:
        server.terminate()
        server.wait(timeout=10)
