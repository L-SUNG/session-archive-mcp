import argparse
import getpass
import json
import logging
import re
import secrets
import sys
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

from flask import Flask, abort, redirect, render_template, request, session, url_for
from waitress import serve
from werkzeug.security import check_password_hash, generate_password_hash

import storage
import dashboard_view
import groups
import peer
import work
from chat_markdown import render_markdown


def password_hash():
    with storage.connect(True) as db:
        row = db.execute("SELECT value FROM settings WHERE key='password'").fetchone()
        return row[0] if row else ""


def highlight(text, terms):
    """Escape text and wrap the search terms (case-insensitive, longest first) in <mark>."""
    from markupsafe import Markup, escape
    words = sorted({t for t in terms or () if len(t) >= 2 or len(terms) == 1}, key=len, reverse=True)
    if not words:
        return escape(text)
    pattern = re.compile("|".join(re.escape(w) for w in words), re.IGNORECASE)
    out, last = [], 0
    for m in pattern.finditer(text):
        out += [escape(text[last:m.start()]), Markup("<mark>"), escape(m.group()), Markup("</mark>")]
        last = m.end()
    out.append(escape(text[last:]))
    return Markup("").join(out)


def localtime(value, fmt="%Y-%m-%d %H:%M"):
    """Format an ISO-8601 timestamp (UTC 'Z' or offset) in this PC's local time."""
    from datetime import datetime, timezone
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime(fmt)


def create_app():
    app = Flask(__name__)
    app.add_template_filter(render_markdown, "chat_markdown")
    app.add_template_filter(localtime, "localtime")
    app.add_template_filter(highlight, "highlight")
    app.config.update(SECRET_KEY=secrets.token_bytes(32), SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict", PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
                      MAX_CONTENT_LENGTH=8192, TRUSTED_HOSTS=["localhost", "127.0.0.1"])
    wake = Event()
    status = {"running": False, "detail": "첫 수집 대기 중"}
    attempts = []
    lock = Lock()

    @app.before_request
    def authorize():
        session.setdefault("csrf", secrets.token_urlsafe(24))
        if request.method == "POST" and not secrets.compare_digest(
                session["csrf"].encode(), request.form.get("csrf", "").encode()):
            abort(403)
        if request.endpoint not in ("static", "login"):
            import hashlib
            current = hashlib.sha256(password_hash().encode()).hexdigest()
            if session.get("identity") != current:
                return redirect(url_for("login"))

    @app.context_processor
    def interface():
        try:
            with storage.connect(True) as db:
                pending = db.execute("SELECT count(*) FROM group_proposals WHERE status='pending'").fetchone()[0]
        except Exception:
            pending = 0
        try:
            with storage.connect(True) as db:
                active = db.execute("SELECT count(*) FROM peer_requests WHERE status IN ('awaiting','queued','running','review')").fetchone()[0]
        except Exception:
            active = 0
        return {"ui": storage.ui_preferences(), "pending_count": pending, "peer_active": active}

    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        if request.method == "POST":
            try:
                storage.save_ui_preferences(request.form.get("theme", ""), request.form.get("mode", ""))
            except ValueError:
                abort(400)
            return redirect(url_for("settings_page", saved=1))
        return render_template("archive.html", view="settings", saved=request.args.get("saved") == "1",
                               themes=[(k, *v) for k, v in storage.THEMES.items()],
                               modes=list(storage.MODES.items()))

    @app.after_request
    def secure(response):
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        import hashlib
        stored = password_hash()
        error = "" if stored else "먼저 프로젝트 폴더에서 .\\archive.cmd password 명령으로 관리자 비밀번호를 설정하세요."
        if request.method == "POST" and stored:
            with lock:
                now = monotonic()
                attempts[:] = [t for t in attempts if now-t < 60]
                if len(attempts) >= 8:
                    return render_template("archive.html", view="login", error="1분 뒤 다시 시도하세요."), 429
                attempts.append(now)
                if check_password_hash(stored, request.form.get("password", "")):
                    attempts.clear()
                    session.clear()
                    session.update(identity=hashlib.sha256(stored.encode()).hexdigest(), csrf=secrets.token_urlsafe(24))
                    session.permanent = True
                    return redirect(url_for("dashboard"))
            error = "비밀번호를 확인하세요."
        return render_template("archive.html", view="login", error=error)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def dashboard():
        return render_template("archive.html", view="dashboard", status=status,
                               board=dashboard_view.build(storage.dashboard()))

    @app.get("/sessions")
    def index():
        repo = request.args.get("repo", type=int)
        q = request.args.get("q", "").strip()
        offset = max(0, request.args.get("offset", 0, type=int))
        group = request.args.get("group", "")
        group_id = int(group) if group.isdigit() else None
        apps = storage.repositories()
        repos = [dict(item) for item in apps]
        if repo is not None:
            repos = [item for item in repos if item["id"] == repo]
            if not repos:
                abort(404)
        # Overview: newest 30 per AI. One AI selected: its whole list, scrolled instead of paged.
        page_size = None if repo is not None else 30
        for item in repos:
            found = groups.search(q, item["id"], [group_id] if group_id else None, include_ungrouped=False,
                                  unclassified=group == "none", limit=page_size, hits=0)
            item.update(rows=found["results"], found=found["total"],
                        more=page_size is not None and found["total"] > page_size)
        catalog = groups.list_groups(include_proposals=False)
        return render_template("archive.html", view="index", repos=repos, selected=repo, group=group,
                               catalog=catalog, apps=apps, q=q, here=request.full_path.rstrip("?"), status=status)

    @app.get("/search")
    def search_page():
        repo = request.args.get("repo", type=int)
        q = request.args.get("q", "").strip()[:512]
        group = request.args.get("group", "")
        group_id = int(group) if group.isdigit() else None
        offset = max(0, request.args.get("offset", 0, type=int))
        page_size = 20
        found = groups.search(q, repo, [group_id] if group_id else None, include_ungrouped=False,
                              unclassified=group == "none", offset=offset, limit=page_size) if q else None
        return render_template("archive.html", view="search", q=q, selected=repo, group=group, offset=offset,
                               page_size=page_size, found=found, terms=(found or {}).get("terms", []),
                               apps=storage.repositories(), catalog=groups.list_groups(include_proposals=False))

    @app.get("/session/<int:sid>")
    def detail(sid):
        try:
            data = storage.conversation_timeline(sid)
        except ValueError:
            abort(404)
        return render_template("archive.html", view="detail", data=data, assigned=groups.session_groups(sid),
                               peer_requests=peer.list_requests(10, sid),
                               catalog=groups.list_groups(include_proposals=False)["groups"])

    @app.post("/session/<int:sid>/groups")
    def session_groups(sid):
        wanted = [int(g) for g in request.form.getlist("group") if g.isdigit()]
        try:
            groups.replace_session_groups(sid, wanted, actor="web")
        except ValueError:
            abort(404)
        back = request.form.get("next", "")
        if back.startswith("/sessions") and "//" not in back and "\\" not in back:  # only back to the list
            return redirect(back + f"#s{sid}")
        return redirect(url_for("detail", sid=sid))

    def settings_redirect(message="", error="", anchor=""):
        return redirect(url_for("groups_page", message=message or None, error=error or None) + anchor)

    @app.get("/settings/groups")
    def groups_page():
        return render_template("archive.html", view="groups", catalog=groups.list_groups(),
                               history=groups.changes(40), message=request.args.get("message", ""),
                               error=request.args.get("error", ""))

    @app.post("/settings/groups")
    def group_create():
        try:
            gid = groups.create_group(request.form.get("name", ""), request.form.get("description", ""))
        except ValueError as exc:
            return settings_redirect(error=str(exc))
        return settings_redirect("그룹을 만들었습니다.", anchor=f"#group-{gid}")

    @app.post("/settings/groups/<int:gid>")
    def group_update(gid):
        form = request.form
        try:
            if form.get("action") == "delete":
                if form.get("confirm") != "1":
                    return settings_redirect(error="삭제 확인란을 체크하세요.", anchor=f"#group-{gid}")
                groups.delete_group(gid)
                return settings_redirect("그룹을 삭제했습니다.")
            if form.get("action") == "keyword-add":
                groups.edit_keywords(gid, add=[{"term": form.get("term", ""), "note": form.get("note", "")}], actor="web")
            elif form.get("action") == "keyword-remove":
                groups.edit_keywords(gid, remove=[form.get("term", "")], actor="web")
            else:
                groups.update_group(gid, form.get("name", ""), form.get("description", ""))
        except ValueError as exc:
            return settings_redirect(error=str(exc), anchor=f"#group-{gid}")
        return settings_redirect("저장했습니다.", anchor=f"#group-{gid}")

    @app.route("/settings/proposals/<int:pid>", methods=["GET", "POST"])
    def proposal_page(pid):
        try:
            item = groups.proposal(pid)
        except ValueError:
            abort(404)
        if request.method == "POST":
            form = request.form
            try:
                if form.get("action") == "reject":
                    groups.reject_proposal(pid)
                    return settings_redirect("제안을 거절했습니다.")
                gid = groups.approve_proposal(pid, form.get("name", ""), form.get("description", ""),
                                              [int(v) for v in form.getlist("session") if v.isdigit()],
                                              form.getlist("keyword"))
            except ValueError as exc:
                return render_template("archive.html", view="proposal", item=item, error=str(exc))
            return settings_redirect("제안을 승인해 그룹을 만들었습니다.", anchor=f"#group-{gid}")
        return render_template("archive.html", view="proposal", item=item, error="")

    REQUEST_STATUS = {"active": ("awaiting", "queued", "running"), "done": ("done",),
                      "problem": ("failed", "unknown", "review"), "cancelled": ("cancelled", "rejected")}
    REQUEST_DIRECTION = {"c2g": ("Claude", "GPT"), "g2c": ("GPT", "Claude")}

    @app.get("/requests")
    def requests_page():
        from datetime import datetime, timedelta, timezone
        state, direction = request.args.get("status", ""), request.args.get("dir", "")
        items = peer.list_requests(500)
        counts = {key: sum(r["status"] in values for r in items) for key, values in REQUEST_STATUS.items()}
        if direction in REQUEST_DIRECTION:
            items = [r for r in items if (r["requester_app"], r["target_app"]) == REQUEST_DIRECTION[direction]]
        if state in REQUEST_STATUS:
            items = [r for r in items if r["status"] in REQUEST_STATUS[state]]
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        with storage.connect(True) as db:
            used = db.execute("SELECT count(*) FROM peer_requests WHERE created>=? AND status<>'cancelled'",
                              (since,)).fetchone()[0]
            limit = peer.setting(db, "peer-daily-limit", peer.DAILY_LIMIT)
        return render_template("archive.html", view="requests", requests=items, counts=counts, state=state,
                               direction=direction, used=used, limit=limit)

    @app.get("/requests/<code>")
    def request_detail(code):
        try:
            item = peer.get_request(code)
        except ValueError:
            abort(404)
        item["reply_full"] = peer.full_reply(item["code"])
        return render_template("archive.html", view="request", item=item,
                               message=request.args.get("message", ""), error=request.args.get("error", ""))

    @app.post("/requests/<code>/cancel")
    def request_cancel(code):
        try:
            peer.cancel_request(code)
        except ValueError as exc:
            return redirect(url_for("request_detail", code=code, error=str(exc)))
        return redirect(url_for("request_detail", code=code, message="요청을 취소했습니다."))

    @app.post("/requests/<code>/decide")
    def request_decide(code):
        approve = request.form.get("action") == "approve"
        try:
            work.decide(code, approve)
        except ValueError as exc:
            return redirect(url_for("request_detail", code=code, error=str(exc)))
        return redirect(url_for("request_detail", code=code,
                                message="승인했습니다. 차례가 되면 실행됩니다." if approve else "거절했습니다."))

    @app.post("/requests/<code>/review")
    def request_review(code):
        try:
            action = request.form.get("action")
            state = work.resolve_review(code, action == "commit", recheck=action == "recheck")
        except (ValueError, work.WorkError) as exc:
            return redirect(url_for("request_detail", code=code, error=str(exc)))
        if state == "review":
            return redirect(url_for("request_detail", code=code, error="아직 맡은 경로 밖 변경이 남아 있습니다."))
        return redirect(url_for("request_detail", code=code, message="확인을 마쳤습니다. 다음 단계를 받을 수 있습니다."))

    @app.get("/settings/projects")
    def projects_page():
        return render_template("archive.html", view="projects", projects=work.list_projects(),
                               message=request.args.get("message", ""), error=request.args.get("error", ""))

    def project_fields(form):
        def lines(key):
            return [line for line in form.get(key, "").splitlines() if line.strip()]
        return dict(name=form.get("name", ""), path=form.get("path", ""),
                    roles={"Claude": lines("roles_claude"), "GPT": lines("roles_gpt")},
                    commands={"Claude": lines("commands_claude")}, handoff_dir=form.get("handoff_dir", ""),
                    auto_commit=form.get("auto_commit") == "1")

    @app.post("/settings/projects")
    def project_create():
        try:
            pid = work.save_project(**project_fields(request.form))
        except (ValueError, work.WorkError) as exc:
            return redirect(url_for("projects_page", error=str(exc)))
        return redirect(url_for("projects_page", message="프로젝트를 등록했습니다.") + f"#project-{pid}")

    @app.post("/settings/projects/<int:pid>")
    def project_save(pid):
        try:
            if request.form.get("action") == "delete":
                if request.form.get("confirm") != "1":
                    raise ValueError("삭제 확인란을 체크하세요.")
                work.delete_project(pid)
                return redirect(url_for("projects_page", message="프로젝트 등록을 지웠습니다."))
            work.save_project(pid=pid, **project_fields(request.form))
        except (ValueError, work.WorkError) as exc:
            return redirect(url_for("projects_page", error=str(exc)) + f"#project-{pid}")
        return redirect(url_for("projects_page", message="저장했습니다.") + f"#project-{pid}")

    @app.get("/settings/requests")
    def old_requests_page():
        return redirect(url_for("requests_page"))

    @app.post("/settings/changes/<int:cid>/revert")
    def change_revert(cid):
        try:
            groups.revert_change(cid)
        except ValueError as exc:
            return settings_redirect(error=str(exc), anchor="#history")
        return settings_redirect("되돌렸습니다.", anchor="#history")

    @app.get("/help")
    def help_page():
        project = Path(__file__).resolve().parent
        entry = {"command": sys.executable, "args": [str(project / "mcp_server.py")],
                 "env": {"SESSION_ARCHIVE_HOME": str(storage.DB.resolve().parent),
                         "SESSION_ARCHIVE_CLIENT": "claude"}}
        config = json.dumps({"mcpServers": {"session-archive": entry}}, indent=2, ensure_ascii=False)
        def ps(value):
            return "'" + str(value).replace("'", "''") + "'"
        return render_template("archive.html", view="help", project=ps(project),
                               python=ps(entry["command"]), script=ps(entry["args"][0]),
                               env_arg=ps("SESSION_ARCHIVE_HOME=" + entry["env"]["SESSION_ARCHIVE_HOME"]),
                               config=config)

    @app.get("/settings/collection")
    def collection_page():
        repos = storage.repositories()
        with storage.connect(True) as db:
            last = {r["repo"]: r["at"] for r in db.execute("SELECT repo,max(at) AS at FROM collection_log GROUP BY repo")}
        for item in repos:
            item["last_added"] = last.get(item["id"])
        return render_template("archive.html", view="collection", repos=repos, status=status,
                               message=request.args.get("message", ""))

    @app.post("/sync")
    def sync():
        wake.set()
        if request.form.get("next") == "dashboard":
            return redirect(url_for("dashboard"))
        return redirect(url_for("collection_page", message="수집을 요청했습니다. 잠시 뒤 새로 고치면 결과가 보입니다."))

    @app.post("/repository/<int:repo>")
    def toggle(repo):
        paused = request.form.get("pause") == "1"
        with storage.connect() as db:
            row = db.execute("SELECT app FROM repos WHERE id=?", (repo,)).fetchone()
            if not row:
                abort(404)
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (f"paused:{repo}", "1" if paused else "0"))
        note = "일시정지했습니다. 다음 수집부터 적용됩니다." if paused else "수집을 재개했습니다. 다음 수집부터 적용됩니다."
        return redirect(url_for("collection_page", message=f"{row['app']} {note}"))

    def worker():
        from datetime import datetime
        while True:
            wake.clear()
            status["running"] = True
            try:
                r = storage.collect()
                status["detail"] = (f"{datetime.now():%H:%M:%S} 완료 · 신규 메시지 {r['added']}개"
                                    f" · 읽기 오류 {r['errors']}개 · 손상된 줄 {r['malformed']}개")
            except Exception:
                logging.exception("Collection failed")
                status["detail"] = "수집 실패 · 서버 로그를 확인하세요."
            finally:
                status["running"] = False
            wake.wait(60)
    return app, worker


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["serve", "collect", "password"])
    parser.add_argument("--port", type=int, default=4876)
    args = parser.parse_args()
    storage.initialize()
    if args.command == "password":
        value = getpass.getpass("New admin password (10+ characters): ")
        if len(value) < 10 or value != getpass.getpass("Confirm password: "):
            raise SystemExit("Use matching passwords of at least 10 characters.")
        with storage.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('password',?)", (generate_password_hash(value),))
        print("Password saved.")
    elif args.command == "collect":
        print(storage.collect())
    else:
        app, worker = create_app()
        Thread(target=worker, daemon=True).start()
        Thread(target=peer.runner, daemon=True, name="peer-runner").start()
        serve(app, host="127.0.0.1", port=args.port)
