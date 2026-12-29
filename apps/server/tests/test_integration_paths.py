#!/usr/bin/env python3
"""Explicit integration paths must override legacy host layout."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

APP = str(Path(__file__).resolve().parents[1] / "src")


class IntegrationPathTests(unittest.TestCase):
    def test_library_imports_are_independent_and_legacy_paths_share_state(self):
        code = """
import sys
from quark_vod.integrations.strm import strm_manager
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.domain.identity import aliases_from_detail
assert not any(name.startswith('quark_vod.engine.') for name in sys.modules)
assert 'quark_vod.application.automation.vod_automation' not in sys.modules
assert tmdb_populate.aliases_from_detail is aliases_from_detail

from quark_vod.application.library import workbench_metadata, workbench_people_images, work_metadata
from quark_vod.infrastructure.library import metadata_cleanup, protection, work_metadata as reader
assert not any(name.startswith('quark_vod.workers.') for name in sys.modules)
from quark_vod.workers.cleanup import cleanup, metadata_cleanup as legacy
from quark_vod.workers.automation import daily_update_and_prune as daily
from quark_vod.application.automation import vod_automation
from quark_vod.infrastructure.database import season_queue_queries
from quark_vod.application.automation import season_queue, season_preferences, notifier
from quark_vod.engine.matching import season_preferences as preferences
from quark_vod.infrastructure.logging import notifier as sender
assert legacy is metadata_cleanup is workbench_metadata.metadata_cleanup is workbench_people_images.metadata_cleanup
assert cleanup.protected_title is daily.title_protected is protection.title_protected
assert cleanup.jellyfin_viewing_items is protection.jellyfin_viewing_items
assert vod_automation.aliases_from_detail is aliases_from_detail
assert season_queue is season_queue_queries
assert season_preferences is preferences and notifier is sender
assert work_metadata.metadata is reader.metadata
"""
        with tempfile.TemporaryDirectory() as root:
            env = dict(PYTHONPATH=APP, VOD_BASE_DIR=root, VOD_ENV_FILE="", PYTHONDONTWRITEBYTECODE="1")
            subprocess.run([sys.executable, "-c", code], env=env, check=True)

    def test_explicit_database_is_the_only_cleanup_protection_source(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_"))}
            env.update(PYTHONPATH=APP, VOD_BASE_DIR=directory,
                       JELLYFIN2_DB=os.path.join(directory, "explicit.sqlite"),
                       VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
                       SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0")
            code = """
import os, sqlite3
from unittest.mock import patch
from quark_vod.infrastructure.config import config
from quark_vod.workers.cleanup import cleanup
assert cleanup.JF_DB == config.JELLYFIN2_DB
legacy = os.path.join(config.BASE_DIR, 'jellyfin2/config/data/jellyfin.db')
os.makedirs(os.path.dirname(legacy))
with sqlite3.connect(legacy) as con:
    con.executescript('CREATE TABLE BaseItems (Id INTEGER, Type TEXT, Name TEXT, SeriesName TEXT); CREATE TABLE UserData (ItemId INTEGER, IsFavorite INTEGER, Played INTEGER, PlayCount INTEGER, PlaybackPositionTicks INTEGER);')
    con.execute("INSERT INTO BaseItems VALUES (1,'Movie','legacy-only',NULL)")
    con.execute("INSERT INTO UserData VALUES (1,1,0,0,0)")
try:
    cleanup.get_protected_titles()
except RuntimeError:
    pass
else:
    raise AssertionError('missing explicit DB must not fall back to legacy DB')
with sqlite3.connect(config.JELLYFIN2_DB) as con:
    con.executescript('CREATE TABLE BaseItems (Id INTEGER, Type TEXT, Name TEXT, SeriesName TEXT); CREATE TABLE UserData (ItemId INTEGER, IsFavorite INTEGER, Played INTEGER, PlayCount INTEGER, PlaybackPositionTicks INTEGER);')
    con.execute("INSERT INTO BaseItems VALUES (1,'Movie','explicit-only',NULL)")
    con.execute("INSERT INTO UserData VALUES (1,1,0,0,0)")
with patch.object(cleanup.db, 'get_all_pinned_titles', return_value=[]):
    assert cleanup.get_protected_titles() == {'explicit-only'}
    with patch.object(cleanup, 'JF_DB', legacy):
        assert cleanup.get_protected_titles() == {'legacy-only'}
"""
            subprocess.run([sys.executable, "-c", code], env=env, check=True)

    def test_library_mapping_uses_custom_root_and_rejects_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_"))}
            env.update(PYTHONPATH=APP, VOD_BASE_DIR=directory,
                       VOD_CINEMA2_DIR=os.path.join(directory, "library"),
                       JELLYFIN_LIBRARY_ROOT="/media/custom", VOD_STARTUP_SCAN="0",
                       VOD_STARTUP_WRITE_PROBE="0", SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0")
            code = """
import os
from quark_vod.infrastructure.config import config
from quark_vod.workers.maintenance import repair_metadata
path = os.path.join(config.CINEMA2_DIR, 'movies', 'sample.strm')
assert repair_metadata.jellyfin_library_path(path) == '/media/custom/movies/sample.strm'
for invalid in (config.CINEMA2_DIR + '-other/sample.strm', os.path.join(config.CINEMA2_DIR, '..', 'outside.strm')):
    try:
        repair_metadata.jellyfin_library_path(invalid)
    except ValueError:
        pass
    else:
        raise AssertionError('sibling/traversal path must not map into library')
"""
            subprocess.run([sys.executable, "-c", code], env=env, check=True)


if __name__ == "__main__":
    unittest.main()
