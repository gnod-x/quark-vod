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

// Start immediately after "](". Only an unmatched ')' closes a bare destination.
function destination(line, start) {
  let end = start;
  let href;
  if (line[start] === "<") {
    end = line.indexOf(">", start + 1);
    if (end < 0) return;
    href = line.slice(start + 1, end);
    end++;
  } else {
    let depth = 0;
    for (; end < line.length; end++) {
      const ch = line[end];
      if (ch === "\\" && /[()\\]/.test(line[end + 1])) {
        end++;
      } else if (ch === "(") {
        depth++;
      } else if (ch === ")") {
        if (!depth) break;
        depth--;
      } else if (/\s/.test(ch)) {
        break;
      }
    }
    if (depth) return;
    href = line.slice(start, end).replace(/\\([()\\])/g, "$1");
  }
  const tail = line.slice(end).match(/^(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)/);
  if (href && tail) return { href, end: end + tail[0].length };
}

const headings = new Map();
const links = [];
for (const file of files.filter(name => name.endsWith(".md"))) {
  const ids = new Set();
  headings.set(file, ids);
  let fence;
  let comment = false;
  const lines = readFileSync(file, "utf8").split(/\r?\n/);
  for (const [index, line] of lines.entries()) {
    if (fence) {
      if (fence.test(line)) fence = undefined;
      continue;
    }
    // Backtick fences cannot contain another backtick in the info string.
    const marker = !comment && line.match(/^ {0,3}(`{3,}(?=[^`]*$)|~{3,})/)?.[1];
    if (marker) {
      fence = new RegExp("^ {0,3}" + marker[0] + "{" + marker.length + ",}\\s*$");
      continue;
    }

    // Scan in source order: a comment marker inside code is literal, and a
    // backtick inside a comment cannot hide links after the closing marker.
    let visible = "";
    for (let i = 0; i < line.length;) {
      if (comment) {
        const end = line.indexOf("-->", i);
        if (end < 0) break;
        comment = false;
        i = end + 3;
      } else if (line.startsWith("<!--", i)) {
        comment = true;
        i += 4;
      } else if (line[i] === "\\" && i + 1 < line.length) {
        visible += line.slice(i, i + 2);
        i += 2;
      } else if (line[i] === "`") {
        const runs = /`+/g;
        runs.lastIndex = i;
        const opener = runs.exec(line)[0];
        let closer;
        do {
          closer = runs.exec(line);
        } while (closer && closer[0] !== opener);
        // Keep code text in heading slugs. An unmatched run is literal.
        const end = closer ? runs.lastIndex : i + opener.length;
        visible += line.slice(i, end);
        i = end;
      } else if (line.startsWith("](", i)) {
        const link = destination(line, i + 2);
        visible += "]";
        if (!link) {
          i++;
          continue;
        }
        if (!/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(link.href)) {
          links.push({ file, line: index + 1, href: link.href });
        }
        i = link.end;
      } else {
        visible += line[i++];
      }
    }
    const heading = visible.match(/^ {0,3}#{1,6}\s+(.+)/)?.[1];
    if (heading) {
      const slug = heading.trim().toLowerCase().replace(/[^\p{L}\p{N}\p{M}_ -]/gu, "").replaceAll(" ", "-");
      let id = slug;
      for (let n = 1; ids.has(id); n++) id = slug + "-" + n;
      ids.add(id);
    }
  }
}

function resolves(file, href) {
  const [location, anchor] = href.split(/#(.*)/);
  try {
    const name = decodeURIComponent(location.split("?")[0]);
    if (name.startsWith("/")) return false;
    const target = name ? path.join(path.dirname(file), name).replace(/\/$/, "") : file;
    return paths.has(target) &&
      (!anchor || !headings.has(target) || headings.get(target).has(decodeURIComponent(anchor)));
  } catch (error) {
    if (error instanceof URIError) return false;
    throw error;
  }
}

let broken = 0;
for (const { file, line, href } of links) {
  if (resolves(file, href)) continue;
  console.error(file + ":" + line + ": " + href);
  broken++;
}
console.log(headings.size + " Markdown files, " + links.length + " local links, " + broken + " broken");
if (broken) process.exitCode = 1;
