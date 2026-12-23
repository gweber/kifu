"""`kifu push` and `kifu receive`: a machine that `kifu pull` cannot reach delivers its sessions itself.

It is the pull turned around: the same files, over the same rsync and ssh, into the same archive. There is no port
to open, no upload API and no password. The delivering machine parses nothing, so it never needs an update when
kifu learns to read a new format.

On the receiving side, one line in ~/.ssh/authorized_keys ties a key to `kifu receive <host>`. Whoever holds that key
can hand rsync files for that host's part of the archive, and nothing else: no shell, no reading, no deleting, no
other host. `kifu receive <host> --allow "<public key>"` prints the line.

Standard library only: hooks start a push at the start and end of every session.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time

from . import config, hooks, sources

HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PUBLIC_KEY = re.compile(r"(?:ssh|ecdsa|sk)-[A-Za-z0-9@.-]+ [A-Za-z0-9+/=]+(?: [^\n\r\"]*)?")


# ---- the machine that delivers --------------------------------------------------------------------------------

def deliverable():
    """This machine's histories: the configured local sources, or every tool found where it keeps its history."""
    configured = [s for s in config.get().sources if not s.ssh]
    found = configured or [config.Source(host="", kind=k, path=p) for k, p in config.DEFAULT_PATHS.items()]
    return [s for s in found if os.path.exists(os.path.expanduser(s.path))]


def _rsync(target, kind, path, includes):
    # Contents and times only: no links, owners or permissions, which `receive` would refuse.
    return subprocess.run(["rsync", "-rtz", "--partial", "-e", sources.SSH_OPTIONS, *includes, path, f"{target}:{kind}/"],
                          capture_output=True, text=True)


def _send_files(target, src):
    includes = ["--include=*/", *(f"--include={p}" for p in sources.RSYNC_INCLUDES[src.kind]), "--exclude=*"]
    return _rsync(target, src.kind, os.path.expanduser(src.path).rstrip("/") + "/", includes)


def _send_sqlite(target, src, sent):
    """A consistent copy of a SQLite history, only when it changed since the last delivery. None: nothing new."""
    path = os.path.expanduser(src.path)
    changed = max(os.path.getmtime(p) for p in (path, path + "-wal") if os.path.exists(p))
    key = f"{target}/{src.kind}"
    if sent.get(key) == changed:
        return None
    with tempfile.TemporaryDirectory(prefix="kifu-push-") as tmp:
        copy = os.path.join(tmp, os.path.basename(config.DEFAULT_PATHS[src.kind]))
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)) as a, \
                contextlib.closing(sqlite3.connect(copy)) as b:
            a.backup(b)
        os.utime(copy, (changed, changed))
        result = _rsync(target, src.kind, copy, [])
    if result.returncode == 0:
        sent[key] = changed
    return result


def push(target, log=print):
    """Deliver every history of this machine to target (user@machine). Returns the kinds that failed."""
    data = config.get().data_dir
    os.makedirs(data, exist_ok=True)
    state = os.path.join(data, "pushed.json")
    with open(os.path.join(data, "push.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another push is running")
            return []
        try:
            with open(state) as fh:
                sent = json.load(fh)
        except (OSError, ValueError):
            sent = {}
        failed = []
        for src in deliverable():
            try:
                result = _send_sqlite(target, src, sent) if src.kind in sources.SQLITE_KINDS else _send_files(target, src)
            except (sqlite3.Error, OSError) as exc:
                result = subprocess.CompletedProcess([], 1, "", f"{type(exc).__name__}: {exc}")
            if result is None:
                log(f"{src.kind}: unchanged")
            elif result.returncode:
                failed.append(src.kind)
                log(f"{src.kind}: not delivered: {(result.stderr or result.stdout).strip()[-300:]}")
                if result.returncode == 255:
                    break               # ssh itself failed: the others would only wait for the same timeout
            else:
                log(f"{src.kind}: delivered")
        with open(state + ".tmp", "w") as fh:
            json.dump(sent, fh)
        os.replace(state + ".tmp", state)
        return failed


# ---- the machine that receives --------------------------------------------------------------------------------

class Refused(ValueError):
    pass


def _destination(command):
    """The options and kind of an `rsync --server` command as `kifu push` causes it; anything else is refused."""
    try:
        args = shlex.split(command or "")
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if len(args) < 5 or args[:2] != ["rsync", "--server"] or args[-2] != ".":
        raise Refused("this key only delivers sessions: use `kifu push`")
    options, kind = args[2:-2], args[-1].rstrip("/")
    for option in options:
        # Short flags, then rsync's own capability letters after `e`. No links (they could lead out of the archive),
        # no devices, no --sender (reading), no --delete. macOS's own rsync adds --dirs.
        if option not in ("--partial", "--dirs") and not re.fullmatch(r"-[rtvquzc]+(?:e[0-9]*\.[A-Za-z]*)?", option):
            raise Refused(f"rsync option {option} is not allowed here; deliver with `rsync -rtz`")
    if kind not in config.DEFAULT_PATHS:
        raise Refused(f"unknown history {kind!r}: one of {', '.join(config.DEFAULT_PATHS)}")
    return options, kind


def _contents(root):
    """Size and time of every archived file: what differs after a delivery is new."""
    out = {}
    for folder, _, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            with contextlib.suppress(OSError):
                st = os.stat(path)
                out[path] = (st.st_size, int(st.st_mtime))
    return out


def receive(host, command):
    """Run the rsync a delivering machine asked for, inside that host's archive. Returns rsync's exit code."""
    options, kind = _destination(command)
    root = sources.archive_root(host, kind)
    os.makedirs(root, exist_ok=True)
    os.chmod(os.path.dirname(root), 0o700)      # prompts of another machine: nobody else here reads them
    before = _contents(root)
    code = subprocess.run(["rsync", "--server", *options, ".", root + "/"]).returncode
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    if code == 0:
        sources.record(host, kind, last_try=now, last_ok=now, last_error=None, pushed=True)
        if _contents(root) != before:
            hooks.enqueue({"host": host, "kind": kind, "reason": "push", "at": now})
    return code


def allow_line(host, key):
    """The authorized_keys line that lets this key deliver as `host`, and nothing else."""
    key = key.strip()
    if not PUBLIC_KEY.fullmatch(key):
        raise Refused("that is not an ssh public key (the one line in ~/.ssh/<name>.pub)")
    from .claude_code import kifu_command
    env = [f"KIFU_CONFIG={config.get().path}"] if config.get().path else []
    command = shlex.join([*(["env", *env] if env else []), *kifu_command(), "receive", host])
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    return f'restrict,command="{escaped}" {key}'


def main(argv):
    p = argparse.ArgumentParser(prog=f"kifu {argv[0]}")
    if argv[0] == "push":
        p.add_argument("to", nargs="?", default=config.get().push_to, help="user@machine; default: push_to in the config")
        args = p.parse_args(argv[1:])
        if not args.to:
            p.error('where to? `kifu push user@machine`, or push_to = "user@machine" in the config')
        return 1 if push(args.to, log=lambda m: print(f"{time.strftime('%Y-%m-%d %H:%M')} {m}", flush=True)) else 0
    p.add_argument("host", help="the name the delivering machine's sessions are filed under")
    p.add_argument("--allow", metavar="PUBLIC_KEY", help="print the authorized_keys line for this key")
    args = p.parse_args(argv[1:])
    try:
        if not HOST.fullmatch(args.host):
            raise Refused("a host name has letters, digits, dots, dashes and underscores")
        if args.allow:
            print(allow_line(args.host, args.allow))
            return 0
        return receive(args.host, os.environ.get("SSH_ORIGINAL_COMMAND"))
    except Refused as exc:
        print(f"kifu receive: {exc}", file=sys.stderr)
        return 1
