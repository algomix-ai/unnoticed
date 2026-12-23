# unnoticed

**Which serious breaks in this change would your tests not notice?**

`unnoticed` looks at one Git change in a Python project that uses pytest. An AI proposes a few small edits that would break the change. Each edit is applied alone in a throwaway copy, your tests run in a sandbox, and you see at most two serious edits that no test noticed.

A real example, from a past commit of a popular CLI library:

```text
## Serious · `typer/_completion_shared.py`
No change detected by 1372 stable tests (full suite).

Break `Installing bash completion ignores the existing ~/.bashrc and
rewrites the file with only the completion source line.`

Harm `Anyone who runs --install-completion permanently loses their aliases,
PATH changes and other settings in ~/.bashrc.`
```

The library does not have this bug. It has no test that would stop somebody from introducing it.

## What it is not

- It does not find bugs. It finds missing tests.
- It never says your tests are good. An empty result means that these few proposals were noticed, or that there were none.
- It never blocks. Findings do not change the exit code.

## Use it on your machine

Needs Python 3.10 or later, Git, and macOS or Linux with [bubblewrap](https://github.com/containers/bubblewrap) 0.8 or later (Ubuntu 24.04, Debian 12 or newer).

```sh
pip install "unnoticed[propose]"
export ANTHROPIC_API_KEY=...

cd your-project              # with the change committed
unnoticed run --python .venv/bin/python
```

`--python` is the interpreter that has your project's test dependencies. The default comparison is your branch against the default branch, or the last commit when you are on it.

| Option | Use |
|---|---|
| `--base REF`, `--head REF` | choose the change |
| `--time-limit SECONDS` | default 600; a check that runs out of time says what it covered |
| `--pytest-args "-n 4"` | extra pytest options, for example parallel runs with pytest-xdist |
| `--all` | also show proposals the AI rated minor |
| `--json FILE`, `--markdown FILE` | write the report |

Without an API key you can write the edits yourself. The format is in the first lines of `unnoticed/__init__.py`:

```sh
unnoticed check --proposals my-edits.json --python .venv/bin/python
```

## Use it on pull requests

Copy [examples/unnoticed.yml](examples/unnoticed.yml) to `.github/workflows/`, adjust the install step, and add the secret `ANTHROPIC_API_KEY`. The result appears in the job summary. Pull requests from forks have no access to the secret and are skipped.

## What is sent, and what it costs

One request per change goes to the Anthropic API with your key: the diff, the changed files, and related tests and callers, up to about 150,000 characters. `unnoticed propose --print-request` shows the exact text without sending anything. If your code may not leave your machines, use only `check`. The API is subject to Anthropic's terms, including how long requests are kept.

In our trial a change cost about $0.33 at list prices (`claude-opus-5-6`, median of 39 changes, at most $0.43). Your test suite runs at least five times, so slow suites need a higher `--time-limit`.

## How a finding is checked

1. The unbroken suite runs twice. Only tests that pass both times count; the report says how many were left out.
2. With the edit, each of those tests must still pass. A test that fails, errors or disappears twice has noticed.
3. Before a finding is shown, the same file is broken completely. If no test notices even that, there is no finding, only the note that no test loads the file.
4. Edits that cannot be decided are listed as undecided, never as findings.

## Sandbox

The process that runs your code never has the API key. It has no network, a clean environment, no view of your home directory or of your checkout, and cannot write outside its copy. It uses `sandbox-exec` on macOS and `bwrap` on Linux. If the isolation cannot be proven at the start, the check stops. Tests that need the network, local servers on macOS, or files outside the repository fail in there and are left out of the comparison. See [SECURITY.md](SECURITY.md).

## Results so far

Before the first release we ran it on 78 past commits of five popular Python projects (llm, sqlite-utils, typer, pydantic-settings, filelock).

- 20 of the 78 changes got a finding, 27 findings in all. For each one, no test of the full suite that can run in the sandbox noticed.
- Another AI model judged them blind, mixed with harmless edits as decoys. It rejected every decoy and called every finding a true gap: 13 serious, 11 worth a test, 3 barely worth it.
- The wording of "serious" was tightened once, after the first 39 changes. The other 39 were used only for the final check: 12 findings, of which 1 was barely worth it.

Why only Claude for now? We gave the same request for the last 39 changes to GPT-6.3 Astra (through Codex, default effort). It found more: 28 true gaps on 20 changes, against 12 on 10 changes for Claude Opus 5.6. But 4 of its 28 were judged barely worth it (14%, our limit is 10%), and 4 were judged serious, against 6 of 12 for Claude. The wording had been adjusted once on Claude's results and never on Astra's, so this is not a verdict on the models. OpenAI support is planned once it passes the same bar.

No maintainer was asked, and these are well-tested libraries. Expect different numbers in your project.

## Limits

- Python and pytest only. No Windows.
- The AI looks at one change with limited context and proposes at most four edits. It will miss gaps.
- "No change detected" covers the tests that can run in the sandbox. The report always gives the numbers.

MIT license. Questions and reports: [issues](https://github.com/algomix-ai/unnoticed/issues) or support@algomix.jp.
