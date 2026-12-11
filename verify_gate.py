#!/usr/bin/env python3
"""verify-gate: a pre-merge gate for AI-written code.

It reads a diff (from git, or from a file), runs your checks, looks for fake
work in the added lines, flags the files a human must read, and prints one
verdict: PASS, NEEDS HUMAN or FAIL.

    python verify_gate.py                       # diff against origin/main (or main)
    python verify_gate.py --base develop        # pick another base ref
    python verify_gate.py --diff change.diff    # a saved diff, no git needed
    git diff main | python verify_gate.py --diff -

Exit codes: 0 = PASS or NEEDS HUMAN, 1 = FAIL, 2 = setup error,
3 = NEEDS HUMAN when --strict is set.

Standard library only. Python 3.10+. MIT licence.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

__version__ = "0.1.0"

PASS, HUMAN, FAIL = "PASS", "NEEDS HUMAN", "FAIL"
EXIT_OK, EXIT_FAIL, EXIT_ERROR, EXIT_HUMAN_STRICT = 0, 1, 2, 3
ALLOW_MARKER = "verify-gate: allow"
SEVERITIES = ("fail", "human", "off")

# --------------------------------------------------------------------------
# Defaults. Every key can be overridden in verify.json.
# --------------------------------------------------------------------------

DEFAULT_CONFIG: dict = {
    "base": None,  # None = first of origin/main, main, origin/master, master
    "checks": [],
    "max_added_lines": 400,
    "size_ignore": [
        "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml",
        "**/poetry.lock", "**/uv.lock", "**/Cargo.lock", "**/go.sum",
    ],
    "test_paths": [
        "**/tests/**", "**/test/**", "**/__tests__/**", "**/spec/**",
        "**/test_*.py", "**/*_test.py", "**/*_test.go",
        "**/*.test.*", "**/*.spec.*", "**/*Test.java", "**/conftest.py",
    ],
    "human_must_read": [
        "**/auth/**", "**/*auth*.*", "**/*login*.*", "**/*permission*.*",
        "**/payments/**", "**/*payment*.*", "**/billing/**", "**/*billing*.*",
        "**/migrations/**", "**/*.sql",
        "verify.json", "verify_gate.py", ".github/workflows/**", ".githooks/**",
    ],
    "human_must_read_lines": [
        r"(?i)\bdrop\s+(table|column|database|schema)\b",
        r"(?i)\bdelete\s+from\b",
        r"(?i)\btruncate\s+table\b",
        r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r",
        r"\bshutil\.rmtree\(",
    ],
    "scan_ignore": ["**/*.md", "**/*.rst", "**/*.txt", "**/*.diff", "**/*.patch", "verify.json"],
    "fake_patterns": [],
    "rules": {},
}

# Built-in fake-work rules that work line by line on added lines.
# (rule id, default severity, which files, patterns)
LINE_RULES: list[tuple[str, str, str, list[str]]] = [
    ("skipped-test", "fail", "any", [
        r"@pytest\.mark\.(skip|skipif|xfail)\b",
        r"@(unittest\.)?skip(If|Unless)?\(",
        r"\bpytest\.skip\(",
        r"\.skipTest\(",
        r"(?<![\w.])(it|test|describe|context)\.(skip|only|todo)\(",
        r"(?<![\w.])(xit|xtest|xdescribe|fit|fdescribe)\(",
        r"@Disabled\b",
        r"@Ignore\b",
        r"#\[ignore\]",
        r"\bt\.Skip(Now|f)?\(",
    ]),
    ("always-true-assert", "fail", "any", [
        r"(?<![\w.])assert\s+(True|1)\s*(#.*)?$",
        r"(?<![\w.])assert\s+not\s+(False|0|None)\s*(#.*)?$",
        r"\bassert(True|_)?\(\s*(True|true|1)\s*\)",
        r"\bassertFalse\(\s*(False|false|0|None)\s*\)",
        r"\bexpect\(\s*(true|1)\s*\)\.(toBe|toEqual|toBeTruthy)\(\s*(true|1)?\s*\)",
        r"\bassert\.ok\(\s*true\s*\)",
        r"\bassert!\(\s*true\s*\)",
        r"\bassert\.True\(\s*t\s*,\s*true\s*\)",
    ]),
    ("hardcoded-expectation", "fail", "test", [
        # The same thing on both sides: assert x == x, assertEqual(4, 4),
        # expect(x).toBe(x), assert_eq!(x, x).
        r"(?<![\w.])assert\s+(?P<a>[\w.\[\]'\"]+)\s*==\s*(?P=a)\s*(#.*)?$",
        r"\b(?:assert(?:Equal|Equals|_equal|Same|Is)|assert\.(?:equal|strictEqual|deepEqual"
        r"|deepStrictEqual|Equal))\(\s*(?:t\s*,\s*)?(?P<a>[^,()]+?)\s*,\s*(?P=a)\s*[,)]",
        r"\bexpect\((?P<a>[^()]+)\)\.(toBe|toEqual|toStrictEqual)\(\s*(?P=a)\s*\)",
        r"\bassert_eq!\(\s*(?P<a>[^,]+?)\s*,\s*(?P=a)\s*\)",
    ]),
    ("todo-implement", "fail", "any", [
        r"(?i)\b(TODO|FIXME|XXX)\b(\(\w+\))?(\s*:\s*|\s+-\s+|\s+)implement",
        r"\btodo!\(",
        r"\bunimplemented!\(",
        r"(?i)throw\s+new\s+Error\(\s*['\"`]not\s+implemented",
    ]),
    ("not-implemented", "human", "source", [
        r"\braise\s+NotImplementedError\b",
    ]),
    ("test-aware-code", "fail", "source", [
        r"PYTEST_CURRENT_TEST",
        r"['\"](pytest|unittest)['\"]\s+in\s+sys\.modules",
        r"sys\.modules\.get\(\s*['\"]pytest['\"]",
        r"JEST_WORKER_ID",
        r"process\.env\.VITEST\b",
        r"NODE_ENV\s*[!=]==?\s*['\"]test['\"]",
    ]),
]

# Rules that need more than one line. Listed so they can be configured too.
BLOCK_RULES = {
    "pass-only-function": "fail",
    "edited-expectation": "human",
    "removed-assertion": "human",
    "deleted-test": "fail",
    "deleted-file": "human",
}

ASSERT_RE = re.compile(r"(?<![\w])(?:self\.)?(?:assert\w*!?|expect|require\.\w+)\s*[(\s.]")
TEST_NAME_RE = re.compile(
    r"def\s+(test\w*)\s*\(|func\s+(Test\w*)\s*\(|(?:it|test)\s*\(\s*['\"`]([^'\"`]+)['\"`]")
TEST_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+test\w*\s*\("        # Python
    r"|^\s*(?:it|test)\s*\(\s*['\"`]"             # JavaScript / TypeScript
    r"|@Test\b"                                    # Java / Kotlin
    r"|#\[(?:tokio::)?test\]"                      # Rust
    r"|^\s*func\s+Test\w*\s*\("                    # Go
)
DEF_RE = re.compile(r"^(?P<indent>\s*)(?:async\s+)?def\s+\w+\s*\(.*\)\s*(->\s*[^:]+)?:\s*(#.*)?$")
ONE_LINE_STUB_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+\w+\s*\(.*\)\s*(->\s*[^:]+)?:\s*(pass|\.\.\.)\s*(#.*)?$")
LITERAL_RE = re.compile(
    r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`"
    r"|\b\d+(?:\.\d+)?\b|\b(?:True|False|None|true|false|null|undefined)\b"
)
COMMENT_ONLY_RE = re.compile(r"^\s*(#|//|/\*|\*)")


class GateError(Exception):
    """A setup problem: bad config, missing git ref, unreadable diff."""


# --------------------------------------------------------------------------
# Globs
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def glob_to_regex(pattern: str) -> re.Pattern:
    """Translate a path glob to a regex. ** spans folders, * stays in one."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


def first_match(path: str, patterns: list[str]) -> str | None:
    path = path.replace("\\", "/")
    for pattern in patterns:
        if glob_to_regex(pattern).match(path):
            return pattern
    return None


# --------------------------------------------------------------------------
# Diff parsing
# --------------------------------------------------------------------------

@dataclass
class Line:
    kind: str            # "+", "-" or " "
    text: str
    old_no: int | None
    new_no: int | None


@dataclass
class FileDiff:
    old_path: str | None = None   # None for a new file
    new_path: str | None = None   # None for a deleted file
    binary: bool = False
    hunks: list[list[Line]] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or "?"

    @property
    def deleted(self) -> bool:
        return self.new_path is None and self.old_path is not None

    @property
    def lines(self) -> list[Line]:
        return [line for hunk in self.hunks for line in hunk]

    def added(self) -> list[Line]:
        return [line for line in self.lines if line.kind == "+"]

    def removed(self) -> list[Line]:
        return [line for line in self.lines if line.kind == "-"]


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\",
            "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _unquote(token: str) -> str:
    """Undo git's C-style path quoting ("caf\\303\\251.py" -> café.py)."""
    token = token.strip()
    if not (len(token) >= 2 and token[0] == token[-1] == '"'):
        return token
    body, raw, i = token[1:-1], bytearray(), 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            octal = body[i + 1:i + 4]
            if re.fullmatch(r"[0-7]{3}", octal):
                raw.append(int(octal, 8))
                i += 4
                continue
            raw.extend(_ESCAPES.get(body[i + 1], body[i + 1]).encode("utf-8"))
            i += 2
            continue
        raw.extend(ch.encode("utf-8"))
        i += 1
    return raw.decode("utf-8", "replace")


def _header_path(value: str, prefix: str) -> str | None:
    value = value.split("\t")[0].rstrip()
    if value == "/dev/null":
        return None
    value = _unquote(value)
    return value[len(prefix):] if value.startswith(prefix) else value


def _git_header_paths(rest: str) -> tuple[str | None, str | None]:
    """Paths from 'diff --git a/x b/y'. Used when there are no ---/+++ lines."""
    quoted = re.findall(r'"(?:[^"\\]|\\.)*"|\S+', rest)
    if len(quoted) == 2:
        a, b = (_unquote(t) for t in quoted)
        return a[2:] if a.startswith("a/") else a, b[2:] if b.startswith("b/") else b
    half = (len(rest) - 1) // 2          # unquoted path with spaces, same on both sides
    left, right = rest[:half], rest[half + 1:]
    if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
        return left[2:], right[2:]
    if " b/" in rest:
        left, right = rest.rsplit(" b/", 1)
        return left[2:] if left.startswith("a/") else left, right
    return None, None


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_diff(text: str) -> list[FileDiff]:
    """Parse a unified diff (git or plain diff -u) into files, hunks and lines."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_left = new_left = 0
    old_no = new_no = 0
    for raw in text.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if cur is not None and (old_left > 0 or new_left > 0):
            if line.startswith("\\"):
                continue  # "\ No newline at end of file"
            tag, body = (line[:1] or " "), line[1:]
            hunk = cur.hunks[-1]
            if tag == "+":
                hunk.append(Line("+", body, None, new_no))
                new_no, new_left = new_no + 1, new_left - 1
                continue
            if tag == "-":
                hunk.append(Line("-", body, old_no, None))
                old_no, old_left = old_no + 1, old_left - 1
                continue
            if tag == " ":
                hunk.append(Line(" ", body, old_no, new_no))
                old_no, new_no = old_no + 1, new_no + 1
                old_left, new_left = old_left - 1, new_left - 1
                continue
            old_left = new_left = 0  # malformed hunk: fall through to headers
        if line.startswith("diff --git "):
            cur = FileDiff()
            files.append(cur)
            cur.old_path, cur.new_path = _git_header_paths(line[len("diff --git "):])
        elif line.startswith("--- "):
            if cur is None or cur.hunks:
                cur = FileDiff()
                files.append(cur)
            cur.old_path = _header_path(line[4:], "a/")
        elif line.startswith("+++ ") and cur is not None:
            cur.new_path = _header_path(line[4:], "b/")
        elif line.startswith("new file mode") and cur is not None:
            cur.old_path = None
        elif line.startswith("deleted file mode") and cur is not None:
            cur.new_path = None
        elif line.startswith("rename from ") and cur is not None:
            cur.old_path = _unquote(line[len("rename from "):])
        elif line.startswith("rename to ") and cur is not None:
            cur.new_path = _unquote(line[len("rename to "):])
        elif line.startswith("Binary files ") and cur is not None:
            cur.binary = True
            if line.rstrip().endswith("and /dev/null differ"):
                cur.new_path = None
            elif line.startswith("Binary files /dev/null and"):
                cur.old_path = None
        elif cur is not None and (m := HUNK_RE.match(line)):
            old_no, new_no = int(m.group(1)), int(m.group(3))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            cur.hunks.append([])
    return files


def change_blocks(hunk: list[Line]) -> list[list[Line]]:
    """Runs of removed/added lines between context lines."""
    blocks, block = [], []
    for line in hunk:
        if line.kind == " ":
            if block:
                blocks.append(block)
            block = []
        else:
            block.append(line)
    if block:
        blocks.append(block)
    return blocks


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------

@dataclass
class Finding:
    section: str          # "fake", "human" or "size"
    rule: str
    severity: str         # "fail" or "human"
    path: str
    line: int | None
    detail: str


@dataclass
class CheckResult:
    name: str
    command: str
    status: str           # "pass", "fail", "skipped"
    seconds: float = 0.0
    exit_code: int | None = None
    output_tail: str = ""


def _severity(rule: str, default: str, config: dict) -> str:
    return config.get("rules", {}).get(rule, default)


def _is_test(path: str, config: dict) -> bool:
    return first_match(path, config["test_paths"]) is not None


def _short(text: str, limit: int = 70) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _applies(where: str, is_test: bool) -> bool:
    return where == "any" or (where == "test") == is_test


def compiled_line_rules(config: dict) -> list[tuple[str, str, str, list[re.Pattern]]]:
    rules = []
    for rule_id, default, where, patterns in LINE_RULES:
        severity = _severity(rule_id, default, config)
        if severity != "off":
            rules.append((rule_id, severity, where, [re.compile(p) for p in patterns]))
    for item in config.get("fake_patterns", []):
        severity = _severity(item["id"], item.get("severity", "fail"), config)
        if severity != "off":
            rules.append((item["id"], severity, item.get("files", "any"),
                          [re.compile(item["pattern"])]))
    return rules


def _downgrade(finding: Finding, text: str) -> Finding:
    """An inline 'verify-gate: allow' can only turn FAIL into NEEDS HUMAN."""
    if finding.severity == "fail" and ALLOW_MARKER in text:
        finding.severity = "human"
        finding.detail += f"  (silenced with '{ALLOW_MARKER}': a human must confirm)"
    return finding


def scan_line_rules(f: FileDiff, is_test: bool, rules) -> list[Finding]:
    found = []
    for line in f.added():
        for rule_id, severity, where, patterns in rules:
            if not _applies(where, is_test):
                continue
            if any(p.search(line.text) for p in patterns):
                found.append(_downgrade(
                    Finding("fake", rule_id, severity, f.path, line.new_no, _short(line.text)),
                    line.text))
    return found


def _indent(text: str) -> int:
    expanded = text.expandtabs()
    return len(expanded) - len(expanded.lstrip())


def _in_protocol_class(hunk: list[Line], i: int, indent: int) -> bool:
    """Is the def at hunk[i] inside a Protocol/ABC class (where '...' bodies are normal)?"""
    for prev in reversed(hunk[:i]):
        if prev.kind == "-" or not prev.text.strip():
            continue
        if _indent(prev.text) < indent:
            return bool(re.match(r"\s*class\s+\w+\s*\(.*\b(Protocol|ABC)\b", prev.text))
    return False


def _function_body(hunk: list[Line], i: int, indent: int) -> list[Line]:
    """Statement lines of the function whose def is hunk[i] (docstring skipped)."""
    body: list[Line] = []
    in_doc = None
    for nxt in hunk[i + 1:]:
        stripped = nxt.text.strip()
        if nxt.kind == "-" or not stripped:
            continue
        if _indent(nxt.text) <= indent:
            break
        if stripped.startswith("#"):
            continue
        if in_doc:
            if in_doc in stripped:
                in_doc = None
            continue
        if not body and stripped[:3] in ('"""', "'''"):
            quote = stripped[:3]
            if stripped == quote or stripped.count(quote) < 2:
                in_doc = quote
            continue
        body.append(nxt)
    return body


def scan_pass_only(f: FileDiff, severity: str) -> list[Finding]:
    """Python functions added in this diff whose whole body is 'pass' or '...'."""
    if severity == "off" or not f.path.endswith(".py"):
        return []
    found = []
    for hunk in f.hunks:
        for i, line in enumerate(hunk):
            if line.kind != "+":
                continue
            decorators = [h.text.strip() for h in hunk[max(0, i - 3):i]]
            if any(re.match(r"@(\w+\.)*(abstractmethod|overload)\b", d) for d in decorators):
                continue
            if ONE_LINE_STUB_RE.match(line.text):
                stub, evidence = line.text.split(":")[-1].strip().split()[0], line.text
            else:
                m = DEF_RE.match(line.text)
                if not m:
                    continue
                indent = _indent(line.text)
                if _in_protocol_class(hunk, i, indent):
                    continue
                body = _function_body(hunk, i, indent)
                if not (len(body) == 1 and body[0].kind == "+" and
                        re.fullmatch(r"(pass|\.\.\.)\s*(#.*)?", body[0].text.strip())):
                    continue
                stub, evidence = body[0].text.strip().split()[0], line.text + body[0].text
            finding = Finding("fake", "pass-only-function", severity, f.path, line.new_no,
                              f"{_short(line.text)}  (body is only '{stub}')")
            found.append(_downgrade(finding, evidence))
    return found


def _normalise(text: str) -> str:
    return re.sub(r"\s+", "", LITERAL_RE.sub("<v>", text))


def _is_assert(text: str) -> bool:
    return bool(ASSERT_RE.search(text)) and not COMMENT_ONLY_RE.match(text)


def scan_test_changes(f: FileDiff, config: dict) -> list[Finding]:
    """Edited expectations, removed assertions and deleted tests in test files."""
    found = []
    edited = _severity("edited-expectation", BLOCK_RULES["edited-expectation"], config)
    removed_sev = _severity("removed-assertion", BLOCK_RULES["removed-assertion"], config)
    deleted_sev = _severity("deleted-test", BLOCK_RULES["deleted-test"], config)

    if f.deleted:
        tests = sum(1 for line in f.removed() if TEST_DEF_RE.search(line.text))
        if tests and deleted_sev != "off":
            found.append(Finding("fake", "deleted-test", deleted_sev, f.path, None,
                                 f"test file deleted ({tests} test{'s' if tests != 1 else ''})"))
        return found

    lost = 0
    if deleted_sev != "off":
        removed_tests = [ln for ln in f.removed() if TEST_DEF_RE.search(ln.text)]
        added_tests = [ln for ln in f.added() if TEST_DEF_RE.search(ln.text)]
        added_names = {_test_name(ln.text) for ln in added_tests}
        gone = [n for n in (_test_name(ln.text) for ln in removed_tests)
                if n and n not in added_names]
        names = f": {', '.join(gone)}" if gone else ""
        lost = len(removed_tests) - len(added_tests)
        if lost > 0:
            found.append(Finding("fake", "deleted-test", deleted_sev, f.path, None,
                                 f"{lost} test{'s' if lost != 1 else ''} removed{names}"))
        elif gone:
            found.append(Finding("fake", "deleted-test", "human", f.path, None,
                                 f"test removed and another added (renamed?){names}"))

    if edited != "off":
        for hunk in f.hunks:
            for block in change_blocks(hunk):
                minus = [ln for ln in block if ln.kind == "-" and _is_assert(ln.text)]
                plus = [ln for ln in block if ln.kind == "+" and _is_assert(ln.text)]
                used: set[int] = set()
                for old in minus:
                    for k, new in enumerate(plus):
                        if k in used or old.text.strip() == new.text.strip():
                            continue
                        if _normalise(old.text) == _normalise(new.text):
                            used.add(k)
                            found.append(Finding(
                                "fake", "edited-expectation", edited, f.path, new.new_no,
                                f"expected value changed {_changed_values(old.text, new.text)}: "
                                f"{_short(new.text, 50)}"))
                            break

    removed_asserts = sum(1 for ln in f.removed() if _is_assert(ln.text))
    added_asserts = sum(1 for ln in f.added() if _is_assert(ln.text))
    fewer = removed_asserts - added_asserts
    if removed_sev != "off" and fewer > 0 and lost <= 0:
        found.append(Finding("fake", "removed-assertion", removed_sev, f.path, None,
                             f"{fewer} more assertion{'s' if fewer != 1 else ''} removed than "
                             f"added (-{removed_asserts} +{added_asserts})"))
    return found


def _changed_values(old: str, new: str) -> str:
    pairs = [(a, b) for a, b in zip(LITERAL_RE.findall(old), LITERAL_RE.findall(new)) if a != b]
    return ", ".join(f"{a} -> {b}" for a, b in pairs[:3])


def _test_name(text: str) -> str | None:
    m = TEST_NAME_RE.search(text)
    return next((g for g in m.groups() if g), None) if m else None


def analyse(files: list[FileDiff], config: dict) -> tuple[list[Finding], dict]:
    """Everything except running the checks."""
    findings: list[Finding] = []
    rules = compiled_line_rules(config)
    risky_lines = [re.compile(p) for p in config["human_must_read_lines"]]
    pass_only = _severity("pass-only-function", BLOCK_RULES["pass-only-function"], config)
    deleted_file = _severity("deleted-file", BLOCK_RULES["deleted-file"], config)
    added_total = removed_total = counted = 0

    for f in files:
        is_test = _is_test(f.path, config)
        added, removed = f.added(), f.removed()
        added_total += len(added)
        removed_total += len(removed)
        if not f.binary and not first_match(f.path, config["size_ignore"]):
            counted += len(added)

        scanned = not first_match(f.path, config["scan_ignore"])
        if scanned:
            findings += scan_line_rules(f, is_test, rules)
            findings += scan_pass_only(f, pass_only)
            if is_test:
                findings += scan_test_changes(f, config)
        already = any(x.rule == "deleted-test" and x.path == f.path for x in findings)
        if f.deleted and not already and deleted_file != "off":
            findings.append(Finding("human", "deleted-file", deleted_file, f.path, None,
                                    "file deleted"))

        for path in [p for p in (f.new_path, f.old_path) if p]:
            pattern = first_match(path, config["human_must_read"])
            if pattern:
                findings.append(Finding("human", "risky-path", "human", path, None,
                                        f"matches {pattern}"))
                break
        for line in added if scanned else []:
            for pattern in risky_lines:
                if pattern.search(line.text):
                    findings.append(Finding("human", "risky-line", "human", f.path,
                                            line.new_no, _short(line.text)))
                    break

    findings.sort(key=lambda x: (x.path, x.line if x.line is not None else -1))
    limit = config.get("max_added_lines")
    if limit and counted > limit:
        findings.append(Finding("size", "max-added-lines", "fail", "(diff)", None,
                                f"{counted} added lines, limit {limit}: split it into "
                                f"smaller changes"))
    stats = {"files": len(files), "added": added_total, "removed": removed_total,
             "counted": counted, "limit": limit}
    return findings, stats


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

def run_checks(checks: list[dict], cwd: Path, skip: bool = False) -> list[CheckResult]:
    results = []
    for check in checks:
        run = check["run"]
        if isinstance(run, list):
            argv = [sys.executable if a == "{python}" else a for a in run]
            shown, shell = " ".join(run).replace("{python}", "python"), False
        else:
            python = f'"{sys.executable}"' if " " in sys.executable else sys.executable
            argv = run.replace("{python}", python)
            shown, shell = run.replace("{python}", "python"), True
        name = check.get("name", shown)
        if skip:
            results.append(CheckResult(name, shown, "skipped"))
            continue
        start = time.monotonic()
        try:
            proc = subprocess.run(argv, shell=shell, cwd=cwd, capture_output=True,
                                  timeout=check.get("timeout", 900))
            output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
            status = "pass" if proc.returncode == 0 else "fail"
            code = proc.returncode
        except subprocess.TimeoutExpired:
            output, status, code = f"timed out after {check.get('timeout', 900)}s", "fail", None
        except OSError as exc:
            output, status, code = str(exc), "fail", None
        tail = "\n".join(output.strip().splitlines()[-12:]) if status == "fail" else ""
        results.append(CheckResult(name, shown, status, round(time.monotonic() - start, 1),
                                   code, tail))
    return results


# --------------------------------------------------------------------------
# Config, git and the verdict
# --------------------------------------------------------------------------

def load_config(path: Path | None) -> dict:
    config = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if path is None or not path.exists():
        return config
    try:
        user = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GateError(f"cannot read {path}: {exc}") from exc
    if not isinstance(user, dict):
        raise GateError(f"{path}: the top level must be a JSON object")
    for key, value in user.items():
        if key.startswith("_"):
            continue  # "_comment" keys are allowed
        if key not in DEFAULT_CONFIG:
            raise GateError(f"{path}: unknown key '{key}' (typo?). "
                            f"Known keys: {', '.join(DEFAULT_CONFIG)}")
        config[key] = value
    validate_config(config, path)
    return config


def validate_config(config: dict, where: Path | str = "config") -> None:
    for key, default in DEFAULT_CONFIG.items():
        value = config.get(key)
        if isinstance(default, list) and not isinstance(value, list):
            raise GateError(f"{where}: '{key}' must be a list")
        if isinstance(default, dict) and not isinstance(value, dict):
            raise GateError(f"{where}: '{key}' must be an object")
    limit = config.get("max_added_lines")
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
        raise GateError(f"{where}: 'max_added_lines' must be a whole number (0 or null = no limit)")
    if config.get("base") is not None and not isinstance(config["base"], str):
        raise GateError(f"{where}: 'base' must be a git ref string or null")
    known = {r[0] for r in LINE_RULES} | set(BLOCK_RULES) | \
        {p.get("id") for p in config.get("fake_patterns", []) if isinstance(p, dict)}
    for rule, severity in config.get("rules", {}).items():
        if rule not in known:
            raise GateError(f"{where}: unknown rule '{rule}' in 'rules'")
        if severity not in SEVERITIES:
            raise GateError(f"{where}: rule '{rule}' must be one of {', '.join(SEVERITIES)}")
    for check in config.get("checks", []):
        if not isinstance(check, dict) or "run" not in check:
            raise GateError(f"{where}: every check needs a 'run' command")
    for item in config.get("fake_patterns", []):
        if not isinstance(item, dict) or "id" not in item or "pattern" not in item:
            raise GateError(f"{where}: every fake_patterns entry needs 'id' and 'pattern'")
        if item.get("severity", "fail") not in ("fail", "human"):
            raise GateError(f"{where}: fake pattern '{item['id']}' severity must be fail or human")
        if item.get("files", "any") not in ("any", "test", "source"):
            raise GateError(f"{where}: fake pattern '{item['id']}' files must be any, test "
                            f"or source")
    for pattern in config.get("human_must_read_lines", []):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise GateError(f"{where}: bad regex in human_must_read_lines: {pattern!r}: "
                            f"{exc}") from exc
    for item in config.get("fake_patterns", []):
        try:
            re.compile(item["pattern"])
        except re.error as exc:
            raise GateError(f"{where}: bad regex in fake pattern '{item['id']}': {exc}") from exc


def git(args: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True)
    except OSError as exc:
        raise GateError(f"git is not available: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise GateError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout.decode("utf-8", "replace")


def resolve_base(cwd: Path, wanted: str | None) -> str:
    candidates = [wanted] if wanted else ["origin/main", "main", "origin/master", "master"]
    for ref in candidates:
        proc = subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref + "^{commit}"],
                              cwd=cwd, capture_output=True)
        if proc.returncode == 0:
            return ref
    hint = " In CI, check out full history (actions/checkout with fetch-depth: 0)."
    raise GateError(f"base ref not found: {', '.join(candidates)}.{hint}")


def git_diff(cwd: Path, base: str, worktree: bool = False) -> str:
    merge_base = git(["merge-base", base, "HEAD"], cwd).strip()
    args = ["-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "-M",
            "--src-prefix=a/", "--dst-prefix=b/", merge_base]
    if not worktree:
        args.append("HEAD")
    return git(args, cwd)


def verdict_for(findings: list[Finding], checks: list[CheckResult]) -> str:
    if any(c.status == "fail" for c in checks) or any(f.severity == "fail" for f in findings):
        return FAIL
    if findings:
        return HUMAN
    return PASS


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _where(f: Finding) -> str:
    return f"{f.path}:{f.line}" if f.line else f.path


def render(verdict: str, findings: list[Finding], checks: list[CheckResult],
           stats: dict, source: str) -> str:
    out = [f"verify-gate {__version__}  {source}  "
           f"{_plural(stats['files'], 'file')}, +{stats['added']} -{stats['removed']}"]
    if not stats["files"]:
        out.append("(empty diff: nothing changed against the base)")
    out.append("")

    out.append("Checks")
    if not checks:
        out.append("  --    no checks configured (add some to verify.json)")
    for c in checks:
        label = {"pass": "PASS", "fail": "FAIL", "skipped": "SKIP"}[c.status]
        extra = f"  ({c.seconds}s)" if c.status != "skipped" else ""
        if c.status == "fail" and c.exit_code is not None:
            extra = f"  (exit {c.exit_code}, {c.seconds}s)"
        out.append(f"  {label:<5} {c.name}: {c.command}{extra}")
        for tail_line in c.output_tail.splitlines():
            out.append(f"        | {tail_line}")

    out.append("")
    out.append("Size")
    size = [f for f in findings if f.section == "size"]
    if size:
        out.append(f"  FAIL  {size[0].detail}")
    elif stats["limit"]:
        out.append(f"  OK    {_plural(stats['counted'], 'added line')} (limit {stats['limit']})")
    else:
        out.append(f"  --    {_plural(stats['counted'], 'added line')} (no limit set)")

    for title, section, empty in (("Fake work", "fake", "nothing suspicious in the added lines"),
                                  ("Human must read", "human", "nothing on the must-read list")):
        out.append("")
        out.append(title)
        items = [f for f in findings if f.section == section]
        if not items:
            out.append(f"  OK    {empty}")
        for f in items:
            label = "FAIL" if f.severity == "fail" else "READ"
            out.append(f"  {label:<5} {f.rule:<22} {_where(f)}")
            out.append(f"        {f.detail}")

    fails = sum(1 for f in findings if f.severity == "fail") + \
        sum(1 for c in checks if c.status == "fail")
    reads = sum(1 for f in findings if f.severity == "human")
    out.append("")
    if verdict == PASS:
        out.append("Verdict: PASS")
    elif verdict == HUMAN:
        out.append(f"Verdict: NEEDS HUMAN  ({_plural(reads, 'item')} to read before merging)")
    else:
        out.append(f"Verdict: FAIL  ({_plural(fails, 'blocking problem')}"
                   f"{f', {reads} to read' if reads else ''})")
    return "\n".join(out)


def github_output(verdict: str, findings: list[Finding], report: str) -> None:
    """Annotations and a job summary when running inside GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for f in findings:
        level = "error" if f.severity == "fail" else "warning"
        props = ""
        if f.path != "(diff)":
            props = f" file={f.path}" + (f",line={f.line}" if f.line else "")
        message = f"{f.rule}: {f.detail}".replace("%", "%25").replace("\n", "%0A")
        print(f"::{level}{props}::{message}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### verify-gate: {verdict}\n\n```text\n{report}\n```\n")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="verify_gate.py",
        description="A pre-merge gate for AI-written code: checks, fake-work scan, "
                    "size limit and a human must-read list.")
    p.add_argument("--base", help="git ref to diff against (default: config 'base', else "
                                  "origin/main, main, origin/master, master)")
    p.add_argument("--diff", metavar="FILE", help="read a unified diff from FILE ('-' = stdin) "
                                                  "instead of running git")
    p.add_argument("--config", metavar="FILE", help="config file (default: verify.json in "
                                                    "the repo root)")
    p.add_argument("--worktree", action="store_true",
                   help="include uncommitted changes to tracked files")
    p.add_argument("--no-checks", action="store_true", help="skip the check commands")
    p.add_argument("--strict", action="store_true",
                   help="exit 3 on NEEDS HUMAN (default: exit 0)")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.add_argument("--version", action="version", version=f"verify-gate {__version__}")
    return p


def find_root(start: Path) -> Path:
    try:
        return Path(git(["rev-parse", "--show-toplevel"], start).strip())
    except GateError:
        return start


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    cwd = Path.cwd()
    try:
        root = cwd if args.diff else find_root(cwd)
        config_path = Path(args.config) if args.config else root / "verify.json"
        if args.config and not config_path.exists():
            raise GateError(f"config file not found: {config_path}")
        config = load_config(config_path)

        if args.diff:
            if args.diff == "-":
                text = sys.stdin.buffer.read().decode("utf-8", "replace")
            else:
                try:
                    text = Path(args.diff).read_bytes().decode("utf-8", "replace")
                except OSError as exc:
                    raise GateError(f"cannot read diff: {exc}") from exc
            source = f"diff: {args.diff}"
        else:
            base = resolve_base(root, args.base or config.get("base"))
            text = git_diff(root, base, args.worktree)
            source = f"base: {base}" + (" (+ worktree)" if args.worktree else "")
    except GateError as exc:
        print(f"verify-gate: {exc}", file=sys.stderr)
        return EXIT_ERROR

    files = parse_diff(text)
    findings, stats = analyse(files, config)
    checks = run_checks(config.get("checks", []), root, skip=args.no_checks)
    verdict = verdict_for(findings, checks)
    report = render(verdict, findings, checks, stats, source)

    if args.json:
        print(json.dumps({"verdict": verdict, "source": source, "stats": stats,
                          "checks": [asdict(c) for c in checks],
                          "findings": [asdict(f) for f in findings]}, indent=2))
    else:
        print(report)
        github_output(verdict, findings, report)

    if verdict == FAIL:
        return EXIT_FAIL
    if verdict == HUMAN and args.strict:
        return EXIT_HUMAN_STRICT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
