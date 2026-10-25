"""Findings: what someone found out about an idea after its sessions ended, each with its evidence.

An idea in kifu is what its sessions left behind. Between sessions the world moves: a loose end gets
settled elsewhere, a page goes live, someone else solves the same problem, two ideas turn out to share a
piece. A finding is a dated note on one idea, written by a person or an agent, so the next session that
picks the idea up starts from what is true now -- the brief shows them.

Three kinds, each with evidence that can be checked:
  state   what is true now about the idea, with the file or command that shows it
  source  outside information that bears on it, with its http(s) URL
  link    a connection to another idea, with that idea's anchor

A finding without evidence is refused: an agent left alone with ideas writes manifestos, and a finding is
only worth the next session's time if it can be checked.
"""
import datetime as dt
import os
import re

KINDS = ("state", "source", "link")
MIN_TEXT = 30
URL = re.compile(r"^https?://\S+$")


class Refused(ValueError):
    pass


def _check_evidence(con, kind, evidence, anchor):
    evidence = (evidence or "").strip()
    if not evidence:
        raise Refused("a finding needs evidence: a file or command (state), a URL (source), an idea anchor (link)")
    if kind == "source" and not URL.match(evidence):
        raise Refused("a source finding's evidence is its http(s) URL")
    if kind == "link":
        other = resolve(con, evidence)
        if not other:
            raise Refused(f"no idea with anchor {evidence!r}; `kifu ideas` shows anchors")
        if other == anchor:
            raise Refused("a link joins two different ideas")
        return other
    if kind == "state" and evidence.startswith("/") and " " not in evidence and not os.path.exists(evidence):
        raise Refused(f"{evidence} does not exist; name a file that does, or the command you ran")
    return evidence


def resolve(con, key):
    """An idea's full anchor from the anchor or a unique prefix of it."""
    rows = con.execute("SELECT anchor FROM lines WHERE anchor = ? OR anchor LIKE ?", (key, key + "%")).fetchall()
    anchors = {r["anchor"] for r in rows}
    if key in anchors:
        return key
    return anchors.pop() if len(anchors) == 1 else None


def add(con, anchor, kind, text, evidence, by):
    if kind not in KINDS:
        raise Refused(f"kind is one of {', '.join(KINDS)}")
    text = " ".join((text or "").split())
    if len(text) < MIN_TEXT:
        raise Refused(f"say what you found in a sentence (at least {MIN_TEXT} characters)")
    evidence = _check_evidence(con, kind, evidence, anchor)
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    cur = con.execute("INSERT INTO findings(anchor, kind, text, evidence, by, created) VALUES (?,?,?,?,?,?)",
                      (anchor, kind, text, evidence, (by or "").strip() or "someone", now))
    con.commit()
    return cur.lastrowid


def of(con, anchor):
    """An idea's findings, oldest first; a link shows up on both of its ideas."""
    rows = con.execute("SELECT * FROM findings WHERE anchor = ? OR (kind = 'link' AND evidence = ?) ORDER BY id",
                       (anchor, anchor)).fetchall()
    return [dict(r) for r in rows]


def due(lines, con, by, days=14, quiet_days=7, now=None):
    """Open ideas worth a look by `by`: not marked, quiet for a while, no finding of theirs in `days`."""
    now = now or dt.datetime.now(dt.UTC)
    recent = {r["anchor"] for r in con.execute("SELECT anchor FROM findings WHERE by = ? AND created >= ?",
                                               (by, (now - dt.timedelta(days=days)).isoformat(timespec="seconds")))}
    out = []
    for line in lines:
        if line.get("mark") or line.get("score", 0) <= 0 or line["anchor"] in recent:
            continue
        try:
            last = dt.datetime.fromisoformat(line["last"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.UTC)
        if now - last >= dt.timedelta(days=quiet_days):
            out.append(line)
    out.sort(key=lambda l: l["score"], reverse=True)
    return out


def brief_lines(con, anchor):
    """The findings section of a brief, or []."""
    rows = of(con, anchor)
    if not rows:
        return []
    out = ["", "Found out since (dated; check before relying on it):"]
    for r in rows:
        # a link seen from the other end points back at the idea it was written on
        where = r["anchor"] if r["kind"] == "link" and r["anchor"] != anchor else r["evidence"]
        out.append(f"- {r['created'][:10]} {r['by']} ({r['kind']}): {r['text']} [{where}]")
    return out
