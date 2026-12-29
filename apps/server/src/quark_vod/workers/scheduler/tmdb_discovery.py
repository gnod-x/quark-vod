"""Isolated daily discovery process. Always use the same gate as staged publication."""

from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.application.automation import vod_automation


def main(argv=None):
    return tmdb_populate.discover(argv, gate_media=vod_automation.gate_media)


if __name__ == "__main__":
    raise SystemExit(main())
