"""Command line and safe report rendering."""

import sys

# Keep the checkout out of lazy imports (especially the SDK) for -m usage.
if __name__ == "__main__" and not sys.flags.isolated and not getattr(sys.flags, "safe_path", False):
    sys.path.pop(0)

import argparse
import json
import math
import os
import shlex
import signal
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path

from .check import check
from .project import Project
from .sandbox import Sandbox, remaining


def parse():
    parser = argparse.ArgumentParser(prog="unnoticed")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("propose", "check", "run"):
        p = sub.add_parser(name)
        p.add_argument("--base", help="base ref (default: merge base or head's parent)")
        p.add_argument("--head", help="committed revision to check (default: HEAD)")
        p.add_argument("--time-limit", type=float, default=600, metavar="SECONDS")
        if name == "propose":
            p.add_argument("--out", type=Path)
            p.add_argument("--print-request", action="store_true")
        if name == "check":
            p.add_argument("--proposals", type=Path, required=True)
        if name != "check":
            p.add_argument("--model", default="claude-opus-5-6")
        if name != "propose":
            p.add_argument(
                "--python",
                default=os.path.join(os.environ["VIRTUAL_ENV"], "bin/python")
                if os.environ.get("VIRTUAL_ENV")
                else sys.executable,
            )
            p.add_argument(
                "--allow-loopback", action="store_true",
                help="on macOS, let tests start local servers and reach services listening on this machine",
            )
            p.add_argument("--all", action="store_true", help="include minor proposals")
            p.add_argument(
                "--no-sandbox", action="store_true", help="disable OS isolation only inside a disposable container"
            )
            p.add_argument(
                "--pytest-args", default="", metavar="ARGS", help='extra pytest options, for example "-n 4" with pytest-xdist'
            )
            p.add_argument("--json", type=Path)
            p.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    if args.command == "propose" and not (args.print_request or args.out):
        parser.error("--out required unless printing the request")
    if not math.isfinite(args.time_limit) or args.time_limit <= 0:
        parser.error("time limit must be positive and finite")
    return args


def literal(value):
    clean = "".join(
        c if not unicodedata.category(c).startswith("C") and c.isprintable() else " " for c in str(value)
    )
    return "`" + clean.replace("`", "′").replace("@", "＠").replace("<", "‹").replace(">", "›") + "`"


def render(report):
    lines = ["# unnoticed", "", f"Committed head {literal(report['head'])}"]
    if report["dirty"]:
        lines.append("Working tree is dirty. Uncommitted changes were ignored.")
    if not report["sandbox"]:
        lines.append("**Sandbox disabled (--no-sandbox).**")
    if report.get("allow_loopback"):
        lines.append("**Loopback allowed. Tests can reach services listening on this machine.**")
    if report["status"] == "partial":
        lines.append("**Partial check. Time limit reached.**" if report.get("timed_out") else "**Partial check.**")
    if report.get("error"):
        lines.append("**CHECK FAILED** " + literal(report["error"]))
    for name in report.get("submodules", []):
        lines.append("Omitted submodule " + literal(name))
    for name in report.get("generated_files", []):
        lines.append("Generated version file from installation or checkout " + literal(name))
    if report["context_omissions"]:
        lines.append(
            f"The AI saw the diff and part of the project; {len(report['context_omissions'])} parts were shortened "
            "or left out for size (listed in the JSON report)."
        )
    if "baseline" in report:
        b = report["baseline"]
        lines.append(
            f"Unbroken suite · {b['passed']} stable passes, {b['skipped']} skipped, "
            f"{b['failed']} failed, {b['unstable']} unstable. Only stable passes compared."
        )
    if not report["checks"] and report["status"] == "checked":
        lines.append("**The AI proposed no serious break, so no tests were run.** This does not show that the tests are strong.")
        if report["minor_hidden"]:
            lines.append(f"{report['minor_hidden']} minor proposals were left out. Use --all to check them.")
    for row in report["checks"]:
        location = literal(f"{row['path']}:{row['line']}")
        if row["outcome"] == "not_exercised":
            lines.append(
                f"- {location} — no test loads this file or notices an import failure. "
                "Check whether tests import another installed copy."
            )
        elif row["outcome"] == "noticed":
            lines.append(f"- {location} — noticed by {literal(row['by'][0])}")
        elif row["outcome"] == "invalid":
            lines.append(f"- {literal(row['path'])} — unusable proposal, {literal(row['reason'])}")
        elif row["outcome"] == "undecided":
            lines.append(f"- {location} — could not be decided, {literal(row['reason'])}")
        elif row["outcome"] == "pending":
            lines.append(f"- {location} — incomplete")
    for row in report["findings"]:
        scope = f"{row.get('unavailable', 0)} could not run reliably, {row.get('skipped', 0)} skipped"
        if row.get("unloaded"):
            scope += f", {row['unloaded']} test files could not be loaded"
        lines.extend(
            [
                "",
                f"## {row['severity'].title()} · " + literal(f"{row['path']}:{row['line']}"),
                f"No change detected by {row['passed']} stable tests ({scope}).",
                "",
                "Break " + literal(row["break"]),
                "",
                "Harm " + literal(row["harm"]),
                "",
                "Why missed " + literal(row["why_missed"]),
            ]
        )
        if row.get("unavailable_related"):
            files = ", ".join(map(literal, row["unavailable_related"]))
            lines.append(f"Tests could not run reliably in related files {files}.")
    return "\n".join(lines) + "\n"


def validate(data):
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ValueError("expected a findings array")
    for item in data["findings"]:
        if (
            not isinstance(item, dict)
            or item.get("severity") not in ("minor", "serious")
            or not all(
                isinstance(item.get(k), str) and (k in ("old", "new") or item[k].strip())
                for k in ("path", "old", "new", "break", "harm", "why_missed")
            )
        ):
            raise ValueError("invalid proposal fields or severity")
    return data


def write_output(path, text):
    # Do not follow an output symlink supplied by the checkout.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def run_child(args, data, deadline):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "proposals.json"
        path.write_text(json.dumps(data))
        code = "import sys; sys.path.insert(0, sys.argv.pop(1)); from unnoticed.__main__ import main; sys.exit(main())"
        cmd = [
            sys.executable,
            "-I",
            "-c",
            code,
            str(Path(__file__).resolve().parents[1]),
            "check",
            "--python",
            args.python,
            "--proposals",
            str(path),
            "--base",
            data["base"],
            "--head",
            data["head"],
        ]
        for opt in ("json", "markdown"):
            if getattr(args, opt):
                cmd.extend(["--" + opt, str(getattr(args, opt))])
        cmd.append("--pytest-args=" + args.pytest_args)
        for opt in ("all", "no_sandbox", "allow_loopback"):
            if getattr(args, opt):
                cmd.append("--" + opt.replace("_", "-"))
        env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ}
        with subprocess.Popen([*cmd, "--time-limit", str(remaining(deadline))], env=env) as child:
            try:
                return child.wait()
            finally:
                if child.poll() is None:
                    child.terminate()


def execute(args):
    deadline = time.monotonic() + args.time_limit
    signal.setitimer(signal.ITIMER_REAL, args.time_limit)
    project = Project(args.base, args.head, deadline)
    if project.dirty:
        print("Dirty working tree. Using committed head only.", file=sys.stderr)
    if args.command != "check":
        from .propose import request, send

        payload, omitted = request(project, args.model)
        if getattr(args, "print_request", False):
            print(json.dumps(payload, indent=2))
            return 0
        data = validate(send(payload, remaining(deadline)))
        data.update(head=project.head, base=project.base, context_omissions=omitted)
        if args.command == "run":
            signal.setitimer(signal.ITIMER_REAL, 0)
            return run_child(args, data, deadline)
        write_output(args.out, json.dumps(data, indent=2) + "\n")
        return 0
    data = validate(json.loads(args.proposals.read_bytes()))
    signal.setitimer(signal.ITIMER_REAL, 0)
    if data.get("head", project.head) != project.head or data.get("base", project.base) != project.base:
        raise ValueError("proposals refer to a different commit or base")
    items = [x for x in data["findings"] if x["severity"] == "serious"]
    if args.all:
        items.extend(x for x in data["findings"] if x["severity"] == "minor")
    report = dict(
        status="checked",
        base=project.base,
        head=project.head,
        dirty=project.dirty,
        sandbox=not args.no_sandbox,
        context_omissions=data.get("context_omissions", []),
        submodules=project.submodules,
        minor_hidden=len(data["findings"]) - len(items),
        checks=[],
        findings=[],
    )
    try:
        sandbox = Sandbox(
            args.python, project.root, args.no_sandbox, deadline, shlex.split(args.pytest_args), args.allow_loopback
        )
        report["allow_loopback"] = sandbox.loopback
        check(project, sandbox, items, report)
    except Exception as exc:
        report.update(status="failed", error=str(exc) or type(exc).__name__, findings=[])
    output = render(report)
    print(output, end="")
    if args.json:
        write_output(args.json, json.dumps(report, indent=2) + "\n")
    if args.markdown:
        write_output(args.markdown, output)
    # A time limit is normal. It is a failure only when nothing could be decided.
    decided = any(row["outcome"] not in ("pending", "undecided") for row in report["checks"])
    return 0 if report["status"] == "checked" or (report["status"] == "partial" and decided) else 2


def main():
    def stop(*_):
        raise KeyboardInterrupt

    def expired(*_):
        raise TimeoutError("time limit reached")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGALRM, expired)
    try:
        return execute(parse())
    except (TimeoutError, subprocess.TimeoutExpired):
        print("unnoticed incomplete: time limit reached", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("unnoticed interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print("unnoticed failed", literal(str(exc) or type(exc).__name__), file=sys.stderr)
        return 2
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    sys.exit(main())
