# unnoticed

**Which serious breaks in this change would your tests not notice?**

> Trial release. Works best on Linux, for example in GitHub Actions. Please tell us when it is wrong.

`unnoticed` looks at one Git change in a Python project that uses pytest. An AI proposes a few small edits that would break the change. Each edit is applied alone in a throwaway copy, your tests run in a sandbox, and you see at most two serious edits that no test noticed.

A real example, from a past commit of a popular CLI library:

```text
## Serious · `typer/_completion_shared.py`
No change detected by 1372 stable tests (27 could not run reliably, 2 skipped).

Break `Installing bash completion ignores the existing ~/.bashrc and
rewrites the file with only the completion source line.`

Harm `Anyone who runs --install-completion permanently loses their aliases,
PATH changes and other settings in ~/.bashrc.`
```

The library does not have this bug. It has no test that would stop somebody from introducing it. (We repeated this one outside the sandbox: 1,614 tests pass with the edit.)

## What it is not

- It does not find bugs. It finds missing tests.
- It never says your tests are good. An empty result means that these few proposals were noticed, or that there were none.
- It never blocks. Findings do not change the exit code.

## Use it on your machine

Needs Python 3.10 or later, Git, and macOS or Linux with [bubblewrap](https://github.com/containers/bubblewrap) 0.8 or later (Ubuntu 24.04, Debian 12 or newer).

```sh
pip install "unnoticed[propose] @ git+https://github.com/algomix-ai/unnoticed@v0.1.0"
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
| `--allow-loopback` | on macOS, let tests start local servers and reach services listening on this machine |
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

1. The unbroken suite runs twice. Only tests that pass both times count. If more than 5% of non-skipped tests fail, error or give inconsistent results, the check is undecided. Otherwise each finding lists any exclusions and flags affected related files.
2. With the edit, a stable test that fails, errors or disappears twice has noticed. A repeat hang in the same test also counts. The check allows extra time based on both unbroken runs and the time each test took.
3. Before showing a finding, the check breaks the same file completely and confirms that tests notice. If they don't, check whether they import a different copy.
4. A hang in the unbroken suite stops the check early. A related test can establish that an edit was noticed, but a finding requires the full comparison.

## Sandbox

Tests run in a fresh copy with a clean environment, without the API key, home directory or original checkout. An isolation probe runs first. Linux uses `bwrap` with a private loopback interface. On macOS, `sandbox-exec` blocks networking by default. If tests need a local server, `--allow-loopback` lets them **reach services listening on this machine**. See [SECURITY.md](SECURITY.md).

## Results so far

This is a trial release. These are our own tests before it, all on past commits of public Python projects.

**Are the findings true?** We applied the edits to a normal checkout and ran the project's own suite outside the sandbox. In 159 findings from 24 projects, no test noticed any of them. As a control we broke the same files completely; that was noticed every time.

This check mattered. An earlier version, on macOS, claimed that nothing noticed an edit to `requests` while 234 tests could not run in the sandbox. One of them would have noticed. Since then the tool answers "could not be decided" when too many tests cannot run.

**Are they worth it?** Another AI model judged the serious findings blind, mixed with harmless edits as decoys. It rejected every decoy.

| Projects | Findings | Serious | Worth a test | Barely worth it | Wrong |
|---|---|---|---|---|---|
| 5 projects used during development, 138 changes | 38 | 18 | 16 | 4 | 0 |
| 24 other projects | 26 | 15 | 10 | 1 | 0 |

**Does it work out of the box?** On Linux, with default options, 19 of the 24 other projects could be decided, one of them only in part. (Two defects seen on the first 12 of them were fixed before this count; the last 12 were new to the tool, and 10 could be decided.) The other five got a reason instead: two have tests that open network connections and got stuck, one had too many tests that cannot run in the sandbox, two had test files that could not be loaded. macOS is weaker, because local servers are blocked there by default: an earlier version decided 7 of 12.

Why only Claude for now? We tried GPT-6.3 Astra (through Codex, default effort) twice. With the same wording it found more true gaps, 28 on the second set, but 4 were barely worth it (14%, our limit is 10%). With one change to its wording it showed only 4 on the last set, all good, from two of the five projects, where we ask for three. This is about our wording, not a verdict on the model. OpenAI support is planned once it passes.

No maintainer was asked; both the proposals and the verdicts come from AI models. These are well-tested libraries. Expect different numbers in your project.

## Limits

- Python and pytest only. No Windows.
- The AI looks at one change with limited context and proposes at most four edits. It will miss gaps.
- Skipped and unreliable tests could still notice a break. Related files are estimated from the change, names and imports.
- An unusually slow test can look stuck. The report names the active test when possible.

MIT license. Questions and reports: [issues](https://github.com/algomix-ai/unnoticed/issues) or support@algomix.jp.
