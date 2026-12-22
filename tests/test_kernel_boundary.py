"""The kernel must not name a template's records, fields or settings (phase 3).

ALLOWED is what was left when the boundary was first measured. Each phase 3 step
removes entries; the test fails if a count goes up, and also if one goes down without
ALLOWED being lowered to match, so the list only ever shrinks. Phase 3 is done when
ALLOWED is empty. See docs/phase3-kernel-plan.md.
"""
from .kernel_boundary import mentions

ALLOWED = {
    "app/api.py": {
        "technician": 5
    },
    "app/config.py": {
        "technician": 1
    },
    "app/engine.py": {
        "cost_limit": 1,
        "due_by": 12,
        "escalate_manager_after_minutes": 1,
        "part_used": 2,
        "quantity": 1,
        "remind_before_minutes": 1,
        "sla_minutes": 1,
        "technician": 7,
        "time_entry": 2,
        "unit_cost": 1,
        "work_order": 1
    },
    "app/permissions.py": {
        "technician": 4
    },
    "app/screens_api.py": {
        "attachment": 3,
        "due_by": 3,
        "part_used": 1,
        "priority": 1,
        "quantity": 1,
        "site": 8,
        "time_entry": 1,
        "unit_cost": 1,
        "work_order": 6
    },
    "app/spec.py": {
        "priority": 1
    },
    "app/tenant_settings.py": {
        "approval_escalate_after_minutes": 3,
        "approval_level1_limit": 1,
        "approval_remind_after_minutes": 3,
        "cost_limit": 4,
        "escalate_manager_after_minutes": 1,
        "priority": 1,
        "remind_before_minutes": 1,
        "sla_minutes": 2
    },
    "scripts/tenant_settings.py": {
        "approval_request": 1,
        "cost_limit": 2,
        "priority": 1,
        "technician": 1
    },
    "web/app.js": {
        "attachment": 3,
        "due_by": 5,
        "serial": 1,
        "technician": 4,
        "work_order": 2
    }
}


def test_kernel_does_not_name_templates_beyond_the_allowed_list():
    found = mentions()
    worse = {f"{path}: {name}": n for path, names in found.items() for name, n in names.items()
              if n > ALLOWED.get(path, {}).get(name, 0)}
    assert not worse, f"kernel code names a template more than allowed: {worse}"


def test_the_allowed_list_is_kept_tight():
    found = mentions()
    better = {f"{path}: {name}": (n, found.get(path, {}).get(name, 0))
               for path, names in ALLOWED.items() for name, n in names.items()
               if found.get(path, {}).get(name, 0) < n}
    assert not better, f"fewer mentions than allowed, lower ALLOWED to match (allowed, found): {better}"


def test_the_counter_sees_template_names():
    from .kernel_boundary import template_names
    names = template_names()
    assert {"work_order", "approval_request", "due_by", "cost_limit"} <= names
    assert not {"name", "user", "working_hours"} & names
