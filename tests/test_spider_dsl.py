"""Security and behavior tests for the non-executable Spider DSL."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix="vod-spider-dsl-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from quark_vod.spider_dsl import (
    RuleError,
    extract_html_fields,
    render_json_body,
    render_url,
    select_html,
    select_json,
    select_xml,
    validate_headers,
    validate_rule,
)
from quark_vod.spider_registry import (
    REGISTRY,
    RegistryError,
    audit_registry,
    get_rule,
)


class SpiderDslTests(unittest.TestCase):
    def test_html_selector_and_field_mapping(self):
        html = (
            '<ul><li class="video" data-id="a"><a href="/detail/1">Series S01E01</a></li>'
            '<li class="video" data-id="b"><a href="/detail/2">Series S01E02</a></li></ul>')
        self.assertEqual(select_html(html, "li.video a", "href"), ["/detail/1", "/detail/2"])
        rows = extract_html_fields(html, {
            "vod_id": {"selector": "li.video", "extract": "attr", "attr": "data-id"},
            "vod_name": {"selector": "li.video a"},
        })
        self.assertEqual(rows[0], {"vod_id": "a", "vod_name": "Series S01E01"})

    def test_html_selector_rejects_code_and_bounds_input(self):
        with self.assertRaises(RuleError):
            select_html("<div></div>", "div:has(script)")
        with self.assertRaises(RuleError):
            select_html("<div></div>", "div", limit=1001)
        with self.assertRaises(RuleError):
            select_html("<div>" * 140 + "x" + "</div>" * 140, "div")
        with self.assertRaises(RuleError):
            extract_html_fields("<div></div>", {"share_url": {"selector": "div"}})
        with self.assertRaises(RuleError):
            extract_html_fields("<ul><li><b>A</b></li><li></li></ul>", {
                "vod_name": {"selector": "li b"},
                "vod_id": {"selector": "li"},
            })

    def test_html_text_preserves_document_order(self):
        self.assertEqual(select_html("<p>A<b>B</b>C</p>", "p"), ["A B C"])

    def test_json_path_supports_bounded_keys_indexes_and_wildcard(self):
        value = {"data": {"list": [{"vod_id": "1"}, {"vod_id": "2"}]}}
        self.assertEqual(select_json(value, "$.data.list[*].vod_id"), ["1", "2"])
        self.assertEqual(select_json({"odd.key": 7}, "$['odd.key']"), [7])
        self.assertEqual(select_json(value, "$.data.list[1].vod_id"), ["2"])

    def test_json_path_rejects_recursive_and_expression_paths(self):
        value = {"data": [{"x": 1}]}
        for path in ("$..x", "$.data[?(@.x)]", "$.data[0:2]", "foo", "$.."):
            with self.subTest(path=path):
                with self.assertRaises(RuleError):
                    select_json(value, path)

    def test_xml_path_and_entity_rejection(self):
        xml = '<rss><list><video id="1">A</video><video id="2">B</video></list></rss>'
        nodes = select_xml(xml, "rss/list/video")
        self.assertEqual(len(nodes), 2)
        self.assertEqual(select_xml(xml, "rss/list/video/@id"), ["1", "2"])
        with self.assertRaises(RuleError):
            select_xml(xml, "rss//video")
        with self.assertRaises(RuleError):
            select_xml('<!DOCTYPE rss [<!ENTITY x "bad">]><rss/>', "rss")

    def test_template_encodes_variables_and_rejects_unknown_or_external_paths(self):
        self.assertEqual(render_url("/search?wd={keyword}&page={page}", keyword="爱你 & me", page=2),
                         "/search?wd=%E7%88%B1%E4%BD%A0%20%26%20me&page=2")
        for template in ("https://other.invalid/?wd={keyword}", "//other.invalid/{id}",
                         "/search/{unknown}", "/{keyword}/../secret", "/{id}",
                         "/%2e%2e/secret", "/search#fragment"):
            with self.subTest(template=template):
                with self.assertRaises(RuleError):
                    render_url(template, keyword="ok", id="../bad")

    def test_rule_and_header_validation(self):
        rule = {
            "name": "fixture",
            "search": {"selector": "li.video", "url_template": "/search?wd={keyword}"},
            "detail": {"selector": "main.detail"},
            "fields": {"vod_name": {"selector": "h1"}},
        }
        self.assertEqual(validate_rule(rule)["name"], "fixture")
        with self.assertRaises(RuleError):
            validate_rule({**rule, "search": {"selector": "div:has(script)"}})
        self.assertEqual(validate_headers({"Accept": "text/html"}), {"Accept": "text/html"})
        for headers in ({"Cookie": "secret"}, {"Authorization": "Bearer secret"},
                        {"User-Agent": "bad\r\nHost: evil"},
                        {"Content-Type": "text/plain"}):
            with self.subTest(headers=headers):
                with self.assertRaises(RuleError):
                    validate_headers(headers)

    def test_structured_json_post_body_renders_only_fixed_variables(self):
        template = {"wd": "{keyword}", "pg": "{page}", "fixed": True}
        self.assertEqual(render_json_body(template, keyword="A & B", page=3), {
            "wd": "A & B", "pg": "3", "fixed": True,
        })
        self.assertEqual(render_json_body(
            {"wd": "{keyword}", "query": "{keyword}:{page}"},
            keyword="literal {page}", page=3,
        ), {"wd": "literal {page}", "query": "literal {page}:3"})
        for invalid in (
            {"wd": "{other}"},
            {"nested": {"wd": "{keyword}"}},
            {"body": ["{keyword}"]},
            {"access_token": "{keyword}"},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(RuleError):
                    render_json_body(invalid, keyword="Sample")

    def test_rule_rejects_unsafe_or_incomplete_post_declarations(self):
        base = {
            "name": "post_rule",
            "search": {
                "path": "$.list[*]",
                "url_template": "/search",
                "method": "POST",
                "body": {"wd": "{keyword}", "page": "{page}"},
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_name": {"path": "$.name"},
                },
            },
            "detail": {
                "path": "$.list[*]",
                "url_template": "/detail/{id}",
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_play_url": {"path": "$.url"},
                },
            },
        }
        self.assertEqual(validate_rule(base, path_kind="json", field_kind="json")["name"],
                         "post_rule")
        for invalid in (
            {**base, "search": {**base["search"], "method": "DELETE"}},
            {**base, "search": {**base["search"], "headers": {"Cookie": "secret"}}},
            {**base, "search": {**base["search"], "body": {"wd": "{other}"}}},
            {**base, "search": {**base["search"], "method": "GET"}},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(RuleError):
                    validate_rule(invalid, path_kind="json", field_kind="json")

    def test_static_registry_audits_and_isolates_source_rules(self):
        definition = {
            "name": "fixture_panwebshare",
            "version": 1,
            "adapter": "dsl_html",
            "rule": {
                "name": "fixture_panwebshare",
                "search": {
                    "selector": "li.video",
                    "url_template": "/search?wd={keyword}&page={page}",
                    "fields": {
                        "vod_id": {"selector": "a", "extract": "attr", "attr": "href"},
                        "vod_name": {"selector": "a"},
                    },
                },
                "detail": {
                    "selector": "main.detail",
                    "url_template": "/detail/{id}",
                    "fields": {
                        "vod_id": {"selector": "span.item-id"},
                        "vod_play_url": {"selector": "a", "extract": "attr", "attr": "href"},
                    },
                },
                "fields": {"vod_name": {"selector": "h1"}},
            },
        }
        registry = audit_registry([definition])
        refs = registry.references()
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].name, "fixture_panwebshare")
        self.assertEqual(len(refs[0].sha256), 64)
        ref, rule = registry.resolve("fixture_panwebshare", 1, adapter="dsl_html")
        self.assertEqual(ref.sha256, refs[0].sha256)
        rule["search"]["selector"] = "script"
        _, again = registry.resolve("fixture_panwebshare", 1)
        self.assertEqual(again["search"]["selector"], "li.video")
        self.assertEqual(REGISTRY.names(), (
            "fixture_cards", "fixture_json_cards", "fixture_json_post_cards",
            "fixture_xml_cards"))
        builtin_ref, builtin_rule = get_rule("fixture_cards", 1, adapter="dsl_html")
        self.assertEqual(builtin_ref.name, "fixture_cards")
        self.assertEqual(builtin_rule["search"]["selector"], "li.card")
        with self.assertRaises(RegistryError):
            get_rule("fixture_panwebshare", 1)

    def test_static_registry_rejects_unreviewed_or_malformed_rules(self):
        valid_rule = {
            "name": "fixture_rule",
            "search": {"selector": "li.video", "url_template": "/search?wd={keyword}&page={page}", "fields": {
                "vod_id": {"selector": "a", "extract": "attr", "attr": "href"},
                "vod_name": {"selector": "a"},
            }},
            "detail": {"selector": "main.detail", "url_template": "/detail/{id}", "fields": {
                "vod_id": {"selector": "span.item-id"},
                "vod_play_url": {"selector": "a", "extract": "attr", "attr": "href"},
            }},
        }
        base = {"name": "fixture_rule", "version": 1,
                "adapter": "dsl_html", "rule": valid_rule}
        for definition in (
            {**base, "version": True},
            {**base, "adapter": "remote_python"},
            {**base, "rule": {**valid_rule, "search": {"selector": "script:has(*)"}}},
            {**base, "rule": {**valid_rule, "detail": {"url_template": "https://elsewhere.invalid/x"}}},
            {**base, "rule": {**valid_rule, "extra": "ignored"}},
        ):
            with self.subTest(definition=definition):
                with self.assertRaises(RegistryError):
                    audit_registry([definition])
        with self.assertRaises(RegistryError):
            audit_registry([base, base])
        with self.assertRaises(RegistryError):
            audit_registry([base]).resolve("fixture_rule", 2)
        with self.assertRaises(RegistryError):
            audit_registry([base]).resolve("fixture_rule", 1, adapter="cms_json")

    def test_static_registry_uses_adapter_specific_document_paths(self):
        xml_rule = {
            "name": "fixture_xml",
            "search": {
                "path": "rss/list/video",
                "url_template": "/search?wd={keyword}&pg={page}",
                "fields": {
                    "vod_id": {"path": "id"},
                    "vod_name": {"path": "name"},
                },
            },
            "detail": {
                "path": "rss/list/video",
                "url_template": "/detail/{id}",
                "fields": {
                    "vod_id": {"path": "id"},
                    "vod_play_url": {"path": "dl"},
                },
            },
            "fields": {},
        }
        registry = audit_registry([{
            "name": "fixture_xml",
            "version": 1,
            "adapter": "cms_xml",
            "rule": xml_rule,
        }])
        self.assertEqual(registry.resolve("fixture_xml", 1)[1]["search"]["path"],
                         "rss/list/video")
        with self.assertRaises(RegistryError):
            audit_registry([{
                "name": "fixture_xml",
                "version": 1,
                "adapter": "cms_xml",
                "rule": {**xml_rule, "search": {"path": "rss//video"}},
            }])

    def test_static_document_rules_validate_paths_and_required_vod_fields(self):
        from quark_vod.spider_registry import REGISTRY

        json_ref, json_rule = REGISTRY.resolve(
            "fixture_json_cards", 1, adapter="cms_json")
        xml_ref, xml_rule = REGISTRY.resolve(
            "fixture_xml_cards", 1, adapter="cms_xml")
        post_ref, post_rule = REGISTRY.resolve(
            "fixture_json_post_cards", 1, adapter="cms_json")
        self.assertTrue(json_ref.fixture_only)
        self.assertTrue(xml_ref.fixture_only)
        self.assertTrue(post_ref.fixture_only)
        self.assertEqual(json_rule["search"]["fields"]["vod_id"]["path"], "$.id")
        self.assertEqual(xml_rule["search"]["fields"]["vod_id"]["path"], "id")
        self.assertEqual(post_rule["search"]["method"], "POST")

        invalid_json = {
            "name": "invalid_json",
            "search": {
                "path": "$.list[*]",
                "url_template": "/search?wd={keyword}&page={page}",
                "fields": {
                    "vod_id": {"path": "$..id"},
                    "vod_name": {"path": "$.name"},
                },
            },
            "detail": {
                "path": "$.list[*]",
                "url_template": "/detail/{id}",
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_play_url": {"path": "$.url"},
                },
            },
        }
        with self.assertRaises(RegistryError):
            audit_registry([{
                "name": "invalid_json",
                "version": 1,
                "adapter": "cms_json",
                "rule": invalid_json,
            }])

    def test_search_configuration_cannot_inject_dsl_rule_bodies(self):
        from quark_vod import search_plugins

        node = {
            "id": "fixture_spider",
            "provider": "spider",
            "spider": "panwebshare",
            "base": "https://spider.example.invalid",
            "rule": {"name": "untrusted", "fields": {}},
        }
        with self.assertRaises(search_plugins.PluginConfigError):
            search_plugins.snapshot_from_nodes([node])

    def test_dsl_node_must_reference_a_static_rule_and_fingerprint_its_hash(self):
        from quark_vod import search_plugins, spider_registry

        def definition(name_selector):
            return {
                "name": "fixture_cards",
                "version": 1,
                "adapter": "dsl_html",
                "rule": {
                    "name": "fixture_cards",
                    "search": {
                        "selector": "li.card",
                        "url_template": "/search?wd={keyword}&page={page}",
                        "fields": {
                            "vod_id": {"selector": "a", "extract": "attr", "attr": "data-id"},
                            "vod_name": {"selector": name_selector},
                        },
                    },
                    "detail": {
                        "selector": "main.detail",
                        "url_template": "/detail/{id}",
                        "fields": {
                            "vod_id": {"selector": "span.item-id"},
                            "vod_play_url": {"selector": "a.share", "extract": "attr", "attr": "href"},
                        },
                    },
                },
            }

        node = {
            "id": "dsl_fixture",
            "provider": "spider",
            "spider": "dsl_html",
            "spider_rule": "fixture_cards",
            "spider_rule_version": 1,
            "base": "https://spider.example.invalid",
        }
        first_registry = audit_registry([definition("a.title")])
        second_registry = audit_registry([definition("a.name")])
        with patch.object(spider_registry, "REGISTRY", first_registry):
            first = search_plugins.snapshot_from_nodes([node])
        with patch.object(spider_registry, "REGISTRY", second_registry):
            second = search_plugins.snapshot_from_nodes([node])
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(first.nodes[0].spider_rule, "fixture_cards")
        self.assertNotIn("_spider_rule_sha256", first.nodes[0].public_dict())
        for invalid in (
            {**node, "spider_rule_version": 2},
            {**node, "spider_rule": "unknown_rule"},
            {**node, "spider_rule": {"name": "injected", "rule": {}}},
            {**node, "spider": "cms_json"},
        ):
            with patch.object(spider_registry, "REGISTRY", first_registry):
                with self.assertRaises(search_plugins.PluginConfigError):
                    search_plugins.snapshot_from_nodes([invalid])


if __name__ == "__main__":
    unittest.main()
