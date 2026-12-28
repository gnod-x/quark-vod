"""Drive dependencies, including deferred imports and cycles through other packages."""

import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_graph import cyclic, imports, project_graph


DOMAIN = {"quark_vod.domain.shares", "quark_vod.domain.transfer_errors"}
INFRA = "quark_vod.infrastructure.drives"
ENGINE = "quark_vod.engine.drives"
VIEW = "quark_vod.application.library.storage_status"
RETIRED = {ENGINE + ".drives", "quark_vod.application.devices.quark_accounts",
           "quark_vod.infrastructure.database.storage_status"}


def within(name, package):
    return name == package or name.startswith(package + ".")


def allowed(source, target):
    if target.partition(".")[0] in sys.stdlib_module_names:
        return True
    if within(target, "quark_vod.domain"):
        return True
    if source in DOMAIN:
        return False
    if within(target, "quark_vod.infrastructure"):
        return True
    if within(source, INFRA):
        return False
    if within(target, ENGINE):
        return True
    # The native playback bridge can construct a client when none was injected.
    if source == ENGINE + ".drive_common" and within(target, "quark_vod.integrations.openlist.openlist_client"):
        return True
    return not within(target, "quark_vod")


class DriveArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.targets, cls.graph = project_graph()
        cls.drives = DOMAIN | {
            name for name in cls.files if within(name, ENGINE) or within(name, INFRA)
        }

    def test_retired_modules_and_their_imports_stay_gone(self):
        required = DOMAIN | {
            INFRA + ".catalogue", INFRA + ".document", INFRA + ".manifest", INFRA + ".runtime",
            ENGINE + ".sessions", ENGINE + ".admission", ENGINE + ".providers.quark_accounts", VIEW,
        }
        self.assertFalse(required - self.files.keys())
        self.assertFalse(RETIRED & self.files.keys())
        for name, targets in self.targets.items():
            self.assertFalse(RETIRED & targets, name)

    def test_drive_layers_only_depend_on_lower_level_code(self):
        violations = [
            (source, target)
            for source in sorted(self.drives)
            for target in sorted(self.targets[source])
            if not allowed(source, target)
        ]
        self.assertEqual(violations, [])
        for target in self.targets[VIEW]:
            self.assertFalse(within(target, "quark_vod.workers"), target)
            self.assertFalse(within(target, "quark_vod.engine.transfer"), target)

    def test_no_drive_module_belongs_to_a_cycle_in_the_full_graph(self):
        self.assertEqual(sorted(name for name in self.drives if cyclic(self.graph, name)), [])

    def test_guard_detects_indirect_cycles_and_deferred_reverse_imports(self):
        tree = ast.parse("""
def resolve():
    from ... import main as app
    from ...api import admin
    from quark_vod import cli
    import quark_vod.application.library as view
    importlib.import_module("quark_vod.workers.cleanup")
""")
        targets = set(imports(tree, ENGINE))
        for suffix in ("main", "api.admin", "cli", "application.library", "workers.cleanup"):
            target = "quark_vod." + suffix
            self.assertIn(target, targets)
            for source in (*DOMAIN, ENGINE, INFRA):
                self.assertFalse(allowed(source, target), (source, target))
        self.assertFalse(allowed(INFRA, ENGINE + ".sessions"))
        self.assertFalse(allowed(ENGINE, "quark_vod.engine.transfer.transfer"))
        self.assertTrue(cyclic({ENGINE: {INFRA}, INFRA: {"other"}, "other": {ENGINE}}, ENGINE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
