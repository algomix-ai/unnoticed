"""Compare pytest node IDs across independent fresh copies."""

import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .loopback import ADAPTER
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
""" + ADAPTER + r"""
import json, sysconfig
# Keep the stdlib and extension modules ahead of src, but beat installed
# packages and editable .pth entries. Local xdist workers inherit this list.
stdlib = {sysconfig.get_path("stdlib"), sysconfig.get_config_var("DESTSHARED")}
stdlib = {os.path.realpath(path) for path in stdlib if path}
index = max(i for i, path in enumerate(sys.path) if os.path.realpath(path) in stdlib) + 1
project = [os.path.abspath("src"), os.getcwd()]
sys.path[index:index] = project
os.environ["PYTHONPATH"] = os.pathsep.join(sys.path[:index] + project)
def event(kind, name=""):
    os.write(fd, json.dumps([kind, name]).encode() + b"\n")

def audit(kind, args):
    if kind in ("socket.bind", "socket.connect"):
        address = args[1]
        if isinstance(address, tuple) and address[0] in ("localhost", "127.0.0.1", "::1"):
            event("local", kind)

if sys.argv.pop(1) == "watch-local":
    sys.addaudithook(audit)

import pytest

class Recorder:
    def pytest_runtest_logstart(self, nodeid):
        event("start", nodeid)

    def pytest_runtest_logfinish(self, nodeid):
        event("finish", nodeid)

    def pytest_sessionstart(self):
        event("phase", "collection")

    def pytest_sessionfinish(self):
        event("phase", "shutdown")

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
            chain = getattr(report.longrepr, "chain", None)
            if chain:
                crash = chain[0][1] or crash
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
    f.write("\n=")
    json.dump([code, r.passed, list(r.failed), list(r.skipped), r.errors, r.cause], f)
"""


class TrialError(RuntimeError):
    """No reliable comparison for this suite or proposal."""


class InterpreterExit(TrialError):
    pass


class Stall(TrialError):
    def __init__(self, active, phase, reason):
        self.active = active
        self.phase = phase
        super().__init__(reason)


HINT = "The macOS sandbox blocks local servers. Try --allow-loopback only if tests may reach services on this machine."


class Progress:
    """Read events without moving the child's file offset or trusting its stdout."""

    def __init__(self, fd, box, timing, deadline):
        self.fd, self.box, self.deadline = fd, box, deadline
        self.offset = 1  # startup byte
        self.buffer = b""
        self.active = {}
        self.durations = Counter()
        self.local_attempt = False
        self.phase = "startup"
        self.local = False
        self.start = self.last = time.monotonic()
        self.duration = 0
        self.longest = 0
        self.timing = timing

    def read(self, now):
        data = os.pread(self.fd, 1 << 20, self.offset)
        self.offset += len(data)
        lines = (self.buffer + data).split(b"\n")
        self.buffer = lines.pop()
        for line in lines:
            if not line:
                continue
            kind, name = json.loads(line)
            if kind == "local":
                self.local = self.local_attempt = True
                continue
            self.longest = max(self.longest, now - self.last)
            self.last = now
            name = name.replace(str(self.box), str(self.box.parent))
            if kind == "start":
                self.local_attempt = False
                self.active[name] = now
                self.phase = "between tests"
            elif kind == "finish":
                elapsed = now - self.active.pop(name, now)
                self.durations[name] = max(self.durations[name], elapsed + 0.1)
                self.local_attempt = False
            elif kind == "phase":
                self.phase = name

    def __call__(self):
        now = time.monotonic()
        self.read(now)
        idle = now - self.last
        if self.timing:
            # A slow fixture elsewhere should not delay every confirmation.
            pause = max(
                (self.timing.durations.get(n, self.timing.pause) for n in self.active),
                default=self.timing.pause,
            )
            limit = 5 + 4 * pause
        else:
            limit = 8 if self.local_attempt else 30
        if idle >= limit or now >= self.deadline:
            where = ", ".join(sorted(self.active)[:3]) or self.phase
            message = f"No pytest progress for {idle:.1f}s during {where}."
            if self.local_attempt:
                message += " " + HINT
            else:
                message += " A test or fixture may be blocked or slow."
            if now >= self.deadline:
                raise TimeoutError(message)
            raise Stall(set(self.active), self.phase, message)
        if self.timing and now - self.start > 5 * self.timing.duration + 15:
            raise TrialError("pytest exceeded the measured run time while still making progress")


@dataclass
class Result:
    passed: Counter
    failed: set
    skipped: set
    errors: set
    cause: str
    progress: Progress | None = None

    @property
    def nodes(self):
        return self.passed.keys() | self.failed | self.skipped | self.errors


def trial(sandbox, tree, suite=(), edit=None, timing=None):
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
            "watch-local" if sys.platform == "darwin" and not sandbox.disabled and not sandbox.loopback else "",
            "-q",
            "--tb=short",
            "--continue-on-collection-errors",
            "--maxfail=0",
        ]
        args.extend(sandbox.pytest_args)
        progress = Progress(result.fileno(), box, timing, sandbox.deadline)
        code, log = sandbox.launch(box, [*args, "--", *suite], fd=result.fileno(), watch=progress)
        end = time.monotonic()
        progress.read(end)
        progress.duration = end - progress.start
        progress.longest = max(progress.longest, end - progress.last)
        result.seek(0)
        data = result.read(64 << 20)
        if not data.startswith(b"+"):
            raise RuntimeError(f"pytest could not start (exit {code}): {log[-1200:]!a}")
        loaded = control and marker.exists()
        _, complete, payload = data.rpartition(b"\n=")
        if code or not complete:
            if loaded and b"unnoticed import control" in log:
                return Result(Counter(), set(), set(), set(), "")
            raise InterpreterExit(f"pytest exited without results (exit {code}): {log[-600:]!a}")
        try:
            status, passed, failed, skipped, errors, cause = json.loads(payload)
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
        return Result(passes, failures, set(names(skipped)), set(names(errors)), cause, progress)


@dataclass
class Baseline:
    stable: Counter
    collected: set
    unavailable: set
    unloaded: set
    stats: dict
    durations: Counter
    duration: float
    pause: float
    reason: str


def baseline(run):
    first, second = run(), run()
    failed = first.failed | second.failed | first.errors | second.errors
    skipped = (first.skipped & second.skipped) - failed
    excluded = failed | first.skipped | second.skipped
    stable = Counter({
        node: count
        for node, count in first.passed.items()
        if second.passed[node] == count and node not in excluded
    })
    collected = first.nodes | second.nodes
    unavailable = collected - stable.keys() - skipped
    # A file that cannot be loaded hides an unknown number of tests.
    files = {node.split("::")[0] for node in collected}
    unloaded = {node.split("::")[0] for node in first.errors | second.errors}
    stats = {
        "passed": stable.total(),
        "skipped": len(skipped),
        "failed": len(failed),
        "unstable": len(unavailable - failed),
        "unavailable": len(unavailable),
        "unloaded": len(unloaded),
    }
    reason = ""
    total = stable.total() + len(unavailable)
    if not stable or len(unavailable) * 20 > total or len(unloaded) * 20 > len(files):
        cause = first.cause or second.cause or "Test results or collection changed between runs."
        if not total:
            cause = "No tests ran."
        reason = f"{len(unavailable)} of {total} non-skipped tests could not run reliably. {cause}"
        if unloaded:
            reason = f"{len(unloaded)} of {len(files)} test files could not be loaded. {cause}"
        if first.progress.local or second.progress.local:
            reason = reason.rstrip(".") + ". " + HINT
    a, b = first.progress, second.progress
    return Baseline(
        stable, collected, unavailable, unloaded, stats, a.durations | b.durations,
        max(a.duration, b.duration), max(a.longest, b.longest), reason,
    )


def notices(run, base, edit):
    control = edit[1] is None
    stable = base.stable
    collected = base.collected if not control else ()
    local = {n for n in collected if n.split("::")[0] == edit[0]}

    def attempt():
        try:
            result = run(edit)
        except (InterpreterExit, Stall) as exc:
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
    retry = attempt()
    if isinstance(first, Stall) or isinstance(retry, Stall):
        if isinstance(first, Stall) and isinstance(retry, Stall) and not control:
            same = first.active & retry.active & stable.keys()
            if same:
                return [f"{name} (hung twice)" for name in sorted(same)]
            if not first.active and not retry.active and first.phase == retry.phase == "collection":
                return ["pytest hung twice during collection"]
        raise TrialError("could not confirm the same hang twice")
    if isinstance(first, InterpreterExit) or isinstance(retry, InterpreterExit):
        if isinstance(first, InterpreterExit) and isinstance(retry, InterpreterExit) and not control:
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

    # Related tests can establish a notice early. Only a completed full
    # baseline can establish how many tests were unavailable for a finding.
    for full in (False, True):
        for item, row, replacement, related in pending:
            if row["outcome"] == "noticed" or (not full and not related):
                continue
            name = item["path"]
            suite = () if full else related

            def run(edit=None, suite=suite):
                return trial(sandbox, tree, suite, edit, cache.get(suite))

            if suite not in cache:
                try:
                    cache[suite] = baseline(run)
                except TrialError as exc:
                    if full or isinstance(exc, Stall):
                        raise
                    cache[suite] = None
            base = cache[suite]
            if base is None:
                continue
            if full:
                report["baseline"] = base.stats
                if base.reason:
                    raise TrialError(base.reason)
            elif base.reason:
                continue
            files = sorted({node.split("::")[0] for node in base.stable})
            related_files = project.mentions(name)
            affected = sorted({node.split("::")[0] for node in base.unavailable} & related_files)
            row.update(scope="full" if full else "related", files=files, unavailable_related=affected, **base.stats)
            try:
                caught = notices(run, base, (name, replacement))
                if caught:
                    row.update(outcome="noticed", by=caught[:3])
                elif full:
                    hidden = sorted(base.unloaded & related_files)
                    if hidden:
                        raise TrialError(f"related tests could not be loaded: {', '.join(hidden[:3])}")
                    if name not in controls:
                        controls[name] = bool(notices(run, base, (name, None)))
                    row.update(outcome="survived" if controls[name] else "not_exercised")
            except TrialError as exc:
                if full:
                    row.update(outcome="undecided", reason=str(exc))


def check(project, sandbox, items, report):
    tmpdir = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    with tempfile.TemporaryDirectory(prefix="unnoticed-", dir=tmpdir) as d:
        tmp = Path(d).resolve()
        if tmp.is_relative_to(project.root):
            raise RuntimeError("temporary directory inside checkout")
        try:
            sandbox.probe(tmp, project.root / ".git" / "HEAD")
            evaluate(project, sandbox, tmp, items, report)
        except (TimeoutError, TrialError) as exc:
            report.update(status="partial", timed_out=isinstance(exc, TimeoutError))
            for row in report["checks"]:
                if row["outcome"] == "pending":
                    row.update(outcome="undecided", reason=str(exc) or "time limit reached")
        for row in report["checks"]:
            if row["outcome"] == "undecided":
                report["status"] = "partial"
            if row["outcome"] == "survived" and len(report["findings"]) < 2:
                item = items[row["index"]]
                report["findings"].append(
                    {**row, **{key: item[key] for key in ("break", "harm", "why_missed", "severity")}}
                )
