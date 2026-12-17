"""Antigravity transcript completion, durable catch-up and archive reconciliation."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mac_cli.agy import Turn, capture_completed, parse_time, read_turns  # noqa: E402
from mac_cli.agy_reconcile import archive_origins, plan  # noqa: E402
from mac_cli.client import HakimiMemoryClient  # noqa: E402
from mac_cli.config import ClientConfig  # noqa: E402
from mac_cli.local_store import CONTEXT_SAFETY_HEADER  # noqa: E402


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "brain/abc/.system_generated/logs/transcript.jsonl"
        self.path.parent.mkdir(parents=True)
        self.cfg = ClientConfig(
            mode="unified",
            cache_dir=self.root / "cache",
            agy_capture_from="2026-10-01T00:00:00Z",
            agy_capture_all_models=True,
            lan_url="",
            mesh_url="",
            https_url="",
        )
        self.client = HakimiMemoryClient(self.cfg)

    def append(self, idx, kind, content, **extra):
        obj = dict(
            type=kind,
            status="DONE",
            step_index=idx,
            content=content,
            created_at=f"2026-11-20T12:01:{idx:02}.1234567Z",
        )
        obj.update(extra)
        with self.path.open("a") as f:
            f.write(json.dumps(obj) + "\n")

    def capture(self, **kwargs):
        return capture_completed(
            self.cfg,
            self.path,
            "abc",
            "gemini",
            aborted=kwargs.get("aborted", False),
            dry_run=kwargs.get("dry_run", False),
        )

    def test_final_reply_and_replay(self):
        self.append(0, "USER_INPUT", "<USER_REQUEST>hello</USER_REQUEST> host data")
        self.append(1, "PLANNER_RESPONSE", "first", model="claude-opus")
        self.assertEqual(self.capture(dry_run=True)["completed"], 1)
        self.assertFalse(self.client.outbox.pending_events())
        self.assertEqual(self.capture()["queued"], 1)
        self.append(2, "SYSTEM_MESSAGE", "system")
        self.append(3, "PLANNER_RESPONSE", "final", thinking="internal")
        self.assertEqual(self.capture()["queued"], 1)
        self.assertEqual(self.capture()["queued"], 0)
        a, b = self.client.outbox.pending_events()
        self.assertEqual(b["metadata"]["previous_event_id"], a["id"])
        self.assertEqual(b["dialogue"], {"user": "hello", "assistant": "final"})
        self.assertNotIn("internal", json.dumps(b))
        self.assertNotEqual(a["id"], b["id"])
        self.client.outbox.mark_sent([a["dedupe_key"], b["dedupe_key"]])
        with patch("mac_cli.local_store.time.time", return_value=5e9):
            self.assertEqual(self.client.outbox.prune_sent(), 2)
        self.assertEqual(self.capture()["queued"], 0)

    def test_previous_user_step_stops_at_incomplete_turn(self):
        self.append(0, "USER_INPUT", "任务说明")
        self.append(1, "PLANNER_RESPONSE", "方案")
        self.append(2, "USER_INPUT", "继续吧")
        self.append(3, "PLANNER_RESPONSE", "进展")
        self.append(4, "USER_INPUT", "中断")
        self.append(5, "CANCELED", "")
        self.append(6, "USER_INPUT", "继续")
        self.append(7, "PLANNER_RESPONSE", "结果")
        self.capture()
        steps = {
            x["metadata"]["user_step"]: x["metadata"]["previous_user_step"]
            for x in self.client.outbox.pending_events()
        }
        self.assertEqual(steps, {0: -1, 2: 0, 6: -1})

    def test_cancel_tool_abort_and_retry(self):
        self.append(0, "USER_INPUT", "cancel")
        self.append(1, "PLANNER_RESPONSE", "visible")
        self.capture(aborted=True)
        self.append(2, "USER_INPUT", "unfinished")
        self.append(3, "PLANNER_RESPONSE", "mid")
        self.append(4, "PLANNER_RESPONSE", "working", tool_calls=[{"id": "one"}])
        self.append(5, "USER_INPUT", "third")
        self.append(6, "PLANNER_RESPONSE", "partial", status="CANCELED")
        self.append(7, "USER_INPUT", "fourth")
        self.append(8, "PLANNER_RESPONSE", "end")
        self.append(9, "USER_INPUT", "fifth")
        self.append(10, "PLANNER_RESPONSE", "finished")
        self.assertEqual(self.capture()["queued"], 2)
        self.assertEqual(
            [e["metadata"]["user_step"] for e in self.client.outbox.pending_events()], [7, 9]
        )

    def test_truncated_and_version_gate(self):
        self.append(0, "USER_INPUT", "question")
        self.append(1, "PLANNER_RESPONSE", "reply", model="claude-opus")
        full = self.path.with_name("transcript_full.jsonl")
        full.write_bytes(self.path.read_bytes())
        self.path.unlink()
        self.append(0, "USER_INPUT", "question")
        self.append(1, "PLANNER_RESPONSE", "rep", truncated_fields=["content"])
        self.cfg.agy_capture_all_models = False
        self.assertEqual(self.capture(dry_run=True)["completed"], 0)
        self.cfg.agy_capture_all_models = True
        self.assertEqual(self.capture()["queued"], 1)
        self.assertEqual(self.client.outbox.pending_events()[0]["dialogue"]["assistant"], "reply")
        self.append(2, "USER_INPUT", "new")
        self.append(3, "PLANNER_RESPONSE", "[MEMORY_KEEPER_ARCHIVE_DONE:batch_test]")
        self.assertEqual(self.capture()["queued"], 0)
        self.cfg.agy_capture_from = "2026-12-01T00:00:00+08:00"
        self.assertEqual(self.capture(dry_run=True)["completed"], 0)

    def test_reconcile_only_main_and_exact_hash(self):
        self.append(0, "USER_INPUT", "question")
        self.append(1, "PLANNER_RESPONSE", "answer")
        with sqlite3.connect(self.root / "conversation_summaries.db") as c:
            c.execute(
                "CREATE TABLE conversation_summaries(conversation_id, "
                "parent_conversation_id,nesting_depth,agent_name,step_count)"
            )
            c.executemany(
                "INSERT INTO conversation_summaries VALUES(?,?,?,?,?)",
                [("abc", "", 0, "", 2), ("child", "abc", 1, "agent", 2)],
            )
        profiles = [(self.root, "antigravity_cloud")]
        turn = read_turns(self.path, "abc", [])[0]
        known = {turn.key: ("old", 1795176070, "oldhash")}
        events, _ = plan(profiles, self.cfg, known)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["metadata"]["previous_event_id"], "old")
        self.assertEqual(events[0]["source_client"], "antigravity_cloud")
        ts = int(parse_time(turn.stamp).timestamp())
        known["other"] = ("fork", ts, turn.digest)
        self.assertEqual(plan(profiles, self.cfg, known)[0], [])

    def test_archive_identifies_only_original_user_steps_and_no_internal_profiles(self):
        public, internal, child, live = [f"01234567-abcd-4321-aa32-{i:012d}" for i in range(4)]
        with sqlite3.connect(self.root / "conversation_summaries.db") as c:
            c.execute(
                "CREATE TABLE conversation_summaries(conversation_id, "
                "parent_conversation_id,nesting_depth,agent_name,step_count)"
            )
            c.execute(
                "INSERT INTO conversation_summaries VALUES(?, ?, 1, 'agent', 2)", (child, public)
            )
        # Explicit child membership and authoritative transcripts override stale cache records.
        log = self.root / "brain" / live / ".system_generated/logs/transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("")
        meta = {cid: {"is_internal": cid == internal} for cid in (public, internal, child, live)}
        (self.root / "cache/conversation_metadata.json").write_text(
            json.dumps({"conversations": meta})
        )
        rows = []
        for cid, step in [
            (public, 0),
            (public, 3),
            (public, 8),
            (internal, 1),
            (child, 0),
            (live, 0),
        ]:
            user = f"任务 {step}"
            turn = Turn(cid, "", step, 0, user, "结果")
            rows.append(
                {
                    "id": "mem_" + turn.key[:32],
                    "timestamp": "2026-11-12 12:00:00",
                    "source_key": turn.key,
                    "dialogue": {"user": user, "assistant": "结果"},
                    "verbatim": f'BOISER: "{user}"\n哈基米: "结果"',
                }
            )
        rows[1]["verbatim"] = "altered"
        (self.root / "short_term_memory.json").write_text(json.dumps(rows))
        records = list(
            archive_origins(
                [(self.root, "antigravity_mac")],
                self.root,
                ZoneInfo("Asia/Shanghai"),
                [],
                step_limit=10,
            )
        )
        self.assertEqual(
            [(x["user_step"], x["previous_user_step"]) for x in records], [(0, -1), (8, 3)]
        )
        self.assertTrue(all(x["conversation_id"] == public and x["archive_only"] for x in records))
        self.assertTrue(all("assistant_step" not in x and "dialogue" not in x for x in records))

    def test_context_includes_archived_without_overwriting_originals(self):
        self.cfg.compact_history = True
        self.cfg.inject_recent = 40
        long_text = "<hidden>" + "长回复" * 1650 + "最后结论"
        events = [
            {
                "id": f"mem_{i}",
                "archive_state": "archived" if i < 25 else "active",
                "timestamp_utc": f"2026-12-01T10:{i:02}:00Z",
                "dialogue": {"user": f"提问 {i}", "assistant": long_text},
            }
            for i in range(40)
        ]
        link = {"previous_event_ids": ["mem_38"], "excerpt": "前文用户：灯塔照明方案"}
        events[-1]["event_context"] = link
        self.client.cache.apply_hot_cache_payload(
            {
                "recent_episodes": [
                    {
                        "id": "covered",
                        "end_ts": 4,
                        "overview": "已覆盖",
                        "evidence_event_ids": ["mem_1"],
                    },
                    {"id": "latest", "end_ts": 3, "overview": "天气"},
                    {"id": "topical", "end_ts": 1, "overview": "相机运动与镜头焦距"},
                ],
                "recent_facts": [
                    {
                        "id": "om_cam",
                        "source": "antigravity_mac",
                        "category": "fact",
                        "topic": "镜头参数",
                        "text": "相机运动与镜头焦距方案已确认。",
                        "tags": ["video"],
                        "entities": ["VGGT"],
                        "evidence_event_ids": ["mem_1"],
                        "heat": 3,
                        "updated_at": 100.0,
                    }
                ],
            }
        )
        route = SimpleNamespace(name="lan", tier=1)
        current = {"recent": events[-2:], "total_active": 15, "notebook": "常青记忆"}

        def fetch(method, endpoint, **kwargs):
            if endpoint == "/v1/session-context":
                return current, route
            if endpoint == "/v1/events" and kwargs["query"]["archive_state"] == "all":
                return {"items": events[::-1]}, route
            raise AssertionError(endpoint)

        with patch.object(self.client.router, "request_json", side_effect=fetch):
            text, status = self.client.session_start_context(context_hint="相机运动")
        ctx = json.loads(text[len(CONTEXT_SAFETY_HEADER) :])
        self.assertFalse(status["offline"])
        self.assertLessEqual(len(text), self.cfg.max_context_chars)
        self.assertNotIn("<hidden>", text)
        self.assertEqual(len(ctx["recent"]), 40)
        self.assertEqual(ctx["recent"][-1]["event_context"], link)
        self.assertEqual(self.client.cache.search("灯塔照明")[0]["event_context"], link)
        self.assertEqual(self.client.cache.get_evidence(["mem_39"])[0]["event_context"], link)
        self.assertEqual(self.client.cache.list_recent(limit=1)[0]["event_context"], link)
        self.assertNotIn("archive_hints", ctx)
        self.assertIn("memory_read_conversation", ctx["history_notice"])
        self.assertIn("memory_review_conversation", ctx["history_notice"])
        self.assertEqual(self.client.cache.stats()["recent_episodes"], 0)
        self.assertEqual(self.client.cache.stats()["recent_facts"], 1)
        fact_hits = self.client.cache.search("镜头焦距")
        self.assertEqual([h["id"] for h in fact_hits], ["om_cam"])
        self.assertEqual(fact_hits[0]["layer"], "facts")
        self.assertEqual(ctx["omitted"], 0)
        self.assertTrue(ctx["recent"][0]["context_excerpt_only"])
        self.assertTrue(ctx["recent"][0]["dialogue"]["assistant"].endswith("最后结论"))
        cache = self.client.cache.get_evidence(["mem_0"])[0]
        self.assertEqual(cache["dialogue"]["assistant"], long_text)
        offline, status = self.client.session_start_context()
        self.assertTrue(status["offline"])
        self.assertEqual(len(json.loads(offline[len(CONTEXT_SAFETY_HEADER) :])["recent"]), 40)
        with patch.object(
            self.client.router, "request_json", side_effect=[(current, route), TimeoutError()]
        ):
            _, status = self.client.session_start_context()
        self.assertFalse(status["offline"])


if __name__ == "__main__":
    unittest.main()
