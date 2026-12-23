"""Read Git objects directly. Do not execute checkout hooks, filters or builds."""

import ast
import hashlib
import os
import re
import stat
import subprocess
import warnings
from pathlib import Path

from .sandbox import remaining


VERSION_FILES = {"version.py", "_version.py", "__version__.py"}


def test_file(name):
    return Path(name).match("test_*.py") or Path(name).match("*_test.py")


def is_test(name):
    p = Path(name)
    return p.suffix == ".py" and (
        p.name.startswith("test")
        or p.name.endswith("_test.py")
        or p.name == "conftest.py"
        or "tests" in p.parts
        or "test" in p.parts
    )


def read_version(root, name):
    # Each lookup is anchored to an open directory. A checkout can replace
    # either a parent or the leaf with a symlink between checks.
    parts = Path(name).parts
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, directory)
    except OSError:
        return None
    try:
        for part in parts[:-1]:
            parent, fd = fd, os.open(part, directory, dir_fd=fd)
            os.close(parent)
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
            if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return f.read()
    except OSError:
        return None
    finally:
        os.close(fd)


class Project:
    def __init__(self, base, head, deadline):
        self.deadline = deadline
        self.root = Path(self.git("rev-parse", "--show-toplevel").decode().rstrip("\n"))
        self.head = self.resolve(head or "HEAD")
        if not base:
            for branch in (
                "refs/remotes/origin/HEAD",
                "refs/heads/main",
                "refs/heads/master",
                "refs/remotes/origin/main",
                "refs/remotes/origin/master",
            ):
                try:
                    common = self.git("merge-base", self.head, branch).decode().strip()
                    base = common if common != self.head else None
                    break
                except subprocess.CalledProcessError:
                    continue
        empty = self.git("hash-object", "-t", "tree", "--stdin").decode().strip()
        if not base:
            header = self.git("cat-file", "commit", self.head).split(b"\n\n", 1)[0]
            base = self.head + "^" if b"parent " in header else empty
        self.base = empty if base == empty else self.resolve(base)
        self.dirty = self._dirty()
        self.changed = set(self.diff("--name-only", "-z").decode().split("\0")[:-1])
        self.files = {}
        self.modes = {}
        self.submodules = []
        objects = []
        for row in self.git("ls-tree", "-rz", self.head).split(b"\0")[:-1]:
            meta, path = row.split(b"\t", 1)
            mode, kind, oid = meta.split()
            name = path.decode()
            if ".." in Path(name).parts or name.startswith("/"):
                raise ValueError("unsafe Git path")
            if mode == b"160000" and kind == b"commit":
                self.submodules.append(name)
                continue
            if kind != b"blob":
                raise ValueError("unsupported Git entry")
            self.modes[name] = mode
            objects.append(oid + b"\n")
        data = self.git("cat-file", "--batch", stdin=b"".join(objects))
        offset = 0
        for name in self.modes:
            end = data.index(b"\n", offset)
            size = int(data[offset:end].split()[-1])
            self.files[name] = data[end + 1 : end + size + 1]
            offset = end + size + 2

    def _dirty(self):
        # git status can execute a clean filter named in .gitattributes.
        # Compare raw working files instead, without following symlinks.
        if self.git("diff-index", "--cached", "--name-only", "HEAD", "--") or self.git(
            "ls-files", "--others", "--exclude-standard", "-z"
        ):
            return True
        for row in self.git("ls-files", "-sz").split(b"\0")[:-1]:
            meta, name = row.split(b"\t", 1)
            mode, oid, _ = meta.split()
            path = self.root / os.fsdecode(name)
            if mode == b"160000":
                continue
            try:
                if path.parent.resolve() != path.parent:
                    return True
                if mode == b"120000":
                    data = os.fsencode(os.readlink(path))
                elif path.is_symlink() or not path.is_file():
                    return True
                else:
                    if bool(path.stat().st_mode & 0o100) != (mode == b"100755"):
                        return True
                    data = path.read_bytes()
            except OSError:
                return True
            digest = hashlib.new("sha1" if len(oid) == 40 else "sha256")
            digest.update(b"blob %d\0" % len(data))
            digest.update(data)
            if digest.hexdigest().encode() != oid:
                return True
        return False

    def git(self, *args, stdin=b""):
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "--no-replace-objects", *args],
            cwd=getattr(self, "root", None),
            env=dict(
                PATH=os.defpath,
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_OPTIONAL_LOCKS="0",
                GIT_ALLOW_PROTOCOL="",
                GIT_NO_LAZY_FETCH="1",
            ),
            input=stdin,
            capture_output=True,
            check=True,
            timeout=remaining(self.deadline),
        ).stdout

    def resolve(self, ref):
        return self.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()

    def diff(self, *args):
        return self.git(
            "diff", "--no-ext-diff", "--no-textconv", "--no-renames", *args, self.base, self.head, "--"
        )

    def mentions(self, target):
        """Changed tests, and all tests that name the module."""
        p = Path(target)
        token = p.parent.name if p.stem == "__init__" else p.stem
        pattern = re.compile(rb"\b" + re.escape(token.encode()) + rb"\b")
        tests = {n for n in self.files if test_file(n)}
        named = {n for n in tests if pattern.search(self.files[n]) or token in Path(n).stem}
        return named | (tests & self.changed)

    def related(self, target):
        tests = self.mentions(target)
        return sorted(tests & self.changed or tests)

    def snapshot(self, tree, packages):
        generated = []
        for name, data in self.files.items():
            remaining(self.deadline)
            if self.modes[name] == b"120000":
                continue
            path = tree / name
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("xb") as f:
                f.write(data)
            if self.modes[name] == b"100755":
                path.chmod(0o755)
        # Prefer installed wheels. Editable installs only have the ignored
        # version file in the checkout, whatever build backend wrote it.
        config = self.files.get("pyproject.toml", b"").decode(errors="replace")
        names = re.findall(r'\b(?:version-file|version_file|write_to|path)\s*=\s*["\']([^"\']+\.py)["\']', config)
        patterns = [f":(glob)**/{name}" for name in sorted(VERSION_FILES)]
        ignored = self.git("ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *patterns)
        ignored = {os.fsdecode(name) for name in ignored.split(b"\0")[:-1]}
        for name in sorted({*names, *ignored}):
            name = str(Path(name))
            path = tree / name
            if (
                path.name not in VERSION_FILES
                or ".." in Path(name).parts
                or Path(name).is_absolute()
                or name in self.files
                or name in self.submodules
                or path.exists()
                or not path.parent.is_dir()
            ):
                continue
            for directory in packages:
                data = read_version(directory, name.removeprefix("src/"))
                if data is not None:
                    break
            else:
                data = read_version(self.root, name) if name in ignored else None
            if data is not None:
                with path.open("xb") as f:
                    f.write(data)
                generated.append(name)
        for name, mode in self.modes.items():
            if mode == b"120000":
                path = tree / name
                if path.parent.resolve() != path.parent:
                    raise ValueError("symlinked parent in Git snapshot")
                path.parent.mkdir(exist_ok=True, parents=True)
                path.symlink_to(self.files[name].decode())
        return generated

    def edit(self, item):
        name = item["path"]
        old = item["old"]
        if any(name.startswith(module + "/") for module in self.submodules):
            raise ValueError("file is inside an omitted submodule")
        if (
            not name.endswith(".py")
            or is_test(name)
            or self.modes.get(name) not in {b"100644", b"100755"}
            or not old
        ):
            raise ValueError("expected a regular product Python file and non-empty old text")
        text = self.files[name].decode("utf-8-sig")
        start = text.find(old)
        if start < 0 or text.find(old, start + 1) != -1:
            raise ValueError("old text must match exactly once")
        new = text.replace(old, item["new"])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(new, name, "exec", dont_inherit=True)
            if ast.dump(ast.parse(text)) == ast.dump(ast.parse(new)):
                raise ValueError("edit does not change the Python AST")
        return text.count("\n", 0, start) + 1, new
