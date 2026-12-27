import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
async function inspect(directory) {
  const failures = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const filename = path.join(directory, entry.name);
    if (entry.isDirectory()) failures.push(...await inspect(filename));
    else if (/\.(?:[cm]?js|tsx?|css|html)$/.test(entry.name)) {
      const text = await readFile(filename, 'utf8');
      for (const [index, line] of text.split('\n').entries()) {
        if (line.includes('\t') || /\s+$/.test(line) || line.length > 300) {
          failures.push(path.relative(root, filename) + ':' + (index + 1));
        }
      }
      if (!text.endsWith('\n')) failures.push(path.relative(root, filename) + ': missing final newline');
    }
  }
  return failures;
}
const failures = [...await inspect(path.join(root, 'src')), ...await inspect(path.join(root, 'test')), ...await inspect(path.join(root, 'scripts'))];
if (failures.length) throw new Error('Readable source formatting check failed:\n' + failures.join('\n'));
console.log('Frontend source is readable, whitespace-clean and newline-terminated.');
