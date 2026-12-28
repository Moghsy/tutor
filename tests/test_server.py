"""End-to-end tests: drive tutor_store.py over stdio MCP, as an agent would.

Run: python3 -m unittest discover -s tests
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

SOURCE = {"ref": "pg-docs", "title": "PostgreSQL docs: Joined Tables", "kind": "official-docs",
          "locator": "https://www.postgresql.org/docs/current/queries-table-expressions.html"}
SERVER = os.path.join(os.path.dirname(__file__), "..", "server", "tutor_store.py")


class Client:
    def __init__(self, db_path):
        env = dict(os.environ, TUTOR_DB=db_path)
        self.proc = subprocess.Popen(
            [sys.executable, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=env, text=True, encoding="utf-8",
        )
        self.next_id = 0

    def rpc(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self.next_id += 1
            msg["id"] = self.next_id
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        return json.loads(self.proc.stdout.readline())

    def call(self, name, **arguments):
        reply = self.rpc("tools/call", {"name": name, "arguments": arguments})
        result = reply["result"]
        texts = [c["text"] for c in result["content"]]
        data = {}
        for t in texts:
            try:
                data = json.loads(t)
            except json.JSONDecodeError:
                data.setdefault("_text", t)
        if not result.get("isError"):
            maps = [t for t in texts if t.startswith("Topic:")]
            if maps:
                data["_map"] = maps[0]
        return result.get("isError", False), data, texts

    def ok(self, name, **arguments):
        err, data, texts = self.call(name, **arguments)
        if err:
            raise AssertionError(f"{name} failed: {texts}")
        return data

    def close(self):
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.wait(timeout=5)


class TutorStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "sub", "tutor.db")
        self.c = Client(self.db)
        init = self.c.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "0"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "tutor-store")
        self.assertIsNone(self.c.rpc("notifications/initialized", notify=True))

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def make_course(self):
        kp = lambda text: {"text": text, "source": "pg-docs", "detail": "7.2.1.1 Joined Tables"}
        data = self.c.ok(
            "create_course", topic="SQL joins", goal="write joins confidently",
            sources=[SOURCE],
            subskills=[
                {"name": "Inner join", "key_points": [kp("matches rows on a predicate"), kp("drops non-matches")]},
                {"name": "Outer joins", "key_points": [kp("left keeps all left rows"), kp("nulls fill gaps")]},
            ],
        )
        subs = data["state"]["subskills"]
        return data["state"]["course"]["id"], subs

    def test_tools_list(self):
        names = {t["name"] for t in self.c.rpc("tools/list")["result"]["tools"]}
        self.assertTrue({"create_course", "record_check", "set_level", "start_session"} <= names)
        self.assertIn("error", self.c.rpc("no/such/method"))

    def test_full_flow(self):
        course_id, subs = self.make_course()
        inner, outer = subs
        session = self.c.ok("start_session", course_id=course_id, agent="test")
        sid = session["session_id"]
        self.assertEqual(session["next_step"], "run the placement diagnostic, then call place_levels")

        # Placement is refused without a diagnostic.
        err, _, texts = self.c.call("place_levels", course_id=course_id,
                                    levels=[{"subskill_id": inner["id"], "level": 2}])
        self.assertTrue(err and "diagnostic" in texts[0])
        self.c.ok("record_check", session_id=sid, key_point_id=inner["key_points"][0]["id"],
                  kind="diagnostic", result="partial", question="What does INNER JOIN return?")
        placed = self.c.ok("place_levels", course_id=course_id,
                           levels=[{"subskill_id": inner["id"], "level": 3}])
        self.assertEqual(placed["state"]["course"]["status"], "active")
        self.assertIn("<- current focus", placed["_map"])

        # Teach then check: a prompted check alone is not enough to reach level 4.
        kp = inner["key_points"][0]["id"]
        self.c.ok("mark_taught", key_point_ids=[kp])
        r = self.c.ok("record_check", session_id=sid, key_point_id=kp, kind="check",
                      result="correct", question="q1")
        self.assertEqual(r["key_point_status"], "checked")
        self.assertFalse(r["can_raise_level"])
        err, _, texts = self.c.call("set_level", subskill_id=inner["id"], level=4, reason="did well")
        self.assertTrue(err and "not enough evidence" in texts[0])

        # A recall straight away is not retrieval: the idea is still active.
        r = self.c.ok("record_check", session_id=sid, subskill_id=inner["id"], kind="recall",
                      result="correct", question="q2")
        self.assertFalse(r["counted_as_unprompted"])
        self.assertFalse(r["can_raise_level"])
        # Interleave two checks on other material; now recall counts.
        for q in ("o1", "o2"):
            self.c.ok("record_check", session_id=sid, subskill_id=outer["id"], kind="check",
                      result="correct", question=q)
        r = self.c.ok("record_check", session_id=sid, subskill_id=inner["id"], kind="recall",
                      result="correct", question="q2b")
        self.assertTrue(r["counted_as_unprompted"])
        self.assertTrue(r["can_raise_level"])
        # Skipping levels is refused; one step is accepted.
        err, _, _ = self.c.call("set_level", subskill_id=inner["id"], level=5, reason="x")
        self.assertTrue(err)
        self.c.ok("set_level", subskill_id=inner["id"], level=4, reason="recall + check")
        # The evidence was consumed by the raise.
        err, _, _ = self.c.call("set_level", subskill_id=inner["id"], level=5, reason="again")
        self.assertTrue(err)

        # Confident and wrong suggests a misconception; a wrong check un-checks the point.
        r = self.c.ok("record_check", session_id=sid, key_point_id=kp, kind="check",
                      result="wrong", confidence="high", question="q3")
        self.assertEqual(r["key_point_status"], "taught")
        self.assertIn("misconception", r["hint"])
        m = self.c.ok("add_misconception", subskill_id=inner["id"], text="thinks INNER keeps nulls")
        state = self.c.ok("get_course", course_id=course_id)["state"]
        self.assertEqual(len(state["subskills"][0]["open_misconceptions"]), 1)
        self.c.ok("resolve_misconception", misconception_id=m["misconception_id"], resolution="fixed")

        # Wrong answer makes the subskill due now; lowering is always allowed.
        self.assertEqual(len(self.c.ok("due_reviews", course_id=course_id)["due"]), 1)
        self.c.ok("set_level", subskill_id=inner["id"], level=1, reason="failed")

        # Completion is refused until targets and finals are met.
        err, _, texts = self.c.call("complete_course", course_id=course_id)
        self.assertTrue(err and "target" in texts[0])

        ended = self.c.ok("end_session", session_id=sid, summary="covered inner join basics")
        self.assertEqual(ended["ended"], sid)
        resumed = self.c.ok("start_session", course_id=course_id, agent="codex")
        self.assertEqual(resumed["previous_sessions"][0]["summary"], "covered inner join basics")
        courses = self.c.ok("list_courses")["courses"]
        self.assertEqual(courses[0]["topic"], "SQL joins")

    def test_levels_up_to_three_need_only_two_correct_checks(self):
        course_id, subs = self.make_course()
        sid = self.c.ok("start_session", course_id=course_id)["session_id"]
        s = subs[0]["id"]
        self.c.ok("record_check", session_id=sid, subskill_id=s, kind="diagnostic",
                  result="partial", question="d")
        self.c.ok("place_levels", course_id=course_id, levels=[{"subskill_id": s, "level": 0}])

        def check(question):
            return self.c.ok("record_check", session_id=sid, subskill_id=s, kind="check",
                             result="correct", question=question)

        for level in (1, 2, 3):
            self.assertFalse(check(f"{level}a")["can_raise_level"])
            self.assertTrue(check(f"{level}b")["can_raise_level"])
            self.c.ok("set_level", subskill_id=s, level=level, reason="two checks")
        # Level 4 means independence: prompted checks alone no longer suffice.
        check("4a")
        r = check("4b")
        self.assertFalse(r["can_raise_level"])
        self.assertEqual(len(r["missing_to_raise"]), 1)
        self.assertIn("unprompted", r["missing_to_raise"][0])
        err, _, _ = self.c.call("set_level", subskill_id=s, level=4, reason="x")
        self.assertTrue(err)
        r = self.c.ok("record_check", session_id=sid, subskill_id=s, kind="pressure",
                      result="correct", question="4c")
        self.assertTrue(r["can_raise_level"])

    def test_level_five_needs_edge_and_teachback(self):
        course_id, subs = self.make_course()
        sid = self.c.ok("start_session", course_id=course_id)["session_id"]
        s = subs[0]["id"]
        self.c.ok("record_check", session_id=sid, subskill_id=s, kind="diagnostic",
                  result="correct", question="d")
        self.c.ok("place_levels", course_id=course_id, levels=[{"subskill_id": s, "level": 4}])
        for kind in ("recall", "review"):
            r = self.c.ok("record_check", session_id=sid, subskill_id=s, kind=kind,
                          result="correct", question=kind)
        self.assertFalse(r["can_raise_level"])
        self.assertTrue(any("teachback" in m for m in r["missing_to_raise"]))
        self.c.ok("record_check", session_id=sid, subskill_id=s, kind="edge", result="correct", question="e")
        r = self.c.ok("record_check", session_id=sid, subskill_id=s, kind="teachback",
                      result="correct", question="t")
        self.assertTrue(r["can_raise_level"])
        self.c.ok("set_level", subskill_id=s, level=5, reason="edge + teachback")

    def test_completion(self):
        course_id, subs = self.make_course()
        sid = self.c.ok("start_session", course_id=course_id)["session_id"]
        self.c.ok("record_check", session_id=sid, subskill_id=subs[0]["id"], kind="diagnostic",
                  result="correct", question="d")
        self.c.ok("place_levels", course_id=course_id,
                  levels=[{"subskill_id": s["id"], "level": 4} for s in subs])
        for s in subs:
            self.c.ok("record_check", session_id=sid, subskill_id=s["id"], kind="final",
                      result="correct", question="f")
        err, _, texts = self.c.call("complete_course", course_id=course_id)
        self.assertTrue(err and "integrative" in texts[0])
        self.c.ok("record_check", session_id=sid, course_id=course_id, kind="final",
                  result="correct", question="integrative")
        done = self.c.ok("complete_course", course_id=course_id)
        self.assertEqual(done["completed"], course_id)

        # The learner chooses to continue to level 5: the course reopens.
        err, _, texts = self.c.call("raise_target", course_id=course_id, target_level=4)
        self.assertTrue(err and "only be raised" in texts[0])
        raised = self.c.ok("raise_target", course_id=course_id, target_level=5)
        self.assertTrue(raised["reopened"])
        self.assertIn("target 5/5, active", raised["_map"])
        self.c.ok("start_session", course_id=course_id)
        err, _, texts = self.c.call("complete_course", course_id=course_id)
        self.assertTrue(err and "target 5" in texts[0])

    def test_spacing_grows_only_across_real_gaps(self):
        course_id, subs = self.make_course()
        s = subs[0]["id"]
        r1 = self.c.ok("record_check", subskill_id=s, kind="diagnostic", result="correct", question="a")
        r2 = self.c.ok("record_check", subskill_id=s, kind="check", result="correct", question="b")
        self.assertEqual(r1["next_review_at"][:10], r2["next_review_at"][:10])  # still ~1 day
        # Pretend the last test was 3 days ago: the interval should now stretch to 2.5 days.
        old = (datetime.now(timezone.utc) - timedelta(days=3)).replace(microsecond=0).isoformat()
        con = sqlite3.connect(self.db)
        con.execute("UPDATE subskills SET last_tested_at = ? WHERE id = ?", (old, s))
        con.commit()
        con.close()
        r3 = self.c.ok("record_check", subskill_id=s, kind="review", result="correct", question="c")
        gap = datetime.fromisoformat(r3["next_review_at"]) - datetime.now(timezone.utc)
        self.assertGreater(gap, timedelta(days=2.4))

    def active_course(self):
        course_id, subs = self.make_course()
        sid = self.c.ok("start_session", course_id=course_id)["session_id"]
        self.c.ok("record_check", session_id=sid, subskill_id=subs[0]["id"], kind="diagnostic",
                  result="partial", question="d")
        self.c.ok("place_levels", course_id=course_id, levels=[
            {"subskill_id": subs[0]["id"], "level": 2, "floor": "knows SELECT",
             "ceiling": "cannot predict join row counts"}])
        return course_id, subs, sid

    def test_prediction_is_never_evidence(self):
        course_id, subs, sid = self.active_course()
        kp = subs[0]["key_points"][0]["id"]
        r = self.c.ok("record_check", session_id=sid, key_point_id=kp, kind="predict",
                      result="correct", question="guess what happens next")
        self.assertFalse(r["counts_as_evidence"])
        self.assertIn("resolving", r["hint"])
        state = self.c.ok("get_course", course_id=course_id)["state"]
        sub = state["subskills"][0]
        self.assertEqual(sub["evidence_since_last_level_change"]["correct"], 0)
        self.assertEqual(sub["key_points"][0]["status"], "new")

    def test_low_confidence_correct_is_fragile(self):
        course_id, subs, sid = self.active_course()
        kp = subs[0]["key_points"][0]["id"]
        r = self.c.ok("record_check", session_id=sid, key_point_id=kp, kind="check",
                      result="correct", confidence="low", question="q")
        self.assertFalse(r["counts_as_evidence"])
        self.assertNotEqual(r["key_point_status"], "checked")
        self.assertEqual(r["evidence_since_last_level_change"]["fragile_correct_not_counted"], 1)
        self.assertIn("reinforcing", r["hint"])

    def test_dont_know_is_a_gap(self):
        course_id, subs, sid = self.active_course()
        err, _, texts = self.c.call("record_check", session_id=sid, subskill_id=subs[0]["id"],
                                    kind="check", result="dont_know", confidence="high", question="q")
        self.assertTrue(err and "no confidence" in texts[0])
        r = self.c.ok("record_check", session_id=sid, subskill_id=subs[0]["id"], kind="check",
                      result="dont_know", question="q")
        self.assertIn("gap", r["hint"])
        self.assertEqual(r["evidence_since_last_level_change"]["dont_know"], 1)

    def test_placement_bounds_are_kept(self):
        course_id, _, _ = self.active_course()
        sub = self.c.ok("get_course", course_id=course_id)["state"]["subskills"][0]
        self.assertEqual(sub["placement"], {"floor": "knows SELECT",
                                            "ceiling": "cannot predict join row counts"})

    def test_migrates_an_old_database(self):
        old = os.path.join(self.tmp.name, "old.db")
        con = sqlite3.connect(old)
        con.executescript(
            "CREATE TABLE subskills (id INTEGER PRIMARY KEY, course_id INTEGER, name TEXT, branch TEXT,"
            " ord INTEGER, level INTEGER DEFAULT 0, evidence_from_check_id INTEGER DEFAULT 0,"
            " level_changed_at TEXT, last_tested_at TEXT, review_interval_days REAL DEFAULT 0,"
            " next_review_at TEXT);"
            "CREATE TABLE checks (id INTEGER PRIMARY KEY, course_id INTEGER, session_id INTEGER,"
            " subskill_id INTEGER, key_point_id INTEGER, kind TEXT, result TEXT, confidence TEXT,"
            " question TEXT, answer_note TEXT, created_at TEXT);"
            "INSERT INTO checks (course_id, kind, result, question, created_at)"
            " VALUES (1, 'recall', 'correct', 'q', '2026-01-01T00:00:00+00:00');")
        con.commit()
        con.close()
        sys.path.insert(0, os.path.dirname(SERVER))
        import tutor_store
        store = tutor_store.Store(old)
        row = store.db.execute("SELECT unprompted, counts_as_evidence FROM checks").fetchone()
        self.assertEqual((row[0], row[1]), (1, 1))
        cols = {r[1] for r in store.db.execute("PRAGMA table_info(subskills)")}
        self.assertIn("placement_floor", cols)
        store.db.close()

    def test_courses_must_be_grounded(self):
        err, _, texts = self.c.call("create_course", topic="T", sources=[],
                                    subskills=[{"name": "A", "key_points": [{"text": "x", "source": "s"}]}])
        self.assertTrue(err and "verified source" in texts[0])
        err, _, texts = self.c.call("create_course", topic="T", sources=[SOURCE],
                                    subskills=[{"name": "A", "key_points": ["uncited claim"]}])
        self.assertTrue(err and "cites the source" in texts[0])
        err, _, texts = self.c.call("create_course", topic="T", sources=[SOURCE],
                                    subskills=[{"name": "A", "key_points": [{"text": "x", "source": "nope"}]}])
        self.assertTrue(err and "unknown source ref" in texts[0])
        # Nothing half-created after a refusal.
        self.assertEqual(self.c.ok("list_courses")["courses"], [])

    def test_code_is_a_source(self):
        code = {"ref": "code-registry", "title": "ProviderRegistry.resolve", "kind": "source-code",
                "locator": "src/payments/registry.ts:12-30@a1b2c3d"}
        data = self.c.ok("create_course", topic="Checkout flow", goal="add a provider independently",
                         sources=[code], subskills=[{"name": "Provider registry", "key_points": [
                             {"text": "providers are looked up by config key", "source": "code-registry",
                              "detail": "ProviderRegistry.resolve"}]}])
        state = data["state"]
        self.assertEqual(state["sources"][0]["kind"], "source-code")
        self.assertEqual(state["subskills"][0]["key_points"][0]["source"], "code-registry")

    def test_sources_and_corrections(self):
        course_id, subs = self.make_course()
        state = self.c.ok("get_course", course_id=course_id)["state"]
        self.assertEqual(state["sources"][0]["ref"], "pg-docs")
        self.assertEqual(state["subskills"][0]["key_points"][0]["source"], "pg-docs")
        self.c.ok("add_sources", course_id=course_id, sources=[
            {"ref": "sql-std", "title": "ISO/IEC 9075-2", "locator": "ISO/IEC 9075-2:2023 7.10", "kind": "standard"}])
        err, _, texts = self.c.call("add_sources", course_id=course_id, sources=[SOURCE])
        self.assertTrue(err and "already exists" in texts[0])
        kp = subs[0]["key_points"][0]["id"]
        r = self.c.ok("cite_key_point", key_point_id=kp, source="sql-std", detail="7.10",
                      text="returns rows where the join predicate is true")
        self.assertTrue(r["corrected_text"])
        kp_state = self.c.ok("get_course", course_id=course_id)["state"]["subskills"][0]["key_points"][0]
        self.assertEqual((kp_state["source"], kp_state["text"]),
                         ("sql-std", "returns rows where the join predicate is true"))
        new = self.c.ok("add_to_curriculum", course_id=course_id, key_points=[
            {"subskill_id": subs[0]["id"], "text": "ON vs WHERE", "source": "pg-docs"}])
        self.assertEqual(len(new["state"]["subskills"][0]["key_points"]), 3)

    def test_uncited_legacy_point_cannot_be_taught(self):
        course_id, subs = self.make_course()
        kp = subs[0]["key_points"][0]["id"]
        con = sqlite3.connect(self.db)
        con.execute("UPDATE key_points SET source_id = NULL WHERE id = ?", (kp,))
        con.commit()
        con.close()
        err, _, texts = self.c.call("mark_taught", key_point_ids=[kp])
        self.assertTrue(err and "cites no source" in texts[0])
        self.c.ok("cite_key_point", key_point_id=kp, source="pg-docs")
        self.c.ok("mark_taught", key_point_ids=[kp])

    def test_session_card_candidates(self):
        course_id, subs, sid = self.active_course()
        taught, checked, untouched = (subs[0]["key_points"][0]["id"], subs[0]["key_points"][1]["id"],
                                      subs[1]["key_points"][0]["id"])
        self.c.ok("mark_taught", key_point_ids=[taught])
        self.c.ok("record_check", session_id=sid, key_point_id=checked, kind="check", result="correct",
                  question="q")
        self.c.ok("add_misconception", subskill_id=subs[0]["id"], text="thinks INNER keeps nulls")
        ended = self.c.ok("end_session", session_id=sid, summary="s")
        ids = [c["key_point_id"] for c in ended["card_candidates"]]
        self.assertEqual(ids, [taught, checked])
        self.assertNotIn(untouched, ids)
        self.assertEqual(ended["suggested_deck"], "Tutor::SQL joins")
        first = ended["card_candidates"][0]
        self.assertEqual(first["source"]["ref"], "pg-docs")
        self.assertEqual(first["session_misconceptions"][0]["text"], "thinks INNER keeps nulls")
        self.c.ok("mark_carded", key_point_ids=[taught, checked], deck="Tutor::SQL joins")
        sid2 = self.c.ok("start_session", course_id=course_id)["session_id"]
        self.c.ok("record_check", session_id=sid2, key_point_id=taught, kind="recall", result="correct",
                  question="q2")
        self.assertEqual(self.c.ok("end_session", session_id=sid2, summary="s2")["card_candidates"], [])

    def test_bad_input_is_reported_not_fatal(self):
        err, _, texts = self.c.call("record_check", kind="nonsense", result="correct", question="q")
        self.assertTrue(err and "kind" in texts[0])
        err, _, _ = self.c.call("get_course", course_id=999)
        self.assertTrue(err)
        self.assertEqual(self.c.rpc("ping")["result"], {})  # server still alive


if __name__ == "__main__":
    unittest.main()
