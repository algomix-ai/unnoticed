"""Compare pytest node IDs across independent fresh copies."""

import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from .project import test_file
from .sandbox import remaining

# Record controller log reports (also forwarded by xdist). Keep the result
# channel separate from stdout, capture and any repository-controlled path.
_DRIVER = r"""
import json, os, sys
fd = int(sys.argv.pop(1))
os.set_inheritable(fd, False)
import pytest

class Recorder:
    def __init__(self):
        self.calls = set()
        self.passed = []
        self.failed = set()
        self.skipped = set()
        self.errors = []

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(report.nodeid)
        if report.skipped:
            self.skipped.add(report.nodeid)

    def pytest_runtest_logreport(self, report):
        name = report.nodeid
        if report.failed:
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
    json.dump([code, r.passed, list(r.failed), list(r.skipped), r.errors], f)
"""


class TooFewTests(RuntimeError):
    pass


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
        if code or not data:
            raise RuntimeError(f"pytest did not return results (exit {code}): {log[-1200:]!a}")
        status, passed, failed, skipped, errors = json.loads(data)
        if control and not marker.exists():
            if status not in (0, 1, 5):
                raise RuntimeError("import control interrupted without loading the disposable copy")
            return None
        if status == 4 and edit and (control or b"conftest" in log):
            return Counter(), set(), set(), {"conftest"}
        if status not in (0, 1, 5):
            raise RuntimeError(f"pytest interrupted (exit {status}): {log[-1200:]!a}")
        return Counter(passed), set(failed), set(skipped), set(errors)


def baseline(run):
    first, second = run(), run()
    stable = first[0] & second[0]
    skipped = first[2] | second[2]
    failed = first[1] | second[1] | first[3] | second[3]
    unstable = (first[0].keys() | second[0].keys()) - stable.keys()
    excluded = skipped | failed | unstable
    stable = Counter({n: v for n, v in stable.items() if n not in excluded})
    stats = dict(
        passed=stable.total(), skipped=len(skipped), failed=len(failed), unstable=len(unstable - skipped - failed)
    )
    if not stable or len(excluded) > stable.total():
        raise TooFewTests(f"Too few tests ran reliably in the unbroken copy: {stats}")
    return stable, stats, {node.split("::")[0] for node in stable.keys() | excluded}


def notices(run, stable, edit, row=None):
    first = run(edit)
    if first is None:
        return []
    missing = stable - first[0]
    if not missing:
        return []
    if row is not None:
        # A pending confirmation cannot support even a partial finding.
        row.pop("partial", None)
    retry = run(edit)
    return sorted(missing & (stable - retry[0])) if retry is not None else []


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
                except TooFewTests:
                    if full:
                        raise
                    # The rest of the suite can still decide.
                    cache[suite] = None
            if cache[suite] is None:
                continue
            stable, stats, collected = cache[suite]
            if name in collected:
                raise ValueError("cannot edit a collected test")
            files = sorted({node.split("::")[0] for node in stable})
            if full:
                report["baseline"] = stats
            row.update(outcome="pending", scope="full" if full else "related", files=files, **stats)
            caught = notices(run, stable, (name, replacement), row)
            if caught:
                row.pop("partial", None)
                row.update(outcome="noticed", by=caught[:3])
                continue
            # Use a minimal module to avoid future-import and encoding issues.
            if (name, suite) not in controls:
                control = (name, None)
                controls[name, suite] = bool(notices(run, stable, control))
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
            report["status"] = "partial"
        for row in report["checks"]:
            previous = row.pop("partial", None)
            if previous and row["outcome"] == "pending":
                row.update(previous)
            if row["outcome"] == "survived" and len(report["findings"]) < 2:
                item = items[row["index"]]
                report["findings"].append(
                    {**row, **{key: item[key] for key in ("break", "harm", "why_missed", "severity")}}
                )
