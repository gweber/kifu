"""kifu push / receive with the real rsync; only ssh is replaced, by a script that runs the forced command."""
import http.server
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading

import pytest

from kifu import config, db, drain, extract, hooks, push, sources

pytestmark = pytest.mark.skipif(not shutil.which("rsync"), reason="needs rsync")

FAKE_SSH = """#!{python}
import os, sys
args = sys.argv[1:]
while args[0].startswith("-"):
    args = args[2:]
if os.path.exists({offline!r}):
    print("ssh: connect to host collector: Operation timed out", file=sys.stderr)
    sys.exit(255)
env = dict(os.environ, KIFU_CONFIG={server!r}, SSH_ORIGINAL_COMMAND=" ".join(args[1:]))
os.execve(sys.executable, [sys.executable, "-m", "kifu", "receive", "laptop"], env)
"""


class Service(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def write_session(home, name, prompt):
    path = home / ".claude" / "projects" / "-home-ada-code-reef" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "uuid": f"u-{name}", "sessionId": name, "timestamp": "2026-02-20T10:00:00Z",
             "cwd": "/home/ada/code/reef", "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "uuid": f"a-{name}", "sessionId": name, "timestamp": "2026-02-20T10:01:00Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.fixture
def machines(tmp_path, monkeypatch):
    """A laptop (HOME, its own config) and a collector whose config knows nothing about the laptop."""
    home, data = tmp_path / "home", tmp_path / "server"
    home.mkdir()
    # A stand-in for the running service: without one, `receive` would start a real drain.
    service = http.server.HTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    server = tmp_path / "server.toml"
    server.write_text(f'data_dir = "{data}"\n[server]\nport = {service.server_port}\n[[sources]]\nhost = "collector"\npath = "{tmp_path}/none"\n')
    laptop = tmp_path / "laptop.toml"
    laptop.write_text(f'data_dir = "{tmp_path}/laptop"\npush_to = "ada@collector"\n')
    ssh, offline = tmp_path / "ssh", tmp_path / "offline"
    ssh.write_text(FAKE_SSH.format(python=sys.executable, server=str(server), offline=str(offline)))
    ssh.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", os.path.dirname(os.path.dirname(push.__file__)))
    monkeypatch.setenv("KIFU_DB", "")
    monkeypatch.setattr(sources, "SSH_OPTIONS", str(ssh))
    before = config.get()
    yield {"home": home, "server": config.load(server), "laptop": config.load(laptop), "offline": offline}
    config.set_current(before)
    service.shutdown()
    service.server_close()


def deliver(m):
    config.set_current(m["laptop"])
    lines = []
    failed = push.push("ada@collector", log=lines.append)
    config.set_current(m["server"])
    return failed, lines


def test_a_delivered_session_is_scanned_without_configuring_the_machine(machines):
    write_session(machines["home"], "s1", "chart the reef")
    (machines["home"] / ".claude/projects/-home-ada-code-reef/notes.txt").write_text("not a session")
    assert deliver(machines)[0] == []
    root = sources.archive_root("laptop")
    assert [f for _, _, files in os.walk(root) for f in files] == ["s1.jsonl"]
    assert stat.S_IMODE(os.stat(os.path.dirname(root)).st_mode) == 0o700, "other users of the collector cannot read it"
    con = db.connect(machines["server"].db_path)
    extract.scan_archive(con, log=lambda m: None)
    assert tuple(con.execute("SELECT id, host, project FROM sessions").fetchone()) == ("s1", "laptop", "reef")
    assert sources.stale() == [] and sources._read_status()["laptop"]["pushed"]


def test_only_a_delivery_with_something_new_queues_an_analysis(machines):
    path = write_session(machines["home"], "s1", "chart the reef")
    deliver(machines)
    assert drain.pending() == 1
    deliver(machines)
    assert drain.pending() == 1, "nothing changed: no analysis"
    with open(path, "a") as fh:
        fh.write(json.dumps({"type": "user", "uuid": "u2", "sessionId": "s1", "timestamp": "2026-02-20T11:00:00Z",
                             "message": {"role": "user", "content": "and the lagoon"}}) + "\n")
    deliver(machines)
    assert drain.pending() == 2


def test_an_offline_machine_delivers_later_and_the_archive_keeps_what_it_deletes(machines):
    path = write_session(machines["home"], "s1", "chart the reef")
    machines["offline"].write_text("")
    failed, lines = deliver(machines)
    assert failed == ["claude"] and "not delivered" in lines[0]
    machines["offline"].unlink()
    assert deliver(machines)[0] == []
    path.unlink()
    write_session(machines["home"], "s2", "another")
    deliver(machines)
    assert sorted(f for _, _, files in os.walk(sources.archive_root("laptop")) for f in files) == ["s1.jsonl", "s2.jsonl"]


def test_a_sqlite_history_arrives_with_its_unflushed_writes_and_only_when_changed(machines):
    path = machines["home"] / ".hermes" / "state.db"
    path.parent.mkdir()
    live = sqlite3.connect(path)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE t(x)")
    live.execute("INSERT INTO t VALUES ('still in the wal')")
    live.commit()
    assert deliver(machines) == ([], ["hermes: delivered"])
    src = next(s for s in sources.readable() if s.kind == "hermes")
    assert sources.archived(src)
    copy = sqlite3.connect(sources.source_root(src))
    assert copy.execute("SELECT x FROM t").fetchone()[0] == "still in the wal"
    assert deliver(machines) == ([], ["hermes: unchanged"])


@pytest.mark.parametrize("command", [
    None, "", "ls -la", "rsync --server --sender -logDtpre.iLsfxC . claude/", "rsync --server -rte.iLsfxC . /etc/",
    "rsync --server -rte.iLsfxC . claude/../../other/", "rsync --server -rte.iLsfxC . ../claude/",
    "rsync --server -rte.iLsfxC --delete . claude/", "rsync --server -rlte.iLsfxC . claude/",
    "rsync --server -rte.iLsfxC --log-file=/tmp/x . claude/", "rsync --server -rte.iLsfxC . claude/ codex/",
    "rsync --server -rt . claude/; id", "rsync --server -rt . 'claude", "rsync --server --daemon . claude/"])
def test_the_key_can_only_deliver(machines, command):
    config.set_current(machines["server"])
    with pytest.raises(push.Refused):
        push.receive("laptop", command)
    assert not os.path.exists(machines["server"].archive_dir)


def test_a_symlink_cannot_lead_a_delivery_out_of_the_archive(machines, tmp_path):
    secret = tmp_path / "secret.jsonl"
    secret.write_text("private")
    write_session(machines["home"], "s1", "chart the reef")
    os.symlink(secret, machines["home"] / ".claude/projects/-home-ada-code-reef/link.jsonl")
    deliver(machines)
    assert [f for _, _, files in os.walk(sources.archive_root("laptop")) for f in files] == ["s1.jsonl"]


def test_the_authorized_keys_line_allows_nothing_but_receive(machines):
    config.set_current(machines["server"])
    line = push.allow_line("laptop", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGk ada@laptop\n")
    assert line.startswith('restrict,command="') and line.endswith(' ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGk ada@laptop')
    assert shlex.split(line.split('command="')[1].split('" ssh-')[0])[-2:] == ["receive", "laptop"]
    for bad in ("-----BEGIN OPENSSH PRIVATE KEY-----", 'ssh-ed25519 AAAA x"\nssh-ed25519 BBBB', "ssh-ed25519 AAAA a\nb"):
        with pytest.raises(push.Refused):
            push.allow_line("laptop", bad)
    for host in ("../x", "a/b", "-x", ""):
        assert push.main(["receive", "--allow=ssh-ed25519 AAAA", "--", host]) == 1


def test_hooks_deliver_instead_of_analyzing_where_another_machine_collects(machines, monkeypatch):
    started = []
    monkeypatch.setattr(hooks, "_detached", lambda command, mode: started.append(command))
    monkeypatch.setattr(hooks, "_read_stdin", lambda: {"source": "startup", "cwd": "/home/ada/code/reef"})
    config.set_current(machines["laptop"])
    for event in ("session-start", "prompt-submit", "session-end"):
        assert hooks.main([event]) == 0
    assert started == ["push", "push"] and drain.pending() == 0


def test_push_needs_no_heavy_imports(machines):
    code = ("import sys\nfrom kifu.__main__ import main\ntry:\n    main(['receive', 'laptop'])\nexcept SystemExit:\n    pass\n"
            "print('HEAVY', [m for m in ('numpy', 'sklearn', 'httpx', 'fastapi') if m in sys.modules])")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert "HEAVY []" in r.stdout and "only delivers sessions" in r.stderr
