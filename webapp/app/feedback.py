"""
Answer feedback: how helpful was each in-app AI answer?

Every answer the chat produces carries a `turn_id`. Under it, the UI shows a
four-level control:

    not_helpful  Not helpful
    guidance     Provided guidance or direction
    partial      Partially resolved the issue
    resolved     Resolved the issue            <- pre-selected default

"Resolved the issue" is the default, as asked: an answer nobody rates counts
as resolved. That makes the headline easy to read and also easy to inflate,
so every figure here keeps the two apart -- `explicit` (someone picked it)
versus `default` (nobody changed it) -- and the executive summary shows both.
A team whose 90% "resolved" is 85 points of default has not told you much.

Storage
-------
Two writes per rating, both under a lock:

  * the assistant message in the owner's own `messages.json` gets
    `feedback: {rating, at}`, so reopening the conversation shows the choice;
  * `data/feedback/ratings.json` (turn_id -> rating, username, chat_id,
    org_id) is the index the executive summary reads. Reading every user's
    transcripts to build one report would be both slow and a much wider read
    than a usage report needs.

The index holds no question or answer text -- a level, who, which chat, which
org. Changing a rating overwrites it (last choice wins); the summary is about
what people concluded, not how often they changed their mind. Deleting a
conversation keeps its rating: the question was still asked and still
answered, and the usage ledger keeps its turn too.
"""
import datetime
import os

from . import chat_store, storage

LEVELS = (
    ("not_helpful", "Not helpful"),
    ("guidance", "Provided guidance or direction"),
    ("partial", "Partially resolved the issue"),
    ("resolved", "Resolved the issue"),
)
LEVEL_KEYS = tuple(k for k, _ in LEVELS)
LABELS = dict(LEVELS)
DEFAULT = "resolved"

# The three-way rollup the summary leads with: helpful / partially helpful /
# not helpful. "Provided guidance" is partial help -- it pointed the way but
# did not settle the issue.
BUCKETS = {"resolved": "helpful", "partial": "partial", "guidance": "partial",
           "not_helpful": "not_helpful"}
BUCKET_KEYS = ("helpful", "partial", "not_helpful")


def _now():
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_turn_id(turn_id):
    t = str(turn_id or "")
    if not t or len(t) > 64 or not all(c.isalnum() or c in "-_" for c in t):
        return None
    return t


def set_rating(username, chat_id, turn_id, rating):
    """Record `username`'s rating of one answer in one of their own chats.

    Raises ValueError for an unknown level, and LookupError when the chat or
    the answer does not exist -- or belongs to somebody else, which from here
    is the same thing, because only the owner's own directory is searched.
    """
    if rating not in LEVEL_KEYS:
        raise ValueError(f"rating must be one of {', '.join(LEVEL_KEYS)}")
    turn_id = _safe_turn_id(turn_id)
    cid = chat_store._safe_id(chat_id)
    if not turn_id or not cid:
        raise LookupError("no such answer")
    meta = chat_store.load_meta(username, cid)
    if not meta:
        raise LookupError("no such conversation")

    at = _now()
    found = {}

    def _stamp(messages):
        for m in messages:
            if m.get("role") == "assistant" and m.get("turn_id") == turn_id:
                m["feedback"] = {"rating": rating, "at": at}
                found["msg"] = m
                return

    storage.mutate_json(os.path.join(chat_store._chat_dir(username, cid), "messages.json"), _stamp, [])
    if not found:
        raise LookupError("no such answer in this conversation")

    entry = {
        "rating": rating,
        "username": username,
        "chat_id": cid,
        "org_id": found["msg"].get("org_id") or meta.get("org_id"),
        "answered_at": found["msg"].get("at"),
        "at": at,
    }
    storage.mutate_json(storage.feedback_path(), lambda d: d.update({turn_id: entry}), {})
    return {"turn_id": turn_id, **entry, "label": LABELS[rating]}


def load_ratings():
    return storage.read_json(storage.feedback_path(), {}) or {}


def forget_user(username):
    """Account deletion: drop that account's ratings with the rest of it."""
    def _drop(d):
        for t in [t for t, e in d.items() if e.get("username") == username]:
            del d[t]
    storage.mutate_json(storage.feedback_path(), _drop, {})


def _blank_levels():
    return {k: {"key": k, "label": LABELS[k], "count": 0, "explicit": 0, "users": set()} for k in LEVEL_KEYS}


def rollup(llm_records, ratings=None):
    """Feedback figures for a set of usage-ledger turns.

    Only turns that produced an answer the user could rate count: ok, and
    carrying a `turn_id`. Turns from before this feature existed have no
    turn id and are left out rather than counted as a silent "resolved" --
    nobody was ever offered a choice on them."""
    ratings = load_ratings() if ratings is None else ratings
    levels = _blank_levels()
    raters = set()
    eligible = explicit = 0
    for r in llm_records:
        tid = r.get("turn_id")
        if not tid or not r.get("ok", True):
            continue
        eligible += 1
        got = ratings.get(tid)
        if got and got.get("rating") in levels:
            lv = levels[got["rating"]]
            lv["count"] += 1
            lv["explicit"] += 1
            explicit += 1
            if got.get("username"):
                lv["users"].add(got["username"])
                raters.add(got["username"])
        else:
            levels[DEFAULT]["count"] += 1
    buckets = {b: 0 for b in BUCKET_KEYS}
    for k, lv in levels.items():
        buckets[BUCKETS[k]] += lv["count"]

    def pct(n):
        return round(n / eligible * 100, 1) if eligible else None

    return {
        "rated": eligible,                 # answers with a rating, default included
        "explicit": explicit,              # ... of which someone actually picked
        "default": eligible - explicit,    # ... and left on "Resolved the issue"
        "raters": len(raters),
        "levels": [{**lv, "users": len(lv["users"]), "pct": pct(lv["count"])} for lv in
                   (levels[k] for k in LEVEL_KEYS)],
        "buckets": buckets,
        "helpful_rate": pct(buckets["helpful"]),
        "partial_rate": pct(buckets["partial"]),
        "not_helpful_rate": pct(buckets["not_helpful"]),
        # Helpful counting only what people chose -- the number to trust when
        # most ratings are the default.
        "explicit_helpful_rate": (round(levels["resolved"]["explicit"] / explicit * 100, 1)
                                  if explicit else None),
    }
