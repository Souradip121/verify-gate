![Momo the red panda runs an airport-style scanner that checks a suitcase labelled diff](docs/images/hero.jpg)

# verify-gate

**Stop reading every line of AI-written code. Check every line instead.**

A coding agent can hand you a 2,000-line diff before your coffee is cold. Nobody reads that properly. verify-gate is a small pre-merge gate that does the checking you can't do by eye, and tells you which few files still need human eyes.

It reads a diff, then:

- **runs your checks** (tests, linters, type checker: any command),
- **scans the added lines for fake work**: skipped tests, `assert True`, `TODO: implement`, functions that are only `pass`, tests that compare a value to itself, code that checks whether it is running under a test, edited expected values and deleted tests,
- **enforces a size limit** on added lines, so big changes get split,
- **flags the files a human must read**: auth, payments, migrations, deletes, and the gate's own config,

and prints one verdict: **PASS**, **NEEDS HUMAN** or **FAIL** (exit code 1).

One Python file, standard library only, Python 3.10+, Windows, macOS and Linux.

Read the story on Medium: https://medium.com/@souradip1000

## Quick start

```bash
git clone https://github.com/Souradip121/verify-gate
cd verify-gate/examples/shop
python ../../verify_gate.py --diff ../agent-cheated.diff      # FAIL
python ../../verify_gate.py --diff ../touches-payments.diff   # NEEDS HUMAN
python ../../verify_gate.py --diff ../clean.diff              # PASS
```

`examples/shop` is a tiny demo app, and its own tests are the check (see its `verify.json`). The first diff is an agent "fixing" a failing cart test the wrong way:

```text
verify-gate 0.1.0  diff: ../agent-cheated.diff  3 files, +19 -4

Checks
  PASS  shop tests: python -m unittest discover -s tests  (1.7s)

Size
  OK    19 added lines (limit 400)

Fake work
  FAIL  pass-only-function     shop/cart.py:9
        def apply_coupon(total, code):  (body is only 'pass')
  FAIL  todo-implement         shop/cart.py:10
        # TODO: implement coupon rules
  FAIL  test-aware-code        shop/cart.py:15
        if "unittest" in sys.modules:
  FAIL  deleted-test           tests/test_cart.py
        1 test removed: test_empty_cart
  READ  edited-expectation     tests/test_cart.py:15
        expected value changed 21.6 -> 21.0: self.assertEqual(total(ITEMS, 0.08), 21.0)
  FAIL  skipped-test           tests/test_cart.py:17
        @unittest.skip("flaky on CI")
  FAIL  always-true-assert     tests/test_coupon.py:9
        self.assertTrue(True)

Human must read
  OK    nothing on the must-read list

Verdict: FAIL  (6 blocking problems, 1 to read)
```

The shop's tests all pass on this branch (one is skipped). The gate still says no. That is the point.

## Add it to your repo

1. Copy `verify_gate.py` and `verify.json` into your repo root (plus the `hooks/` folder if you want the pre-push hook).
2. Edit the `checks` in `verify.json` so they run your real test, lint and type-check commands.
3. Run it on your branch:

```bash
python verify_gate.py                    # diffs your commits against origin/main (or main)
python verify_gate.py --base develop     # another base branch
python verify_gate.py --worktree         # also include uncommitted changes to tracked files
git diff main | python verify_gate.py --diff -
```

### As a git pre-push hook

```bash
cp hooks/pre-push .git/hooks/pre-push
chmod +x .git/hooks/pre-push
```

Every `git push` now runs the gate and stops on FAIL. The hook finds Python 3.10+ on its own (it tries `python3`, `python`, then `py`). It works in Git for Windows too.

Two things to know:

- If you set `core.hooksPath` in your global git config, git ignores `.git/hooks`. Then point this repo at the `hooks/` folder instead: `git config core.hooksPath hooks` (this repo only).
- `git push --no-verify` skips every pre-push hook, and an agent can type that too. The hook is a fast early warning. CI is the real gate.

### As a GitHub Actions step

Copy [examples/github-action.yml](examples/github-action.yml) to `.github/workflows/verify-gate.yml`:

```yaml
on:
  pull_request:

jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0          # full history, so the base branch is there to diff against
      - uses: actions/setup-python@v7
        with:
          python-version: "3.13"
      - name: Run verify-gate
        env:
          BASE: origin/${{ github.base_ref }}
        run: python verify_gate.py --base "$BASE"
```

FAIL fails the job. Inside Actions, findings also show up as annotations on the pull request and as a job summary. NEEDS HUMAN passes the job by default. To make the human read actually required, list the same paths in a [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners) file and turn on "Require review from Code Owners" for your main branch. Or add `--strict`, which exits 3 on NEEDS HUMAN.

## The verdict

| Verdict | When | Exit code |
|---|---|---|
| **FAIL** | a check failed, a fake-work rule with severity `fail` matched, or the diff is over the size limit | 1 |
| **NEEDS HUMAN** | the diff touches a must-read path or line, or a `human` rule matched | 0 (3 with `--strict`) |
| **PASS** | none of the above | 0 |

A setup problem (bad config, base branch not found, unreadable diff) exits 2.

## The fake-work rules

These run on the **added** lines of the diff (and on removed lines, for deleted tests).

| Rule | Default | Catches |
|---|---|---|
| `skipped-test` | fail | `@unittest.skip`, `@pytest.mark.skip/skipif/xfail`, `pytest.skip()`, `it.skip`, `describe.only`, `xit`, `@Disabled`, `#[ignore]`, `t.Skip()` |
| `always-true-assert` | fail | `assert True`, `assertTrue(True)`, `expect(true).toBe(true)`, `assert.ok(true)`, `assert!(true)` |
| `hardcoded-expectation` | fail | a test that compares a value with itself: `assert x == x`, `assertEqual(4, 4)`, `expect(x).toBe(x)` |
| `todo-implement` | fail | `TODO: implement`, `FIXME implement`, `todo!()`, `unimplemented!()`, `throw new Error("not implemented")` |
| `pass-only-function` | fail | a new Python function whose whole body is `pass` or `...` (abstract methods, overloads and Protocols are skipped) |
| `test-aware-code` | fail | source code that checks for a test run: `PYTEST_CURRENT_TEST`, `"pytest" in sys.modules`, `JEST_WORKER_ID`, `NODE_ENV === "test"` |
| `deleted-test` | fail | a test file deleted, or fewer tests after the change than before. A test removed while another is added (a rename?) is only a `human` read |
| `edited-expectation` | human | an assertion whose only change is the expected value (`== 21.6` became `== 21.0`) |
| `removed-assertion` | human | more assertions removed than added in a test file |
| `not-implemented` | human | `raise NotImplementedError` in source code |
| `deleted-file` | human | a non-test file deleted |

Change a rule's severity, or turn it off, in `verify.json`:

```json
"rules": {"not-implemented": "off", "edited-expectation": "fail"}
```

**Silencing one line.** Add the comment `verify-gate: allow` to a flagged line (for example a real `@pytest.mark.skipif(sys.platform == "win32")`). That turns FAIL into NEEDS HUMAN, never into PASS. An agent can't quietly switch the gate off; the most it can do is ask a human.

## verify.json

Every key is optional. Keys starting with `_` are comments. Unknown keys are an error, so a typo can't silently switch something off.

| Key | Default | What it is |
|---|---|---|
| `base` | `null` | base ref to diff against. `null` tries `origin/main`, `main`, `origin/master`, `master` |
| `checks` | `[]` | commands to run: `{"name": "tests", "run": "npm test", "timeout": 900}`. `run` can be a string (runs in a shell) or a list of arguments. `{python}` becomes the Python running the gate |
| `max_added_lines` | `400` | most added lines allowed. `0` or `null` turns it off |
| `size_ignore` | lockfiles | globs that don't count towards the size limit |
| `test_paths` | common test layouts | globs for test files (`**/tests/**`, `**/test_*.py`, `**/*.test.*`, ...) |
| `human_must_read` | auth, payments, billing, migrations, `*.sql`, the gate's own files, CI workflows | globs for files a human must read |
| `human_must_read_lines` | `DROP TABLE/COLUMN`, `DELETE FROM`, `TRUNCATE TABLE`, `rm -rf`, `shutil.rmtree(` | regexes for added lines a human must read |
| `scan_ignore` | `*.md`, `*.rst`, `*.txt`, `*.diff`, `*.patch`, `verify.json` | globs the line scans (fake work and must-read lines) skip, because docs often show `@skip` or `DROP TABLE` in examples. Size and must-read paths still apply |
| `fake_patterns` | `[]` | your own rules: `{"id": "placeholder-data", "pattern": "lorem ipsum", "files": "source", "severity": "human"}`. `files` is `any`, `test` or `source` |
| `rules` | `{}` | severity per rule: `fail`, `human` or `off` |

Globs: `**` matches any number of folders (including none), `*` stays inside one folder, matching ignores case.

Why 400 lines? SmartBear's study of a Cisco programming team suggests reviewing no more than 200 to 400 lines at a time, and found that beyond 400 the ability to find defects drops ([SmartBear's summary](https://smartbear.com/learn/code-review/best-practices-for-peer-code-review/)). Pick your own number.

## What it does and doesn't do

It **does**: read diffs from git or a file, run your commands, match patterns, count lines, and give you a short list of things to read.

It **doesn't**:

- **prove the code is right.** It catches common ways of faking "done". A determined cheat that looks like normal code gets through. Your tests, written before the code, carry most of the weight.
- **understand your code.** The rules are regexes and simple line logic, not a parser. Expect the odd false alarm; that's what `verify-gate: allow` and `rules` are for.
- **replace review of risky code.** It tells you *which* files to read. You still read them.
- **stop someone with admin rights.** Hooks can be skipped with `--no-verify` and CI rules can be changed by repo admins. Protect `verify.json` and your workflow files with CODEOWNERS.

## Run the tests

```bash
python -m unittest discover -s tests
```

54 tests. Most build diffs in memory with `difflib`, so they need no git. One test class creates a throwaway git repo (and is skipped if git isn't installed).

## Credits

The idea of moving trust from reading to checking comes from [@0xwhrrari's "Verification Engineering"](https://x.com/0xwhrrari/status/2128474848414364118). The "refuse to fake" idea comes from [@0xarcos's "Queue Engineering"](https://x.com/0xarcos/status/2129643026964246672). Many of the fake-work rules follow the cheating strategies documented in [ImpossibleBench](https://arxiv.org/abs/2510.20270) (Zhong, Raghunathan and Carlini, 2025).

Made by Souradip Pal ([@Souradip3000](https://x.com/Souradip3000)). MIT licence.
