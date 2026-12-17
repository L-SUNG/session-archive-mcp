import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash
import server
import storage
import mcp_server


class ArchiveTest(unittest.TestCase):
    def test_message_search_upgrade_sync_and_ranked_evidence(self):
        import groups

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                # Migrate a pre-index archive containing an existing conversation.
                with storage.connect() as db:
                    db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,sid INTEGER,role TEXT,body TEXT,stamp TEXT)")
                    db.execute("INSERT INTO messages VALUES(1,1,'user','냉각기의 장애 자료를 적재했다 REQ-000003','1')")
                storage.initialize()
                with storage.connect() as db:
                    db.execute("INSERT INTO sessions(id,repo,source,title) VALUES(1,1,'example','진단')")
                    db.execute("INSERT INTO messages(sid,role,body,stamp) VALUES(1,'assistant','REQ/000003','2')")
                with storage.connect(True) as db:
                    index = storage.search_index_bytes(db)
                self.assertEqual(set(index), {"message_terms", "message_literals", "message_morphs"})
                self.assertTrue(index["message_terms"] > 0 and index["message_literals"] > 0)
                result, = groups.search("냉각기 적재")["results"]
                self.assertLess(result["bm25"], 0)
                hit, = result["hits"]
                self.assertEqual(hit["message_id"], 1)
                self.assertEqual(hit["timeline_offset"], 0)
                self.assertIn("냉각기", hit["snippet"])
                self.assertEqual(groups.search("REQ-000003")["results"][0]["hit_count"], 1)
                # Korean morphemes: different endings and particles still match once analyzed.
                self.assertEqual(groups.search("적재한 냉각기를")["total"], 0)
                self.assertEqual(storage.sync_morphs(), 2)
                self.assertEqual(storage.sync_morphs(), 0)  # nothing left to analyze
                result, = groups.search("적재한 냉각기를")["results"]
                self.assertLess(result["bm25"], 0)
                self.assertIn("적재", result["hits"][0]["snippet"])
                self.assertEqual(groups.search("장애가 났어")["total"], 1)  # the stem 나 is not required
                self.assertEqual(groups.search("3-5 냉각기")["total"], 0)  # identifiers still literal
                self.assertEqual(groups.search("각기의")["results"][0]["hit_count"], 1)
                with storage.connect() as db:
                    db.execute("UPDATE messages SET body='고장 기록' WHERE id=1")
                self.assertEqual(groups.search("냉각기 적재")["total"], 0)
                self.assertEqual(groups.search("각기의")["total"], 0)
                self.assertEqual(groups.search("적재한 냉각기를")["total"], 0)  # stale analysis dropped
                self.assertEqual(storage.sync_morphs(), 1)
                self.assertEqual(groups.search("고장이 기록된")["results"][0]["hit_count"], 1)
                storage.initialize_search()
                self.assertEqual(groups.search("고장")["results"][0]["hit_count"], 1)
                with storage.connect() as db:
                    db.execute("DELETE FROM messages WHERE id=1")
                self.assertEqual(groups.search("고장")["total"], 0)
                self.assertEqual(groups.search('NEAR("미검색"*)')["total"], 0)

    def test_search_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                with storage.connect() as db:
                    db.execute("INSERT INTO sessions(id,repo,source,title) VALUES(1,1,'x','점검 기록')")
                    db.execute("INSERT INTO messages(sid,role,body,stamp) VALUES(1,'user','냉각기의 장애 자료를 적재했다 <b>','2026-01-01T00:00:00Z')")
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                storage.sync_morphs()
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                page = client.get("/search").get_data(as_text=True)
                self.assertIn('aria-current="page">검색</a>', page)
                self.assertIn("이렇게 찾을 수 있습니다", page)
                page = client.get("/search?q=적재한 냉각기를").get_data(as_text=True)
                self.assertIn("1개 대화", page)
                self.assertIn('href="/session/1#m1"', page)
                self.assertIn("<mark>냉각기</mark>", page)
                self.assertIn("&lt;b&gt;", page)  # message text stays escaped
                self.assertIn('id="m1"', client.get("/session/1").get_data(as_text=True))
                self.assertIn("맞는 대화가 없습니다", client.get("/search?q=없는말").get_data(as_text=True))
                self.assertIn("맞는 대화가 없습니다", client.get("/search?q=적재&repo=2").get_data(as_text=True))

    def test_session_list_shows_30_per_ai_and_everything_for_one_ai(self):
        import groups

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                with storage.connect() as db:
                    for n in range(140):
                        sid = db.execute("INSERT INTO sessions(repo,source,title,updated) VALUES(1,?,?,?)",
                                         (f"s{n}", f"대화 {n}", f"2026-01-01T00:{n // 60:02}:{n % 60:02}Z")).lastrowid
                        db.execute("INSERT INTO messages(sid,role,body,stamp) VALUES(?,'user','x','')", (sid,))
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                self.assertEqual(len(groups.search("", 1, limit=None, hits=0)["results"]), 140)
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                overview = client.get("/sessions").get_data(as_text=True)
                self.assertEqual(overview.count('<li id="s'), 30)
                self.assertIn("최근 30개 / 140개", overview)
                single = client.get("/sessions?repo=1").get_data(as_text=True)
                self.assertEqual(single.count('<li id="s'), 140)
                self.assertNotIn("다음 →", single)
                self.assertIn('session-list scroll', single)
                # AI filter: "both" lists every AI, "<AI>만" only that one; the current choice is marked
                self.assertIn('href="/sessions?repo=1" aria-current="true"><span class="swatch s-claude"', single)
                self.assertNotIn('<h2><span class="swatch s-gpt"', single)
                self.assertIn('href="/sessions" aria-current="true">둘 다</a>', overview)
                self.assertIn('<h2><span class="swatch s-gpt"', overview)
                self.assertIn('main class="view-index"', overview)

    def test_delegated_mcp_refuses_write_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"),                     patch.object(mcp_server, "DELEGATED", True):
                storage.initialize()
                for call in (lambda: mcp_server.edit_group_keywords(1, add=[{"term": "x"}]),
                             lambda: mcp_server.set_session_groups(1, add=[1]),
                             lambda: mcp_server.propose_group("x")):
                    with self.assertRaises(PermissionError):
                        call()
                self.assertEqual(mcp_server.list_groups()["groups"], [])  # reads still work
                log = (root / "delegated-mcp.log").read_text(encoding="utf8")
                self.assertEqual(log.count("blocked "), 3)

    def test_session_cwd_is_read_from_both_formats(self):
        import io
        codex = io.BytesIO(json.dumps({"type": "session_meta", "payload": {"id": "t", "cwd": "C:/work/a"}}).encode() + b"\n")
        claude = io.BytesIO(b'{"type":"summary"}\n' + json.dumps({"type": "user", "cwd": "C:/work/b"}).encode() + b"\n")
        self.assertEqual(storage.session_cwd(codex), "C:/work/a")
        self.assertEqual(storage.session_cwd(claude), "C:/work/b")
        self.assertEqual(storage.session_cwd(io.BytesIO(b'{"type":"user"}\n')), "")

    def test_read_only_mcp_server_registers_no_write_or_peer_tools(self):
        import os
        import subprocess
        import sys
        code = ("import sys; sys.argv=['mcp_server.py','--read-only','--request','REQ-T'];"
                "import mcp_server; print(','.join(sorted(t.name for t in mcp_server.mcp._tool_manager.list_tools())))")
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, SESSION_ARCHIVE_HOME=directory)
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                                 cwd=Path(__file__).parent, check=True).stdout.strip().split(",")
            self.assertEqual(out, ["find_groups", "list_groups", "list_repositories", "read_message",
                                   "read_session", "search_sessions"])
            log = (Path(directory) / "delegated-mcp.log").read_text(encoding="utf8")
            self.assertIn("request=REQ-T read_only=1 start", log)

    def test_peer_request_runs_once_and_answers_by_code(self):
        import subprocess
        import peer

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "project"
            work.mkdir()
            exe = root / "fake.exe"
            exe.write_text("")
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"), \
                    patch.object(peer, "executable", return_value=str(exe)):
                storage.initialize()
                with storage.connect() as db:
                    db.executemany("INSERT INTO sessions(repo,source,title,updated,cwd) VALUES(?,?,?,?,?)", [
                        (2, "rollout-x", "응답 길이 결정", "2026-01-01T00:00:01Z", str(work)),
                        (1, "claude-uuid", "요청 번호 결정", "2026-01-01T00:00:02Z", str(work)),
                        (2, "rollout-y", "기타 대화", "2026-01-01T00:00:03Z", str(work))])
                    db.execute("INSERT INTO thread_ids VALUES(1,'codex-thread',NULL)")
                    db.execute("INSERT INTO thread_ids VALUES(3,'codex-other',NULL)")
                    db.executemany("INSERT INTO messages(sid,role,body,stamp,native_id) VALUES(?,?,?,?,?)", [
                        (1, "user", "응답은 최대 4,000자로 자른다", "2026-01-01T00:00:01Z", "a"),
                        (2, "user", "요청 번호는 REQ-6자리", "2026-01-01T00:00:02Z", "b"),
                        (3, "user", "다른 이야기", "2026-01-01T00:00:03Z", "c")])

                # candidates: none / single text match
                self.assertEqual(peer.find_peer_sessions("없는말", "GPT")["recommendation"], "none")
                found = peer.find_peer_sessions("4,000자", "GPT")
                self.assertEqual((found["recommendation"], found["candidates"][0]["session_id"]), ("single", 1))

                with self.assertRaises(PermissionError):
                    peer.create_request(1, "검토해 줘", "Claude")
                first = peer.create_request(1, "4,000자 결정을 검토해 줘", "Claude", "my-session", "k1", True)
                self.assertEqual((first["code"], first["status"]), ("REQ-000001", "queued"))
                again = peer.create_request(1, "같은 요청 재시도", "Claude", "my-session", "k1", True)
                self.assertEqual(again["code"], "REQ-000001")  # same client_key -> same request

                calls = []

                def fake_codex(command, **kwargs):
                    calls.append(command)
                    Path(command[command.index("-o") + 1]).write_text("결정은 타당합니다.", encoding="utf8")
                    with open(root / "delegated-mcp.log", "a", encoding="utf8") as log:
                        log.write("x pid=1 actor=gpt request=REQ-000001 read_only=1 start delegated=1\n")
                    return subprocess.CompletedProcess(command, 0, '{"type":"thread.started","thread_id":"fork-1"}\n', "")

                req = peer.claim_next()
                self.assertIsNone(peer.claim_next())  # a claimed request is not handed out twice
                self.assertEqual(peer.execute(req, run=fake_codex), "done")
                command = calls[0]
                self.assertEqual(command[command.index("-s") + 1], "read-only")
                self.assertIn('windows.sandbox="unelevated"', command)
                self.assertTrue(any("--read-only" in part and "REQ-000001" in part for part in command))
                self.assertEqual(command[-3:-1], ["fork", "codex-thread"])
                self.assertIn("REQ-000001", command[-1])
                for _ in range(2):  # fetching again never re-runs
                    reply = peer.get_request("REQ-000001")
                    self.assertEqual((reply["status"], reply["reply"], reply["fork_native_id"], reply["read_only_verified"]),
                                     ("done", "결정은 타당합니다.", "fork-1", True))
                self.assertIsNone(peer.claim_next())
                self.assertEqual(len(calls), 1)
                # the review fork joins the conversation but is never used as the base for the next request
                with storage.connect() as db:
                    db.execute("INSERT INTO sessions(repo,source,title,updated,cwd) VALUES(2,'rollout-fork','응답 길이 결정','2026-01-02T00:00:00Z',?)", (str(work),))
                    fork_sid = db.execute("SELECT id FROM sessions WHERE source='rollout-fork'").fetchone()[0]
                    db.execute("INSERT INTO thread_ids VALUES(?,'fork-1','codex-thread')", (fork_sid,))
                    self.assertEqual(peer.target_info(db, fork_sid)["native"], "codex-thread")

                # Claude target: strict read-only MCP config, fork, prompt after --
                second = peer.create_request(2, "REQ 형식 검토", "GPT", confirmed_by_user=True)

                def fake_claude(command, **kwargs):
                    calls.append(command)
                    return subprocess.CompletedProcess(command, 0, json.dumps({"session_id": "fork-2", "result": "좋습니다."}), "")

                self.assertEqual(peer.execute(peer.claim_next(), run=fake_claude), "done")
                command = calls[-1]
                for flag in ("--fork-session", "--strict-mcp-config", "--mcp-config"):
                    self.assertIn(flag, command)
                self.assertEqual(command[command.index("--resume") + 1], "claude-uuid")
                self.assertNotIn("Write", command[command.index("--allowedTools") + 1])
                self.assertEqual(command[-2], "--")
                config = json.loads(Path(command[command.index("--mcp-config") + 1]).read_text(encoding="utf8"))
                self.assertIn("--read-only", config["mcpServers"]["session-archive"]["args"])
                result = peer.get_request(second["code"])
                self.assertEqual((result["status"], result["read_only_verified"]), ("done", False))
                self.assertIn("검토 모드로 시작했다는 기록", result["error"])

                # interrupted run -> unknown, never re-run; cancel; daily limit
                third = peer.create_request(3, "다시", "Claude", confirmed_by_user=True)
                peer.claim_next()
                self.assertEqual(peer.recover_interrupted(), 1)
                self.assertEqual(peer.get_request(third["code"])["status"], "unknown")
                self.assertIsNone(peer.claim_next())
                fourth = peer.create_request(3, "취소할 것", "Claude", confirmed_by_user=True)
                peer.cancel_request(fourth["code"])
                self.assertEqual(peer.get_request(fourth["code"])["status"], "cancelled")
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('peer-daily-limit','3')")
                with self.assertRaises(PermissionError):
                    peer.create_request(3, "한도 초과", "Claude", confirmed_by_user=True)

                # web pages
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                self.assertEqual(client.get("/settings/requests").headers["Location"], "/requests")
                page = client.get("/requests").get_data(as_text=True)
                self.assertIn('href="/requests" aria-current="page">요청', page)  # top menu item
                self.assertIn('href="/requests/REQ-000001"', page)
                self.assertIn("결과 확인 필요", page)
                self.assertNotIn("결정은 타당합니다.", page)  # answers live on the detail page
                problems = client.get("/requests?status=problem").get_data(as_text=True)
                self.assertIn("REQ-000003", problems)
                self.assertNotIn('href="/requests/REQ-000001"', problems)
                self.assertNotIn('href="/requests/REQ-000001"', client.get("/requests?dir=g2c").get_data(as_text=True))
                detail = client.get("/requests/REQ-000001").get_data(as_text=True)
                self.assertIn("결정은 타당합니다.", detail)
                self.assertIn("4,000자 결정을 검토해 줘", detail)
                self.assertEqual(client.get("/requests/REQ-999999").status_code, 404)
                self.assertIn('href="/requests/REQ-000001"', client.get("/session/1").get_data(as_text=True))
                self.assertNotIn(">요청", client.get("/settings").get_data(as_text=True).split('class="tabs"')[1].split("</nav>")[0])

    def test_sequential_work_steps_in_a_git_project(self):
        import subprocess
        import peer
        import work

        def git(cwd, *args):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                                  cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True).stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            (repo / "templates").mkdir(parents=True)
            (repo / "templates" / "page.html").write_text("<p>v1</p>\n", encoding="utf8")
            (repo / "app.py").write_text("print('v1')\n", encoding="utf8")
            git(repo, "init", "-q")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "init")
            exe = root / "fake.exe"
            exe.write_text("")
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"), \
                    patch.object(peer, "executable", return_value=str(exe)):
                storage.initialize()
                with self.assertRaises(ValueError):
                    work.save_project("x", str(repo / "templates"), {})  # not the repository top
                pid = work.save_project("demo", str(repo), {"Claude": ["templates/*"], "GPT": ["*.py"]},
                                        {"Claude": ["python -m unittest"]})
                self.assertEqual(work.list_projects()[0]["roles"]["GPT"], ["*.py"])

                # step 1: Claude asks Codex; waits for approval; the project takes one open step only
                step = work.create_work_request("demo", "app.py를 v2로", "Claude")
                self.assertEqual((step["status"], step["mode"], step["target_app"]), ("awaiting", "work", "GPT"))
                self.assertIn("/requests/REQ-000001", step["approval_url"])
                with self.assertRaises(PermissionError):
                    work.create_work_request("demo", "또 다른 일", "Claude")
                self.assertIsNone(peer.claim_next())  # not approved: never runs
                work.decide("REQ-000001", False)
                self.assertEqual(peer.get_request("REQ-000001")["status"], "rejected")
                step = work.create_work_request(pid, "app.py를 v2로", "Claude")
                work.decide(step["code"], True)
                with self.assertRaises(ValueError):
                    work.decide(step["code"], True)

                calls = []

                def fake_codex(command, **kwargs):
                    calls.append(command)
                    (Path(kwargs["cwd"]) / "app.py").write_text("print('v2')\n", encoding="utf8")
                    Path(command[command.index("-o") + 1]).write_text("app.py를 v2로 바꿨습니다.", encoding="utf8")
                    return subprocess.CompletedProcess(command, 0, '{"type":"thread.started","thread_id":"codex-worker"}\n', "")

                self.assertEqual(peer.execute(peer.claim_next(), run=fake_codex), "done")
                command = calls[-1]
                self.assertEqual(command[command.index("-s") + 1], "workspace-write")
                self.assertIn('windows.sandbox="unelevated"', command)
                self.assertTrue(any("--read-only" in part for part in command))
                done = peer.get_request(step["code"])
                self.assertEqual(done["changed_files"], ["app.py", "docs/handoff/REQ-000002.md"])
                self.assertEqual(done["outside_role"], [])
                self.assertTrue(done["result_commit"])
                self.assertEqual(git(repo, "status", "--porcelain"), "")
                handoff = (repo / "docs" / "handoff" / "REQ-000002.md").read_text(encoding="utf8")
                self.assertIn("app.py를 v2로 바꿨습니다.", handoff)
                self.assertIn("REQ-000002", git(repo, "log", "-1", "--format=%B"))
                self.assertEqual(work.get_project(pid)["workers"], {"GPT": "codex-worker"})

                # step 2: Codex hands to Claude, who also touches a file outside its paths -> review, no commit
                step = work.create_work_request("demo", "page.html을 v2로", "GPT")
                work.decide(step["code"], True)

                def fake_claude(command, **kwargs):
                    calls.append(command)
                    self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
                    (Path(kwargs["cwd"]) / "templates" / "page.html").write_text("<p>v2</p>\n", encoding="utf8")
                    (Path(kwargs["cwd"]) / "app.py").write_text("print('touched')\n", encoding="utf8")
                    return subprocess.CompletedProcess(command, 0, json.dumps({"session_id": "claude-worker", "result": "바꿨습니다."}), "")

                self.assertEqual(peer.execute(peer.claim_next(), run=fake_claude), "review")
                command = calls[-1]
                allowed = command[command.index("--allowedTools") + 1].split(",")
                self.assertIn("Write(./**)", allowed)
                self.assertNotIn("Write", allowed)
                self.assertIn("Bash(python -m unittest:*)", allowed)
                review = peer.get_request(step["code"])
                self.assertEqual(review["outside_role"], ["app.py"])
                self.assertIsNone(review["result_commit"])
                with self.assertRaises(PermissionError):
                    work.create_work_request("demo", "다음", "Claude")  # still open
                self.assertEqual(work.resolve_review(step["code"], False, recheck=True), "review")  # still outside
                (repo / "app.py").write_text(git(repo, "show", "HEAD:app.py"), encoding="utf8")  # user reverts it
                self.assertEqual(work.resolve_review(step["code"], False, recheck=True), "done")
                self.assertEqual(peer.get_request(step["code"])["outside_role"], [])
                self.assertEqual(peer.get_request(step["code"])["status"], "done")
                self.assertNotIn("app.py", git(repo, "show", "--name-only", "--format=", "HEAD"))
                self.assertEqual(git(repo, "status", "--porcelain"), "")

                # step 3: Codex again resumes its worker session; a dirty tree refuses to start
                step = work.create_work_request("demo", "app.py 정리", "Claude")
                work.decide(step["code"], True)
                (repo / "notes.txt").write_text("사용자 메모", encoding="utf8")
                self.assertEqual(peer.execute(peer.claim_next(), run=fake_codex), "failed")
                self.assertIn("커밋되지 않은 변경", peer.get_request(step["code"])["error"])
                (repo / "notes.txt").unlink()
                step = work.create_work_request("demo", "app.py 정리", "Claude")
                work.decide(step["code"], True)
                peer.execute(peer.claim_next(), run=fake_codex)
                self.assertEqual(calls[-1][-3:-1], ["resume", "codex-worker"])

                # web: projects tab, approval card, decide route
                step = work.create_work_request("demo", "웹에서 승인할 단계", "GPT")
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                with client.session_transaction() as session:
                    token = session["csrf"]
                self.assertIn("demo", client.get("/settings/projects").get_data(as_text=True))
                page = client.get(f"/requests/{step['code']}").get_data(as_text=True)
                self.assertIn("승인하고 실행", page)
                client.post(f"/requests/{step['code']}/decide", data={"action": "approve", "csrf": token})
                self.assertEqual(peer.get_request(step["code"])["status"], "queued")
                self.assertIn('class="badge accent">작업</span><b>demo</b>', client.get("/requests").get_data(as_text=True))

    def test_mcp_client_detection(self):
        with patch.object(mcp_server.os, "environ", {"SESSION_ARCHIVE_CLIENT": "gpt"}):
            self.assertEqual(mcp_server.detect_client(), "gpt")
        with patch.object(mcp_server.os, "environ", {"SESSION_ARCHIVE_CLIENT": "web"}), \
                patch.object(mcp_server, "ancestor_names", return_value=["python.exe", "codex.exe"]):
            self.assertEqual(mcp_server.detect_client(), "gpt")
        with patch.object(mcp_server.os, "environ", {}):
            with patch.object(mcp_server, "ancestor_names", return_value=["python.exe", "claude.exe"]):
                self.assertEqual(mcp_server.detect_client(), "claude")
            with patch.object(mcp_server, "ancestor_names", return_value=["python.exe", "chatgpt.exe"]):
                self.assertEqual(mcp_server.detect_client(), "gpt")
            with patch.object(mcp_server, "ancestor_names", return_value=["python.exe", "explorer.exe"]):
                self.assertEqual(mcp_server.detect_client(), "mcp")
            with patch.object(mcp_server, "ancestor_names", side_effect=OSError):
                self.assertEqual(mcp_server.detect_client(), "mcp")

    def test_groups_keywords_proposals_search_and_web(self):
        import groups

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                with storage.connect() as db:
                    # 1,2: one Claude conversation (2 forks 1); 3: Claude; 4: GPT; 5: GPT without the text
                    db.executemany("INSERT INTO sessions(repo,source,title,updated) VALUES(?,?,?,?)", [
                        (1, "a", "라인 점검", "2026-01-01T00:00:01Z"), (1, "a-fork", "라인 점검", "2026-01-01T00:00:05Z"),
                        (1, "b", "회의록", "2026-01-01T00:00:03Z"), (2, "c", "설비 메모", "2026-01-01T00:00:04Z"),
                        (2, "d", "기타", "2026-01-01T00:00:02Z")])
                    db.executemany("INSERT INTO thread_ids VALUES(?,?,?)", [(1, "a", None), (2, "a-fork", "a")])
                    db.executemany("INSERT INTO messages(sid,role,body,stamp,native_id) VALUES(?,?,?,?,?)", [
                        (1, "user", "3공장 5라인 상태", "2026-01-01T00:00:01Z", "m1"),
                        (2, "user", "3공장 5라인 상태", "2026-01-01T00:00:01Z", "m1"),
                        (2, "assistant", "3-5 라인은 정상입니다", "2026-01-01T00:00:05Z", "m2"),
                        (3, "user", "3-5 회의 내용 정리", "2026-01-01T00:00:03Z", "m3"),
                        (4, "user", "메모: 3-5 설비 교체", "2026-01-01T00:00:04Z", "g1"),
                        (5, "user", "다른 이야기", "2026-01-01T00:00:02Z", "g2")])
                gid = groups.create_group("생산라인", "공장 라인 운영")
                with self.assertRaises(ValueError):
                    groups.create_group("생산라인")
                result = groups.edit_keywords(gid, add=[{"term": "3-5", "note": "3공장 5라인"}], actor="claude")
                self.assertEqual(result["added"], ["3-5"])
                groups.edit_keywords(gid, add=[{"term": "3-5", "note": "3공장 5번 라인"}], actor="gpt")
                self.assertEqual(groups.list_groups()["groups"][0]["keywords"][0]["note"], "3공장 5번 라인")
                self.assertEqual(groups.find_groups("3-5")[0]["id"], gid)
                self.assertEqual(groups.find_groups("5번")[0]["reasons"], ["키워드 '3-5'의 뜻"])  # through the keyword note
                # assigning via the fork record covers the whole conversation
                groups.set_session_groups(2, add=[gid], actor="claude")
                self.assertEqual([g["id"] for g in groups.session_groups(1)], [gid])
                self.assertEqual(groups.list_groups()["groups"][0]["conversations"], 1)
                self.assertEqual(groups.list_groups()["unclassified"], 3)

                found = groups.search("3-5")
                self.assertEqual([(r["id"], r["tier"]) for r in found["results"]], [(1, 1), (4, 3), (3, 3)])
                # a newer group member without the text must not outrank the one that mentions it
                with storage.connect() as db:
                    db.execute("INSERT INTO sessions(repo,source,title,updated) VALUES(1,'new','최근 잡담','2026-02-01T00:00:00Z')")
                    newer = db.execute("SELECT id FROM sessions WHERE source='new'").fetchone()[0]
                    db.execute("INSERT INTO messages(sid,role,body,stamp) VALUES(?,'user','무관한 이야기','')", (newer,))
                groups.set_session_groups(newer, add=[gid], actor="claude")
                ranked = groups.search("3-5")["results"]
                self.assertEqual([(r["id"], r["tier"], r["text_match"]) for r in ranked[:2]], [(1, 1, True), (newer, 1, False)])
                groups.set_session_groups(newer, remove=[gid], actor="claude")
                with storage.connect() as db:
                    db.execute("DELETE FROM group_changes WHERE sid=?", (newer,))
                    db.execute("DELETE FROM messages WHERE sid=?", (newer,))
                    db.execute("DELETE FROM sessions WHERE id=?", (newer,))
                first = found["results"][0]
                self.assertEqual(first["groups"], [{"id": gid, "name": "생산라인"}])
                self.assertEqual(first["hit_count"], 1)
                self.assertEqual(first["hits"][0]["timeline_offset"], 1)
                self.assertIn("3-5 라인은", first["hits"][0]["snippet"])
                self.assertEqual([r["id"] for r in groups.search("3-5", group_ids=[gid], include_ungrouped=False)["results"]], [1])
                self.assertEqual([r["id"] for r in groups.search("", unclassified=True)["results"]], [4, 3, 5])
                self.assertEqual(len(mcp_server.search_sessions("3-5")["results"]), 3)

                # proposal: AI suggests, user unticks one session and one keyword, approval assigns the rest
                p = groups.propose_group("회의", "회의 기록", [{"term": "회의록"}, {"term": "미팅"}], [3, 4], "회의 대화가 많음", actor="gpt")
                p = groups.propose_group("회의", keywords=[{"term": "안건"}], session_ids=[5], actor="claude")
                self.assertEqual(len(p["sessions"]), 3)
                self.assertEqual(len(groups.list_groups()["pending_proposals"]), 1)
                with self.assertRaises(ValueError):
                    groups.propose_group("생산라인")
                new = groups.approve_proposal(p["id"], "회의", "회의 기록", [3, 5], ["회의록", "안건"])
                self.assertEqual({g["id"] for g in groups.session_groups(3)}, {new})
                self.assertEqual(groups.session_groups(4), [])
                terms = {k["term"] for k in groups.list_groups()["groups"][1]["keywords"]}
                self.assertEqual((groups.list_groups()["groups"][1]["name"], terms), ("회의", {"회의록", "안건"}))
                with self.assertRaises(ValueError):
                    groups.approve_proposal(p["id"], "회의2", "", [], [])

                # history + undo of an AI change
                change = next(c for c in groups.changes() if c["action"] == "assign" and c["actor"] == "claude")
                groups.revert_change(change["id"])
                self.assertEqual(groups.session_groups(1), [])
                self.assertFalse(next(c for c in groups.changes() if c["id"] == change["id"])["reversible"])
                change = next(c for c in groups.changes() if c["action"] == "keyword_update")
                groups.revert_change(change["id"])
                self.assertEqual(groups.list_groups()["groups"][0]["keywords"][0]["note"], "3공장 5라인")

                # web pages
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                with client.session_transaction() as session:
                    token = session["csrf"]
                page = client.get("/settings/groups").get_data(as_text=True)
                self.assertIn("생산라인", page)
                self.assertIn("되돌리기", page)
                client.post("/settings/groups", data={"name": "기타", "csrf": token})
                other = next(g["id"] for g in groups.list_groups()["groups"] if g["name"] == "기타")
                client.post(f"/settings/groups/{other}", data={"action": "keyword-add", "term": "x", "note": "y", "csrf": token})
                self.assertEqual(next(g for g in groups.list_groups()["groups"] if g["id"] == other)["keywords"][0]["source"], "web")
                client.post("/session/4/groups", data={"group": [str(gid), str(other)], "csrf": token})
                self.assertEqual({g["id"] for g in groups.session_groups(4)}, {gid, other})
                self.assertIn('class="badge tag"', client.get("/session/4").get_data(as_text=True))
                listing = client.get(f"/sessions?group={gid}").get_data(as_text=True)
                self.assertIn("설비 메모", listing)
                self.assertNotIn("회의록", listing.split("session-groups")[1])
                # group picker on each list row; saving returns to the same list, not the session page
                listing = client.get("/sessions?repo=2").get_data(as_text=True)
                self.assertIn('popovertarget="pick-5"', listing)
                self.assertIn('name="next" value="/sessions?repo=2"', listing)
                response = client.post("/session/5/groups", data={"group": [str(other)], "next": "/sessions?repo=2", "csrf": token})
                self.assertEqual(response.headers["Location"], "/sessions?repo=2#s5")
                self.assertEqual([g["id"] for g in groups.session_groups(5)], [other])
                response = client.post("/session/5/groups", data={"group": [], "next": "//evil.example/", "csrf": token})
                self.assertEqual(response.headers["Location"], "/session/5")
                self.assertEqual(groups.session_groups(5), [])
                client.post(f"/settings/groups/{other}", data={"action": "delete", "csrf": token})
                self.assertTrue(any(g["id"] == other for g in groups.list_groups()["groups"]))  # needs confirm
                client.post(f"/settings/groups/{other}", data={"action": "delete", "confirm": "1", "csrf": token})
                self.assertFalse(any(g["id"] == other for g in groups.list_groups()["groups"]))
                p2 = groups.propose_group("신규", session_ids=[5], actor="gpt")
                self.assertIn("검토하기", client.get("/settings/groups").get_data(as_text=True))
                self.assertIn('name="session" value="5" checked', client.get(f"/settings/proposals/{p2['id']}").get_data(as_text=True))
                client.post(f"/settings/proposals/{p2['id']}", data={"action": "reject", "csrf": token})
                self.assertEqual(groups.proposal(p2["id"])["status"], "rejected")

    def test_gpt_markdown_in_session_detail(self):
        from flask import render_template

        body = "## 결과\n\n**확인**\n\n| A | B |\n|---|---|\n|1|2|\n\n```python\nprint(1)\n```\n\n<script>alert(1)</script>"
        messages = [dict(body=body, role=role, stamp="", branch=None, boundary=False)
                    for role in ("user", "assistant")]
        app, _ = server.create_app()
        with app.test_request_context():
            page = render_template("archive.html", view="detail",
                                   data=dict(id=1, app="GPT", messages=messages, record_count=1))
        self.assertEqual(page.count("<h2>결과</h2>"), 1)
        self.assertIn("<strong>확인</strong>", page)
        self.assertIn("<table>", page)
        self.assertIn("data-copy-code", page)
        self.assertIn("<pre>## 결과", page)
        self.assertNotIn("<script>alert", page)

    def test_claude_markdown_theme_in_session_detail(self):
        from flask import render_template

        messages = [dict(body="**굵게**\n\n```js\nlet a = 1\n```", role=role, stamp="", branch=None, boundary=False)
                    for role in ("user", "assistant")]
        app, _ = server.create_app()
        with app.test_request_context():
            page = render_template("archive.html", view="detail",
                                   data=dict(id=1, app="Claude", messages=messages, record_count=1))
            index = render_template("archive.html", view="login")
        self.assertIn("chat.css", page)
        self.assertIn('<div class="chat chat-claude">', page)
        self.assertEqual(page.count("<strong>굵게</strong>"), 1)
        self.assertIn("<pre>**굵게**", page)
        self.assertIn("data-copy-code", page)
        self.assertNotIn("chat.css", index)
        self.assertIn("theme.css", index)

    def test_settings_page_saves_theme_and_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                self.assertEqual(storage.ui_preferences(), {"theme": "forest", "mode": "system"})
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                client.post("/login", data={"password": "pass", "csrf": token})
                with client.session_transaction() as session:
                    token = session["csrf"]
                page = client.get("/settings").get_data(as_text=True)
                self.assertIn('data-theme="forest" data-mode="system"', page)
                self.assertEqual(page.count('name="theme"'), len(storage.THEMES))
                for theme in ("tidal", "iris", "ember", "cherry"):
                    self.assertIn(f'class="preview" data-theme="{theme}"', page)
                    for mode in storage.MODES:
                        client.post("/settings", data={"theme": theme, "mode": mode, "csrf": token})
                        self.assertEqual(storage.ui_preferences(), {"theme": theme, "mode": mode})
                self.assertEqual(client.post("/settings", data={"theme": "bogus", "mode": "dark", "csrf": token}).status_code, 400)
                client.post("/settings", data={"theme": "paper", "mode": "dark", "csrf": token})
                self.assertEqual(storage.ui_preferences(), {"theme": "paper", "mode": "dark"})
                page = client.get("/").get_data(as_text=True)
                self.assertIn('data-theme="paper" data-mode="dark"', page)

    def test_dashboard_storage_and_collection_buckets(self):
        from datetime import datetime, timedelta, timezone
        import dashboard_view

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                now = datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)
                with storage.connect() as db:
                    db.execute("INSERT INTO sessions(repo,source) VALUES(1,'c'),(2,'g')")
                    db.executemany("INSERT INTO messages(sid,role,body,stamp) VALUES(?,?,?,'')",
                                   [(1, "user", "가나"), (2, "user", "abc")])
                    storage.record_collection(db, 0, now - timedelta(minutes=30))
                    db.execute("INSERT INTO messages(sid,role,body,stamp) VALUES(1,'assistant','xyz','')")
                    storage.record_collection(db, 2, now - timedelta(minutes=1))
                    storage.record_collection(db, 3, now)  # nothing new: no row
                    storage.record_collection(db, 0, now - timedelta(hours=5))  # outside the window
                    self.assertEqual(db.execute("SELECT count(*) FROM collection_log").fetchone()[0], 5)
                with storage.connect() as db:
                    # Conversation time: a fork copy (same native_id) counts once; old stamps fall outside.
                    db.execute("INSERT INTO sessions(repo,source) VALUES(1,'fork')")
                    db.executemany("UPDATE messages SET stamp=?,native_id=? WHERE id=?", [
                        ("2026-01-01T11:41:00.000Z", "u1", 1), ("2026-01-01T12:01:30Z", None, 2),
                        ("2025-12-31T00:00:00Z", "a1", 3)])
                    db.execute("""INSERT INTO messages(sid,role,body,stamp,native_id)
                                  VALUES(3,'user','가나','2026-01-01T11:41:00.000Z','u1')""")
                    # Review requests by sending app: two from Claude in one bucket, one from GPT, one too old.
                    db.executemany("""INSERT INTO peer_requests(created,updated,requester_app,target_app,
                                      target_native,target_cwd,request) VALUES(?,?,?,?,?,?,?)""", [
                        ("2026-01-01T12:02:00+00:00", "x", "Claude", "GPT", "t", "c", "r"),
                        ("2026-01-01T12:04:00+00:00", "x", "Claude", "GPT", "t", "c", "r"),
                        ("2026-01-01T11:00:00+00:00", "x", "GPT", "Claude", "t", "c", "r"),
                        ("2026-01-01T08:00:00+00:00", "x", "GPT", "Claude", "t", "c", "r")])
                data = storage.dashboard(now)
                claude, gpt = data["repos"]
                self.assertEqual([b["messages"] for b in claude["requested"]["buckets"][-2:]], [0, 2])
                self.assertEqual((claude["requested"]["messages"], gpt["requested"]["messages"]), (2, 1))
                self.assertEqual((claude["app"], claude["messages"], claude["bytes"]), ("Claude", 3, 15))
                self.assertEqual(len(claude["collected"]["buckets"]), 18)
                self.assertEqual(data["end"], datetime(2026, 1, 1, 12, 10, tzinfo=timezone.utc))
                self.assertEqual([b["bytes"] for b in claude["collected"]["buckets"][-4:]], [6, 0, 0, 3])
                self.assertEqual((gpt["collected"]["messages"], gpt["collected"]["bytes"]), (1, 3))
                self.assertEqual([b["messages"] for b in claude["talked"]["buckets"][-4:]], [0, 1, 0, 0])
                self.assertEqual((claude["talked"]["messages"], gpt["talked"]["messages"]), (1, 1))
                board = dashboard_view.build(data)
                self.assertEqual(board["stores"][0]["size"], "15 B")
                talked, collected, requested = board["charts"]
                self.assertEqual((talked["key"], collected["key"], requested["key"]), ("talked", "collected", "requested"))
                self.assertEqual([s["name"] for s in requested["series"]], ["Claude → GPT", "GPT → Claude"])
                self.assertEqual([t["label"] for t in requested["ticks"]], ["0건", "1건", "2건"])
                self.assertEqual(requested["columns"], ["Claude → GPT 요청", "GPT → Claude 요청"])
                self.assertEqual(requested["rows"][0]["cells"], ["2건", "0건"])  # newest bucket first
                self.assertEqual(requested["payload"]["series"][0]["values"][-1]["text"], "2건")
                self.assertEqual(len(talked["rows"][0]["cells"]), 4)  # message count + size per app
                self.assertEqual([s["name"] for s in talked["series"]], ["Claude", "GPT"])
                self.assertEqual(len(talked["series"][0]["points"].split()), 18)
                self.assertEqual(len(talked["payload"]["xs"]), 18)
                labels = [s["label_y"] for s in collected["series"]]
                self.assertGreaterEqual(abs(labels[0] - labels[1]), dashboard_view.LABEL_GAP)
                with storage.connect() as db:
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                client = server.create_app()[0].test_client()
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                response = client.post("/login", data={"password": "pass", "csrf": token})
                self.assertEqual(response.headers["Location"], "/")
                page = client.get("/").get_data(as_text=True)
                self.assertIn("대화량", page)
                self.assertEqual(page.count('class="line-chart"'), 3)
                self.assertIn("대화 목록", client.get("/sessions").get_data(as_text=True))

    def test_grouping_uses_thread_lineage_and_preserves_detail_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                with storage.connect() as db:
                    for number, (thread, parent) in enumerate([
                        ("root", None), ("root", None), ("child", "root"),
                        ("nested", "child"), ("unrelated", None)
                    ], 1):
                        path = root / f"{number}.jsonl"
                        meta = {"id": thread, "forked_from_id": parent}
                        message = {"type":"message", "role":"user", "content":f"record-{number}"}
                        path.write_text(json.dumps({"type":"session_meta", "payload":meta}) + "\n"
                                        + json.dumps({"type":"response_item", "payload":message}) + "\n")
                        storage.import_file(db, 2, "GPT", path, {thread:"Same title"})
                self.assertEqual(len(storage.sessions(2, "Same title")), 2)
                self.assertEqual(storage.repositories()[1]["sessions"], 2)
                hit, = storage.sessions(2, "record-4")
                self.assertEqual(hit["record_count"], 4)
                for sid in range(1, 5):
                    data = storage.read_session(sid)
                    self.assertEqual([r["id"] for r in data["records"]], [1,2,3,4])
                    self.assertEqual(data["messages"][0]["body"], f"record-{sid}")
                with storage.connect() as db:
                    db.executemany("""INSERT INTO messages(sid,role,stamp,body,native_id)
                                      VALUES(?,'user',?,?,?)""", [
                        (1, "2026-01-01T00:00:01Z", "shared", "m1"),
                        (3, "2026-01-01T00:00:02Z", "shared", "m1"),
                        (3, "2026-01-01T00:00:03Z", "new reply", "m2"),
                        (1, "2026-01-01T00:00:04Z", "shared", "m3"),
                    ])
                for sid in range(1, 5):
                    timeline = storage.conversation_timeline(sid)["messages"]
                    self.assertEqual([(m["body"], m["branch"]) for m in timeline if m["stamp"]],
                                     [("shared", None), ("new reply", 3), ("shared", None)])
                    messages = []
                    offset = 0
                    while offset is not None:
                        page = mcp_server.read_session(sid, offset, 2)
                        messages.extend(page["messages"])
                        offset = page["next_offset"]
                    self.assertEqual([m["id"] for m in timeline], [m["id"] for m in messages])
                    self.assertEqual([m["branch_id"] for m in messages if m["branch_start"]], [3, 4])
                    self.assertEqual(page["total_messages"], len(messages))

    def test_claude_forks_group_by_copied_message_uuids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                def line(uuid, role, text, second):
                    return {"type": role, "uuid": uuid, "timestamp": f"2026-01-01T00:00:{second:02}Z",
                            "message": {"role": role, "content": text}}
                base = [line("u1", "user", "question", 1), line("a1", "assistant", "answer", 2)]
                files = {
                    "original": base + [line("u2", "user", "original follow-up", 3)],
                    "fork": base + [line("u3", "user", "fork follow-up", 4)],
                    "fork-of-fork": base + [line("u3", "user", "fork follow-up", 4),
                                            line("u4", "user", "nested follow-up", 5)],
                    "other": [line("x1", "user", "unrelated", 6)],
                }
                with storage.connect() as db:
                    for name, rows in files.items():
                        path = root / f"{name}.jsonl"
                        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
                        storage.import_file(db, 1, "Claude", path)
                    storage.link_claude_forks(db, 1, {"original": 1, "fork": 2, "fork-of-fork": 3})
                    storage.link_claude_forks(db, 1, {"original": 1, "fork": 2, "fork-of-fork": 3})
                    links = dict(db.execute("""SELECT s.source,t.parent FROM thread_ids t
                                               JOIN sessions s ON s.id=t.sid""").fetchall())
                self.assertEqual(links, {"original": None, "fork": "original", "fork-of-fork": "fork"})
                self.assertEqual(storage.repositories()[0]["sessions"], 2)
                hit, = storage.sessions(1, "question")
                self.assertEqual(hit["record_count"], 3)
                timeline = storage.conversation_timeline(1)["messages"]
                self.assertEqual([(m["body"], m["branch"]) for m in timeline],
                                 [("question", None), ("answer", None), ("original follow-up", None),
                                  ("fork follow-up", 2), ("nested follow-up", 3)])

    def test_titles_backfill_and_rename_without_new_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                path = root / "example.jsonl"
                with storage.connect() as db:
                    path.write_text('\n'.join(map(json.dumps, [
                        {"type":"user","message":{"role":"user","content":"first prompt"}},
                        {"type":"custom-title","sessionId":"example","customTitle":"Claude name"}
                    ])) + '\n', encoding="utf8")
                    storage.import_file(db, 1, "Claude", path)
                    db.execute("DELETE FROM settings WHERE key LIKE 'title-scan:%'")
                    db.execute("UPDATE sessions SET title='first prompt'")
                    db.commit()
                    self.assertEqual(storage.import_file(db, 1, "Claude", path), (0, 0))
                    self.assertEqual(storage.sessions(1, "Claude name")[0]["title"], "Claude name")
                    path.write_text('\n'.join(map(json.dumps, [
                        {"type":"session_meta","payload":{"id":"thread"}},
                        {"type":"response_item","payload":{"type":"message","role":"user","content":"prompt"}}
                    ])) + '\n', encoding="utf8")
                    storage.import_file(db, 2, "GPT", path, {"thread":"Old title"})
                    self.assertEqual(storage.import_file(db, 2, "GPT", path, {"thread":"New title"}), (0, 0))
                    self.assertEqual(storage.sessions(2, "New title")[0]["title"], "New title")

    def test_incremental_import_and_web_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(storage, "HOME", root), patch.object(storage, "DB", root / "db.sqlite3"):
                storage.initialize()
                path = root / "chat.jsonl"
                msg = {"type": "user", "message": {"role": "user", "content": "검색 <script>"}}
                line = json.dumps(msg).encode() + b"\n"
                path.write_bytes(line + line[:15])
                with storage.connect() as db:
                    self.assertEqual(storage.import_file(db, 1, "Claude", path), (1, 0))
                    with path.open("ab") as stream:
                        stream.write(line[15:])
                    self.assertEqual(storage.import_file(db, 1, "Claude", path), (1, 0))
                    self.assertEqual(storage.import_file(db, 1, "Claude", path), (0, 0))
                    path.write_bytes(line)
                    self.assertEqual(storage.import_file(db, 1, "Claude", path), (1, 0))
                    db.execute("INSERT INTO settings VALUES('password',?)", (generate_password_hash("pass"),))
                self.assertEqual(len(storage.read_session(1)["messages"]), 1)
                self.assertEqual(len(storage.sessions(1, "검색")), 1)
                client = server.create_app()[0].test_client()
                self.assertEqual(client.get("/session/1").status_code, 302)
                client.get("/login")
                with client.session_transaction() as session:
                    token = session["csrf"]
                self.assertEqual(client.post("/login", data={"password": "pass"}).status_code, 403)
                client.post("/login", data={"password": "pass", "csrf": token})
                self.assertIn("대화 목록", client.get("/").get_data(as_text=True))
                self.assertIn("&lt;script&gt;", client.get("/session/1").get_data(as_text=True))
                with client.session_transaction() as session:
                    token = session["csrf"]
                listing = client.get("/sessions").get_data(as_text=True)
                self.assertNotIn("지금 수집", listing)
                self.assertNotIn("수집 일시정지</button>", listing)
                response = client.post("/repository/1", data={"pause": "1", "csrf": token})
                self.assertEqual(response.headers["Location"].split("?")[0], "/settings/collection")
                self.assertEqual(storage.repositories()[0]["paused"], 1)
                page = client.get("/settings/collection").get_data(as_text=True)
                self.assertIn("지금 수집", page)
                self.assertIn("수집 재개", page)
                self.assertIn("수집 일시정지됨", client.get("/sessions").get_data(as_text=True))
                self.assertEqual(client.post("/sync", data={"csrf": token}).headers["Location"].split("?")[0], "/settings/collection")
                self.assertEqual(client.post("/sync", data={"next": "dashboard", "csrf": token}).headers["Location"], "/")
                client.post("/logout", data={"csrf": token})
                self.assertEqual(client.get("/").status_code, 302)
