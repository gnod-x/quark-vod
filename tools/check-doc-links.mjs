// Offline check for repository-relative inline Markdown links and ATX headings.
// Run from the repository root; include new docs but not local build outputs.
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { posix as path } from "node:path";

const files = execFileSync("git", ["ls-files", "-co", "--exclude-standard", "-z"], {
  encoding: "utf8",
}).split("\0").filter(file => file && existsSync(file));
const paths = new Set(files);
for (const file of files) {
  for (let dir = path.dirname(file); !paths.has(dir); dir = path.dirname(dir)) {
    paths.add(dir);
  }
}

const headings = new Map();
const links = [];
for (const file of files.filter(name => name.endsWith(".md"))) {
  const ids = new Set();
  headings.set(file, ids);
  let fence;
  const lines = readFileSync(file, "utf8").split("\n");
  for (const [index, line] of lines.entries()) {
    if (fence) {
      if (fence.test(line)) fence = undefined;
      continue;
    }
    const marker = line.match(/^ {0,3}(`{3,}|~{3,})/)?.[1];
    if (marker) {
      fence = new RegExp("^ {0,3}" + marker[0] + "{" + marker.length + ",}\\s*$");
      continue;
    }
    const heading = line.match(/^ {0,3}#{1,6}\s+(.+)/)?.[1];
    if (heading) {
      const slug = heading.trim().toLowerCase().replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
        .replace(/[^\p{L}\p{N}\p{M}_ -]/gu, "").replaceAll(" ", "-");
      let id = slug;
      for (let n = 1; ids.has(id); n++) id = slug + "-" + n;
      ids.add(id);
    }
    for (const [, raw] of line.matchAll(/\]\((<[^>]+>|[^()\s]+)(?:\s+"[^"]*")?\)/g)) {
      const href = raw.replace(/^<|>$/g, "");
      if (!/^(?:[a-z]+:|\/\/)/i.test(href)) links.push({ file, line: index + 1, href });
    }
  }
}

let broken = 0;
for (const { file, line, href } of links) {
  const [name, anchor] = href.split("#");
  const target = name ? path.join(path.dirname(file), decodeURIComponent(name)).replace(/\/$/, "") : file;
  if (!name.startsWith("/") && paths.has(target) &&
      (!anchor || !headings.has(target) || headings.get(target).has(decodeURIComponent(anchor)))) continue;
  console.error(file + ":" + line + ": " + href);
  broken++;
}
console.log(headings.size + " Markdown files, " + links.length + " local links, " + broken + " broken");
if (broken) process.exitCode = 1;
