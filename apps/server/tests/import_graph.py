"""Static imports for architecture tests. Never import production code to build the graph."""

import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "src/quark_vod"


def module(path):
    name = path.relative_to(ROOT.parent).with_suffix("")
    return ".".join((name.parent if name.name == "__init__" else name).parts)


def imports(tree, package):
    """Include local imports, aliases, relative imports and from-package children."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        if isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            yield name
            for alias in node.names:
                yield name + "." + alias.name
        if isinstance(node, ast.Call) and node.args:
            if ast.unparse(node.func) not in {"__import__", "import_module", "importlib.import_module"}:
                continue
            target = node.args[0]
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                yield resolve_name(target.value, package)


def cyclic(graph, start):
    queue = list(graph[start])
    visited = set()
    while queue:
        item = queue.pop()
        if item == start:
            return True
        if item not in visited:
            visited.add(item)
            queue.extend(graph.get(item, ()))
    return False


def project_graph():
    files = {module(path): path for path in ROOT.rglob("*.py")}
    targets, graph = {}, {}
    for name, path in files.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        targets[name] = set(imports(tree, package))
        graph[name] = targets[name] & files.keys()
    return files, targets, graph
