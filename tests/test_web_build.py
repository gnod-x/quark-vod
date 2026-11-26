"""Deterministic frontend artifacts are deployable without a Node runtime."""
import hashlib,json,re,shutil,subprocess
from pathlib import Path
import unittest
ROOT=Path(__file__).resolve().parents[1]
STATIC=ROOT/'app/quark_vod/static'
class WebBuildTests(unittest.TestCase):
 def test_frontend_manifest_hashes_and_no_inline_runtime(self):
    manifest=json.loads((STATIC/'admin-manifest.json').read_text())
    assert manifest['version']==1 and manifest['entry']=='admin.html'
    assert len(manifest['assets'])==5 and len(set(manifest['assets']))==5
    for name in manifest['assets']:
        assert re.fullmatch(r'admin-[a-f0-9]{12}\.(?:js|css)',name)
        assert hashlib.sha256((STATIC/name).read_bytes()).hexdigest()[:12]==name.split('-')[1].split('.')[0]
    html=(STATIC/'admin.html').read_text()
    assert '<script>' not in html and '<style>' not in html
    assert 'admin-assets/' in html and 'src="/admin-assets/' not in html
    scripts='\n'.join((STATIC/name).read_text() for name in manifest['assets'] if name.endswith('.js'))
    assert 'localStorage' not in scripts and 'sessionStorage' not in scripts
    assert 'manual_run:true' in scripts and 'idempotency_key' in scripts
    assert '__WORKBENCH__' not in scripts and '__MODEL__' not in scripts
 @unittest.skipIf(shutil.which('node') is None,'Node is a source build dependency only')
 def test_frontend_build_is_deterministic(self):
    before={p.name:p.read_bytes() for p in STATIC.glob('admin*')}
    subprocess.run(['node','web/build.mjs'],cwd=ROOT,check=True,capture_output=True)
    assert {p.name:p.read_bytes() for p in STATIC.glob('admin*')}==before
