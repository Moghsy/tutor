#!/usr/bin/env python3
"""Persistent learner store for the tutor skill, served over stdio MCP.

Standard library only. Every agent that runs this server (Claude Code, Codex, ...)
shares one SQLite file: $TUTOR_DB, default ~/.local/share/tutor/tutor.db.

The store enforces the tutor's evaluation rules (levels are earned from recorded
evidence) so that they hold across sessions and agents, not just within one chat.
"""

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

SERVER_NAME = "tutor-store"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL = "2025-06-18"

LEVEL_NAMES = [
    "unaware",
    "heard of it",
    "can follow along",
    "can do with help",
    "can do independently",
    "can teach it / edge cases",
]
CHECK_KINDS = [
    "predict", "diagnostic", "check", "recall", "review", "pressure", "edge", "teachback", "final",
]
# Predictions are guesses about material not yet taught: never evidence.
NON_EVIDENCE_KINDS = {"predict"}
# Kinds that challenge the learner rather than echo what was just taught.
UNPROMPTED_KINDS = {"recall", "review", "pressure", "edge", "teachback", "final"}
# Kinds that claim retrieval from memory: they only count as unprompted when the
# subskill was inactive (interleaved with other material, or after a time gap).
RETRIEVAL_KINDS = {"recall", "review"}
INACTIVE_AFTER_OTHER_CHECKS = 2
INACTIVE_AFTER_MINUTES = 30
# Levels 1-3 describe understanding, which a check right after teaching can show.
# From this level up the learner works alone, so a raise also needs an unprompted check.
UNPROMPTED_FROM_LEVEL = 4
RESULTS = ["correct", "partial", "wrong", "dont_know"]
CONFIDENCE = ["low", "medium", "high"]
MAX_INTERVAL_DAYS = 180
SOURCE_KINDS = ["user-provided", "official-docs", "standard", "textbook", "paper", "course-material",
                "reference", "article", "source-code", "other"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL,
    goal TEXT,
    target_level INTEGER NOT NULL DEFAULT 4,
    status TEXT NOT NULL DEFAULT 'placement',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS subskills (
    id INTEGER PRIMARY KEY,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    branch TEXT,
    ord INTEGER NOT NULL,
    level INTEGER NOT NULL DEFAULT 0,
    evidence_from_check_id INTEGER NOT NULL DEFAULT 0,
    level_changed_at TEXT,
    last_tested_at TEXT,
    review_interval_days REAL NOT NULL DEFAULT 0,
    next_review_at TEXT,
    placement_floor TEXT,
    placement_ceiling TEXT
);
CREATE TABLE IF NOT EXISTS key_points (
    id INTEGER PRIMARY KEY,
    subskill_id INTEGER NOT NULL REFERENCES subskills(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    taught_at TEXT,
    checked_at TEXT,
    source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    source_detail TEXT,
    carded_at TEXT,
    carded_deck TEXT
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    ref TEXT NOT NULL,
    title TEXT NOT NULL,
    locator TEXT NOT NULL,
    kind TEXT NOT NULL,
    note TEXT,
    added_at TEXT NOT NULL,
    UNIQUE (course_id, ref)
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    agent TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    summary TEXT
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
    subskill_id INTEGER REFERENCES subskills(id) ON DELETE CASCADE,
    key_point_id INTEGER REFERENCES key_points(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    result TEXT NOT NULL,
    confidence TEXT,
    question TEXT NOT NULL,
    answer_note TEXT,
    counts_as_evidence INTEGER NOT NULL DEFAULT 1,
    unprompted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS misconceptions (
    id INTEGER PRIMARY KEY,
    subskill_id INTEGER NOT NULL REFERENCES subskills(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT
);
CREATE TABLE IF NOT EXISTS level_changes (
    id INTEGER PRIMARY KEY,
    subskill_id INTEGER NOT NULL REFERENCES subskills(id) ON DELETE CASCADE,
    old_level INTEGER,
    new_level INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subskills_course ON subskills(course_id);
CREATE INDEX IF NOT EXISTS idx_key_points_subskill ON key_points(subskill_id);
CREATE INDEX IF NOT EXISTS idx_checks_subskill ON checks(subskill_id);
CREATE INDEX IF NOT EXISTS idx_checks_course ON checks(course_id);
"""


class ToolError(Exception):
    """An error the agent should see and act on."""


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.isoformat() if dt else None


def parse(ts):
    return datetime.fromisoformat(ts) if ts else None


def default_db_path():
    env = os.environ.get("TUTOR_DB")
    if env:
        return os.path.expanduser(env)
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "tutor", "tutor.db")


# --------------------------------------------------------------------------- args


def arg(args, key, kind, required=True, default=None, choices=None):
    if key not in args or args[key] is None:
        if required:
            raise ToolError(f"missing required argument '{key}'")
        return default
    value = args[key]
    if kind is int and isinstance(value, str) and value.strip().lstrip("-").isdigit():
        value = int(value)
    if kind is int and (isinstance(value, bool) or not isinstance(value, int)):
        raise ToolError(f"'{key}' must be an integer")
    if kind is str and not isinstance(value, str):
        raise ToolError(f"'{key}' must be a string")
    if kind is list and not isinstance(value, list):
        raise ToolError(f"'{key}' must be an array")
    if kind is str and required and not value.strip():
        raise ToolError(f"'{key}' must not be empty")
    if choices is not None and value not in choices:
        raise ToolError(f"'{key}' must be one of {choices}, got {value!r}")
    return value


# --------------------------------------------------------------------------- store


class Store:
    def __init__(self, path):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()

    def _migrate(self):
        """Add columns introduced after a database was first created."""
        added = {
            "subskills": [("placement_floor", "TEXT"), ("placement_ceiling", "TEXT")],
            "key_points": [("source_id", "INTEGER REFERENCES sources(id) ON DELETE SET NULL"),
                           ("source_detail", "TEXT"), ("carded_at", "TEXT"), ("carded_deck", "TEXT")],
            "checks": [("counts_as_evidence", "INTEGER NOT NULL DEFAULT 1"),
                       ("unprompted", "INTEGER NOT NULL DEFAULT 0")],
        }
        for table, columns in added.items():
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns:
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    if (table, name) == ("checks", "unprompted"):
                        kinds = ",".join(f"'{k}'" for k in sorted(UNPROMPTED_KINDS))
                        self.db.execute(f"UPDATE checks SET unprompted = 1 WHERE kind IN ({kinds})")

    # ---------------------------------------------------------------- lookups

    def course(self, course_id):
        row = self.db.execute("SELECT * FROM courses WHERE id = ?", (course_id,)).fetchone()
        if row is None:
            raise ToolError(f"no course with id {course_id}; call list_courses")
        return row

    def subskill(self, subskill_id):
        row = self.db.execute("SELECT * FROM subskills WHERE id = ?", (subskill_id,)).fetchone()
        if row is None:
            raise ToolError(f"no subskill with id {subskill_id}")
        return row

    def key_point(self, key_point_id):
        row = self.db.execute("SELECT * FROM key_points WHERE id = ?", (key_point_id,)).fetchone()
        if row is None:
            raise ToolError(f"no key point with id {key_point_id}")
        return row

    def subskills_of(self, course_id):
        return self.db.execute(
            "SELECT * FROM subskills WHERE course_id = ? ORDER BY ord", (course_id,)
        ).fetchall()

    def key_points_of(self, subskill_id):
        return self.db.execute(
            "SELECT * FROM key_points WHERE subskill_id = ? ORDER BY ord", (subskill_id,)
        ).fetchall()

    def touch(self, course_id):
        self.db.execute("UPDATE courses SET updated_at = ? WHERE id = ?", (iso(utcnow()), course_id))

    def last_check_id(self):
        return self.db.execute("SELECT COALESCE(MAX(id), 0) FROM checks").fetchone()[0]

    # ---------------------------------------------------------------- derived

    def evidence(self, sub):
        """Checks recorded for a subskill since its level last changed."""
        rows = self.db.execute(
            "SELECT kind, result, unprompted FROM checks "
            "WHERE subskill_id = ? AND id > ? AND counts_as_evidence = 1",
            (sub["id"], sub["evidence_from_check_id"]),
        ).fetchall()
        fragile = self.db.execute(
            "SELECT COUNT(*) FROM checks WHERE subskill_id = ? AND id > ? AND kind != 'predict' "
            "AND result = 'correct' AND counts_as_evidence = 0",
            (sub["id"], sub["evidence_from_check_id"]),
        ).fetchone()[0]
        correct = [r for r in rows if r["result"] == "correct"]
        return {
            "correct": len(correct),
            "unprompted_correct": sum(1 for r in correct if r["unprompted"]),
            "edge_or_pressure_correct": sum(1 for r in correct if r["kind"] in ("edge", "pressure")),
            "teachback_correct": sum(1 for r in correct if r["kind"] == "teachback"),
            "wrong": sum(1 for r in rows if r["result"] == "wrong"),
            "dont_know": sum(1 for r in rows if r["result"] == "dont_know"),
            "fragile_correct_not_counted": fragile,
        }

    def was_inactive(self, sub, now):
        """Whether a recall/review on this subskill now is genuine retrieval.

        The subskill counts as inactive if it has never been checked, if at least
        INACTIVE_AFTER_OTHER_CHECKS checks on other material came since it was last
        touched, or if INACTIVE_AFTER_MINUTES have passed since then.
        """
        last = self.db.execute(
            "SELECT id, created_at FROM checks WHERE subskill_id = ? ORDER BY id DESC LIMIT 1",
            (sub["id"],),
        ).fetchone()
        if last is None:
            return True, "first check on this subskill"
        others = self.db.execute(
            "SELECT COUNT(*) FROM checks WHERE course_id = ? AND id > ? "
            "AND (subskill_id IS NULL OR subskill_id != ?)",
            (sub["course_id"], last["id"], sub["id"]),
        ).fetchone()[0]
        if others >= INACTIVE_AFTER_OTHER_CHECKS:
            return True, f"{others} checks on other material in between"
        gap = now - parse(last["created_at"])
        if gap >= timedelta(minutes=INACTIVE_AFTER_MINUTES):
            return True, f"{int(gap.total_seconds() // 60)} minutes since last touched"
        return False, (
            f"still active: last checked {int(gap.total_seconds() // 60)} min ago with only {others} "
            f"other check(s) since; interleave at least {INACTIVE_AFTER_OTHER_CHECKS} checks on other "
            f"material or wait {INACTIVE_AFTER_MINUTES} min for it to count as retrieval"
        )

    def raise_blockers(self, sub, ev):
        """What is still missing before this subskill may go up one level."""
        missing = []
        if ev["correct"] < 2:
            missing.append(f"{2 - ev['correct']} more correct check(s) since the last level change")
        if sub["level"] + 1 >= UNPROMPTED_FROM_LEVEL and ev["unprompted_correct"] < 1:
            missing.append("one correct unprompted check (recall, review, pressure, edge or teachback)")
        if sub["level"] + 1 == 5:
            if ev["edge_or_pressure_correct"] < 1:
                missing.append("a correct edge-case or pressure check")
            if ev["teachback_correct"] < 1:
                missing.append("a correct teachback (learner explains it well enough to teach)")
        return missing

    def is_due(self, sub, now=None):
        due = parse(sub["next_review_at"])
        return due is not None and due <= (now or utcnow())

    def next_focus(self, course_id):
        """First subskill below target, preferring one with untaught or unchecked points."""
        course = self.course(course_id)
        below = [s for s in self.subskills_of(course_id) if s["level"] < course["target_level"]]
        if not below:
            return None
        for sub in below:
            pending = [p for p in self.key_points_of(sub["id"]) if p["status"] != "checked"]
            if pending:
                return sub, pending[0]
        return below[0], None

    def render_map(self, course_id):
        course = self.course(course_id)
        subs = self.subskills_of(course_id)
        target = course["target_level"]
        focus = self.next_focus(course_id) if course["status"] == "active" else None
        focus_id = focus[0]["id"] if focus else None
        now = utcnow()

        def bar(fraction, width=10):
            filled = round(fraction * width)
            return "█" * filled + "░" * (width - filled)

        overall = sum(min(s["level"], target) for s in subs) / (target * len(subs)) if subs else 0.0
        name_width = max([len(s["name"]) for s in subs] + [12])
        name_width = min(name_width, 36)
        head = f"Topic: {course['topic']}  (target {target}/5, {course['status']})"
        lines = [f"{head}    overall: {bar(overall)} {round(overall * 100)}%", "-" * 72]
        branch = object()
        for s in subs:
            if s["branch"] != branch and s["branch"]:
                lines.append(f"{s['branch']}:")
            branch = s["branch"]
            points = self.key_points_of(s["id"])
            checked = sum(1 for p in points if p["status"] == "checked")
            name = s["name"] if len(s["name"]) <= name_width else s["name"][: name_width - 1] + "…"
            notes = []
            if s["level"] >= target:
                notes.append("✓ target")
            if s["id"] == focus_id:
                notes.append("<- current focus")
            if self.is_due(s, now):
                notes.append("review due")
            lines.append(
                f"#{s['id']:<4} {name:<{name_width}} [{bar(s['level'] / 5)}] {s['level']}/5"
                f"  points {checked}/{len(points)}  {'  '.join(notes)}".rstrip()
            )
        lines.append("-" * 72)
        lines.append("levels: " + " · ".join(f"{i} {n}" for i, n in enumerate(LEVEL_NAMES)))
        return "\n".join(lines)

    def subskill_detail(self, sub):
        ev = self.evidence(sub)
        open_misconceptions = self.db.execute(
            "SELECT id, text FROM misconceptions WHERE subskill_id = ? AND status = 'open'",
            (sub["id"],),
        ).fetchall()
        return {
            "id": sub["id"],
            "name": sub["name"],
            "branch": sub["branch"],
            "level": sub["level"],
            "level_name": LEVEL_NAMES[sub["level"]],
            "placement": {"floor": sub["placement_floor"], "ceiling": sub["placement_ceiling"]},
            "evidence_since_last_level_change": ev,
            "can_raise": sub["level"] < 5 and not self.raise_blockers(sub, ev),
            "last_tested_at": sub["last_tested_at"],
            "next_review_at": sub["next_review_at"],
            "review_due": self.is_due(sub),
            "key_points": [
                {"id": p["id"], "text": p["text"], "status": p["status"],
                 "source": self.source_ref(p["source_id"]), "detail": p["source_detail"],
                 "carded": bool(p["carded_at"])}
                for p in self.key_points_of(sub["id"])
            ],
            "open_misconceptions": [dict(m) for m in open_misconceptions],
        }

    def source_ref(self, source_id):
        if source_id is None:
            return None
        row = self.db.execute("SELECT ref FROM sources WHERE id = ?", (source_id,)).fetchone()
        return row["ref"] if row else None

    def due(self, course_id=None):
        query = (
            "SELECT s.*, c.topic FROM subskills s JOIN courses c ON c.id = s.course_id "
            "WHERE c.status = 'active' AND s.next_review_at IS NOT NULL AND s.next_review_at <= ?"
        )
        params = [iso(utcnow())]
        if course_id is not None:
            query += " AND c.id = ?"
            params.append(course_id)
        query += " ORDER BY s.next_review_at"
        return [
            {
                "course_id": r["course_id"],
                "topic": r["topic"],
                "subskill_id": r["id"],
                "subskill": r["name"],
                "level": r["level"],
                "due_since": r["next_review_at"],
            }
            for r in self.db.execute(query, params).fetchall()
        ]

    # ---------------------------------------------------------------- tools

    def list_courses(self, args):
        status = arg(args, "status", str, required=False)
        query = "SELECT * FROM courses"
        params = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY updated_at DESC"
        out = []
        for c in self.db.execute(query, params).fetchall():
            subs = self.subskills_of(c["id"])
            target = c["target_level"]
            overall = sum(min(s["level"], target) for s in subs) / (target * len(subs)) if subs else 0
            last = self.db.execute(
                "SELECT started_at, summary FROM sessions WHERE course_id = ? ORDER BY id DESC LIMIT 1",
                (c["id"],),
            ).fetchone()
            out.append(
                {
                    "course_id": c["id"],
                    "topic": c["topic"],
                    "goal": c["goal"],
                    "status": c["status"],
                    "target_level": target,
                    "progress_percent": round(overall * 100),
                    "reviews_due": len(self.due(c["id"])),
                    "last_session": dict(last) if last else None,
                }
            )
        return {"courses": out}

    def create_course(self, args):
        topic = arg(args, "topic", str)
        goal = arg(args, "goal", str, required=False)
        target = arg(args, "target_level", int, required=False, default=4, choices=[3, 4, 5])
        subskills = arg(args, "subskills", list)
        sources = arg(args, "sources", list)
        if not sources:
            raise ToolError("a course needs at least one verified source: research the topic (the "
                            "learner's materials first, then authoritative references) before creating it")
        if not 1 <= len(subskills) <= 20:
            raise ToolError("give between 1 and 20 subskills (4-10 is typical)")
        now = iso(utcnow())
        cur = self.db.execute(
            "INSERT INTO courses (topic, goal, target_level, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'placement', ?, ?)",
            (topic, goal, target, now, now),
        )
        course_id = cur.lastrowid
        self._insert_sources(course_id, sources)
        self._insert_subskills(course_id, subskills, start_ord=0)
        return self.get_course({"course_id": course_id})

    def _insert_subskills(self, course_id, subskills, start_ord):
        ids = []
        for i, spec in enumerate(subskills):
            if not isinstance(spec, dict):
                raise ToolError("each subskill must be an object with 'name' and 'key_points'")
            name = arg(spec, "name", str)
            branch = arg(spec, "branch", str, required=False)
            points = arg(spec, "key_points", list)
            if not points:
                raise ToolError(f"subskill '{name}' needs at least one key point")
            cur = self.db.execute(
                "INSERT INTO subskills (course_id, name, branch, ord) VALUES (?, ?, ?, ?)",
                (course_id, name, branch, start_ord + i),
            )
            for j, point in enumerate(points):
                self._insert_key_point(course_id, cur.lastrowid, j, point, name)
            ids.append(cur.lastrowid)
        return ids

    def _insert_key_point(self, course_id, subskill_id, ord_, point, where):
        if not isinstance(point, dict):
            raise ToolError(
                f"key points of '{where}' must be objects {{text, source, detail}}: every key point "
                "cites the source (by ref) that verifies it")
        text = arg(point, "text", str)
        source_id = self.source_id(course_id, arg(point, "source", str))
        detail = arg(point, "detail", str, required=False)
        self.db.execute(
            "INSERT INTO key_points (subskill_id, ord, text, source_id, source_detail) VALUES (?, ?, ?, ?, ?)",
            (subskill_id, ord_, text.strip(), source_id, detail),
        )

    def source_id(self, course_id, ref):
        row = self.db.execute("SELECT id FROM sources WHERE course_id = ? AND ref = ?",
                              (course_id, ref)).fetchone()
        if row is None:
            known = [r["ref"] for r in self.db.execute(
                "SELECT ref FROM sources WHERE course_id = ? ORDER BY id", (course_id,))]
            raise ToolError(f"unknown source ref {ref!r}; known: {known}. Add it with add_sources first")
        return row["id"]

    def _insert_sources(self, course_id, sources):
        refs = []
        for spec in sources:
            if not isinstance(spec, dict):
                raise ToolError("each source must be an object {ref, title, locator, kind, note}")
            ref = arg(spec, "ref", str)
            title = arg(spec, "title", str)
            locator = arg(spec, "locator", str)
            kind = arg(spec, "kind", str, choices=SOURCE_KINDS)
            note = arg(spec, "note", str, required=False)
            try:
                self.db.execute(
                    "INSERT INTO sources (course_id, ref, title, locator, kind, note, added_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (course_id, ref, title, locator, kind, note, iso(utcnow())),
                )
            except sqlite3.IntegrityError:
                raise ToolError(f"source ref {ref!r} already exists in this course")
            refs.append(ref)
        return refs

    def sources_of(self, course_id):
        return [dict(r) for r in self.db.execute(
            "SELECT id, ref, title, locator, kind, note FROM sources WHERE course_id = ? ORDER BY id",
            (course_id,))]

    def add_sources(self, args):
        course_id = arg(args, "course_id", int)
        self.course(course_id)
        sources = arg(args, "sources", list)
        if not sources:
            raise ToolError("give at least one source")
        refs = self._insert_sources(course_id, sources)
        self.touch(course_id)
        return {"added": refs, "sources": self.sources_of(course_id)}

    def cite_key_point(self, args):
        kp = self.key_point(arg(args, "key_point_id", int))
        sub = self.subskill(kp["subskill_id"])
        source_id = self.source_id(sub["course_id"], arg(args, "source", str))
        detail = arg(args, "detail", str, required=False)
        text = arg(args, "text", str, required=False)
        self.db.execute(
            "UPDATE key_points SET source_id = ?, source_detail = ?, text = COALESCE(?, text) WHERE id = ?",
            (source_id, detail, text.strip() if text else None, kp["id"]),
        )
        self.touch(sub["course_id"])
        return {"key_point_id": kp["id"], "source": args["source"], "corrected_text": bool(text)}

    def mark_carded(self, args):
        ids = arg(args, "key_point_ids", list)
        deck = arg(args, "deck", str)
        now = iso(utcnow())
        for kp_id in ids:
            if not isinstance(kp_id, int):
                raise ToolError("key_point_ids must be integers")
            self.key_point(kp_id)
            self.db.execute("UPDATE key_points SET carded_at = ?, carded_deck = ? WHERE id = ?",
                            (now, deck, kp_id))
        return {"carded": ids, "deck": deck}

    def add_to_curriculum(self, args):
        course_id = arg(args, "course_id", int)
        course = self.course(course_id)
        if course["status"] == "completed":
            raise ToolError("course is completed; create a new course to extend it")
        new_subskills = arg(args, "subskills", list, required=False, default=[])
        new_points = arg(args, "key_points", list, required=False, default=[])
        if not new_subskills and not new_points:
            raise ToolError("give 'subskills' and/or 'key_points' to add")
        start = self.db.execute(
            "SELECT COALESCE(MAX(ord), -1) + 1 FROM subskills WHERE course_id = ?", (course_id,)
        ).fetchone()[0]
        self._insert_subskills(course_id, new_subskills, start)
        for spec in new_points:
            if not isinstance(spec, dict):
                raise ToolError("each key point must be an object {subskill_id, text, source, detail}")
            sub = self.subskill(arg(spec, "subskill_id", int))
            if sub["course_id"] != course_id:
                raise ToolError(f"subskill {sub['id']} is not in course {course_id}")
            ord_ = self.db.execute(
                "SELECT COALESCE(MAX(ord), -1) + 1 FROM key_points WHERE subskill_id = ?", (sub["id"],)
            ).fetchone()[0]
            self._insert_key_point(course_id, sub["id"], ord_, spec, sub["name"])
        self.touch(course_id)
        return self.get_course({"course_id": course_id})

    def get_course(self, args):
        course_id = arg(args, "course_id", int)
        course = self.course(course_id)
        focus = self.next_focus(course_id) if course["status"] == "active" else None
        recent = self.db.execute(
            "SELECT id, subskill_id, kind, result, confidence, question, answer_note, created_at "
            "FROM checks WHERE course_id = ? ORDER BY id DESC LIMIT 10",
            (course_id,),
        ).fetchall()
        state = {
            "course": dict(course),
            "sources": self.sources_of(course_id),
            "subskills": [self.subskill_detail(s) for s in self.subskills_of(course_id)],
            "next_focus": (
                {
                    "subskill_id": focus[0]["id"],
                    "subskill": focus[0]["name"],
                    "next_key_point": dict(focus[1]) if focus[1] else None,
                }
                if focus
                else None
            ),
            "reviews_due": self.due(course_id),
            "recent_checks": [dict(r) for r in recent],
        }
        return {"_map": self.render_map(course_id), "state": state}

    def render(self, args):
        return {"_map": self.render_map(arg(args, "course_id", int))}

    def start_session(self, args):
        course_id = arg(args, "course_id", int)
        agent = arg(args, "agent", str, required=False)
        course = self.course(course_id)
        if course["status"] == "completed":
            raise ToolError("course is completed; review it with record_check or create a new course")
        now = iso(utcnow())
        closed = self.db.execute(
            "UPDATE sessions SET ended_at = ?, summary = COALESCE(summary, '(not closed by agent)') "
            "WHERE course_id = ? AND ended_at IS NULL",
            (now, course_id),
        ).rowcount
        previous = self.db.execute(
            "SELECT id, agent, started_at, ended_at, summary FROM sessions "
            "WHERE course_id = ? ORDER BY id DESC LIMIT 3",
            (course_id,),
        ).fetchall()
        cur = self.db.execute(
            "INSERT INTO sessions (course_id, agent, started_at) VALUES (?, ?, ?)",
            (course_id, agent, now),
        )
        self.touch(course_id)
        result = self.get_course({"course_id": course_id})
        result["session_id"] = cur.lastrowid
        result["previous_sessions"] = [dict(p) for p in previous]
        if closed:
            result["note"] = f"closed {closed} session(s) that were left open"
        if course["status"] == "placement":
            result["next_step"] = "run the placement diagnostic, then call place_levels"
        return result

    def end_session(self, args):
        session_id = arg(args, "session_id", int)
        summary = arg(args, "summary", str)
        row = self.db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise ToolError(f"no session with id {session_id}")
        now = iso(utcnow())
        self.db.execute(
            "UPDATE sessions SET ended_at = COALESCE(ended_at, ?), summary = ? WHERE id = ?",
            (now, summary, session_id),
        )
        self.touch(row["course_id"])
        course = self.course(row["course_id"])
        return {"ended": session_id, "card_candidates": self.session_card_candidates(row),
                "suggested_deck": f"Tutor::{course['topic']}",
                "_map": self.render_map(row["course_id"])}

    def session_card_candidates(self, session):
        """Key points taught or checked in this session that have no flashcards yet."""
        rows = self.db.execute(
            "SELECT DISTINCT kp.*, s.name AS subskill, s.id AS sub_id FROM key_points kp "
            "JOIN subskills s ON s.id = kp.subskill_id "
            "WHERE s.course_id = ? AND kp.carded_at IS NULL AND kp.status != 'new' AND ("
            "  kp.id IN (SELECT key_point_id FROM checks WHERE session_id = ? AND kind != 'predict' "
            "            AND key_point_id IS NOT NULL)"
            "  OR kp.taught_at >= ?) ORDER BY s.ord, kp.ord",
            (session["course_id"], session["id"], session["started_at"]),
        ).fetchall()
        sources = {s["id"]: s for s in self.sources_of(session["course_id"])}
        out = []
        for r in rows:
            src = sources.get(r["source_id"])
            misconceptions = self.db.execute(
                "SELECT text, status FROM misconceptions WHERE subskill_id = ? AND created_at >= ?",
                (r["sub_id"], session["started_at"]),
            ).fetchall()
            out.append({
                "key_point_id": r["id"], "subskill": r["subskill"], "text": r["text"],
                "status": r["status"],
                "source": ({"ref": src["ref"], "title": src["title"], "locator": src["locator"],
                            "detail": r["source_detail"]} if src else None),
                "session_misconceptions": [dict(m) for m in misconceptions],
            })
        return out

    def mark_taught(self, args):
        ids = arg(args, "key_point_ids", list)
        now = iso(utcnow())
        updated = []
        for kp_id in ids:
            if not isinstance(kp_id, int):
                raise ToolError("key_point_ids must be integers")
            kp = self.key_point(kp_id)
            if kp["source_id"] is None:
                raise ToolError(f"key point {kp_id} cites no source; verify it and call cite_key_point "
                                "before teaching it")
            if kp["status"] == "new":
                self.db.execute(
                    "UPDATE key_points SET status = 'taught', taught_at = ? WHERE id = ?", (now, kp_id)
                )
            updated.append({"id": kp_id, "status": "taught" if kp["status"] == "new" else kp["status"]})
        return {"key_points": updated}

    def record_check(self, args):
        kind = arg(args, "kind", str, choices=CHECK_KINDS)
        result = arg(args, "result", str, choices=RESULTS)
        question = arg(args, "question", str)
        confidence = arg(args, "confidence", str, required=False, choices=CONFIDENCE)
        answer_note = arg(args, "answer_note", str, required=False)
        session_id = arg(args, "session_id", int, required=False)
        subskill_id = arg(args, "subskill_id", int, required=False)
        key_point_id = arg(args, "key_point_id", int, required=False)
        course_id = arg(args, "course_id", int, required=False)

        kp = sub = None
        if key_point_id is not None:
            kp = self.key_point(key_point_id)
            if subskill_id is not None and subskill_id != kp["subskill_id"]:
                raise ToolError(f"key point {key_point_id} belongs to subskill {kp['subskill_id']}")
            subskill_id = kp["subskill_id"]
        if subskill_id is not None:
            sub = self.subskill(subskill_id)
            course_id = sub["course_id"]
        if course_id is None:
            raise ToolError("give subskill_id or key_point_id (or course_id for an integrative final)")
        course = self.course(course_id)
        if sub is None and kind != "final":
            raise ToolError("only 'final' checks may omit the subskill (integrative problem)")
        if session_id is not None:
            srow = self.db.execute("SELECT course_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if srow is None or srow["course_id"] != course_id:
                raise ToolError(f"session {session_id} does not belong to course {course_id}")

        if result == "dont_know" and confidence is not None:
            raise ToolError("'dont_know' carries no confidence; omit it")
        if kind == "predict" and sub is None:
            raise ToolError("a prediction must name the subskill or key point it anticipates")

        now = utcnow()
        fragile = result == "correct" and confidence == "low"
        counts = kind not in NON_EVIDENCE_KINDS and not fragile
        unprompted, why = kind in UNPROMPTED_KINDS, None
        if unprompted and kind in RETRIEVAL_KINDS and sub is not None:
            unprompted, why = self.was_inactive(sub, now)

        cur = self.db.execute(
            "INSERT INTO checks (course_id, session_id, subskill_id, key_point_id, kind, result, "
            "confidence, question, answer_note, counts_as_evidence, unprompted, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (course_id, session_id, subskill_id, key_point_id, kind, result, confidence, question,
             answer_note, int(counts), int(unprompted), iso(now)),
        )
        out = {"check_id": cur.lastrowid, "counts_as_evidence": counts}
        hints = []

        if kind == "predict":
            # A guess about untaught material: no coverage, schedule or level effect.
            self.touch(course["id"])
            out["hint"] = ("prediction recorded (not evidence). Open the explanation by resolving it: "
                           "what they predicted, what is actually true, and why")
            return out

        if kind in RETRIEVAL_KINDS:
            out["counted_as_unprompted"] = unprompted
            if not unprompted:
                hints.append(why)

        if kp is not None:
            if result == "correct" and not fragile:
                status = "checked"
                self.db.execute(
                    "UPDATE key_points SET status = 'checked', checked_at = ? WHERE id = ?",
                    (iso(now), kp["id"]),
                )
            elif kp["status"] == "checked":
                status = "taught"
                self.db.execute("UPDATE key_points SET status = 'taught' WHERE id = ?", (kp["id"],))
            else:
                status = kp["status"]
            out["key_point_status"] = status

        if sub is not None:
            interval = sub["review_interval_days"]
            last = parse(sub["last_tested_at"])
            if result == "correct" and not fragile:
                if interval < 1:
                    interval = 1.0
                elif last is None or (now - last) >= timedelta(days=interval * 0.5):
                    # Only grow when the gap actually tested memory; repeated
                    # correct answers in one sitting do not stretch the interval.
                    interval = min(interval * 2.5, MAX_INTERVAL_DAYS)
            elif result == "partial" or fragile:
                interval = 1.0
            else:
                interval = 0.0
            next_review = now + timedelta(days=interval)
            self.db.execute(
                "UPDATE subskills SET last_tested_at = ?, review_interval_days = ?, next_review_at = ? "
                "WHERE id = ?",
                (iso(now), interval, iso(next_review), sub["id"]),
            )
            sub = self.subskill(sub["id"])
            ev = self.evidence(sub)
            blockers = self.raise_blockers(sub, ev) if sub["level"] < 5 else ["already at 5"]
            out.update(
                {
                    "subskill_id": sub["id"],
                    "level": sub["level"],
                    "next_review_at": sub["next_review_at"],
                    "evidence_since_last_level_change": ev,
                    "can_raise_level": not blockers,
                    "missing_to_raise": blockers,
                }
            )
            if fragile:
                hints.append("correct but low confidence: fragile or a guess, not counted as evidence. "
                             "Give one reinforcing question; no praise")
            if result == "dont_know":
                hints.append("an honest gap, not a misconception: fill it directly with a short explanation")
            if result in ("wrong", "dont_know") and kind == "review" and sub["level"] > 0:
                hints.append("failed a spaced review: lower the level with set_level and revisit")
            if confidence == "high" and result == "wrong":
                hints.append("confident and wrong: a committed misconception. Surface it with a narrower "
                             "question, record it with add_misconception, then re-teach around it")
            if result == "wrong" and confidence == "low":
                hints.append("unsure and wrong: a near-miss or gap; a short correction usually suffices")
        if hints:
            out["hint"] = " | ".join(hints)
        self.touch(course["id"])
        return out

    def place_levels(self, args):
        course_id = arg(args, "course_id", int)
        levels = arg(args, "levels", list)
        course = self.course(course_id)
        if course["status"] != "placement":
            raise ToolError("placement is over for this course; use set_level")
        diagnostics = self.db.execute(
            "SELECT COUNT(*) FROM checks WHERE course_id = ? AND kind = 'diagnostic'", (course_id,)
        ).fetchone()[0]
        if diagnostics < 1:
            raise ToolError("record the diagnostic questions with record_check (kind 'diagnostic') first")
        now = iso(utcnow())
        pointer = self.last_check_id()
        seen = set()
        for spec in levels:
            if not isinstance(spec, dict):
                raise ToolError("each entry needs 'subskill_id' and 'level'")
            sub = self.subskill(arg(spec, "subskill_id", int))
            if sub["course_id"] != course_id:
                raise ToolError(f"subskill {sub['id']} is not in course {course_id}")
            level = arg(spec, "level", int, choices=[0, 1, 2, 3, 4])
            reason = arg(spec, "reason", str, required=False, default="placement diagnostic")
            floor = arg(spec, "floor", str, required=False)
            ceiling = arg(spec, "ceiling", str, required=False)
            seen.add(sub["id"])
            self.db.execute(
                "UPDATE subskills SET level = ?, level_changed_at = ?, evidence_from_check_id = ?, "
                "placement_floor = ?, placement_ceiling = ? WHERE id = ?",
                (level, now, pointer, floor, ceiling, sub["id"]),
            )
            self.db.execute(
                "INSERT INTO level_changes (subskill_id, old_level, new_level, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (sub["id"], sub["level"], level, reason, now),
            )
        self.db.execute(
            "UPDATE subskills SET evidence_from_check_id = ? WHERE course_id = ? AND level_changed_at IS NULL",
            (pointer, course_id),
        )
        self.db.execute("UPDATE courses SET status = 'active' WHERE id = ?", (course_id,))
        self.touch(course_id)
        result = self.get_course({"course_id": course_id})
        unplaced = [s["name"] for s in self.subskills_of(course_id) if s["id"] not in seen]
        if unplaced:
            result["note"] = f"left at level 0: {unplaced}"
        return result

    def set_level(self, args):
        sub = self.subskill(arg(args, "subskill_id", int))
        level = arg(args, "level", int, choices=[0, 1, 2, 3, 4, 5])
        reason = arg(args, "reason", str)
        course = self.course(sub["course_id"])
        if course["status"] == "placement":
            raise ToolError("course is still in placement; use place_levels")
        if level == sub["level"]:
            raise ToolError(f"subskill is already at level {level}")
        if level > sub["level"]:
            if level != sub["level"] + 1:
                raise ToolError("raise one level at a time; each raise needs its own evidence")
            blockers = self.raise_blockers(sub, self.evidence(sub))
            if blockers:
                raise ToolError("not enough evidence to raise the level. Missing: " + "; ".join(blockers))
        now = iso(utcnow())
        self.db.execute(
            "UPDATE subskills SET level = ?, level_changed_at = ?, evidence_from_check_id = ? WHERE id = ?",
            (level, now, self.last_check_id(), sub["id"]),
        )
        if level < sub["level"]:
            # A drop means the learner needs to see it again soon.
            self.db.execute(
                "UPDATE subskills SET review_interval_days = 0, next_review_at = ? WHERE id = ?",
                (now, sub["id"]),
            )
        self.db.execute(
            "INSERT INTO level_changes (subskill_id, old_level, new_level, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (sub["id"], sub["level"], level, reason, now),
        )
        self.touch(course["id"])
        return {"subskill_id": sub["id"], "old_level": sub["level"], "new_level": level,
                "_map": self.render_map(course["id"])}

    def add_misconception(self, args):
        sub = self.subskill(arg(args, "subskill_id", int))
        text = arg(args, "text", str)
        cur = self.db.execute(
            "INSERT INTO misconceptions (subskill_id, text, created_at) VALUES (?, ?, ?)",
            (sub["id"], text, iso(utcnow())),
        )
        self.touch(sub["course_id"])
        return {"misconception_id": cur.lastrowid}

    def resolve_misconception(self, args):
        mid = arg(args, "misconception_id", int)
        resolution = arg(args, "resolution", str)
        row = self.db.execute("SELECT * FROM misconceptions WHERE id = ?", (mid,)).fetchone()
        if row is None:
            raise ToolError(f"no misconception with id {mid}")
        self.db.execute(
            "UPDATE misconceptions SET status = 'resolved', resolved_at = ?, resolution = ? WHERE id = ?",
            (iso(utcnow()), resolution, mid),
        )
        return {"resolved": mid}

    def due_reviews(self, args):
        course_id = arg(args, "course_id", int, required=False)
        if course_id is not None:
            self.course(course_id)
        return {"due": self.due(course_id)}

    def complete_course(self, args):
        course_id = arg(args, "course_id", int)
        course = self.course(course_id)
        target = course["target_level"]
        problems = []
        for s in self.subskills_of(course_id):
            if s["level"] < target:
                problems.append(f"'{s['name']}' is at {s['level']}/5, target {target}")
            last_final = self.db.execute(
                "SELECT result FROM checks WHERE subskill_id = ? AND kind = 'final' ORDER BY id DESC LIMIT 1",
                (s["id"],),
            ).fetchone()
            if last_final is None or last_final["result"] != "correct":
                problems.append(f"'{s['name']}' has no passing final-assessment question")
        integrative = self.db.execute(
            "SELECT result FROM checks WHERE course_id = ? AND subskill_id IS NULL AND kind = 'final' "
            "ORDER BY id DESC LIMIT 1",
            (course_id,),
        ).fetchone()
        if integrative is None or integrative["result"] != "correct":
            problems.append("no passing integrative final problem (record_check kind 'final' with course_id only)")
        if problems:
            raise ToolError("cannot complete yet: " + "; ".join(problems))
        now = iso(utcnow())
        self.db.execute(
            "UPDATE courses SET status = 'completed', completed_at = ?, updated_at = ? WHERE id = ?",
            (now, now, course_id),
        )
        weakest = self.db.execute(
            "SELECT s.name, SUM(c.result != 'correct') AS misses FROM checks c "
            "JOIN subskills s ON s.id = c.subskill_id WHERE c.course_id = ? "
            "GROUP BY s.id ORDER BY misses DESC LIMIT 3",
            (course_id,),
        ).fetchall()
        return {"completed": course_id, "weakest_areas": [dict(w) for w in weakest],
                "_map": self.render_map(course_id)}

    def raise_target(self, args):
        course_id = arg(args, "course_id", int)
        target = arg(args, "target_level", int, choices=[4, 5])
        course = self.course(course_id)
        if course["status"] == "archived":
            raise ToolError("course is archived")
        if target <= course["target_level"]:
            raise ToolError(f"target is already {course['target_level']}; it can only be raised")
        reopened = course["status"] == "completed"
        now = iso(utcnow())
        self.db.execute(
            "UPDATE courses SET target_level = ?, updated_at = ?"
            + (", status = 'active', completed_at = NULL" if reopened else "")
            + " WHERE id = ?",
            (target, now, course_id),
        )
        return {"course_id": course_id, "old_target": course["target_level"], "new_target": target,
                "reopened": reopened, "_map": self.render_map(course_id)}

    def archive_course(self, args):
        course_id = arg(args, "course_id", int)
        self.course(course_id)
        self.db.execute("UPDATE courses SET status = 'archived' WHERE id = ?", (course_id,))
        self.touch(course_id)
        return {"archived": course_id}


# --------------------------------------------------------------------------- tool table

ID = {"type": "integer"}


def obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


KEY_POINT_SPEC = obj(
    {
        "text": {"type": "string", "description": "A precise claim, as verified in the source."},
        "source": {"type": "string", "description": "ref of the source that verifies it."},
        "detail": {"type": "string", "description": "Where in the source: section, page, anchor."},
    },
    ["text", "source"],
)
SOURCE_SPEC = obj(
    {
        "ref": {"type": "string", "description": "Short unique label, e.g. 'rust-book-ch4'."},
        "title": {"type": "string"},
        "locator": {"type": "string", "description": "URL, file path, or full citation. For source-code: "
                                                    "path:start-end@commit (or a symbol) in the repository."},
        "kind": {"type": "string", "enum": SOURCE_KINDS},
        "note": {"type": "string", "description": "Why it is trustworthy / what it covers."},
    },
    ["ref", "title", "locator", "kind"],
)
SUBSKILL_SPEC = obj(
    {
        "name": {"type": "string"},
        "branch": {"type": "string", "description": "Optional parent branch for broad topics."},
        "key_points": {
            "type": "array",
            "items": KEY_POINT_SPEC,
            "description": "3-6 must-know ideas, each citing its source; the coverage checklist.",
        },
    },
    ["name", "key_points"],
)

TOOLS = [
    ("list_courses", Store.list_courses,
     "List the learner's courses with progress, reviews due and the last session. Call first.",
     obj({"status": {"type": "string", "enum": ["placement", "active", "completed", "archived"]}})),
    ("create_course", Store.create_course,
     "Create a course from researched, verified material: topic, a concrete goal, target level, the "
     "sources consulted, and subskills whose key points each cite a source. Starts in placement.",
     obj({"topic": {"type": "string"}, "goal": {"type": "string"},
          "target_level": {"type": "integer", "enum": [3, 4, 5], "default": 4},
          "sources": {"type": "array", "items": SOURCE_SPEC},
          "subskills": {"type": "array", "items": SUBSKILL_SPEC}},
         ["topic", "sources", "subskills"])),
    ("add_sources", Store.add_sources,
     "Add verified sources to a course (before citing them in new or corrected key points).",
     obj({"course_id": ID, "sources": {"type": "array", "items": SOURCE_SPEC}}, ["course_id", "sources"])),
    ("cite_key_point", Store.cite_key_point,
     "Set or correct the source of a key point, optionally correcting its text after re-verification.",
     obj({"key_point_id": ID, "source": {"type": "string"}, "detail": {"type": "string"},
          "text": {"type": "string"}}, ["key_point_id", "source"])),
    ("add_to_curriculum", Store.add_to_curriculum,
     "Add subskills or key points to an existing course.",
     obj({"course_id": ID, "subskills": {"type": "array", "items": SUBSKILL_SPEC},
          "key_points": {"type": "array", "items": obj({"subskill_id": ID, "text": {"type": "string"},
                                                        "source": {"type": "string"},
                                                        "detail": {"type": "string"}},
                                                       ["subskill_id", "text", "source"])}},
         ["course_id"])),
    ("start_session", Store.start_session,
     "Begin a tutoring session: returns the skill map, full state, reviews due, the next focus and "
     "summaries of previous sessions.",
     obj({"course_id": ID, "agent": {"type": "string", "description": "e.g. claude-code, codex"}},
         ["course_id"])),
    ("end_session", Store.end_session,
     "Close a session with a summary the next session (possibly another agent) will read. Returns "
     "card_candidates: key points taught or checked this session without flashcards yet.",
     obj({"session_id": ID, "summary": {"type": "string"}}, ["session_id", "summary"])),
    ("get_course", Store.get_course,
     "Full state of a course: map, subskills, key-point coverage, evidence, misconceptions, recent checks.",
     obj({"course_id": ID}, ["course_id"])),
    ("render_map", Store.render,
     "The ASCII skill map of a course, to show the learner.",
     obj({"course_id": ID}, ["course_id"])),
    ("mark_carded", Store.mark_carded,
     "Record that flashcards were saved for these key points (after candi's save_cards succeeds).",
     obj({"key_point_ids": {"type": "array", "items": ID}, "deck": {"type": "string"}},
         ["key_point_ids", "deck"])),
    ("mark_taught", Store.mark_taught,
     "Mark key points as taught (explained to the learner) but not yet checked.",
     obj({"key_point_ids": {"type": "array", "items": ID}}, ["key_point_ids"])),
    ("record_check", Store.record_check,
     "Record one question the learner answered. kind: predict (a guess about the next, untaught step; "
     "never evidence), diagnostic (placement), check (right after teaching), recall (later, unprompted), "
     "review (spaced review), pressure (defend a correct answer), edge (edge case), teachback (learner "
     "explains it), final (final assessment; omit subskill for the integrative problem). result "
     "dont_know is an honest gap and takes no confidence. Correct with low confidence is not counted as "
     "evidence. recall/review only count as unprompted when the subskill was inactive (interleaved or "
     "after a time gap). Updates coverage and the review schedule and says whether the level may rise.",
     obj({"kind": {"type": "string", "enum": CHECK_KINDS},
          "result": {"type": "string", "enum": RESULTS},
          "question": {"type": "string"},
          "answer_note": {"type": "string", "description": "What the learner actually said or got wrong."},
          "confidence": {"type": "string", "enum": CONFIDENCE},
          "subskill_id": ID, "key_point_id": ID, "course_id": ID, "session_id": ID},
         ["kind", "result", "question"])),
    ("place_levels", Store.place_levels,
     "End placement: set starting levels (0-4) from the diagnostic, with the bracketed floor and "
     "ceiling per subskill, and activate the course.",
     obj({"course_id": ID,
          "levels": {"type": "array", "items": obj({"subskill_id": ID, "level": {"type": "integer"},
                                                     "reason": {"type": "string"},
                                                     "floor": {"type": "string", "description":
                                                               "Hardest thing they reliably got right."},
                                                     "ceiling": {"type": "string", "description":
                                                                 "Easiest thing they got wrong or did not know."}},
                                                    ["subskill_id", "level"])}},
         ["course_id", "levels"])),
    ("set_level", Store.set_level,
     "Change a subskill's level. Raises go one level at a time and need 2 correct checks since the last "
     "level change; levels 4 and 5 also need an unprompted one. Lowering is always allowed.",
     obj({"subskill_id": ID, "level": {"type": "integer"}, "reason": {"type": "string"}},
         ["subskill_id", "level", "reason"])),
    ("add_misconception", Store.add_misconception,
     "Record a misconception the learner showed, so later sessions target it.",
     obj({"subskill_id": ID, "text": {"type": "string"}}, ["subskill_id", "text"])),
    ("resolve_misconception", Store.resolve_misconception,
     "Mark a misconception repaired, after the learner has shown the correct idea unprompted.",
     obj({"misconception_id": ID, "resolution": {"type": "string"}}, ["misconception_id", "resolution"])),
    ("due_reviews", Store.due_reviews,
     "Subskills due for spaced review, for one course or across all active courses.",
     obj({"course_id": ID})),
    ("complete_course", Store.complete_course,
     "Mark a course mastered. Refused unless every subskill is at target and the final assessment passed.",
     obj({"course_id": ID}, ["course_id"])),
    ("raise_target", Store.raise_target,
     "Raise a course's target level (e.g. 4 to 5) when the learner chooses to go further. Reopens a "
     "completed course so tutoring can continue toward the new target.",
     obj({"course_id": ID, "target_level": {"type": "integer", "enum": [4, 5]}},
         ["course_id", "target_level"])),
    ("archive_course", Store.archive_course,
     "Archive a course the learner has abandoned.",
     obj({"course_id": ID}, ["course_id"])),
]
TOOL_INDEX = {name: fn for name, fn, _, _ in TOOLS}

INSTRUCTIONS = (
    "Persistent learner store for the tutor skill. Every key point must cite a verified source. "
    "Use it only while tutoring: load state with "
    "list_courses/start_session, record every taught key point and answered question as it happens, and "
    "close the session with end_session. Level raises are refused without recorded evidence."
)


# --------------------------------------------------------------------------- MCP


def call_tool(store, name, arguments):
    fn = TOOL_INDEX.get(name)
    if fn is None:
        return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}
    try:
        result = fn(store, arguments or {})
        store.db.commit()
    except ToolError as exc:
        store.db.rollback()
        return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
    except Exception as exc:  # keep the server alive; report the fault
        store.db.rollback()
        return {"content": [{"type": "text", "text": f"Internal error: {type(exc).__name__}: {exc}"}],
                "isError": True}
    content = []
    if "_map" in result:
        content.append({"type": "text", "text": result.pop("_map")})
    if result:
        content.append({"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)})
    return {"content": content}


def handle(store, msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method = msg.get("method")
    msg_id = msg.get("id")
    is_request = "id" in msg
    params = msg.get("params") or {}

    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, _, d, s in TOOLS]}
    elif method == "tools/call":
        result = call_tool(store, params.get("name"), params.get("arguments"))
    elif not is_request:
        return None  # notifications (initialized, cancelled, ...) need no reply
    else:
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    if not is_request:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    store = Store(default_db_path())
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if isinstance(msg, list):
                replies = [r for r in (handle(store, m) for m in msg) if r is not None]
                reply = replies or None
            else:
                reply = handle(store, msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
