"""Stable Compose entry point shared with the v4.0.0 release image."""

from quark_vod.infrastructure.database.init_volumes import VOLUMES, main, prepare

__all__ = ("VOLUMES", "main", "prepare")

if __name__ == "__main__":
    main()
