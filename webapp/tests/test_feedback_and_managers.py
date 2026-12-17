"""
Answer feedback (app/feedback.py) and managers / team views (app/managers.py)
in the executive summary.

Checks: rating an answer (own chat only, valid levels, last choice wins,
stored on the message and in the index); "Resolved" as the default for
unrated answers, kept apart from chosen ratings; managers CRUD is admin-only;
mapping users to managers; the by-manager table; an admin's team view; a
linked non-admin manager can open their own team and nothing else; deleting
a manager unassigns the team; deleting a user drops their ratings.

Also writes tests/fixtures/usage_summary_team.json for tests/test_ui_activity.js.

Run:  python -m pytest tests/test_feedback_and_managers.py -q
"""
import datetime
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="ts-feedback-test-")
os.environ["TS_ADMIN_PASSWORD"] = "adminpassword123"
os.environ["TS_SKIP_ENV_FILE"] = "1"

from app import storage  # noqa: E402

storage.DATA_ROOT = _TMP
storage.ORGS_ROOT = os.path.join(_TMP, "orgs")
storage.REGISTRY_PATH = os.path.join(_TMP, "registry.json")
storage.LOGS_ROOT = os.path.join(_TMP, "normalized_logs")
storage.AUTH_ROOT = os.path.join(_TMP, "auth")
storage.USERS_PATH = os.path.join(storage.AUTH_ROOT, "users.json")
storage.TOKENS_PATH = os.path.join(storage.AUTH_ROOT, "tokens.json")

from app import chat_store  # noqa: E402
chat_store.CHATS_ROOT = os.path.join(_TMP, "chats")
chat_store.SHARES_PATH = os.path.join(chat_store.CHATS_ROOT, "_shares.json")

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app import auth, feedback, usage  # noqa: E402

FAILURES = []
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "usage_summary_team.json")
TODAY = datetime.datetime.utcnow().date()


def check(label, condition, extra=""):
    if not condition:
        FAILURES.append(f"{label} {extra}")
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}" + (f"  {extra}" if extra and not condition else ""))


def ts(days_ago):
    return f"{(TODAY - datetime.timedelta(days=days_ago)).isoformat()}T12:00:00Z"


def turn(days_ago, username, turn_id, ok=True, tokens=1000):
    rec = {"at": ts(days_ago), "username": username, "org_id": "00DORG1", "model": "gpt-test",
           "provider": "azure", "prompt_tokens": tokens - 100, "completion_tokens": 100,
           "total_tokens": tokens, "cost": 0.0, "cost_reported": False, "tool_calls": 0,
           "tool_rounds": 1, "duration_ms": 2000, "ok": ok, "turn_id": turn_id}
    storage.append_jsonl(usage._day_path(TODAY - datetime.timedelta(days=days_ago)), rec)


def chat_with_answers(username, turn_ids):
    meta = chat_store.create_chat(username, org_id="00DORG1")
    msgs = []
    for t in turn_ids:
        msgs += [{"role": "user", "content": "q", "at": ts(0)},
                 {"role": "assistant", "content": "a", "at": ts(0), "turn_id": t, "org_id": "00DORG1"}]
    chat_store.save_messages(username, meta["chat_id"], msgs)
    return meta["chat_id"]


def login(username, password):
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def main():
    auth.bootstrap_admin()
    storage.save_registry({"00DORG1": {"name": "Acme Prod", "account": "Acme", "owner": "alice",
                                       "visibility": "public", "first_onboarded_at": ts(20)}})
    for u in ("alice", "bob", "carol", "dave"):
        auth.create_user(u, f"{u}password123", "user", created_by="admin")
    admin = login("admin", "adminpassword123")
    alice = login("alice", "alicepassword123")
    carol = login("carol", "carolpassword123")
    dave = login("dave", "davepassword123")

    print("\n-- answer feedback --")
    a_chat = chat_with_answers("alice", ["t_a1", "t_a2", "t_a3"])
    d_chat = chat_with_answers("dave", ["t_d1"])
    # Usage ledger: alice 3 answered + 1 failed + 1 pre-feature (no turn id); dave 1.
    for t in ("t_a1", "t_a2", "t_a3"):
        turn(1, "alice", t)
    turn(1, "alice", None, ok=False)
    turn(2, "alice", None)
    turn(1, "dave", "t_d1")

    r = alice.post(f"/api/chats/{a_chat}/feedback", json={"turn_id": "t_a1", "rating": "resolved"})
    check("owner can rate an answer", r.status_code == 200 and r.json()["label"] == "Resolved the issue", r.text)
    r = alice.post(f"/api/chats/{a_chat}/feedback", json={"turn_id": "t_a1", "rating": "not_helpful"})
    check("changing a rating overwrites it", r.status_code == 200 and feedback.load_ratings()["t_a1"]["rating"] == "not_helpful")
    alice.post(f"/api/chats/{a_chat}/feedback", json={"turn_id": "t_a2", "rating": "guidance"})
    msg = [m for m in chat_store.load_messages("alice", a_chat) if m.get("turn_id") == "t_a1"][0]
    check("rating is stored on the message for reload", (msg.get("feedback") or {}).get("rating") == "not_helpful")
    check("bad level refused", alice.post(f"/api/chats/{a_chat}/feedback",
                                          json={"turn_id": "t_a3", "rating": "meh"}).status_code == 400)
    check("unknown answer is 404", alice.post(f"/api/chats/{a_chat}/feedback",
                                              json={"turn_id": "nope", "rating": "partial"}).status_code == 404)
    check("cannot rate somebody else's chat", dave.post(f"/api/chats/{a_chat}/feedback",
                                                        json={"turn_id": "t_a3", "rating": "partial"}).status_code == 404)
    check("no rating text is stored -- level, who, where only",
          set(feedback.load_ratings()["t_a1"]) == {"rating", "username", "chat_id", "org_id", "answered_at", "at"})

    print("\n-- managers: admin only --")
    check("a user cannot add a manager", alice.post("/api/admin/managers", json={"name": "X"}).status_code == 403)
    check("a user cannot map themselves", alice.patch("/api/admin/users/alice/manager",
                                                       json={"manager_id": "x"}).status_code == 403)
    r = admin.post("/api/admin/managers", json={"name": "Jane Smith", "email": "jsmith@conga.com", "username": "carol"})
    check("admin adds a manager", r.status_code == 200, r.text)
    jane = r.json()["id"]
    kim = admin.post("/api/admin/managers", json={"name": "Kim Lee"}).json()["id"]
    check("duplicate name refused", admin.post("/api/admin/managers", json={"name": "jane smith"}).status_code == 400)
    check("linking an unknown account refused",
          admin.post("/api/admin/managers", json={"name": "Z", "username": "ghost"}).status_code == 400)
    check("blank name refused", admin.post("/api/admin/managers", json={"name": "  "}).status_code == 400)
    check("mapping to an unknown manager refused",
          admin.patch("/api/admin/users/alice/manager", json={"manager_id": "mgr_nope"}).status_code == 400)
    for u in ("alice", "bob"):
        check(f"map {u} to Jane", admin.patch(f"/api/admin/users/{u}/manager", json={"manager_id": jane}).status_code == 200)
    admin.patch("/api/admin/users/dave/manager", json={"manager_id": kim})
    r = admin.patch(f"/api/admin/managers/{kim}", json={"email": "klee@conga.com"})
    check("edit changes only the sent field", r.status_code == 200 and r.json()["name"] == "Kim Lee"
          and r.json()["email"] == "klee@conga.com", r.text)
    users = admin.get("/api/admin/users").json()
    check("users list carries manager_id", users["alice"]["manager_id"] == jane and users["carol"]["manager_id"] is None)
    ms = {m["id"]: m for m in admin.get("/api/admin/managers").json()["managers"]}
    check("team sizes", ms[jane]["team_size"] == 2 and ms[kim]["team_size"] == 1, ms)

    print("\n-- executive summary: feedback + by manager --")
    a = admin.get("/api/usage/summary?days=7").json()
    fb = a["current"]["feedback"]
    # Eligible: t_a1 (not_helpful), t_a2 (guidance), t_a3 (default), t_d1 (default) = 4.
    check("only answered, rateable turns count", fb["rated"] == 4, fb)
    check("explicit vs default kept apart", fb["explicit"] == 2 and fb["default"] == 2, fb)
    lv = {l["key"]: l for l in fb["levels"]}
    check("unrated answers default to resolved", lv["resolved"]["count"] == 2 and lv["resolved"]["explicit"] == 0)
    check("levels counted", lv["not_helpful"]["count"] == 1 and lv["guidance"]["count"] == 1 and lv["partial"]["count"] == 0)
    check("distinct users per level", lv["not_helpful"]["users"] == 1 and lv["resolved"]["users"] == 0)
    check("buckets: guidance is partial help", fb["buckets"] == {"helpful": 2, "partial": 1, "not_helpful": 1}, fb["buckets"])
    check("helpful rate", fb["helpful_rate"] == 50.0 and fb["explicit_helpful_rate"] == 0.0)
    check("questions still count every turn", a["current"]["questions"] == 6)
    bm = {r["manager_id"]: r for r in a["by_manager"]}
    check("by-manager rows: Jane, Kim, No manager", set(bm) == {jane, kim, None}, list(bm))
    check("Jane's team: 2 people, 1 active, 5 questions", bm[jane]["team_size"] == 2 and bm[jane]["active"] == 1
          and bm[jane]["questions"] == 5, bm[jane])
    check("Jane's team feedback", bm[jane]["rated_answers"] == 3 and bm[jane]["feedback_buckets"]["not_helpful"] == 1)
    check("No manager = admin + carol", bm[None]["team_size"] == 2, bm[None])
    check("teams listed for the admin picker", {t["id"] for t in a["teams"]} == {jane, kim})
    check("people rows carry manager name + helpful rate",
          next(u for u in a["top_users"] if u["username"] == "alice")["manager"] == "Jane Smith")

    t = admin.get(f"/api/usage/summary?days=7&manager_id={jane}").json()
    check("admin team view is scoped", t["scope"] == "Jane Smith's team" and t["team"]["size"] == 2
          and t["current"]["questions"] == 5, t["scope"])
    check("team view lists inactive members too", {u["username"] for u in t["top_users"]} == {"alice", "bob"})
    check("team view: inventory users are the team", t["inventory"]["users_total"] == 2)
    check("team view: no by-manager table", t["by_manager"] is None)
    check("admin unknown team is 404", admin.get("/api/usage/summary?manager_id=mgr_nope").status_code == 404)

    print("\n-- linked manager (non-admin) --")
    c = carol.get("/api/usage/summary?days=7").json()
    check("linked manager is offered their team", [x["id"] for x in c["teams"]] == [jane] and c["scope"] == "carol")
    c = carol.get(f"/api/usage/summary?days=7&manager_id={jane}")
    check("linked manager opens their team", c.status_code == 200 and c.json()["team"]["id"] == jane
          and c.json()["current"]["questions"] == 5)
    check("... and sees the team's people", {u["username"] for u in c.json()["top_users"]} == {"alice", "bob"})
    check("linked manager cannot open another team",
          carol.get(f"/api/usage/summary?manager_id={kim}").status_code == 403)
    d = dave.get(f"/api/usage/summary?days=7&manager_id={kim}")
    check("an unlinked user cannot open any team", d.status_code == 403)
    check("an unlinked user is offered no teams", dave.get("/api/usage/summary").json()["teams"] == [])

    os.makedirs(os.path.dirname(FIXTURE), exist_ok=True)
    with open(FIXTURE, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"admin": a, "team": t, "manager": c.json()}, f, indent=1)

    print("\n-- removal --")
    check("remove manager", admin.delete(f"/api/admin/managers/{kim}").status_code == 200)
    check("their team is unassigned", auth.list_users()["dave"]["manager_id"] is None)
    admin.delete("/api/admin/users/carol")
    ms = {m["id"]: m for m in admin.get("/api/admin/managers").json()["managers"]}
    check("deleting a linked account unlinks, keeps the manager", jane in ms and ms[jane]["username"] is None)
    admin.delete("/api/admin/users/dave")
    check("deleting a user drops their ratings index entries",
          not any(e["username"] == "dave" for e in feedback.load_ratings().values()))


def test_feedback_and_managers():
    main()
    assert not FAILURES, FAILURES


if __name__ == "__main__":
    main()
    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nAll feedback/manager checks passed.")
    sys.exit(1 if FAILURES else 0)
