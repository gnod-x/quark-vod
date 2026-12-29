"""CLI dispatch. Resolve paths before loading any application configuration."""

import argparse
import json
import os
import sys

from quark_vod import __version__


def _paths(values):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--env")
    parser.add_argument("--data-dir")
    args, remaining = parser.parse_known_args(values)
    if args.env:
        os.environ["VOD_ENV_FILE"] = os.path.abspath(args.env)
    if args.data_dir:
        os.environ["VOD_BASE_DIR"] = os.path.abspath(args.data_dir)
    return remaining


def _maintenance_parser(group, command, description):
    parser = argparse.ArgumentParser(
        prog=f"quark-vod {group} {command}", description=description, allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect only (default)")
    mode.add_argument("--apply", action="store_true", help="Apply verified changes")
    return parser


def _drives(values):
    if values and values[0] == "rebind-locks":
        from quark_vod.workers.maintenance.drive_runtime_maintenance import cli_main
        return cli_main(values)

    group = argparse.ArgumentParser(prog="quark-vod drives", allow_abbrev=False)
    group.add_argument("command", choices=("rebind-locks", "backfill-quark-owners"))
    command = group.parse_args(values[:1]).command
    parser = _maintenance_parser(
        "drives", command,
        "Recheck historical Quark target IDs. Apply takes the exclusive library lock. "
        "Run during a maintenance window.",
    )
    parser.add_argument(
        "--owner-backup-dir", metavar="DIR",
        help="Trusted snapshot of drive-owners/ from the same state database path",
    )
    parser.add_argument(
        "--adopt-legacy", action="store_true",
        help="Include legacy transfers without a recorded target ID in a frozen adoption plan",
    )
    parser.add_argument(
        "--expected-digest", metavar="HEX",
        help="Exact adoption_digest from --adopt-legacy --dry-run",
    )
    parser.add_argument("--json", action="store_true", help="Print a machine-readable report")
    args = parser.parse_args(values[1:])
    from quark_vod.infrastructure.database import coordination
    from quark_vod.workers.maintenance.quark_owner_backfill import backfill_quark_owners, validate_adoption

    options = dict(
        dry_run=not args.apply,
        adopt_legacy=args.adopt_legacy,
        expected_digest=args.expected_digest,
    )
    try:
        validate_adoption(**options)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        result = backfill_quark_owners(owner_backup_dir=args.owner_backup_dir, **options)
    except coordination.Busy:
        print(json.dumps({"ok": False, "code": "library_busy"}))
        return 1
    except Exception:
        # Native errors can contain absolute paths, request URLs or credentials.
        print(json.dumps({"ok": False, "code": "quark_inspection_failed"}))
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("夸克归属回填" if args.apply else "夸克归属预检")
        print(f"已扫描 {result['scanned']}，原有绑定 {result['already_owned']}，"
              f"核验通过 {result['eligible']}，写入 {result['applied']}，保留待查 {result['rejected']}")
        if result.get("code") == "digest_mismatch":
            print("digest_mismatch，候选为空或预检摘要已变化，未写入任何归属文件")
        elif result["adoption_digest"]:
            print("认领摘要", result["adoption_digest"])
        print("待查原因", json.dumps(result["reasons"], ensure_ascii=False))
        print("云端只读对账", json.dumps(result["reconciliation"], ensure_ascii=False))
    return int(args.apply and (result["rejected"] > 0 or result.get("ok") is False))


def _locks(values):
    group = argparse.ArgumentParser(prog="quark-vod locks", allow_abbrev=False)
    group.add_argument("command", choices=("prune",))
    command = group.parse_args(values[:1]).command
    parser = _maintenance_parser(
        "locks", command, "Inspect idle library lock files. Stop all writers before removal.",
    )
    parser.add_argument("--writers-stopped", action="store_true",
                        help="Confirm all API, worker and other writers are stopped")
    args = parser.parse_args(values[1:])
    if args.apply and not args.writers_stopped:
        parser.error("--apply requires --writers-stopped")
    from quark_vod.infrastructure.database import coordination, lock_maintenance

    try:
        result = lock_maintenance.prune_lock_files(
            dry_run=not args.apply, writers_stopped=args.writers_stopped,
        )
    except (coordination.Busy, OSError):
        print(json.dumps({"ok": False, "code": "lock_directory_unavailable"}))
        return 1
    print(json.dumps(result))
    return int(result["errors"] > 0)


def main(argv=None):
    values = _paths(sys.argv[1:] if argv is None else argv)
    command = values[0] if values else "serve"
    if command == "drives":
        return _drives(values[1:])
    if command == "locks":
        return _locks(values[1:])
    if command == "jobs":
        from quark_vod.workers.scheduler.automation_runner import cli_main
        return cli_main(values[1:])
    if command == "nfo":
        from quark_vod.application.library.nfo_aliases import cli_main
        return cli_main(values[1:])

    parser = argparse.ArgumentParser(
        prog="quark-vod", allow_abbrev=False,
        description="Quark VOD API and maintenance. Global options --env and --data-dir apply to all commands.",
    )
    parser.add_argument("command", nargs="?", choices=["serve", "jobs", "drives", "locks", "nfo"],
                        default="serve")
    parser.add_argument("--host", help="Bind address (default: VOD_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, help="Listen port (default: VOD_PORT or 8099)")
    parser.add_argument("--version", action="version", version=f"Quark VOD {__version__}")
    args = parser.parse_args(values)
    if args.command != "serve":
        parser.error("--host and --port are only supported for serve")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.host:
        os.environ["VOD_HOST"] = args.host
    if args.port:
        os.environ["VOD_PORT"] = str(args.port)
    import uvicorn
    from quark_vod.infrastructure.config import config

    uvicorn.run("quark_vod.main:create_app", factory=True, host=config.HOST,
                port=config.PORT, workers=1, log_config=None, access_log=False)
