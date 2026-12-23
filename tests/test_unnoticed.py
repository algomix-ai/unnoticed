import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import venv
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest

from unnoticed import propose
from unnoticed.__main__ import execute, parse, render
from unnoticed.project import Project

ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "commit", "--allow-empty", "-m", "base")
    (root / "src" / "widget").mkdir(parents=True)
    (root / "src/widget/__init__.py").write_text("def price(): return 12\ndef refund(): return 7\n")
    (root / "unused.py").write_text("fee = 3\n")
    (root / "alias.py").symlink_to("unused.py")
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (root / "tests").mkdir()
    (root / "tests/conftest.py").write_text("import pytest\n@pytest.fixture\ndef expected(): return 12\n")
    return root


def commit(root, code):
    (root / "tests/test_widget.py").write_text(code)
    git(root, "add", ".")
    git(root, "commit", "-m", "change")


def proposal(old="return 7", new="return 0", path="src/widget/__init__.py"):
    return dict(
        path=path,
        old=old,
        new=new,
        severity="serious",
        harm="lost refund",
        why_missed="amount unchecked",
        **{"break": "refund dead"},
    )


def command(repo, *items, opts=()):
    (repo.parent / "p.json").write_text(json.dumps({"findings": list(items)}))
    return [sys.executable, "-m", "unnoticed", "check", "--proposals", "../p.json", "--json", "../out.json", *opts]


def env():
    return dict(
        os.environ,
        PYTHONPATH=str(ROOT),
        VIRTUAL_ENV=sys.prefix,
        ANTHROPIC_API_KEY="must-not-leak",
        OUTSIDE_SECRET="must-not-leak",
    )


def invoke(repo, *items, opts=(), expected=0):
    result = subprocess.run(
        command(repo, *items, opts=opts), cwd=repo, env=env(), capture_output=True, text=True, timeout=90
    )
    assert result.returncode == expected, result.stdout + result.stderr
    return json.loads((repo.parent / "out.json").read_text())


def editable(repo):
    # Use the standard .pth editable layout, with an installed fallback
    # package too. No installer, index or build frontend needed in tests.
    env_dir = repo / ".venv"
    venv.EnvBuilder(symlinks=True).create(env_dir)
    site = next((env_dir / "lib").glob("python*/site-packages"))
    for name in (
        "pytest",
        "_pytest",
        "py",
        "iniconfig",
        "packaging",
        "pluggy",
        "pygments",
        "exceptiongroup",
        "tomli",
        "typing_extensions",
    ):
        spec = importlib.util.find_spec(name)
        if spec:
            path = Path(spec.origin)
            if path.name == "__init__.py":
                shutil.copytree(path.parent, site / name)
            else:
                shutil.copy(path, site)
    (site / "widget.pth").write_text(str(repo / "src") + "\n")
    (site / "widget.py").write_text("raise RuntimeError('installed copy')\n")
    return str(env_dir / "bin/python")


def test_pr_range_ignores_synthetic_merge(repo, monkeypatch):
    revisions = run_path(str(ROOT / "action/prepare.py"))["revisions"]

    def sha():
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    common = sha()
    git(repo, "checkout", "-b", "feature")
    commit(repo, "def test_ok(): pass")
    head = sha()
    git(repo, "checkout", "main")
    git(repo, "commit", "--allow-empty", "-m", "target advanced")
    target = sha()
    git(repo, "merge", "--no-ff", "-m", "synthetic merge", "feature")
    monkeypatch.chdir(repo)
    pr = {"head": {"sha": head}, "base": {"sha": target}}
    assert revisions(pr, "") == (common, head)
    assert revisions(pr, "HEAD^1") == (target, head)


def test_check(repo):
    (repo / "src/types.py").write_text("flag = True\n")
    commit(
        repo,
        """import widget, src.types, types
def test_price(expected): assert src.types.flag and types.ModuleType and widget.price() == expected
import pytest
@pytest.mark.parametrize("value", range(18))
def test_other(value): assert widget.price() > 0
def test_red(): assert False
def test_skip(): pytest.skip()
""",
    )
    (repo / "src/widget/__init__.py").write_text("raise Exception('dirty')\n")
    report = invoke(
        repo,
        proposal("return 12"),
        proposal(),
        proposal("fee = 3", "fee = 4", "unused.py"),
        proposal("return"),
        opts=("--python", editable(repo)),
    )
    assert report["dirty"]
    assert report["baseline"]["passed"] == 19
    assert [r["outcome"] for r in report["checks"]] == ["noticed", "survived", "not_exercised", "invalid"]
    assert report["baseline"]["failed"] == 1
    assert len(report["findings"]) == 1
    finding = render(report).split("## Serious")[1]
    assert "1 could not run reliably, 1 skipped" in finding and "full suite" not in finding
    assert "related" in finding and "tests/test_widget.py" in finding


def test_full_suite_and_retry(repo):
    (repo / "tests/test_other.py").write_text("""from importlib import import_module
def test_refund(): assert import_module('wid'+'get').refund() == 7
""")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "other")
    commit(repo, "import widget\ndef test_price(): assert widget.price() == 12\n")
    report = invoke(repo, proposal(), opts=("--base", "HEAD^"))
    assert report["checks"][0]["outcome"] == "noticed"
    assert report["checks"][0]["scope"] == "full"


def test_isolation(repo):
    secret = repo.parent / "outside"
    secret.write_text("secret")
    commit(
        repo,
        f"""import os, socket, pathlib, widget, pytest
def test_isolated():
    assert widget.price()
    assert not ({{'OUTSIDE_SECRET','ANTHROPIC_API_KEY'}} & os.environ.keys())
    for path in [{str(secret)!r}, {str(repo / ".git/config")!r}, '/proc/{os.getpid()}/environ']:
        with pytest.raises(OSError): pathlib.Path(path).read_bytes()
    with pytest.raises(OSError): pathlib.Path({str(secret)!r}).write_text('changed')
    with pytest.raises(OSError): os.kill({os.getpid()}, 0)
    with socket.socket() as sock, pytest.raises(OSError):
        sock.connect(('192.0.2.1', 42))
""",
    )
    assert invoke(repo, proposal())["findings"]
    assert secret.read_text() == "secret"


def test_timeout(repo):
    token = "detached-unnoticed-" + str(os.getpid())
    commit(
        repo,
        f"""import subprocess, sys, time
def test_sleep():
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)', {token!r}], start_new_session=True)
    time.sleep(90)
""",
    )
    before = time.monotonic()
    data = invoke(repo, proposal(), opts=("--time-limit", "2"), expected=2)
    assert time.monotonic() - before < 6
    assert token not in subprocess.check_output(["ps", "-axo", "command="], text=True)
    assert data["status"] == "partial" and not data["findings"]


def test_validation_and_prompt(repo, monkeypatch):
    commit(repo, "import widget\ndef test_widget(): assert widget.price()\n")
    monkeypatch.chdir(repo)
    project = Project(None, None, time.monotonic() + 10)
    for item in (
        proposal("fee", "tax", "alias.py"),
        proposal("widget", "other", "tests/test_widget.py"),
        proposal("return 7", "return (7)"),
        proposal("return"),
        proposal("return 7", ")))"),
    ):
        with pytest.raises((SyntaxError, ValueError)):
            project.edit(item)
    payload, omitted = propose.request(project, "claude-opus-5-6", budget=40)
    assert omitted and omitted[0] in payload["messages"][0]["content"]
    message = SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text='{"findings":[]}')]
    )

    class Client:
        def __init__(self, **opts):
            self.beta = self.messages = self

        def stream(self, **kwargs):
            assert kwargs["output_config"]["effort"] == "low"
            assert kwargs["fallbacks"] and kwargs["output_config"]["format"]["type"] == "json_schema"
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get_final_message(self):
            return message

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Client))
    assert propose.send(payload, 3) == {"findings": []}
    message.content[0].text = json.dumps({"findings": [dict(proposal(), severity="minor")]})
    monkeypatch.setattr(
        sys, "argv", ["unnoticed", "run", "--all", "--json", "../run.json", "--python", sys.executable]
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    assert execute(parse()) == 0
    assert json.loads((repo.parent / "run.json").read_bytes())["findings"][0]["severity"] == "minor"
    for reason in ("refusal", "max_tokens", "schema_enforcement_failed"):
        message.stop_reason = reason
        with pytest.raises(RuntimeError, match=reason):
            propose.send(payload, 3)


def test_render():
    item = dict(proposal(), line=1, scope="full", passed=1, harm="\x1b[1m\n`<img> ![link](url) @owner`")
    text = render(
        dict(
            head="abc",
            dirty=False,
            sandbox=False,
            context_omissions=[], minor_hidden=2,
            status="checked",
            checks=[],
            findings=[item],
        )
    )
    assert all(t not in text for t in ["\x1b", "<img>", "@owner", "\n`"])


def test_nothing_serious(repo):
    commit(repo, "import widget\ndef test_price(): assert widget.price() == 12\n")
    (repo.parent / "p.json").write_text(
        json.dumps({"findings": [dict(proposal(), severity="minor")], "context_omissions": ["a.py (3 characters)"]})
    )
    cmd = [sys.executable, "-m", "unnoticed", "check", "--proposals", "../p.json"]
    text = subprocess.run(cmd, cwd=repo, env=env(), capture_output=True, text=True, check=True).stdout
    assert "no tests were run" in text and "1 minor" in text and "1 parts" in text and "a.py" not in text


def test_flaky_baseline_and_retry(repo):
    # A deliberately unsandboxed test uses a shared counter to flicker
    # deterministically across otherwise pristine checkouts.
    count = repo.parent / "count"
    commit(
        repo,
        f"""import widget
from pathlib import Path
counter = Path({str(count)!r})
i = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(i+1))
import pytest
@pytest.mark.parametrize("value", range(18))
def test_stable(value): assert widget.price() == 12
def test_flaky_baseline(): assert i != 1
def test_flaky_mutant(): assert i != 2
""",
    )
    data = invoke(repo, proposal(), opts=("--no-sandbox",))
    assert not data["sandbox"]
    assert data["baseline"]["passed"] == 19 and data["findings"]
    assert int(count.read_text()) >= 4


def test_too_few_passes(repo):
    commit(
        repo,
        """import pytest, widget
@pytest.mark.parametrize("n", range(9))
def test_ok(n): assert widget.price()
@pytest.mark.parametrize("n", range(11))
def test_skipped(n): pytest.skip()
def test_bad(): raise ValueError("missing `<config> @owner")
""",
    )
    data = invoke(repo, proposal(), expected=2)
    row = data["checks"][0]
    assert not data["findings"] and row["outcome"] == "undecided"
    assert "1 of 10 non-skipped" in row["reason"]
    assert "ValueError: missing" in row["reason"] and "@owner" not in render(data)


def test_unbroken_hang_after_related_pass(repo):
    (repo / "tests/test_slow.py").write_text("import time\ndef test_slow(): time.sleep(60)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "unrelated")
    commit(repo, "import widget\ndef test_price(): assert widget.price() == 12\n")
    before = time.monotonic()
    data = invoke(repo, proposal(), opts=("--time-limit", "70"), expected=2)
    assert time.monotonic() - before < 50
    assert data["status"] == "partial" and not data["findings"] and not data["timed_out"]
    assert "test_slow" in render(data) and "blocked" in render(data)


def test_edit_hangs_then_next_proposal(repo):
    commit(repo, "import widget\ndef test_price(): assert widget.price() == 12\n")
    before = time.monotonic()
    data = invoke(
        repo, proposal("return 12", "import time; time.sleep(90)"), proposal(), opts=("--time-limit", "55")
    )
    assert time.monotonic() - before < 45
    assert [row["outcome"] for row in data["checks"]] == ["noticed", "survived"]
    assert "test_price (hung twice)" in render(data)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt")
def test_loopback(repo):
    commit(repo, """import pytest, socket, widget
def test_local():
    assert widget.price()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        with socket.create_connection(("localhost", server.getsockname()[1]), timeout=2) as client:
            conn, _ = server.accept()
            with conn:
                conn.sendall(b"ok")
                assert client.recv(2) == b"ok"
    with socket.socket() as sock, pytest.raises(PermissionError):
        sock.bind(("0.0.0.0", 0))
    with socket.socket() as sock, pytest.raises(PermissionError):
        sock.connect(("192.0.2.1", 42))
""")
    denied = invoke(repo, proposal(), expected=2)
    assert "--allow-loopback" in render(denied) and not denied["findings"]
    allowed = invoke(repo, proposal(), opts=("--allow-loopback",))
    assert allowed["findings"] and "services listening on this machine" in render(allowed)


def test_skipped_related_tests(repo):
    (repo / "tests/test_total.py").write_text(
        "from importlib import import_module\ndef test_total(): assert import_module('wid'+'get').price() == 12\n"
    )
    commit(repo, "import widget, pytest\ndef test_price(): pytest.skip()\n")
    (repo / "tests/test_more.py").write_text("def test_a(): pass\ndef test_b(): pass\n")
    git(repo, "add", ".")
    git(repo, "commit", "--amend", "-m", "change")
    data = invoke(repo, proposal("return 12"), proposal())
    assert [r["outcome"] for r in data["checks"]] == ["noticed", "survived"]


def test_unloaded_test_file(repo):
    many = "import widget\nimport pytest\n@pytest.mark.parametrize('i', range(60))\ndef test_a(i): assert widget.price()\n"
    (repo / "tests/test_broken.py").write_text("import widget, not_installed\ndef test_refund(): assert widget.refund() == 7\n")
    commit(repo, many)
    (repo / "src/widget/more.py").write_text("def tax(): return 1\n")
    for i in range(25):
        (repo / f"tests/test_extra{i}.py").write_text("def test_b(): import widget.more\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "more")
    data = invoke(repo, proposal(), proposal("return 1", "return 2", "src/widget/more.py"), opts=("--time-limit", "80"))
    assert [r["outcome"] for r in data["checks"]] == ["undecided", "survived"]
    assert "tests/test_broken.py" in data["checks"][0]["reason"]
    assert "1 test files could not be loaded" in render(data)


def test_print_request(repo):
    commit(repo, "import widget\ndef test_price(): assert widget.price() == 12\n")
    (repo / "anthropic.py").write_text("raise RuntimeError('project imported')\n")
    result = subprocess.run(
        [sys.executable, "-m", "unnoticed", "propose", "--print-request"],
        cwd=repo,
        env={"PYTHONPATH": str(ROOT)},
        capture_output=True,
        check=True,
    )
    prompt = json.loads(result.stdout)["messages"][0]["content"]
    assert "test_price" in prompt and "refund" in prompt


def test_failed_subtests(repo):
    # The controller sees the passing parent after the failed subreport.
    commit(
        repo,
        """import unittest, widget
class TestWidget(unittest.TestCase):
    def test_price(self):
        with self.subTest():
            self.assertEqual(widget.price(), 12)
def test_refund(subtests):
    with subtests.test():
        assert widget.refund() == 7
""",
    )
    args = ("--pytest-args=-n 2",) if importlib.util.find_spec("xdist") else ()
    report = invoke(repo, proposal("return 12"), proposal(), opts=args)
    assert [r["outcome"] for r in report["checks"]] == ["noticed", "noticed"]
    assert not report["findings"]


def test_absolute_parameters(repo):
    commit(
        repo,
        """import glob, os, pytest, widget
@pytest.mark.parametrize("file", glob.glob(os.path.join(os.path.dirname(__file__), "*.py")))
def test_price(file): assert widget.price() == 12
def test_other(): pass
""",
    )
    report = invoke(repo, proposal("return 12"))
    assert report["baseline"]["passed"] == 3
    assert report["checks"][0]["outcome"] == "noticed"


def test_doctest_product(repo):
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = src tests\n")
    source = repo / "src/widget/__init__.py"
    source.write_text('"""\n>>> price()\n12\n"""\n' + source.read_text())
    commit(repo, "def test_other(): pass\n")
    report = invoke(
        repo,
        proposal("return 12"),
        proposal(">>> price()", "price()"),
        proposal(),
        opts=("--pytest-args=--doctest-modules",),
    )
    assert [r["outcome"] for r in report["checks"]] == ["noticed", "undecided", "survived"]
    assert report["status"] == "partial" and len(report["findings"]) == 1
    assert "could not be decided" in render(report)


def test_early_import(repo):
    (repo / "conftest.py").write_text("def pytest_configure(): import widget\n")
    commit(repo, "def test_ok(): pass\n")
    assert invoke(repo, proposal())["findings"]


def test_uncollectable_related(repo):
    commit(repo, "import widget\ndef test_ok(): assert widget.price()\n")
    # An explicitly requested missing file is pytest exit 4, even with --continue-on-collection-errors.
    (repo / "test_outside.py").symlink_to("missing.py")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "uncollectable outside testpaths")
    report = invoke(repo, proposal(), opts=("--base", "HEAD^"))
    assert report["findings"][0]["scope"] == "full"


def test_interpreter_exit(repo):
    commit(repo, "import widget\ndef test_ok(): assert widget.price()\n")
    report = invoke(repo, proposal("return 12", "import os; os._exit(0)"), proposal())
    assert [r["outcome"] for r in report["checks"]] == ["noticed", "survived"]
    assert "twice" in report["checks"][0]["by"][0]


def test_submodule(repo, monkeypatch):
    commit(repo, "import widget\ndef test_ok(): assert widget.price()\n")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    git(repo, "update-index", "--add", "--cacheinfo", "160000", head, "vendor")
    git(repo, "commit", "-m", "gitlink")
    report = invoke(repo, proposal(path="vendor/widget.py"), proposal())
    assert report["checks"][0]["outcome"] == "invalid" and report["findings"]
    assert "Omitted submodule `vendor`" in render(report)
    monkeypatch.chdir(repo)
    propose.request(Project(None, None, time.monotonic() + 10), "model")


def test_generated_version(repo):
    name = "src/widget/_version.py"
    (repo / ".gitignore").write_text(name + "\n")
    # Build backends declare this file in many ways. None is needed.
    version = repo / name
    version.write_text("version = '1.0'\n")
    commit(repo, "from widget._version import version\ndef test_ok(): assert version == '1.0'\n")
    report = invoke(repo, proposal(), opts=("--python", editable(repo)))
    assert report["generated_files"] == [name] and report["findings"]
    other = repo.parent / "other"
    version.rename(other)
    version.symlink_to(other)
    report = invoke(repo, proposal(), expected=2)
    assert report["generated_files"] == [] and "ModuleNotFoundError" in render(report)


def test_action_proposal_error(tmp_path):
    work = tmp_path / "work"
    python = work / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\necho "$ANTHROPIC_API_KEY"\n'
        'echo "Anthropic request failed (AuthenticationError) $ANTHROPIC_API_KEY" >&2\nexit 1\n'
    )
    python.chmod(0o755)
    outputs, summary = tmp_path / "outputs", tmp_path / "summary"
    settings = {
        "WORK": str(work),
        "MODEL": "model",
        "BASE": "base",
        "HEAD": "head",
        "LIMIT": "30",
        "GITHUB_OUTPUT": str(outputs),
        "GITHUB_STEP_SUMMARY": str(summary),
        "ANTHROPIC_API_KEY": "private-marker",
    }
    result = subprocess.run(
        [sys.executable, "-I", "-S", ROOT / "action/propose.py"],
        env=settings, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 1 and not result.stdout and not result.stderr
    settings.update(
        CAUSE=outputs.read_text().strip().removeprefix("cause="), PROPOSE="failure", REASON="", STRICT="false"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", ROOT / "action/report.py"],
        env=settings,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "AuthenticationError" in summary.read_text()
    assert "private-marker" not in result.stdout + result.stderr + summary.read_text() + outputs.read_text()
