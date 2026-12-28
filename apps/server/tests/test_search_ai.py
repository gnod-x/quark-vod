"""Tests for wide recall, search title rules, AI query/rerank helpers, and cinema fallback."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

TMP = tempfile.TemporaryDirectory(prefix="vod-search-ai-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_DATA_DIR=TMP.name + "/data", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.api.admin import cinema_api
from quark_vod.application import connections
from quark_vod.infrastructure.config import config
from quark_vod.engine.search import panshare_matrix as matrix, search, search_ai
from quark_vod.application.cinema import catalog as portal


def candidate(name, url="https://pan.quark.cn/s/abc123", **kw):
    return search.SearchResult("panshare", "test", name, "", "", [], share_url=url, **kw)


class SearchAndAiTests(unittest.TestCase):
    def setUp(self):
        search_ai.reset_state()
        cache_db = Path(config.DATA_DIR) / "search_ai_cache.db"
        if cache_db.exists():
            cache_db.unlink()

    def tearDown(self):
        search_ai.reset_state()

    def test_pansou_wide_recall_keeps_more_than_24_items(self):
        mock_rows = [
            {"name": f"单身即地狱 第{i}条 4K", "share_url": f"https://pan.quark.cn/s/id{i:03d}"}
            for i in range(60)
        ]
        seen_limits = []

        def fake_pansou(node, keyword, limit, max_pages):
            seen_limits.append(limit)
            return mock_rows[:limit], {"errors": 0, "pages": 1, "details": 0, "truncated": False, "partial": False}

        with patch("quark_vod.engine.search.search_providers.fetch_pansou", side_effect=fake_pansou):
            items, report = matrix._fetch_provider(
                {"key": "pansou_local", "provider": "pansou", "base": "http://127.0.0.1:8888"},
                "单身即地狱",
                24,
                3,
            )
        self.assertGreaterEqual(seen_limits[0], 180)
        self.assertEqual(len(items), 60)
        self.assertEqual(report["candidates"], 60)

    def test_improved_search_rules_and_redlines(self):
        # Formerly killed PanSou / TG formats now qualify
        self.assertGreaterEqual(
            search.score_search_result(candidate("【标题】：单身即地狱 全四季"), "单身即地狱 (2021)", season=4, episode=1),
            85,
        )
        self.assertGreaterEqual(
            search.score_search_result(
                candidate("🗄 单身即地狱 第五季 单身即地狱5 솔로지옥 시즌5 (2026) [1080p] [附一 - 四季]"),
                "单身即地狱 (2021)",
                season=5,
                episode=1,
            ),
            85,
        )
        self.assertGreaterEqual(
            search.score_search_result(
                candidate("【韩综】单身即地狱5 【外挂简中字幕】全五季"),
                "单身即地狱 (2021)",
                season=5,
                episode=1,
            ),
            85,
        )
        # "特辑" with ambiguous rule score (20.0) stays below threshold for pure rule safety, available for AI rescue
        self.assertEqual(
            search.score_search_result(
                candidate("【韩综】单身即地狱5情人节特辑 【外挂简中字幕】全五季"),
                "单身即地狱 (2021)",
                season=5,
                episode=1,
            ),
            20.0,
        )
        self.assertGreaterEqual(
            search.score_search_result(
                candidate("🗄 哪吒2 / 哪吒之魔童闹海 (2025) 4K 高码率 [HQ.DV.60fps] [杜比全景声&DTS环绕声]"),
                "哪吒之魔童闹海 (2025)",
            ),
            85,
        )
        self.assertGreaterEqual(
            search.score_search_result(
                candidate("哪吒之魔童闹海 4K高码率 [DV][杜比全景声]"),
                "哪吒之魔童闹海 (2025)",
            ),
            85,
        )
        self.assertGreaterEqual(
            search.score_search_result(candidate("【标题】：喜人奇妙夜 (2024) 1080P4k 国产综艺 全完结"), "喜人奇妙夜 (2024)", season=1, episode=1),
            85,
        )

        # Anti-misrouting redlines strictly intact
        self.assertEqual(search.score_search_result(candidate("沙丘2 - 沙丘2"), "沙丘 (2021)"), -1)
        self.assertLess(search.score_search_result(candidate("恶人传记"), "恶人传"), 30)
        self.assertLess(search.score_search_result(candidate("功夫旋风儿"), "功夫"), 30)
        self.assertEqual(search.score_search_result(candidate("【短剧】再见爱人之出轨的他（31集）"), "再见爱人 (2021)", season=4, episode=1), -1)
        self.assertEqual(search.score_search_result(candidate("庆余年 第三季 4K"), "庆余年 (2019)", season=2, episode=1), -1)
        self.assertEqual(search.score_search_result(candidate("喜人奇妙夜2"), "喜人奇妙夜 (2024)", season=1, episode=1), -1)
        self.assertEqual(search.score_search_result(candidate("头像：哪吒之魔童闹海系列头像"), "哪吒之魔童闹海 (2025)"), -1)

    def test_zero_ai_pinyin_split_and_ranking(self):
        queries = search_ai.pinyin_split_queries("单身既地狱")
        self.assertIn("单身 地狱", queries)
        fake_tmdb = [
            {"id": 1, "media_type": "tv", "title": "单身地狱", "rating": 6.0},
            {"id": 139798, "media_type": "tv", "title": "单身即地狱", "rating": 7.6},
            {"id": 999, "media_type": "tv", "title": "毫无关系的作品", "rating": 9.0},
        ]
        ranked = search_ai.rank_tmdb_by_pinyin("单身既地狱", fake_tmdb)
        self.assertEqual(ranked[0]["id"], 139798)
        self.assertNotIn(999, [x["id"] for x in ranked])

        with patch.object(config, "AI_PARSE_ENABLED", False), \
             patch.object(portal, "search_all", side_effect=lambda q: fake_tmdb if q == "单身 地狱" else []):
            fb = portal.search_fallback("单身既地狱")
        self.assertEqual(fb["correction_source"], "pinyin")
        self.assertEqual(fb["corrected_query"], "单身即地狱")
        self.assertEqual(fb["items"][0]["id"], 139798)

    def test_ai_rewrite_and_rerank_cache_and_circuit_breaker(self):
        fake_rewrite = {
            "canonical": "单身即地狱",
            "queries": ["单身即地狱", "Single's Inferno"],
            "season": None,
            "reason": "纠正同音错字「既→即」",
        }
        with patch.object(config, "AI_PARSE_ENABLED", True), \
             patch.object(config, "AI_PARSE_BASE_URL", "http://127.0.0.1:8317/v1"), \
             patch.object(config, "AI_PARSE_MODEL", "cn/deepseek-v4.1-flash"), \
             patch.object(search_ai, "_chat_completion", return_value=fake_rewrite) as chat:
            first = search_ai.rewrite_query("单身既地狱")
            second = search_ai.rewrite_query("单身既地狱")
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(first["canonical"], "单身即地狱")
        self.assertEqual(second["reason"], "纠正同音错字「既→即」")

        # Rerank rescues ambiguous 4K entry & caches result
        work_info = {"title": "单身即地狱", "year": "2021", "media_type": "tv", "cat": "热门韩剧", "season": 5, "episode": 1}
        cands = [{"id": "https://pan.quark.cn/s/ambig4k", "name": "Solojigok 五季全集 4K DV", "rule_score": -1}]
        llm_judgments = [{"i": 0, "same_work": True, "covers_season": True, "is_junk": False, "quality": "4k_dv", "confidence": 0.96, "reason": "韩综原音译五季4K DV"}]
        with patch.object(config, "AI_PARSE_ENABLED", True), \
             patch.object(config, "AI_PARSE_BASE_URL", "http://127.0.0.1:8317/v1"), \
             patch.object(config, "AI_PARSE_MODEL", "cn/deepseek-v4.1-flash"), \
             patch.object(search_ai, "_chat_completion", return_value=llm_judgments) as chat2:
            out1 = search_ai.rerank_candidates(work_info, cands)
            out2 = search_ai.rerank_candidates(work_info, cands)
        self.assertEqual(chat2.call_count, 1)
        self.assertTrue(out1["https://pan.quark.cn/s/ambig4k"]["same_work"])
        self.assertEqual(out2["https://pan.quark.cn/s/ambig4k"]["quality"], "4k_dv")

        # Circuit breaker trips after max fails
        search_ai.reset_state()
        with patch.object(config, "AI_PARSE_ENABLED", True), \
             patch.object(config, "AI_PARSE_BASE_URL", "http://127.0.0.1:8317/v1"), \
             patch.object(config, "AI_PARSE_MODEL", "cn/deepseek-v4.1-flash"), \
             patch.object(config, "AI_PARSE_MAX_FAILS", 2), \
             patch.object(search_ai, "_chat_completion", side_effect=TimeoutError("timeout")):
            self.assertIsNone(search_ai.rewrite_query("错词1"))
            self.assertIsNone(search_ai.rewrite_query("错词2"))
            self.assertFalse(search_ai.is_available())

    def test_runtime_settings_ai_hot_reload_and_cinema_endpoints(self):
        with tempfile.TemporaryDirectory() as td:
            env_defaults = dict(config._ENV_RUNTIME_DEFAULTS)
            env_defaults.update({
                "openlist_api": "http://127.0.0.1:5244",
                "openlist_public": "http://127.0.0.1:5244",
                "openlist_admin_user": "admin",
                "openlist_admin_pass": "",
                "quark_mount": "/夸克网盘",
                "quark_play_mount": "/夸克",
                "quark_vod_root": "/夸克网盘/点播",
                "quark_play_root": "/夸克/点播",
                "pending_base_url": "http://127.0.0.1:8099",
                "tmdb_api_key": "",
                "jellyfin_enabled": False,
                "jellyfin_api_base": "",
                "jellyfin_public_url": "",
                "jellyfin_api_key": "",
                "ai_enabled": False,
                "ai_base_url": "",
                "ai_model": "",
                "ai_api_key": "",
            })
            with patch.object(config, "DATA_DIR", td), \
                 patch.object(config, "_ENV_RUNTIME_DEFAULTS", env_defaults):
                config.apply_runtime_settings()
                view = connections.public_view()
                self.assertFalse(view["ai_enabled"])
                updated = connections.update_settings({
                    "revision": 0,
                    "openlist_api": "http://127.0.0.1:5244",
                    "openlist_public": "http://127.0.0.1:5244",
                    "openlist_admin_user": "admin",
                    "quark_mount": "/夸克网盘",
                    "quark_play_mount": "/夸克",
                    "pending_base_url": "http://127.0.0.1:8099",
                    "jellyfin_enabled": False,
                    "ai_enabled": True,
                    "ai_base_url": "http://127.0.0.1:8317/v1",
                    "ai_model": "cn/deepseek-v4.1-flash",
                    "ai_api_key": "synthetic-secret-ai-key",
                }, reset_clients=Mock())
                self.assertTrue(updated["ai_enabled"])
                self.assertEqual(updated["ai_base_url"], "http://127.0.0.1:8317/v1")
                self.assertTrue(updated["secrets"]["ai_key_configured"])
                self.assertTrue(updated["readiness"]["ai_configured"])
                self.assertNotIn("synthetic-secret-ai-key", json.dumps(updated))
                self.assertTrue(config.AI_PARSE_ENABLED)
                self.assertEqual(config.AI_PARSE_MODEL, "cn/deepseek-v4.1-flash")
                self.assertEqual(config.load_cliproxy_token(), "synthetic-secret-ai-key")

        # Cinema search fallback + raw-search endpoints
        def auth(authorization: str = Header("")):
            if authorization != "Bearer tok":
                raise HTTPException(401)

        app = FastAPI()
        app.include_router(cinema_api.create_router(auth))
        client = TestClient(app)

        fake_fb = {
            "items": [{"id": 139798, "media_type": "tv", "title": "单身即地狱"}],
            "original_query": "单身既地狱",
            "corrected_query": "单身即地狱",
            "correction_source": "ai",
            "reason": "纠正错别字",
            "ai_enabled": True,
        }
        fake_raw = {
            "code": 0,
            "query": "单身即地狱",
            "corrected_query": None,
            "correction_source": None,
            "reason": "",
            "partial": False,
            "cached": False,
            "total": 1,
            "items": [{"name": "单身即地狱 4K", "share_url": "https://pan.quark.cn/s/abc", "sources": ["pansou_local"], "quality": {"level": "4k"}, "published_at": ""}],
        }
        mod = unittest.mock.Mock()
        mod.search_all.return_value = []
        mod.search_fallback.return_value = fake_fb
        mod.raw_pan_search.return_value = fake_raw
        with patch.object(cinema_api, "_integration", return_value=mod), patch.object(cinema_api.db, "close"):
            r = client.get("/api/admin/cinema/search?kw=单身既地狱", headers={"Authorization": "Bearer tok"})
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["data"][0]["title"], "单身即地狱")
            self.assertEqual(body["meta"]["corrected_query"], "单身即地狱")

            r_raw = client.get("/api/admin/cinema/raw-search?kw=单身即地狱", headers={"Authorization": "Bearer tok"})
            self.assertEqual(r_raw.status_code, 200)
            self.assertEqual(r_raw.json()["items"][0]["share_url"], "https://pan.quark.cn/s/abc")

    def test_reasoning_effort_default_retry_and_trailing_season_strip(self):
        import io
        import urllib.error

        seen_bodies = []

        class FakeResp:
            def __init__(self, body_dict):
                self._raw = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=-1):
                return self._raw

        def fake_urlopen(req, timeout=0):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {}, io.BytesIO(b"unsupported reasoning_effort")
                )
            return FakeResp({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "canonical": "花儿与少年第五季",
                            "queries": ["花儿与少年第五季", "花少5"],
                            "season": 5,
                            "reason": "花少指花儿与少年",
                        }, ensure_ascii=False)
                    }
                }]
            })

        with patch.object(config, "AI_PARSE_ENABLED", True), \
             patch.object(config, "AI_PARSE_BASE_URL", "http://127.0.0.1:8317/v1"), \
             patch.object(config, "AI_PARSE_MODEL", "fake-model"), \
             patch.object(config, "AI_PARSE_REASONING_EFFORT", ""), \
             patch("quark_vod.infrastructure.http.api_http.urlopen", side_effect=fake_urlopen):
            res1 = search_ai.rewrite_query("花少5")
            res2 = search_ai.rewrite_query("花少五")

        self.assertEqual(seen_bodies[0].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", seen_bodies[1])
        self.assertNotIn("reasoning_effort", seen_bodies[2])
        self.assertEqual(res1["canonical"], "花儿与少年")
        self.assertEqual(res1["queries"][0], "花儿与少年")
        self.assertEqual(res1["season"], 5)
        self.assertEqual(res2["canonical"], "花儿与少年")

    def test_runtime_settings_cold_start_loads_search_registry(self):
        from quark_vod.engine.search import search_plugins

        with tempfile.TemporaryDirectory() as td:
            search_cfg = Path(td) / "search.json"
            with patch.dict(os.environ, {"VOD_SEARCH_CONFIG": str(search_cfg), "VOD_DEFAULT_PANSOU_URL": "http://127.0.0.1:8888"}), \
                 patch.object(config, "DATA_DIR", td), \
                 patch.object(search_plugins, "_DEFAULT_REGISTRY", None):
                self.assertTrue(search_plugins.seed_default_pansou_if_missing())
                view = connections.public_view()
                self.assertTrue(view["readiness"]["search_sources_configured"])
                self.assertGreaterEqual(view["readiness"]["search_enabled_count"], 1)

                search_plugins._DEFAULT_REGISTRY = None
                conn = connections.test_connections()
                self.assertTrue(conn["search"]["ok"])
                self.assertGreaterEqual(conn["search"]["enabled_count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
