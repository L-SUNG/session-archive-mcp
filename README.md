# session-archive-mcp

Claude Code와 OpenAI Codex의 로컬 대화를 한곳에 모아 검색·분류하는 Windows용 보관함입니다. MCP 서버를 함께 제공해서, 두 AI가 지난 대화를 찾아 읽고 서로에게 검토를 요청하거나 개발 단계를 넘길 수 있습니다.

> A local archive for Claude Code and Codex sessions on Windows: Korean morpheme + BM25 search, classification groups, a small web UI, and an MCP server that lets both agents search past conversations, ask each other for reviews and hand off development steps.

- **수집**: `~/.claude/projects`와 `~/.codex/sessions`의 JSONL을 60초마다 SQLite로 모읍니다. 원본이 지워져도 보관됩니다.
- **검색**: SQLite FTS5와 BM25를 씁니다. 한국어는 형태소 분석기 [Kiwi](https://github.com/bab2min/kiwipiepy)로 맞춰서 조사·어미가 달라도 찾습니다.
- **분류 그룹**: 대화를 그룹에 넣고 키워드에 뜻을 붙여 둡니다. 예를 들어 `3-5`에 "3공장 5라인"이라는 뜻을 붙이면, AI가 그 뜻을 보고 검색 범위를 좁힙니다.
- **웹 화면**: `http://127.0.0.1:4876`에서 대시보드, 대화 목록, 검색, 요청, 설정을 씁니다.
- **MCP 서버**: stdio 방식이고 Claude Code, Claude Desktop, Codex에 등록할 수 있습니다.
- **AI 간 협업**: Claude와 Codex가 서로의 대화에 읽기 전용 검토를 요청합니다. 한 git 저장소에서 사용자 승인을 받아 개발 단계를 번갈아 넘길 수도 있습니다.

## 요구 사항

- Windows 10/11, PowerShell 5.1 이상
- Python 3.12 이상이 `python`으로 실행될 것 (3.12에서 시험했습니다)
- git
- 선택:
  - 대화를 만드는 [Claude Code](https://code.claude.com/docs) 또는 [Codex](https://developers.openai.com/codex/)
  - AI 간 검토·협업 기능을 쓰려면 두 CLI 모두

수집 경로와 실행 스크립트가 Windows 기준이라 macOS나 Linux는 지원하지 않습니다.

## 설치

```powershell
git clone https://github.com/L-SUNG/session-archive-mcp.git
cd session-archive-mcp
.\archive.cmd collect
```

`archive.cmd`는 처음 실행할 때 `.venv` 가상 환경을 만들고 `requirements.txt`를 설치합니다. `collect`는 현재 Windows 계정의 Claude Code·Codex 대화를 한 번 수집해 DB를 만듭니다.

데이터 위치는 `%LOCALAPPDATA%\SessionArchive\archive.sqlite3`입니다. 다른 위치를 쓰려면 환경 변수 `SESSION_ARCHIVE_HOME`을 지정하세요. 웹 서버와 MCP에 같은 값을 줘야 합니다.

### 웹 화면 (선택)

```powershell
.\archive.cmd password
.\archive.cmd start
.\archive.cmd autostart
```

- `password`: 웹 로그인 비밀번호(10자 이상)를 정합니다. 입력이 화면에 보이지 않으니 **사용자가 직접** 실행해야 합니다.
- `start`: 창 없이 서버를 띄웁니다. 서버가 도는 동안 60초마다 새 대화를 수집합니다.
- `autostart`: Windows 로그온 때 서버가 자동으로 뜨게 합니다. 작업 스케줄러에 `SessionArchiveServer`로 등록되며, 관리자 권한은 필요 없습니다.

웹 서버 없이 MCP만 써도 됩니다. 이 경우 새 대화는 `.\archive.cmd collect`를 실행할 때만 들어옵니다.

## MCP 등록

아래 명령은 저장소 폴더에서 실행합니다. 등록에는 **절대 경로**가 필요합니다.

```powershell
$py  = (Resolve-Path .\.venv\Scripts\python.exe).Path
$srv = (Resolve-Path .\mcp_server.py).Path
```

**Claude Code**

```powershell
claude mcp add --scope user --env SESSION_ARCHIVE_CLIENT=claude --transport stdio session-archive -- $py $srv
claude mcp get session-archive
```

**OpenAI Codex**

```powershell
codex mcp add session-archive --env SESSION_ARCHIVE_CLIENT=gpt -- $py $srv
codex mcp get session-archive
```

**Claude Desktop** — **설정 → 개발자 → 설정 편집**을 열고 `mcpServers`에 아래 항목을 추가합니다. 경로는 `$py`, `$srv` 값으로 바꾸고 `\`는 `\\`로 씁니다. 저장한 뒤에는 앱을 트레이까지 완전히 종료하고 다시 실행하세요.

```json
{
  "mcpServers": {
    "session-archive": {
      "command": "C:\\path\\to\\session-archive-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\session-archive-mcp\\mcp_server.py"],
      "env": { "SESSION_ARCHIVE_CLIENT": "claude" }
    }
  }
}
```

`SESSION_ARCHIVE_CLIENT`는 변경 기록에 남는 "누가 바꿨는지"(`claude` 또는 `gpt`)입니다. 지정하지 않으면 MCP를 띄운 프로세스 이름으로 판별합니다.

**연결 확인:** 연결한 앱의 새 대화에서 *"session-archive의 list_repositories를 호출해 저장소와 세션 수를 보여줘"* 라고 요청합니다. Claude와 GPT 저장소 두 개가 나오면 성공입니다.

로그인한 웹 화면의 **도움말**에서도 이 PC의 경로가 채워진 등록 명령을 볼 수 있습니다.

## AI 도구로 설치할 때

AI 코딩 도구에게 "이 저장소를 설치해서 MCP로 연결해 줘"라고 맡길 때 따를 순서입니다.

1. 저장소를 clone하고 그 폴더에서 `.\archive.cmd collect`를 실행합니다. 마지막 줄에 `{'files': …, 'added': …}`가 나오면 성공입니다.
2. 위 **MCP 등록**에서 자기 클라이언트에 맞는 명령을 절대 경로로 실행합니다. 같은 이름의 서버가 이미 있으면 덮어쓰지 말고 사용자에게 확인합니다.
3. 클라이언트를 다시 연결하거나 다시 시작한 뒤 `list_repositories`로 확인합니다.
4. 웹 비밀번호 설정(`.\archive.cmd password`)과 자동 시작 등록(`.\archive.cmd autostart`)은 사용자에게 맡깁니다. 비밀번호를 대신 정하거나 입력하지 않습니다.

## MCP 도구

| 도구 | 기능 |
| --- | --- |
| `list_repositories` | PC·앱별 저장소와 세션 수 |
| `search_sessions` | 제목·본문 검색. 그룹 일치 → 그룹 대화 → 미분류 순이고, 같은 순서 안에서는 BM25 관련도 순. 대화마다 맞은 메시지 최대 3개(`message_id`, `timeline_offset`, 앞뒤 문장)를 줌 |
| `read_session` | 포크·분기를 합친 대화를 시간순으로 읽기 (`next_offset`으로 이어 읽기) |
| `read_message` | 긴 메시지를 8,000자씩 이어 읽기 |
| `list_groups`, `find_groups` | 그룹, 설명, 키워드와 뜻. 검색어가 어느 그룹 이야기인지 찾기 |
| `edit_group_keywords`, `set_session_groups` | 키워드 편집, 대화를 그룹에 지정 (바로 반영, 웹에서 되돌리기 가능) |
| `propose_group` | 새 그룹 제안. 사용자가 웹 **설정 → 그룹**에서 승인해야 만들어짐 |
| `find_peer_sessions`, `ask_peer`, `get_peer_reply` | 상대 앱 대화에 읽기 전용 검토 요청 |
| `list_projects`, `ask_peer_work` | 등록된 git 프로젝트에서 다음 개발 단계를 상대 앱에 넘김 (사용자 승인 필요) |

## 검색

웹 상단 **검색** 메뉴와 MCP `search_sessions`는 같은 검색을 씁니다.

- 여러 단어를 넣으면 한 메시지 안에 모두 있어야 합니다. 서로 떨어져 있어도 됩니다.
- 한국어는 Kiwi로 명사, 동사·형용사 어간, 외국어 같은 내용 형태소만 뽑아 색인합니다(`message_morphs`). 그래서 "적재한 냉각기를"로 "냉각기의 … 적재했다"를 찾습니다.
- `3-5`, `REQ-000004`처럼 기호가 든 말은 글자 그대로 맞춥니다. 세 글자 이상이면 trigram 색인으로 단어 중간도 찾습니다.
- 형태소 색인은 수집이 끝날 때마다 새 메시지만 분석합니다. 메시지 6천 개에 10초 안팎이 걸립니다.

## AI 간 검토와 순차 개발

**검토 요청:** 사용자가 요청할 때만 씁니다.

1. `find_peer_sessions`로 상대 앱의 대화를 고릅니다. 후보가 여럿이면 사용자가 정합니다.
2. 사용자가 대상과 내용을 확인하면 `ask_peer(..., confirmed_by_user=true)`로 보냅니다.
3. 웹 서버가 상대 CLI로 그 대화의 **읽기 전용 갈래**를 만들어 답을 받습니다. 원본 대화는 바뀌지 않고, 요청마다 한 번만 실행합니다.

검토는 세 가지로 막아 읽기 전용을 지킵니다.
- Codex는 `-s read-only`, Claude는 쓰기 도구를 차단합니다.
- 검토하는 쪽의 MCP는 `--read-only`로 붙어서 쓰기 도구가 아예 없습니다.
- 실행 뒤에 기록을 확인합니다.

**순차 개발:**

1. 웹 **설정 → 프로젝트**에 git 저장소를 등록하고, 앱마다 고칠 수 있는 경로를 정합니다. 예: Claude는 `templates/*`, Codex는 `*.py`.
2. 한 앱이 자기 단계를 마치면 `ask_peer_work`로 다음 단계를 넘깁니다.
3. **사용자가 웹에서 승인**해야 실행됩니다. AI는 스스로 승인할 수 없습니다.
4. 상대 앱이 프로젝트 전용 세션에서 작업합니다.
5. 바뀐 파일이 모두 맡은 경로 안이면 인수인계 문서(`docs/handoff/REQ-….md`)와 함께 커밋됩니다. 경로 밖 파일이 바뀌면 멈추고 사용자의 확인을 기다립니다.

이 기능은 웹 서버가 실행 중이어야 하고, 두 CLI가 모두 로그인돼 있어야 합니다. CLI는 Codex 앱·Claude 앱에 딸린 최신 실행 파일을 먼저 찾고, 없으면 `PATH`의 `codex`, `claude`를 씁니다. 직접 지정하려면 환경 변수 `SESSION_ARCHIVE_GPT_EXE`, `SESSION_ARCHIVE_CLAUDE_EXE`에 경로를 넣으세요. 이 환경 변수는 웹 서버를 띄우는 환경에 있어야 합니다. 하루에 20건까지 받습니다(`settings`의 `peer-daily-limit`).

## 관리 명령

| 명령 | 동작 |
| --- | --- |
| `.\archive.cmd start` / `stop` / `restart` / `status` | 백그라운드 서버 관리. `start`는 4876 포트가 열릴 때까지 기다림 |
| `.\archive.cmd serve` | 현재 창에서 서버 실행 |
| `.\archive.cmd collect` | 한 번만 수집 |
| `.\archive.cmd password` | 웹 비밀번호 설정·변경 (변경하면 기존 로그인 무효) |
| `.\archive.cmd autostart` / `remove-autostart` | 로그온 자동 시작 등록·해제 |

로그는 `%LOCALAPPDATA%\SessionArchive\server.log`와 `server.err.log`에 남습니다.

## 보안과 개인 정보

- 웹 서버는 `127.0.0.1`에서만 수신합니다. 비밀번호는 scrypt 해시로 저장하고, 화면 요청은 CSRF 토큰과 엄격한 CSP로 보호합니다.
- MCP는 같은 Windows 계정에서 도는 로컬 stdio 프로세스이고, 네트워크로 열리지 않습니다.
- 대화 본문은 DB에 **평문으로** 저장됩니다. `archive.sqlite3`와 백업 파일은 개인 데이터로 다루세요. 저장소의 `.gitignore`는 `*.sqlite*`를 제외합니다.
- 수집 대상은 같은 Windows 계정의 로컬 로그뿐입니다. 다음은 수집하지 않습니다.
  - 웹 계정의 ChatGPT·Claude 대화
  - 도구 실행 결과
  - 모델의 내부 추론
  - 이미지

## 개발

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\archive.cmd restart
```

코드를 고친 뒤에는 테스트를 실행하고 서버를 다시 시작합니다. `storage.py`, `groups.py`, `mcp_server.py`를 고쳤다면 MCP 클라이언트도 다시 연결해야 합니다. Claude Desktop과 ChatGPT 앱은 트레이까지 완전히 종료한 뒤 다시 실행하세요. AI 코딩 도구가 따를 규칙은 [AGENTS.md](AGENTS.md)에 있습니다.

| 파일 | 역할 |
| --- | --- |
| `storage.py` | 스키마, 수집, FTS5·형태소 색인, 대시보드 집계 |
| `groups.py` | 그룹·키워드, 검색과 순위 |
| `mcp_server.py` | MCP 도구 |
| `server.py`, `templates/`, `static/` | 웹 화면 (Flask + waitress) |
| `peer.py`, `work.py` | AI 간 검토 요청, 순차 개발 단계 실행 |
| `archive.cmd`, `archive.ps1` | 설치·실행 스크립트 |

## 변경 이력

버전별 변경 사항은 [CHANGELOG.md](CHANGELOG.md)에 있습니다.

## 라이선스

[MIT](LICENSE). 형태소 분석에 쓰는 [Kiwi](https://github.com/bab2min/kiwipiepy)를 비롯한 의존 패키지는 각자의 라이선스를 따릅니다.
