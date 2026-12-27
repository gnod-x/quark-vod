"""随源码发布、经过 fixture 审核的声明式 Spider 规则。

这里的规则只描述解析结构，不包含代码、凭据或远程脚本。production 规则
固定审核过的 HTTPS origin，并有独立合成回归与低频协议证据；它们仍不是
生产启用或文件可用声明。fixture_* 规则仅用于合成测试。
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
    {
        "name": "huajuan_mx",
        "version": 1,
        "adapter": "dsl_html",
        "tier": "production",
        "origins": ("https://www.huanjuanwp.shop",),
        "rule": {
            "name": "huajuan_mx",
            "search": {
                "selector": "div.module-card-item",
                "url_template": "/index.php/vod/search.html?wd={keyword}&page={page}",
                "id_template": "/index.php/vod/detail/id/{id}.html",
                "next_selector": "a.page-next",
                "fields": {
                    "vod_id": {
                        "selector": "div.module-card-item-title a",
                        "extract": "attr",
                        "attr": "href",
                    },
                    "vod_name": {"selector": "div.module-card-item-title a"},
                },
            },
            "detail": {
                "selector": "body",
                "url_template": "/index.php/vod/detail/id/{id}.html",
                "fields": {
                    "vod_id": {
                        "selector": "span.mac_ulog_set",
                        "extract": "attr",
                        "attr": "data-id",
                    },
                    "vod_name": {"selector": "div.module-info-heading h1"},
                    "vod_play_url": {
                        "selector": "a.down-card-url",
                        "extract": "attr",
                        "attr": "href",
                        "all": True,
                    },
                },
            },
        },
    },
)
