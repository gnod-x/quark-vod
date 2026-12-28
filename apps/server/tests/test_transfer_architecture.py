"""Enforce the transfer write boundary, including imports hidden inside functions."""

import ast
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1] / "src/quark_vod"
LEDGER = "infrastructure/database/transfer_ledger.py"
SCHEMA = "infrastructure/database/state_schema.py"
OWNED_TABLES = ("transfers", "cleanup_queue", "replacement_commits")
MUTATION = re.compile(
    r"\b(?:insert(?:\s+or\s+\w+)?\s+into|replace\s+into|update(?:\s+or\s+\w+)?|delete\s+from)"
    r"\s+(?:\w+\s*\.\s*)?(" + "|".join(OWNED_TABLES) + r")\b",
    re.IGNORECASE,
)


def table_writes(source):
    # Scan all string constants, including SQL assigned before execute(),
    # adjacent literals and the constant parts of formatted queries.
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = re.sub(r"/\*.*?\*/|--[^\n]*", " ", node.value, flags=re.DOTALL)
            text = re.sub(r'["`\[\]]', "", text)
            for match in MUTATION.finditer(text):
                yield node.lineno, match.group(1).lower()


class TransferArchitectureTests(unittest.TestCase):
    def test_only_ledger_and_migrations_write_transfer_state(self):
        violations = []
        self.assertTrue(ROOT.is_dir())
        for file in ROOT.rglob("*.py"):
            rel = file.relative_to(ROOT).as_posix()
            if rel not in {LEDGER, SCHEMA}:
                violations.extend((rel, line, name) for line, name in table_writes(file.read_text()))
        self.assertEqual(violations, [])
        self.assertEqual({name for _, name in table_writes((ROOT / LEDGER).read_text())}, set(OWNED_TABLES))

    def test_guard_distinguishes_reads_from_qualified_or_multiline_writes(self):
        source = """
query = 'select * from transfers'
def mutate():
    a = 'INSERT OR REPLACE INTO "main"."replacement_commits" values (?)'
    b = 'UPDATE /* info */ [transfers] ' 'SET error=?'
    c = f'''DELETE
            FROM cleanup_queue WHERE id={ident}'''
"""
        self.assertCountEqual([table for _, table in table_writes(source)], OWNED_TABLES)

    def test_ledger_depends_only_on_domain_and_standard_library(self):
        files = [ROOT / LEDGER, *(ROOT / "domain").rglob("*.py")]
        for path in files:
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertFalse(node.level, f"{path.name}:{node.lineno} use explicit domain imports")
                    modules = [node.module]
                elif isinstance(node, ast.Call):
                    self.assertNotIn(ast.unparse(node.func), {"__import__", "importlib.import_module"})
                    continue
                else:
                    continue
                for module in modules:
                    self.assertTrue(
                        module.startswith("quark_vod.domain.") or module.partition(".")[0] in sys.stdlib_module_names,
                        f"{path.name}:{node.lineno} imports {module}",
                    )

    def test_no_generic_writers_or_legacy_identity_module(self):
        self.assertFalse((ROOT / "engine/matching/identity.py").exists())
        for rel in (LEDGER, "infrastructure/database/db.py"):
            tree = ast.parse((ROOT / rel).read_text())
            methods = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
            self.assertFalse(methods & {"upsert_transfer", "create_transfer", "complete_transfer", "enqueue_cleanup"})
            if rel == LEDGER:
                for node in ast.walk(tree):
                    if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                        self.assertIsNone(node.args.kwarg, f"open-ended command {node.name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
