"""Cross-app review requests between Claude and Codex (GPT) sessions.

A requester asks a peer conversation (picked from the archive) to review something. The web server's
runner forks that conversation with the peer's CLI in read-only mode, stores the answer, and the
requester fetches it by request code. Each request runs at most once: fetching again never re-runs it,
and a run interrupted by a server restart is marked 'unknown' instead of being retried.

Read-only is enforced three ways: the CLI sandbox/permissions, an archive MCP server started with
--read-only (write and peer tools are not registered, its startup is logged with the request code), and
a check of that log after the run (read_only_verified).
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import groups
import storage

PROJECT = Path(__file__).resolve().parent
MCP_SERVER = PROJECT / "mcp_server.py"
APPS = {"Claude": "claude", "GPT": "gpt"}
STATUS_LABELS = {"queued": "대기", "running": "실행 중", "done": "완료", "failed": "실패",
                 "unknown": "결과 확인 필요", "cancelled": "취소", "awaiting": "승인 대기", "rejected": "거절",
                 "review": "경계 확인 필요"}
DAILY_LIMIT = 20
MAX_REQUEST = 8000
REPLY_PAGE = 4000
RUN_TIMEOUT = 15 * 60
READ_TOOLS = ("list_repositories", "search_sessions", "list_groups", "find_groups", "read_session", "read_message")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def setting(db, key, default):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    try:
        return int(row[0]) if row else default
    except ValueError:
        return default


# ---------------------------------------------------------------- targets

def target_info(db, sid):
    """The record to fork for a conversation: its most recently updated record, with native id and cwd."""
    rows = db.execute("""SELECT s.id,s.source,s.title,s.cwd,s.updated,r.app,t.thread FROM session_records cur
                         JOIN session_records s ON s.repo=cur.repo AND s.family=cur.family
                         JOIN repos r ON r.id=s.repo LEFT JOIN thread_ids t ON t.sid=s.id
                         WHERE cur.id=? ORDER BY s.updated DESC, s.id DESC""", (sid,)).fetchall()
    if not rows:
        raise ValueError(f"세션 {sid}을(를) 찾을 수 없습니다.")
    # Review forks made by earlier requests are answers, not the conversation itself: never fork from them.
    review_forks = {r[0] for r in db.execute("SELECT fork_native FROM peer_requests WHERE fork_native<>''")}
    for row in rows:
        native = row["thread"] if row["app"] == "GPT" else row["source"]
        if native in review_forks:
            continue
        if native and row["cwd"]:
            return dict(sid=row["id"], app=row["app"], native=native, cwd=row["cwd"], title=row["title"])
    raise ValueError("이 대화는 작업 폴더나 원본 세션 ID를 알 수 없어 요청할 수 없습니다.")


def find_peer_sessions(query, app, limit=5):
    """Candidates in the peer app for a request about `query`.

    basis 'text': the title or text contains the query; 'group': only a group keyword matched.
    recommendation: 'none' (stop), 'single' (one text match, may be sent), 'choose' (ask the user).
    """
    if app not in APPS:
        raise ValueError("app은 'Claude' 또는 'GPT'여야 합니다.")
    q = (query or "").strip()
    if not q:
        raise ValueError("찾을 내용을 입력하세요.")
    with storage.connect(True) as db:
        repos = [r["id"] for r in db.execute("SELECT id FROM repos WHERE app=?", (app,))]
    found = []
    for repo in repos:
        found += groups.search(q, repo, limit=50, hits=1)["results"]
    found = [r for r in found if r["text_match"] or r["tier"] == 1]
    found.sort(key=lambda r: (not r["text_match"], r["tier"], -(r.get("hit_count") or 0)))
    candidates = []
    with storage.connect(True) as db:
        for r in found[:max(1, min(limit, 20))]:
            try:
                target = target_info(db, r["id"])
            except ValueError:
                continue
            hit = (r.get("hits") or [{}])[0]
            candidates.append(dict(
                session_id=target["sid"], title=r["title"], app=app, groups=[g["name"] for g in r["groups"]],
                cwd=target["cwd"], updated=r["updated"], basis="text" if r["text_match"] else "group",
                hit_count=r.get("hit_count", 0), reason=hit.get("snippet") or "그룹 키워드만 일치"))
    texts = [c for c in candidates if c["basis"] == "text"]
    recommendation = "none" if not candidates else ("single" if len(candidates) == 1 and texts else "choose")
    return dict(recommendation=recommendation, candidates=candidates,
                note={"none": "적합한 세션이 없습니다. 요청하지 말고 사용자에게 알리세요.",
                      "single": "후보가 하나입니다. 사용자에게 보낼 내용을 확인받은 뒤 ask_peer로 요청하세요.",
                      "choose": "후보를 사용자에게 보여 주고 고르게 하세요. 그룹 키워드만 맞은 후보는 자동으로 보내지 마세요."}
                [recommendation])


# ---------------------------------------------------------------- requests

def create_request(session_id, request, requester_app, requester_native="", client_key=None,
                   confirmed_by_user=False):
    if not confirmed_by_user:
        raise PermissionError("세션 간 요청은 사용자가 대상과 내용을 확인한 뒤에만 보낼 수 있습니다. "
                              "확인을 받은 다음 confirmed_by_user=true로 다시 호출하세요.")
    text = (request or "").strip()
    if not text:
        raise ValueError("요청 내용을 입력하세요.")
    if len(text) > MAX_REQUEST:
        raise ValueError(f"요청은 {MAX_REQUEST:,}자 이하로 보내세요. 긴 자료는 파일 경로로 알려 주세요.")
    key = (client_key or "").strip()[:100] or None
    with storage.connect() as db:
        if key:
            old = db.execute("SELECT code FROM peer_requests WHERE requester_app=? AND client_key=?",
                             (requester_app, key)).fetchone()
            if old:
                return get_request(old["code"])
        target = target_info(db, session_id)
        if not Path(target["cwd"]).is_dir():
            raise ValueError(f"대상 대화의 작업 폴더가 없습니다: {target['cwd']}")
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        used = db.execute("SELECT count(*) FROM peer_requests WHERE created>=? AND status<>'cancelled'",
                          (since,)).fetchone()[0]
        limit = setting(db, "peer-daily-limit", DAILY_LIMIT)
        if used >= limit:
            raise PermissionError(f"최근 24시간 요청 한도({limit}건)에 도달했습니다.")
        stamp = now()
        rid = db.execute("""INSERT INTO peer_requests(created,updated,requester_app,requester_native,client_key,
                            target_sid,target_app,target_native,target_cwd,request)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""",
                         (stamp, stamp, requester_app, (requester_native or "")[:100], key, target["sid"],
                          target["app"], target["native"], target["cwd"], text)).lastrowid
        db.execute("UPDATE peer_requests SET code=? WHERE id=?", (f"REQ-{rid:06d}", rid))
    return get_request(f"REQ-{rid:06d}")


def fork_session_id(db, row):
    """Archive record of the fork the run created, once the collector has picked it up."""
    if not row["fork_native"]:
        return None
    if row["target_app"] == "GPT":
        hit = db.execute("SELECT sid FROM thread_ids WHERE thread=?", (row["fork_native"],)).fetchone()
    else:
        hit = db.execute("SELECT id FROM sessions WHERE source=?", (row["fork_native"],)).fetchone()
    return hit[0] if hit else None


def get_request(code, offset=0):
    with storage.connect(True) as db:
        row = db.execute("SELECT * FROM peer_requests WHERE code=?", ((code or "").strip().upper(),)).fetchone()
        if not row:
            raise ValueError(f"요청 {code}을(를) 찾을 수 없습니다.")
        target_title = db.execute("SELECT title FROM sessions WHERE id=?", (row["target_sid"],)).fetchone()
        fork_sid = fork_session_id(db, row)
    reply = row["reply"] or ""
    start = max(0, int(offset or 0))
    end = start + REPLY_PAGE
    result = dict(code=row["code"], status=row["status"], status_label=STATUS_LABELS.get(row["status"], row["status"]),
                  mode=row["mode"], requester_app=row["requester_app"], target_app=row["target_app"],
                  target_session_id=row["target_sid"], target_title=target_title[0] if target_title else "",
                  created=row["created"], started=row["started"], finished=row["finished"],
                  duration_seconds=round(row["duration_ms"] / 1000) if row["duration_ms"] else None,
                  request=row["request"], reply=reply[start:end], reply_characters=len(reply),
                  next_offset=end if end < len(reply) else None, error=row["error"],
                  fork_native_id=row["fork_native"] or None, fork_session_id=fork_sid,
                  read_only_verified=None if row["read_only_verified"] is None else bool(row["read_only_verified"]))
    if row["mode"] == "work":
        with storage.connect(True) as db:
            project = db.execute("SELECT name FROM projects WHERE id=?", (row["project_id"],)).fetchone()
        result.update(project=project[0] if project else "", project_id=row["project_id"], approved=row["approved"],
                      base_commit=row["base_commit"], result_commit=row["result_commit"],
                      changed_files=json.loads(row["changed"] or "[]"), outside_role=json.loads(row["violations"] or "[]"),
                      handoff_path=row["handoff_path"], approval_url=f"http://127.0.0.1:4876/requests/{row['code']}")
    if row["status"] == "awaiting":
        result["note"] = "사용자가 웹 화면에서 승인해야 실행됩니다. approval_url을 사용자에게 알려 주세요."
    elif row["status"] == "review":
        result["note"] = "맡은 경로 밖 파일이 바뀌어 멈췄습니다. 사용자가 웹 화면에서 확인해야 다음 단계로 갈 수 있습니다."
    elif row["status"] == "queued":
        result["note"] = "대기 중입니다. 웹 서버가 켜져 있으면 차례대로 실행됩니다. 나중에 같은 번호로 다시 조회하세요."
    elif row["status"] == "running":
        result["note"] = "상대 앱이 답을 만드는 중입니다. 같은 번호로 다시 조회하세요(다시 실행되지 않습니다)."
    elif row["status"] == "unknown":
        result["note"] = "실행 중에 서버가 다시 시작되어 결과를 알 수 없습니다. 자동으로 다시 실행하지 않습니다."
    if reply and result["next_offset"]:
        result["note"] = f"답이 깁니다. offset={result['next_offset']}으로 이어 읽으세요."
    return result


def full_reply(code):
    with storage.connect(True) as db:
        row = db.execute("SELECT reply FROM peer_requests WHERE code=?", (code,)).fetchone()
    return row[0] if row else ""


def list_requests(limit=50, sid=None):
    with storage.connect(True) as db:
        if sid is None:
            rows = db.execute("SELECT code FROM peer_requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            ids = groups.family_ids(db, sid)
            marks = ",".join("?" * len(ids))
            sources = [r[0] for r in db.execute(f"SELECT source FROM sessions WHERE id IN ({marks})", ids)]
            threads = [r[0] for r in db.execute(f"SELECT thread FROM thread_ids WHERE sid IN ({marks})", ids)]
            natives = sources + threads
            nmarks = ",".join("?" * len(natives)) or "''"
            rows = db.execute(f"""SELECT code FROM peer_requests WHERE target_sid IN ({marks})
                                  OR requester_native IN ({nmarks}) OR fork_native IN ({nmarks})
                                  ORDER BY id DESC LIMIT ?""", (*ids, *natives, *natives, limit)).fetchall()
    return [get_request(r[0]) for r in rows]


def cancel_request(code):
    with storage.connect() as db:
        changed = db.execute("UPDATE peer_requests SET status='cancelled',updated=? WHERE code=? AND status='queued'",
                             (now(), code)).rowcount
    if not changed:
        raise ValueError("대기 중인 요청만 취소할 수 있습니다.")


# ---------------------------------------------------------------- runner

def recover_interrupted():
    """Runs cut off by a restart: their outcome is unknown, so they are never re-run automatically."""
    with storage.connect() as db:
        return db.execute("""UPDATE peer_requests SET status='unknown',updated=?,
                             error='실행 중 서버가 다시 시작되었습니다. 상대 앱의 기록에서 결과를 확인하세요.'
                             WHERE status='running'""", (now(),)).rowcount


def claim_next():
    with storage.connect() as db:
        row = db.execute("SELECT id FROM peer_requests WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        stamp = now()
        if not db.execute("UPDATE peer_requests SET status='running',started=?,updated=? WHERE id=? AND status='queued'",
                          (stamp, stamp, row["id"])).rowcount:
            return None
        return dict(db.execute("SELECT * FROM peer_requests WHERE id=?", (row["id"],)).fetchone())


def newest(pattern_root, pattern):
    paths = sorted(Path(pattern_root).glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(paths[0]) if paths else ""


def executable(app):
    """The peer CLI; app updates move them to new versioned folders, so the newest one is used."""
    local = os.environ.get("LOCALAPPDATA", "")
    override = os.environ.get(f"SESSION_ARCHIVE_{APPS[app].upper()}_EXE", "")
    if override:
        return override
    if app == "GPT":
        found = newest(Path(local) / "OpenAI" / "Codex" / "bin", "*/codex.exe")
    else:
        found = newest(Path(local) / "Claude-Data", "*/claude-code/*/*/claude.exe")
    # Otherwise a standalone CLI install on PATH (npm, winget, ...).
    return found or shutil.which("codex" if app == "GPT" else "claude") or ""


def clean_env():
    """Drop variables a Claude app session passes to its children; with them the CLI looks for host auth."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CLAUDE", "ANTHROPIC_BASE_URL"))}
    env.pop("SESSION_ARCHIVE_DELEGATED", None)
    return env


def prompt_for(req):
    sender = "Claude" if req["requester_app"] == "Claude" else "Codex(GPT)"
    return (f"[세션 간 검토 요청 {req['code']} · {sender}에서 보냄]\n"
            "이 대화의 맥락을 바탕으로 아래 요청에 답해 주세요. 이 실행은 읽기 전용 검토입니다. "
            "파일을 고치거나, 보관함의 그룹·키워드를 바꾸거나, 다른 세션에 다시 요청하지 마세요. "
            "답은 요청한 쪽이 그대로 읽으므로 결론부터 간결하게 적어 주세요.\n\n"
            f"--- 요청 ---\n{req['request']}")


def codex_command(exe, req, out_file, python=sys.executable):
    args = f"['{MCP_SERVER}','--read-only','--request','{req['code']}']"
    return [exe, "exec", "--skip-git-repo-check", "-s", "read-only",
            "-c", 'windows.sandbox="unelevated"',
            "-c", f"mcp_servers.session-archive.command='{python}'",
            "-c", f"mcp_servers.session-archive.args={args}",
            "-c", 'mcp_servers.session-archive.env={SESSION_ARCHIVE_CLIENT="gpt",SESSION_ARCHIVE_DELEGATED="1"}',
            "--json", "-o", str(out_file), "fork", req["target_native"], prompt_for(req)]


def claude_command(exe, req, mcp_config):
    allowed = ",".join(["Read", "Glob", "Grep"] + [f"mcp__session-archive__{t}" for t in READ_TOOLS])
    return [exe, "-p", "--resume", req["target_native"], "--fork-session", "--output-format", "json",
            "--mcp-config", str(mcp_config), "--strict-mcp-config",
            "--allowedTools", allowed, "--disallowedTools", "Write,Edit,NotebookEdit,Bash,WebFetch",
            "--", prompt_for(req)]


def claude_mcp_config(req, python=sys.executable):
    return {"mcpServers": {"session-archive": {
        "command": python, "args": [str(MCP_SERVER), "--read-only", "--request", req["code"]],
        "env": {"SESSION_ARCHIVE_CLIENT": "claude", "SESSION_ARCHIVE_DELEGATED": "1"}}}}


def read_only_started(code):
    log = storage.HOME / "delegated-mcp.log"
    try:
        text = log.read_text(encoding="utf8", errors="replace")
    except OSError:
        return False
    return f"request={code} read_only=1 start" in text


def parse_codex(stdout, out_file):
    fork = ""
    for line in stdout.splitlines():
        if '"thread_id"' in line:
            try:
                fork = json.loads(line).get("thread_id") or ""
            except ValueError:
                continue
            if fork:
                break
    try:
        reply = Path(out_file).read_text(encoding="utf8").strip()
    except OSError:
        reply = ""
    return fork, reply, "" if reply else "Codex가 답을 남기지 않았습니다."


def parse_claude(stdout):
    try:
        data = json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return "", "", "Claude 출력을 해석하지 못했습니다."
    result = data.get("result") or ""
    if data.get("is_error"):
        return data.get("session_id") or "", "", result or "Claude 실행이 실패했습니다."
    return data.get("session_id") or "", result.strip(), ""


def execute(req, run=subprocess.run):
    """Run one claimed request and store its outcome. `run` is replaceable in tests."""
    if req.get("mode") == "work":
        import work
        return work.execute(req, run)
    work = storage.HOME / "peer" / req["code"]
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    fork = reply = error = ""
    try:
        exe = executable(req["target_app"])
        if not exe or not Path(exe).exists():
            raise FileNotFoundError(f"{req['target_app']} 실행 파일을 찾지 못했습니다.")
        if req["target_app"] == "GPT":
            out_file = work / "reply.md"
            command = codex_command(exe, req, out_file)
        else:
            config = work / "mcp.json"
            config.write_text(json.dumps(claude_mcp_config(req), ensure_ascii=False), encoding="utf8")
            command = claude_command(exe, req, config)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        done = run(command, cwd=req["target_cwd"], env=clean_env(), stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=RUN_TIMEOUT, creationflags=flags)
        (work / "stdout.txt").write_text(done.stdout or "", encoding="utf8")
        (work / "stderr.txt").write_text(done.stderr or "", encoding="utf8")
        if req["target_app"] == "GPT":
            fork, reply, error = parse_codex(done.stdout or "", out_file)
        else:
            fork, reply, error = parse_claude(done.stdout or "")
        if done.returncode and not error:
            error = f"종료 코드 {done.returncode}: {(done.stderr or '').strip()[-300:]}"
    except subprocess.TimeoutExpired:
        error = f"{RUN_TIMEOUT // 60}분 안에 끝나지 않아 중단했습니다."
    except Exception as exc:  # recorded on the request, the runner keeps going
        error = str(exc) or exc.__class__.__name__
    verified = read_only_started(req["code"])
    status = "done" if reply and not error else "failed"
    if status == "done" and not verified:
        error = "검토 모드로 시작했다는 기록을 찾지 못했습니다. 상대 기록에서 변경 여부를 확인하세요."
    with storage.connect() as db:
        db.execute("""UPDATE peer_requests SET status=?,reply=?,fork_native=?,error=?,finished=?,updated=?,
                      duration_ms=?,read_only_verified=? WHERE id=?""",
                   (status, reply, fork, error, now(), now(), int((time.monotonic() - started) * 1000),
                    int(verified), req["id"]))
    return status


def runner(stop=None, interval=3):
    """Serial runner for the web server: one peer run at a time, which also keeps costs predictable."""
    import logging
    recover_interrupted()
    while not (stop and stop.is_set()):
        try:
            req = claim_next()
            if req:
                execute(req)
                continue
        except Exception:
            logging.exception("Peer runner failed")
        time.sleep(interval)
