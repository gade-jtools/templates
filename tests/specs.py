"""The app loads Work orders and Approvals together; tests that change one parse both."""
from pathlib import Path

from kernel import spec

ROOT = Path(__file__).resolve().parent.parent
WORK_ORDERS_PATH = ROOT / "templates/work_orders/template.yaml"
APPROVALS_PATH = ROOT / "templates/approvals/template.yaml"
APPROVALS = APPROVALS_PATH.read_text()


def both(work_orders_text: str) -> spec.Spec:
    """Work orders (possibly changed by a test) loaded with the real Approvals spec."""
    return spec.parse_many([work_orders_text, APPROVALS])
