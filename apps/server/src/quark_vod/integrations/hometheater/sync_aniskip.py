"""AniSkip command line and compatibility imports."""

import sys

from quark_vod.integrations.hometheater.aniskip import (
    ANILIST_URL, ANISKIP_URL, BANGUMI_URL, fetch_aniskip_single, fetch_json,
    map_seasons_to_mal, query_anilist_media, resolve_japanese_title,
)
from quark_vod.integrations.hometheater.skip_manager import (
    BASE_DIR, _segments, episode_items, scan_all_anime, sync_series, write_episode_timestamps,
)


if __name__ == "__main__":
    print(scan_all_anime() if len(sys.argv) < 2 or sys.argv[1] == "all" else sync_series(sys.argv[1]))
