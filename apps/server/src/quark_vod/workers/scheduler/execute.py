"""Internal fixed task dispatcher. Public execution goes through automation_runner."""
import importlib
import sys
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import Busy

TASKS = {
    "ai_night_worker": ("quark_vod.workers.automation.ai_night_worker", ()),
    "rss_subscriber": ("quark_vod.workers.automation.rss_subscriber", ()),
    "auto_sync": ("quark_vod.integrations.hometheater.auto_sync", ("--full",)),
    "daily_update_and_prune": ("quark_vod.workers.automation.daily_update_and_prune", ()),
    "airing_chase": ("quark_vod.workers.automation.airing_chase", ()),
    "digest": ("quark_vod.workers.automation.vod_automation", ("digest",)),
    "quality_upgrade": ("quark_vod.workers.automation.vod_automation", ("upgrade",)),
    "douban_watchlist_sync": ("quark_vod.workers.automation.douban_watchlist_sync", ()),
    "wishlist_bot": ("quark_vod.workers.automation.wishlist_bot", ()),
}


def dispatch(task_id):
    """No dynamic code path or arbitrary arguments are accepted."""
    if task_id not in TASKS:
        raise ValueError("unknown task")
    module, args = TASKS[task_id]
    original_argv = sys.argv
    sys.argv = [module.rsplit(".", 1)[-1], *args]
    try:
        # Freeze settings once before importing any job modules.
        from quark_vod.integrations.hometheater import ai
        if task_id in {"ai_night_worker", "daily_update_and_prune", "airing_chase", "quality_upgrade"}:
            from quark_vod.infrastructure.config import config
            if not config.VOD_JELLYFIN_ENABLED:
                raise RuntimeError("Jellyfin integration must be explicitly enabled")
            if task_id in {"ai_night_worker", "daily_update_and_prune", "quality_upgrade"} and not config.VOD_MAINTENANCE_ENABLED:
                raise RuntimeError("maintenance must be explicitly enabled")
        target = importlib.import_module(module)
        if task_id == "rss_subscriber":
            from quark_vod.infrastructure.database.coordination import file_lock
            with file_lock("rss-subscriber"):
                target.run_subscriber()
            return 0
        if task_id == "douban_watchlist_sync":
            result = target.run_sync()
            return int(bool(result.get("errors")))
        if task_id == "wishlist_bot":
            result = target.poll_telegram()
            return int(bool(result.get("errors")))
        result = target.main()
        return result if type(result) is int else 0
    except Busy:
        return 75
    finally:
        sys.argv = original_argv
        db.close()


def main(argv=None):
    values = sys.argv[1:] if argv is None else argv
    if len(values) != 1 or values[0] not in TASKS:
        print("expected one fixed task ID", file=sys.stderr)
        return 2
    try:
        from quark_vod.infrastructure.config.automation_settings import get_settings
        from quark_vod.workers.scheduler.automation_child import registered_run
        from quark_vod.workers.scheduler.automation_runner import RETIRED
        if values[0] in RETIRED:
            return 1
        settings = get_settings()
        run = registered_run(values[0])
        if not settings["tasks"][values[0]]["enabled"] and not (run and run.get('manual_run') is True):
            print("task disabled", file=sys.stderr)
            return 1
        return dispatch(values[0])
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        print("task failed: " + type(exc).__name__, file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
