"""Static checks of every Python module in quark_vod, including deferred imports."""

import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_graph import ROOT, cyclic_components, imports, project_graph, reachable
from module_entries import assignment_table, command_uses, guarded_entry, has_main_guard, python_commands, text_commands


def layer(name):
    return name.partition(".")[0]


class LayerArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.targets, graph = project_graph()
        cls.graph = {
            name.removeprefix("quark_vod."): {dep.removeprefix("quark_vod.") for dep in deps}
            for name, deps in graph.items()
        }

    def test_source_module_line_limits(self):
        entries = {
            "application/automation/vod_automation.py",
            "engine/matching/source_identity.py",
            "infrastructure/database/db.py",
        }
        # Lower each ceiling when shrinking a legacy module. Remove it after splitting.
        ratchet = {
            "engine/search/spider_adapters.py": 1293,
            "integrations/hometheater/tmdb_populate.py": 1106,
            "workers/automation/ai_night_worker.py": 1100,
            "application/cinema/catalog.py": 1050,
            "application/cinema/sources.py": 921,
            "workers/automation/daily_update_and_prune.py": 920,
            "workers/scheduler/automation_runner.py": 803,
            "engine/search/spider_dsl.py": 689,
            "engine/search/panshare_matrix.py": 689,
            "engine/quality/share_profile.py": 629,
            "workers/cleanup/cleanup.py": 626,
            "engine/drives/providers/quark_drive.py": 616,
        }
        files = {path.relative_to(ROOT).as_posix(): path for path in ROOT.rglob("*.py")}
        self.assertFalse((entries | ratchet.keys()) - files.keys(), "update stale module limits")
        for name, path in sorted(files.items()):
            with self.subTest(module=name):
                limit = 450 if name in entries else ratchet.get(name, 700)
                with path.open(encoding="utf-8") as source:
                    self.assertLessEqual(sum(1 for _ in source), limit, name)

    def test_no_cycles_or_self_imports(self):
        self.assertEqual(list(cyclic_components(self.graph)), [])

    def test_strm_manager_depends_only_on_domain_infrastructure_and_stdlib(self):
        entry = "integrations.strm.strm_manager"
        allowed = {"domain", "infrastructure"}
        for target in self.targets["quark_vod." + entry]:
            self.assertTrue(
                layer(target) in sys.stdlib_module_names
                or (target.startswith("quark_vod.") and layer(target.removeprefix("quark_vod.")) in allowed),
                target,
            )
        self.assertEqual(sorted(
            name for name in reachable(self.graph, entry) - {entry} if layer(name) not in allowed
        ), [])

    def test_production_does_not_import_compatibility_modules(self):
        aliases = {
            "application.automation.notifier", "application.automation.season_preferences",
            "application.automation.season_queue", "application.library.work_metadata",
            "workers.cleanup.metadata_cleanup", "drive_common", "drive_protocol", "drives",
            "init_volumes", "transfer_runtime",
        }
        self.assertFalse(aliases - self.graph.keys())
        for name, dependencies in self.graph.items():
            self.assertFalse(dependencies & aliases, (name, dependencies & aliases))

    def test_domain_imports_only_domain_and_the_standard_library(self):
        for name, targets in self.targets.items():
            if layer(name.removeprefix("quark_vod.")) == "domain":
                for target in targets:
                    self.assertTrue(
                        target.partition(".")[0] in sys.stdlib_module_names
                        or target == "quark_vod.domain" or target.startswith("quark_vod.domain."),
                        f"{name} -> {target}",
                    )

    def assert_layer_boundaries(self, name):
        prohibited = {
            "domain": {"infrastructure", "integrations", "engine", "application", "workers", "api"},
            "infrastructure": {"integrations", "engine", "application", "workers", "api"},
            "integrations": {"engine", "application", "workers", "api"},
            "engine": {"application", "workers", "api"},
            "application": {"workers", "api"},
            "workers": {"api"},
        }
        forbidden = prohibited.get(layer(name), set())
        module = name if name == "quark_vod" else "quark_vod." + name
        direct = self.targets[module]
        self.assertEqual(sorted(
            target for target in direct if target.startswith("quark_vod.")
            and layer(target.removeprefix("quark_vod.")) in forbidden
        ), [])
        self.assertEqual(sorted(n for n in reachable(self.graph, name) if layer(n) in forbidden), [])

    def test_lower_layers_cannot_reach_upper_layers_even_through_facades(self):
        for name in sorted(self.graph):
            with self.subTest(source=name):
                self.assert_layer_boundaries(name)

    def test_python_module_commands_resolve_to_guarded_entry_points(self):
        uses = list(command_uses(self.files))
        self.assertFalse(any(name.startswith("quark_vod.fixture") for name, _ in uses))
        self.assertTrue({
            "quark_vod.init_volumes", "quark_vod.infrastructure.database.init_volumes",
            "quark_vod.integrations.jellyfin", "quark_vod.integrations.hometheater.purge_orphan_metadata",
            "quark_vod.workers.scheduler.automation_child", "quark_vod.workers.scheduler.execute",
            "quark_vod.workers.scheduler.tmdb_discovery", "quark_vod.workers.scheduler.workbench_child",
        } <= {name for name, _ in uses})
        for name, location in uses:
            with self.subTest(module=name, use=location):
                entry = guarded_entry(name, self.files)
                self.assert_layer_boundaries(entry.removeprefix("quark_vod."))

    def test_command_scanner_resolves_literals_and_rejects_unknown_operands(self):
        source = """
from fixture import TARGET as ALIAS
TARGET = 'quark_vod.cli'
argv = ['python', '-IB', '@option@', TARGET if flag else ALIAS]
subprocess.run("python -BI @option@ quark_vod.integrations.jellyfin", shell=True)
""".replace("@option@", "-m")
        tree = ast.parse(source)
        self.assertEqual(
            {name for name, _ in python_commands(tree, known={"fixture.TARGET": ast.Constant("quark_vod.init_volumes")})},
            {"quark_vod.cli", "quark_vod.init_volumes", "quark_vod.integrations.jellyfin"},
        )
        with self.assertRaisesRegex(ValueError, "unresolved -m operand"):
            list(python_commands(ast.parse("run(['python', %r, make_entry()])" % "-m")))
        self.assertFalse(has_main_guard(ast.parse("def main(): pass")))
        self.assertFalse(has_main_guard(ast.parse("if __name__ == '__main__': pass")))
        self.assertFalse(has_main_guard(ast.parse("if __name__ == '__main__': 'documentation only'")))
        self.assertTrue(has_main_guard(ast.parse("if '__main__' == __name__: main()")))

    def test_shell_continuations_preserve_source_lines(self):
        continuation = chr(92)
        option = "-" + "m"
        source = "\n".join((
            "# fixture",
            f"python -BI {continuation}",
            f"    {option} {continuation}",
            f"    quark_vod.{continuation}",
            "cli",
        ))
        self.assertEqual(list(text_commands(source)), [("quark_vod.cli", 3)])
        with self.assertRaisesRegex(ValueError, "unresolved .* operand"):
            list(text_commands(f'python {option} "$ENTRY"'))
        with self.assertRaisesRegex(ValueError, "invalid .* module"):
            list(text_commands(f'python {option} quark_vod.cli-extra'))

    def test_multiline_argv_follows_imported_constants_and_mappings(self):
        modules = {
            "quark_vod.fixture": (ast.parse("""
from .constants import MAIN
TARGETS = {"primary": MAIN, "alternate": "quark_vod." + "secondary"}
"""), "quark_vod.fixture"),
            "quark_vod.fixture.constants": (
                ast.parse('MAIN = "quark_vod.primary"'), "quark_vod.fixture"
            ),
        }
        source = """
from quark_vod.fixture import TARGETS as ENTRIES
import quark_vod.fixture as config
def run(choice):
    selected = ENTRIES
    launch((
        python,
        "@option@",
        selected[choice],
    ))
    launch([python, "@option@", config.TARGETS["primary"]])
""".replace("@option@", "-m")
        self.assertEqual(sorted(python_commands(ast.parse(source), modules=modules)), [
            ("quark_vod.primary", 9), ("quark_vod.primary", 11),
            ("quark_vod.secondary", 9),
        ])
        for operand in ('ENTRIES["missing"]', 'make_entries()[choice]', 'cycle'):
            with self.subTest(operand=operand), self.assertRaisesRegex(ValueError, "unresolved .* operand"):
                invalid = source + 'cycle = cycle\nlaunch([python, "@option@", ' + operand + '])'
                list(python_commands(ast.parse(invalid.replace("@option@", "-m")), modules=modules))
        shadow = '''
from quark_vod.fixture.constants import MAIN
def run(MAIN):
    launch([python, "@option@", MAIN])
'''.replace("@option@", "-m")
        with self.assertRaisesRegex(ValueError, "unresolved .* operand"):
            list(python_commands(ast.parse(shadow), modules=modules))

    def test_entry_guard_rejects_missing_and_unguarded_modules(self):
        with TemporaryDirectory() as tmp:
            init = Path(tmp) / "__init__.py"
            main = Path(tmp) / "__main__.py"
            files = {"quark_vod.fixture": init}
            with self.assertRaisesRegex(ValueError, "missing .* module"):
                guarded_entry("quark_vod.absent", files)
            with self.assertRaisesRegex(ValueError, "missing .* entry"):
                guarded_entry("quark_vod.fixture", files)
            files["quark_vod.fixture.__main__"] = main
            main.write_text("def main(): pass\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no executable main guard"):
                guarded_entry("quark_vod.fixture", files)
            main.write_text("if __name__ == '__main__': main()\n", encoding="utf-8")
            self.assertEqual(guarded_entry("quark_vod.fixture", files), "quark_vod.fixture.__main__")

    def test_search_providers_and_registry_do_not_call_the_dispatcher_or_each_other(self):
        peers = {
            "engine.search.search_plugins", "engine.search.search_providers", "engine.search.search_spiders",
        }
        runtime = "engine.search.search_runtime"
        dispatcher = "engine.search.panshare_matrix"
        self.assertTrue(peers <= self.graph[dispatcher])
        for name in peers:
            dependencies = reachable(self.graph, name) - {name}
            self.assertIn(runtime, dependencies)
            self.assertFalse(dependencies & (peers | {dispatcher}), name)
        self.assertFalse(reachable(self.graph, runtime) & (peers | {dispatcher}))

    def test_core_fanout_includes_the_entry_and_excludes_search_execution(self):
        for name, limit in (
            ("engine.matching.source_selection", 70),
            ("engine.transfer.transfer", 79),
        ):
            self.assertIn(name, self.graph)
            closure = reachable(self.graph, name)
            print(f"{name} reachable modules (including entry): {len(closure)} (limit {limit})")
            self.assertLessEqual(len(closure), limit)
            self.assertNotIn("engine.search.panshare_matrix", closure)
            self.assertNotIn("infrastructure.config.automation_settings", closure)
            self.assertNotIn("engine.matching.release_tokens", closure)

    def test_inspection_does_not_pull_in_transfer_writes(self):
        selection = reachable(self.graph, "engine.matching.source_selection")
        self.assertIn("engine.transfer.share_inspection", selection)
        self.assertFalse(selection & {
            "engine.transfer.transfer", "engine.transfer.transfer_confirmation",
            "engine.transfer.replacement_journal", "engine.transfer.verified_delete",
            "engine.transfer.strm_activation", "integrations.strm.strm_manager",
        })

    def test_graph_detects_separate_cycles_self_loops_and_deferred_imports(self):
        graph = {"a": {"b"}, "b": {"c"}, "c": {"b", "d"}, "d": {"d"}, "e": set()}
        self.assertCountEqual(list(cyclic_components(graph)), [{"b", "c"}, {"d"}])
        tree = ast.parse("""
import importlib as library
from importlib import import_module as load
def later():
    from .. import worker
    library.import_module("quark_vod.api.admin")
    load(".state", "quark_vod.application.cinema")
    __import__("quark_vod.workers.cleanup")
""")
        self.assertTrue({
            "quark_vod.worker", "quark_vod.api.admin", "quark_vod.application.cinema.state",
            "quark_vod.workers.cleanup",
        } <= set(imports(tree, "quark_vod.engine")))
        with self.assertRaisesRegex(ValueError, "unresolved dynamic import"):
            set(imports(ast.parse("import_module(unknown)"), "quark_vod.engine"))

    def test_fixed_dispatch_tables_are_in_the_graph(self):
        self.assertIn("application.library.workbench_media", self.graph["application.library.workbench_operations"])
        dispatch_name = "workers.scheduler.execute"
        dispatcher = ast.parse(self.files["quark_vod." + dispatch_name].read_text(encoding="utf-8"))
        settings = ast.parse(self.files["quark_vod.infrastructure.config.automation_settings"].read_text(encoding="utf-8"))
        tasks = assignment_table(dispatcher, "TASKS")
        self.assertEqual(set(tasks), set(assignment_table(settings, "TASKS")))
        specialized = {
            "rss_subscriber": "run_subscriber", "douban_watchlist_sync": "run_sync",
            "wishlist_bot": "poll_telegram",
        }
        for task, (name, argv) in tasks.items():
            with self.subTest(task=task, module=name):
                self.assertIn(name, self.files)
                entry = name.removeprefix("quark_vod.")
                self.assertIn(entry, self.graph[dispatch_name])
                self.assertIsInstance(argv, tuple)
                self.assertTrue(all(isinstance(arg, str) for arg in argv))
                tree = ast.parse(self.files[name].read_text(encoding="utf-8"))
                self.assertIn(specialized.get(task, "main"), {
                    node.name for node in tree.body if isinstance(node, ast.FunctionDef)
                })
                self.assert_layer_boundaries(entry)
        self.assertIn("application.cinema.catalog", self.graph["api.admin.cinema_api"])

    def test_automation_uses_lower_layer_dependencies(self):
        entry = "application.automation.vod_automation"
        closure = reachable(self.graph, entry)
        for label in (
            "airing", "digest", "episode_artwork", "ghost_retirement",
            "programme_updates", "quality_upgrade", "source_evidence", "staging",
        ):
            name = "application.automation." + label
            self.assertIn(name, closure)
            self.assertNotIn(entry, reachable(self.graph, name))
        self.assertIn("engine.transfer.media_probe", self.graph["workers.automation.daily_update_and_prune"])
        snapshot = "infrastructure.config.workbench_settings"
        for name in ("rss_subscriber", "douban_watchlist_sync", "wishlist_bot"):
            self.assertIn(snapshot, self.graph[f"workers.automation.{name}"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
