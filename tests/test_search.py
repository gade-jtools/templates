"""Search: what matches, and that it never shows more than the caller may read."""
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from kernel import search
from kernel.main import app

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)
from .test_engine import scheduled_job

client = TestClient(app)


def find(as_, user, q):
    """{entity: [items]} for a search."""
    r = client.get("/api/_search", headers=as_(user), params={"q": q})
    assert r.status_code == 200, r.text
    return {g["entity"]: g["items"] for g in r.json()["groups"]}


def ids(found, entity):
    return [i["id"] for i in found.get(entity, [])]


@pytest.fixture
def tag():
    return f"tag{uuid.uuid4().hex[:8]}"


def test_finds_by_number_text_and_every_word(as_, world, tag):
    a = new_job(as_, world, title=f"Printer {tag} jams")
    b = new_job(as_, world, title=f"Screen {tag}")
    assert ids(find(as_, "dispatcher1", a["number"].lower()), "work_order")[0] == a["id"]     # exact number first
    assert set(ids(find(as_, "dispatcher1", tag.upper()), "work_order")) == {a["id"], b["id"]}
    assert ids(find(as_, "dispatcher1", f"jams {tag}"), "work_order") == [a["id"]]
    hit = find(as_, "dispatcher1", f"jams {tag}")["work_order"][0]
    assert hit["label"] == f"{a['number']} \u00b7 Printer {tag} jams" and hit["status"] == "requested" and hit["why"] == []
    assert hit["opens"] == {"entity": "work_order", "id": a["id"], "screen": "schedule_board"}
    assert find(as_, "manager1", f"jams {tag}")["work_order"][0]["opens"]["screen"] is None


def test_finds_a_job_by_its_site_asset_and_people(as_, world, tag):
    job = scheduled_job(as_, world)
    client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                 json={"description": f"Note {tag}", "version": job["version"]}).raise_for_status()
    site = world["site"]["name"].split()[1]
    for word, field in ((site, "site"), (world["asset"]["serial"], "asset"), ("technician1", "technician"),
                        ("requester1", "requester")):
        hits = find(as_, "manager1", f"{tag} {word}")["work_order"]
        assert [h["id"] for h in hits] == [job["id"]], word
        assert {w["field"] for w in hits[0]["why"]} == {"description", field}, word
    assert "work_order" not in find(as_, "manager1", f"{tag} technician2")


def test_finds_spending_by_amount_and_requester(as_, world, tag):
    r = client.post("/api/approval_request", headers=as_("requester1"), json={"title": f"Desk {tag}", "amount": 123450})
    for q in ("1234.50", "1,234.50", "requester1"):
        assert ids(find(as_, "approver1", f"{tag} {q}"), "approval_request") == [r.json()["id"]], q
    assert "approval_request" not in find(as_, "approver1", f"{tag} 1234")


def test_nobody_finds_what_they_may_not_read(as_, world, tag):
    job = new_job(as_, world, user="requester1", title=f"Private {tag}")
    assert ids(find(as_, "requester1", tag), "work_order") == [job["id"]]
    for other in ("requester2", "technician1"):
        assert find(as_, other, tag) == {}, other
        assert find(as_, other, job["number"]) == {}, other


def test_a_linked_record_matches_only_for_those_who_may_read_it(as_, world, tag):
    """Requesters may not read technician records, so a technician's name must not find their job:
    the match would say who is on it."""
    job = scheduled_job(as_, world)
    word = f"{job['number']} technician1"
    assert ids(find(as_, "manager1", word), "work_order") == [job["id"]]
    assert find(as_, "requester1", word) == {}
    assert ids(find(as_, "requester1", job["number"]), "work_order") == [job["id"]]


def test_a_part_is_found_under_its_job(as_, world, tag):
    job = scheduled_job(as_, world)
    client.post("/api/part_used", headers=as_("technician1"), json={
        "work_order": job["id"], "part": f"Cable {tag}", "quantity": 1, "unit_cost": 500}).raise_for_status()
    found = find(as_, "technician1", tag)
    assert set(found) == {"part_used"}
    hit = found["part_used"][0]
    assert hit["parent"].startswith(job["number"]) and hit["opens"] == {
        "entity": "work_order", "id": job["id"], "screen": "my_jobs"}
    assert find(as_, "technician2", tag) == {}


def test_wildcards_and_quotes_are_plain_text(as_, world, tag):
    a = new_job(as_, world, title=f"100% {tag}_x")
    new_job(as_, world, title=f"100 {tag}yx")
    assert ids(find(as_, "dispatcher1", f"100% {tag}_x"), "work_order") == [a["id"]]
    for odd in ("%%", "__", "\\\\", "'; --", '"*"', "**", "{}{}", "NaN", "1e999999", "Infinity"):
        assert find(as_, "dispatcher1", f"{odd} {tag}") == {}, odd


def test_long_lists_are_cut_and_say_so(as_, world, tag):
    for i in range(search.PER_KIND + 1):
        client.post("/api/site", headers=as_("manager1"), json={"name": f"{tag} {i}"}).raise_for_status()
    g = client.get("/api/_search", headers=as_("manager1"), params={"q": tag}).json()["groups"][0]
    assert g["more"] and len(g["items"]) == search.PER_KIND


def test_bad_searches_are_refused(as_):
    for q in ("", " ", "a", "a b", "1 2 3 4 5 6 77", "x" * 201):
        assert client.get("/api/_search", headers=as_("manager1"), params={"q": q}).status_code == 422, q
    assert client.get("/api/_search", params={"q": "laptop"}).status_code == 401


def test_without_keycloak_records_are_still_found(as_, world, tag, monkeypatch):
    job = new_job(as_, world, title=f"Mouse {tag}")

    def down(*a):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(search, "find_people", down)
    r = client.get("/api/_search", headers=as_("dispatcher1"), params={"q": tag}).json()
    assert r["people_searched"] is False and r["groups"][0]["items"][0]["id"] == job["id"]
