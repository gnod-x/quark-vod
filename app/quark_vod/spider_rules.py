"""随源码发布、经过 fixture 审核的声明式 Spider 规则。

这里的规则只描述解析结构，不包含代码、凭据或远程脚本。fixture_* 规则
使用仓库内的合成结构验证 DSL runtime；它们不是生产站点启用声明，真实站点
仍需单独采样并记录在接入台账中。
"""


STATIC_RULE_DEFINITIONS = (
    {
        "name": "fixture_cards",
        "version": 1,
        "adapter": "dsl_html",
        "fixture_only": True,
        "rule": {
            "name": "fixture_cards",
            "search": {
                "selector": "li.card",
                "url_template": "/search?wd={keyword}&page={page}",
                "next_selector": "a.next",
                "fields": {
                    "vod_id": {
                        "selector": "a.title",
                        "extract": "attr",
                        "attr": "data-id",
                    },
                    "vod_name": {"selector": "a.title"},
                },
            },
            "detail": {
                "selector": "div.record",
                "url_template": "/detail/{id}",
                "fields": {
                    "vod_id": {"selector": "span.item-id"},
                    "vod_name": {"selector": "h4.title"},
                    "vod_play_url": {
                        "selector": "a.share",
                        "extract": "attr",
                        "attr": "href",
                    },
                },
            },
        },
    },
    {
        "name": "fixture_json_cards",
        "version": 1,
        "adapter": "cms_json",
        "fixture_only": True,
        "rule": {
            "name": "fixture_json_cards",
            "search": {
                "path": "$.list[*]",
                "url_template": "/json/search?wd={keyword}&pg={page}",
                "page_count_path": "$.pagecount",
                "partial_path": "$.partial",
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_name": {"path": "$.name"},
                },
            },
            "detail": {
                "path": "$.list[*]",
                "url_template": "/json/detail/{id}",
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_name": {"path": "$.name"},
                    "vod_play_url": {"path": "$.play_url"},
                },
            },
        },
    },
    {
        "name": "fixture_xml_cards",
        "version": 1,
        "adapter": "cms_xml",
        "fixture_only": True,
        "rule": {
            "name": "fixture_xml_cards",
            "search": {
                "path": "rss/list/video",
                "url_template": "/xml/search?wd={keyword}&pg={page}",
                "page_count_path": "rss/list/@pagecount",
                "partial_path": "rss/list/@partial",
                "fields": {
                    "vod_id": {"path": "id"},
                    "vod_name": {"path": "name"},
                },
            },
            "detail": {
                "path": "rss/list/video",
                "url_template": "/xml/detail/{id}",
                "fields": {
                    "vod_id": {"path": "id"},
                    "vod_name": {"path": "name"},
                    "vod_play_url": {"path": "dl"},
                },
            },
        },
    },
    {
        "name": "fixture_json_post_cards",
        "version": 1,
        "adapter": "cms_json",
        "fixture_only": True,
        "rule": {
            "name": "fixture_json_post_cards",
            "search": {
                "path": "$.list[*]",
                "url_template": "/json/post-search",
                "method": "POST",
                "headers": {"Accept": "application/json"},
                "body": {"wd": "{keyword}", "pg": "{page}"},
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_name": {"path": "$.name"},
                },
            },
            "detail": {
                "path": "$.list[*]",
                "url_template": "/json/detail/{id}",
                "fields": {
                    "vod_id": {"path": "$.id"},
                    "vod_name": {"path": "$.name"},
                    "vod_play_url": {"path": "$.play_url"},
                },
            },
        },
    },
)
