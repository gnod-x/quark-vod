"""Retired traditional-library entry point; no filesystem or network work."""

def run_sync(incremental=False):
    raise RuntimeError("traditional library integration is disabled permanently (retired)")


def run_post_scan_worker():
    raise RuntimeError("traditional library integration is disabled permanently (retired)")


if __name__ == "__main__":
    raise SystemExit("traditional library integration is retired")
