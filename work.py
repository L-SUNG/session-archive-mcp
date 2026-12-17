"""Stage 2 of cross-app collaboration: sequential development handoff in one git project.

One app works at a time. A step is a work request: the requester (say Claude after a design step) asks the
other app (Codex) to implement something in a registered project. The user approves each step on the web
page; only then does the runner execute it. A project accepts a new step only when no step is open.

A step runs only on a clean working tree. The runner writes a handoff document into the repository, runs the
peer's dedicated worker session for this project (created on the first step, resumed afterwards, optionally
seeded from a conversation fork), then checks that every changed file is inside the paths given to that app.
Changes outside them stop the step for the user's review; otherwise the step is committed.

Write access: Codex runs in its workspace-write sandbox (unelevated Windows sandbox), Claude with Write/Edit
limited to the project folder and only listed shell commands. Both get the read-only archive MCP server.
"""
import fnmatch
import json
import subprocess
import sys
import time
from pathlib import Path

import peer
import storage

OPEN = ("awaiting", "queued", "running", "review")
OTHER = {"Claude": "GPT", "GPT": "Claude"}
FALLBACK_IDENTITY = ["-c", "user.name=session-archive", "-c", "user.email=session-archive@localhost"]


class WorkError(Exception):
    pass


def loads(text, default):
    try:
        value = json.loads(text or "")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


# ---------------------------------------------------------------- git

def git(path, *args, check=True, extra=()):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    done = subprocess.run(["git", "-c", "core.quotepath=false", *extra, *args], cwd=path, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", creationflags=flags)
    if check and done.returncode:
        raise WorkError(f"git {' '.join(args)} 실패: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout


def changed_files(path):
    """Paths that differ from HEAD, untracked files included (renames give the new path)."""
    files = []
    for line in git(path, "status", "--porcelain", "-uall").splitlines():
        name = line[3:].strip()
        if " -> " in name:
            name = name.split(" -> ", 1)[1]
        files.append(name.strip('"').replace("\\", "/"))
    return files


def outside_role(files, globs, handoff_dir):
    """Changed files that the worker was not given. The handoff folder is always allowed."""
    prefix = handoff_dir.strip("/").replace("\\", "/") + "/"
    return [f for f in files if not f.startswith(prefix)
            and not any(fnmatch.fnmatch(f, g.strip().replace("\\", "/")) for g in globs if g.strip())]


# ---------------------------------------------------------------- projects

def project_row(db, ref):
    row = (db.execute("SELECT * FROM projects WHERE id=?", (ref,)).fetchone() if str(ref).isdigit()
           else db.execute("SELECT * FROM projects WHERE name=?", (str(ref),)).fetchone())
    if not row:
        raise ValueError(f"프로젝트 '{ref}'을(를) 찾을 수 없습니다.")
    return row


def as_project(db, row):
    open_row = db.execute(f"SELECT code,status FROM peer_requests WHERE project_id=? AND status IN ({','.join('?' * len(OPEN))})"
                          " ORDER BY id DESC LIMIT 1", (row["id"], *OPEN)).fetchone()
    return dict(id=row["id"], name=row["name"], path=row["path"], roles=loads(row["roles"], {}),
                commands=loads(row["commands"], {}), handoff_dir=row["handoff_dir"], auto_commit=bool(row["auto_commit"]),
                workers=loads(row["workers"], {}), open_request=dict(open_row) if open_row else None)


def list_projects():
    with storage.connect(True) as db:
        return [as_project(db, r) for r in db.execute("SELECT * FROM projects ORDER BY lower(name)")]


def get_project(ref):
    with storage.connect(True) as db:
        return as_project(db, project_row(db, ref))


def save_project(name, path, roles, commands=None, handoff_dir="docs/handoff", auto_commit=True, pid=None):
    name = " ".join((name or "").split())[:60]
    if not name:
        raise ValueError("프로젝트 이름을 입력하세요.")
    folder = Path(path or "").expanduser()
    if not folder.is_dir():
        raise ValueError(f"폴더가 없습니다: {path}")
    folder = folder.resolve()
    top = Path(git(folder, "rev-parse", "--show-toplevel").strip()).resolve()
    if top != folder:
        raise ValueError(f"git 저장소의 최상위 폴더를 지정하세요: {top}")
    handoff = (handoff_dir or "docs/handoff").strip().strip("/\\") or "docs/handoff"
    clean = {app: [g.strip() for g in (roles or {}).get(app, []) if g.strip()] for app in OTHER}
    cmds = {app: [c.strip() for c in (commands or {}).get(app, []) if c.strip()] for app in OTHER}
    stamp = peer.now()
    with storage.connect() as db:
        if pid:
            project_row(db, pid)
            db.execute("""UPDATE projects SET name=?,path=?,roles=?,commands=?,handoff_dir=?,auto_commit=?,updated=?
                          WHERE id=?""", (name, str(folder), json.dumps(clean, ensure_ascii=False),
                                          json.dumps(cmds, ensure_ascii=False), handoff, int(bool(auto_commit)), stamp, pid))
            return int(pid)
        return db.execute("""INSERT INTO projects(name,path,roles,commands,handoff_dir,auto_commit,created,updated)
                             VALUES(?,?,?,?,?,?,?,?)""", (name, str(folder), json.dumps(clean, ensure_ascii=False),
                                                          json.dumps(cmds, ensure_ascii=False), handoff,
                                                          int(bool(auto_commit)), stamp, stamp)).lastrowid


def delete_project(pid):
    project = get_project(pid)
    if project["open_request"]:
        raise ValueError(f"진행 중인 단계({project['open_request']['code']})가 있어 삭제할 수 없습니다.")
    with storage.connect() as db:
        db.execute("DELETE FROM projects WHERE id=?", (pid,))


# ---------------------------------------------------------------- requests

def create_work_request(project, request, requester_app, requester_native="", context_session_id=None, client_key=None):
    if requester_app not in OTHER:
        raise ValueError("요청한 앱을 알 수 없습니다.")
    text = (request or "").strip()
    if not text:
        raise ValueError("작업 내용을 입력하세요.")
    if len(text) > peer.MAX_REQUEST:
        raise ValueError(f"작업 내용은 {peer.MAX_REQUEST:,}자 이하로 적고, 긴 자료는 저장소 안 파일로 넘기세요.")
    target_app = OTHER[requester_app]
    key = (client_key or "").strip()[:100] or None
    with storage.connect() as db:
        if key:
            old = db.execute("SELECT code FROM peer_requests WHERE requester_app=? AND client_key=?",
                             (requester_app, key)).fetchone()
            if old:
                return peer.get_request(old["code"])
        row = project_row(db, project)
        info = as_project(db, row)
        if info["open_request"]:
            raise PermissionError(f"이전 단계 {info['open_request']['code']}({peer.STATUS_LABELS.get(info['open_request']['status'])})"
                                  "가 끝나지 않았습니다. 한 프로젝트에서는 한 단계씩 진행합니다.")
        if not info["roles"].get(target_app):
            raise ValueError(f"{target_app}가 고칠 수 있는 경로가 정해지지 않았습니다. 설정 → 프로젝트에서 지정하세요.")
        from datetime import datetime, timedelta, timezone
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        used = db.execute("SELECT count(*) FROM peer_requests WHERE created>=? AND status<>'cancelled'", (since,)).fetchone()[0]
        if used >= peer.setting(db, "peer-daily-limit", peer.DAILY_LIMIT):
            raise PermissionError("최근 24시간 요청 한도에 도달했습니다.")
        context = None
        worker = info["workers"].get(target_app, "")
        if context_session_id and not worker:
            context = peer.target_info(db, context_session_id)
            if context["app"] != target_app:
                raise ValueError(f"맥락으로 쓸 대화는 {target_app} 쪽 대화여야 합니다.")
        stamp = peer.now()
        rid = db.execute("""INSERT INTO peer_requests(created,updated,status,requester_app,requester_native,client_key,
                            target_sid,target_app,target_native,target_cwd,mode,request,project_id,context_sid)
                            VALUES(?,?,'awaiting',?,?,?,?,?,?,?,'work',?,?,?)""",
                         (stamp, stamp, requester_app, (requester_native or "")[:100], key,
                          context["sid"] if context else None, target_app, worker or (context["native"] if context else ""),
                          info["path"], text, info["id"], context["sid"] if context else None)).lastrowid
        db.execute("UPDATE peer_requests SET code=? WHERE id=?", (f"REQ-{rid:06d}", rid))
    return peer.get_request(f"REQ-{rid:06d}")


def decide(code, approve):
    """The user's per-step approval on the web page; an AI client cannot approve its own request."""
    with storage.connect() as db:
        changed = db.execute(f"UPDATE peer_requests SET status=?,approved=?,updated=? WHERE code=? AND mode='work' AND status='awaiting'",
                             ("queued" if approve else "rejected", peer.now() if approve else None, peer.now(), code)).rowcount
    if not changed:
        raise ValueError("승인을 기다리는 작업 요청이 아닙니다.")


def resolve_review(code, commit, recheck=False):
    """After a role-boundary stop: commit the changes as they are, record that the user handled them,
    or (recheck) look again after the user tidied the tree; commit if everything is now within the paths."""
    with storage.connect(True) as db:
        row = db.execute("SELECT * FROM peer_requests WHERE code=? AND status='review'", (code,)).fetchone()
        if not row:
            raise ValueError("경계 확인을 기다리는 요청이 아닙니다.")
        project = as_project(db, project_row(db, row["project_id"]))
    result = row["result_commit"]
    if recheck:
        files = changed_files(project["path"])
        outside = outside_role(files, project["roles"].get(row["target_app"], []), project["handoff_dir"])
        if outside:
            with storage.connect() as db:
                db.execute("UPDATE peer_requests SET changed=?,violations=?,error=?,updated=? WHERE id=?",
                           (json.dumps(files, ensure_ascii=False), json.dumps(outside, ensure_ascii=False),
                            f"다시 확인했지만 맡은 경로 밖의 파일 {len(outside)}개가 아직 바뀌어 있습니다.", peer.now(), row["id"]))
            return "review"
        commit = True
        note = "사용자가 경로 밖 변경을 정리한 뒤 다시 확인해 커밋했습니다."
        with storage.connect() as db:
            db.execute("UPDATE peer_requests SET changed=?,violations='[]' WHERE id=?",
                       (json.dumps(files, ensure_ascii=False), row["id"]))
    else:
        note = "사용자가 경계 밖 변경을 확인하고 그대로 커밋했습니다." if commit else "사용자가 변경을 직접 처리했습니다(커밋하지 않음)."
    if commit:
        result = commit_step(project["path"], row["code"], row["request"], row["target_app"], row["requester_app"],
                             row["handoff_path"]) or result
    with storage.connect() as db:
        db.execute("UPDATE peer_requests SET status='done',result_commit=?,error=?,updated=? WHERE id=?",
                   (result, note, peer.now(), row["id"]))
    return "done"


def commit_step(path, code, request, worker_app, requester_app, handoff):
    if not changed_files(path):
        return None
    git(path, "add", "-A")
    first = " ".join(request.split())[:60]
    message = f"{code}: {first}\n\n작업: {worker_app} (요청: {requester_app})\n인수인계: {handoff}"
    done = subprocess.run(["git", "commit", "-q", "-m", message], cwd=path, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:  # no identity configured for this repository
        git(path, "commit", "-q", "-m", message, extra=FALLBACK_IDENTITY)
    return git(path, "rev-parse", "HEAD").strip()


# ---------------------------------------------------------------- running a step

def work_prompt(req, project, handoff_rel):
    worker = "Claude" if req["target_app"] == "Claude" else "Codex(GPT)"
    globs = ", ".join(project["roles"].get(req["target_app"], [])) or "(없음)"
    return (f"[순차 개발 단계 {req['code']} · 프로젝트 {project['name']} · 담당 {worker}]\n"
            f"이 저장소에서 아래 작업을 하세요. 당신이 고칠 수 있는 경로: {globs}. 그 밖의 파일은 고치지 마세요. "
            f"인수인계 문서 {handoff_rel}에 요청 내용이 있습니다. git commit은 하지 마세요(단계가 끝나면 보관함이 커밋합니다). "
            "보관함의 그룹·키워드를 바꾸거나 다른 세션에 요청하지 마세요.\n"
            "끝나면 답으로 (1) 바꾼 파일과 내용 (2) 확인한 방법 (3) 다음 담당이 알아야 할 것을 적으세요. "
            "이 답은 인수인계 문서에 그대로 붙습니다.\n\n"
            f"--- 작업 ---\n{req['request']}")


def codex_work_command(exe, req, out_file, prompt, worker, context, python=sys.executable):
    args = f"['{peer.MCP_SERVER}','--read-only','--request','{req['code']}']"
    base = [exe, "exec", "--skip-git-repo-check", "-s", "workspace-write", "-c", 'windows.sandbox="unelevated"',
            "-c", f"mcp_servers.session-archive.command='{python}'",
            "-c", f"mcp_servers.session-archive.args={args}",
            "-c", 'mcp_servers.session-archive.env={SESSION_ARCHIVE_CLIENT="gpt",SESSION_ARCHIVE_DELEGATED="1"}',
            "--json", "-o", str(out_file)]
    if worker:
        return base + ["resume", worker, prompt]
    if context:
        return base + ["fork", context, prompt]
    return base + [prompt]


def claude_work_command(exe, mcp_config, prompt, worker, context, commands):
    allowed = ["Read", "Glob", "Grep", "Write(./**)", "Edit(./**)", "Bash(git status:*)", "Bash(git diff:*)"]
    allowed += [f"Bash({c}:*)" for c in commands]
    allowed += [f"mcp__session-archive__{t}" for t in peer.READ_TOOLS]
    session = ["--resume", worker] if worker else (["--resume", context, "--fork-session"] if context else [])
    return [exe, "-p", *session, "--output-format", "json", "--mcp-config", str(mcp_config), "--strict-mcp-config",
            "--allowedTools", ",".join(allowed), "--disallowedTools", "WebFetch,NotebookEdit", "--", prompt]


def finish(req, **fields):
    fields.setdefault("updated", peer.now())
    fields["finished"] = peer.now()
    names = ",".join(f"{k}=?" for k in fields)
    with storage.connect() as db:
        db.execute(f"UPDATE peer_requests SET {names} WHERE id=?", (*fields.values(), req["id"]))
    return fields.get("status")


def execute(req, run=subprocess.run):
    started = time.monotonic()
    project = get_project(req["project_id"])
    path = project["path"]
    work = storage.HOME / "peer" / req["code"]
    work.mkdir(parents=True, exist_ok=True)
    handoff_rel = f"{project['handoff_dir']}/{req['code']}.md"
    try:
        if changed_files(path):
            raise WorkError("작업 트리에 커밋되지 않은 변경이 있어 시작하지 않았습니다. 정리한 뒤 새 단계로 요청하세요.")
        base = git(path, "rev-parse", "HEAD").strip()
        handoff = Path(path) / handoff_rel
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text(f"# {req['code']} · {req['requester_app']} → {req['target_app']}\n\n"
                           f"- 프로젝트: {project['name']}\n- 기준 커밋: {base}\n"
                           f"- 담당 경로: {', '.join(project['roles'].get(req['target_app'], []))}\n\n"
                           f"## 요청\n\n{req['request']}\n", encoding="utf8")
        worker = project["workers"].get(req["target_app"], "")
        context = req["target_native"] if (not worker and req["context_sid"]) else ""  # seed fork, first step only
        prompt = work_prompt(req, project, handoff_rel)
        exe = peer.executable(req["target_app"])
        if not exe or not Path(exe).exists():
            raise WorkError(f"{req['target_app']} 실행 파일을 찾지 못했습니다.")
        if req["target_app"] == "GPT":
            out_file = work / "reply.md"
            command = codex_work_command(exe, req, out_file, prompt, worker, context)
        else:
            config = work / "mcp.json"
            config.write_text(json.dumps(peer.claude_mcp_config(req), ensure_ascii=False), encoding="utf8")
            command = claude_work_command(exe, config, prompt, worker, context, project["commands"].get("Claude", []))
        try:
            env = peer.clean_env()
            env["PYTHONDONTWRITEBYTECODE"] = "1"  # test runs must not leave __pycache__ outside the worker's paths
            done = run(command, cwd=path, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=peer.RUN_TIMEOUT,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise WorkError(f"{peer.RUN_TIMEOUT // 60}분 안에 끝나지 않아 중단했습니다. 저장소 변경을 확인하세요.")
        (work / "stdout.txt").write_text(done.stdout or "", encoding="utf8")
        (work / "stderr.txt").write_text(done.stderr or "", encoding="utf8")
        if req["target_app"] == "GPT":
            session, reply, error = peer.parse_codex(done.stdout or "", out_file)
        else:
            session, reply, error = peer.parse_claude(done.stdout or "")
        if session and session != worker:  # first step (or a fresh one): this becomes the project's worker session
            with storage.connect() as db:
                workers = loads(db.execute("SELECT workers FROM projects WHERE id=?", (project["id"],)).fetchone()[0], {})
                workers[req["target_app"]] = session
                db.execute("UPDATE projects SET workers=?,updated=? WHERE id=?",
                           (json.dumps(workers), peer.now(), project["id"]))
        with handoff.open("a", encoding="utf8") as stream:
            stream.write(f"\n## 결과 · {req['target_app']}\n\n{reply or '(답 없음: ' + (error or '알 수 없음') + ')'}\n")
        files = changed_files(path)
        outside = outside_role(files, project["roles"].get(req["target_app"], []), project["handoff_dir"])
        common = dict(reply=reply, fork_native=session, base_commit=base, changed=json.dumps(files, ensure_ascii=False),
                      violations=json.dumps(outside, ensure_ascii=False), handoff_path=handoff_rel,
                      read_only_verified=int(peer.read_only_started(req["code"])),
                      duration_ms=int((time.monotonic() - started) * 1000))
        if error or not reply:
            return finish(req, status="failed", error=error or "답이 없습니다. 저장소 변경을 확인하세요.", **common)
        if outside:
            return finish(req, status="review", error=f"맡은 경로 밖의 파일 {len(outside)}개가 바뀌어 커밋하지 않았습니다.", **common)
        result = commit_step(path, req["code"], req["request"], req["target_app"], req["requester_app"], handoff_rel) \
            if project["auto_commit"] else None
        return finish(req, status="done", error="", result_commit=result, **common)
    except WorkError as exc:
        return finish(req, status="failed", error=str(exc), duration_ms=int((time.monotonic() - started) * 1000))
