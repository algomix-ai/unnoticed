"""Launch only the selected interpreter, in a fresh OS isolation domain."""

from __future__ import annotations

import ctypes
import os
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from . import loopback


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


# Nothing from the checkout or site initialization runs during this probe.
_PROBE = """
import os, socket, sys
for path in sys.argv[1:3]:
    try:
        open(path, 'rb')
    except (PermissionError, FileNotFoundError):
        continue
    raise SystemExit('outside read')
try:
    open(sys.argv[1] + '.write', 'xb')
except OSError:
    pass
# Linux may create the path in its private tmpfs. The parent checks for a host write.
try:
    os.kill(int(sys.argv[3]), 0)
except (ProcessLookupError, PermissionError):
    pass
else:
    raise SystemExit('outside process')
if sys.platform == 'darwin':
    try:
        socket.socket().bind(('127.0.0.1', 0))
    except PermissionError:
        pass
    else:
        raise SystemExit('network')
else:
    assert os.readlink('/proc/self/ns/net') != sys.argv[4]
    assert os.readlink('/proc/self/ns/pid') != sys.argv[5]
open('inside', 'w').close()
print('isolated')
"""

_MAC = """
(version 1)
(deny default)
(allow file-read* (subpath "/dev/fd"))
(allow file-read-metadata (literal (param "PARENT"))
    (literal "/var") (literal "/private/var") (literal "/private/var/db"))
(allow process-fork process-exec file-map-executable sysctl-read)
(deny sysctl-read (sysctl-name-prefix "kern.procargs"))
(allow signal process-info* (target same-sandbox))
(allow file-read* file-write* (subpath (param "BOX")) (literal "/dev/null"))
(allow file-read* (literal "/") (literal "/private") (literal "/private/tmp")
    (subpath "/System/Library") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/bin") (subpath "/sbin")
    (literal "/private/etc/localtime") (subpath "/private/var/db/timezone") (literal "/dev/random")
    (literal "/dev/urandom") (literal "/dev/zero"))
(allow mach-lookup (global-name (param "TAG")))
"""


def _reap_mac(tag):
    # A process can call setsid(). Identify inherited Seatbelt profiles even
    # after reparenting, using a random nonexistent Mach service name and a
    # negative control. Never signal on a failed or ambiguous profile query.
    proc = ctypes.CDLL("/usr/lib/libproc.dylib")
    check = ctypes.CDLL("/usr/lib/libsandbox.dylib").sandbox_check
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    pids = (ctypes.c_int * 100000)()
    for _ in range(5):
        killed = False
        for pid in pids[: proc.proc_listallpids(pids, ctypes.sizeof(pids))]:
            if (
                pid > 1
                and check(pid, None, 0) == 1
                and check(pid, b"mach-lookup", 2, tag.encode()) == 0
                and check(pid, b"mach-lookup", 2, (tag + "x").encode()) == 1
            ):
                try:
                    os.kill(pid, signal.SIGKILL)
                    killed = True
                except ProcessLookupError:
                    pass
        if not killed:
            break
        time.sleep(0.01)


class Sandbox:
    def __init__(self, python, root, disabled, deadline, pytest_args=(), allow_loopback=False):
        self.loopback = allow_loopback and sys.platform == "darwin" and not disabled
        self.pytest_args = pytest_args
        exe = shutil.which(python)
        if not exe:
            raise RuntimeError("Python interpreter not found")
        self.python = Path(exe).absolute()
        self.python = self.python.parent.resolve() / self.python.name
        self.runtime = self.python.resolve(strict=True).parent.parent
        self.links = [self.python]
        while self.links[-1].is_symlink():
            link = self.links[-1]
            self.links.append(link.parent / link.readlink())
        self.prefix = self.python.parent.parent
        self.root = root
        self.disabled = disabled
        self.deadline = deadline
        self.packages = list((self.prefix / "lib").glob("python*/site-packages"))
        self.paths = [
            self.python.parent,
            *self.packages,
            self.prefix / "pyvenv.cfg",
            self.python.resolve(),
            self.runtime / "lib",
        ]
        if sys.platform == "darwin" and self.runtime.parent.parent.suffix == ".framework":
            # The framework launcher loads a sibling library and re-execs
            # Python.app. Seatbelt also checks each intermediate executable link.
            framework = self.runtime.parent.parent.stem
            self.paths.extend([
                self.runtime / framework,
                self.runtime / "Resources/Python.app/Contents/MacOS/Python",
                *(link.parent.resolve() / link.name for link in self.links[1:-1]),
            ])
        self.paths = [p for p in self.paths if p.exists()]
        if not disabled:
            if any(
                root.is_relative_to(p.resolve()) or Path.home().is_relative_to(p.resolve()) for p in self.paths
            ):
                raise RuntimeError("checkout or home overlaps Python runtime")
            if sys.platform == "darwin":
                self.tool = "/usr/bin/sandbox-exec"
            elif sys.platform == "linux":
                self.tool = "/usr/bin/bwrap"
            else:
                raise RuntimeError("no sandbox for this platform")
            if not os.access(self.tool, os.X_OK):
                raise RuntimeError(f"sandbox unavailable: install {self.tool}")

    def command(self, box, tag):
        if self.disabled:
            return []
        if sys.platform == "darwin":
            opts = [self.tool, "-D", f"BOX={box}", "-D", f"TAG={tag}", "-D", f"PARENT={box.parent}"]
            profile = _MAC
            if self.loopback:
                profile += '(allow network-outbound (remote ip "localhost:*"))\n'
            for i, path in enumerate(self.paths):
                opts.extend(["-D", f"P{i}={path}"])
                profile += f'(allow file-read* (subpath (param "P{i}")))\n'
            ancestors = {p for path in self.paths for p in path.parents}
            for link in self.links:
                ancestors.add(link)
                ancestors.update(link.parents)
            for i, parent in enumerate(sorted(ancestors)):
                opts.extend(["-D", f"A{i}={parent}"])
                profile += f'(allow file-read-metadata (literal (param "A{i}")))\n'
            return opts + ["-p", profile]
        opts = [
            self.tool,
            "--unshare-user",
            "--unshare-all",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]
        for name in (
            "/usr",
            "/bin",
            "/lib",
            "/lib64",
            "/etc/ld.so.cache",
            "/etc/localtime",
            "/etc/hosts",
            "/etc/passwd",
            "/etc/group",
        ):
            if Path(name).exists():
                opts.extend(["--ro-bind", name, name])
        for path in self.paths:
            if not path.is_relative_to("/usr"):
                opts.extend(["--ro-bind", str(path), str(path)])
        for link, dest in zip(self.links, self.links[1:], strict=False):
            if not any(link.is_relative_to(p) for p in [*self.paths, Path("/usr")]):
                opts.extend(["--symlink", str(dest), str(link)])
        target = self.links[-1].parent.parent
        if target != self.runtime and target.resolve() == self.runtime:
            opts.extend(["--symlink", str(self.runtime), str(target)])
        return opts + ["--bind", str(box), str(box), "--chdir", str(box / "repo"), "--"]

    def launch(self, box, args, *, fd=None, watch=None):
        repo = box / "repo"
        home = box / "home"
        home.mkdir()
        # Tests that call git expect some user configuration.
        (home / ".gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n")
        env = dict(
            HOME=str(home),
            TMPDIR=str(box),
            LANG="en_US.UTF-8",
            PATH=f"{self.python.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONNOUSERSITE="1",
        )
        tag = "unnoticed." + secrets.token_hex(16)
        with tempfile.TemporaryFile() as log, ExitStack() as stack:
            fds = () if fd is None else (fd,)
            broker = None
            if self.loopback and fd is not None:
                broker, child = socket.socketpair(type=socket.SOCK_DGRAM)
                stack.enter_context(broker)
                stack.enter_context(child)
                broker.setblocking(False)
                fds += (child.fileno(),)
                env["UNNOTICED_LOOPBACK_FD"] = str(child.fileno())
            cmd = [*self.command(box, tag), str(self.python), *args]
            remaining(self.deadline)
            proc = subprocess.Popen(
                cmd,
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                pass_fds=fds,
                start_new_session=True,
            )
            try:
                while proc.poll() is None:
                    if watch:
                        watch()
                    delay = min(0.1, remaining(self.deadline))
                    if broker:
                        if select.select([broker], [], [], delay)[0]:
                            loopback.serve(broker)
                    else:
                        try:
                            proc.wait(timeout=delay)
                        except subprocess.TimeoutExpired:
                            pass
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # macOS answers EPERM for a group that only holds zombies.
                    pass
                proc.wait()
                if not self.disabled and sys.platform == "darwin":
                    _reap_mac(tag)
            # The cause of a failed start is at the end.
            log.seek(max(0, log.seek(0, os.SEEK_END) - 8192))
            return proc.returncode, log.read()

    def probe(self, tmp, marker):
        if self.disabled:
            return
        box = tmp / "probe"
        (box / "repo").mkdir(parents=True)
        outside = tmp / "outside"
        outside.touch()
        ns = [os.readlink("/proc/self/ns/" + n) for n in ("net", "pid")] if sys.platform == "linux" else []
        code, output = self.launch(
            box, ["-I", "-S", "-c", _PROBE, str(outside), str(marker), str(os.getpid()), *ns]
        )
        if (tmp / "outside.write").exists() or code or output.strip() != b"isolated":
            raise RuntimeError("sandbox isolation probe failed: " + ascii(output[:500]))
