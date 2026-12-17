# 세션 보관함 작업 규칙

Claude Code와 Codex가 같이 따르는 규칙이다. 구조와 사용법은 README.md를 본다.

## 코드를 고친 뒤

1. 테스트를 실행한다.

   ```powershell
   .\.venv\Scripts\python.exe -m unittest -v
   ```

2. 테스트가 통과하면 웹 서버를 재시작한다. 실행 중인 서버는 시작할 때의 코드를 그대로 쓰므로, `server.py`, `storage.py`, `templates/`, `static/`을 고쳤다면 재시작해야 반영된다.

   ```powershell
   .\archive.cmd restart
   ```

   - 출력에 `Server started: http://127.0.0.1:4876`이 나오면 성공이다. `.\archive.cmd status`로 다시 확인할 수 있다.
   - 서버가 뜨지 않으면 명령이 실패하면서 `%LOCALAPPDATA%\SessionArchive\server.err.log`의 마지막 줄을 보여 준다.
   - 이 명령은 백그라운드 프로세스를 띄우고 127.0.0.1:4876에서 수신한다. 샌드박스가 막으면 사용자 승인을 받아 샌드박스 밖에서 실행한다.

3. `storage.py`나 `mcp_server.py`를 고쳤다면 MCP도 새 코드로 다시 띄워야 한다. MCP는 각 클라이언트가 띄운 stdio 프로세스라서 웹 서버 재시작으로는 바뀌지 않는다. 사용자에게 클라이언트에서 `session-archive` MCP를 다시 연결하거나 클라이언트를 다시 시작해 달라고 알린다.
   Claude 데스크톱 앱과 ChatGPT 앱은 앱 본체도 MCP 프로세스를 따로 띄워 호출을 처리하므로, 세션의 Reconnect만으로는 바뀌지 않는다. 이 두 앱은 트레이까지 완전히 종료한 뒤 다시 실행해 달라고 안내한다.

## 지키는 것

- 수집 DB(`%LOCALAPPDATA%\SessionArchive\archive.sqlite3`)의 기존 데이터를 지우거나 바꾸는 작업은 먼저 백업한다. 예: `sqlite3` `backup()`으로 `archive.before-<작업>.sqlite3`에 복사.
- 자동 시작 작업(`SessionArchiveServer`)을 지우거나 바꾸는 것은 사용자가 요청할 때만 한다.
