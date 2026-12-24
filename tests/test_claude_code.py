"""Claude Code integration: hooks, MCP server, briefs, installer, drain — against the demo store."""
import datetime as dt
import io
import json
import os
import subprocess
import sys

import pytest

from kifu import brief, claude_code, db, drain, hooks, mcp


def test_session_start_shows_the_projects_open_ideas(store):
    out = hooks.session_start({"source": "startup", "cwd": "/home/ada/code/tidepool"})
    assert out["systemMessage"].startswith("kifu: 2 open ideas in tidepool")
    assert "Weekend low-tide push alerts" in out["systemMessage"]
    ctx = out["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart" and "anchor " in ctx["additionalContext"]


def _add_idea(con, title, status, last, loose, score=0.0, kind="feature"):
    lid = con.execute("""INSERT INTO lines(title, project, status, first_ts, last_ts, n_sessions, score, loose_ends, areas,
                         anchor) VALUES (?, 'tidepool', ?, ?, ?, 1, ?, ?, '["tidepool"]', ?)""",
                      (title, status, last, last, score, json.dumps(loose), f"s:0:{title}")).lastrowid
    sid = con.execute("SELECT id FROM sessions WHERE project='tidepool' LIMIT 1").fetchone()[0]
    con.execute("""INSERT INTO threads(session_id, title, kind, status, first_turn, last_turn, first_ts, last_ts, quote,
                   loose_ends, line_id) VALUES (?, ?, ?, ?, 0, 0, ?, ?, '', '[]', ?)""",
                (sid, title, kind, status, last, last, lid))
    con.commit()


def _unfinished_leftovers(con):
    _add_idea(con, "Low score", "proposed", "2025-03-01T10:00:00Z", ["write it"], score=0.01)
    _add_idea(con, "Third by score", "proposed", "2025-02-01T10:00:00Z", ["try it"], score=1.0)
    _add_idea(con, "Shipped with a gap", "shipped", "2025-01-01T10:00:00Z", ["PDF version"])
    _add_idea(con, "Shipped whole", "shipped", "2024-01-01T10:00:00Z", [])
    _add_idea(con, "Dropped", "dropped", "2024-01-02T10:00:00Z", ["never mind"])
    _add_idea(con, "Private", "answered", "2024-01-03T10:00:00Z", ["call back"], kind="personal")


def test_every_unfinished_idea_gets_its_turn_when_sessions_start(store):
    _, con = store
    _unfinished_leftovers(con)

    def start():
        out = hooks.session_start({"source": "startup", "cwd": "/home/ada/code/tidepool"})
        lines = out["systemMessage"].splitlines()
        assert lines[0] == "kifu: 3 open ideas in tidepool" and len(lines) == 5
        assert lines[-1].split(": ")[1].split(" (")[0] in out["hookSpecificOutput"]["additionalContext"]
        return lines[-1]
    assert start() == "  ↩ from 2025-01-01: Shipped with a gap (shipped) — still open: PDF version"
    assert start() == "  ↩ from 2025-03-01: Low score (proposed) — still open: write it"
    assert "Shipped with a gap" in start(), "after everyone had a turn it starts over"
    con.execute("INSERT INTO marks(anchor, state) VALUES ('s:0:Shipped with a gap', 'done')")
    con.commit()
    assert "Low score" in start() and "Low score" in start()


def test_an_unwritable_or_broken_memory_of_what_was_shown_does_not_hide_ideas(store, monkeypatch):
    cfg, con = store
    _unfinished_leftovers(con)
    with open(hooks._brought_back_path(), "w") as fh:
        fh.write("[not json")
    monkeypatch.setattr(hooks.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError()))
    out = hooks.session_start({"source": "startup", "cwd": "/home/ada/code/tidepool"})
    assert "Shipped with a gap" in out["systemMessage"]


def test_forgotten_lists_everything_unfinished_oldest_first(store, capsys):
    _, con = store
    _unfinished_leftovers(con)
    ideas = mcp.call("kifu_ideas", {"scope": "all", "forgotten": True, "limit": 20})["ideas"]
    titles = [i["title"] for i in ideas]
    assert titles[:3] == ["Shipped with a gap", "Third by score", "Low score"]
    assert not {"Shipped whole", "Dropped", "Private"} & set(titles)
    assert "Shipped with a gap" not in [i["title"] for i in mcp.call("kifu_ideas", {"scope": "all", "limit": 20})["ideas"]]
    from kifu import cli
    cli.main(["ideas", "--forgotten", "--limit", "1"])
    assert "Shipped with a gap" in capsys.readouterr().out


def test_session_start_stays_quiet_where_it_has_nothing_to_say(store):
    assert hooks.session_start({"source": "resume", "cwd": "/home/ada/code/tidepool"}) is None
    assert hooks.session_start({"source": "startup", "cwd": "/home/ada/code/dotfiles"}) is None
    assert hooks.session_start({"source": "startup", "cwd": "/home/ada"}) is None


def test_the_hook_starts_fast_without_heavy_imports(store):
    cfg, _ = store
    code = ("import sys, io, json; sys.stdin = io.StringIO(json.dumps({'source': 'startup', 'cwd': '/home/ada/code/tidepool'}));"
            "from kifu.__main__ import main\ntry:\n    main(['hook', 'session-start'])\nexcept SystemExit:\n    pass\n"
            "print('HEAVY', [m for m in ('numpy', 'sklearn', 'httpx', 'fastapi') if m in sys.modules])")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "KIFU_CONFIG": cfg.path})
    assert "kifu: 2 open ideas in tidepool" in r.stdout
    assert "HEAVY []" in r.stdout, r.stdout


def test_a_broken_hook_never_breaks_the_session(store, monkeypatch, capsys):
    monkeypatch.setattr(hooks, "session_start", lambda payload: 1 / 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert hooks.main(["session-start"]) == 0
    assert capsys.readouterr().out == ""


def test_session_end_queues_and_starts_a_drain_without_a_service(store, monkeypatch, tmp_path):
    started = []
    transcript = tmp_path / "x.jsonl"
    transcript.write_text("{}")
    monkeypatch.setattr(hooks.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    hooks.session_end({"session_id": "s1", "transcript_path": str(transcript), "reason": "prompt_input_exit"})
    assert drain.pending() == 1 and started and started[0][-1] == "drain"
    hooks.session_end({"session_id": "s2", "transcript_path": str(tmp_path / "never-kept.jsonl"), "reason": "other"})
    assert drain.pending() == 1 and len(started) == 1, "a session without a transcript leaves nothing to analyze"


def test_a_drain_starts_although_sessions_never_stop_ending(store, monkeypatch):
    """A script that ends a session every minute: the two quiet minutes never come."""
    clock = {"now": 1_800_000_000.0}
    ran = []

    def end_a_session():
        at = dt.datetime.fromtimestamp(clock["now"], dt.UTC).isoformat(timespec="seconds")
        with open(hooks.queue_path(), "a") as fh:
            fh.write(json.dumps({"session_id": "s", "at": at}) + "\n")

    def sleep(seconds):
        assert seconds > 0
        clock["now"] += min(seconds, 60)
        if not ran:
            end_a_session()

    def pull(**kw):
        ran.append(clock["now"])
        raise KeyboardInterrupt          # reaching the work is all this test asks for
    end_a_session()
    monkeypatch.setattr(drain.time, "time", lambda: clock["now"])
    monkeypatch.setattr(drain.time, "sleep", sleep)
    monkeypatch.setattr(drain, "_quiet_for", lambda: 0.0)
    monkeypatch.setattr(drain.sources, "pull", pull)
    with pytest.raises(KeyboardInterrupt):
        drain.drain(log=lambda m: None)
    assert ran[0] - 1_800_000_000.0 == drain.MAX_WAIT


def test_mcp_handshake_and_tools(store, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/home/ada/code/inkwell")
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert names == ["kifu_ideas", "kifu_idea", "kifu_brief", "kifu_decisions", "kifu_why", "kifu_mark"]

    def tool(name, **args):
        r = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return r["result"]

    here = json.loads(tool("kifu_ideas")["content"][0]["text"])
    assert here["project"] == "inkwell" and [i["title"] for i in here["ideas"]] == ["Import markdown vault into inkwell"]
    everywhere = json.loads(tool("kifu_ideas", scope="all")["content"][0]["text"])
    assert everywhere["total_open"] == 6
    b = json.loads(tool("kifu_brief", idea="vault importer")["content"][0]["text"])
    assert "Resolver for [[page]] wiki links" in b["brief"]
    missing = tool("kifu_idea", anchor="nope")
    assert missing["isError"] is True
    assert mcp.handle({"jsonrpc": "2.0", "id": 9, "method": "bogus"})["error"]["code"] == -32601


def test_mcp_over_stdio(store):
    cfg, _ = store
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kifu_ideas", "arguments": {"scope": "all"}}}]
    r = subprocess.run([sys.executable, "-m", "kifu", "mcp"], input="\n".join(json.dumps(x) for x in lines) + "\n",
                       capture_output=True, text=True, timeout=60, env={**os.environ, "KIFU_CONFIG": cfg.path})
    responses = [json.loads(x) for x in r.stdout.splitlines()]
    assert [x["id"] for x in responses] == [1, 2], r.stderr
    assert json.loads(responses[1]["result"]["content"][0]["text"])["total_open"] == 6


def test_a_brief_holds_what_a_new_session_needs(store):
    _, con = store
    data = brief.collect(con)
    line = brief.find_line(data, "offline mode")
    text = brief.build(con, line, data)
    assert text.startswith("We are picking up an idea")
    assert "Banner when cached predictions are older than a week" in text
    assert "claude --resume" in text and "tidepool/web/src/sw.ts" in text
    cwd, host, local = brief.workdir(line, data)
    assert cwd == "/home/ada/code/tidepool" and local


def test_installer_adds_hooks_once_and_removes_only_its_own(monkeypatch):
    monkeypatch.setattr(claude_code, "kifu_command", lambda: ["/opt/kifu/bin/kifu"])
    foreign = {"model": "opus", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}
    installed, changes = claude_code.plan_settings(foreign)
    assert len(changes) == 3 and installed["model"] == "opus"
    start = installed["hooks"]["SessionStart"]
    assert start[0]["hooks"][0]["command"] == "echo hi"
    assert start[1] == {"matcher": "startup", "hooks": [{"type": "command", "timeout": 10,
                                                         "command": "/opt/kifu/bin/kifu hook session-start"}]}
    again, changes = claude_code.plan_settings(installed)
    assert changes == [] and again == installed
    removed, changes = claude_code.plan_settings(installed, uninstall=True)
    assert removed == foreign and len(changes) == 3


def test_drain_analyzes_queued_sessions_and_empties_the_queue(store, monkeypatch):
    cfg, con = store
    monkeypatch.setattr(drain.sources, "pull", lambda **kw: [])
    with open(hooks.queue_path(), "w") as fh:
        fh.write(json.dumps({"session_id": "x"}) + "\n")
    assert drain.drain(debounce=0, log=lambda m: None) == 1
    assert drain.pending() == 0
    assert db.connect(cfg.db_path).execute("SELECT COUNT(*) FROM lines").fetchone()[0] > 0


def test_dejavu_offers_earlier_ideas_to_claude_once_per_session(store):
    from kifu import dejavu, link
    cfg, con = store
    dejavu._seen.clear()
    t = con.execute("SELECT t.* FROM threads t JOIN lines l ON l.id=t.line_id WHERE l.title LIKE '%vault%' LIMIT 1").fetchone()
    prompt = link.thread_text(t)
    out = dejavu.check(con, prompt, "new-session")
    assert out and out["ideas"][0]["title"] == "Import markdown vault into inkwell"
    assert "most are probably NOT the same" in out["context"] and out["ideas"][0]["anchor"] in out["context"]
    again = dejavu.check(con, prompt, "new-session")
    assert again is None or all(i["anchor"] != out["ideas"][0]["anchor"] for i in again["ideas"]), "offered once"
    assert dejavu.check(con, prompt, t["session_id"]) is None or all(
        i["title"] != "Import markdown vault into inkwell" for i in dejavu.check(con, prompt, t["session_id"])["ideas"]), \
        "the session's own ideas are not déjà vu"
    assert dejavu.check(con, "go on", "other") is None and dejavu.check(con, "/compact keep the plan", "other") is None
    assert dejavu.check(con, "<task-notification> background command finished with exit code 0", "other") is None
    assert hooks.prompt_submit({"prompt": "[SYSTEM NOTIFICATION - NOT USER INPUT] a background task completed"}) is None
    cfg.dejavu_prompts = 1
    dejavu._seen.clear()
    dejavu.check(con, "something entirely different about a kitchen renovation budget", "s3")
    assert dejavu.check(con, prompt, "s3") is None, "only the first prompts of a session are checked"


def test_prompt_hook_passes_the_services_context_and_stays_quiet_without_it(store, monkeypatch):
    monkeypatch.setattr(hooks, "_post", lambda path, body, timeout: {"context": "kifu: earlier ideas…", "ideas": [{}]})
    out = hooks.prompt_submit({"prompt": "let us build the vault importer again from scratch", "session_id": "s"})
    assert out["hookSpecificOutput"] == {"hookEventName": "UserPromptSubmit", "additionalContext": "kifu: earlier ideas…"}
    assert hooks.prompt_submit({"prompt": "go on", "session_id": "s"}) is None
    monkeypatch.setattr(hooks, "_post", lambda *a: (_ for _ in ()).throw(OSError("no service")))
    assert hooks.prompt_submit({"prompt": "let us build the vault importer again from scratch"}) is None


def test_dejavu_endpoint(store):
    from fastapi.testclient import TestClient

    from kifu import api, dejavu, link
    _, con = store
    dejavu._seen.clear()
    t = con.execute("SELECT t.* FROM threads t JOIN lines l ON l.id=t.line_id WHERE l.title LIKE '%vault%' LIMIT 1").fetchone()
    client = TestClient(api.app, base_url="http://127.0.0.1:8765")
    r = client.post("/api/dejavu", json={"prompt": link.thread_text(t), "session_id": "fresh"})
    assert r.status_code == 200 and r.json()["ideas"]
    assert client.post("/api/dejavu", json={"prompt": "ok", "session_id": "fresh"}).json() == {"ideas": [], "context": None}
