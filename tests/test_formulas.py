"""Formulas in a template: calculated fields, conditions on rules and checks on moves (tests/quotes.yaml)."""
import threading
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg.rows import dict_row

from kernel import csv_io, schema, spec
from kernel.engine import Effects, Engine, MoveRefused

from .served import served
from .test_schema import db  # noqa: F401  (a fixture: a throwaway tenant database)

QUOTES = Path(__file__).parent / "quotes.yaml"
USERS = {"seller1": "seller", "boss1": "boss"}


def raw() -> dict:
    return yaml.safe_load(QUOTES.read_text())


def parse(r: dict) -> spec.Spec:
    return spec.parse(yaml.safe_dump(r))


def refused(r: dict) -> str:
    with pytest.raises(spec.SpecError) as e:
        parse(r)
    return "\n".join(e.value.problems)


# -- the spec check -----------------------------------------------------------

def test_fields_are_worked_out_after_what_they_use():
    order = spec.load(QUOTES).calculated
    chain = [("quote_line", "amount"), ("quote", "discount"), ("quote", "payable"), ("customer", "won"), ("customer", "size")]
    assert [c for c in order if c in chain] == chain


@pytest.mark.parametrize("entity, name, change, why", [
    ("quote", "discount", {"formula": "totl * 0.1"}, "field 'quote.discount': formula uses unknown name 'totl'"),
    ("quote", "discount", {"formula": "hours"}, "gives a number, not an amount"),
    ("quote", "discount", {"formula": "payable * 0.1"}, "formulas loop: "),
    ("quote", "discount", {"required": True}, "takes only type, of and formula"),
    ("quote", "due", {"formula": "now()"}, "would go out of date"),
    ("customer", "size", {"formula": '"huge"'}, "not among the field's choices"),
    ("quote", "customer", {"formula": "customer"}, "a ref field cannot have a formula"),
    ("customer", "won", {"formula": "answer_in[urgency]"}, "unknown name 'answer_in'"),
])
def test_bad_fields_are_refused(entity, name, change, why):
    r = raw()
    r["entities"][entity][name].update(change)
    assert why in refused(r)


def test_a_loop_through_a_parent_is_refused():
    r = raw()
    r["entities"]["quote"]["share"] = {"type": "money", "formula": "total"}
    r["rollups"]["quote"]["total"] = [{"from": "quote", "multiply": ["share"]}]
    r["entities"]["quote"]["part_of"] = {"type": "ref", "to": "quote"}
    assert "formulas loop: quote.share -> quote.share" in refused(r)


def test_a_loop_between_a_rule_and_a_formula_is_refused():
    r = raw()
    r["entities"]["quote"]["pace"] = {"type": "choice", "of": ["normal", "rush"],
                                      "formula": '"normal" if is_empty(due) else "rush"'}
    r["settings"]["pace_in"] = {"type": "duration", "about": "x", "per": "quote.pace", "default": {"normal": "2d", "rush": "2h"}}
    r["rules"].append({"name": "round", "when": {"field": "pace", "changed": True},
                       "do": {"set": "due", "to": "now + pace_in(pace)"}})
    assert "rules loop: " in refused(r)


def test_bad_conditions_and_checks_are_refused():
    r = raw()
    r["rules"][1]["when"]["if"] = "payable"
    r["workflow"]["moves"][1]["check"] = {"formula": "total > 0", "says": "{nmber} is empty"}
    r["workflow"]["moves"][2]["needs"] = ["owed"]
    r["forms"]["new_quote"]["fields"].append("discount")
    why = refused(r)
    assert "tell the boss of big wins: if: formula gives an amount, not true or false" in why
    assert "unknown word '{nmber}'" in why and "'owed' has a formula, so nobody can fill it in" in why
    assert "screen 'new_quote': 'discount' has a formula" in why
    r = raw()
    r["workflow"]["moves"][0]["check"] = {"formula": "total > 0"}
    assert "check takes formula and says" in refused(r)


# -- the engine, on a throwaway database --------------------------------------

def add(c, entity, **values):
    cols = ", ".join(["created_by", "updated_by", *values])
    row = c.execute(f"INSERT INTO {entity} ({cols}) VALUES ('t', 't'{', %s' * len(values)}) RETURNING id",
                    tuple(values.values())).fetchone()
    return row["id"]


def get(c, entity, rid):
    return c.execute(f"SELECT * FROM {entity} WHERE id = %s", (rid,)).fetchone()


@pytest.fixture
def quotes(db):
    s = spec.load(QUOTES)
    schema.apply(db, s)
    return db, Engine(s)


def test_a_line_added_reaches_the_quote_and_the_customer(quotes):
    c, e = quotes
    customer = add(c, "customer", name="Acme")
    q = add(c, "quote", title="Desks", customer=customer)
    e.after_change(c, "quote", q, {"title"}, created=True)
    assert (get(c, "quote", q)["payable"], get(c, "customer", customer)["size"]) == (0, "small")
    line = add(c, "quote_line", quote=q, item="Desk", quantity=Decimal("2.5"), price=400_000)
    e.after_change(c, "quote_line", line, {"quantity"}, created=True)
    row = get(c, "quote", q)
    assert get(c, "quote_line", line)["amount"] == 1_000_000
    assert (row["discount"], row["payable"], row["owed"]) == (100_000, 900_000, 900_000)
    assert (row["version"], row["updated_by"]) == (1, "t")       # not an edit of the quote
    assert get(c, "customer", customer) | {"won": 900_000, "size": "large"} == get(c, "customer", customer)
    seen = c.execute("SELECT after FROM audit_log WHERE action = 'formula.applied' AND entity = 'customer' ORDER BY id").fetchall()
    assert seen[-1]["after"] == {"won": 900_000, "size": "large"}


def test_a_record_moved_away_is_taken_off_the_total_it_left(quotes):
    c, e = quotes
    a, b = add(c, "customer", name="A"), add(c, "customer", name="B")
    q = add(c, "quote", title="Desks", customer=a)
    line = add(c, "quote_line", quote=q, item="Desk", quantity=1, price=1000)
    e.after_change(c, "quote_line", line, {"quantity"}, created=True)
    before = get(c, "quote", q)
    c.execute("UPDATE quote SET customer = %s WHERE id = %s", (b, q))
    e.after_change(c, "quote", q, {"customer"}, before=before)
    assert (get(c, "customer", a)["won"], get(c, "customer", b)["won"]) == (0, 1000)


def test_two_lines_added_at_once_are_both_counted(quotes):
    c, e = quotes
    q = add(c, "quote", title="Desks")
    c.commit()
    first = add(c, "quote_line", quote=q, item="Desk", quantity=1, price=100)
    done = []

    def second():
        with psycopg.connect(host=c.info.host, port=c.info.port, user=c.info.user, password=c.info.password,
                             dbname=c.info.dbname, row_factory=dict_row) as other:
            line = add(other, "quote_line", quote=q, item="Chair", quantity=1, price=50)
            e.after_change(other, "quote_line", line, {"price"}, created=True)
        done.append(True)
    e.after_change(c, "quote_line", first, {"price"}, created=True)
    t = threading.Thread(target=second)
    t.start()
    t.join(0.7)
    assert t.is_alive()          # waiting for the first to finish
    c.commit()
    t.join(10)
    assert done and get(c, "quote", q)["payable"] == 150


def test_a_new_or_changed_formula_is_worked_out_on_records_already_there(db):
    r = raw()
    for entity in r["entities"].values():
        for f in entity.values():
            f.pop("formula", None)
    schema.apply(db, parse(r))
    customer = add(db, "customer", name="Acme")
    q = add(db, "quote", title="Desks", customer=customer)
    add(db, "quote_line", quote=q, item="Desk", quantity=1, price=2_000_000)
    s = spec.load(QUOTES)
    says = [x.says for x in schema.plan(db, s)]
    assert any("work out quote_line.amount" in x and "on every record" in x for x in says)
    assert get(db, "quote", q)["payable"] is None                # a plan changes nothing
    schema.apply(db, s)
    assert get(db, "quote", q)["payable"] == 1_800_000 and get(db, "customer", customer)["size"] == "large"
    assert db.execute("SELECT count(*) AS n FROM audit_log WHERE action = 'formula.applied'").fetchone()["n"] == 0
    assert not [x for x in schema.plan(db, s) if "work out" in x.says or "index" in x.says]

    r = raw()
    r["entities"]["quote"]["discount"]["formula"] = "0"
    schema.apply(db, parse(r))
    assert get(db, "customer", customer)["won"] == 2_000_000
    seen = db.execute("SELECT before, after FROM audit_log WHERE action = 'formula.applied' AND entity = 'customer'").fetchall()
    assert seen == [{"before": {"won": 1_800_000}, "after": {"won": 2_000_000}}]


def test_an_imported_file_is_worked_out_too(db):
    r = raw()
    r["entities"]["customer"]["margin"] = {"type": "money"}
    r["entities"]["customer"]["double"] = {"type": "money", "formula": "margin * 2"}
    s = parse(r)
    schema.apply(db, s)
    db.commit()
    report = csv_io.import_csv(s, db, "none", "customer", b"name,margin\nAcme,12.50\n", "t", "c.csv", False)
    assert report.new == 1 and not report.problems
    assert db.execute("SELECT double FROM customer").fetchone()["double"] == 2500


def test_a_cost_rule_with_a_condition(db):
    r = raw()
    r["entities"]["quote"]["big"] = {"type": "bool", "computed": True}
    r["entities"]["quote"]["note"] = {"type": "choice", "of": ["ok", "check"], "formula": '"check" if big else "ok"'}
    r["rollups"]["quote"]["cost"] = r["rollups"]["quote"]["total"]
    r["rules"].append({"name": "big", "when": {"cost": {"over": "discount_over"}, "if": 'urgency == "rush"'},
                       "do": {"flag": "big"}})
    s = parse(r)
    schema.apply(db, s)
    e = Engine(s)
    for urgency, flag, note in (("normal", None, "ok"), ("rush", True, "check")):
        q = add(db, "quote", title="Desks", urgency=urgency)
        line = add(db, "quote_line", quote=q, item="Desk", quantity=1, price=600_000)
        e.after_change(db, "quote_line", line, {"price"}, created=True)
        row = get(db, "quote", q)
        assert (row["big"] or None, row["note"]) == (flag, note)


def test_a_rules_move_respects_the_checks(quotes):
    c, e = quotes
    q = add(c, "quote", title="Desks")
    m = e.spec.moves["send"]
    assert e.check_move(m, get(c, "quote", q), "u", {}, c).why.startswith("Q-")
    e._subject_move(c, "quote", {**get(c, "quote", q), "subject_type": "quote", "subject_id": str(q)},
                    {"subject_move": "send"}, "auto", Effects(), 0)
    assert get(c, "quote", q)["status"] == "draft"
    skipped = c.execute("SELECT after FROM audit_log WHERE action = 'rule.skipped'").fetchone()["after"]
    assert "has nothing on it yet" in skipped["why"]


def test_a_value_out_of_range_refuses_the_change(quotes):
    c, e = quotes
    q = add(c, "quote", title="Desks")
    line = add(c, "quote_line", quote=q, item="Desk", quantity=Decimal(10) ** 9, price=10 ** 15)
    with pytest.raises(MoveRefused, match="amount of .*Desk.* cannot be worked out"):
        e.after_change(c, "quote_line", line, {"price"}, created=True)


# -- through the API ----------------------------------------------------------

@pytest.fixture(scope="module")
def call():
    with served("quotes-test", "Quotes test tenant", QUOTES, USERS, ["customer", "quote", "quote_line", "visit_time"]) as request:
        yield request


def made(r, status=201):
    assert r.status_code == status, r.text
    return r.json()


def test_a_quote_from_draft_to_settled(call):
    q = made(call("seller1", "POST", "/quote", {"title": "Desks", "urgency": "rush", "wanted_by": "2020-01-01"}))
    assert q["due"] is not None and q["payable"] == 0
    assert made(call("seller1", "POST", "/quote", {"title": "Chairs"}))["due"] is None

    def move(name, **fields):
        now = call("seller1", "GET", f"/quote/{q['id']}").json()
        return call("seller1", "POST", f"/quote/{q['id']}/moves/{name}", {"version": now["version"], **fields})

    now = call("seller1", "GET", f"/quote/{q['id']}").json()
    assert now["allowed_moves"] == [] and now["blocked_moves"] == {"send": f"{q['number']} has nothing on it yet"}
    r = move("send")
    assert r.status_code == 409 and r.json()["detail"] == f"{q['number']} has nothing on it yet"

    line = made(call("seller1", "POST", "/quote_line", {"quote": q["id"], "item": "Desk", "quantity": 2, "price": 400_000}))
    assert line["amount"] == 800_000
    assert move("send").json()["detail"] == "the wanted-by date has passed"
    now = call("seller1", "GET", f"/quote/{q['id']}").json()
    made(call("seller1", "PATCH", f"/quote/{q['id']}", {"version": now["version"], "wanted_by": None}), 200)
    made(move("send"), 200)
    won = made(move("win"), 200)
    # A check on what the move itself asks for cannot be known beforehand.
    assert won["allowed_moves"] == ["settle"] and won["blocked_moves"] == {}
    assert move("settle").json()["detail"]["missing"] == ["paid"]
    r = move("settle", paid=719_999)
    assert r.status_code == 422 and r.json()["detail"] == "the payment is less than what is owed"
    done = made(move("settle", paid=720_000), 200)
    assert done["status"] == "settled" and done["owed"] == 0
    told = [n["message"] for n in call("boss1", "GET", "/notifications").json()["items"]]
    assert told == [f"{q['number']} “Desks” is won"]


def test_small_wins_tell_nobody_and_nobody_sets_a_calculated_field(call):
    q = made(call("seller1", "POST", "/quote", {"title": "Lamp"}))
    made(call("seller1", "POST", "/quote_line", {"quote": q["id"], "item": "Lamp", "quantity": 1, "price": 1000}))
    for name in ("send", "win"):
        now = call("seller1", "GET", f"/quote/{q['id']}").json()
        made(call("seller1", "POST", f"/quote/{q['id']}/moves/{name}", {"version": now["version"]}), 200)
    assert not [n for n in call("boss1", "GET", "/notifications").json()["items"] if n["entity_id"] == q["id"]]
    assert call("seller1", "POST", "/quote", {"title": "X", "discount": 5}).status_code == 422
    r = call("seller1", "POST", "/quote_line", {"quote": q["id"], "item": "X", "quantity": 1e12, "price": 10 ** 12})
    assert r.status_code == 422 and "out of range" in r.json()["detail"]
    fields = call("seller1", "GET", "/_spec").json()["entities"]["quote"]["fields"]
    assert fields["discount"]["formula"] and fields["discount"]["computed"] and not fields["title"]["formula"]
