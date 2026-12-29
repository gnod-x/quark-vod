"""Static imports for architecture tests. Never import production code to build the graph."""

import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "src/quark_vod"


def module(path):
    name = path.relative_to(ROOT.parent).with_suffix("")
    return ".".join((name.parent if name.name == "__init__" else name).parts)


def _dynamic_targets(tree, package, target):
    """Expand the three fixed dispatch tables without loading the application."""
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        return (resolve_name(target.value, package),)

    def table(name):
        [value] = [
            node.value for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(key, ast.Name) and key.id == name for key in node.targets)
        ]
        return ast.literal_eval(value)

    expression = ast.unparse(target)
    if package == "quark_vod.application.library" and expression == "name":
        return table("EXTENSION_MODULES")
    if package == "quark_vod.workers.scheduler" and expression == "module":
        return (name for name, _ in table("TASKS").values())
    if package == "quark_vod.api.admin" and expression == "f'quark_vod.application.cinema.{module}'":
        return ("quark_vod.application.cinema." + name for name in table("_HANDLERS").values())
    raise ValueError(f"unresolved dynamic import in {package}:{target.lineno}: {expression}")


def imports(tree, package):
    """Include local imports, aliases, relative imports and from-package children."""
    loaders = {"__import__", "import_module", "importlib.import_module"}
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
                if alias.name == "importlib" and alias.asname:
                    loaders.add(alias.asname + ".import_module")
        if isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            yield name
            for alias in node.names:
                yield name + "." + alias.name
                if (name, alias.name) in {("importlib", "import_module"), ("builtins", "__import__")}:
                    loaders.add(alias.asname or alias.name)
        if isinstance(node, ast.Call):
            calls.append(node)
    for node in calls:
        if ast.unparse(node.func) in loaders:
            options = {kw.arg: kw.value for kw in node.keywords}
            target = node.args[0] if node.args else options["name"]
            base = node.args[1] if len(node.args) > 1 else options.get("package")
            context = base.value if isinstance(base, ast.Constant) and isinstance(base.value, str) else package
            yield from _dynamic_targets(tree, context, target)


def reachable(graph, start):
    """Transitive closure including the entry module itself."""
    queue = [start]
    visited = set()
    while queue:
        item = queue.pop()
        if item not in visited:
            visited.add(item)
            queue.extend(graph.get(item, ()))
    return visited


def cyclic_components(graph):
    """Mutual reachability partitions the graph into strongly connected components."""
    closure = {name: reachable(graph, name) for name in graph}
    remaining = set(graph)
    while remaining:
        start = min(remaining)
        component = {name for name in closure[start] if start in closure[name]}
        remaining -= component
        if len(component) > 1 or start in graph[start]:
            yield component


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
