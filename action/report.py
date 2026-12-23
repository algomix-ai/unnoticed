"""Only fixed messages and the CLI renderer may write to the job summary."""

import json
import os
import shutil
import sys
from pathlib import Path

SKIPS = {
    "fork": "Skipped fork pull request. No API key is needed.",
    "draft": "Skipped draft pull request.",
    "event": "Skipped this event. Only pull requests are checked.",
}
ERRORS = {
    "history": "Cannot resolve PR history. Use checkout with fetch-depth: 0 and verify the base ref.",
    "sandbox": "No sandbox. This needs bubblewrap 0.8 or later (Ubuntu 24.04 or newer) and permission for user namespaces.",
    "setup": "Could not prepare the isolated Python environment.",
}
env = os.environ


def result():
    reason = env["REASON"]
    if reason in SKIPS:
        return "skipped", 0, SKIPS[reason]
    if reason in ERRORS or env["PROPOSE"] == "skipped":
        return "failed", 0, ERRORS.get(reason, ERRORS["setup"])
    if env["PROPOSE"] != "success":
        return "failed", 0, "Proposal failed. " + (env.get("CAUSE") or "Check the isolated Python environment.")
    work = Path(env["WORK"])
    if env["CHECK"] != "success":
        reason = "Check failed. Verify sandbox support, pytest dependencies and time limit."
        details = work / "report.md"
        # Written by the CLI renderer, so the cause is already sanitised.
        return "failed", 0, reason, details.read_text(encoding="utf-8") if details.is_file() else ""
    report = json.loads((work / "report.json").read_bytes())
    if report["status"] not in ("checked", "partial"):
        return "failed", 0, "Unexpected check status."
    return report["status"], len(report["findings"]), (work / "report.md").read_text(encoding="utf-8")


try:
    status, count, message, *details = result()
except (OSError, ValueError, TypeError, KeyError):
    status, count, message, details = "failed", 0, "Could not read the check results.", []
finally:
    if env["WORK"]:
        shutil.rmtree(env["WORK"], ignore_errors=True)

if status == "failed":
    print("::warning::unnoticed failed. " + message)
    message = "\n\n".join(["**unnoticed failed.** " + message, *details])
elif status == "skipped":
    message = "**unnoticed** " + message
elif count:
    print(f"::notice::unnoticed found {count} serious break(s) undetected by tests.")

with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
    print(message, file=summary)
with open(env["GITHUB_OUTPUT"], "a") as outputs:
    print(f"status={status}\nfindings={count}", file=outputs)
sys.exit(status == "failed" and env["STRICT"].lower() == "true")
