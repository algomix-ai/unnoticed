"""Compare pytest node IDs across independent fresh copies."""

import json
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .project import test_file
from .sandbox import remaining

# Record controller log reports (also forwarded by xdist). Keep the result
# channel separate from stdout, capture and any repository-controlled path.
_DRIVER = r"""
import os, sys
# A startup byte distinguishes an interpreter exit from a sandbox launch failure.
fd = int(sys.argv.pop(1))
os.set_inheritable(fd, False)
os.write(fd, b"+")
if sys.path and sys.path[0] == "":
    sys.path.pop(0)
import json, sysconfig
# Keep the stdlib and extension modules ahead of src, but beat installed
# packages and editable .pth entries. Local xdist workers inherit this list.
stdlib = {sysconfig.get_path("stdlib"), sysconfig.get_config_var("DESTSHARED")}
stdlib = {os.path.realpath(path) for path in stdlib if path}
index = max(i for i, path in enumerate(sys.path) if os.path.realpath(path) in stdlib) + 1
project = [os.path.abspath("src"), os.getcwd()]
sys.path[index:index] = project
os.environ["PYTHONPATH"] = os.pathsep.join(sys.path[:index] + project)
import pytest

class Recorder:
    def __init__(self):
        self.calls = set()
        self.passed = []
        self.failed = set()
        self.skipped = set()
        self.errors = []
        self.cause = ""

    def failure(self, report):
        if not self.cause:
            crash = getattr(report.longrepr, "reprcrash", None)
            self.cause = (crash.message if crash else str(report.longrepr)[-500:])[:500]

    def pytest_collectreport(self, report):
        if report.failed:
            self.failure(report)
            self.errors.append(report.nodeid)
        if report.skipped:
            self.skipped.add(report.nodeid)

    def pytest_runtest_logreport(self, report):
        name = report.nodeid
        if report.failed or report.outcome == "rerun":
            self.failure(report)
            self.failed.add(name)
        if report.skipped:
            self.skipped.add(name)
        if report.when == 'call' and report.passed:
            self.calls.add(name)
        if report.when == 'teardown':
            if report.passed and name in self.calls:
                self.passed.append(name)
            self.calls.discard(name)

r = Recorder()
code = pytest.main(sys.argv[1:], plugins=[r])
with os.fdopen(fd, 'w') as f:
    json.dump([code, r.passed, list(r.failed), list(r.skipped), r.errors, r.cause], f)
"""


class TrialError(RuntimeError):
    """No reliable comparison for this suite or proposal."""


class InterpreterExit(TrialError):
    pass


@dataclass
class Result:
    passed: Counter
    failed: set
    skipped: set
    errors: set
    cause: str

    @property
    def nodes(self):
        return self.passed.keys() | self.failed | self.skipped | self.errors


def trial(sandbox, tree, suite=(), edit=None):
    remaining(sandbox.deadline)
    with tempfile.TemporaryDirectory(dir=tree.parent) as tmp, tempfile.TemporaryFile() as result:
        box = Path(tmp)
        repo = box / "repo"

        def copy(src, dst):
            remaining(sandbox.deadline)
            return shutil.copy2(src, dst)

        shutil.copytree(tree, repo, symlinks=True, copy_function=copy)
        control = edit and edit[1] is None
        marker = box / "control"
        if edit:
            source = edit[1]
            if control:
                source = f'open({str(marker)!r}, "a").close()\nraise RuntimeError("unnoticed import control")\n'
            (repo / edit[0]).write_text(source, encoding="utf-8")
        args = [
            "-c",
            _DRIVER,
            str(result.fileno()),
            "-q",
            "--tb=short",
            "--continue-on-collection-errors",
            "--maxfail=0",
        ]
        args.extend(sandbox.pytest_args)
        code, log = sandbox.launch(box, [*args, "--", *suite], fd=result.fileno())
        result.seek(0)
        data = result.read(64 << 20)
        if not data.startswith(b"+"):
            raise RuntimeError(f"pytest could not start (exit {code}): {log[-1200:]!a}")
        loaded = control and marker.exists()
        if code or len(data) == 1:
            if loaded and b"unnoticed import control" in log:
                return Result(Counter(), set(), set(), set(), "")
            raise InterpreterExit(f"pytest exited without results (exit {code}): {log[-600:]!a}")
        try:
            status, passed, failed, skipped, errors, cause = json.loads(data[1:])
        except ValueError as exc:
            raise TrialError("invalid or incomplete pytest results") from exc
        if status not in (0, 1, 5):
            # Early imports (pytest11, conftest) can interrupt pytest itself.
            if loaded and status in (3, 4):
                return Result(Counter(), set(), set(), set(), "")
            raise TrialError(f"pytest interrupted (exit {status}): {log[-1200:]!a}")
        if control and not loaded:
            return None

        def names(nodes):
            # Keep the random box for isolation. Only normalise recorded IDs.
            return (node.replace(str(box), str(tree.parent)) for node in nodes)

        passes = Counter(names(passed))
        failures = set(names(failed))
        # A parent can pass after a failed subtest or a successful rerun.
        for node in failures:
            passes.pop(node, None)
        return Result(passes, failures, set(names(skipped)), set(names(errors)), cause)


def baseline(run):
    first, second = run(), run()
    stable = first.passed & second.passed
    skipped = first.skipped | second.skipped
    failed = first.failed | second.failed | first.errors | second.errors
    unstable = (first.passed.keys() | second.passed.keys()) - stable.keys()
    excluded = skipped | failed | unstable
    stable = Counter({n: v for n, v in stable.items() if n not in excluded})
    stats = dict(
        passed=stable.total(), skipped=len(skipped), failed=len(failed), unstable=len(unstable - skipped - failed)
    )
    if not stable or len(excluded) > stable.total():
        cause = first.cause or second.cause
        detail = " ".join("".join(c if c.isprintable() else " " for c in cause).split())
        raise TrialError(f"Too few tests ran reliably in the unbroken copy: {stats} {detail}".rstrip())
    return stable, stats, first.nodes | second.nodes


def notices(run, stable, edit, row=None, collected=()):
    local = {n for n in collected if n.split("::")[0] == edit[0]}

    def attempt():
        try:
            result = run(edit)
        except InterpreterExit as exc:
            return exc
        if result is None:
            return Counter()
        missing = stable - result.passed
        # Source files can also contribute tests. A disappearing doctest
        # is ambiguous, whereas a reported failure is legitimate evidence.
        if local and not local <= result.nodes:
            raise TrialError("edit removed a test collected from the edited file")
        return missing

    first = attempt()
    if not first:
        return []
    if row is not None:
        # A pending confirmation cannot support even a partial finding.
        row.pop("partial", None)
    retry = attempt()
    if isinstance(first, InterpreterExit) or isinstance(retry, InterpreterExit):
        if isinstance(first, InterpreterExit) and isinstance(retry, InterpreterExit) and row is not None:
            return ["pytest exited without results twice"]
        raise TrialError("could not confirm pytest exit")
    return sorted(first & retry)


def evaluate(project, sandbox, tmp, items, report):
    tree = tmp / "tree"
    tree.mkdir()
    report["generated_files"] = project.snapshot(tree, sandbox.packages)
    totals = {n for n in project.files if test_file(n)}
    cache = {}
    controls = {}
    pending = []
    for i, item in enumerate(items):
        row = dict(index=i, path=item["path"], line=0, outcome="pending")
        report["checks"].append(row)
        try:
            row["line"], replacement = project.edit(item)
        except (ValueError, SyntaxError, RecursionError) as exc:
            # One unusable proposal must not hide the others.
            row.update(outcome="invalid", reason=str(exc))
            continue
        related = tuple(project.related(item["path"]))
        pending.append((item, row, replacement, related if set(related) < totals else ()))

    # A completed related run can support a narrower claim if the deadline
    # interrupts the full suite. Never infer success from interrupted pytest.
    for full in (False, True):
        for item, row, replacement, related in pending:
            if row["outcome"] == "noticed" or (not full and not related):
                continue
            name = item["path"]
            suite = () if full else related

            def run(edit=None, suite=suite):
                return trial(sandbox, tree, suite, edit)

            if suite not in cache:
                try:
                    cache[suite] = baseline(run)
                except TrialError:
                    if full:
                        raise
                    # The rest of the suite can still decide.
                    cache[suite] = None
            if cache[suite] is None:
                continue
            stable, stats, collected = cache[suite]
            files = sorted({node.split("::")[0] for node in stable})
            if full:
                report["baseline"] = stats
            row.update(outcome="pending", scope="full" if full else "related", files=files, **stats)
            try:
                caught = notices(run, stable, (name, replacement), row, collected)
                if caught:
                    row.pop("partial", None)
                    row.update(outcome="noticed", by=caught[:3])
                    continue
                # Use a minimal module to avoid future-import and encoding issues.
                if (name, suite) not in controls:
                    controls[name, suite] = bool(notices(run, stable, (name, None)))
            except TrialError as exc:
                row.pop("partial", None)
                if full:
                    row.update(outcome="undecided", reason=str(exc))
                continue
            if full:
                row.pop("partial", None)
            if controls[name, suite]:
                row.update(outcome="survived")
                if not full:
                    row["partial"] = row.copy()
            else:
                row.update(outcome="not_exercised" if full else "pending")


def check(project, sandbox, items, report):
    tmpdir = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    with tempfile.TemporaryDirectory(prefix="unnoticed-", dir=tmpdir) as d:
        tmp = Path(d).resolve()
        if tmp.is_relative_to(project.root):
            raise RuntimeError("temporary directory inside checkout")
        try:
            sandbox.probe(tmp, project.root / ".git" / "HEAD")
            evaluate(project, sandbox, tmp, items, report)
        except TimeoutError:
            report.update(status="partial", timed_out=True)
        for row in report["checks"]:
            if row["outcome"] == "undecided":
                report["status"] = "partial"
            previous = row.pop("partial", None)
            if previous and row["outcome"] == "pending":
                row.update(previous)
            if row["outcome"] == "survived" and len(report["findings"]) < 2:
                item = items[row["index"]]
                report["findings"].append(
                    {**row, **{key: item[key] for key in ("break", "harm", "why_missed", "severity")}}
                )
