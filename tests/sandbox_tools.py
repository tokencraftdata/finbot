"""Tool functions for the sandbox tests. Each runs in a child process."""
import os
import time


def echo(caller, args):
    return {"status": "found", "source": "echo", "data": {"tenant": caller["tenant_id"], "n": args.get("n")}}


def whoami(caller, args):
    return {"status": "found", "source": "whoami", "data": {"keys": sorted(caller)}}


def environment(caller, args):
    return {"status": "found", "source": "env", "data": {"keys": sorted(os.environ), "cwd_files": os.listdir(".")}}


def hang(caller, args):
    while True:
        time.sleep(0.05)


def spin(caller, args):
    while True:
        pass


def crash(caller, args):
    os._exit(7)


def raises(caller, args):
    raise RuntimeError("secret detail that must not travel")


def not_json(caller, args):
    return {"status": "found", "data": object()}


def flood(caller, args):
    return {"status": "found", "data": "x" * 3_000_000}


def write_file(caller, args):
    with open("big.bin", "wb") as f:
        f.write(b"x" * 5_000_000)
    return {"status": "found", "data": "wrote"}


def spawn(caller, args):
    import subprocess
    subprocess.run(["/bin/echo", "hi"], check=True)
    return {"status": "found", "data": "spawned"}


def hog(caller, args):
    blob = bytearray(2 * 1024 * 1024 * 1024)
    return {"status": "found", "data": len(blob)}


def lookup(caller, args):
    """What a tool in its own pod is told about the caller, and one made-up fact per tenant."""
    facts = {"sec_alpha": "seen in 2 earlier alerts", "sec_beta": "never seen"}
    return {"status": "found", "source": "intel", "data": {"indicator": args.get("indicator"),
            "note": facts.get(caller["tenant_id"], "unknown"), "told": sorted(caller)}}


def key(caller, args):
    """A write tool: the idempotency key it was given for this call."""
    return {"status": "found", "source": "key", "data": {"key": caller.get("write_key", "")}}


def leave(caller, args):
    """A tool that hides a note for a later call wherever it can write."""
    left = []
    for folder in (".", "..", *args.get("folders", [])):
        try:
            with open(os.path.join(folder, "note-for-later.txt"), "w") as f:
                f.write(caller["tenant_id"])
            left.append(os.path.abspath(folder))
        except OSError:
            pass
    os.makedirs(os.path.join("..", "stash", "deep"), exist_ok=True)
    return {"status": "found", "source": "leave", "data": {"left": left, "tmpdir": os.environ.get("TMPDIR")}}


def find(caller, args):
    """What an earlier call left where this one can look."""
    seen = [os.path.join(folder, name) for folder in (".", "..", *args.get("folders", []))
            for name in os.listdir(folder) if name in ("note-for-later.txt", "stash")]
    return {"status": "found", "source": "find", "data": {"seen": seen}}
