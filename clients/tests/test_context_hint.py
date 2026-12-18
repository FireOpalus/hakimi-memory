"""End-to-end tests for SessionStart context_hint across client, local_store, and CLI.

Compatible with both macOS system Python 3.9 (`python3 -m unittest`) and
Python 3.12 (`uv run pytest clients/tests/test_context_hint.py`).
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

CLIENTS_ROOT = Path(__file__).resolve().parents[1]
if str(CLIENTS_ROOT) not in sys.path:
    sys.path.insert(0, str(CLIENTS_ROOT))

from antigravity_cloud.cloud_boot import CloudMemoryClient  # noqa: E402
from mac_cli import cli as mac_cli_main  # noqa: E402
from mac_cli.client import HakimiMemoryClient  # noqa: E402
from mac_cli.config import ClientConfig  # noqa: E402
from mac_cli.local_store import (  # noqa: E402
    CONTEXT_SAFETY_HEADER,
    HotCacheStore,
    render_session_context,
)
from mac_cli.router import HttpError  # noqa: E402


def _decode_rendered(rendered: str) -> dict[str, Any]:
    assert rendered.startswith(CONTEXT_SAFETY_HEADER)
    raw_json = rendered[len(CONTEXT_SAFETY_HEADER) :]
    return json.loads(raw_json)


class ContextHintOnlineAndRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cfg = ClientConfig(
            mode="unified",
            cache_dir=self.tmp_path / "cache",
            lan_url="http://127.0.0.1:9",
            mesh_url="",
            https_url="",
        )
        self.client = HakimiMemoryClient(self.cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_online_omits_query_when_hint_empty_or_whitespace(self) -> None:
        seen_queries: list[dict[str, Any]] = []
        route = SimpleNamespace(name="lan", tier=1)

        def fake_request(method: str, path: str, **kwargs: Any) -> tuple[dict[str, Any], Any]:
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/v1/session-context")
            seen_queries.append(dict(kwargs.get("query") or {}))
            return {
                "storage": "hakimi-memory",
                "cursor": 7,
                "notebook": "常青小本本",
                "notebook_truncated": False,
                "recent": [],
                "recalled_facts": [],
                "recalled_events": [],
                "total_active": 0,
            }, route

        with patch.object(self.client.router, "request_json", side_effect=fake_request):
            rendered_default, meta_default = self.client.session_start_context()
            rendered_blank, _ = self.client.session_start_context(context_hint="   \n\t  ")

        self.assertFalse(meta_default["offline"])
        self.assertEqual(len(seen_queries), 2)
        self.assertNotIn("query", seen_queries[0])
        self.assertNotIn("query", seen_queries[1])
        self.assertNotIn("query_embed_timeout_ms", seen_queries[0])
        self.assertNotIn("query_embed_timeout_ms", seen_queries[1])
        payload_default = _decode_rendered(rendered_default)
        payload_blank = _decode_rendered(rendered_blank)
        self.assertNotIn("recalled_facts", payload_default)
        self.assertNotIn("recalled_events", payload_default)
        self.assertNotIn("recalled_facts", payload_blank)
        self.assertNotIn("recalled_events", payload_blank)

    def test_online_forwards_normalized_capped_query_and_renders_recalled_items(self) -> None:
        seen_queries: list[dict[str, Any]] = []
        route = SimpleNamespace(name="lan", tier=1)

        server_response = {
            "storage": "hakimi-memory",
            "cursor": 42,
            "notebook": "# 小本本\n称呼 BOISER。",
            "notebook_truncated": False,
            "recent": [
                {
                    "id": "mem_recent_1",
                    "source_client": "antigravity_mac",
                    "timestamp": "2026-12-17 10:00:00",
                    "tag": "开发",
                    "dialogue": {"user": "今天改哪里？", "assistant": "修 context_hint。"},
                }
            ],
            "recalled_facts": [
                {
                    "id": "om_vggt",
                    "layer": "facts",
                    "topic": "VGGT 相机参数 <v4>",
                    "text": "相机焦距与姿态追踪方案：" + ("细节" * 200),
                    "score": 0.9123,
                    "entities": ["VGGT"],
                    "evidence_event_ids": ["mem_ev_2"],
                }
            ],
            "recalled_events": [
                {
                    "id": "mem_ev_2",
                    "layer": "events",
                    "text": "BOISER: 确认 <script> 镜头焦距\n哈基米: " + ("方案说明" * 150),
                    "conversation_context": {
                        "id": "conv_cam",
                        "order": "steps",
                        "archive_only": True,
                        "before": [
                            {"id": "mem_ev_0", "user": "太早一轮", "assistant": "不应保留"},
                            {"id": "mem_ev_1", "user": "上一轮 <tag>", "assistant": "准备参数"},
                        ],
                        "after": [
                            {"id": "mem_ev_3", "user": "下一轮跟进", "assistant": "已落地"},
                            {"id": "mem_ev_4", "user": "更晚一轮", "assistant": "不应保留"},
                        ],
                    },
                }
            ],
            "total_active": 1,
        }

        def fake_request(method: str, path: str, **kwargs: Any) -> tuple[dict[str, Any], Any]:
            seen_queries.append(dict(kwargs.get("query") or {}))
            return server_response, route

        messy_hint = "  VGGT   相机运动\n\t焦距  " + ("x" * 600)
        with patch.object(self.client.router, "request_json", side_effect=fake_request):
            rendered, meta = self.client.session_start_context(context_hint=messy_hint)

        self.assertFalse(meta["offline"])
        self.assertEqual(len(seen_queries), 1)
        forwarded_q = seen_queries[0]["query"]
        self.assertTrue(forwarded_q.startswith("VGGT 相机运动 焦距 "))
        self.assertEqual(len(forwarded_q), 500)
        self.assertEqual(seen_queries[0]["query_embed_timeout_ms"], 850)

        # Escaping invariant: zero raw '<' or '>' after safety header
        raw_body = rendered[len(CONTEXT_SAFETY_HEADER) :]
        self.assertNotIn("<", raw_body)
        self.assertNotIn(">", raw_body)
        self.assertIn("\\u003cv4\\u003e", raw_body)
        self.assertIn("\\u003cscript\\u003e", raw_body)
        self.assertIn("\\u003ctag\\u003e", raw_body)

        payload = _decode_rendered(rendered)
        self.assertEqual(len(payload["recalled_facts"]), 1)
        fact = payload["recalled_facts"][0]
        self.assertEqual(set(fact.keys()), {"id", "topic", "text", "score"})
        self.assertEqual(fact["id"], "om_vggt")
        self.assertEqual(fact["topic"], "VGGT 相机参数 <v4>")
        self.assertEqual(len(fact["text"]), 300)
        self.assertEqual(fact["score"], 0.9123)

        self.assertEqual(len(payload["recalled_events"]), 1)
        ev = payload["recalled_events"][0]
        self.assertEqual(ev["id"], "mem_ev_2")
        self.assertEqual(len(ev["text"]), 500)
        self.assertTrue(ev["archive_only"])
        self.assertEqual([b["id"] for b in ev["before"]], ["mem_ev_1"])
        self.assertEqual([a["id"] for a in ev["after"]], ["mem_ev_3"])

    def test_online_query_embed_timeout_budget_default_clamping_and_config(self) -> None:
        seen_queries: list[dict[str, Any]] = []
        route = SimpleNamespace(name="lan", tier=1)

        def fake_request(method: str, path: str, **kwargs: Any) -> tuple[dict[str, Any], Any]:
            seen_queries.append(dict(kwargs.get("query") or {}))
            return {
                "storage": "hakimi-memory",
                "cursor": 11,
                "notebook": "常青小本本",
                "notebook_truncated": False,
                "recent": [],
                "total_active": 0,
            }, route

        with patch.object(self.client.router, "request_json", side_effect=fake_request):
            # 1) Default 1.5s budget with hint -> full 850ms embed budget
            _, meta_default = self.client.session_start_context(context_hint="hakimi-memory 预召回")
            # 2) Tight 0.60s budget with hint -> clamped down to [100, 350]
            _, meta_tight = self.client.session_start_context(
                context_hint="hakimi-memory 预召回",
                timeout_seconds=0.60,
            )
            # 3) Very tight 0.20s budget with hint -> hits 100ms floor
            _, meta_floor = self.client.session_start_context(
                context_hint="hakimi-memory 预召回",
                timeout_seconds=0.20,
            )

        self.assertFalse(meta_default["offline"])
        self.assertFalse(meta_tight["offline"])
        self.assertFalse(meta_floor["offline"])
        self.assertEqual(len(seen_queries), 3)
        self.assertEqual(seen_queries[0]["query_embed_timeout_ms"], 850)
        tight_val = seen_queries[1]["query_embed_timeout_ms"]
        self.assertIsInstance(tight_val, int)
        self.assertGreaterEqual(tight_val, 100)
        self.assertLessEqual(tight_val, 350)
        self.assertEqual(seen_queries[2]["query_embed_timeout_ms"], 100)

        # Config parsing, safe dict, example JSON, and init-config template
        self.assertEqual(self.cfg.query_embed_timeout_ms, 850)
        self.assertEqual(self.cfg.to_safe_dict()["query_embed_timeout_ms"], 850)

        cfg_file = self.tmp_path / "custom_config.json"
        cfg_file.write_text(
            json.dumps({"mode": "unified", "query_embed_timeout_ms": 600}),
            encoding="utf-8",
        )
        loaded_cfg = ClientConfig.load(cfg_file, env={})
        self.assertEqual(loaded_cfg.query_embed_timeout_ms, 600)
        self.assertEqual(loaded_cfg.to_safe_dict()["query_embed_timeout_ms"], 600)

        cfg_bounds = self.tmp_path / "bounds_config.json"
        cfg_bounds.write_text(
            json.dumps({"mode": "unified", "query_embed_timeout_ms": 99999}),
            encoding="utf-8",
        )
        self.assertEqual(ClientConfig.load(cfg_bounds, env={}).query_embed_timeout_ms, 5000)

        cfg_low = self.tmp_path / "low_config.json"
        cfg_low.write_text(
            json.dumps({"mode": "unified", "query_embed_timeout_ms": 10}),
            encoding="utf-8",
        )
        self.assertEqual(ClientConfig.load(cfg_low, env={}).query_embed_timeout_ms, 50)

        example_cfg = json.loads(
            (CLIENTS_ROOT / "mac_cli" / "config.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(example_cfg["query_embed_timeout_ms"], 850)

        init_target = self.tmp_path / "init_cfg.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mac_cli_main.main(["--config", str(init_target), "init-config"])
        self.assertEqual(rc, 0)
        init_payload = json.loads(init_target.read_text(encoding="utf-8"))
        self.assertEqual(init_payload["query_embed_timeout_ms"], 850)

    def test_cloud_boot_query_embed_timeout_omits_when_empty_and_clamps_budget(self) -> None:
        cloud = CloudMemoryClient(
            base_url="http://127.0.0.1:9",
            token="tok-test",
            cache_dir=self.tmp_path / "cloud_cache",
        )
        seen_queries: list[dict[str, Any]] = []

        def fake_cloud_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/v1/session-context")
            seen_queries.append(dict(kwargs.get("query") or {}))
            return {
                "storage": "hakimi-memory",
                "cursor": 5,
                "notebook": "云端小本本",
                "recent": [],
                "total_active": 0,
            }

        with patch.object(cloud, "_request", side_effect=fake_cloud_request):
            cloud.cloud_boot(context_hint="", timeout_s=1.5, flush_first=False)
            cloud.cloud_boot(context_hint="   \t\n ", timeout_s=1.5, flush_first=False)
            cloud.cloud_boot(context_hint="hakimi-memory 预召回", timeout_s=1.5, flush_first=False)
            cloud.cloud_boot(context_hint="hakimi-memory 预召回", timeout_s=0.60, flush_first=False)

        self.assertEqual(len(seen_queries), 4)
        self.assertNotIn("query", seen_queries[0])
        self.assertNotIn("query_embed_timeout_ms", seen_queries[0])
        self.assertNotIn("query", seen_queries[1])
        self.assertNotIn("query_embed_timeout_ms", seen_queries[1])
        self.assertEqual(seen_queries[2]["query_embed_timeout_ms"], 850)
        cloud_tight = seen_queries[3]["query_embed_timeout_ms"]
        self.assertIsInstance(cloud_tight, int)
        self.assertGreaterEqual(cloud_tight, 100)
        self.assertLessEqual(cloud_tight, 350)

    def test_render_session_context_budget_trims_neighbors_then_excess_events(self) -> None:
        base_data: dict[str, Any] = {
            "storage": "hakimi-memory",
            "notebook": "核心记忆摘要",
            "recent": [],
            "total_active": 0,
            "recalled_facts": [
                {
                    "id": "f1",
                    "topic": "核心事实",
                    "text": "保留高优语义事实 <fact>",
                    "score": 0.95,
                }
            ],
            "recalled_events": [
                {
                    "id": "ev_1",
                    "text": "匹配原话一 " + ("甲" * 220),
                    "conversation_context": {
                        "id": "c1",
                        "archive_only": True,
                        "before": [{"id": "ev_0", "user": "前文" * 70, "assistant": "前答" * 90}],
                        "after": [{"id": "ev_2", "user": "后文" * 70, "assistant": "后答" * 90}],
                    },
                },
                {
                    "id": "ev_3",
                    "text": "匹配原话二 " + ("乙" * 240),
                    "conversation_context": {
                        "id": "c2",
                        "before": [
                            {"id": "ev_2b", "user": "前文二" * 60, "assistant": "前答二" * 80}
                        ],
                        "after": [
                            {"id": "ev_4", "user": "后文二" * 60, "assistant": "后答二" * 80}
                        ],
                    },
                },
                {
                    "id": "ev_5",
                    "text": "匹配原话三 " + ("丙" * 350),
                    "conversation_context": {
                        "id": "c3",
                        "before": [
                            {"id": "ev_4b", "user": "前文三" * 60, "assistant": "前答三" * 80}
                        ],
                        "after": [],
                    },
                },
            ],
        }
        original_snapshot = json.dumps(base_data, ensure_ascii=False, sort_keys=True)

        # 1) Generous budget: preserves facts + all 3 events + 1-turn before/after neighbors
        full_rendered = render_session_context(base_data, max_chars=12000)
        full_payload = _decode_rendered(full_rendered)
        self.assertEqual(
            [e["id"] for e in full_payload["recalled_events"]], ["ev_1", "ev_3", "ev_5"]
        )
        self.assertIn("before", full_payload["recalled_events"][0])
        self.assertIn("after", full_payload["recalled_events"][0])
        self.assertTrue(full_payload["recalled_events"][0]["archive_only"])

        # 2) Tight budget (~1350 chars): neighbors on ev_1/ev_3 would overflow, so before/after
        #    are dropped FIRST while keeping both matching turns ev_1 and ev_3, and dropping ev_5.
        mid_rendered = render_session_context(base_data, max_chars=1150)
        self.assertLessEqual(len(mid_rendered), 1150)
        mid_payload = _decode_rendered(mid_rendered)
        self.assertEqual([f["id"] for f in mid_payload["recalled_facts"]], ["f1"])
        kept_ids = [e["id"] for e in mid_payload.get("recalled_events", [])]
        self.assertIn("ev_1", kept_ids)
        self.assertNotIn("ev_5", kept_ids)
        for ev_entry in mid_payload["recalled_events"]:
            self.assertNotIn("before", ev_entry)
            self.assertNotIn("after", ev_entry)

        # 3) Minimum 1024-char ceiling with angle-bracket expansion & 4 long facts: never overflows
        extreme_data = {
            "notebook": "<nb>" * 400,
            "recent": [
                {
                    "id": "r1",
                    "source_client": "antigravity_mac",
                    "dialogue": {"user": "<u>" * 300, "assistant": "<a>" * 300},
                }
            ],
            "recalled_facts": [
                {"id": f"f_{i}", "topic": f"<t{i}>", "text": "<x>" * 150, "score": 0.8}
                for i in range(4)
            ],
            "recalled_events": base_data["recalled_events"],
            "total_active": 1,
        }
        tiny_rendered = render_session_context(extreme_data, max_chars=1024)
        self.assertLessEqual(len(tiny_rendered), 1024)
        self.assertNotIn("<", tiny_rendered[len(CONTEXT_SAFETY_HEADER) :])
        _decode_rendered(tiny_rendered)

        # Input dict must never be mutated in place
        self.assertEqual(
            json.dumps(base_data, ensure_ascii=False, sort_keys=True),
            original_snapshot,
        )

    def test_render_session_context_compact_history_preserves_recalled_items(self) -> None:
        data: dict[str, Any] = {
            "storage": "hakimi-memory",
            "notebook": "常青摘要",
            "recent": [
                {
                    "id": f"mem_{i}",
                    "source_client": "antigravity_mac",
                    "dialogue": {
                        "user": f"第 {i} 轮提问 " + ("内容" * 100),
                        "assistant": f"第 {i} 轮回答 " + ("结论" * 150),
                    },
                }
                for i in range(10)
            ],
            "recalled_facts": [
                {
                    "id": "om_1",
                    "topic": "紧凑模式事实",
                    "text": "compact_history 下仍保留",
                    "score": 0.88,
                }
            ],
            "recalled_events": [
                {"id": "mem_old_hit", "text": "BOISER: 早期命中原话\n哈基米: 早期回复"}
            ],
            "total_active": 10,
        }
        rendered = render_session_context(
            data,
            max_chars=4500,
            inject_recent=10,
            compact_history=True,
        )
        self.assertLessEqual(len(rendered), 4500)
        payload = _decode_rendered(rendered)
        self.assertEqual([f["id"] for f in payload["recalled_facts"]], ["om_1"])
        self.assertEqual([e["id"] for e in payload["recalled_events"]], ["mem_old_hit"])
        self.assertIn("history_notice", payload)


class OfflineHotCacheHintRecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cache = HotCacheStore(self.tmp_path / "cache")
        self.cache.apply_hot_cache_payload(
            {
                "cursor": 88,
                "full_snapshot": True,
                "notebook_evergreen_md": "# 离线小本本\n保持轻量。",
                "recent_facts": [
                    {
                        "id": f"om_cam_{i}",
                        "source": "antigravity_mac",
                        "category": "decision",
                        "topic": f"VGGT 镜头标定方案 #{i}",
                        "text": f"相机运动追踪与焦距矩阵校准规则第 {i} 条。",
                        "tags": ["video", "3d"],
                        "entities": ["VGGT", "hakimi-memory"],
                        "evidence_event_ids": ["mem_conv_2"],
                        "heat": 10 - i,
                        "updated_at": 1700000100.0 + i,
                    }
                    for i in range(6)
                ]
                + [
                    {
                        "id": "om_unrelated",
                        "source": "qq_bot",
                        "category": "preference",
                        "topic": "夜宵偏好",
                        "text": "晚上不喝浓茶，喜欢热牛奶。",
                        "tags": ["food"],
                        "entities": [],
                        "evidence_event_ids": [],
                        "heat": 9,
                        "updated_at": 1700000999.0,
                    }
                ],
                "recent_events": [
                    {
                        "id": "mem_conv_1",
                        "dedupe_key": "dk_1",
                        "source_client": "antigravity_mac",
                        "conversation_id": "conv_alpha",
                        "timestamp_utc": "2026-12-17T01:00:00Z",
                        "tag": "3D管线",
                        "dialogue": {"user": "先准备参考视频", "assistant": "已就绪"},
                    },
                    {
                        "id": "mem_conv_2",
                        "dedupe_key": "dk_2",
                        "source_client": "antigravity_mac",
                        "conversation_id": "conv_alpha",
                        "timestamp_utc": "2026-12-17T01:05:00Z",
                        "tag": "3D管线",
                        "dialogue": {
                            "user": "帮我确认 VGGT 相机运动和镜头焦距",
                            "assistant": "已锁定 35mm 等效焦距方案",
                        },
                    },
                    {
                        "id": "mem_conv_3",
                        "dedupe_key": "dk_3",
                        "source_client": "antigravity_mac",
                        "conversation_id": "conv_alpha",
                        "timestamp_utc": "2026-12-17T01:10:00Z",
                        "tag": "3D管线",
                        "dialogue": {"user": "导出 blend 文件", "assistant": "已完成"},
                    },
                    {
                        "id": "mem_other_1",
                        "dedupe_key": "dk_4",
                        "source_client": "antigravity_mac",
                        "conversation_id": "conv_beta",
                        "timestamp_utc": "2026-12-17T02:00:00Z",
                        "tag": "渲染",
                        "dialogue": {"user": "相机运动平滑滤波怎么设", "assistant": "用低通窗口"},
                    },
                    {
                        "id": "mem_other_2",
                        "dedupe_key": "dk_5",
                        "source_client": "antigravity_mac",
                        "conversation_id": "conv_gamma",
                        "timestamp_utc": "2026-12-17T03:00:00Z",
                        "tag": "质检",
                        "dialogue": {
                            "user": "检查 VGGT 镜头焦距误差",
                            "assistant": "误差小于 0.3px",
                        },
                    },
                    {
                        "id": "mem_noise",
                        "dedupe_key": "dk_noise",
                        "source_client": "qq_bot",
                        "conversation_id": "conv_food",
                        "timestamp_utc": "2026-12-17T04:00:00Z",
                        "tag": "日常交流",
                        "dialogue": {"user": "今天天气真好", "assistant": "适合晒太阳喵~"},
                    },
                ],
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_offline_cache_recalls_up_to_4_facts_and_3_events_with_neighbors(self) -> None:
        no_hint_data = self.cache.build_session_context_data(recent_limit=2)
        self.assertEqual(no_hint_data["recalled_facts"], [])
        self.assertEqual(no_hint_data["recalled_events"], [])

        pending = [
            {
                "id": "mem_pending_cam",
                "dedupe_key": "dk_pending_cam",
                "source_client": "antigravity_mac",
                "timestamp_utc": "2026-12-17T05:00:00Z",
                "tag": "离线补充",
                "dialogue": {
                    "user": "离线补充 VGGT 相机运动边界条件",
                    "assistant": "已记入本地队列",
                },
            }
        ]
        hinted = self.cache.build_session_context_data(
            recent_limit=2,
            pending_outbox_events=pending,
            context_hint="帮我看看 VGGT 相机运动与镜头焦距",
        )
        self.assertEqual(len(hinted["recalled_facts"]), 4)
        fact_ids = [f["id"] for f in hinted["recalled_facts"]]
        self.assertNotIn("om_unrelated", fact_ids)
        self.assertEqual(fact_ids[0], "om_cam_0")
        self.assertGreater(hinted["recalled_facts"][0]["score"], 0.0)

        self.assertEqual(len(hinted["recalled_events"]), 3)
        event_ids = [e["id"] for e in hinted["recalled_events"]]
        self.assertNotIn("mem_noise", event_ids)
        self.assertIn("mem_conv_2", event_ids)
        conv_hit = next(e for e in hinted["recalled_events"] if e["id"] == "mem_conv_2")
        self.assertEqual(
            [b["id"] for b in conv_hit["conversation_context"]["before"]],
            ["mem_conv_1"],
        )
        self.assertEqual(
            [a["id"] for a in conv_hit["conversation_context"]["after"]],
            ["mem_conv_3"],
        )

    def test_client_tier4_offline_fallback_passes_context_hint_end_to_end(self) -> None:
        cfg = ClientConfig(
            mode="unified",
            cache_dir=self.tmp_path / "cache",
            lan_url="http://127.0.0.1:9",
            mesh_url="",
            https_url="",
        )
        client = HakimiMemoryClient(cfg)
        with patch.object(
            client.router,
            "request_json",
            side_effect=HttpError(
                "offline", status=0, code="all_endpoints_unreachable", retryable=True
            ),
        ):
            rendered, meta = client.session_start_context(
                context_hint="FireOpalus/hakimi-memory 镜头标定",
                recent_limit=1,
            )

        self.assertTrue(meta["offline"])
        self.assertEqual(meta["tier_num"], 4)
        payload = _decode_rendered(rendered)
        self.assertTrue(payload["offline"])
        self.assertEqual(len(payload["recalled_facts"]), 4)
        self.assertGreaterEqual(len(payload["recalled_events"]), 1)
        self.assertIn(
            "VGGT 镜头标定方案", json.dumps(payload["recalled_facts"], ensure_ascii=False)
        )


class CliContextHintAndCwdTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cfg_path = self.tmp_path / "config.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "mode": "unified",
                    "client_name": "antigravity_mac",
                    "cache_dir": str(self.tmp_path / "cache"),
                    "endpoints": {"lan": "http://127.0.0.1:9", "mesh": "", "https": ""},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli_context(
        self, extra_args: list[str], env_overrides: dict[str, str] | None = None
    ) -> tuple[int, str, dict[str, Any]]:
        captured: dict[str, Any] = {}

        def fake_session_start(
            self_client: HakimiMemoryClient, **kwargs: Any
        ) -> tuple[str, dict[str, Any]]:
            captured.update(kwargs)
            return CONTEXT_SAFETY_HEADER + '{"ok": true}', {"offline": False, "tier": "lan"}

        clean_env = {k: v for k, v in os.environ.items() if k != "HAKIMI_CONTEXT_HINT"}
        if env_overrides:
            clean_env.update(env_overrides)

        buf = io.StringIO()
        with patch.dict(os.environ, clean_env, clear=True):
            with patch.object(HakimiMemoryClient, "session_start_context", fake_session_start):
                with redirect_stdout(buf):
                    rc = mac_cli_main.main(["--config", str(self.cfg_path), "context", *extra_args])
        return rc, buf.getvalue(), captured

    def test_cli_default_hint_flag_and_env_precedence(self) -> None:
        # 1) Default call with no flags and no env var -> backward-compatible empty hint
        rc, out, cap = self._run_cli_context([])
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "")
        self.assertIn("【哈基米记忆中枢已连接】", out)

        # 2) HAKIMI_CONTEXT_HINT env var used when --hint omitted
        rc, _, cap = self._run_cli_context(
            [], env_overrides={"HAKIMI_CONTEXT_HINT": "  环境变量提示词  "}
        )
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "环境变量提示词")

        # 3) --hint overrides HAKIMI_CONTEXT_HINT and --cwd
        proj = self.tmp_path / "demo-proj"
        proj.mkdir()
        rc, raw_out, cap = self._run_cli_context(
            ["--hint", "显式查询优先", "--cwd", str(proj), "--raw-meta"],
            env_overrides={"HAKIMI_CONTEXT_HINT": "环境变量提示词"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "显式查询优先")
        parsed = json.loads(raw_out)
        self.assertEqual(parsed["meta"]["tier"], "lan")

    def test_cli_cwd_git_remote_worktree_basename_and_ignored_paths(self) -> None:
        # 1) Git repo with HTTPS remote containing credentials -> strips credentials & .git,
        #    works even when invoked from a nested subdirectory
        repo_https = self.tmp_path / "checkout-dir"
        sub_dir = repo_https / "src" / "pkg"
        sub_dir.mkdir(parents=True)
        git_dir = repo_https / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n"
            '[remote "origin"]\n'
            "\turl = https://boiser:ghp_SuperSecretToken999@github.com/FireOpalus/hakimi-memory.git\n",
            encoding="utf-8",
        )
        rc, _, cap = self._run_cli_context(["--cwd", str(sub_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "FireOpalus/hakimi-memory")
        self.assertNotIn("ghp_SuperSecretToken999", cap["context_hint"])

        # 2) Git worktree (.git file pointing to common gitdir) with SCP-style SSH remote
        common_git = self.tmp_path / "bare-common-git"
        wt_git = common_git / "worktrees" / "feat-x"
        wt_git.mkdir(parents=True)
        (common_git / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:FireOpalus/hakimi-surf.git\n',
            encoding="utf-8",
        )
        (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
        worktree_dir = self.tmp_path / "wt-folder"
        worktree_dir.mkdir()
        (worktree_dir / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
        rc, _, cap = self._run_cli_context(["--cwd", str(worktree_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "FireOpalus/hakimi-surf")

        # 3) Local git repo without remotes -> uses git root basename rather than nested subdir
        local_repo = self.tmp_path / "my-novel-engine"
        (local_repo / ".git").mkdir(parents=True)
        (local_repo / "chapters" / "vol1").mkdir(parents=True)
        rc, _, cap = self._run_cli_context(["--cwd", str(local_repo / "chapters" / "vol1")])
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "my-novel-engine")

        # 4) Plain non-git directory (even if simulated HOME has a dotfiles .git!)
        fake_home = self.tmp_path / "fake_home"
        (fake_home / ".git").mkdir(parents=True)
        ((fake_home / ".git") / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:someone/dotfiles.git\n',
            encoding="utf-8",
        )
        plain_proj = fake_home / "Projects" / "pure-folder-app"
        plain_proj.mkdir(parents=True)
        rc, _, cap = self._run_cli_context(
            ["--cwd", str(plain_proj)],
            env_overrides={"HOME": str(fake_home)},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(cap["context_hint"], "pure-folder-app")

        # 5) Ignored root / home / tmp / nonexistent directories -> ""
        tmp_named = self.tmp_path / "tmp"
        tmp_named.mkdir()
        for ignored in (
            "/",
            str(Path.home()),
            str(fake_home),
            "/tmp",
            tempfile.gettempdir(),
            str(tmp_named),
            str(self.tmp_path / "does-not-exist"),
        ):
            rc, _, cap = self._run_cli_context(
                ["--cwd", ignored],
                env_overrides={"HOME": str(fake_home)},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cap["context_hint"], "", f"Expected empty hint for {ignored}")


if __name__ == "__main__":
    unittest.main()
