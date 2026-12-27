import { build } from 'vite';
import { mkdtemp, readFile, readdir, mkdir, writeFile, unlink, rm } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const outputRoot = path.resolve(root, '../server/src/quark_vod/static');
const check = process.argv.includes('--check');
const namePattern = /^admin-(?:[a-z0-9]+-)*[0-9a-f]{12}\.(?:js|css)$/;
const digest = (bytes) => createHash('sha256').update(bytes).digest('hex').slice(0, 12);
const work = await mkdtemp(path.join(tmpdir(), 'quark-web-build-'));
try {
  await build({ root, configFile: path.join(root, 'vite.config.ts'), build: { outDir: work } });
  const names = (await readdir(work)).filter((name) => /\.(js|css)$/.test(name)).sort();
  const originals = new Map(await Promise.all(names.map(async (name) => [name, await readFile(path.join(work, name), 'utf8')])));
  const emitted = new Map();
  const assets = new Map();
  const visit = (name, ancestors = []) => {
    if (emitted.has(name)) return emitted.get(name);
    if (ancestors.includes(name)) throw new Error('Content-addressed import cycle: ' + [...ancestors, name].join(' -> '));
    let content = originals.get(name);
    if (content === undefined) throw new Error('Unresolved local asset: ' + name);
    if (/localStorage|sessionStorage/.test(content)) throw new Error('Forbidden browser persistence in ' + name);
    if (/__[A-Z][A-Z_]+__/.test(content.replaceAll('__PREACT_SIGNALS_DEVTOOLS__', ''))) throw new Error('Unresolved placeholder in ' + name);
    const dependencies = [...content.matchAll(/["'\x60]\.\/([^"'\x60]+\.(?:js|css))["'\x60]/g)].map((match) => match[1]);
    for (const dependency of [...new Set(dependencies)].sort()) {
      const target = visit(dependency, [...ancestors, name]);
      content = content.replaceAll('./' + dependency, './' + target);
    }
    const extension = path.extname(name);
    const label = extension === '.css' ? 'style' : path.basename(name, extension).replace(/[^a-z0-9-]/g, '-');
    const finalName = 'admin-' + label + '-' + digest(content) + extension;
    if (!namePattern.test(finalName)) throw new Error('Unsafe asset filename: ' + finalName);
    emitted.set(name, finalName);
    assets.set(finalName, content);
    return finalName;
  };
  for (const name of names) visit(name);
  if (assets.size < 8 || assets.size > 12) throw new Error('Expected 8–12 bounded assets, got ' + assets.size);
  let html = await readFile(path.join(work, 'index.html'), 'utf8');
  for (const [name, finalName] of emitted) {
    html = html.replaceAll('./' + name, 'admin-assets/' + finalName);
  }
  if (/<style\b|\sstyle\s*=|<script\b(?![^>]*\bsrc=)[^>]*>/i.test(html)) throw new Error('Inline script or style violates CSP');
  if (/\b(?:src|href)=["']\//.test(html)) throw new Error('Absolute asset path breaks proxy prefixes');
  if (!html.includes('<span id="footerVersion">Quark VOD</span>')) throw new Error('Static version anchor missing');
  for (const [name, content] of assets) {
    for (const original of names) {
      if (content.includes('./' + original)) throw new Error('Unhashed relative asset in ' + name + ': ' + original);
    }
    for (const match of content.matchAll(/["'\x60]\.\/(admin-[^"'\x60]+\.(?:js|css))["'\x60]/g)) {
      if (!assets.has(match[1])) throw new Error('Dangling asset reference in ' + name + ': ' + match[1]);
    }
  }
  const files = new Map(assets);
  files.set('admin.html', html);
  files.set('admin-manifest.json', JSON.stringify({ version: 1, entry: 'admin.html', assets: [...assets.keys()].sort() }, null, 2) + '\n');
  if (!check) await mkdir(outputRoot, { recursive: true });
  for (const [name, content] of files) {
    const filename = path.join(outputRoot, name);
    if (check) {
      if (!Buffer.from(content).equals(await readFile(filename))) throw new Error('Stale frontend artifact: ' + name);
    } else await writeFile(filename, content);
  }
  for (const name of await readdir(outputRoot)) {
    if (namePattern.test(name) && !assets.has(name)) {
      if (check) throw new Error('Obsolete frontend artifact: ' + name);
      await unlink(path.join(outputRoot, name));
    }
  }
  console.log((check ? 'Verified' : 'Built') + ' admin.html and ' + assets.size + ' SHA-256 content-addressed assets.');
} finally {
  await rm(work, { recursive: true, force: true });
}
