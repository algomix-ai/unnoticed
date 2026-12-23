# Security

`unnoticed propose` has the API key. It reads Git objects, never imports or runs project code, and sends one request to the Anthropic API.

`unnoticed check` runs your tests and AI-written edits. It gets no key. `unnoticed run` starts it as a separate process with a clean environment. The sandbox has no external network access, no access to the home directory or the original checkout, and no view of other processes' memory or environment. A probe checks this before any project code runs.

Linux has a private loopback interface. macOS blocks loopback by default. With `--allow-loopback`, **tests and edits can reach services listening on this machine**, including services that trust local clients. Enable it only if that is safe. It does not allow external connections.

On macOS, the sandbox still denies direct binds, including wildcard addresses. For Python test servers, the checker supplies sockets bound to `127.0.0.1` or `::1` and maps `localhost` in Python address lookups. This works in the pytest process. Native servers and separate processes such as xdist workers may still fail to bind.

The sandbox relies on `sandbox-exec` (macOS) and `bwrap` with unprivileged user namespaces (Linux). A flaw in those or in the kernel is outside its protection. `--no-sandbox` turns it off; use that only in a container you throw away.

On Ubuntu runners the GitHub Action installs bubblewrap and, where AppArmor requires it, loads a profile that allows user namespaces for `/usr/bin/bwrap` only. Do not run it with `pull_request_target`.

Please report problems privately to **support@algomix.jp** with the version and steps. Do not send keys or private code.
