"""The kernel must not name a template's records, fields or settings (phase 3).

ALLOWED held what was left while phase 3 removed it step by step, and has been empty since
step 8: the kernel names no template. Keep it empty. See docs/phase3-kernel-plan.md.
"""
from .kernel_boundary import mentions

ALLOWED: dict[str, dict[str, int]] = {}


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
    assert {"work_order", "work_orders", "approval_request", "due_by", "cost_limit"} <= names
    assert not {"name", "user", "working_hours"} & names
