"""공용 서버(강사님 VM <공용-서버>, 12/2 학원 노트북에서 이전) 자동 갱신 로그에서 새 백엔드 충돌과 해소를 알린다.

>>> log = '''== 2026-12-01 16:20:03 새 커밋: 화면 cfc3f8e / 백엔드 바뀜
... ⚠ 백엔드 합치기 충돌: ohyun-web 6bc9f19 + member-a cfc3f8e — 이전 버전 유지
... 화면 켜짐(prod)'''
>>> event = latest_backend_event(log)
>>> event
BackendEvent(timestamp='2026-12-01 16:20:03', pair='6bc9f19 + cfc3f8e')
>>> notification(event, State())
'conflict'
>>> active = State(active_pair=event.pair, sent_pairs=[event.pair])
>>> notification(event, active) is None
True
>>> notification(event, State(sent_pairs=active.sent_pairs)) is None
True
>>> notification(latest_backend_event(log + '\\n백엔드 코드: ohyun-web 6bc9f19 + member-a 123abcd'), active)
'resolved'
>>> notification(latest_backend_event(log + '\\nAPI 켜짐'), active)
'resolved'
>>> notification(latest_backend_event(log + '\\nAPI 켜짐'), State()) is None
True
>>> latest_backend_event('화면 코드: cfc3f8e\\n화면 켜짐(prod)') is None
True
>>> notification(latest_backend_event('API 켜짐\\n' + log), active) is None
True
"""

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid
from zoneinfo import ZoneInfo


HOME = Path.home()
REPO = HOME / "work/Final3team"
STATE_FILE = HOME / ".local/state/laptop_conflict_watch.json"
TOKEN_FILE = HOME / ".config/discord/.bot_token"
RECORD_FILE = Path(__file__).resolve().parents[2] / "진행/자동처리_기록.md"
DISCORD_API = "https://discord.com/api/v10"
RECIPIENT_ID = "100000000000000002"
HEADER = re.compile(r"^== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\b")
CONFLICT = re.compile(
    r"^⚠\s*백엔드 합치기 충돌:\s*ohyun(?:-web)? ([0-9a-f]{7,64})"
    r"\s*\+\s*member-a ([0-9a-f]{7,64})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BackendEvent:
    timestamp: str | None
    pair: str | None


@dataclass
class State:
    active_pair: str | None = None
    sent_pairs: list[str] = field(default_factory=list)
    pending_record: str | None = None


def latest_backend_event(log: str) -> BackendEvent | None:
    timestamp = None
    latest = None
    for line in log.splitlines():
        line = line.strip()
        if header := HEADER.match(line):
            timestamp = header[1]
        elif conflict := CONFLICT.match(line):
            latest = BackendEvent(timestamp, " + ".join(conflict.groups()).lower())
        elif line.startswith("백엔드 코드:") or line == "API 켜짐":
            latest = BackendEvent(timestamp, None)
    return latest


def notification(event: BackendEvent | None, state: State) -> str | None:
    if event is None:
        return None
    if event.pair is not None:
        return "conflict" if event.pair not in state.sent_pairs else None
    return "resolved" if state.active_pair is not None else None


def read_laptop_log() -> str | None:
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "<공용-서버>",
             "tail -n 50 ~/noldaga-autoupdate.log"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return result.stdout.decode("utf-8", errors="replace")
    return None


def git(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, check=check, timeout=45,
        stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def conflict_files(pair: str, *, fetch: bool) -> str:
    if fetch:
        try:
            git(REPO, "fetch", "-q")
        except (OSError, subprocess.SubprocessError):
            print("Git fetch 실패. 집 컴퓨터에 있는 커밋으로 재현합니다.", file=sys.stderr)

    try:
        web, member-a = (
            git(REPO, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.decode().strip()
            for sha in pair.split(" + ")
        )
        with tempfile.TemporaryDirectory(prefix="noldaga-conflict-") as tmp:
            tree = Path(tmp) / "tree"
            git(REPO, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--quiet",
                "--detach", str(tree), web)
            try:
                merge = git(
                    tree, "-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false",
                    "-c", "user.name=Conflict Watch", "-c", "user.email=watch@localhost",
                    "merge", "--no-commit", "--no-ff", "--no-autostash", "--no-edit", member-a,
                    check=False,
                )
                paths = git(tree, "diff", "--name-only", "--diff-filter=U", "-z").stdout
            finally:
                git(REPO, "worktree", "remove", "--force", str(tree))
        if paths:
            return "충돌 파일\n" + "\n".join(
                "- " + name.decode("utf-8", errors="backslashreplace").replace("\n", r"\n").replace("\r", r"\r")
                for name in paths.rstrip(b"\0").split(b"\0")
            )
        if merge.returncode == 0:
            return "충돌 파일 확인 결과, 집 컴퓨터에서 병합 충돌이 재현되지 않았습니다."
    except (OSError, subprocess.SubprocessError):
        pass
    return "충돌 파일 확인 실패. 집 컴퓨터에서 두 커밋의 병합을 다시 확인해 주세요."


def load_state() -> State:
    try:
        return State(**json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return State()


def save_state(state: State) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=STATE_FILE.parent, delete_on_close=False,
    ) as tmp:
        json.dump(asdict(state), tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        os.replace(tmp.name, STATE_FILE)


def flush_record(state: State) -> None:
    if state.pending_record is None:
        return
    with RECORD_FILE.open("a+", encoding="utf-8") as record:
        record.seek(0)
        existing = record.read()
        if state.pending_record not in existing.splitlines():
            if existing and not existing.endswith("\n"):
                record.write("\n")
            record.write(state.pending_record + "\n")
            record.flush()
            os.fsync(record.fileno())
    state.pending_record = None
    save_state(state)


def discord_post(token: str, endpoint: str, payload: dict, attachment: str | None = None) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    content_type = "application/json"
    if attachment is not None:
        boundary = uuid.uuid4().hex
        content_type = f"multipart/form-data; boundary={boundary}"
        body = b"".join([
            f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
            'Content-Type: application/json\r\n\r\n'.encode(), body,
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; '
            'filename="conflict-files.txt"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'.encode(),
            attachment.encode("utf-8"), f"\r\n--{boundary}--\r\n".encode(),
        ])
    request = Request(
        DISCORD_API + endpoint, data=body, method="POST",
        headers={"Authorization": "Bot " + token, "Content-Type": content_type,
                 "User-Agent": "DiscordBot (https://github.com/team-owner/Final3team, 1.0)"},
    )
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def send_dm(content: str, files: str, notice_key: str) -> str:
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    channel = discord_post(token, "/users/@me/channels", {"recipient_id": RECIPIENT_ID})
    full_message = "\n".join(filter(None, [content, files]))
    attachment = files if len(full_message.encode("utf-16-le")) > 4000 else None
    payload = {
        "content": content if attachment else full_message,
        "allowed_mentions": {"parse": []},
        "nonce": hashlib.sha256(notice_key.encode()).hexdigest()[:25],
        "enforce_nonce": True,
    }
    if attachment:
        payload["attachments"] = [{"id": 0, "filename": "conflict-files.txt"}]
    response = discord_post(token, f"/channels/{channel['id']}/messages", payload, attachment)
    return str(response["id"])


def watch(*, dry_run: bool) -> None:
    log = read_laptop_log()
    if log is None:
        if dry_run:
            print("서버 로그에 접속할 수 없습니다. 저장된 상태를 유지합니다.")
        return

    state = load_state()
    if not dry_run:
        flush_record(state)
    event = latest_backend_event(log)
    if event is None:
        if dry_run:
            print("최근 로그에 백엔드 상태 줄이 없습니다. 저장된 상태를 유지합니다.")
        return

    action = notification(event, state)
    if action is None:
        if dry_run:
            if event.pair:
                print(f"충돌 유지 ({event.pair}) · 이미 알림을 보낸 조합입니다.")
            else:
                print("최근 백엔드 상태 정상 · 보낼 해소 알림이 없습니다.")
        elif state.active_pair != event.pair:
            state.active_pair = event.pair
            save_state(state)
        return

    timestamp = event.timestamp or datetime.now(ZoneInfo("Asia/Seoul")).strftime("%F %T")
    pair = event.pair or state.active_pair
    web, member-a = pair.split(" + ")
    status = "백엔드 병합 충돌" if action == "conflict" else "백엔드 병합 충돌 해소됨"
    title = f"[강사님 서버] {status}\n{timestamp} KST · ohyun {web} + member-a {member-a}"
    files = ""
    if action == "conflict":
        content = (f"{title}\n서버는 이전 버전 유지 중입니다.\n"
                   "두 브랜치의 백엔드 병합 충돌을 확인하고 해결해 주세요.")
        files = conflict_files(pair, fetch=not dry_run)
        notice_key = f"laptop-conflict:{pair}"
    else:
        content = f"{title}\n이전 충돌 이후 백엔드 갱신 성공 기록을 확인했습니다."
        notice_key = f"laptop-resolved:{pair}:{event.timestamp or 'success'}"

    if dry_run:
        print(content)
        if files:
            print(files)
        return

    # 상태 파일에 쓸 수 있는지 확인한 뒤 메시지를 보낸다.
    save_state(state)
    message_id = send_dm(content, files, notice_key)
    if action == "conflict":
        state.sent_pairs.append(pair)
    state.active_pair = event.pair
    details = " ".join((content + "\n" + files).splitlines()).strip()
    state.pending_record = f"- {details} | DM {message_id}"
    save_state(state)
    flush_record(state)
    print(f"{timestamp} {status} · {pair} · DM 전송 완료")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="현재 판정과 보낼 문구만 출력")
    args = parser.parse_args()
    try:
        watch(dry_run=args.dry_run)
    except HTTPError as exc:
        print(f"Discord API 요청 실패 (HTTP {exc.code})", file=sys.stderr)
        return 1
    except (URLError, TimeoutError):
        print("Discord API 연결 실패", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"감시 처리 실패 ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
