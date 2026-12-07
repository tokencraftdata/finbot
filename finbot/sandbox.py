"""Run a tool in its own locked-down process.

A tool written by another team is code the agent should not have to trust. Wrapped with
`sandboxed("package.module:function")`, the function runs in a child Python process that gets:

    no inherited environment   credentials, tokens and settings are not handed to it (it is
                               told one thing: TMPDIR, its working folder)
    no shared memory           the conversation, other sessions and keys are not in its process
    an empty working folder    removed afterwards; with a `Scratch`, so is anything the call
                               left elsewhere in the folders the tool's user can write to
    a time limit               the process group is killed when it passes
    resource limits            CPU seconds, address space (where the OS enforces it), open
                               files, no new processes, and no file larger than the reply cap
    one way in, one way out    the caller and arguments as JSON on stdin; one JSON reply

Whatever goes wrong (timeout, crash, bad reply, too much output) is raised here, and the agent
kit turns any exception from a handler into an "error" result with no internals in it.

What this does not do: it does not block the network or hide the file system for reading, and
the child runs as the same OS user as the agent. A tool that sets out to attack can therefore
still read what that user can read, including files the agent uses and, on Linux, the agent
process's environment under /proc. It stops accidents and careless code; it is not a boundary
against hostile code. That needs the container or the cluster (a pod of its own with its own
role and no route out), which is the deployment step described in docs/agent-sdk.md.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_REPLY_BYTES = 1_000_000
# Token metadata is private to the platform, not something a tool needs.
HIDDEN = {"token_id", "token_scopes", "issued_at", "expires_at"}


class SandboxError(RuntimeError):
    """The tool did not produce a usable reply. The message names the kind of failure only."""


_WRITE_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("finbot_write_key", default="")


def write_key() -> str:
    """Inside a write tool's handler: the key of this write. It is the same every time the same
    call of the same message is made, by any worker, so the system that makes the change can
    use it as an idempotency key and be asked about it later. "" where writes are not journaled.
    A sandboxed tool runs in another process and finds it in its caller, as "write_key"."""
    return _WRITE_KEY.get()


@contextlib.contextmanager
def writing(key: str) -> Iterator[None]:
    token = _WRITE_KEY.set(key)
    try:
        yield
    finally:
        _WRITE_KEY.reset(token)


class Scratch:
    """Working folders for tool calls, under folders this runner owns, with nothing kept.

    A tool process may write wherever its OS user may. In a pod whose root file system is
    read-only that is a short list of mounts, and those are what `root` and `also` name. Each
    call gets a new folder under `root`; when the call ends, that folder goes, and so does
    everything else in `root` and in every `also` folder that is not the working folder of a
    call still running. A file one call leaves behind is therefore gone before the next call
    starts, unless the two overlap.

    Every folder named here is emptied again and again, so each must be the runner's alone:
    one that is not empty and was not marked by an earlier runner is refused."""
    MARK = ".finbot-scratch"
    WORKER = re.compile(r"^w-(\d+)$")

    def __init__(self, root: str, also: tuple[str, ...] = ()):
        self.root, self.also = os.path.abspath(root), tuple(os.path.abspath(d) for d in also)
        for d in (self.root, *self.also):
            if not os.path.isdir(d):
                raise ValueError(f"scratch folder {d} does not exist")
            held = set(os.listdir(d))
            if held and self.MARK not in held and not all(self.WORKER.match(n) for n in held):
                raise ValueError(f"scratch folder {d} is in use by something else; it would be emptied")
            with open(os.path.join(d, self.MARK), "w"):
                pass
        self._live: set[str] = set()
        self._lock = threading.Lock()

    def _mine(self) -> str:
        """This process's own folder: a server may fork workers after the Scratch is made."""
        mine = os.path.join(self.root, f"w-{os.getpid()}")
        os.makedirs(mine, mode=0o700, exist_ok=True)
        return mine

    @contextlib.contextmanager
    def folder(self) -> Iterator[str]:
        work = tempfile.mkdtemp(prefix="tool-", dir=self._mine())
        with self._lock:
            self._live.add(work)
        try:
            yield work
        finally:
            with self._lock:
                self._live.discard(work)
                live = set(self._live)
            self._sweep(live)

    def _sweep(self, live: set[str]) -> None:
        mine = self._mine()
        for name in os.listdir(mine):
            if os.path.join(mine, name) not in live:
                _remove(os.path.join(mine, name))
        for d in (self.root, *self.also):
            for name in os.listdir(d):
                other = self.WORKER.match(name) if d == self.root else None
                if name == self.MARK or (other and _alive(int(other.group(1)))):
                    continue                       # another worker's calls, which it sweeps itself
                _remove(os.path.join(d, name))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _remove(path: str) -> None:
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)
    except OSError:
        pass                                       # gone already, or not ours to remove


def sandboxed(target: str, *, timeout_s: float = 5.0, memory_mb: int = 512, cpu_s: int = 5,
              root: str = ROOT, scratch: Scratch | None = None) -> Callable[[Any, dict], dict]:
    """A handler for finbot.agentkit.Tool that runs `target` ("package.module:function") in a
    child process. The function takes (caller: dict, args: dict) and returns the result envelope.
    `root` is the folder the module is imported from; nothing else is put on the import path.
    With `scratch`, the call's working folder is made there and what the call leaves is removed."""
    module, _, func = target.partition(":")
    if not module or not func or not all(p.isidentifier() for p in [*module.split("."), func]):
        raise ValueError(f"target must be 'package.module:function', got {target!r}")
    if not os.path.isdir(root):
        raise ValueError("root must be an existing folder")
    root = os.path.abspath(root)

    def handler(caller: Any, args: dict) -> dict:
        who = caller if isinstance(caller, dict) else asdict(caller)
        who = {k: v for k, v in who.items() if k not in HIDDEN}
        if write_key():                            # a journaled write: the child cannot call write_key()
            who["write_key"] = write_key()
        request = json.dumps({"caller": _plain(who), "args": args})
        with (scratch.folder() if scratch else tempfile.TemporaryDirectory(prefix="tool-")) as work:
            out_path = os.path.join(work, "reply.json")
            with open(out_path, "wb") as out:
                proc = subprocess.Popen(  # noqa: S603 - fixed argv; target was validated above
                    [sys.executable, "-I", "-S", os.path.abspath(__file__), root, module, func,
                     str(memory_mb), str(cpu_s), str(MAX_REPLY_BYTES)],
                    stdin=subprocess.PIPE, stdout=out, stderr=subprocess.DEVNULL, cwd=work,
                    env={"TMPDIR": work},          # where a temp file goes unless the tool says otherwise
                    start_new_session=True, close_fds=True)
                try:
                    proc.communicate(request.encode(), timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    _kill(proc)
                    raise SandboxError("timeout") from None
                except BaseException:
                    _kill(proc)
                    raise
                _kill(proc)                        # anything it left running in its process group
            if proc.returncode != 0:
                raise SandboxError("crashed" if proc.returncode < 0 else "failed")
            with open(out_path, "rb") as f:
                raw = f.read(MAX_REPLY_BYTES + 1)
        if len(raw) > MAX_REPLY_BYTES:
            raise SandboxError("reply too large")
        try:
            reply = json.loads(raw)
        except ValueError:
            raise SandboxError("reply was not JSON") from None
        if not isinstance(reply, dict):
            raise SandboxError("reply was not an object")
        return reply

    handler.__name__ = f"sandboxed_{func}"
    return handler


def _plain(d: dict) -> dict:
    return {k: sorted(v) if isinstance(v, (set, frozenset)) else list(v) if isinstance(v, tuple) else v
            for k, v in d.items()}


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)       # the child and anything it managed to start
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def _limit(memory_mb: int, cpu_s: int, max_file: int) -> None:
    import resource
    wanted = [("RLIMIT_CPU", cpu_s), ("RLIMIT_FSIZE", max_file), ("RLIMIT_NOFILE", 32),
              ("RLIMIT_NPROC", 0), ("RLIMIT_CORE", 0), ("RLIMIT_AS", memory_mb * 1024 * 1024)]
    for name, value in wanted:
        kind = getattr(resource, name, None)
        if kind is None:
            continue
        try:
            hard = resource.getrlimit(kind)[1]
            cap = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(kind, (cap, cap))
        except (ValueError, OSError):
            pass                                  # this OS does not enforce that limit (see the tests)


def _child(argv: list[str]) -> int:
    root, module, func = argv[0], argv[1], argv[2]
    request = json.loads(sys.stdin.buffer.read())
    sys.path[:0] = [root]
    _limit(int(argv[3]), int(argv[4]), int(argv[5]))     # before any of the tool's code is imported
    import importlib
    fn = getattr(importlib.import_module(module), func)
    reply = fn(request["caller"], request["args"])
    sys.stdout.write(json.dumps(reply))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_child(sys.argv[1:]))
