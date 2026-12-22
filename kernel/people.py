"""A tenant's people, kept in its Keycloak realm: who can sign in, and with which roles.

Uses the platform-manage account, which may manage users in tenant realms and nothing else.
Only the admin routes and scripts/add_admin.py come here.
"""
from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterable

import httpx

from .auth import ADMIN
from .keycloak import display_name

PAGE = 500


class PeopleError(ValueError):
    def __init__(self, detail: str, status: int = 422):
        super().__init__(detail)
        self.detail, self.status = detail, status


def _ok(r: httpx.Response) -> httpx.Response:
    """What Keycloak refuses about a person is the admin's to fix; anything else is a fault."""
    if r.status_code == 409:
        raise PeopleError("someone already has that username or email", 409)
    if r.status_code == 400:
        try:
            body = r.json()
            errors = body.get("errors") or [body]
            what = "; ".join(" ".join(filter(None, [e.get("field"), str(e.get("errorMessage") or "")])) for e in errors)
        except (ValueError, AttributeError):
            what = ""
        raise PeopleError(f"not accepted: {what or 'check the details'}")
    return r.raise_for_status()


class People:
    def __init__(self, kc: httpx.Client, realm: str, roles: Iterable[str]):
        self.kc, self.realm, self.roles = kc, realm, list(roles)      # roles: those an admin may give

    def _pages(self, path: str) -> Iterable[dict]:
        first = 0
        while True:
            page = _ok(self.kc.get(f"/{self.realm}{path}", params={
                "first": first, "max": PAGE, "briefRepresentation": "true"})).json()
            yield from page
            if len(page) < PAGE:
                return
            first += PAGE

    def _with_role(self, role: str) -> list[dict]:
        r = self.kc.get(f"/{self.realm}/roles/{role}")
        if r.status_code == 404:
            return []            # the tenant was set up before this role existed
        _ok(r)
        return list(self._pages(f"/roles/{role}/users"))

    @staticmethod
    def shown(u: dict, roles: Iterable[str]) -> dict:
        return {"id": u["id"], "username": u["username"], "name": display_name(u), "email": u.get("email") or "",
                "first_name": u.get("firstName") or "", "last_name": u.get("lastName") or "",
                "enabled": u.get("enabled", True), "roles": sorted(roles)}

    def all(self) -> list[dict]:
        held: dict[str, set[str]] = {}
        for role in self.roles:
            for u in self._with_role(role):
                held.setdefault(u["id"], set()).add(role)
        return sorted((self.shown(u, held.get(u["id"], ())) for u in self._pages("/users")
                       if not u["username"].startswith("service-account-")), key=lambda p: p["name"].lower())

    def _raw(self, uid: str) -> dict:
        try:
            uuid.UUID(uid)
        except ValueError:
            raise PeopleError("no such person", 404) from None
        r = self.kc.get(f"/{self.realm}/users/{uid}")
        if r.status_code == 404 or (r.status_code == 200 and r.json()["username"].startswith("service-account-")):
            raise PeopleError("no such person", 404)
        return _ok(r).json()

    def _roles_of(self, uid: str) -> set[str]:
        r = _ok(self.kc.get(f"/{self.realm}/users/{uid}/role-mappings/realm"))
        return {x["name"] for x in r.json()} & set(self.roles)

    def one(self, uid: str) -> dict:
        return self.shown(self._raw(uid), self._roles_of(uid))

    def find(self, username: str) -> dict | None:
        found = _ok(self.kc.get(f"/{self.realm}/users", params={"username": username, "exact": "true"})).json()
        return self.one(found[0]["id"]) if found else None

    def is_admin(self, uid: str) -> bool:
        """Whether this person can sign in as an admin right now, whatever their token still says."""
        try:
            p = self.one(uid)
        except PeopleError:
            return False
        return p["enabled"] and ADMIN in p["roles"]

    def _check_roles(self, roles: Iterable[str]) -> set[str]:
        unknown = sorted(set(roles) - set(self.roles))
        if unknown:
            raise PeopleError(f"no role '{', '.join(unknown)}'")
        return set(roles)

    def _set_roles(self, uid: str, wanted: set[str]) -> None:
        have = self._roles_of(uid)
        path = f"/{self.realm}/users/{uid}/role-mappings/realm"
        for names, method in ((wanted - have, "POST"), (have - wanted, "DELETE")):
            if names:
                body = []
                for n in sorted(names):
                    r = self.kc.get(f"/{self.realm}/roles/{n}")
                    if r.status_code == 404:
                        raise PeopleError(f"this tenant does not have the role '{n}' yet; run scripts.create_tenant again")
                    body.append(_ok(r).json())
                _ok(self.kc.request(method, path, json=body))

    def add(self, username: str, email: str, first_name: str, last_name: str, roles: Iterable[str],
            with_password: bool = True) -> tuple[dict, str | None]:
        """A new person, and the temporary password they must change when they first sign in."""
        roles = self._check_roles(roles)
        password = secrets.token_urlsafe(12) if with_password else None
        r = _ok(self.kc.post(f"/{self.realm}/users", json={
            "username": username, "email": email, "firstName": first_name, "lastName": last_name, "enabled": True,
            "credentials": [{"type": "password", "value": password, "temporary": True}] if password else []}))
        uid = r.headers["Location"].rsplit("/", 1)[-1]
        try:
            self._set_roles(uid, roles)
        except (PeopleError, httpx.HTTPError):
            self.kc.delete(f"/{self.realm}/users/{uid}")      # just made here; not left half set up
            raise
        return self.one(uid), password

    def _keeps_an_admin(self, uid: str) -> None:
        if not any(u["id"] != uid and u.get("enabled", True) for u in self._with_role(ADMIN)):
            raise PeopleError("this is the only admin: make someone else an admin first", 409)

    def change(self, uid: str, details: dict, enabled: bool | None = None, roles: Iterable[str] | None = None) -> dict:
        """Change someone's name or email, roles, or whether they can sign in."""
        raw, now = self._raw(uid), self._roles_of(uid)
        wanted = now if roles is None else self._check_roles(roles)
        can_sign_in = raw.get("enabled", True) if enabled is None else enabled
        if ADMIN in now and raw.get("enabled", True) and not (ADMIN in wanted and can_sign_in):
            self._keeps_an_admin(uid)
        keys = {"first_name": "firstName", "last_name": "lastName", "email": "email"}
        new = {**raw, **{keys[k]: v for k, v in details.items()}, "enabled": can_sign_in}
        if new.get("email") != raw.get("email"):
            new["emailVerified"] = False
        if new != raw:
            _ok(self.kc.put(f"/{self.realm}/users/{uid}", json=new))
        self._set_roles(uid, wanted)
        if not can_sign_in and raw.get("enabled", True):
            self.sign_out(uid)
        return self.one(uid)

    def new_password(self, uid: str) -> str:
        """Replace someone's password with a temporary one, and end their sessions."""
        self._raw(uid)
        password = secrets.token_urlsafe(12)
        _ok(self.kc.put(f"/{self.realm}/users/{uid}/reset-password",
                        json={"type": "password", "value": password, "temporary": True}))
        self.sign_out(uid)
        return password

    def sign_out(self, uid: str) -> None:
        """End every session. A page already open keeps working until its access token runs out (minutes)."""
        _ok(self.kc.post(f"/{self.realm}/users/{uid}/logout"))
