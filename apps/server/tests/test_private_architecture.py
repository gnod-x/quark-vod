"""Structural checks for private state ownership, including deferred imports."""

import ast
from graphlib import TopologicalSorter
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1] / "src/quark_vod"
CONFIG = "quark_vod.infrastructure.config"
STORAGE = "quark_vod.infrastructure.storage"
PRIVATE = STORAGE + ".private"
BOUNDARY = [
    *(ROOT / "infrastructure/config").glob("*.py"),
    *(ROOT / "infrastructure/storage").glob("*.py"),
]
CONSUMERS = [
    "infrastructure/security/admin_auth.py",
    "application/automation/season_preferences.py",
    "engine/drives/providers/quark_accounts.py",
    "application/library/workbench_operations.py",
    "application/library/skip_journal.py",
    "application/library/workbench_settings.py",
    "application/playback/subtitles.py",
    "engine/drives/drive_owners.py",
    "engine/drives/drive_plugins.py",
    "infrastructure/drives/runtime.py",
    "engine/drives/drive_settings.py",
    "engine/matching/selection_snapshot.py",
    "engine/matching/source_bindings.py",
    "engine/transfer/replacement_journal.py",
    "engine/transfer/transfer_audit.py",
    "workers/scheduler/automation_runner.py",
]
# Only these functions own non-document descriptors in the checked modules.
EXCEPTIONS = {
    **{
        ("workers/scheduler/automation_runner.py", function): {"open"}
        for function in (
            "execution_context",
            "_group_writers",
            "_identity",
            "_owned_processes",
        )
    },  # Read-only /proc observations of the bound worker and its children.
    ("infrastructure/config/config.py", "_load_env_file"): {"open"},
    ("infrastructure/config/config.py", "_secret"): {"open"},
    ("infrastructure/config/config.py", "load_cliproxy_token"): {"open"},
    ("infrastructure/drives/runtime.py", "_gate"): {"os.open"},
    ("infrastructure/drives/runtime.py", "_ensure_gate"): {"os.open"},
    ("application/playback/subtitles.py", "_atomic_subtitle"): {
        "tempfile.mkstemp",
        "os.fdopen",
        "os.replace",
        "os.unlink",
    },
}
RAW_IO = {
    "open",
    "io.open",
    "os.open",
    "os.fdopen",
    "os.rename",
    "os.replace",
    "os.remove",
    "os.unlink",
    "tempfile.mkstemp",
    "tempfile.NamedTemporaryFile",
}


def module(path):
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(["quark_vod", *parts])


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        if isinstance(node, ast.ImportFrom):
            if node.level:
                raise AssertionError("Use explicit imports in storage and configuration")
            yield node.module
            for alias in node.names:
                yield node.module + "." + alias.name


class DirectIO(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        self.calls = []
        self.function = ""
        self.aliases = {}

    def visit_Import(self, node):
        for name in node.names:
            self.aliases[name.asname or name.name] = name.name

    def visit_ImportFrom(self, node):
        for name in node.names:
            self.aliases[name.asname or name.name] = f"{node.module}.{name.name}"

    def visit_FunctionDef(self, node):
        previous = self.function
        self.function = node.name
        self.generic_visit(node)
        self.function = previous

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        head, dot, tail = ast.unparse(node.func).partition(".")
        name = self.aliases.get(head, head) + dot + tail
        if name in RAW_IO or name.endswith(
            (".read_bytes", ".write_bytes", ".read_text", ".write_text", ".open", ".unlink", ".rename")
        ):
            if not name.startswith(PRIVATE + ".") and name not in EXCEPTIONS.get(
                (self.path, self.function), set()
            ):
                self.calls.append((self.path, node.lineno, name))
        self.generic_visit(node)


class PrivateArchitectureTests(unittest.TestCase):
    def test_storage_and_configuration_are_acyclic_and_closed(self):
        known = {module(path) for path in BOUNDARY}
        self.assertIn(PRIVATE, known)
        graph = {}
        for path in BOUNDARY:
            source = module(path)
            tree = ast.parse(path.read_text())
            graph[source] = set()
            for target in imports(tree):
                if target.split(".")[0] in sys.stdlib_module_names:
                    continue
                self.assertNotEqual(source, PRIVATE, target)
                self.assertTrue(
                    target.startswith((CONFIG + ".", STORAGE + ".")) or target in {CONFIG, STORAGE},
                    f"{source} depends on {target}",
                )
                if target in known:
                    graph[source].add(target)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    self.assertNotIn(ast.unparse(node.func), {"__import__", "importlib.import_module"})
                if isinstance(node, ast.Attribute):
                    self.assertNotEqual(ast.unparse(node), "sys.modules")
        self.assertEqual(set(TopologicalSorter(graph).static_order()), known)

    def test_documents_do_not_duplicate_low_level_io(self):
        calls = []
        for path in BOUNDARY + [ROOT / rel for rel in CONSUMERS]:
            if module(path) == PRIVATE:
                continue
            check = DirectIO(path.relative_to(ROOT).as_posix())
            check.visit(ast.parse(path.read_text()))
            calls.extend(check.calls)
        self.assertEqual(calls, [])

    def test_guard_finds_aliases_and_local_imports(self):
        tree = ast.parse("""
def publish(path):
    from os import replace as swap
    import tempfile as tmp
    swap(tmp.mkstemp(), path)
    path.write_text('data')
""")
        check = DirectIO("example.py")
        check.visit(tree)
        self.assertCountEqual(
            [call for _, _, call in check.calls], ["os.replace", "tempfile.mkstemp", "path.write_text"]
        )

    def test_http_routes_never_return_private_settings_or_write_them_directly(self):
        forbidden = {
            CONFIG + ".runtime_settings.snapshot",
            CONFIG + ".runtime_settings.save_settings",
            CONFIG + ".config.saved_runtime",
            CONFIG + ".notification_settings.runtime_settings",
        }
        for path in (ROOT / "api").rglob("*.py"):
            tree = ast.parse(path.read_text())
            aliases = DirectIO(path)
            aliases.visit(tree)
            for item in ast.walk(tree):
                if not isinstance(item, ast.Call):
                    continue
                head, dot, tail = ast.unparse(item.func).partition(".")
                full_name = aliases.aliases.get(head, head) + dot + tail
                self.assertNotIn(full_name, forbidden, path)

    def test_no_legacy_file_helpers_or_cross_feature_storage_aliases(self):
        self.assertFalse((ROOT / "infrastructure/config/drive_settings.py").exists())
        forbidden = {
            "_locked",
            "_read_regular_bytes",
            "_write_atomic",
            "_ensure_dir_locked",
            "_open_dir_readonly",
            "_private_file",
            "_pairs",
            "parse_json_bytes",
        }
        for path in (ROOT / "infrastructure/config").glob("*.py"):
            tree = ast.parse(path.read_text())
            methods = {item.name for item in ast.walk(tree) if isinstance(item, ast.FunctionDef)}
            self.assertFalse(methods & forbidden, path)
        for path in ROOT.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    for name in node.names:
                        if name.asname == "private":
                            self.assertEqual(node.module, STORAGE, path)
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(
                        node.attr,
                        {"_write_atomic", "_open_dir_readonly", "_read_regular_bytes", "PENDING_PREFIX"},
                        path,
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
