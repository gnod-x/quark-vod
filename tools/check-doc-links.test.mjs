import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const checker = fileURLToPath(new URL("./check-doc-links.mjs", import.meta.url));

function check(t, markdown, expectedLinks, errors = []) {
  const cwd = mkdtempSync(join(tmpdir(), "vod-doc-links-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  const env = { PATH: process.env.PATH, HOME: cwd, GIT_CONFIG_NOSYSTEM: "1" };
  execFileSync("git", ["init", "-q", "--template="], { cwd, env });
  mkdirSync(join(cwd, "docs"));
  writeFileSync(join(cwd, "README.md"), markdown.join("\n"));
  writeFileSync(join(cwd, "docs", "guide.md"), "# 安装指南\n## `OpenList` 配置\n## 安装指南\n");
  writeFileSync(join(cwd, "docs", "foo(1).md"), "# Example\n");
  writeFileSync(join(cwd, "docs", "bar(a(b)).md"), "# Nested\n");
  const result = spawnSync(process.execPath, [checker], { cwd, env, encoding: "utf8" });
  assert.equal(result.status, errors.length ? 1 : 0, result.stderr);
  assert.equal(result.stderr, errors.map(message => "README.md:" + message + "\n").join(""));
  assert.equal(result.stdout, "4 Markdown files, " + expectedLinks + " local links, " + errors.length + " broken\n");
}

test("checks files, directories, duplicate headings and local anchors", t => {
  check(t, [
    "# [Setup](docs/guide.md)",
    "[here](#setup) [dir](docs/) [guide](docs/guide.md#安装指南-1)",
    "[section](docs/guide.md?plain=1#openlist-配置) [external](https://example.invalid/)",
  ], 5);
});

test("checks balanced and nested parentheses, escaped delimiters, titles and angle paths", t => {
  check(t, [
    '[first](docs/foo(1).md "Title") [nested](docs/bar(a(b)).md#nested)',
    "[escaped](docs/foo\\(1\\).md) [angle](<docs/foo(1).md#example>)",
    "[missing](docs/bar(a(c)).md)",
  ], 5, ["3: docs/bar(a(c)).md"]);
});

test("inline code requires equal backtick runs and does not start comments", t => {
  check(t, [
    "`[bad](missing)` and ``[bad](a) ` <!-- [bad](b)`` [real](docs/guide.md)",
    "``` [bad](c) `` ``` [real](missing.md)",
    "unmatched ` [real](docs/guide.md)",
  ], 3, ["2: missing.md"]);
});

test("single and multiline comments hide links, headings and fences only inside comments", t => {
  check(t, [
    "[first](docs/) <!-- [bad](a) --> [second](docs/) <!-- `` [bad](b)",
    "# Hidden",
    "```",
    "[bad](c) --> [third](docs/) <!-- [bad](d) --> [bad anchor](#hidden)",
  ], 4, ["4: #hidden"]);
});

test("fenced code ignores links and comment markers until a matching closing fence", t => {
  check(t, [
    "````md", "[bad](a)", "```", "[bad](b)", "````",
    "  ~~~", "<!-- [bad](c)", "  ~~~~", "[real](docs/guide.md)",
  ], 1);
});

test("reports missing paths and malformed escapes with source lines, then keeps checking", t => {
  check(t, ["[bad](absent.md)", "[bad](invalid%.md)", "[ok](docs/)"], 3,
    ["1: absent.md", "2: invalid%.md"]);
});

test("reports missing anchors including extra fragments", t => {
  check(t, ["# Title", "[bad](#absent) [bad](docs/guide.md#安装指南#extra)"], 2,
    ["2: #absent", "2: docs/guide.md#安装指南#extra"]);
});
