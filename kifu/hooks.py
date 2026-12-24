"""Claude Code hooks: `kifu hook session-start`, `kifu hook prompt-submit` and `kifu hook session-end`.

Both read the hook's JSON from stdin and must never get in the way of a session: they import only the standard
library and kifu's light modules, finish in well under a second, and on any error exit quietly.

session-start  shows the open ideas of the project the session starts in, to the user and to Claude.
prompt-submit  asks the service whether the prompt resembles an earlier idea, and passes candidates to Claude
               (see dejavu.py). Without a running service it does nothing: embedding here would be too slow.
session-end    queues the finished session, so kifu analyzes it minutes later instead of on the next manual run.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import urllib.request

from . import config, db
from .extract import area_of, project_name

TOP = 3


def _read_stdin():
    try:
        return json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        return {}


def open_ideas_for(con, cwd, top=TOP):
    """Unfinished, unmarked ideas whose project is the one cwd belongs to: the `top` with most aji, then one of the
    others, flagged `back`. The score alone would show the same few every time and never the rest."""
    project = project_name(cwd)
    if project in ("~", "?") or project.startswith("/"):
        return project, []
    area = area_of(project)
    rows = con.execute("""SELECT l.anchor, COALESCE(m.title, l.title) AS title, l.status, l.loose_ends, l.last_ts,
                          l.score, c.settled,
                          EXISTS (SELECT 1 FROM threads t WHERE t.line_id=l.id AND COALESCE(t.kind, '') != 'personal')
                            AS work
                          FROM lines l LEFT JOIN checks c ON c.anchor=l.anchor LEFT JOIN marks m ON m.anchor=l.anchor
                          WHERE m.state IS NULL AND (l.score > 0 OR l.status != 'dropped')
                          AND EXISTS (SELECT 1 FROM json_each(l.areas) WHERE json_each.value=?)
                          ORDER BY l.score DESC""", (area,)).fetchall()
    ideas, others = [], []
    for r in rows:
        loose = json.loads(r["loose_ends"] or "[]")
        settled = json.loads(r["settled"] or "[]")
        if loose and len(settled) == len(loose):
            continue            # looks done according to git
        still_open = [x for i, x in enumerate(loose, 1) if i not in settled]
        idea = {"anchor": r["anchor"], "title": r["title"], "status": r["status"], "loose": still_open,
                "last": r["last_ts"][:10], "back": False}
        if r["score"] > 0 and len(ideas) < top:
            ideas.append(idea)
        elif r["work"] and (r["score"] > 0 or still_open):
            others.append(idea)
    if others:
        ideas.append({**_whose_turn(others), "back": True})
    return area, ideas


def _whose_turn(ideas):
    """The idea that was brought back longest ago, or never; among those, the oldest. So each one gets its turn."""
    shown = _brought_back()
    return min(ideas, key=lambda i: (shown.get(i["anchor"], ""), i["last"]))


def _brought_back_path():
    return os.path.join(config.get().data_dir, "brought_back.json")


def _brought_back():
    try:
        with open(_brought_back_path()) as fh:
            shown = json.load(fh)
        return shown if isinstance(shown, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember_brought_back(anchor):
    """A file, not the database: a starting session must not wait for a running analysis to release its lock."""
    path = _brought_back_path()
    tmp = f"{path}.{os.getpid()}"
    try:
        with open(tmp, "w") as fh:
            json.dump({**_brought_back(), anchor: dt.datetime.now(dt.UTC).isoformat()}, fh)
        os.replace(tmp, path)
    except OSError:
        pass                            # it comes back once more, which is better than no ideas at all


def session_start(payload):
    if payload.get("source") not in (None, "startup"):
        return None
    cwd = payload.get("cwd") or os.getcwd()
    if not os.path.exists(config.get().db_path):
        return None
    con = db.connect()
    area, ideas = open_ideas_for(con, cwd)
    if not ideas:
        return None
    best = [i for i in ideas if not i["back"]]
    back = next((i for i in ideas if i["back"]), None)
    user_lines = [f"kifu: {len(best)} open idea{'s' if len(best) > 1 else ''} in {area}"] if best else [f"kifu: {area}"]
    context = [f"kifu found these open ideas from earlier sessions in {area} (the user may want to pick one up; "
               f"do not start on them unasked). Details: the kifu_idea / kifu_brief tools, or `kifu brief <anchor>`."]
    for i in best:
        first = f" — next: {i['loose'][0]}" if i["loose"] else ""
        user_lines.append(f"  • {i['title']} ({i['status']}, since {i['last']}){first}")
        context.append(f"- {i['title']} [{i['status']}, anchor {i['anchor']}]"
                       + "".join(f"\n  - {x}" for x in i["loose"][:4]))
    if back:
        left = f" — still open: {back['loose'][0]}" if back["loose"] else ""
        user_lines.append(f"  ↩ from {back['last']}: {back['title']} ({back['status']}){left}")
        context.append(f"An older one, brought back so it is not forgotten:\n- {back['title']} [{back['status']}, "
                       f"last {back['last']}, anchor {back['anchor']}]" + "".join(f"\n  - {x}" for x in back["loose"][:4]))
        _remember_brought_back(back["anchor"])
    return {"systemMessage": "\n".join(user_lines),
            "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n".join(context)}}


DEJAVU_TIMEOUT = 1.5


def _post(path, body, timeout):
    url = f"http://127.0.0.1:{config.get().server_port}{path}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def prompt_submit(payload):
    prompt = (payload.get("prompt") or "").strip()
    if len(prompt) < 25 or prompt.startswith(("/", "<", "[SYSTEM", "[IMPORTANT")):
        return None                     # commands and injected notifications; the service would skip them too
    try:
        out = _post("/api/dejavu", {"prompt": prompt, "session_id": payload.get("session_id")}, DEJAVU_TIMEOUT)
    except (OSError, ValueError):
        return None
    if not out.get("context"):
        return None
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": out["context"]}}


def queue_path():
    return os.path.join(config.get().data_dir, "queue.jsonl")


@contextlib.contextmanager
def queue_lock():
    """Held while the queue is appended to or shortened, so no entry is lost in between."""
    os.makedirs(config.get().data_dir, exist_ok=True)
    with open(queue_path() + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def session_end(payload):
    """Queue the session for analysis, unless another machine collects this one's sessions."""
    if config.get().push_to:
        return None
    transcript = payload.get("transcript_path")
    if transcript and not os.path.exists(os.path.expanduser(transcript)):
        return None                     # `claude -p --no-session-persistence`: nothing was kept to analyze
    enqueue({"session_id": payload.get("session_id"), "transcript": transcript,
             "reason": payload.get("reason"), "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")})
    return None


def enqueue(entry):
    """Queue new work; wake the service, or start a detached drain when there is no service."""
    cfg = config.get()
    with queue_lock(), open(queue_path(), "a") as fh:
        fh.write(json.dumps(entry) + "\n")
    url = f"http://127.0.0.1:{cfg.server_port}/api/queue"
    try:
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=0.5):
            return                      # the service drains the queue
    except OSError:
        pass
    _detached("drain", "a")


def _detached(command, mode):
    """Run a kifu command that outlives this hook, with its output in <command>.log."""
    cfg = config.get()
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, f"{command}.log"), mode) as log:
        subprocess.Popen([sys.executable, "-m", "kifu", command], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, env={**os.environ, **({"KIFU_CONFIG": cfg.path} if cfg.path else {})})


def main(argv):
    event = argv[0] if argv else ""
    payload = _read_stdin()
    try:
        handler = {"session-start": session_start, "prompt-submit": prompt_submit, "session-end": session_end}[event]
    except KeyError:
        print(f"kifu hook: unknown event {event!r} (session-start, prompt-submit, session-end)", file=sys.stderr)
        return 0
    try:
        if event != "prompt-submit" and config.get().push_to:
            _detached("push", "w")      # at the start too: it delivers what an offline machine kept back
        out = handler(payload)
    except Exception as exc:  # a hook must never break a session
        print(f"kifu hook {event}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out))
    return 0
