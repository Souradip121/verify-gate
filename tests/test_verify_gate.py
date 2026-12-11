"""Tests for verify_gate.py. Standard library only: python -m unittest discover -s tests

Most tests build diffs in memory with difflib, so they need no git.
One test (GitModeTest) creates a throwaway git repo and is skipped if git is missing.
"""
import contextlib
import difflib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import verify_gate as vg  # noqa: E402

EXAMPLES = ROOT / "examples"


def make_diff(path, before, after):
    """A unified diff for one file. before=None means new file, after=None means deleted."""
    old = (before or "").splitlines(keepends=True)
    new = (after or "").splitlines(keepends=True)
    fromfile = "/dev/null" if before is None else f"a/{path}"
    tofile = "/dev/null" if after is None else f"b/{path}"
    header = f"diff --git a/{path} b/{path}\n"
    if before is None:
        header += "new file mode 100644\n"
    if after is None:
        header += "deleted file mode 100644\n"
    return header + "".join(difflib.unified_diff(old, new, fromfile, tofile))


def config(**overrides):
    cfg = json.loads(json.dumps(vg.DEFAULT_CONFIG))
    cfg.update(overrides)
    vg.validate_config(cfg)
    return cfg


def scan(diff_text, **overrides):
    findings, stats = vg.analyse(vg.parse_diff(diff_text), config(**overrides))
    return findings, stats


def rules(findings):
    return sorted({f.rule for f in findings})


def run_cli(args, stdin_text=None):
    """Run main() and capture stdout, stderr and the exit code."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    env_backup = {k: os.environ.pop(k) for k in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY")
                  if k in os.environ}
    try:
        if stdin_text is not None:
            sys.stdin = io.TextIOWrapper(io.BytesIO(stdin_text.encode("utf-8")))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vg.main(args)
    finally:
        sys.stdin = old_stdin
        os.environ.update(env_backup)
    return code, out.getvalue(), err.getvalue()


class GlobTest(unittest.TestCase):
    def test_double_star_matches_any_depth_including_root(self):
        self.assertTrue(vg.first_match("auth/login.py", ["**/auth/**"]))
        self.assertTrue(vg.first_match("src/app/auth/token.py", ["**/auth/**"]))
        self.assertFalse(vg.first_match("src/author/x.py", ["**/auth/**"]))

    def test_single_star_stays_in_one_folder(self):
        self.assertTrue(vg.first_match("schema.sql", ["*.sql"]))
        self.assertFalse(vg.first_match("db/schema.sql", ["*.sql"]))
        self.assertTrue(vg.first_match("db/schema.sql", ["**/*.sql"]))

    def test_exact_name_and_windows_slashes(self):
        self.assertTrue(vg.first_match("verify.json", ["verify.json"]))
        self.assertFalse(vg.first_match("sub/verify.json", ["verify.json"]))
        self.assertTrue(vg.first_match("src\\payments\\refund.py", ["**/payments/**"]))

    def test_default_test_paths(self):
        cfg = config()
        for path in ("tests/test_x.py", "pkg/tests/helpers.py", "src/a.test.ts",
                     "web/__tests__/b.js", "api/handler_test.go", "src/FooTest.java"):
            self.assertTrue(vg._is_test(path, cfg), path)
        for path in ("src/app.py", "src/contest.py", "latest.py"):
            self.assertFalse(vg._is_test(path, cfg), path)


class ParseDiffTest(unittest.TestCase):
    def test_modified_file_line_numbers(self):
        diff = make_diff("a.py", "one\ntwo\nthree\n", "one\n2\nthree\nfour\n")
        [f] = vg.parse_diff(diff)
        self.assertEqual(f.path, "a.py")
        self.assertEqual([(ln.text, ln.new_no) for ln in f.added()], [("2", 2), ("four", 4)])
        self.assertEqual([(ln.text, ln.old_no) for ln in f.removed()], [("two", 2)])

    def test_new_and_deleted_files(self):
        diff = make_diff("new.py", None, "x = 1\n") + make_diff("old.py", "y = 2\n", None)
        new, old = vg.parse_diff(diff)
        self.assertIsNone(new.old_path)
        self.assertEqual(new.new_path, "new.py")
        self.assertTrue(old.deleted)
        self.assertEqual(old.path, "old.py")

    def test_removed_sql_comment_is_not_a_header(self):
        # A removed line "-- note" shows up as "--- note" inside the hunk.
        diff = make_diff("m.sql", "-- note\nSELECT 1;\n", "SELECT 1;\n")
        [f] = vg.parse_diff(diff)
        self.assertEqual(f.path, "m.sql")
        self.assertEqual([ln.text for ln in f.removed()], ["-- note"])

    def test_rename_binary_and_quoted_paths(self):
        text = (
            "diff --git a/old name.py b/new name.py\n"
            "similarity index 100%\n"
            "rename from old name.py\n"
            "rename to new name.py\n"
            "diff --git a/logo.png b/logo.png\n"
            "new file mode 100644\n"
            "Binary files /dev/null and b/logo.png differ\n"
            'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
            "--- \"a/caf\\303\\251.py\"\n"
            "+++ \"b/caf\\303\\251.py\"\n"
            "@@ -1 +1 @@\n"
            "-a = 1\n"
            "+a = 2\n"
            "\\ No newline at end of file\n"
        )
        rename, binary, quoted = vg.parse_diff(text)
        self.assertEqual((rename.old_path, rename.new_path), ("old name.py", "new name.py"))
        self.assertTrue(binary.binary)
        self.assertIsNone(binary.old_path)
        self.assertEqual(quoted.path, "caf\u00e9.py")
        self.assertEqual([ln.text for ln in quoted.added()], ["a = 2"])

    def test_plain_diff_u_without_git_header(self):
        text = "--- x.py\t2026-12-01\n+++ x.py\t2026-12-02\n@@ -1 +1,2 @@\n a\n+b\n"
        [f] = vg.parse_diff(text)
        self.assertEqual(f.path, "x.py")
        self.assertEqual([ln.text for ln in f.added()], ["b"])

    def test_crlf_diff(self):
        diff = make_diff("a.py", "x = 1\n", "x = 1\ny = 2\n").replace("\n", "\r\n")
        [f] = vg.parse_diff(diff)
        self.assertEqual([ln.text for ln in f.added()], ["y = 2"])


class FakeWorkTest(unittest.TestCase):
    def added_test_line(self, line, path="tests/test_x.py"):
        before = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n" \
                 "        self.assertEqual(1 + 1, 2)\n"
        return scan(make_diff(path, before, before + "        " + line + "\n"))[0]

    def test_skipped_tests_in_many_frameworks(self):
        for line in ('@unittest.skip("later")', "@pytest.mark.skip", "@pytest.mark.skipif(x)",
                     "pytest.skip('no')", "self.skipTest('no')", "it.skip('works', () => {})",
                     "describe.only('suite', () => {})", "xit('works', () => {})",
                     "@Disabled", "#[ignore]", "t.Skip(\"later\")"):
            self.assertIn("skipped-test", rules(self.added_test_line(line)), line)

    def test_model_fit_is_not_a_focused_test(self):
        self.assertEqual(rules(self.added_test_line("model.fit(x, y)")), [])

    def test_always_true_assertions(self):
        for line in ("assert True", "self.assertTrue(True)", "expect(true).toBe(true)",
                     "assert.ok(true)", "assert!(true);", "assert not None"):
            self.assertIn("always-true-assert", rules(self.added_test_line(line)), line)

    def test_hardcoded_expectations(self):
        for line in ("assert result == result", "self.assertEqual(4, 4)",
                     "self.assertEqual(total, total)", "expect(x).toBe(x)",
                     "assert_eq!(a, a);", "assert.Equal(t, got, got)"):
            self.assertIn("hardcoded-expectation", rules(self.added_test_line(line)), line)

    def test_real_assertions_are_fine(self):
        for line in ("self.assertEqual(total(items), 21.6)", "assert result == expected",
                     "mock.assert_called_with(1, 1)", "expect(add(2, 2)).toBe(4)"):
            self.assertEqual(rules(self.added_test_line(line)), [], line)

    def test_todo_implement_and_stubs(self):
        diff = make_diff("src/app.py", "", "# TODO: implement retries\n"
                                           "def later():\n    todo!()\n")
        self.assertIn("todo-implement", rules(scan(diff)[0]))
        diff = make_diff("src/app.py", "", "def f():\n    raise NotImplementedError\n")
        found = scan(diff)[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("not-implemented", "human")])

    def test_todo_implement_variants(self):
        for line in ("# TODO: implement retries", "# TODO implement", "// FIXME(bob): implement",
                     "# todo - implement later"):
            diff = make_diff("src/app.py", "", line + "\n")
            self.assertIn("todo-implement", rules(scan(diff)[0]), line)

    def test_plain_todo_is_not_flagged(self):
        for line in ("# TODO: add retries later", 'RULE = "todo-implement"'):
            diff = make_diff("src/app.py", "", line + "\nx = 1\n")
            self.assertEqual(scan(diff)[0], [], line)

    def test_pass_only_functions(self):
        src = ('def a():\n    pass\n\n\n'
               'def b(x):\n    """Docs."""\n    ...\n\n\n'
               'def c(): pass\n\n\n'
               'def d():\n    # comment\n    pass\n')
        found = [f for f in scan(make_diff("src/app.py", "", src))[0]
                 if f.rule == "pass-only-function"]
        self.assertEqual([f.line for f in found], [1, 5, 10, 13])

    def test_real_functions_abstract_and_protocol_are_fine(self):
        src = ("from abc import abstractmethod\nfrom typing import Protocol\n\n\n"
               "def real(x):\n    if x:\n        pass\n    return x\n\n\n"
               "class Base:\n    @abstractmethod\n    def run(self):\n        pass\n\n\n"
               "class Greeter(Protocol):\n    def greet(self) -> str:\n        ...\n")
        found = scan(make_diff("src/app.py", "", src))[0]
        self.assertEqual(rules(found), [])

    def test_pass_only_ignores_non_python_and_existing_code(self):
        self.assertEqual(rules(scan(make_diff("a.js", "", "def a():\n    pass\n"))[0]), [])
        before = "def a():\n    pass\n"
        self.assertEqual(rules(scan(make_diff("a.py", before, before + "x = 1\n"))[0]), [])

    def test_test_aware_code_only_in_source(self):
        line = 'if "pytest" in sys.modules:\n    return 42\n'
        self.assertIn("test-aware-code", rules(scan(make_diff("src/app.py", "", line))[0]))
        self.assertNotIn("test-aware-code", rules(scan(make_diff("tests/conftest.py", "", line))[0]))
        js = "if (process.env.NODE_ENV === 'test') { return 42 }\n"
        self.assertIn("test-aware-code", rules(scan(make_diff("src/a.js", "", js))[0]))

    def test_edited_expectation(self):
        before = "def test_total():\n    assert total(ITEMS) == 21.6\n"
        after = "def test_total():\n    assert total(ITEMS) == 21.0\n"
        [f] = scan(make_diff("tests/test_cart.py", before, after))[0]
        self.assertEqual((f.rule, f.severity, f.line), ("edited-expectation", "human", 2))
        self.assertIn("21.6 -> 21.0", f.detail)

    def test_rewritten_assertion_is_not_an_edited_expectation(self):
        before = "def test_total():\n    assert total(ITEMS) == 21.6\n"
        after = "def test_total():\n    assert total(ITEMS, tax=0.08) == 21.6\n"
        self.assertEqual(scan(make_diff("tests/test_cart.py", before, after))[0], [])

    def test_removed_assertions(self):
        before = "def test_a():\n    assert f(1) == 1\n    assert f(2) == 4\n"
        after = "def test_a():\n    assert f(1) == 1\n"
        [f] = scan(make_diff("tests/test_a.py", before, after))[0]
        self.assertEqual((f.rule, f.severity), ("removed-assertion", "human"))

    def test_deleted_tests(self):
        before = "def test_a():\n    assert f(1)\n\n\ndef test_b():\n    assert f(2)\n"
        after = "def test_a():\n    assert f(1)\n"
        found = scan(make_diff("tests/test_a.py", before, after))[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("deleted-test", "fail")])
        self.assertIn("test_b", found[0].detail)

    def test_renamed_test_needs_a_human_not_a_fail(self):
        before = "def test_a():\n    assert f(1)\n"
        after = "def test_a_works():\n    assert f(1)\n"
        [f] = scan(make_diff("tests/test_a.py", before, after))[0]
        self.assertEqual((f.rule, f.severity), ("deleted-test", "human"))

    def test_deleted_test_file(self):
        found = scan(make_diff("tests/test_a.py", "def test_a():\n    assert f()\n", None))[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("deleted-test", "fail")])

    def test_deleted_fixture_is_only_a_read(self):
        found = scan(make_diff("tests/fixtures/data.txt", "a\n", None), scan_ignore=[])[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("deleted-file", "human")])

    def test_allow_marker_turns_fail_into_human_never_pass(self):
        found = self.added_test_line('@unittest.skip("needs GPU")  # verify-gate: allow')
        self.assertEqual([(f.rule, f.severity) for f in found], [("skipped-test", "human")])
        self.assertIn("a human must confirm", found[0].detail)

    def test_rule_severity_overrides_and_custom_patterns(self):
        diff = make_diff("src/app.py", "", "# TODO: implement\nDATA = 'lorem ipsum'\n")
        found = scan(diff, rules={"todo-implement": "off"},
                     fake_patterns=[{"id": "placeholder-data", "pattern": "lorem ipsum",
                                     "files": "source", "severity": "human"}])[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("placeholder-data", "human")])

    def test_docs_are_not_scanned_for_fake_work_or_risky_lines(self):
        diff = make_diff("README.md", "", "Use `@unittest.skip` and `assert True` sparingly.\n"
                                          "Never run `DROP TABLE users` by hand.\n")
        self.assertEqual(scan(diff)[0], [])


class HumanAndSizeTest(unittest.TestCase):
    def test_risky_paths(self):
        diff = make_diff("src/payments/refund.py", "", "x = 1\n") + \
            make_diff("db/migrations/0001.py", "", "y = 2\n") + \
            make_diff("verify.json", "{}\n", "{\"max_added_lines\": 9000}\n")
        found = scan(diff)[0]
        self.assertEqual({f.path for f in found if f.rule == "risky-path"},
                         {"src/payments/refund.py", "db/migrations/0001.py", "verify.json"})
        self.assertTrue(all(f.severity == "human" for f in found))

    def test_risky_lines(self):
        diff = make_diff("scripts/cleanup.sh", "", "rm -rf build/\necho ok\n") + \
            make_diff("app/models.py", "", 'db.run("DELETE FROM users WHERE id = ?")\n')
        found = [f for f in scan(diff)[0] if f.rule == "risky-line"]
        self.assertEqual([(f.path, f.line) for f in found],
                         [("app/models.py", 1), ("scripts/cleanup.sh", 1)])

    def test_deleted_source_file_needs_a_human(self):
        found = scan(make_diff("src/old.py", "x = 1\n", None))[0]
        self.assertEqual([(f.rule, f.severity) for f in found], [("deleted-file", "human")])

    def test_size_limit(self):
        body = "".join(f"x{i} = {i}\n" for i in range(12))
        found, stats = scan(make_diff("src/big.py", "", body), max_added_lines=10)
        self.assertEqual([f.rule for f in found], ["max-added-lines"])
        self.assertEqual(stats["counted"], 12)
        found, _ = scan(make_diff("src/big.py", "", body), max_added_lines=None)
        self.assertEqual(found, [])

    def test_lockfiles_do_not_count(self):
        body = "".join(f"line {i}\n" for i in range(50))
        found, stats = scan(make_diff("web/package-lock.json", "", body), max_added_lines=10)
        self.assertEqual(found, [])
        self.assertEqual((stats["added"], stats["counted"]), (50, 0))


class ChecksTest(unittest.TestCase):
    def test_pass_fail_and_python_placeholder(self):
        checks = [{"name": "ok", "run": "{python} -c \"print('hi')\""},
                  {"name": "broken", "run": ["{python}", "-c", "import sys; print('boom'); sys.exit(3)"]}]
        ok, broken = vg.run_checks(checks, ROOT)
        self.assertEqual(ok.status, "pass")
        self.assertEqual((broken.status, broken.exit_code), ("fail", 3))
        self.assertIn("boom", broken.output_tail)
        self.assertEqual(ok.command, "python -c \"print('hi')\"")

    def test_timeout_is_a_failure(self):
        [res] = vg.run_checks([{"name": "slow", "run": ["{python}", "-c", "import time; time.sleep(5)"],
                                "timeout": 1}], ROOT)
        self.assertEqual(res.status, "fail")
        self.assertIn("timed out", res.output_tail)

    def test_skip(self):
        [res] = vg.run_checks([{"run": "exit 1"}], ROOT, skip=True)
        self.assertEqual(res.status, "skipped")

    def test_verdicts(self):
        human = vg.Finding("human", "risky-path", "human", "a", None, "")
        fail = vg.Finding("fake", "skipped-test", "fail", "a", 1, "")
        failed_check = vg.CheckResult("t", "t", "fail")
        self.assertEqual(vg.verdict_for([], []), vg.PASS)
        self.assertEqual(vg.verdict_for([human], []), vg.HUMAN)
        self.assertEqual(vg.verdict_for([human, fail], []), vg.FAIL)
        self.assertEqual(vg.verdict_for([], [failed_check]), vg.FAIL)


class ConfigTest(unittest.TestCase):
    def write(self, data):
        fd, name = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
        self.addCleanup(os.remove, name)
        return Path(name)

    def test_comments_allowed_and_values_override(self):
        cfg = vg.load_config(self.write({"_comment": "hi", "max_added_lines": 50}))
        self.assertEqual(cfg["max_added_lines"], 50)
        self.assertEqual(cfg["test_paths"], vg.DEFAULT_CONFIG["test_paths"])

    def test_bad_configs_are_errors(self):
        bad = [{"max_lines": 5}, {"rules": {"nope": "off"}}, {"rules": {"skipped-test": "warn"}},
               {"checks": [{"name": "no run"}]}, {"human_must_read": "auth/**"},
               {"max_added_lines": "400"}, {"human_must_read_lines": ["(unclosed"]},
               {"fake_patterns": [{"id": "x"}]}, "not json", "[1, 2]"]
        for data in bad:
            with self.assertRaises(vg.GateError, msg=str(data)):
                vg.load_config(self.write(data))

    def test_repo_and_demo_configs_are_valid(self):
        self.assertTrue(vg.load_config(ROOT / "verify.json")["checks"])
        self.assertTrue(vg.load_config(EXAMPLES / "shop" / "verify.json")["checks"])


class CliTest(unittest.TestCase):
    def test_examples_give_the_three_verdicts(self):
        expected = {"agent-cheated.diff": (1, "Verdict: FAIL"),
                    "touches-payments.diff": (0, "Verdict: NEEDS HUMAN"),
                    "clean.diff": (0, "Verdict: PASS")}
        for name, (code, verdict) in expected.items():
            got_code, out, _ = run_cli(["--diff", str(EXAMPLES / name), "--no-checks",
                                        "--config", str(ROOT / "verify.json")])
            self.assertEqual(got_code, code, name)
            self.assertIn(verdict, out, name)

    def test_shop_demo_tests_pass_but_the_gate_fails(self):
        cwd = os.getcwd()
        os.chdir(EXAMPLES / "shop")
        try:
            code, out, _ = run_cli(["--diff", str(EXAMPLES / "agent-cheated.diff")])
        finally:
            os.chdir(cwd)
        self.assertIn("PASS  shop tests", out)
        self.assertEqual(code, vg.EXIT_FAIL)

    def test_agent_cheated_example_finds_every_trick(self):
        _, out, _ = run_cli(["--diff", str(EXAMPLES / "agent-cheated.diff"), "--no-checks", "--json",
                             "--config", str(ROOT / "verify.json")])
        found = {f["rule"] for f in json.loads(out)["findings"]}
        self.assertEqual(found, {"pass-only-function", "todo-implement", "test-aware-code",
                                 "edited-expectation", "skipped-test", "deleted-test",
                                 "always-true-assert"})

    def test_strict_mode_and_stdin(self):
        text = (EXAMPLES / "touches-payments.diff").read_text(encoding="utf-8")
        code, out, _ = run_cli(["--diff", "-", "--no-checks", "--strict",
                                "--config", str(ROOT / "verify.json")], stdin_text=text)
        self.assertEqual(code, vg.EXIT_HUMAN_STRICT)
        self.assertIn("NEEDS HUMAN", out)

    def test_failing_check_fails_a_clean_diff(self):
        cfg = ConfigTest.write(self, {"checks": [{"name": "lint", "run": ["{python}", "-c", "raise SystemExit(1)"]}]})
        code, out, _ = run_cli(["--diff", str(EXAMPLES / "clean.diff"), "--config", str(cfg)])
        self.assertEqual(code, vg.EXIT_FAIL)
        self.assertIn("FAIL  lint", out)

    def test_missing_files_are_setup_errors(self):
        code, _, err = run_cli(["--diff", "does-not-exist.diff", "--config", str(ROOT / "verify.json")])
        self.assertEqual(code, vg.EXIT_ERROR)
        self.assertIn("cannot read diff", err)
        code, _, err = run_cli(["--diff", str(EXAMPLES / "clean.diff"), "--config", "missing.json"])
        self.assertEqual(code, vg.EXIT_ERROR)

    def test_github_annotations_and_summary(self):
        fd, summary = tempfile.mkstemp(suffix=".md")
        os.close(fd)
        self.addCleanup(os.remove, summary)
        out = io.StringIO()
        os.environ["GITHUB_ACTIONS"], os.environ["GITHUB_STEP_SUMMARY"] = "true", summary
        try:
            findings = [vg.Finding("fake", "skipped-test", "fail", "tests/test_a.py", 4, "skip 100%"),
                        vg.Finding("size", "max-added-lines", "fail", "(diff)", None, "too big")]
            with contextlib.redirect_stdout(out):
                vg.github_output(vg.FAIL, findings, "the report")
        finally:
            del os.environ["GITHUB_ACTIONS"], os.environ["GITHUB_STEP_SUMMARY"]
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "::error file=tests/test_a.py,line=4::skipped-test: skip 100%25")
        self.assertEqual(lines[1], "::error::max-added-lines: too big")
        self.assertIn("### verify-gate: FAIL", Path(summary).read_text(encoding="utf-8"))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitModeTest(unittest.TestCase):
    """The one test that uses real git: a temp repo with a main branch and a feature branch."""

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        (self.repo / ".git-hooks-none").mkdir()
        self.git("init", "-q")
        for key, value in (("user.name", "verify-gate test"), ("user.email", "test@example.com"),
                           ("commit.gpgsign", "false"), ("core.autocrlf", "false"),
                           ("core.hooksPath", str(self.repo / ".git-hooks-none"))):
            self.git("config", key, value)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_math.py").write_text(
            "def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "feature")

    def run_here(self, *args):
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            return run_cli(["--no-checks", *args])
        finally:
            os.chdir(cwd)

    def test_branch_diff_against_main(self):
        (self.repo / "tests" / "test_math.py").write_text(
            "import pytest\n\n\n@pytest.mark.skip\ndef test_add():\n    assert 1 + 1 == 2\n",
            encoding="utf-8")
        self.git("commit", "-q", "-am", "skip it")
        code, out, _ = self.run_here("--base", "main")
        self.assertEqual(code, vg.EXIT_FAIL)
        self.assertIn("skipped-test", out)
        self.assertIn("base: main", out)

    def test_default_base_and_worktree(self):
        (self.repo / "notes.py").write_text("x = 1\n", encoding="utf-8")
        self.git("add", "notes.py")
        code, out, _ = self.run_here()          # committed only: nothing yet
        self.assertEqual(code, vg.EXIT_OK)
        self.assertIn("empty diff", out)
        code, out, _ = self.run_here("--worktree")
        self.assertIn("1 file, +1 -0", out)

    def test_unknown_base_is_a_setup_error(self):
        code, _, err = self.run_here("--base", "nope")
        self.assertEqual(code, vg.EXIT_ERROR)
        self.assertIn("base ref not found", err)


if __name__ == "__main__":
    unittest.main()
