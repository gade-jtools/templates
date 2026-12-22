"""Scheduler: every minute, fire due timers in every tenant and send waiting emails.

    python -m scripts.run_scheduler          # runs until stopped
    python -m scripts.run_scheduler --once   # one pass, for cron or testing

Emails go through Postmark when POSTMARK_SERVER_TOKEN and MAIL_FROM are set;
otherwise they stay in each tenant's email_outbox. Recipients are looked up in
Keycloak at send time: a user by id, or everyone holding a role.
"""
import argparse
import os
import sys
import time

import httpx
import psycopg
from psycopg.rows import dict_row

from kernel import spec as spec_mod
from kernel.config import settings
from kernel.engine import Engine
from kernel.main import SPEC
from kernel.tenancy import Tenant, platform_conn
from kernel.keycloak import keycloak_lookup

POSTMARK_URL = "https://api.postmarkapp.com/email"
# Where people open the screens; the first of APP_ORIGINS, as the sign-in setup uses.
APP_URL = (os.getenv("APP_ORIGINS", "http://localhost:8010").split(",")[0]).strip().rstrip("/")


def link_for(t: Tenant, entity: str | None, entity_id, role: str | None) -> str | None:
    """The screen where someone with `role` opens this record: a list screen of theirs for its entity.
    Opening it needs the usual sign-in; nothing is decided by following the link."""
    if not (entity and entity_id and role):
        return None
    form = next((n for n, f in SPEC.forms.items()
                 if f.get("kind") == "list" and f.get("entity") == entity and f.get("role") == role), None)
    return f"{APP_URL}/?tenant={t.slug}#/{form}/{entity_id}" if form else None
MAX_ATTEMPTS = 5


def tenants() -> list[Tenant]:
    with platform_conn() as conn:
        return [Tenant(**r) for r in conn.execute(
            "SELECT slug, name, db_name, realm, storage_prefix FROM tenants ORDER BY slug")]


def recipients(t: Tenant, user: str | None, role: str | None, stand_ins: list[str] = ()) -> list[str]:
    """Emails for one user, or everyone with a role plus anyone standing in for it today."""
    with keycloak_lookup() as kc:
        def email(uid: str) -> list[str]:
            r = kc.get(f"/{t.realm}/users/{uid}")
            return [r.json()["email"]] if r.status_code == 200 and r.json().get("email") else []
        if user:
            return email(user)
        r = kc.get(f"/{t.realm}/roles/{role}/users")
        out = [u["email"] for u in r.json() if u.get("email")] if r.status_code == 200 else []
        for uid in stand_ins:
            out += [e for e in email(uid) if e not in out]
        return out


def standing_in_today(conn, role: str | None) -> list[str]:
    s = SPEC.stand_ins
    if s is None or role != s.role:
        return []
    from psycopg import sql
    from kernel.standins import TODAY
    q = sql.SQL("SELECT DISTINCT {by}::text AS u FROM {tbl} WHERE {start} <= {today} AND {until} >= {today}").format(
        by=sql.Identifier(s.by), tbl=sql.Identifier(s.entity), start=sql.Identifier(s.start),
        until=sql.Identifier(s.until), today=TODAY)
    return [r["u"] for r in conn.execute(q)]


def send_outbox(conn, t: Tenant, token: str, sender: str) -> int:
    sent = 0
    rows = conn.execute(
        "SELECT o.id, n.to_user, n.to_role, n.link_role, n.message, n.entity, n.entity_id "
        "FROM email_outbox o JOIN notifications n "
        "ON n.id = o.notification_id WHERE o.sent_at IS NULL AND o.attempts < %s "
        "ORDER BY o.id FOR UPDATE OF o SKIP LOCKED LIMIT 50", (MAX_ATTEMPTS,)).fetchall()
    for r in rows:
        try:
            to = recipients(t, r["to_user"], r["to_role"], standing_in_today(conn, r["to_role"]))
            link = link_for(t, r["entity"], r["entity_id"], r["to_role"] or r["link_role"])
            body = r["message"] + (f"\n\nOpen it (you will be asked to sign in): {link}" if link else "")
            if to:
                resp = httpx.post(POSTMARK_URL, timeout=10, headers={
                    "X-Postmark-Server-Token": token, "Accept": "application/json"},
                    json={"From": sender, "To": ", ".join(to), "Subject": r["message"][:120],
                          "TextBody": body, "MessageStream": "outbound"})
                resp.raise_for_status()
            conn.execute("UPDATE email_outbox SET sent_at = now(), attempts = attempts + 1 WHERE id = %s", (r["id"],))
            sent += 1
        except Exception as e:  # keep it for the next pass, up to MAX_ATTEMPTS
            conn.execute("UPDATE email_outbox SET attempts = attempts + 1, last_error = %s WHERE id = %s",
                         (str(e)[:500], r["id"]))
    return sent


def one_pass(engine: Engine) -> None:
    token, sender = os.getenv("POSTMARK_SERVER_TOKEN"), os.getenv("MAIL_FROM")
    for t in tenants():
        try:
            with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
                if conn.execute("SELECT to_regclass('timers') IS NULL AS missing").fetchone()["missing"]:
                    continue
                fired = engine.run_due_timers(conn)
                conn.commit()
                sent = send_outbox(conn, t, token, sender) if token and sender else 0
            if fired or sent:
                print(f"{t.slug}: fired {len(fired)} timers, sent {sent} emails", flush=True)
        except Exception as e:
            print(f"{t.slug}: pass failed: {e}", file=sys.stderr, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    engine = Engine(SPEC)
    while True:
        one_pass(engine)
        if args.once:
            return 0
        time.sleep(60)


if __name__ == "__main__":
    sys.exit(main())
