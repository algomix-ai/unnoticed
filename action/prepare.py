"""Bootstrap from the runner, never from the project's Python or pip configuration."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

env = os.environ


def output(name, value):
    with open(env["GITHUB_OUTPUT"], "a") as stream:
        print(f"{name}={value}", file=stream)


def git(*args):
    return subprocess.check_output(
        [
            "/usr/bin/git",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1",
        },
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def commit(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def revisions(pr, base):
    # HEAD may be a synthetic merge containing changes exclusive to the target.
    head = commit(pr["head"]["sha"])
    start = commit(base) if base else git("merge-base", commit(pr["base"]["sha"]), head)
    return start, head


def prepare():
    if env["GITHUB_EVENT_NAME"] != "pull_request":
        return "event"
    pr = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())["pull_request"]
    if (pr["head"]["repo"] or {}).get("full_name") != env["GITHUB_REPOSITORY"]:
        return "fork"
    if pr["draft"]:
        return "draft"
    try:
        if git("rev-parse", "--is-shallow-repository") == "true":
            return "history"
        base, head = revisions(pr, env["BASE"])
    except subprocess.CalledProcessError:
        return "history"
    output("head", head)
    output("base", base)

    action = Path(env["GITHUB_ACTION_PATH"])
    work = Path(tempfile.mkdtemp(dir=env["RUNNER_TEMP"], prefix="unnoticed-"))
    output("work", work)
    clean = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(work), "PIP_CONFIG_FILE": os.devnull}

    def run(*args):
        subprocess.run(
            args, cwd=work, env=clean, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    if env["RUNNER_OS"] == "Linux":
        try:
            run("/bin/bash", Path(__file__).with_name("bubblewrap.sh"))
        except subprocess.CalledProcessError:
            return "sandbox"

    # Hosted runners have a tool cache. -S also excludes .pth files from a
    # previously used interpreter when creating this fresh venv.
    cache = Path(env.get("RUNNER_TOOL_CACHE", "/opt/hostedtoolcache")) / "Python"
    python = next(cache.glob("3.12.*/*/bin/python3"), "/usr/bin/python3")
    run(python, "-I", "-S", "-m", "venv", "venv")
    run(
        work / "venv/bin/python",
        "-I",
        "-m",
        "pip",
        "--isolated",
        "install",
        "--disable-pip-version-check",
        "--no-cache-dir",
        f"{action}[propose]",
    )
    # macOS system Python 3.9 gives time.monotonic() a per-process origin.
    output("start", time.clock_gettime(time.CLOCK_MONOTONIC))
    output("ready", "true")


if __name__ == "__main__":
    try:
        reason = prepare()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
        reason = "setup"
    if reason:
        output("reason", reason)
