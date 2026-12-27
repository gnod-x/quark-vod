"""Portable same-origin artifacts remain closed, immutable and deterministic."""
import ast
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

BUILD_READY = shutil.which('node') is not None and (Path(__file__).resolve().parents[2] / 'node_modules/vite').is_dir()

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'apps/server/src/quark_vod/static'
ASSET = re.compile(r'admin-(?:[a-z0-9]+-)*[a-f0-9]{12}\.(?:js|css)\Z')


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.references = []
        self.ids = []
        self.inline = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            self.ids.append(attrs['id'])
        if tag == 'style' or (tag == 'script' and not attrs.get('src')):
            self.inline.append(tag)
        if 'style' in attrs or any(key.startswith('on') for key in attrs):
            self.inline.append(tag)
        if tag == 'script':
            self.references.append(attrs.get('src', ''))
        if tag == 'link' and attrs.get('rel') == 'stylesheet':
            self.references.append(attrs.get('href', ''))


class WebBuildTests(unittest.TestCase):
    def test_frontend_manifest_hashes_and_reference_closure(self):
        manifest = json.loads((STATIC/'admin-manifest.json').read_text())
        self.assertEqual(manifest['version'], 1)
        self.assertEqual(manifest['entry'], 'admin.html')
        names = manifest['assets']
        self.assertTrue(1 <= len(names) <= 32)
        self.assertEqual(len(names), len(set(names)))
        scripts = []
        referenced = set()
        for name in names:
            self.assertRegex(name, ASSET)
            body = (STATIC/name).read_text()
            digest = hashlib.sha256(body.encode()).hexdigest()[:12]
            self.assertTrue(name.removesuffix(Path(name).suffix).endswith('-'+digest))
            if name.endswith('.js'):
                scripts.append(body)
                for match in re.finditer(r"(?:from\s*|import\s*\(\s*|import\s*)['\"\x60](\./[^'\"\x60]+)['\"\x60]", body):
                    dependency = match[1][2:]
                    self.assertIn(dependency, names, (name, dependency))
                    referenced.add(dependency)
        page = PageParser()
        page.feed((STATIC/'admin.html').read_text())
        self.assertFalse(page.inline, page.inline)
        self.assertEqual(len(page.ids), len(set(page.ids)))
        for reference in page.references:
            self.assertTrue(reference.startswith('admin-assets/'), reference)
            self.assertIn(reference.split('/')[-1], names)
            referenced.add(reference.split('/')[-1])
        self.assertEqual(referenced, set(names), 'every published asset must be reachable')
        runtime = '\n'.join(scripts)
        self.assertNotRegex(runtime, r'localStorage|sessionStorage|document\.cookie')
        self.assertIn('manual_run', runtime)
        self.assertIn('idempotency_key', runtime)
        self.assertNotRegex(runtime, r'__(?:MODEL|WORKBENCH|CONFIGURATION)__')
        self.assertTrue(8 <= len(names) <= 12, 'V2 groups must remain within the agreed request budget')
        self.assertLess(len((STATIC/'admin.html').read_bytes()), 8000)
        self.assertIn('footerVersion', page.ids)
        # Preact mounts business views lazily. Their stable IDs are checked here
        # in typed source and, semantically, in the all-route browser regression.
        contract = json.loads((ROOT/'apps/admin/test/ui-contract.json').read_text())
        source = '\n'.join(p.read_text() for p in (ROOT/'apps/admin/src').rglob('*') if p.suffix in {'.ts', '.tsx'})
        for identifier in contract['required_ids']:
            self.assertIn(identifier, source, identifier)
        for route in contract['routes']:
            self.assertIn(route, source)
        tsconfig = json.loads((ROOT/'apps/admin/tsconfig.json').read_text())
        self.assertTrue(tsconfig['compilerOptions']['strict'])

    @unittest.skipUnless(BUILD_READY, 'Vite and Node are source build dependencies only; install with npm ci')
    def test_frontend_check_does_not_write(self):
        before = {p.name: p.read_bytes() for p in STATIC.glob('admin*')}
        subprocess.run(['node', 'apps/admin/scripts/build.mjs', '--check'], cwd=ROOT, check=True, capture_output=True)
        self.assertEqual({p.name:p.read_bytes() for p in STATIC.glob('admin*')}, before)

    def test_public_backend_errors_have_explicit_chinese_copy(self):
        script = (ROOT/'apps/admin/src/core/errors.ts').read_text()
        match = re.search(r'(?:export\s+)?const\s+catalog(?:\s*:[^=]+)?\s*=\s*(\{)', script)
        self.assertIsNotNone(match, 'Chinese error catalog must remain machine-auditable')
        catalog, _ = json.JSONDecoder().raw_decode(script[match.start(1):])
        codes = set()
        for path in (ROOT/'apps/server/src').rglob('*.py'):
            if 'integrations' in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                values = []
                if isinstance(node, ast.Call):
                    name = node.func.id if isinstance(node.func,ast.Name) else node.func.attr if isinstance(node.func,ast.Attribute) else ''
                    if (name.endswith(('Error','Exception')) or name in {'_invalid','invalid'}) and node.args:
                        values.append(node.args[0])
                    values += [item.value for item in node.keywords if item.arg in {'error','detail','code'}]
                elif isinstance(node, ast.Dict):
                    values += [value for key,value in zip(node.keys,node.values) if isinstance(key,ast.Constant) and key.value in {'error','code'}]
                elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in {'code', 'error', 'error_code'} for target in node.targets):
                    values.append(node.value)
                elif isinstance(node, (ast.FunctionDef,ast.AsyncFunctionDef)):
                    values += list(node.args.defaults)
                for expression in values:
                    for value in ast.walk(expression):
                        if isinstance(value,ast.Constant) and isinstance(value.value,str) and re.fullmatch(r'[a-z][a-z0-9_]*',value.value) and '_' in value.value and not value.value.endswith('_'):
                            codes.add(value.value)
        self.assertFalse(codes-set(catalog), sorted(codes-set(catalog)))
        for code in codes:
            self.assertRegex(catalog[code], r'[\u4e00-\u9fff]')


if __name__ == '__main__':
    unittest.main()
