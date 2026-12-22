"""Spec checks: the real specs pass together; each kind of broken spec is refused."""
from pathlib import Path

import pytest
import yaml

from tests.specs import APPROVALS_PATH, WORK_ORDERS_PATH, both  # noqa: F401
from kernel import spec

ROOT = Path(__file__).resolve().parent.parent
WORK_ORDERS = ROOT / "examples/work_orders/template.yaml"


def base() -> dict:
    return yaml.safe_load(WORK_ORDERS.read_text())


def refused(raw: dict) -> list[str]:
    with pytest.raises(spec.SpecError) as e:
        both(yaml.safe_dump(raw))
    return e.value.problems


def test_work_orders_spec_passes():
    s = spec.load_all([WORK_ORDERS_PATH, APPROVALS_PATH])
    assert s.template == "work_orders+approvals"
    assert set(s.entities) == {"site", "asset", "technician", "work_order", "part_used", "time_entry", "attachment",
                               "approval_request", "stand_in"}
    assert s.workflows["work_order"].initial == "requested"
    assert len(s.workflows["work_order"].moves) == 8
    assert s.workflows["approval_request"].initial == "submitted"
    assert len(s.workflows["approval_request"].moves) == 7


def test_unknown_field_type():
    raw = base()
    raw["entities"]["site"]["name"]["type"] = "string"
    assert any("unknown type 'string'" in p for p in refused(raw))


def test_ref_to_missing_entity():
    raw = base()
    raw["entities"]["asset"]["site"]["to"] = "building"
    assert any("unknown entity 'building'" in p for p in refused(raw))


def test_reserved_field_name():
    raw = base()
    raw["entities"]["site"]["status"] = {"type": "text"}
    assert any("reserves" in p for p in refused(raw))


def test_choice_default_not_a_choice():
    raw = base()
    raw["entities"]["work_order"]["priority"]["default"] = "low"
    assert any("default 'low'" in p for p in refused(raw))


def test_move_to_unknown_state():
    raw = base()
    raw["workflow"]["moves"][0]["to"] = "accepted"
    assert any("unknown state 'accepted'" in p for p in refused(raw))


def test_unreachable_state():
    raw = base()
    raw["workflow"]["moves"] = [m for m in raw["workflow"]["moves"] if m["name"] != "close"]
    raw["roles"]["manager"]["move"] = []
    assert any("'closed' cannot be reached" in p for p in refused(raw))


def test_move_by_unknown_role():
    raw = base()
    raw["workflow"]["moves"][0]["who"] = "supervisor"
    assert any("unknown role 'supervisor'" in p for p in refused(raw))


def test_move_needs_unknown_thing():
    raw = base()
    raw["workflow"]["moves"][6]["needs"] = ["photos_taken"]
    assert any("needs 'photos_taken'" in p for p in refused(raw))


def test_role_names_unknown_move():
    raw = base()
    raw["roles"]["technician"]["move"].append("cancel")
    assert any("unknown 'cancel'" in p for p in refused(raw))


def test_mine_scope_needs_a_sign_in_or_person_field():
    for scope, says in [("mine.reviewer", "no workflow record has a field 'reviewer'"),
                        ("mine.site", "no workflow record has a field 'site'")]:   # site is no person record
        raw = base()
        raw["roles"]["technician"]["read"].append(scope)
        assert any(says in p for p in refused(raw)), scope


def test_person_records_are_records_with_a_unique_sign_in():
    s = both(WORK_ORDERS.read_text())
    assert spec.person_user_field(s, "technician") == "user"
    assert spec.person_user_field(s, "site") is None
    assert spec.mine_target(s, "work_order", "technician") == "technician"
    assert spec.mine_target(s, "work_order", "requester") == "user"
    assert spec.mine_target(s, "work_order", "site") is None


def test_rule_on_unknown_field():
    raw = base()
    raw["rules"][0]["when"]["field"] = "urgency"
    assert any("unknown field 'urgency'" in p for p in refused(raw))


def test_rules_that_loop():
    raw = base()
    raw["rules"].append({"name": "back", "when": {"entity": "work_order", "field": "due_by", "changed": True},
                         "do": {"set": "priority", "to": "high"}})
    assert any("rules loop" in p for p in refused(raw))


def test_rule_that_triggers_itself():
    raw = base()
    raw["rules"].append({"name": "self", "when": {"entity": "work_order", "field": "title", "changed": True},
                         "do": {"set": "title", "to": "x"}})
    assert any("rules loop" in p for p in refused(raw))


def test_bad_yaml():
    with pytest.raises(spec.SpecError):
        both("entities: [unclosed")


def test_rule_with_an_expression_the_engine_does_not_know():
    raw = base()
    raw["rules"][0]["do"]["to"] = "tomorrow"
    assert any("expression the engine knows" in p for p in refused(raw))


def test_screen_filter_status_must_exist():
    raw = base()
    raw["forms"]["my_jobs"]["filter"] = {"status": "scheduled,lost"}
    assert any("unknown status 'lost'" in p for p in refused(raw))


def test_rollups_are_checked():
    cases = [
        (lambda r: r["rollups"]["work_order"]["cost"][0].update(multiply=["part"]), "not a number or money field"),
        (lambda r: r["rollups"]["work_order"]["cost"][1].update(hours_between=["start"]), "two datetime fields"),
        (lambda r: r["rollups"]["work_order"]["cost"][0].update({"from": "site"}), "no single field pointing"),
        (lambda r: r["rollups"]["work_order"].pop("cost"), "needs a 'cost' rollup"),
    ]
    for change, says in cases:
        raw = base()
        change(raw)
        assert any(says in p for p in refused(raw)), says


def test_clocks_are_checked():
    timer = {"name": "nudge", "role": "manager", "says": "is late"}
    cases = [
        (lambda c: c.update(field="title"), "'title' is not a datetime field"),
        (lambda c: c.update(entity="site"), "'site' has no workflow"),
        (lambda c: c["paused"].append("lost"), "unknown state 'lost'"),
        (lambda c: c["paused"].append("closed"), "both paused and stopped"),
        (lambda c: c.update(sound="ding"), "takes entity and field"),
        (lambda c: c["timers"].append({"name": "nudge"}), "takes name, role and says"),
        (lambda c: c["timers"].append({**timer, "name": "escalate_manager"}), "used twice"),
        (lambda c: c["timers"].append({**timer, "role": "boss"}), "unknown role 'boss'"),
        (lambda c: c["timers"].append({**timer, "after": "cost_limit"}), "not a declared duration setting"),
        (lambda c: c["timers"].append({**timer, "before": "remind_before_minutes",
                                       "after": "remind_before_minutes"}), "not both"),
        (lambda c: c["timers"].append({**timer, "person": "site"}), "neither a sign-in nor a person record"),
    ]
    for change, says in cases:
        raw = base()
        change(raw["clock"])
        assert any(says in p for p in refused(raw)), says


def test_a_time_rule_needs_a_setting_for_that_field():
    for to in ("now + cost_limit(priority)", "now + sla_minutes(title)", "now + nothing(priority)"):
        raw = base()
        raw["rules"][0]["do"]["to"] = to
        assert any("is not a duration setting per work_order." in p for p in refused(raw)), to


def test_approval_request_options_are_checked():
    cases = [
        ({"kind": "gift"}, "'gift' is not a kind of approval_request"),
        ({"asked_by": "site"}, "neither a sign-in nor a person record"),
        ({"title": "Over by {excess}"}, "unknown word '{excess}'"),
        ({"colour": "red"}, "unknown keys: colour"),
    ]
    for change, says in cases:
        raw = base()
        raw["rules"][1]["do"]["request_approval"].update(change)
        assert any(says in p for p in refused(raw)), says


def test_filled_in_words_are_not_filled_again():
    assert spec.fill("{record}: {limit}", {"record": "Fix {limit} sign", "limit": "5.00"}) == "Fix {limit} sign: 5.00"


def test_wording_uses_only_words_the_engine_fills_in():
    cases = [
        (lambda r: r["workflow"]["moves"][6]["unless_open"].update(says="see {link}"), "unknown word '{link}'"),
        (lambda r: r["rules"][2]["do"].update(note="No: {why}"), "unknown word '{why}'"),
        (lambda r: r["clock"]["timers"][0].update(says="due {when}"), "unknown word '{when}'"),
        (lambda r: r["forms"]["signoff"]["texts"].update(footer="x"), "texts takes ask, none, record"),
    ]
    for change, says in cases:
        raw = base()
        change(raw)
        assert any(says in p for p in refused(raw)), says


def test_the_app_is_named_after_its_first_template():
    assert both(WORK_ORDERS.read_text()).title == "Work orders"


def test_records_are_called_by_title_or_name_or_first_required_text():
    s = both(WORK_ORDERS.read_text())
    assert [spec.name_field(s, e) for e in ("work_order", "site", "asset", "time_entry")] \
        == ["title", "name", "serial", None]


def test_the_admin_role_is_the_kernels_own():
    raw = base()
    raw["roles"]["admin"] = {"read": ["all"]}
    assert any("'admin' is the kernel's own" in p for p in refused(raw))
