"""Count where kernel code names a template's records, fields or settings.

Phase 3 removes these one step at a time (docs/phase3-kernel-plan.md). Comments and
docstrings don't count: they may mention a template to explain something.
"""
import ast
import io
import re
import tokenize
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KERNEL = sorted([*ROOT.glob("kernel/*.py"), *ROOT.glob("scripts/*.py"), ROOT / "web" / "app.js"])

# Everyday words a kernel may use whatever the templates say.
GENERIC = {"name", "user", "start", "end", "starts", "ends", "note", "file", "description", "amount",
           "location", "model", "address", "contact", "rate", "part", "reason", "details", "region",
           "kind", "number", "title", "requester", "approver", "site", "asset", "taken_at", "subject_id",
           "subject_label", "subject_type",
           "working_hours"}   # the kernel's own calendar setting


def template_names() -> set[str]:
    from kernel.main import SPEC
    fields = Counter(n for e in SPEC.entities.values() for n in e)
    settings = set(SPEC.settings)
    folders = {p.parent.name for p in ROOT.glob("templates/*/template.yaml")}
    return (set(SPEC.entities) | folders | {n for n, c in fields.items() if c == 1} | settings) - GENERIC | {"site", "asset"}


def _py_text(src: str) -> str:
    """Code and string literals, without comments or docstrings."""
    docs = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant) \
                    and isinstance(first.value.value, str):
                docs.add((first.lineno, first.col_offset))
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT or (tok.type == tokenize.STRING and tok.start in docs):
            continue
        if tok.type in (tokenize.NAME, tokenize.STRING) or tok.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
            out.append(tok.string)
    return "\n".join(out)


def _js_text(src: str) -> str:
    return re.sub(r"(?<![:\"'\\])//.*$", "", src, flags=re.M)


def mentions() -> dict[str, dict[str, int]]:
    names = template_names()
    pattern = re.compile(r"\b(" + "|".join(sorted(map(re.escape, names), key=len, reverse=True)) + r")\b")
    found: dict[str, dict[str, int]] = {}
    for path in KERNEL:
        src = path.read_text()
        text = _py_text(src) if path.suffix == ".py" else _js_text(src)
        text = re.sub(r"\battachment;", "", text)   # Content-Disposition: attachment; filename=...
        counts = Counter(pattern.findall(text))
        if counts:
            found[str(path.relative_to(ROOT))] = dict(sorted(counts.items()))
    return found


if __name__ == "__main__":
    import json
    print(json.dumps(mentions(), indent=2))
