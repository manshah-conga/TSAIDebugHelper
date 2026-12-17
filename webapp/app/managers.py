"""
Managers: an admin-maintained list people can be mapped to, so the
executive summary can be read one team at a time.

    data/auth/managers.json   {"managers": {id: {...}}}

A manager is a named entry, not an account. Most people who want a team view
are not users of this app, and making a login a prerequisite for having a
team would push admins into creating accounts nobody uses. Optionally an
entry can be *linked* to an existing account (`username`); a linked manager
who is not an admin can then open the executive summary for their own team
-- and only their own team. Linking is an admin action like everything else
here: no one can make themselves somebody's manager.

The mapping itself lives on the user record (`manager_id` in users.json),
set from the Admin tab. Account creation is unchanged -- a new account
simply has no manager until an admin assigns one.

Only admins create, rename, link or delete managers (enforced at the route).
Deleting a manager unassigns their team rather than refusing; the people
stay, they just show under "No manager" until reassigned.
"""
import datetime
import secrets

from . import storage

MAX_NAME = 80


def _now():
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _doc():
    return storage.read_json(storage.managers_path(), {}) or {}


def list_managers():
    """{id: manager}, each with no derived fields -- see `with_teams`."""
    return dict((_doc().get("managers") or {}))


def get(manager_id):
    return list_managers().get(manager_id) if manager_id else None


def _clean_name(name):
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("A manager needs a name.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Keep the name under {MAX_NAME} characters.")
    return name


def _clean_email(email):
    email = str(email or "").strip()
    if email and ("@" not in email or " " in email or len(email) > 200):
        raise ValueError("That does not look like an email address.")
    return email or None


def _clean_username(username, users):
    username = str(username or "").strip().lower()
    if not username:
        return None
    if username not in users:
        raise ValueError(f"No account named '{username}' to link.")
    return username


def _check_unique(managers, name, skip_id=None):
    for mid, m in managers.items():
        if mid != skip_id and (m.get("name") or "").lower() == name.lower():
            raise ValueError(f"There is already a manager called '{m['name']}'.")


def create(name, email=None, username=None, by=None):
    name = _clean_name(name)
    email = _clean_email(email)
    username = _clean_username(username, storage.load_users())
    mid = "mgr_" + secrets.token_hex(4)
    entry = {"id": mid, "name": name, "email": email, "username": username,
             "created_at": _now(), "created_by": by, "updated_at": _now(), "updated_by": by}

    def _add(doc):
        managers = doc.setdefault("managers", {})
        _check_unique(managers, name)
        managers[mid] = entry

    storage.mutate_json(storage.managers_path(), _add, {})
    return entry


def update(manager_id, *, name=None, email=None, username=None, by=None, fields=()):
    """Change the fields named in `fields` (so None can mean "clear")."""
    changes = {}
    if "name" in fields:
        changes["name"] = _clean_name(name)
    if "email" in fields:
        changes["email"] = _clean_email(email)
    if "username" in fields:
        changes["username"] = _clean_username(username, storage.load_users())
    out = {}

    def _apply(doc):
        managers = doc.setdefault("managers", {})
        if manager_id not in managers:
            return
        if "name" in changes:
            _check_unique(managers, changes["name"], skip_id=manager_id)
        managers[manager_id].update(changes, updated_at=_now(), updated_by=by)
        out.update(managers[manager_id])

    storage.mutate_json(storage.managers_path(), _apply, {})
    if not out:
        raise LookupError("no such manager")
    return out


def delete(manager_id):
    """Remove a manager and unassign everyone who reported to them."""
    gone = []

    def _drop(doc):
        if (doc.get("managers") or {}).pop(manager_id, None) is not None:
            gone.append(manager_id)

    storage.mutate_json(storage.managers_path(), _drop, {})
    if not gone:
        raise LookupError("no such manager")

    def _unassign(users):
        for u in users.values():
            if u.get("manager_id") == manager_id:
                u.pop("manager_id", None)

    storage.mutate_users(_unassign)


def forget_user(username):
    """Account deletion: an entry linked to that account loses the link
    (the manager and their team stay)."""
    def _unlink(doc):
        for m in (doc.get("managers") or {}).values():
            if m.get("username") == username:
                m["username"] = None
    storage.mutate_json(storage.managers_path(), _unlink, {})


def team(manager_id, users=None):
    """Usernames mapped to this manager."""
    users = storage.load_users() if users is None else users
    return sorted(u for u, d in users.items() if d.get("manager_id") == manager_id)


def with_teams(users=None):
    """Every manager with team size and members, sorted by name."""
    users = storage.load_users() if users is None else users
    out = []
    for m in list_managers().values():
        members = team(m["id"], users)
        out.append({**m, "team": members, "team_size": len(members)})
    return sorted(out, key=lambda m: (m.get("name") or "").lower())


def managed_by(username):
    """The managers linked to this account -- the teams they may view."""
    return [m for m in list_managers().values() if username and m.get("username") == username]
