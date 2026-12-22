"""The kernel with no templates: it starts, serves its page and sets up a tenant's database."""
import json
import os
import subprocess
import sys

from kernel import schema, spec

from .conftest import ROOT
from .test_schema import db  # noqa: F401  (a fixture: a throwaway tenant database)

CHECK = """
import json
from fastapi.testclient import TestClient
from kernel.main import SPEC, app
c = TestClient(app)
print(json.dumps([c.get("/health").status_code, c.get("/api/config").json()["name"], c.get("/").status_code,
                  c.get("/api/_spec").status_code, len(SPEC.entities)]))
"""


def test_it_starts_with_no_templates():
    out = subprocess.run([sys.executable, "-W", "ignore", "-c", CHECK], cwd=ROOT, env={**os.environ, "SPEC_PATHS": ""},
                         check=True, capture_output=True, text=True).stdout
    assert json.loads(out) == [200, "Platform", 200, 401, 0]


def test_a_tenant_without_templates_can_be_set_up_and_given_one_later(db):
    assert schema.apply(db, spec.load_all([])) == []
    schema.apply(db, spec.load(ROOT / "examples/visitor_log/template.yaml"))
    assert db.execute("SELECT count(*) AS n FROM visit").fetchone()["n"] == 0
