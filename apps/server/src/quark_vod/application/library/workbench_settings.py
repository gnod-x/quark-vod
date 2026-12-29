"""Admin projection and update use case for workbench preferences."""
from quark_vod.application.library.workbench_library import WorkbenchError
from quark_vod.infrastructure.config import config, workbench_settings
from quark_vod.infrastructure.config.douban_feed import validate_feed


def _has(function):
    try:
        return bool(function())
    except (ValueError, OSError):
        return False


def public():
    try:
        value = workbench_settings.execution_snapshot()
    except workbench_settings.WorkbenchSettingsError as exc:
        raise WorkbenchError(exc.code, exc.status) from None
    warnings = []
    # Existing environment files may contain feed credentials; the Web only
    # accepts and exposes non-secret configuration. Never echo such values.
    try:
        workbench_settings.validate_rss(value["rss_url"])
    except workbench_settings.WorkbenchSettingsError:
        value["rss_url"] = ""
        warnings.append("服务器 RSS 地址含未获准或私密部分，请在服务器检查")
    try:
        for feed in value["douban_feeds"]:
            validate_feed(feed)
    except (ValueError, TypeError, AttributeError):
        value["douban_feeds"] = []
        warnings.append("服务器豆瓣配置无效，请在服务器检查")
    for key, href in value["integrations"].items():
        try:
            workbench_settings.validate_href(href)
        except workbench_settings.WorkbenchSettingsError:
            value["integrations"][key] = ""
            warnings.append("服务器集成链接需要检查")
    value.update(warnings=warnings)
    value.update(effective="next_task", secrets={
        "ai_configured": _has(config.load_cliproxy_token),
        "jellyfin_configured": _has(config.get_jellyfin2_key),
        "telegram_configured": _has(lambda: config._secret("TELEGRAM_BOT_TOKEN")),
        "wecom_configured": _has(lambda: config._secret("WECHAT_CALLBACK_TOKEN")) and _has(lambda: config._secret("WECHAT_ENCODING_AES_KEY")),
    })
    return value


def update(value):
    try:
        workbench_settings.save(value)
    except workbench_settings.WorkbenchSettingsError as exc:
        raise WorkbenchError(exc.code, exc.status) from None
    return public()
