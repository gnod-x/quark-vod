"""Static rule tiers and management boundaries; synthetic fixtures only."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix="vod-rule-tiers-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  VOD_STARTUP_SCAN="0", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.engine.search import search_plugins, spider_registry
from quark_vod.engine.search.spider_rules import STATIC_RULE_DEFINITIONS


def definition(*, tier="production", origins=("https://reviewed.example",)):
    item = copy.deepcopy(STATIC_RULE_DEFINITIONS[0])
    item.pop("fixture_only", None)
    item["name"] = "reviewed_cards"
    item["rule"]["name"] = item["name"]
    if tier is not None:
        item["tier"] = tier
    if origins is not None:
        item["origins"] = origins
    return item


def node(**values):
    return {
        "id": "reviewed",
        "provider": "spider",
        "spider": "dsl_html",
        "spider_rule": "reviewed_cards",
        "spider_rule_version": 1,
        "base": "https://reviewed.example",
        **values,
    }


class SpiderRegistryTierTests(unittest.TestCase):
    def test_undeclared_tier_defaults_to_fixture_and_four_builtin_fixtures_stay_hidden(self):
        registry = spider_registry.audit_registry([
            definition(tier=None, origins=None)])
        ref, _ = registry.resolve("reviewed_cards", 1)
        self.assertEqual(ref.tier, "fixture_only")
        self.assertTrue(ref.fixture_only)
        self.assertEqual(ref.origins, ())
        fixture_refs = [ref for ref in spider_registry.REGISTRY.references()
                        if ref.tier == "fixture_only"]
        self.assertEqual({ref.name for ref in fixture_refs}, {
            "fixture_cards", "fixture_json_cards", "fixture_json_post_cards",
            "fixture_xml_cards"})

    def test_tier_conflicts_and_implicit_production_are_rejected(self):
        for item in (
            definition(tier="verified", origins=None),
            definition(tier=True, origins=None),
            {**definition(tier=None, origins=None), "fixture_only": False},
            {**definition(), "fixture_only": True},
            {**definition(tier="fixture_only", origins=None), "fixture_only": 1},
            definition(tier="fixture_only"),
            definition(origins=None),
            definition(origins=()),
            definition(origins="https://reviewed.example"),
        ):
            with self.subTest(item=item):
                with self.assertRaises(spider_registry.RegistryError):
                    spider_registry.audit_registry([item])

    def test_production_origins_are_explicit_canonical_https_without_secrets(self):
        for origin in (
            "http://reviewed.example", "https://user:pass@reviewed.example",
            "https://reviewed.example:443", "https://reviewed.example/",
            "https://reviewed.example/prefix", "https://reviewed.example?",
            "https://reviewed.example#", "https://*.reviewed.example",
            "https://reviewed.example.invalid", "https://reviewed.example.localhost",
            "https://reviewed.local", "https://localhost", "https://127.0.0.1",
            "https://pan.quark.cn", "https://sub.pan.quark.cn",
            "https://reviewed.example.", "https://reviewed.example\\bad",
            "https://reviewed.example\n", "https://reviewed.example\x7f",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(spider_registry.RegistryError):
                    spider_registry.audit_registry([definition(origins=(origin,))])
        for origins in (
            ("https://reviewed.example",) * 2,
            tuple("https://site%d.example" % number for number in range(17)),
        ):
            with self.assertRaises(spider_registry.RegistryError):
                spider_registry.audit_registry([definition(origins=origins)])

    def test_rule_identity_covers_tier_origins_and_order_is_canonical(self):
        fixture = spider_registry.audit_registry([
            definition(tier="fixture_only", origins=None)])
        first = spider_registry.audit_registry([definition()])
        other = spider_registry.audit_registry([
            definition(origins=("https://alternate.example",))])
        identity = lambda registry: registry.resolve("reviewed_cards", 1)[0].sha256
        self.assertEqual(len({identity(fixture), identity(first), identity(other)}), 3)
        forward = spider_registry.audit_registry([definition(origins=(
            "https://reviewed.example", "https://alternate.example"))])
        backward = spider_registry.audit_registry([definition(origins=(
            "https://alternate.example", "https://reviewed.example"))])
        self.assertEqual(identity(forward), identity(backward))
        ref, rule = first.resolve("reviewed_cards", 1)
        self.assertEqual(ref.origins, ("https://reviewed.example",))
        self.assertFalse(ref.fixture_only)
        with self.assertRaises(Exception):
            ref.tier = "fixture_only"
        rule["search"]["selector"] = "script"
        self.assertEqual(first.resolve("reviewed_cards", 1)[1]["search"]["selector"],
                         "li.card")

    def test_origin_binding_rejects_unreviewed_or_unsafe_bases_before_runtime(self):
        registry = spider_registry.audit_registry([definition()])
        for base in ("https://reviewed.example", "https://reviewed.example/"):
            self.assertEqual(registry.resolve("reviewed_cards", 1, base=base)[0].tier,
                             "production")
        for base in (
            "https://alternate.example", "http://reviewed.example",
            "https://reviewed.example/prefix", "https://reviewed.example:443",
            "https://user:pass@reviewed.example", "https://reviewed.example?x=1",
            "https://reviewed.example#part", "https://reviewed.example.invalid",
            "https://pan.quark.cn",
        ):
            with self.subTest(base=base):
                with self.assertRaises(spider_registry.RegistryError):
                    registry.resolve("reviewed_cards", 1, base=base)
        fixture = spider_registry.audit_registry([
            definition(tier="fixture_only", origins=None)])
        fixture.resolve("reviewed_cards", 1, base="https://fixture.example.invalid/prefix")
        for base in ("https://reviewed.example", "http://fixture.example.invalid",
                     "https://fixture.invalid.example", "https://fixture.example.invalid:443"):
            with self.subTest(base=base):
                with self.assertRaises(spider_registry.RegistryError):
                    fixture.resolve("reviewed_cards", 1, base=base)

    def test_node_config_is_pinned_to_rule_version_adapter_origin_and_digest(self):
        first_registry = spider_registry.audit_registry([definition()])
        with patch.object(spider_registry, "REGISTRY", first_registry):
            first = search_plugins.snapshot_from_nodes([node()])
            self.assertEqual(first.nodes[0].spider_rule_sha256,
                             first_registry.resolve("reviewed_cards", 1)[0].sha256)
            for override in (
                {"spider_rule_version": 2}, {"spider_rule_version": True},
                {"spider_rule": "unknown"}, {"spider": "cms_json"},
                {"base": "http://reviewed.example"},
                {"base": "https://unreviewed.example"},
                {"base": "https://reviewed.example/prefix"},
                {"rule": {"search": {"selector": "script"}}},
                {"selector": "script"}, {"origins": ["https://unreviewed.example"]},
                {"tier": "production"}, {"_spider_rule_sha256": "untrusted"},
                {"spider_rule": {"name": "reviewed_cards", "version": 1}},
            ):
                with self.subTest(override=override):
                    with self.assertRaises(search_plugins.PluginConfigError):
                        search_plugins.snapshot_from_nodes([node(**override)])
        changed_registry = spider_registry.audit_registry([definition(origins=(
            "https://reviewed.example", "https://alternate.example"))])
        with patch.object(spider_registry, "REGISTRY", changed_registry):
            changed = search_plugins.snapshot_from_nodes([node()])
        self.assertNotEqual(first.fingerprint, changed.fingerprint)

    def test_persistent_registry_never_accepts_fixture_rules_even_at_test_origin(self):
        registry = search_plugins.SearchRegistry(Path(BOOT.name) / "persistent.json")
        good = {"version": 1, "nodes": []}
        registry.save(good)
        before = registry.snapshot().fingerprint
        fixture_node = node(spider_rule="fixture_cards",
                            base="https://fixture.example.invalid")
        # Direct synthetic snapshots continue to exercise the runtime offline.
        search_plugins.snapshot_from_nodes([fixture_node])
        bad = {"version": 1, "nodes": [fixture_node]}
        with self.assertRaises(search_plugins.PluginConfigError):
            registry.save(bad)
        self.assertEqual(json.loads(registry.path.read_text()), good)
        registry.path.write_text(json.dumps(bad))
        try:
            with self.assertRaises(search_plugins.PluginConfigError):
                registry.reload()
            self.assertEqual(registry.status(refresh=False)["fingerprint"], before)
        finally:
            registry.path.unlink()

    def test_management_registry_exposes_only_production_reference_metadata(self):
        reviewed = definition()
        fixture = definition(tier="fixture_only", origins=None)
        fixture["name"] = fixture["rule"]["name"] = "hidden_cards"
        registry = spider_registry.audit_registry([reviewed, fixture])
        target = search_plugins.SearchRegistry(Path(BOOT.name) / "managed.json")
        with patch.object(spider_registry, "REGISTRY", registry):
            status = target.save({"version": 1, "nodes": [node()]})
            saved = target.snapshot().nodes[0]
            self.assertEqual(saved.spider_rule, "reviewed_cards")
            self.assertEqual(status["spider_rules"], [{
                "name": "reviewed_cards", "version": 1, "adapter": "dsl_html"}])
            encoded = json.dumps(status)
            for private in ("hidden_cards", "selector", "https://reviewed.example",
                            registry.resolve("reviewed_cards", 1)[0].sha256):
                self.assertNotIn(private, encoded)
        target.path.unlink()

    def test_admin_api_roundtrip_rejects_fixture_and_inline_rule_injection(self):
        from fastapi.testclient import TestClient
        from quark_vod import main

        fixture_definitions = [item for item in STATIC_RULE_DEFINITIONS
                               if item.get("fixture_only") is True or
                               item.get("tier") == "fixture_only"]
        registry = spider_registry.audit_registry([definition(), *fixture_definitions])
        target = search_plugins.SearchRegistry(Path(BOOT.name) / "api-managed.json")
        auth = {"Authorization": "Bearer synthetic-rule-api-test"}
        with patch.object(spider_registry, "REGISTRY", registry), \
             patch.object(search_plugins, "get_registry", return_value=target), \
             patch.object(main.config, "get_admin_token", return_value="synthetic-rule-api-test"), \
             patch.object(main.operations_api.search_status, "sidecar_health", return_value={}), \
             patch.object(main.operations_api.search_status, "freshness_status", return_value={}):
            client = TestClient(main.create_app())
            try:
                self.assertEqual(client.put("/api/admin/plugins/config", json={
                    "version": 1, "nodes": [node()]}).status_code, 401)
                accepted = client.put("/api/admin/plugins/config", headers=auth,
                                      json={"version": 1, "nodes": [node()]})
                self.assertEqual(accepted.status_code, 200)
                configured = client.get("/api/admin/plugins/config", headers=auth).json()
                self.assertEqual(configured["nodes"][0]["spider_rule"], "reviewed_cards")
                self.assertNotIn("_spider_rule_sha256", configured["nodes"][0])
                revision = configured["revision"]
                for invalid in (
                    node(spider_rule="fixture_cards", base="https://fixture.example.invalid"),
                    node(spider_rule="reviewed_cards", base="https://unreviewed.example"),
                    node(spider_rule_version=2),
                    node(selector="script"),
                    node(rule={"name": "injected"}),
                ):
                    with self.subTest(invalid=invalid):
                        response = client.put("/api/admin/plugins/config", headers=auth,
                                              json={"version": 1, "nodes": [invalid],
                                                    "revision": revision})
                        self.assertEqual(response.status_code, 422)
                        self.assertEqual(target.snapshot().fingerprint, revision)
                response = client.get("/api/admin/plugins", headers=auth)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["spider_rules"], [{
                    "name": "reviewed_cards", "version": 1, "adapter": "dsl_html"}])
                for hidden in ("fixture_cards", "fixture_json_cards", "selector", "origins"):
                    self.assertNotIn(hidden, response.text)
            finally:
                client.close()
                target.path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
