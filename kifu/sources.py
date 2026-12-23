"""Where sessions live, and an archive that outlives each tool's own cleanup.

Claude Code deletes session files after `cleanupPeriodDays` (30 days unless configured). `kifu pull` copies every
configured source into <data_dir>/archive/<host>/<kind> with rsync and never deletes, so the archive keeps what
the machines forget. File-based tools (claude, codex, gemini, cline) are always read from the archive.

SQLite-based tools (hermes, opencode) keep their own history and do not prune it: on this machine they are read
in place, read-only; from another machine `kifu pull` fetches a consistent `.backup` copy when it changed.
"""
import datetime as dt
import fcntl
import json
import os
import shlex
import subprocess

from . import config

RSYNC_INCLUDES = {"claude": ["*.jsonl"], "codex": ["*.jsonl"], "gemini": ["*.json"], "cline": ["*.json"]}
SQLITE_KINDS = {"hermes", "opencode"}


def archive_root(host, kind="claude"):
    # Claude Code's archive keeps the layout kifu used before other tools existed.
    return os.path.join(config.get().archive_dir, host, "projects" if kind == "claude" else kind)


def archived(src):
    """Whether scans read this source from the archive (or in place)."""
    return src.pushed or not (src.kind in SQLITE_KINDS and not src.ssh)


def source_root(src):
    if src.kind in SQLITE_KINDS:
        if not archived(src):
            return os.path.expanduser(src.path)
        return os.path.join(archive_root(src.host, src.kind), os.path.basename(src.path))
    return archive_root(src.host, src.kind)


def readable():
    """Every source with something to scan: the configured ones, and what other machines delivered themselves."""
    listed = config.get().source_list()
    known = {(s.host, s.kind) for s in listed}
    return listed + [config.Source(host=e["host"], kind=e["kind"], path=config.DEFAULT_PATHS[e["kind"]], pushed=True)
                     for _, e in sorted(_read_status().items())
                     if e.get("pushed") and (e["host"], e["kind"]) not in known]


SSH_OPTIONS = "ssh -o BatchMode=yes -o ConnectTimeout=10"


def _ssh(src, command):
    return SSH_OPTIONS.split() + [src.ssh, command]


def _pull_files(src):
    dest = archive_root(src.host, src.kind)
    os.makedirs(dest, exist_ok=True)
    path = src.path.rstrip("/") + "/"
    remote = f"{src.ssh}:{path}" if src.ssh else os.path.expanduser(path)
    includes = [f"--include={pattern}" for pattern in RSYNC_INCLUDES.get(src.kind, ["*.jsonl"])]
    cmd = ["rsync", "-a", "--partial", "--include=*/", *includes, "--exclude=*", remote, dest + "/"]
    if src.ssh:
        cmd[1:1] = ["-e", SSH_OPTIONS]
    return subprocess.run(cmd, capture_output=True, text=True), dest


def remote_path(path):
    """A path for a remote shell: ~/ expands to the remote home, everything else stays quoted."""
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


def _pull_sqlite(src):
    """A consistent copy of a remote SQLite history, fetched only when the database changed."""
    dest = source_root(src)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    stamp = dest + ".mtime"
    quoted = remote_path(src.path)
    probe = subprocess.run(_ssh(src, f"stat -c %Y {quoted} 2>/dev/null || stat -f %m {quoted}"),
                           capture_output=True, text=True, timeout=60)
    if probe.returncode:
        return probe, dest
    remote_mtime = probe.stdout.strip()
    if os.path.exists(dest) and os.path.exists(stamp) and open(stamp).read().strip() == remote_mtime:
        return probe, dest
    tmp = f"/tmp/kifu-{src.kind}-{os.getpid()}.db"
    backup = subprocess.run(_ssh(src, f"sqlite3 -readonly {quoted} {shlex.quote('.backup ' + tmp)}"),
                            capture_output=True, text=True, timeout=600)
    if backup.returncode:
        return backup, dest
    copy = subprocess.run(["rsync", "-a", "-e", SSH_OPTIONS, f"{src.ssh}:{tmp}", dest], capture_output=True, text=True)
    subprocess.run(_ssh(src, f"rm -f {shlex.quote(tmp)}"), capture_output=True, text=True, timeout=60)
    if copy.returncode == 0:
        with open(stamp, "w") as fh:
            fh.write(remote_mtime)
    return copy, dest


def pull(log=print, only_local=False):
    """Copy each source into the archive. No deletes: the archive only grows. Returns the sources that failed.

    A source marked ``optional`` is a machine that is expected to be off some of the time (a laptop).
    It is pulled and its failure is logged like any other, but it is left out of the returned list, so
    one sleeping laptop does not turn an otherwise complete run into a failed one.
    """
    failed = []
    for src in config.get().source_list():
        if (only_local and src.ssh) or not archived(src):
            continue                    # remote sources wait for the next full pull; local SQLite is read in place
        label = _label(src.host, src.kind)
        result, dest = _pull_sqlite(src) if src.kind in SQLITE_KINDS else _pull_files(src)
        now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        entry = {"last_try": now, "optional": bool(src.optional)}
        if result.returncode:
            reason = (result.stderr or result.stdout).strip()[-300:]
            entry["last_error"] = reason
            if src.optional:
                log(f"{label}: unreachable, skipped (optional): {reason}")
            else:
                log(f"{label}: pull failed: {reason}")
                failed.append(label)
        else:
            entry.update(last_ok=now, last_error=None)
            log(f"{label}: pulled into {dest}")
        record(src.host, src.kind, **entry)
    return failed


# Each source's last good pull (25.10.2026). A source that stops arriving loses sessions once the tool's own
# cleanup runs (Claude Code: 30 days unless cleanupPeriodDays says otherwise), and a failed pull is only a line
# in the journal: `kifu archive-check` reads this file and names the sources gone stale.
STALE_DAYS, STALE_DAYS_OPTIONAL = 3, 14


def _status_path():
    return os.path.join(config.get().data_dir, "pull_status.json")


def _label(host, kind):
    return host if kind == "claude" else f"{host}/{kind}"


def record(host, kind, **fields):
    """Update one source's status. Locked: a machine may deliver while a pull is running."""
    os.makedirs(config.get().data_dir, exist_ok=True)
    with open(_status_path() + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = _read_status()
        status.setdefault(_label(host, kind), {}).update(fields, host=host, kind=kind)
        _write_status(status)


def _read_status():
    try:
        with open(_status_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _write_status(status):
    tmp = _status_path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(status, fh, indent=1, sort_keys=True)
    os.replace(tmp, _status_path())


def stale(now=None):
    """Sources whose last good pull is older than their limit: [(label, days since, last error)]."""
    now = now or dt.datetime.now(dt.UTC)
    out = []
    for label, e in sorted(_read_status().items()):
        limit = STALE_DAYS_OPTIONAL if e.get("optional") else STALE_DAYS
        last = e.get("last_ok")
        days = (now - dt.datetime.fromisoformat(last)).total_seconds() / 86400 if last else None
        if days is None or days > limit:
            out.append((label, days, e.get("last_error")))
    return out
