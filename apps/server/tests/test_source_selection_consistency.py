"""End-to-end selection safety, with fake files and isolated local state."""
import json
import collections
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

BASE = tempfile.TemporaryDirectory(prefix="vod-exact-selection-")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.update(VOD_BASE_DIR=BASE.name, VOD_ENV_FILE="", AI_PARSE_ENABLED="0",
                  QUARK_COOKIE="synthetic-account", VOD_JELLYFIN_ENABLED="0")

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search_ai
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_bindings, source_resolution
from quark_vod.engine.matching import source_identity as si, selection_snapshot as snapshot
from quark_vod.engine.transfer import library_context, strm_activation
from quark_vod.integrations.strm import strm_manager
from quark_vod.api.admin import transfer_admin_api
from quark_vod.domain.transfer_errors import TransferNeedsReview
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.identity import Work
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.matching.source_selection import supplemental_candidates
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.application.cinema import gateway, jobs, library, sources, state

TITLE = "生化危机：爆发夜 (2026)"
CAT = "欧美大片"
URL = "https://pan.quark.cn/s/synthetic-match"
NFO = (
    "<movie><title>生化危机：爆发夜</title><originaltitle>Resident Evil</originaltitle>"
    "<year>2026</year><runtime>94</runtime><tmdbid>42</tmdbid></movie>"
)


def video(name, fid="file", parent=""):
    return {"file_name": name, "fid": fid, "parent_fid": "parent", "size": 3 * 1024**3,
            "relative_path": parent + "/" + name if parent else name}


def inventory():
    parent = "生化危机：爆发夜 .HDR&杜比视界(2026)4K"
    return [
        video("2026.1080p人工中字.2.0版本.mkv", "manual", parent),
        dict(video("Resident.Evil.2026.2160p.iTunes.WEB-DL.DDP5.1.Atmos.DV.HDR10+.H.265.mp4",
                   "itunes", parent), video_width=3832, video_height=1600),
        video("Resident.Evil.2026.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.mp4", "amzn", parent),
    ]


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        self.addCleanup(db.close)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BASE.name)))
        self.enterContext(patch.multiple(
            config, DATA_DIR=str(self.root / "data"), STATE_DB=str(self.root / "data/state.db"),
            CINEMA2_DIR=str(self.root / "cinema"), LOG_DIR=str(self.root / "logs"),
        ))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("no network")))
        self.folder = self.root / "cinema" / CAT / TITLE
        self.folder.mkdir(parents=True)
        self.nfo = self.folder / "movie.nfo"
        self.nfo.write_text(NFO)
        self.work = Work(CAT, TITLE)
        self.portal = {"folder": TITLE, "season": 0, "episode": 0, "detail": {}, "item": {
            "cat": CAT, "id": 42, "title": TITLE[:-7], "original_title": "Resident Evil",
            "media_type": "movie", "year": "2026",
        }}
        self.context = sources._source_context(self.portal)
        self.candidate = SimpleNamespace(name=TITLE, share_url=URL)
        self.service = TransferService(QuarkDrive(Mock()))
        self.files = inventory()
        self.target = self.files[-1]
        self.payload = {"cat": CAT, "title": TITLE, "season": 0, "episode": 0,
                        "selected_fid": "amzn", "share_title": TITLE, "share_url": URL}

    def local(self):
        return library_context.library_work_context(*self.work.args)

    def resolve(self, files, **options):
        return si.resolve_inventory(self.service, files, self.local(), share_title=TITLE, **options)

    def issue(self):
        preview = snapshot.capture(self.portal, self.context, self.candidate, self.target)
        return snapshot.issue(preview, self.payload)

    def test_original_english_name_survives_directory_lookup_and_exact_recheck(self):
        self.assertNotEqual(self.work.title, TITLE)
        local = self.local()
        self.assertEqual((local.tmdb_id, local.aliases, local.runtime_minutes),
                         (42, ("Resident Evil",), 94))
        self.assertEqual(local.library_location, (CAT, TITLE))
        self.assertFalse(Path(config.STATE_DB).exists())
        self.assertEqual(strm_manager.library_search_identity(CAT, TITLE, 0),
                         strm_manager.library_search_identity(CAT, self.work.title, 0))
        for context in (self.context, local):
            result = si.resolve_inventory(self.service, self.files, context, share_title=TITLE)
            self.assertEqual({v["share"]["fid"] for v in result.matches}, {"amzn", "itunes"})
            for item in self.files:
                exact = si.resolve_inventory(self.service, self.files[::-1], context,
                                             selected_fid=item["fid"], share_title=TITLE)
                self.assertEqual(exact.decisions, result.decisions)
                self.assertEqual(bool(exact.matches), item["fid"] != "manual")
        self.assertFalse(si.resolve_inventory(self.service, self.files, self.local_with_hdr(),
                                              selected_fid="itunes").matches)

    def local_with_hdr(self):
        return library_context.library_work_context(*self.work.args, variant="hdr")

    def test_yearless_movie_folder_keeps_its_path_but_uses_the_tmdb_year(self):
        folder = self.portal["item"]["title"]
        self.folder.rename(self.folder.with_name(folder))
        work = dict(self.portal, folder=folder)
        local = library_context.library_work_context(CAT, folder, 0, 0)
        portal = sources._source_context(work)
        self.assertEqual(local.library_location, (CAT, folder))
        self.assertEqual(work["folder"], folder)
        self.assertEqual(source_bindings.work_key(portal), source_bindings.work_key(local))
        for year, expected in ((2002, False), (2026, True)):
            with self.subTest(year=year):
                item = video(f"Resident.Evil.{year}.1080p.AMZN.WEB-DL.DDP5.1.H264.mkv")
                profile = dict(share_profile._empty("ok"), files=[item])
                summary = sources._profile_summary(profile, work, TITLE, transfer=self.service)
                self.assertEqual(summary["can_auto_select"], expected)
                selected = self.service.select_share_video(
                    [item], local.title, 0, 0, selected_fid=item["fid"], work_context=local)
                self.assertEqual(bool(selected), expected)
        preview = snapshot.capture(work, portal, self.candidate, self.target)
        ref = snapshot.issue(preview, dict(self.payload, title=folder))
        snapshot.verify(ref, Work(CAT, folder), local, URL, TITLE, "amzn")

    def test_conflicting_movie_folder_and_catalog_years_do_not_enable_selection(self):
        work = dict(self.portal, folder=TITLE.replace("2026", "2002"))
        old = video("Resident.Evil.2002.1080p.mkv")
        context = sources._source_context(work)
        result = si.resolve_inventory(self.service, [old, self.target], context)
        self.assertFalse(result.matches)
        self.assertEqual({row.code for row in result.decisions.values()}, {"metadata_conflict"})

    def test_yearless_alias_reconciliation_keeps_the_dated_confirmation(self):
        folder = self.portal["item"]["title"]
        self.folder.rename(self.folder.with_name(folder))
        path = self.folder.with_name(folder) / "movie.nfo"
        path.write_text(NFO.replace("</movie>", "<aka>另一个别名</aka></movie>"))
        detail = dict(self.portal["item"], release_date="2026-09-01",
                      alternative_titles={"titles": [{"title": "另一个别名", "iso_3166_1": "AU"}]})
        db.upsert_staging_media(42, CAT, folder, "2026", "movie",
                                metadata={"item": detail, "detail": detail})
        portal = sources._source_context(dict(self.portal, folder=folder, detail=detail))
        local = library_context.library_work_context(CAT, folder, 0, 0)
        self.assertNotEqual(local.aliases, portal.aliases)
        manual = self.files[0]
        directory = manual["relative_path"].rsplit("/", 1)[0]
        mapping, _, _ = source_resolution.plan_confirmation(
            self.service, self.files, portal, directory, single_key=si.file_key(manual))
        revision, _ = source_bindings.binding_status(URL, portal, self.files)
        source_bindings.confirm(URL, portal, self.files, directory, mapping, revision)
        self.assertIn(si.file_key(manual), source_bindings.get_bindings(URL, local, self.files))

    def test_movie_rejects_explicit_episode_before_ranking_or_exact_selection(self):
        episode = dict(video(
            "Resident.Evil.2026.S01E03.2160p.iTunes.WEB-DL.DDP5.1.HDR10.HEVC.mkv",
            "episode", TITLE), video_width=3840, video_height=2160, duration=2700)
        for variant in ("", "hdr"):
            work = dict(self.portal, variant=variant)
            local = library_context.library_work_context(*self.work.args, variant=variant)
            for listing in ([episode], [episode, self.target], [self.target, episode]):
                with self.subTest(variant=variant, files=[f["fid"] for f in listing]):
                    expected = not variant and self.target in listing
                    profile = dict(share_profile._empty("ok"), files=listing)
                    summary = sources._profile_summary(profile, work, TITLE, transfer=self.service)
                    self.assertEqual(summary["can_auto_select"], expected)
                    for context in (sources._source_context(work), local):
                        result = si.resolve_inventory(self.service, listing, context, share_title=TITLE)
                        self.assertEqual([x["share"]["fid"] for x in result.matches],
                                         ["amzn"] if expected else [])
                        exact = si.resolve_inventory(self.service, listing, context,
                                                     share_title=TITLE, selected_fid="episode")
                        self.assertFalse(exact.matches)
                        self.assertEqual(exact.selection_code, "ambiguous_episode")
        with self.assertRaises(source_resolution.IdentityResolutionError):
            source_resolution.plan_confirmation(self.service, [episode], self.local(), TITLE,
                                                single_key=si.file_key(episode))

    def test_movie_episode_markers_do_not_reach_save(self):
        drive = self.service.drive
        drive.ensure_ready = Mock()
        drive.resolve_share = Mock(return_value=("fixture", "synthetic-match", []))
        drive.prepare_save = Mock(side_effect=AssertionError("episode reached prepare_save"))
        drive.submit_save = Mock()
        for marker in ("S01E01", "S02E03", "S01E2010", "EP03", "第03集", "S01", "第二季"):
            with self.subTest(marker=marker):
                item = video(f"Resident.Evil.2026.{marker}.1080p.mkv", "ep")
                self.service.share_files = Mock(return_value=[item])
                with self.assertRaises(snapshot.SelectionError) as error:
                    self.service.transfer(*self.work.args, URL, share_title=TITLE)
                self.assertEqual(error.exception.code, "ambiguous_episode")
        drive.prepare_save.assert_not_called()
        drive.submit_save.assert_not_called()

    def test_movie_cannot_inherit_an_episode_or_season_directory(self):
        for label in ("Resident.Evil.2026.S01E03", "第二季", "Season 2", "EP03"):
            with self.subTest(label=label):
                item = video("Resident.Evil.2026.1080p.mkv", parent=label)
                for bindings in ({}, {si.file_key(item): {"episode": 0}}):
                    result = self.resolve([item], bindings=bindings)
                    self.assertEqual(result.decisions[si.file_key(item)].code, "ambiguous_episode")
        self.assertFalse(si.resolve_inventory(
            self.service, [video("1080p.HEVC.mkv")], self.local(),
            share_title="Resident.Evil.2026.S01E03").matches)

    def test_movie_title_and_audio_numbers_are_not_episode_markers(self):
        for title in ("第20条", "Movie 43", "E.T."):
            with self.subTest(title=title):
                context = si.WorkContext(title + " (2026)")
                item = video(title + ".2026.1080p.WEB-DL.AC3.2.0.mkv")
                self.assertTrue(si.resolve_inventory(self.service, [item], context).matches)

    def test_real_directory_is_retained_on_activation_and_variant_creation(self):
        path = self.folder / (TITLE + ".strm")
        path.write_text(strm_manager.pending_prefix() + "?s=0&e=0")
        db.save_strm_map(CAT, TITLE, 0, 0, str(path))
        with patch.object(strm_manager, "trigger_jellyfin_refresh_item"):
            strm_activation.activate(*self.work.args, "https://example.invalid/fixture.mp4")
        self.assertEqual(db.get_strm_path(CAT, TITLE, 0, 0), str(path))
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM strm_map").fetchone()[0], 1)
        version = strm_manager.ensure_variant(*self.work.args, "sdr")
        self.assertEqual(Path(version).parent, self.folder)
        self.assertFalse((self.folder.parent / self.work.title).exists())

    def test_conflicting_or_ambiguous_nfo_cannot_supply_identity(self):
        for body in (
            NFO.replace("2026", "2002"),
            NFO.replace("<title>生化危机：爆发夜", "<title>另一部"),
            NFO.replace("<year>", '<uniqueid type="tmdb">99</uniqueid><year>'),
            NFO.replace("movie", "tvshow"),
            NFO + " " * (128 * 1024),
        ):
            self.nfo.write_text(body)
            self.assertEqual(self.local().metadata_issue, "metadata_conflict")
            self.assertFalse(self.resolve(self.files).matches)
        self.nfo.write_text(NFO)
        duplicate = self.folder.parent / self.work.title
        duplicate.mkdir()
        self.assertEqual(self.local().metadata_issue, "metadata_conflict")
        self.assertFalse(self.local().aliases)

    def test_raw_sanitization_and_episode_metadata_use_physical_names(self):
        folder = self.folder.parent / "星际 航线 (2026)"
        folder.mkdir()
        (folder / "movie.nfo").write_text(NFO.replace("生化危机：爆发夜", "星际:航线"))
        self.assertEqual(library_context.library_work_context(CAT, folder.name, 0, 0).tmdb_id, 42)
        season = self.folder / "Season 01"
        season.mkdir()
        (self.folder / "tvshow.nfo").write_text(NFO.replace("movie", "tvshow"))
        (season / "episode.nfo").write_text(
            "<episodedetails><season>1</season><episode>3</episode>"
            "<title>第三集</title><aired>2026-12-22</aired></episodedetails>"
        )
        ctx = library_context.library_work_context(CAT, self.work.title, 1, 3)
        self.assertEqual((ctx.tmdb_id, ctx.episode_title, ctx.aired), (42, "第三集", "20261222"))

    def test_slash_is_only_a_comparison_key_never_an_input_path(self):
        from quark_vod.application.library.work_metadata import library_directory

        folder = self.folder.parent / "分隔／符"
        folder.mkdir()
        (folder / "tvshow.nfo").write_text(
            "<tvshow><title>分隔／符</title><tmdbid>50</tmdbid></tvshow>")
        season = folder / "Season 01"
        season.mkdir()
        (season / "one.nfo").write_text(
            "<episodedetails><season>1</season><episode>1</episode>"
            "<title>开篇</title></episodedetails>"
        )
        self.assertEqual(library_directory(CAT, "分隔/符"), folder)
        ctx = library_context.library_work_context(CAT, "分隔/符", 1, 1)
        self.assertEqual((ctx.tmdb_id, ctx.episode_title), (50, "开篇"))
        for invalid in ("/tmp", "new/path", "..", "../outside", "a/../../b"):
            self.assertIsNone(library_directory(CAT, invalid))
            self.assertIsNone(library_directory("missing", invalid))
        self.assertIsNone(library_directory("../elsewhere", TITLE))
        (self.folder.parent / "替身").symlink_to(self.folder)
        self.assertIsNone(library_directory(CAT, "替身"))

    def test_known_channels_and_unexplained_tail(self):
        for audio in ("AC3 2.0", "AC3.5.1", "DDP5.1", "DTS-HD.MA.7.1", "AAC.2.0"):
            item = video("Resident Evil.2026.1080p.SDR.24fps.AVC." + audio + ".mkv")
            with self.subTest(audio=audio):
                self.assertEqual(self.resolve([item]).state, "matched")
        for suffix in ("-XYZ", ".XYZ", ".2.0版本", ".AC3 2.0版本", ".NovaPlay.WEB-DL"):
            item = video("Resident.Evil.2026.1080p" + suffix + ".mp4")
            self.assertEqual(self.resolve([item]).state, "needs_resolution", suffix)

    def test_hard_conflicts_win_even_after_manual_confirmation(self):
        for name in ("Resident.Evil.2026.1080p-Part2", "Resident.Evil.2026.1080p.Part.2",
                     "Resident.Evil.2026.1080p_ParT2", "Resident.Evil.2.2026.1080p",
                     "Resident.Evil.2002.1080p", "Resident.Evil.2026.Directors.Cut",
                     "Resident.Evil.2026.Trailer"):
            item = video(name + ".mkv")
            with self.subTest(name=name):
                self.assertFalse(self.resolve([item], bindings={si.file_key(item): {"episode": 0}}).matches)

    def test_partial_and_duplicate_id_do_not_prove_uniqueness(self):
        leaf = video("1080p.HEVC.mkv")
        self.assertEqual(self.resolve([leaf]).state, "matched")
        self.assertEqual(self.resolve([leaf], complete=False).state, "incomplete")
        self.assertEqual(self.resolve([leaf]).state, "matched")
        for files in ([], [self.target, dict(self.target, relative_path="changed")]):
            result = self.resolve(files, selected_fid="amzn")
            self.assertFalse(result.matches)
            self.assertEqual(result.selection_code, "selection_stale")
        mixed = [leaf, video("2160p.HEVC.mkv", "other")]
        with self.assertRaises(source_resolution.IdentityResolutionError):
            source_resolution.plan_confirmation(self.service, mixed, self.local(), "")
        plan = source_resolution.plan_confirmation(
            self.service, mixed, self.local(), "", single_key=si.file_key(leaf))
        self.assertEqual(len(plan[0]), 1)

    def test_movie_suggestion_is_bounded_informational_and_never_saves(self):
        rare = video("Resident.Evil.2026.2160p.NovaPlay.WEB-DL.mkv", "never-in-prompt")
        files = [rare, self.target]
        with patch.object(search_ai, "is_available", return_value=True), \
             patch.object(search_ai, "_cache_get", return_value=None), \
             patch.object(search_ai, "_cache_put"), \
             patch.object(search_ai, "_chat_completion") as chat:
            chat.return_value = {"items": [{"i": 0, "role": "platform"}]}
            result = source_resolution.contextual_suggestions(self.local(), files)
            self.assertIn("疑似发行平台", result["message"])
            self.assertFalse(result["suggestions"])
            self.assertNotIn(rare["fid"], str(chat.call_args))
            self.assertNotIn(self.target["file_name"], str(chat.call_args))
            chat.return_value = {"items": [{"i": 99, "role": "alias"}]}
            self.assertEqual(source_resolution.contextual_suggestions(
                self.local(), files)["state"], "error")
        self.assertFalse(self.resolve(files, selected_fid=rare["fid"]).matches)
        self.assertFalse(Path(config.DATA_DIR, "source-bindings.json").exists())

    def test_summary_is_local_and_keeps_pending_beside_matches(self):
        profile = dict(share_profile._empty("ok"), files=self.files)
        with patch.object(search_ai, "is_available", return_value=True), \
             patch.object(search_ai, "_chat_completion") as model:
            for files in (self.files[:1], self.files):
                summary = share_profile.summarize_profile(
                    dict(profile, files=files), transfer=self.service, title=TITLE,
                    work_context=self.local(), share_title=TITLE, include_tree=True,
                )
            model.assert_not_called()
        public = share_profile.public_summary(summary)
        self.assertEqual((public["match_count"], public["pending_count"]), (2, 1))
        self.assertTrue(public["can_auto_select"])
        self.assertEqual(public["reasons"][0]["code"], "ambiguous_edition")
        self.target["duration"] = 5189
        comparison = share_profile.summarize_profile(
            profile, transfer=self.service, title=TITLE, work_context=self.local(), include_tree=True)
        self.assertEqual((comparison["runtime_minutes"], comparison["duration_warnings"]), (94, 1))
        self.assertEqual(comparison["match_count"], 2)
        self.assertNotIn("fid", json.dumps(public))

    def test_snapshot_cannot_be_replayed_after_an_independent_process_claims_it(self):
        ref = self.issue()
        path = Path(config.DATA_DIR, "source-selection", "selection-snapshots.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for secret in (URL, ref, self.target["file_name"], "synthetic-account"):
            self.assertNotIn(secret, path.read_text())
        source = """
import json,sys
from quark_vod.engine.transfer import library_context
from quark_vod.engine.matching import selection_snapshot
from quark_vod.domain.identity import Work
p = json.load(sys.stdin)
w = Work(p['cat'], p['title'])
context, sig = selection_snapshot.verify(p['ref'], w, library_context.library_work_context(*w.args),
    p['share_url'], p['share_title'], p['selected_fid'])
assert context.tmdb_id == 42 and len(sig) == 64
"""
        env = dict(os.environ, VOD_BASE_DIR=str(self.root), VOD_DATA_DIR=config.DATA_DIR,
                   VOD_CINEMA2_DIR=config.CINEMA2_DIR, PYTHONPATH=str(ROOT / "src"))
        subprocess.run([sys.executable, "-B", "-c", source], check=True, env=env,
                       input=json.dumps(dict(self.payload, ref=ref)), text=True, timeout=15)
        with self.assertRaises(snapshot.SelectionError):
            snapshot.verify(ref, self.work, self.local(), URL, TITLE, "amzn")

    def test_scope_expiry_and_identity_changes_block_before_save(self):
        for key, value in (("season", 1), ("share_url", URL + "2"), ("selected_fid", "itunes"),
                           ("share_title", "other"), ("variant", "sdr")):
            preview = snapshot.capture(self.portal, self.context, self.candidate, self.target)
            with self.assertRaises((ValueError, snapshot.SelectionError)):
                snapshot.issue(preview, dict(self.payload, **{key: value}))
        ref = self.issue()
        with patch.object(snapshot.time, "time", return_value=10**10), \
             self.assertRaises(snapshot.SelectionError):
            snapshot.verify(ref, self.work, self.local(), URL, TITLE, "amzn")
        ref = self.issue()
        self.nfo.write_text(NFO.replace(">42<", ">99<"))
        with self.assertRaisesRegex(snapshot.SelectionError, "资料不一致"):
            snapshot.verify(ref, self.work, self.local(), URL, TITLE, "amzn")

    def test_gateway_file_choice_preserves_signature_without_public_ids(self):
        selected = dict(work=self.portal, candidate=self.candidate)
        summary = share_profile.summarize_profile(dict(share_profile._empty("ok"), files=self.files),
            transfer=self.service, title=TITLE, work_context=self.context, include_tree=True)
        with patch.object(sources, "_selected", return_value=selected), \
             patch.object(sources, "_inspect_profile", return_value={
                 "state": "matched", "summary": summary, "quality": {}}), \
             patch.object(sources, "_source_identity_options", return_value=[]):
            result = sources.list_source_files({})
        chosen = next(row for row in result["files"] if row["name"] == self.target["file_name"])
        child = state._recall(state._candidates, chosen["token"])
        self.assertNotIn("selection", chosen)
        self.assertNotIn("fid", chosen)
        self.assertEqual(child["selection"]["file"], source_bindings.signature(self.target))
        with patch.object(config, "get_admin_token", return_value="synthetic-only"), \
             patch.object(gateway.api_http, "urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
            gateway._core_resolve(child)
            body = json.loads(request.call_args.args[0].data)
        self.assertNotIn("aliases", body)
        self.assertEqual(body["selected_fid"], "amzn")
        ctx, proof = snapshot.verify(body["selection_ref"], self.work, self.local(), URL, TITLE, "amzn")
        self.assertEqual(ctx.tmdb_id, 42)
        self.assertEqual(proof, source_bindings.signature(self.target))

    def test_changed_file_or_parent_stops_before_any_cloud_mutation(self):
        service = self.service
        service.drive.ensure_ready = Mock()
        service.drive.ensure_root = Mock()
        service.drive.submit_save = Mock()
        service.drive.prepare_save = Mock()
        service.drive.resolve_share = Mock(return_value=("fixture", "synthetic-match", []))
        service.share_files = Mock()
        for change in ({"parent_fid": "new"}, {"file_name": "changed.mkv"},
                       {"size": 4 * 1024**3}, {"ban": True}, {"relative_path": "new/movie.mkv"}):
            service.share_files.return_value = [dict(self.target, **change)]
            with self.assertRaisesRegex(snapshot.SelectionError, "文件已变化"):
                service.transfer(*self.work.args, URL, selected_fid="amzn", share_title=TITLE,
                                 selection_ref=self.issue())
        service.drive.prepare_save.assert_not_called()
        service.drive.ensure_root.assert_not_called()
        service.drive.submit_save.assert_not_called()
        self.assertIsNone(db.get_transfer(*self.work.args)["save_started_at"])

    def test_in_flight_job_is_only_reused_for_the_same_selection(self):
        first = dict(work=self.portal, candidate=self.candidate, selected_fid="amzn")
        second = dict(first, selected_fid="itunes")
        with patch.object(jobs, "_jobs", collections.OrderedDict()), \
             patch.object(jobs, "_pool"), patch.object(jobs, "_slots"), \
             patch.object(jobs, "_selected", side_effect=[first, first, second]):
            original = jobs.add_to_library({})
            self.assertEqual(jobs.add_to_library({})["job"], original["job"])
            with self.assertRaisesRegex(ValueError, "其他文件"):
                jobs.add_to_library({})
            self.assertEqual(jobs._pool.submit.call_count, 1)

    def test_replacement_shares_only_the_same_operation_and_uses_inspected_fid(self):
        preview = snapshot.capture(self.portal, self.context, self.candidate, self.target)
        selected = dict(work=self.portal, candidate=self.candidate, selection=preview,
                        inspection={"fid": self.target["fid"]})
        with patch.object(jobs, "_jobs", collections.OrderedDict()), \
             patch.object(jobs, "_pool"), patch.object(jobs, "_slots"), \
             patch.object(jobs, "_selected", return_value=selected):
            first = jobs.replace_to_library({})
            self.assertEqual(jobs.replace_to_library({})["job"], first["job"])
            with self.assertRaises(ValueError):
                jobs.replace_to_library({"reason": "wrong_episode"})
            with self.assertRaises(ValueError):
                jobs.add_to_library({})
            self.assertEqual(jobs._pool.submit.call_count, 1)
        with patch.object(config, "get_admin_token", return_value="synthetic-only"), \
             patch.object(gateway.api_http, "urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
            gateway._core_resolve(selected, replace=True)
            payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["selected_fid"], self.target["fid"])
        _, signature = snapshot.verify(payload["selection_ref"], self.work, self.local(),
                                       URL, TITLE, self.target["fid"], replacing=True)
        self.assertEqual(signature, source_bindings.signature(self.target))

    def test_failure_receipt_whitelists_reason_and_survives_restart(self):
        ident = "synthetic-job"
        jobs._job_receipt(ident, {
            "key": (CAT, TITLE, 0, 0), "stage": "failed", "reason_code": "selection_stale",
            "work": self.portal, "choice": (URL, "amzn"), "message": "sensitive source",
        })
        restored = jobs.job_status(ident)
        self.assertEqual(restored["state"], "failed")
        self.assertEqual(restored["reason_code"], "selection_stale")
        self.assertIn("重新查包", restored["message"])
        text = Path(config.DATA_DIR, "cinema-jobs.json").read_text()
        for private in (URL, "sensitive source", "amzn"):
            self.assertNotIn(private, text)

    def test_fresh_enumeration_blocks_a_second_unidentified_feature(self):
        item = video("1080p.HEVC.mkv")
        self.service.drive.inventory_scope = Mock(return_value=("scope", "account"))
        first = self.service.share_files("mock", "scope", [item])
        preview = snapshot.capture(self.portal, self.context, self.candidate, first[0])
        proof = snapshot.issue(preview, dict(self.payload, selected_fid=item["fid"]))
        self.service.drive.ensure_ready = Mock()
        self.service.drive.resolve_share = Mock(return_value=(
            "mock", "scope", [item, video("2160p.HEVC.mkv", "other")]))
        self.service.drive.prepare_save = Mock()
        with self.assertRaisesRegex(snapshot.SelectionError, "多个"):
            self.service.transfer(*self.work.args, URL, selected_fid=item["fid"],
                                  share_title=TITLE, selection_ref=proof)
        self.service.drive.prepare_save.assert_not_called()

    def test_simulated_resolve_saves_one_file_then_activates_the_physical_entry(self):
        path = self.folder / (TITLE + ".strm")
        path.write_text(strm_manager.pending_prefix() + "?s=0&e=0")
        db.save_strm_map(CAT, TITLE, 0, 0, str(path))
        ref = self.issue()
        service = self.service
        drive = service.drive
        drive.ensure_ready = Mock()
        drive.ensure_root = Mock()
        drive.mkdir = Mock(return_value=True)
        drive.folder_id = Mock(return_value="folder")
        drive.check_capacity = Mock(return_value=(True, 10**12))
        drive.resolve_share = Mock(return_value=("synthetic", "synthetic-match", []))
        drive.list_share_children = Mock(return_value=self.files)
        saved = [{
            "name": self.target["file_name"], "size": self.target["size"],
            "is_dir": False, "fid": "saved-fid",
        }]
        drive.list_folder = Mock(side_effect=[[], [], saved, saved])
        drive.submit_save = Mock(return_value="job")
        drive.wait_task = Mock()
        service.share_files = Mock(return_value=self.files)
        req = transfer_admin_api.ResolveRequest(**self.payload, selection_ref=ref)
        with patch.object(transfer_admin_api.TransferService, "for_share", return_value=service), \
             patch.object(self.runtime.backend, "get_openlist"), patch.object(self.runtime.backend, "get_transfer", return_value=service), \
             patch.object(self.runtime.backend, "playback_driver", return_value=service), \
             patch.object(self.runtime.backend, "wait_direct_url_ready", return_value=True), \
             patch.object(config, "VOD_JELLYFIN_ENABLED", True), \
             patch.object(strm_manager, "trigger_jellyfin_refresh_item"), \
             patch("quark_vod.application.playback.subtitles.SubtitleRecovery.schedule"), patch("quark_vod.engine.transfer.companions.queue_companions"):
            result = transfer_admin_api.admin_resolve(req, playback=self.runtime)
        if not isinstance(result, dict):
            self.fail(f"unexpected status {result.status_code}, {json.loads(result.body).get('type')}")
        self.assertEqual(result["state"], "ready")
        drive.submit_save.assert_called_once()
        self.assertEqual(drive.submit_save.call_args.args[2]["fid"], "amzn")
        self.assertEqual(db.get_transfer_by_id(result["transfer_id"])["status"], "done")
        self.assertTrue(strm_manager.is_live(path.read_text()))
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM strm_map").fetchone()[0], 1)

    def pending_save(self):
        """A lost reply with the original remote file already visible."""
        slot = self.service.source_slot(self.work, parse_share(URL), "amzn")
        path = slot + "/" + self.target["file_name"]
        tid = history.seed(*self.work.args, share_url=URL, status="saving",
                                 save_started_at=1, save_target=path, file_size=self.target["size"])
        drive = self.service.drive
        drive.ensure_ready = Mock()
        drive.folder_id = Mock(return_value="folder")
        drive.list_folder = Mock(return_value=[{
            "name": self.target["file_name"], "size": self.target["size"],
            "fid": "saved", "is_dir": False,
        }])
        drive.resolve_share = Mock(side_effect=AssertionError("reopened a pending share"))
        drive.submit_save = Mock(side_effect=AssertionError("resubmitted a pending save"))
        return dict(db.get_transfer_by_id(tid))

    def test_pending_save_cannot_publish_as_another_selection(self):
        old = self.pending_save()
        other = URL + "-other"
        for url, fid in ((other, "amzn"), (URL, "itunes"), (other, "")):
            with self.subTest(other_share=url != URL, fid=fid):
                payload = dict(self.payload, share_url=url, selected_fid=fid)
                if fid:
                    item = next(row for row in self.files if row["fid"] == fid)
                    candidate = SimpleNamespace(name=TITLE, share_url=url)
                    preview = snapshot.capture(self.portal, self.context, candidate, item)
                    payload["selection_ref"] = snapshot.issue(preview, payload)
                with patch.object(transfer_admin_api.TransferService, "for_share", return_value=self.service), \
                     patch.object(self.runtime.backend, "get_openlist"), patch.object(self.runtime.backend, "get_transfer"), \
                     patch.object(self.runtime, "finish") as finish:
                    result = transfer_admin_api.admin_resolve(transfer_admin_api.ResolveRequest(**payload), playback=self.runtime)
                finish.assert_not_called()
                self.assertEqual(result.status_code, 409)
                self.assertEqual(json.loads(result.body)["reason_code"], "save_intent_unconfirmed")
                self.assertEqual(dict(db.get_transfer_by_id(old["id"])), old)
        self.service.drive.list_folder.assert_not_called()
        self.service.drive.resolve_share.assert_not_called()
        self.service.drive.submit_save.assert_not_called()

    def test_matching_selection_resumes_only_the_original_target(self):
        old = self.pending_save()
        ref = self.issue()
        result = self.service.transfer(*self.work.args, URL, selected_fid="amzn", share_title=TITLE,
                                       selection_ref=ref)
        self.assertEqual(result, (old["id"], old["save_target"]))
        self.assertEqual(db.get_transfer_by_id(old["id"])["status"], "done")
        with self.assertRaises(snapshot.SelectionError):
            snapshot.verify(ref, self.work, self.local(), URL, TITLE, "amzn")
        self.service.drive.resolve_share.assert_not_called()
        self.service.drive.submit_save.assert_not_called()

    def test_same_id_with_changed_leaf_cannot_claim_original_and_playback_can_still_resume(self):
        old = self.pending_save()
        for change in ({"file_name": "another.mp4"}, {"size": self.target["size"] + 1}):
            with self.subTest(change=change):
                preview = snapshot.capture(self.portal, self.context, self.candidate, dict(self.target, **change))
                with self.assertRaises(snapshot.SelectionError) as error:
                    self.service.transfer(*self.work.args, URL, selected_fid="amzn", share_title=TITLE,
                                          selection_ref=snapshot.issue(preview, self.payload))
                self.assertEqual(error.exception.code, "save_intent_unconfirmed")
                self.assertEqual(dict(db.get_transfer_by_id(old["id"])), old)
        self.service.drive.list_folder.assert_not_called()
        self.assertEqual(self.service.transfer(*self.work.args, URL), (old["id"], old["save_target"]))
        self.service.drive.resolve_share.assert_not_called()
        self.service.drive.submit_save.assert_not_called()

    def test_portal_uses_the_transfer_lock_for_the_physical_directory(self):
        from quark_vod.infrastructure.database import coordination

        with patch.object(coordination, "file_lock", wraps=coordination.file_lock) as lock:
            with library._pending_entry_lock(CAT, TITLE, 0):
                pass
        lock.assert_any_call(coordination.work_lock_name(self.work.cat, self.work.title, 0),
                             timeout=config.TRANSFER_TIMEOUT)

    def test_job_rejects_different_pending_file_before_changing_hints_and_receipt(self):
        old = self.pending_save()
        for target in (self.files[1], dict(self.target, size=self.target["size"] + 1)):
            fid = target["fid"]
            with self.subTest(fid=fid):
                job = dict(id="pending-choice-" + fid, stage="queued", key=(CAT, TITLE, 0, 0),
                           work=self.portal, refresh_ok=False)
                preview = snapshot.capture(self.portal, self.context, self.candidate, target)
                selected = dict(work=self.portal, candidate=self.candidate, selected_fid=fid, selection=preview)
                with patch.object(jobs, "CINEMA2", config.CINEMA2_DIR), patch.object(jobs, "_slots"), \
                     patch.object(jobs, "_inspect", return_value={"fid": fid, "quality": {"level": "4k"}}), \
                     patch.object(jobs, "_core_resolve") as resolve, \
                     patch.object(jobs, "_register_pending") as register, \
                     patch.object(jobs, "_ensure_metadata") as metadata:
                    jobs._do_add(selected, job)
                metadata.assert_not_called()
                register.assert_not_called()
                resolve.assert_not_called()
                self.assertIsNone(db.get_source_audit(CAT, TITLE))
                self.assertEqual(dict(db.get_transfer_by_id(old["id"])), old)
                restored = jobs.job_status(job["id"])
                self.assertEqual(restored["state"], "failed")
                self.assertEqual(restored["reason_code"], "save_intent_unconfirmed")
                self.assertFalse(restored["play_url"])

    def test_new_candidate_cannot_get_ready_from_preheating_an_already_saved_file(self):
        history.seed(*self.work.args, share_url=URL, status="done", remote_path="/saved/a.mp4")
        job = dict(stage="queued", key=(CAT, TITLE, 0, 0), work=self.portal)
        selected = dict(work=self.portal, candidate=self.candidate, selected_fid="itunes")
        with patch.object(jobs, "CINEMA2", config.CINEMA2_DIR), patch.object(jobs, "_slots"), \
             patch.object(jobs, "_queue_preheat") as preheat:
            jobs._do_add(selected, job)
            self.assertEqual(job["stage"], "failed")
            self.assertIn("换源", job["message"])
            preheat.assert_not_called()
            jobs._do_add(dict(work=self.portal, candidate=None), job)
            self.assertEqual(job["stage"], "submitted")
            preheat.assert_called_once()

    def test_numeric_source_id_keeps_existing_slot_and_leading_zeroes_are_distinct(self):
        ref = parse_share(URL)
        row = self.pending_save()
        slot = self.service.source_slot(self.work, ref, 123)
        row["save_target"] = slot + "/original.mp4"
        self.service.check_resume_selection(self.work, row, ref, "123")
        with self.assertRaises(snapshot.SelectionError):
            self.service.check_resume_selection(self.work, row, ref, "0123")

    def test_account_switch_and_unknown_save_prevent_new_submission(self):
        ref = self.issue()
        with patch.object(config, "get_quark_cookie", return_value="__uid=other-user"), \
             self.assertRaises(snapshot.SelectionError):
            snapshot.verify(ref, self.work, self.local(), URL, TITLE, "amzn")
        history.seed(CAT, TITLE, 0, 0, share_url=URL, status="saving",
                           save_started_at=1, save_target=config.QUARK_VOD_ROOT + "/old/one.mp4")
        self.service.drive.ensure_ready = Mock()
        self.service.drive.resolve_share = Mock()
        self.service.drive.submit_save = Mock()
        with self.assertRaises(TransferNeedsReview):
            self.service.transfer(*self.work.args, URL, selected_fid="amzn",
                                  share_title=TITLE, selection_ref=self.issue())
        self.service.drive.resolve_share.assert_not_called()
        self.service.drive.submit_save.assert_not_called()

    def test_a_revoked_manual_file_is_not_authorized_by_a_snapshot(self):
        manual = self.files[0]
        mapping, _, _ = source_resolution.plan_confirmation(
            self.service, self.files, self.context, manual["relative_path"].rsplit("/", 1)[0],
            single_key=si.file_key(manual),
        )
        directory = manual["relative_path"].rsplit("/", 1)[0]
        revision, _ = source_bindings.binding_status(URL, self.context, self.files)
        handle = source_bindings.confirm(URL, self.context, self.files, directory, mapping, revision)
        verified = self.service.select_share_video(
            self.files, TITLE, 0, 0, selected_fid=manual["fid"],
            work_context=self.context, share_url=URL)
        self.assertEqual(verified["share"]["fid"], manual["fid"])
        preview = snapshot.capture(self.portal, self.context, self.candidate, manual)
        ref = snapshot.issue(preview, dict(self.payload, selected_fid=manual["fid"]))
        revision, _ = source_bindings.binding_status(URL, self.context, self.files)
        source_bindings.revoke(URL, self.context, handle, revision)
        self.service.drive.ensure_ready = Mock()
        self.service.drive.resolve_share = Mock(return_value=("synthetic", "synthetic-match", []))
        self.service.share_files = Mock(return_value=self.files)
        self.service.drive.prepare_save = Mock()
        with self.assertRaises(snapshot.SelectionError):
            self.service.transfer(*self.work.args, URL, selected_fid=manual["fid"],
                                  share_title=TITLE, selection_ref=ref)
        self.service.drive.prepare_save.assert_not_called()

    def test_supplemental_recall_needs_a_year_and_is_bounded(self):
        def row(i, label):
            return SimpleNamespace(name=label, share_url=URL + str(i))
        candidates = [row(i, name) for i, name in enumerate(
            ("SHWJ 2002", "SHWJ 2026 Part2", "SHWJ 2026 4K", "SHWJ 2026", "SHWJ 2026 HD"))]
        hits = supplemental_candidates(candidates, "生化危机 (2026)", 0, 0, CAT)
        self.assertEqual(hits, candidates[2:4])
        self.assertFalse(supplemental_candidates(candidates, "生化危机", 0, 0, CAT))


if __name__ == "__main__":
    unittest.main(verbosity=2)
