"""Dependency and resource ownership rules for the playback composition root."""

import ast
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_graph import cyclic, imports, project_graph
PLAYBACK = "quark_vod.application.playback"
RETIRED = {PLAYBACK + ".server", "quark_vod.workers.cleanup.cleaner"}
LEAVES = {
    "quark_vod.infrastructure.cache.media_cache",
    "quark_vod.infrastructure.http.cleaner",
    "quark_vod.infrastructure.http.download_http",
}
OWNERS = {
    "quark_vod.main",
    "quark_vod.cli",
    "quark_vod.api.dependencies",
    "quark_vod.api.media.media_api",
    "quark_vod.engine.transfer.companions",
    *LEAVES,
}


def constant(expr):
    """Allow literals, immutable tuples and read-only maps of literal values."""
    if isinstance(expr, ast.Call) and ast.unparse(expr.func) == "MappingProxyType":
        return (
            len(expr.args) == 1
            and isinstance(expr.args[0], ast.Dict)
            and all(constant(item) for item in expr.args[0].values)
        )
    if isinstance(expr, ast.Call) and ast.unparse(expr.func) == "field":
        return (
            not expr.args
            and len(expr.keywords) == 1
            and expr.keywords[0].arg == "default_factory"
            and isinstance(expr.keywords[0].value, (ast.Name, ast.Attribute))
        )
    if isinstance(expr, ast.Tuple):
        return all(constant(item) for item in expr.elts)
    if isinstance(expr, ast.BinOp):
        return constant(expr.left) and constant(expr.right)
    return isinstance(expr, ast.Constant)


class ModuleState(ast.NodeVisitor):
    """Inspect executable module/class bodies, including if/try and defaults."""

    def __init__(self):
        self.bad = []

    def visit_Assign(self, node):
        if not constant(node.value):
            self.bad.append(node.lineno)

    def visit_AnnAssign(self, node):
        if node.value is not None and not constant(node.value):
            self.bad.append(node.lineno)

    def visit_FunctionDef(self, node):
        for arg in [*node.args.defaults, *node.args.kw_defaults]:
            if arg and isinstance(arg, (ast.Call, ast.List, ast.Dict, ast.Set)):
                self.bad.append(arg.lineno)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        # Dataclass decorators create types, not instances of the resources.
        if ast.unparse(node.func) not in {"dataclass"}:
            self.bad.append(node.lineno)


class PlaybackArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.targets, cls.graph = project_graph()

    def test_guard_sees_relative_and_deferred_edges_and_disguised_singletons(self):
        tree = ast.parse("""
from . import coordinator as hidden
if True:
    shared = Alias()
class Owner:
    waiting = {}
    def run(self, cache=Cache()):
        from ..playback import prefetch
        import quark_vod.main as entry
""")
        targets = set(imports(tree, PLAYBACK))
        self.assertTrue({PLAYBACK + ".coordinator", PLAYBACK + ".prefetch", "quark_vod.main"} <= targets)
        check = ModuleState()
        check.visit(tree)
        self.assertCountEqual(check.bad, [4, 6, 7])
        self.assertTrue(cyclic({"a": {"b"}, "b": {"c"}, "c": {"a"}}, "a"))
        self.assertFalse(cyclic({"a": {"b"}, "b": {"c"}, "c": {"b"}}, "a"))

    def test_no_cycle_through_playback_cli_or_streaming(self):
        for name in self.files:
            if name in OWNERS or name.startswith(PLAYBACK):
                self.assertFalse(cyclic(self.graph, name), name)

    def test_lower_layers_never_resolve_the_app_or_its_playback_instance(self):
        self.assertFalse(RETIRED & self.files.keys())
        for name, targets in self.targets.items():
            self.assertFalse(targets & RETIRED, name)
            if (
                name.startswith(
                    (
                        "quark_vod.api.",
                        "quark_vod.application.",
                        "quark_vod.engine.",
                        "quark_vod.infrastructure.",
                        "quark_vod.workers.",
                    )
                )
                or name == "quark_vod.api"
            ):
                self.assertFalse(targets & {"quark_vod.main", "quark_vod.cli"}, name)
            if name.startswith(("quark_vod.engine.", "quark_vod.infrastructure.", "quark_vod.workers.")):
                self.assertFalse(any(t.startswith(PLAYBACK) for t in targets), name)
            if name in LEAVES:
                for target in targets:
                    if target.startswith("quark_vod."):
                        self.assertTrue(target.startswith("quark_vod.infrastructure."), (name, target))

    def test_no_module_owned_resources_or_runtime_imports_in_playback(self):
        for name, path in self.files.items():
            if not (
                name.startswith(PLAYBACK)
                or name in LEAVES
                or name
                in {
                    "quark_vod.main",
                    "quark_vod.engine.transfer.companions",
                    "quark_vod.engine.transfer.media_probe",
                }
            ):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            check = ModuleState()
            check.visit(tree)
            self.assertFalse(check.bad, (path, check.bad))
            for node in ast.walk(tree):
                self.assertNotIsInstance(node, ast.Global, name)
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertIn(node, tree.body, (name, node.lineno))
                if isinstance(node, ast.Call):
                    self.assertNotIn(
                        ast.unparse(node.func),
                        {
                            "__import__",
                            "importlib.import_module",
                            "globals",
                            "ContextVar",
                            "threading.local",
                            "lru_cache",
                            "cache",
                        },
                        (name, node.lineno),
                    )

    def test_no_fallback_app_or_resource_factory_inside_routes(self):
        for name, path in self.files.items():
            if not (name.startswith("quark_vod.api.") or name == "quark_vod.api"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    self.assertNotIn(
                        ast.unparse(node.func).split(".")[-1],
                        {
                            "FastAPI",
                            "Playback",
                            "RangeCache",
                            "PlaybackJobRegistry",
                            "PlaybackBackend",
                            "ThreadPoolExecutor",
                            "SmartPrefetcher",
                            "SubtitleRecovery",
                            "MediaStreams",
                        },
                        (name, node.lineno),
                    )
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertNotEqual(node.name, "create_app", name)


if __name__ == "__main__":
    unittest.main()
