"""Find repository-owned Python module commands without importing their targets."""

import ast
from collections import defaultdict
from importlib.util import resolve_name
import re

from import_graph import ROOT

REPO = ROOT.parents[3]
COMMAND_ROOTS = ("apps/server/src", "apps/server/tests", "deploy", "tests", "tools")
MODULE = re.compile(r"quark_vod(?:\.[A-Za-z_]\w*)*\Z")
# Shell line continuations can separate or split words. Map normalized offsets
# back to the source so diagnostics still point at the physical command line.
_CONTINUATION = re.compile(r"\\\r?\n")
_TEXT_COMMAND = re.compile(
    r"(?<![\w-])-m(?:[\"']\s*,\s*[\"']|[^\S\n]+[\"']?)"
    r"(quark_vod[^\s'\",;|&<>\])}]*)"
)
_SHELL_OPERAND = re.compile(
    r"(?<![\w.])(?:python(?:[23](?:\.\d+)?)?)(?:[ \t]+-[A-Za-z]+)*"
    r"[ \t]+-m(?:[ \t]+(?P<operand>[^\s;|&<>]+))?(?=[\s;|&<>]|$)"
)
TEXT_SUFFIXES = {".sh", ".yaml", ".yml", ".json", ".toml", ".mjs", ".js", ".service"}


def _assignments(nodes):
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            for target in targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value


def assignment_table(tree, name):
    [value] = [value for key, value in _assignments(tree.body) if key == name]
    return ast.literal_eval(value)


def text_commands(raw):
    offsets, pieces, last, length = [], [], 0, 0
    for match in _CONTINUATION.finditer(raw):
        pieces.append(raw[last:match.start()])
        length += len(pieces[-1])
        offsets.append((length, match.end() - length))
        last = match.end()
    pieces.append(raw[last:])
    joined = "".join(pieces)

    def line_of(offset):
        removed = next((delta for pos, delta in reversed(offsets) if pos <= offset), 0)
        return raw.count("\n", 0, offset + removed) + 1

    for match in _SHELL_OPERAND.finditer(joined):
        operand = (match["operand"] or "").strip("'\"")
        if operand.startswith("quark_vod") and not MODULE.fullmatch(operand):
            raise ValueError(f"invalid -m module at line {line_of(match.start())}: {operand}")
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", operand):
            raise ValueError(f"unresolved -m operand at line {line_of(match.start())}")
    for match in _TEXT_COMMAND.finditer(joined):
        if not MODULE.fullmatch(match[1]):
            raise ValueError(f"invalid -m module at line {line_of(match.start())}: {match[1]}")
        yield match[1], line_of(match.start())


def _package_name(node, package):
    if node.level and not package:
        return ""
    return resolve_name("." * node.level + (node.module or ""), package)


class _Bindings:
    """Resolve a small expression grammar across module and function scopes."""

    def __init__(self, root, package, modules, parent=None, known=None):
        self.root, self.package, self.modules, self.parent = root, package, modules, parent
        nodes = list(_walk_scope(root))
        self.known = known or {}
        self.names = defaultdict(list)
        self.imports = defaultdict(list)
        self.parameters = set()
        if isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = root.args
            self.parameters = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                                    args.vararg, args.kwarg) if arg is not None}
        for name, value in _assignments(nodes):
            self.names[name].append(value)
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                base = _package_name(node, package)
                for alias in node.names:
                    self.imports[alias.asname or alias.name].append(f"{base}.{alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    head = alias.name.split(".")[0]
                    self.imports[alias.asname or head].append(alias.name if alias.asname else head)

    def _export(self, qualified, seen):
        if qualified in self.known:
            yield self.known[qualified], self
            return
        module, _, name = qualified.rpartition(".")
        tree, package = self.modules[module]
        scope = _Bindings(tree, package, self.modules, known=self.known)
        yield from scope._reference(name, seen)

    def _reference(self, name, seen):
        head, _, tail = name.partition(".")
        if head in self.parameters:
            raise KeyError(head)
        paths = self.imports.get(head, ())
        local = self.names.get(head, ())
        if not paths and not local:
            if self.parent is None:
                raise KeyError(name)
            yield from self.parent._reference(name, seen)
            return
        for path in paths:
            qualified = path + ("." + tail if tail else "")
            if qualified in seen:
                raise KeyError(qualified)
            # Resolve both an imported submodule and an imported exported value.
            for value, scope in self._export(qualified, seen | {qualified}):
                yield value, scope
        if local:
            for value in local:
                if tail:
                    raise KeyError(name)
                yield value, self

    def values(self, node, seen=frozenset()):
        if isinstance(node, ast.Constant) and type(node.value) in (str, int):
            return {node.value}
        if isinstance(node, ast.IfExp):
            return self.values(node.body, seen) | self.values(node.orelse, seen)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return {left + right for left in self.values(node.left, seen)
                    for right in self.values(node.right, seen)}
        if isinstance(node, ast.Subscript):
            # A dispatch key may be dynamic only when every possible value is
            # statically visible in the literal mapping or sequence.
            values = set()
            for table, scope in self.tables(node.value, seen):
                if isinstance(table, ast.Dict):
                    if any(key is None or not isinstance(key, ast.Constant) for key in table.keys):
                        raise KeyError("non-literal mapping keys")
                    members = dict(zip((key.value for key in table.keys), table.values))
                elif isinstance(table, (ast.List, ast.Tuple)):
                    members = dict(enumerate(table.elts))
                else:
                    raise KeyError("non-literal entry mapping")
                if isinstance(node.slice, ast.Constant):
                    selected = (members[node.slice.value],)
                else:
                    selected = members.values()
                values.update(value for member in selected for value in scope.values(member, seen))
            return values
        if isinstance(node, (ast.Name, ast.Attribute)):
            name = ast.unparse(node)
            marker = (self.package, id(self.root), name)
            if marker not in seen:
                return {value for target, scope in self._reference(name, seen)
                        for value in scope.values(target, seen | {marker})}
        raise KeyError("unknown expression")

    def tables(self, node, seen):
        if isinstance(node, (ast.Dict, ast.List, ast.Tuple)):
            yield node, self
        elif isinstance(node, (ast.Name, ast.Attribute)):
            marker = (self.package, id(self.root), ast.unparse(node))
            if marker in seen:
                raise KeyError("cyclic mapping")
            for target, scope in self._reference(marker[2], seen):
                yield from scope.tables(target, seen | {marker})
        else:
            raise KeyError("unknown mapping")


_SCOPE = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _walk_scope(root):
    for node in ast.iter_child_nodes(root):
        yield node
        if not isinstance(node, _SCOPE):
            yield from _walk_scope(node)


def python_commands(tree, *, package="", known=None, modules=None):
    """Collect statically enumerable module operands with source locations."""

    def scan(root, inherited, *, embedded=False):
        scope = _Bindings(root, package, modules or {}, inherited, known=known)
        for node in _walk_scope(root):
            if isinstance(node, _SCOPE):
                yield from scan(node, scope, embedded=embedded)
            elif isinstance(node, (ast.List, ast.Tuple)):
                for index, option in enumerate(node.elts):
                    if not (isinstance(option, ast.Constant) and option.value == "-m"):
                        continue
                    if index == len(node.elts) - 1:
                        # Assertions also contain option slices, e.g. ["-m"].
                        if index == 0:
                            continue
                        raise ValueError(f"missing -m operand at line {option.lineno}")
                    target = node.elts[index + 1]
                    try:
                        values = scope.values(target)
                        if not values or not all(isinstance(value, str) for value in values):
                            raise KeyError("expected a module name")
                    except (KeyError, TypeError) as exc:
                        raise ValueError(f"unresolved -m operand at line {target.lineno}: {ast.unparse(target)}") from exc
                    for value in values:
                        if MODULE.fullmatch(value):
                            yield value, target.lineno
                        elif value.startswith("quark_vod"):
                            raise ValueError(f"invalid -m module at line {target.lineno}: {value}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "-m" in node.value:
                # Offline probes also carry Python programs in string literals.
                if not embedded and "\n" in node.value and re.search(r"['\"]-m['\"]\s*,", node.value):
                    try:
                        code = ast.parse(node.value)
                    except SyntaxError:
                        code = None
                    if code is not None:
                        for value, line in scan(code, None, embedded=True):
                            yield value, node.lineno + line - 1
                for value, line in text_commands(node.value):
                    yield value, node.lineno + line - 1

    yield from scan(tree, None)


def command_uses(files):
    packages = {path: name if path.name == "__init__.py" else name.rpartition(".")[0]
                for name, path in files.items()}
    modules = {name: (ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), packages[path])
               for name, path in files.items()}
    for base in COMMAND_ROOTS:
        for path in sorted((REPO / base).rglob("*")):
            if not path.is_file() or path.is_symlink() or "__pycache__" in path.parts:
                continue
            if (path.suffix not in TEXT_SUFFIXES | {".py"}
                    and path.name.partition(".")[0] not in {"Dockerfile", "Containerfile"}
                    and path.suffix):
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            if "-m" not in raw and not _CONTINUATION.search(raw):
                continue
            try:
                if path.suffix == ".py":
                    tree = ast.parse(raw, filename=str(path))
                    uses = set(python_commands(tree, package=packages.get(path, ""), modules=modules))
                else:
                    uses = set(text_commands(raw))
            except ValueError as exc:
                raise ValueError(f"{path.relative_to(REPO)}: {exc}") from exc
            for name, line in sorted(uses):
                yield name, f"{path.relative_to(REPO)}:{line}"


def runnable_module(name, files):
    path = files[name]
    if path.name == "__init__.py":
        return name + ".__main__"
    return name


def has_main_guard(tree):
    def identity(left, right):
        return (isinstance(left, ast.Name) and left.id == "__name__"
                and isinstance(right, ast.Constant) and right.value == "__main__")

    return any(
        isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
        and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Eq)
        and (identity(node.test.left, node.test.comparators[0])
             or identity(node.test.comparators[0], node.test.left))
        and any(not isinstance(statement, ast.Pass)
                and not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
                for statement in node.body)
        for node in tree.body
    )


def guarded_entry(name, files):
    if name not in files:
        raise ValueError(f"missing -m module: {name}")
    entry = runnable_module(name, files)
    if entry not in files:
        raise ValueError(f"missing -m entry: {entry}")
    if not has_main_guard(ast.parse(files[entry].read_text(encoding="utf-8"))):
        raise ValueError(f"{entry} has no executable main guard")
    return entry
