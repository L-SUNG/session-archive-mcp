"""Classification groups for archived conversations.

A group has a name, a description and keywords (term + what it means). Sessions are assigned to
groups per record, and an assignment counts for the record's whole conversation family (the fork
copies merged by storage.session_records), so new forks inherit it. Groups themselves are created
only from the settings page; MCP clients may propose one (with sessions to assign) for approval.
Every change by any actor is written to group_changes so the settings page can show and undo it.
"""
import json
import sqlite3
import re
from datetime import datetime, timezone

import storage

ACTORS = ("web", "claude", "gpt", "mcp")
SNIPPET = 90
REVERSIBLE = {"keyword_add", "keyword_update", "keyword_remove", "assign", "unassign"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(term):
    return " ".join(str(term).casefold().split())


def clean(text, limit):
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    return text[:limit]


def log(db, actor, action, group_id=None, group_name=None, sid=None, **detail):
    db.execute("""INSERT INTO group_changes(at,actor,action,group_id,group_name,sid,detail)
                  VALUES(?,?,?,?,?,?,?)""",
               (now(), actor, action, group_id, group_name, sid, json.dumps(detail, ensure_ascii=False)))


def group_row(db, group_id):
    row = db.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if not row:
        raise ValueError(f"그룹 {group_id}을(를) 찾을 수 없습니다.")
    return row


def family_ids(db, sid):
    rows = db.execute("""SELECT s.id FROM session_records cur JOIN session_records s
                         ON s.repo=cur.repo AND s.family=cur.family WHERE cur.id=?""", (sid,)).fetchall()
    if not rows:
        raise ValueError(f"세션 {sid}을(를) 찾을 수 없습니다.")
    return [r[0] for r in rows]


def family_groups(db):
    """{(repo, family): {group_id, ...}} for every assigned conversation."""
    result = {}
    for row in db.execute("""SELECT s.repo,s.family,sg.group_id FROM session_groups sg
                             JOIN session_records s ON s.id=sg.sid"""):
        result.setdefault((row["repo"], row["family"]), set()).add(row["group_id"])
    return result


# ---------------------------------------------------------------- read

def list_groups(include_proposals=True):
    with storage.connect(True) as db:
        counts = {}
        for groups_of in family_groups(db).values():
            for gid in groups_of:
                counts[gid] = counts.get(gid, 0) + 1
        keywords = {}
        for k in db.execute("SELECT * FROM group_keywords ORDER BY lower(term)"):
            keywords.setdefault(k["group_id"], []).append(
                dict(term=k["term"], note=k["note"], source=k["source"], updated=k["updated"]))
        groups = [dict(id=g["id"], name=g["name"], description=g["description"], updated=g["updated"],
                       conversations=counts.get(g["id"], 0), keywords=keywords.get(g["id"], []))
                  for g in db.execute("SELECT * FROM groups ORDER BY lower(name)")]
        total = db.execute("""SELECT count(*) FROM (SELECT DISTINCT repo,family FROM session_records s
                              WHERE EXISTS(SELECT 1 FROM messages WHERE sid=s.id))""").fetchone()[0]
        assigned = len(family_groups(db))
        result = dict(groups=groups, conversations=total, unclassified=max(0, total - assigned))
        if include_proposals:
            result["pending_proposals"] = proposals(db=db)
        return result


def find_groups(query):
    """Score groups against a query by name, description, keyword terms and keyword notes."""
    q = norm(query)
    if not q:
        return []
    tokens = [t for t in re.split(r"\s+", q) if t]
    found = []
    for g in list_groups(include_proposals=False)["groups"]:
        score, reasons = 0, []
        name = norm(g["name"])
        if name == q:
            score += 100; reasons.append("그룹 이름 일치")
        elif q in name or (len(name) >= 2 and name in q):
            score += 60; reasons.append("그룹 이름 포함")
        if q in norm(g["description"]):
            score += 25; reasons.append("그룹 설명")
        for k in g["keywords"]:
            term, note = norm(k["term"]), norm(k["note"])
            if term == q:
                score += 90; reasons.append(f"키워드 '{k['term']}'")
            elif (q in term) or (len(term) >= 2 and term in q) or any(t == term for t in tokens):
                score += 50; reasons.append(f"키워드 '{k['term']}' 부분 일치")
            elif note and (q in note or any(len(t) >= 2 and t in note for t in tokens)):
                score += 30; reasons.append(f"키워드 '{k['term']}'의 뜻")
        if score:
            found.append(dict(g, score=score, reasons=reasons))
    return sorted(found, key=lambda g: (-g["score"], g["name"]))


def session_groups(sid):
    with storage.connect(True) as db:
        ids = family_ids(db, sid)
        marks = ",".join("?" * len(ids))
        return [dict(r) for r in db.execute(f"""SELECT DISTINCT g.id,g.name FROM session_groups sg
                    JOIN groups g ON g.id=sg.group_id WHERE sg.sid IN ({marks}) ORDER BY lower(g.name)""", ids)]


def changes(limit=50):
    with storage.connect(True) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM group_changes ORDER BY id DESC LIMIT ?", (limit,))]
    for r in rows:
        r["detail"] = json.loads(r["detail"] or "{}")
        r["reversible"] = r["action"] in REVERSIBLE and not r["reverted"]
    return rows


# ---------------------------------------------------------------- groups (web only)

def create_group(name, description="", actor="web", db=None):
    name, description = clean(name, 60), clean(description, 300)
    if not name:
        raise ValueError("그룹 이름을 입력하세요.")
    def run(db):
        if db.execute("SELECT 1 FROM groups WHERE name=?", (name,)).fetchone():
            raise ValueError(f"'{name}' 그룹이 이미 있습니다.")
        stamp = now()
        gid = db.execute("INSERT INTO groups(name,description,created,updated) VALUES(?,?,?,?)",
                         (name, description, stamp, stamp)).lastrowid
        log(db, actor, "group_create", gid, name, description=description)
        return gid
    if db is not None:
        return run(db)
    with storage.connect() as db:
        return run(db)


def update_group(group_id, name, description, actor="web"):
    name, description = clean(name, 60), clean(description, 300)
    if not name:
        raise ValueError("그룹 이름을 입력하세요.")
    with storage.connect() as db:
        old = group_row(db, group_id)
        if db.execute("SELECT 1 FROM groups WHERE name=? AND id<>?", (name, group_id)).fetchone():
            raise ValueError(f"'{name}' 그룹이 이미 있습니다.")
        db.execute("UPDATE groups SET name=?,description=?,updated=? WHERE id=?", (name, description, now(), group_id))
        log(db, actor, "group_update", group_id, name, before=dict(name=old["name"], description=old["description"]))


def delete_group(group_id, actor="web"):
    with storage.connect() as db:
        old = group_row(db, group_id)
        sids = [r[0] for r in db.execute("SELECT sid FROM session_groups WHERE group_id=?", (group_id,))]
        terms = [dict(term=r["term"], note=r["note"]) for r in db.execute(
            "SELECT term,note FROM group_keywords WHERE group_id=?", (group_id,))]
        db.execute("DELETE FROM groups WHERE id=?", (group_id,))
        log(db, actor, "group_delete", group_id, old["name"], sessions=sids, keywords=terms)


# ---------------------------------------------------------------- keywords (web + MCP)

def edit_keywords(group_id, add=(), update=(), remove=(), actor="mcp"):
    """add: [{term, note}] (upsert); update: [{term, new_term?, note?}]; remove: [term]."""
    result = dict(added=[], updated=[], removed=[], skipped=[])
    with storage.connect() as db:
        g = group_row(db, group_id)
        stamp = now()
        for item in add or ():
            item = item if isinstance(item, dict) else {"term": item}
            term, note = clean(item.get("term"), 80), clean(item.get("note"), 200)
            if not term:
                continue
            old = db.execute("SELECT * FROM group_keywords WHERE group_id=? AND norm=?", (group_id, norm(term))).fetchone()
            if old:
                if note and note != old["note"]:
                    db.execute("UPDATE group_keywords SET note=?,source=?,updated=? WHERE id=?", (note, actor, stamp, old["id"]))
                    log(db, actor, "keyword_update", group_id, g["name"], term=old["term"],
                        before=dict(term=old["term"], note=old["note"]), after=dict(term=old["term"], note=note))
                    result["updated"].append(old["term"])
                else:
                    result["skipped"].append(term)
                continue
            db.execute("""INSERT INTO group_keywords(group_id,term,norm,note,source,updated)
                          VALUES(?,?,?,?,?,?)""", (group_id, term, norm(term), note, actor, stamp))
            log(db, actor, "keyword_add", group_id, g["name"], term=term, note=note)
            result["added"].append(term)
        for item in update or ():
            old = db.execute("SELECT * FROM group_keywords WHERE group_id=? AND norm=?",
                             (group_id, norm(item.get("term", "")))).fetchone()
            if not old:
                result["skipped"].append(item.get("term"))
                continue
            term = clean(item.get("new_term") or old["term"], 80)
            note = clean(item["note"], 200) if "note" in item else old["note"]
            if norm(term) != old["norm"] and db.execute(
                    "SELECT 1 FROM group_keywords WHERE group_id=? AND norm=?", (group_id, norm(term))).fetchone():
                result["skipped"].append(item.get("term"))
                continue
            db.execute("UPDATE group_keywords SET term=?,norm=?,note=?,source=?,updated=? WHERE id=?",
                       (term, norm(term), note, actor, stamp, old["id"]))
            log(db, actor, "keyword_update", group_id, g["name"], term=term,
                before=dict(term=old["term"], note=old["note"]), after=dict(term=term, note=note))
            result["updated"].append(term)
        for term in remove or ():
            old = db.execute("SELECT * FROM group_keywords WHERE group_id=? AND norm=?", (group_id, norm(term))).fetchone()
            if not old:
                result["skipped"].append(term)
                continue
            db.execute("DELETE FROM group_keywords WHERE id=?", (old["id"],))
            log(db, actor, "keyword_remove", group_id, g["name"], term=old["term"], note=old["note"])
            result["removed"].append(old["term"])
        if any(result[k] for k in ("added", "updated", "removed")):
            db.execute("UPDATE groups SET updated=? WHERE id=?", (stamp, group_id))
    return result


# ---------------------------------------------------------------- assignments (web + MCP)

def _assign(db, sid, group_ids, actor):
    added = []
    ids = family_ids(db, sid)
    marks = ",".join("?" * len(ids))
    for gid in group_ids:
        g = group_row(db, gid)
        if db.execute(f"SELECT 1 FROM session_groups WHERE group_id=? AND sid IN ({marks})", (gid, *ids)).fetchone():
            continue
        db.execute("INSERT INTO session_groups(sid,group_id,source,created) VALUES(?,?,?,?)", (sid, gid, actor, now()))
        log(db, actor, "assign", gid, g["name"], sid)
        added.append(gid)
    return added


def _unassign(db, sid, group_ids, actor):
    removed = []
    ids = family_ids(db, sid)
    marks = ",".join("?" * len(ids))
    for gid in group_ids:
        g = group_row(db, gid)
        rows = db.execute(f"SELECT sid FROM session_groups WHERE group_id=? AND sid IN ({marks})", (gid, *ids)).fetchall()
        if not rows:
            continue
        db.execute(f"DELETE FROM session_groups WHERE group_id=? AND sid IN ({marks})", (gid, *ids))
        log(db, actor, "unassign", gid, g["name"], sid, records=[r[0] for r in rows])
        removed.append(gid)
    return removed


def set_session_groups(sid, add=(), remove=(), actor="mcp"):
    with storage.connect() as db:
        removed = _unassign(db, sid, remove or (), actor)
        added = _assign(db, sid, add or (), actor)
    return dict(added=added, removed=removed, groups=session_groups(sid))


def replace_session_groups(sid, group_ids, actor="web"):
    current = {g["id"] for g in session_groups(sid)}
    wanted = set(group_ids)
    return set_session_groups(sid, add=sorted(wanted - current), remove=sorted(current - wanted), actor=actor)


# ---------------------------------------------------------------- proposals

def propose_group(name, description="", keywords=(), session_ids=(), reason="", actor="mcp"):
    """Create (or extend, when one with the same name is pending) a group proposal."""
    name = clean(name, 60)
    if not name:
        raise ValueError("그룹 이름을 입력하세요.")
    keywords = [dict(term=clean(k.get("term") if isinstance(k, dict) else k, 80),
                     note=clean(k.get("note") if isinstance(k, dict) else "", 200)) for k in keywords or ()]
    keywords = [k for k in keywords if k["term"]]
    with storage.connect() as db:
        existing = db.execute("SELECT id,name FROM groups WHERE name=?", (name,)).fetchone()
        if existing:
            raise ValueError(f"'{existing['name']}' 그룹(id {existing['id']})이 이미 있습니다. "
                             "set_session_groups와 edit_group_keywords를 사용하세요.")
        for sid in session_ids or ():
            family_ids(db, sid)
        row = db.execute("SELECT * FROM group_proposals WHERE status='pending' AND name=? COLLATE NOCASE",
                         (name,)).fetchone()
        if row:
            pid = row["id"]
            merged = {norm(k["term"]): k for k in json.loads(row["keywords"] or "[]")}
            for k in keywords:
                merged.setdefault(norm(k["term"]), k)
            db.execute("UPDATE group_proposals SET description=?,keywords=?,reason=? WHERE id=?",
                       (clean(description, 300) or row["description"], json.dumps(list(merged.values()), ensure_ascii=False),
                        clean(reason, 500) or row["reason"], pid))
        else:
            pid = db.execute("""INSERT INTO group_proposals(name,description,keywords,reason,actor,created)
                                VALUES(?,?,?,?,?,?)""",
                             (name, clean(description, 300), json.dumps(keywords, ensure_ascii=False),
                              clean(reason, 500), actor, now())).lastrowid
        for sid in session_ids or ():
            db.execute("INSERT OR IGNORE INTO proposal_sessions VALUES(?,?)", (pid, sid))
        log(db, actor, "proposal_create", None, name, sessions=list(session_ids or ()), proposal=pid)
    return proposal(pid)


def proposals(status="pending", db=None):
    def run(db):
        rows = db.execute("SELECT * FROM group_proposals WHERE status=? ORDER BY id DESC", (status,)).fetchall()
        result = []
        for p in rows:
            sessions = [dict(r) for r in db.execute("""SELECT s.id,s.title,s.updated,r.app FROM proposal_sessions ps
                        JOIN sessions s ON s.id=ps.sid JOIN repos r ON r.id=s.repo WHERE ps.proposal_id=?
                        ORDER BY s.updated DESC""", (p["id"],))]
            result.append(dict(id=p["id"], name=p["name"], description=p["description"],
                               keywords=json.loads(p["keywords"] or "[]"), reason=p["reason"],
                               actor=p["actor"], created=p["created"], status=p["status"], sessions=sessions))
        return result
    if db is not None:
        return run(db)
    with storage.connect(True) as db:
        return run(db)


def proposal(pid):
    with storage.connect(True) as db:
        row = db.execute("SELECT status FROM group_proposals WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("제안을 찾을 수 없습니다.")
        return next(p for p in proposals(row["status"], db) if p["id"] == pid)


def approve_proposal(pid, name, description, session_ids, keyword_terms, actor="web"):
    """Create the group from a pending proposal with the sessions and keywords the user kept."""
    p = proposal(pid)
    if p["status"] != "pending":
        raise ValueError("이미 처리된 제안입니다.")
    kept = {norm(t) for t in keyword_terms}
    allowed = {s["id"] for s in p["sessions"]}
    with storage.connect() as db:
        gid = create_group(name or p["name"], description, actor, db=db)
        group_name = group_row(db, gid)["name"]
        stamp = now()
        for k in p["keywords"]:
            if norm(k["term"]) in kept:
                db.execute("""INSERT OR IGNORE INTO group_keywords(group_id,term,norm,note,source,updated)
                              VALUES(?,?,?,?,?,?)""", (gid, k["term"], norm(k["term"]), k.get("note", ""), p["actor"], stamp))
        for sid in session_ids:
            if sid in allowed:
                _assign(db, sid, [gid], actor)
        db.execute("UPDATE group_proposals SET status='approved',decided=?,group_id=? WHERE id=?", (stamp, gid, pid))
        log(db, actor, "proposal_approve", gid, group_name, proposal=pid,
            sessions=[s for s in session_ids if s in allowed])
    return gid


def reject_proposal(pid, actor="web"):
    with storage.connect() as db:
        row = db.execute("SELECT * FROM group_proposals WHERE id=? AND status='pending'", (pid,)).fetchone()
        if not row:
            raise ValueError("이미 처리된 제안입니다.")
        db.execute("UPDATE group_proposals SET status='rejected',decided=? WHERE id=?", (now(), pid))
        log(db, actor, "proposal_reject", None, row["name"], proposal=pid)


# ---------------------------------------------------------------- undo

def revert_change(change_id, actor="web"):
    with storage.connect() as db:
        c = db.execute("SELECT * FROM group_changes WHERE id=?", (change_id,)).fetchone()
        if not c or c["action"] not in REVERSIBLE or c["reverted"]:
            raise ValueError("되돌릴 수 없는 변경입니다.")
        if not db.execute("SELECT 1 FROM groups WHERE id=?", (c["group_id"],)).fetchone():
            raise ValueError("그룹이 삭제되어 되돌릴 수 없습니다.")
        d = json.loads(c["detail"] or "{}")
        gid = c["group_id"]
        if c["action"] == "keyword_add":
            db.execute("DELETE FROM group_keywords WHERE group_id=? AND norm=?", (gid, norm(d["term"])))
        elif c["action"] == "keyword_remove":
            db.execute("""INSERT OR IGNORE INTO group_keywords(group_id,term,norm,note,source,updated)
                          VALUES(?,?,?,?,?,?)""", (gid, d["term"], norm(d["term"]), d.get("note", ""), actor, now()))
        elif c["action"] == "keyword_update":
            db.execute("UPDATE group_keywords SET term=?,norm=?,note=?,source=?,updated=? WHERE group_id=? AND norm=?",
                       (d["before"]["term"], norm(d["before"]["term"]), d["before"]["note"], actor, now(),
                        gid, norm(d["after"]["term"])))
        elif c["action"] == "assign":
            _unassign(db, c["sid"], [gid], actor)
        elif c["action"] == "unassign":
            _assign(db, c["sid"], [gid], actor)
        db.execute("UPDATE group_changes SET reverted=? WHERE id=?", (now(), change_id))
        log(db, actor, "revert", gid, c["group_name"], c["sid"], change=change_id, reverted_action=c["action"])


# ---------------------------------------------------------------- search

def snippet(body, needle):
    text = " ".join(body.split())
    at = text.casefold().find(needle)
    if at < 0:
        return text[:SNIPPET * 2]
    start, end = max(0, at - SNIPPET), min(len(text), at + len(needle) + SNIPPET)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def message_matches(db, query):
    """Return rowid -> BM25 (smaller is better), including legacy substring matches."""
    if not query:
        return {}
    def quoted(text):
        return '"' + text.replace('"', '""') + '"'

    # Raw MATCH operators are never taken from user input. Very short substrings
    # cannot use trigram MATCH; long or NUL-containing strings use the literal path.
    indexable = len(query) <= 512 and "\0" not in query
    if indexable and len(query) >= 3:
        literal = db.execute("SELECT rowid FROM message_literals WHERE message_literals MATCH ?",
                             (quoted(query),))
    else:
        literal = db.execute("SELECT id FROM messages WHERE instr(lower(body),lower(?))>0", (query,))
    scores = {row[0]: 0.0 for row in literal}
    words = list(dict.fromkeys(query.split()))
    if not indexable or len(words) > 32:
        return scores
    # Punctuation inside an identifier must match literally (3-5 is different from 3/5).
    # Apply the same constraint when an identifier is one part of a multi-term query.
    identifiers = [w for w in words if not w.isalnum()]
    expression = " AND ".join(quoted(w) + ("*" if re.fullmatch(r"[가-힣]{2,}", w) else "") for w in words)
    checks = "".join(" AND instr(lower(body),lower(?))>0" for w in identifiers)
    rows = db.execute("SELECT rowid,rank FROM message_terms WHERE message_terms MATCH ?" + checks,
                      (expression, *identifiers))
    scores.update(rows)
    # Korean morphemes (Kiwi): "냉각기를 적재한" finds "냉각기의 … 적재했다". When the analyzer is
    # available its BM25 ranks the message; word-index and literal-only matches stay in with their scores.
    tokens = list(dict.fromkeys(storage.morphs(query, query=True) or []))
    if tokens and len(tokens) <= 32:
        expression = " AND ".join(quoted(t) for t in tokens)
        checks = "".join(" AND instr(lower(m.body),lower(?))>0" for w in identifiers)
        try:
            scores.update(db.execute("""SELECT f.rowid,f.rank FROM message_morphs f JOIN messages m ON m.id=f.rowid
                                        WHERE message_morphs MATCH ?""" + checks, (expression, *identifiers)))
        except sqlite3.OperationalError:  # archive not upgraded yet (no morpheme index)
            pass
    return scores


def search(query="", repo=None, group_ids=None, include_ungrouped=True, unclassified=False,
           offset=0, limit=30, hits=3):
    """Conversations ranked for a query.

    tier 1: in a group that the query matches by name/keyword (find_groups), text match optional
    tier 2: in some group and the title or text contains the query
    tier 3: unclassified and the title or text contains the query
    Inside a tier, prefer exact/partial titles, then matching text ranked by the best message BM25.
    With an empty query everything is listed by recency. group_ids limits to those groups (plus
    unclassified matches at the end when include_ungrouped); unclassified=True lists only those.
    """
    q = (query or "").strip()
    needle = q.casefold()
    matched = {g["id"]: g for g in find_groups(q)} if q else {}
    wanted = set(group_ids or ())
    with storage.connect(True) as db:
        db.execute("BEGIN")
        scores = message_matches(db, q)
        query_morphs = list(dict.fromkeys(storage.morphs(q, query=True) or [])) if q else []
        terms = [w for w in [needle, *needle.split(), *query_morphs] if w] if q else []
        best_by_family = {}
        if scores:
            for row in db.execute("""SELECT m.id,s.repo,s.family FROM json_each(?) hit
                    JOIN messages m ON m.id=hit.value JOIN session_records s ON s.id=m.sid
                    WHERE (? IS NULL OR s.repo=?)""", (json.dumps(list(scores)), repo, repo)):
                key = (row["repo"], row["family"])
                best_by_family[key] = min(best_by_family.get(key, 0.0), scores[row["id"]])
        names = {r["id"]: r["name"] for r in db.execute("SELECT id,name FROM groups")}
        assigned = family_groups(db)
        rows = db.execute("""WITH ranked AS (
                SELECT s.*,row_number() OVER (PARTITION BY repo,family ORDER BY branch,updated DESC,id DESC) AS rn,
                       count(*) OVER family_rows AS record_count,max(updated) OVER family_rows AS last_update,
                       max(?='' OR instr(lower(title),lower(?))>0) OVER family_rows AS title_match
                FROM session_records s WHERE (? IS NULL OR repo=?) AND EXISTS(SELECT 1 FROM messages WHERE sid=s.id)
                WINDOW family_rows AS (PARTITION BY repo,family))
                SELECT s.id,s.repo,s.family,s.title,s.last_update AS updated,s.record_count,s.title_match,r.pc,r.app
                FROM ranked s JOIN repos r ON r.id=s.repo WHERE rn=1""",
                          (q, q, repo, repo)).fetchall()
    results = []
    for r in rows:
        family = (r["repo"], r["family"])
        gids = assigned.get(family, set())
        text_match = bool(r["title_match"] or family in best_by_family)
        if unclassified and gids:
            continue
        if wanted and not (gids & wanted) and not (include_ungrouped and not gids and q):
            continue
        if not q:
            tier = None
        elif gids & matched.keys():
            tier = 1
        elif text_match and gids:
            tier = 2
        elif text_match:
            tier = 3
        else:
            continue
        if wanted and not gids and tier != 3:
            continue
        results.append(dict(id=r["id"], title=r["title"], updated=r["updated"], record_count=r["record_count"],
                            pc=r["pc"], app=r["app"], tier=tier, text_match=text_match,
                            bm25=best_by_family.get(family),
                            groups=[dict(id=g, name=names[g]) for g in sorted(gids, key=lambda g: names[g].casefold())],
                            matched_groups=sorted(gids & matched.keys())))
    results.sort(key=lambda x: (x["updated"] or "", x["id"]), reverse=True)  # newest first
    if q:  # stable sort keeps recency inside each rank
        # Inside a tier: exact title, then title containing the query, then text containing it
        # (a group match alone pulls in every conversation of the group, relevant or not), then group score.
        results.sort(key=lambda x: (x["tier"], (x["title"] or "").casefold() != needle,
                                    needle not in (x["title"] or "").casefold(), not x["text_match"],
                                    x["bm25"] or 0.0,
                                    -max((matched[g]["score"] for g in x["matched_groups"]), default=0)))
    start = max(0, offset)
    page = results[start:] if limit is None else results[start:start + min(100, max(1, limit))]  # None: all (web list)
    if q and hits:
        for item in page:
            if item["bm25"] is None:
                item.update(hit_count=0, hits=[])
            else:
                item.update(_hits(item["id"], needle, hits, scores, terms))
    return dict(total=len(results), results=page, terms=list(dict.fromkeys(terms)), morphs=query_morphs,
                matched_groups=[dict(id=g["id"], name=g["name"], score=g["score"], reasons=g["reasons"])
                                for g in matched.values()])


def _hits(sid, needle, limit, scores, terms=None):
    timeline = storage.conversation_timeline(sid)["messages"]
    found = [(i, m) for i, m in enumerate(timeline) if m["id"] in scores]
    found.sort(key=lambda pair: scores[pair[1]["id"]])
    def excerpt(body):
        folded = body.casefold()
        # the whole query, then its words, then its morphemes (a stem like 적재 inside 적재했다)
        term = next((w for w in (terms or [needle, *needle.split()]) if w in folded), needle)
        return snippet(body, term)
    return dict(hit_count=len(found), hits=[dict(message_id=m["id"], timeline_offset=i, role=m["role"], stamp=m["stamp"],
                                                 snippet=excerpt(m["body"])) for i, m in found[:limit]])
