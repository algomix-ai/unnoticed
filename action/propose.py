"""Keep SDK output private. Send only fixed diagnostics to the report step."""

import os
import subprocess
import sys
from pathlib import Path


def cause(stderr):
    for name in (
        "AuthenticationError",
        "PermissionDeniedError",
        "RateLimitError",
        "BadRequestError",
        "NotFoundError",
        "UnprocessableEntityError",
        "InternalServerError",
        "APIConnectionError",
        "APITimeoutError",
        "APIStatusError",
        "APIError",
        "AnthropicError",
    ):
        if f"Anthropic request failed ({name})".encode() in stderr:
            return f"Anthropic request failed ({name})."
    if b"Anthropic request failed" in stderr:
        return "Anthropic request failed. Check the API key and model."
    if b"time limit" in stderr:
        return "Proposal time limit expired or invalid."
    if b"unusable model response" in stderr or b"JSON" in stderr:
        return "The model did not return usable proposals."
    if b"git" in stderr:
        return "Cannot read Git history. Check the base ref and use fetch-depth: 0."
    return "Could not generate proposals. Check the model and Python environment."


def main():
    env = os.environ
    if not env["ANTHROPIC_API_KEY"].strip():
        with open(env["GITHUB_OUTPUT"], "a") as outputs:
            print("cause=The anthropic-api-key input is empty. Add the repository secret.", file=outputs)
        return 1
    work = Path(env["WORK"])
    result = subprocess.run(
        [
            work / "venv/bin/python",
            "-I",
            "-m",
            "unnoticed",
            "propose",
            "--model=" + env["MODEL"],
            "--base",
            env["BASE"],
            "--head",
            env["HEAD"],
            "--time-limit=" + env["LIMIT"],
            "--out",
            work / "proposals.json",
        ],
        env={
            "HOME": str(work),
            "PATH": os.defpath,
            "LANG": "en_US.UTF-8",
            "ANTHROPIC_API_KEY": env["ANTHROPIC_API_KEY"],
        },
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode:
        # Never forward stderr, even for an unexpected exception from the SDK.
        with open(env["GITHUB_OUTPUT"], "a") as outputs:
            print("cause=" + cause(result.stderr), file=outputs)
        return 1


if __name__ == "__main__":
    sys.exit(main())
