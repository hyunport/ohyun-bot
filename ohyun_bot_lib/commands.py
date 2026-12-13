"""오현 ↔ 오비서 DM 명령 파싱 및 실행 (`진행 N`, `무시 N`, `초안 N`, `상태`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .classifier import (
    CONFLICT_MARKER_REASON,
    LEVEL_GREEN,
    LEVEL_RED,
    LEVEL_YELLOW,
    find_conflict_markers_in_files,
    is_secret_file,
)
from .formatter import (
    CONFLICT_IMPACT_TEXT,
    format_backend_files_summary,
    format_conflict_problem_line,
    format_dm,
)
from .git_ops import GitSafetyError
from .records import append_log_line, format_plain_log_line
from .state import BotState

UNKNOWN_COMMAND_TEXT = '쓸 수 있는 명령: 진행 1 / 무시 1 / 초안 1 / 상태 (여러 개는 "진행 1, 진행 2")'

ACTION_KO_LABEL: dict[str, str] = {
    "proceed": "진행",
    "ignore": "무시",
    "draft": "초안",
    "status": "상태",
}

_KO_TO_ACTION: dict[str, str] = {
    "진행": "proceed",
    "무시": "ignore",
    "초안": "draft",
    "상태": "status",
}

STATUS_KO_LABEL: dict[str, str] = {
    "done": "완료(done)",
    "ignored": "무시됨(ignored)",
    "red": "손대지 않음(red)",
    "pending": "대기 중(pending)",
}

# 너그러운 다중 명령 토큰 스캐너:
# 구분자(공백·줄바꿈·쉼표), 접속사("그리고"), 명령어 4종, 건 번호(#?MMDD-N 또는 #?N)만 허용한다.
_TOKEN_RE = re.compile(
    r"(?P<sep>[\s,，]+)"
    r"|(?P<conj>그리고)"
    r"|(?P<action>진행|무시|초안|상태)"
    r"|(?P<num>#?(?:\d{4}-\d+|\d+))"
)

FORBIDDEN_BRANCHES = {
    "main",
    "master",
    "origin/main",
    "origin/master",
    "refs/heads/main",
    "refs/heads/master",
}


@dataclass
class ParsedCommand:
    """파싱된 DM 명령."""

    action: str  # proceed | ignore | draft | status | unknown
    target: str | None = None
    raw_text: str = ""


def is_ohyun_dm_message(message: dict[str, Any], ohyun_user_id: str) -> bool:
    """DM 채널 메시지 중 오현 본인이 보낸 글만 True를 반환한다."""
    author = message.get("author") or {}
    if bool(author.get("bot", False)):
        return False
    return str(author.get("id", "")) == str(ohyun_user_id)


def normalize_case_target(target: str, today_mmdd: str | None = None) -> str:
    """건 번호 문자열을 정규화한다.

    - '#1', '1' -> today_mmdd가 있으면 '1127-1', 없으면 '1'
    - '#1127-1', '1127-1' -> '1127-1'
    """
    cleaned = target.strip().lstrip("#")
    if not cleaned:
        return ""
    if "-" in cleaned:
        mmdd, seq_part = cleaned.split("-", 1)
        return f"{mmdd}-{int(seq_part)}"
    seq_str = str(int(cleaned))
    if today_mmdd:
        return f"{today_mmdd}-{seq_str}"
    return seq_str


def format_status_label(status: str) -> str:
    """저장된 건 상태 코드를 읽기 쉬운 표기로 바꾼다."""
    cleaned = status.strip() or "unknown"
    return STATUS_KO_LABEL.get(cleaned, cleaned)


def format_unknown_command_dm(raw_text: str) -> str:
    """알아듣지 못한 DM 명령에 대한 안내 메시지를 만든다."""
    shown = raw_text.strip() or "(빈 글)"
    return f'🤔 명령을 못 알아들었어요: "{shown}" — {UNKNOWN_COMMAND_TEXT}'


def format_command_label(command: ParsedCommand, today_mmdd: str | None = None) -> str:
    """접수 답장 등에 쓸 명령 1건 표기(예: '진행 #1127-1', '상태')를 만든다."""
    ko = ACTION_KO_LABEL.get(command.action, command.action)
    if command.action == "status" or not command.target:
        return ko
    resolved = normalize_case_target(command.target, today_mmdd=today_mmdd)
    return f"{ko} #{resolved}"


def format_ack_dm(commands: list[ParsedCommand], today_mmdd: str) -> str:
    """명령을 알아들었을 때 처리 전에 바로 보내는 즉시 접수 DM 문구를 만든다."""
    labels = ", ".join(format_command_label(cmd, today_mmdd=today_mmdd) for cmd in commands)
    return f"📥 받았어요: {labels} — 차례대로 처리할게요 (건마다 약 5~10분, 끝나면 결과를 보내 드려요)"


def should_send_ack(commands: list[ParsedCommand]) -> bool:
    """처리 전 즉시 접수 DM을 보낼지 판단한다.

    '상태' 단독 조회는 바로 결과 DM이 나가므로 접수 답장을 생략하고,
    그 외 알아들은 명령(진행·무시·초안 및 복합 명령)은 처리 전에 접수 답장을 보낸다.
    """
    if not commands:
        return False
    if len(commands) == 1 and commands[0].action == "status":
        return False
    return True


def parse_dm_commands(text: str, today_mmdd: str | None = None) -> list[ParsedCommand]:
    """오현이 보낸 DM 문자열에서 명령 여러 개를 너그럽게 파싱한다.

    지원 예시:
    - '진행1', '진행 1', '진행 #1', '진행 1127-1'
    - '진행1,2', '진행 1 2', '진행1, 진행2', '진행 1\\n진행 2', '진행 1 그리고 진행 2'
    - '무시'·'초안'도 같은 규칙, '상태'는 번호 없이 단독
    알 수 없는 글자나 불완전한 명령이 섞여 있으면 빈 리스트를 반환한다.
    """
    cleaned = text.strip()
    if not cleaned:
        return []

    commands: list[ParsedCommand] = []
    current_action: str | None = None
    action_has_num = False
    pending_conj = False

    pos = 0
    length = len(cleaned)
    while pos < length:
        match = _TOKEN_RE.match(cleaned, pos)
        if not match:
            return []
        pos = match.end()
        kind = match.lastgroup
        val = match.group()

        if kind == "sep":
            continue

        if kind == "conj":
            # 맨 앞, 연속 접속사, 번호 없는 동사 직후의 "그리고"는 허용하지 않는다.
            if not commands or pending_conj or (current_action is not None and not action_has_num):
                return []
            pending_conj = True
            continue

        if kind == "action":
            # 직전 동사에 번호가 하나도 붙지 않았으면 잘못된 입력이다(예: "진행 무시 1").
            if current_action is not None and not action_has_num:
                return []
            pending_conj = False
            action = _KO_TO_ACTION[val]
            if action == "status":
                current_action = None
                action_has_num = False
                commands.append(ParsedCommand(action="status", target=None, raw_text="상태"))
            else:
                current_action = action
                action_has_num = False
            continue

        if kind == "num":
            # 동사 없이 번호만 오거나 '상태' 뒤에 번호가 오면 잘못된 입력이다.
            if current_action is None:
                return []
            pending_conj = False
            normalized = normalize_case_target(val, today_mmdd=today_mmdd)
            ko = ACTION_KO_LABEL[current_action]
            raw_piece = f"{ko} #{normalized}" if today_mmdd else f"{ko} {normalized}"
            commands.append(ParsedCommand(action=current_action, target=normalized, raw_text=raw_piece))
            action_has_num = True

    if (current_action is not None and not action_has_num) or pending_conj:
        return []
    return commands


def parse_dm_command(text: str, today_mmdd: str | None = None) -> ParsedCommand:
    """오현이 보낸 DM 문자열을 단일 명령(진행/무시/초안/상태)으로 파싱한다."""
    cleaned = text.strip()
    commands = parse_dm_commands(cleaned, today_mmdd=today_mmdd)
    if len(commands) == 1:
        cmd = commands[0]
        return ParsedCommand(action=cmd.action, target=cmd.target, raw_text=cleaned)
    return ParsedCommand(action="unknown", target=None, raw_text=cleaned)


def _is_main_related_case(case: dict[str, Any]) -> bool:
    for key in ("git_branch", "target_branch", "auto_branch"):
        val = str(case.get(key, "")).strip()
        if val in FORBIDDEN_BRANCHES:
            return True
    for reason in case.get("reasons") or []:
        if "main" in str(reason).lower() and ("금지" in str(reason) or "브랜치" in str(reason)):
            return True
    return False


def _read_branch_backend_files(
    git_ops: Any,
    worktree_path: Path | None,
    branch: str,
    changed_files: list[str],
    backend_prefix: str = "backend/",
) -> dict[str, str]:
    contents: dict[str, str] = {}
    for rel in changed_files:
        if not rel.startswith(backend_prefix):
            continue
        text: str | None = None
        if hasattr(git_ops, "get_file_content_at_ref"):
            text = git_ops.get_file_content_at_ref(branch, rel)
        if text is None and worktree_path is not None:
            candidate = worktree_path / rel
            if candidate.exists() and candidate.is_file():
                try:
                    text = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = None
        if text is not None:
            contents[rel] = text
    return contents


def execute_dm_command(
    *,
    command: ParsedCommand,
    state: BotState,
    config: dict[str, Any],
    now: datetime,
    dry_run: bool,
    log_file: Path,
    get_discord: Callable[[], Any],
    get_git: Callable[[], Any],
    emit: Callable[[str], None],
) -> dict[str, Any]:
    """파싱된 DM 명령 1건을 처리하고 결과 DM 텍스트와 요약 사전을 반환한다.

    성공·실패·거절·예외 어느 경우에도 오현에게 결과 DM을 반드시 보낸다.
    """
    bot_name = str(config.get("bot_name", "오비서"))
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    today_mmdd = now.strftime("%m%d")
    ohyun_branch = str(config["git"].get("ohyun_branch", "ohyun"))
    ohyun_web_branch = str(config["git"].get("ohyun_web_branch", "ohyun-web"))
    backend_prefix = str(config["git"].get("backend_prefix", "backend/"))
    test_command = str(config["testing"]["backend_test_command"])

    def send_result_dm(dm_text: str) -> None:
        if dry_run:
            emit("  [DRY-RUN 예정] 명령 결과 DM:")
            for line in dm_text.splitlines():
                emit(f"    {line}")
        else:
            get_discord().send_dm(ohyun_id, dm_text)

    def _no_change_reply(
        *,
        target_case_id: str,
        seq_label: str,
        target_author: str,
        target_summary: str,
        target_branch: str,
    ) -> dict[str, Any]:
        no_change_msg = (
            f"이 건은 코드 변경이 없어서 반영할 게 없어요. "
            f"초안 {seq_label}으로 답장 초안을 보거나, 오현이 직접 처리해 주세요"
        )
        dm_text = format_dm(
            level=LEVEL_YELLOW,
            now=now,
            bot_name=bot_name,
            case_id=target_case_id,
            status_override="반영할 코드 변경 없음",
            who=target_author,
            what=target_summary,
            reason=no_change_msg,
            auto_branch=target_branch,
        )
        send_result_dm(dm_text)
        return {
            "action": "proceed",
            "ok": False,
            "reason": "no_changed_files",
            "case_id": target_case_id,
            "dm_text": dm_text,
        }

    # 예외 시 실패 DM에 넣을 문맥 정보
    case_id = ""
    author_name = ""
    summary_text = ""
    auto_branch = ""

    try:
        # 1. 상태
        if command.action == "status":
            pending = state.list_pending_cases()
            if not pending:
                dm_text = format_dm(
                    level=LEVEL_GREEN,
                    now=now,
                    bot_name=bot_name,
                    status_override="대기 목록",
                    what="현재 확인 대기 중인 🟡 건이 없습니다.",
                )
            else:
                checked = [
                    f"#{rec['case_id']} {rec.get('author_name', '팀원')} — {rec.get('summary', '')}"
                    for rec in pending
                ]
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    status_override="대기 목록",
                    what=f"확인 대기 중인 건이 {len(pending)}건 있습니다.",
                    checked_items=checked,
                    recommendation='반영할 건은 "진행 번호", 넘길 건은 "무시 번호", 답장 보기에는 "초안 번호"를 보내세요.',
                )
            send_result_dm(dm_text)
            return {"action": "status", "ok": True, "pending_count": len(pending), "dm_text": dm_text}

        # 2. 알 수 없는 명령
        if command.action == "unknown" or not command.target:
            dm_text = format_unknown_command_dm(command.raw_text)
            send_result_dm(dm_text)
            return {"action": "unknown", "ok": False, "dm_text": dm_text}

        # 3. 대상 건 조회
        resolved_target = normalize_case_target(command.target, today_mmdd=today_mmdd)
        case = state.find_case(resolved_target, today_mmdd=today_mmdd)
        if case is None:
            dm_text = format_dm(
                level=LEVEL_YELLOW,
                now=now,
                bot_name=bot_name,
                status_override="명령 실패",
                what=f'"{command.raw_text}" 명령 처리 실패',
                reason=f"건 #{resolved_target}을(를) 찾을 수 없습니다.",
                recommendation='"상태"를 보내 대기 중인 건 번호를 확인하세요.',
            )
            send_result_dm(dm_text)
            return {"action": command.action, "ok": False, "reason": "not_found", "dm_text": dm_text}

        case_id = str(case["case_id"])
        author_name = str(case.get("author_name", "팀원"))
        summary_text = str(case.get("summary", ""))
        auto_branch = str(case.get("auto_branch", ""))
        seq_label = str(case.get("seq") or case_id)

        # 4. 초안 N
        if command.action == "draft":
            draft = str(case.get("reply_draft", "")).strip()
            if not draft:
                draft = f"{author_name}님 요청하신 내용 확인했습니다. 검토 후 다시 말씀드릴게요!"
            dm_text = format_dm(
                level=LEVEL_GREEN,
                now=now,
                bot_name=bot_name,
                case_id=case_id,
                status_override="답장 초안",
                who=author_name,
                what=summary_text,
                draft_text=draft,
                recommendation="위 초안을 복사해 팀원 채널에 보내세요.",
            )
            send_result_dm(dm_text)
            return {"action": "draft", "ok": True, "case_id": case_id, "dm_text": dm_text}

        # 5. 무시 N
        if command.action == "ignore":
            current_status = str(case.get("status", ""))
            if current_status not in ("pending", "red"):
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    status_override="이미 처리됨",
                    who=author_name,
                    what=summary_text,
                    reason=f"이미 처리된 건이에요(상태: {format_status_label(current_status)})",
                )
                send_result_dm(dm_text)
                return {
                    "action": "ignore",
                    "ok": False,
                    "reason": "already_processed",
                    "case_id": case_id,
                    "dm_text": dm_text,
                }

            case["status"] = "ignored"
            log_line = format_plain_log_line(now, author_name, f"#{case_id} {summary_text}", "ignored", "DM 명령으로 무시 처리")
            dm_text = format_dm(
                level=LEVEL_GREEN,
                now=now,
                bot_name=bot_name,
                case_id=case_id,
                status_override="무시 처리 완료",
                who=author_name,
                what=summary_text,
                recommendation="대기 목록에서 빼고 기록만 남겼습니다.",
            )
            if not dry_run:
                append_log_line(log_file, log_line)
            else:
                emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
            send_result_dm(dm_text)
            return {"action": "ignore", "ok": True, "case_id": case_id, "dm_text": dm_text}

        # 6. 진행 N
        if command.action == "proceed":
            # 🔴 건과 main 대상 건은 절대 진행 불가
            if str(case.get("level", "")).lower() == LEVEL_RED or str(case.get("status", "")).lower() == "red":
                dm_text = format_dm(
                    level=LEVEL_RED,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    status_override="손대지 않음",
                    who=author_name,
                    what=summary_text,
                    reason="🔴(손대지 않음) 건은 진행 명령으로 자동 반영할 수 없습니다.",
                    recommendation="보안·충돌·금지 사유가 있는 건이므로 직접 확인해 수동 처리하세요.",
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "rejected": "red", "case_id": case_id, "dm_text": dm_text}

            if _is_main_related_case(case):
                dm_text = format_dm(
                    level=LEVEL_RED,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    status_override="손대지 않음",
                    who=author_name,
                    what=summary_text,
                    reason="main/master 브랜치 관련 건은 진행 명령으로 반영할 수 없습니다.",
                    recommendation="팀 규칙상 main 병합은 직접 검토 후 진행하세요.",
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "rejected": "main", "case_id": case_id, "dm_text": dm_text}

            current_status = str(case.get("status", ""))
            if current_status != "pending":
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    status_override="이미 처리됨",
                    who=author_name,
                    what=summary_text,
                    reason=f"이미 처리된 건이에요(상태: {format_status_label(current_status)})",
                )
                send_result_dm(dm_text)
                return {
                    "action": "proceed",
                    "ok": False,
                    "reason": "already_processed",
                    "case_id": case_id,
                    "dm_text": dm_text,
                }

            # 코드 변경이 기록되지 않은(changed_files == []) 🟡 건은 push하지 않고 안내 후 대기 유지
            if "changed_files" in case and not case.get("changed_files"):
                return _no_change_reply(
                    target_case_id=case_id,
                    seq_label=seq_label,
                    target_author=author_name,
                    target_summary=summary_text,
                    target_branch=auto_branch,
                )

            if not auto_branch:
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    status_override="확인 필요",
                    who=author_name,
                    what=summary_text,
                    reason="준비된 자동 브랜치가 없어 진행할 수 없습니다.",
                    recommendation="직접 코드를 확인해 반영하세요.",
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "case_id": case_id, "dm_text": dm_text}

            if dry_run:
                dm_text = format_dm(
                    level=LEVEL_GREEN,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=["시험: DRY-RUN 시뮬레이션"],
                    applied_summary="ohyun 반영 예정 · ohyun-web 병합 예정 · 노트북 갱신",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": True, "case_id": case_id, "dry_run": True, "dm_text": dm_text}

            git_ops = get_git()
            try:
                git_ops.assert_push_allowed(ohyun_branch)
                git_ops.assert_push_allowed(ohyun_web_branch)
            except GitSafetyError as exc:
                dm_text = format_dm(
                    level=LEVEL_RED,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    reason=str(exc),
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "rejected": "main", "case_id": case_id, "dm_text": dm_text}

            # 6-1. 최신 origin/ohyun 위로 rebase
            git_ops.fetch_origin()
            rebase_ok, wt_path, head_or_err = git_ops.rebase_auto_branch_onto_ohyun(auto_branch)
            if not rebase_ok or wt_path is None:
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=["시험: 안 돌림 — 최신 origin/ohyun 위로 올리는 중 실패"],
                    reason=head_or_err,
                    recommendation="자동 브랜치 충돌을 직접 해결한 뒤 다시 진행하거나 무시하세요.",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "case_id": case_id, "reason": head_or_err, "dm_text": dm_text}

            # 6-2. 변경 파일 유무 및 비밀 파일·충돌 표시 재검사
            changed_files = git_ops.get_changed_files_from_ohyun(wt_path, auto_branch)
            if not changed_files:
                return _no_change_reply(
                    target_case_id=case_id,
                    seq_label=seq_label,
                    target_author=author_name,
                    target_summary=summary_text,
                    target_branch=auto_branch,
                )

            secret_hits = [f for f in changed_files if is_secret_file(f)]
            if secret_hits:
                dm_text = format_dm(
                    level=LEVEL_RED,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=["시험: 안 돌림 — 비밀 파일 변경 감지"],
                    reason=f"비밀 파일 변경 포함: {', '.join(secret_hits)}",
                    recommendation="민감 파일 변경이 포함되어 진행을 차단했습니다.",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "rejected": "secret", "case_id": case_id, "dm_text": dm_text}

            branch_contents = _read_branch_backend_files(
                git_ops, wt_path, auto_branch, changed_files, backend_prefix=backend_prefix
            )
            conflicts = find_conflict_markers_in_files(branch_contents)
            if conflicts:
                dm_text = format_dm(
                    level=LEVEL_RED,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=[
                        f"바뀐 백엔드 파일: {format_backend_files_summary(changed_files, backend_prefix=backend_prefix)}",
                        f"문제: {format_conflict_problem_line(conflicts)}",
                        "시험: 안 돌림 — 충돌 표시가 남아 있음",
                    ],
                    reason=f"{CONFLICT_MARKER_REASON} ({CONFLICT_IMPACT_TEXT})",
                    recommendation="충돌 표시를 제거한 뒤 반영하세요.",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "rejected": "conflict", "case_id": case_id, "dm_text": dm_text}

            # 6-3. 오프라인 백엔드 시험 재실행
            test_ok, counts, _tail = git_ops.run_backend_tests(wt_path, test_command)
            files_summary = format_backend_files_summary(changed_files, backend_prefix=backend_prefix)
            checked_items: list[str] = []
            if files_summary:
                checked_items.append(f"바뀐 백엔드 파일: {files_summary}")
            checked_items.append(f"시험: 통과 {counts['passed']} / 실패 {counts['failed'] + counts['errors']}")

            if not test_ok:
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=checked_items,
                    reason="최신 origin/ohyun 위에서 백엔드 시험을 통과하지 못해 반영을 멈췄습니다.",
                    recommendation="자동 브랜치에서 실패한 시험을 확인한 뒤 다시 진행하세요.",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "case_id": case_id, "reason": "tests_failed", "dm_text": dm_text}

            # 6-4. 🟢와 동일한 절차 실행: push ohyun → merge/push ohyun-web → 노트북 갱신 → 원 메시지 답글
            git_ops.push_branch(wt_path, auto_branch, ohyun_branch)
            ohyun_sha = head_or_err or git_ops.get_head_commit(wt_path)

            web_ok, web_info = git_ops.merge_and_push_ohyun_web(
                wt_path,
                auto_branch,
                tag=now.strftime("%Y%m%d-%H%M%S"),
            )
            if not web_ok:
                dm_text = format_dm(
                    level=LEVEL_YELLOW,
                    now=now,
                    bot_name=bot_name,
                    case_id=case_id,
                    who=author_name,
                    what=summary_text,
                    checked_items=checked_items,
                    reason=f"ohyun에는 반영했으나 {web_info}",
                    recommendation="ohyun-web 병합 충돌을 직접 해결해 주세요.",
                    auto_branch=auto_branch,
                )
                send_result_dm(dm_text)
                return {"action": "proceed", "ok": False, "case_id": case_id, "reason": web_info, "dm_text": dm_text}

            laptop_ok, _laptop_out = git_ops.update_demo_laptop()

            replied_channel = ""
            channel_id = str(case.get("channel_id", "")).strip()
            channel_name = str(case.get("channel_name", "")).strip()
            message_id = str(case.get("message_id", "")).strip()
            if channel_id and message_id:
                reply_body = str(case.get("reply_draft", "")).strip() or "확인 후 반영하고 시험 통과까지 마쳤습니다."
                reply_msg = f"🤖 {bot_name}: {reply_body} (반영 커밋 `{ohyun_sha[:7]}`)"
                get_discord().reply_message(channel_id, message_id, reply_msg)
                replied_channel = channel_name or channel_id

            applied_parts = [
                f"ohyun {ohyun_sha[:7]}",
                f"ohyun-web {web_info[:7]}",
                "노트북 갱신" if laptop_ok else "노트북 갱신 실패",
            ]
            if replied_channel:
                applied_parts.append(f"#{replied_channel}에 답글")

            case["status"] = "done"
            case["completed_at"] = now.isoformat()
            log_line = format_plain_log_line(
                now,
                author_name,
                f"#{case_id} {summary_text}",
                LEVEL_GREEN,
                f"DM 진행 명령으로 반영 완료(ohyun {ohyun_sha[:7]}, ohyun-web {web_info[:7]}, 시험 통과 {counts['passed']})",
            )
            append_log_line(log_file, log_line)

            dm_text = format_dm(
                level=LEVEL_GREEN,
                now=now,
                bot_name=bot_name,
                case_id=case_id,
                who=author_name,
                what=summary_text,
                checked_items=checked_items,
                applied_summary=" · ".join(applied_parts),
                auto_branch=auto_branch,
            )
            send_result_dm(dm_text)
            return {
                "action": "proceed",
                "ok": True,
                "case_id": case_id,
                "ohyun_sha": ohyun_sha[:7],
                "ohyun_web_sha": web_info[:7],
                "dm_text": dm_text,
            }

        # 알 수 없는 액션이 직접 전달된 경우에도 반드시 안내 DM을 보낸다.
        dm_text = format_unknown_command_dm(command.raw_text)
        send_result_dm(dm_text)
        return {"action": command.action, "ok": False, "dm_text": dm_text}

    except Exception as exc:
        emit(f"  [DM 명령 오류] {command.raw_text or command.action}: {exc}")
        err_dm = format_dm(
            level=LEVEL_YELLOW,
            now=now,
            bot_name=bot_name,
            case_id=case_id or None,
            status_override="명령 처리 실패",
            who=author_name,
            what=summary_text or f'"{command.raw_text or command.action}" 명령 처리',
            reason=f"처리 중 오류가 발생했습니다: {exc}",
            recommendation="잠시 후 다시 시도하거나 직접 확인해 주세요.",
            auto_branch=auto_branch,
        )
        try:
            send_result_dm(err_dm)
        except Exception as send_exc:
            emit(f"  [DM 전송 오류] 실패 알림 DM 전송 실패: {send_exc}")
        return {
            "action": command.action,
            "ok": False,
            "case_id": case_id or None,
            "error": str(exc),
            "dm_text": err_dm,
        }


def handle_dm_message(
    *,
    raw_text: str,
    state: BotState,
    config: dict[str, Any],
    now: datetime,
    dry_run: bool,
    log_file: Path,
    get_discord: Callable[[], Any],
    get_git: Callable[[], Any],
    emit: Callable[[str], None],
    on_after_command: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """오현이 보낸 DM 메시지 1건에서 명령들을 파싱·접수 답장·순차 실행한다."""
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    today_mmdd = now.strftime("%m%d")
    cleaned = raw_text.strip()
    commands = parse_dm_commands(cleaned, today_mmdd=today_mmdd)

    def send_dm_text(text: str, label: str) -> None:
        if dry_run:
            emit(f"  [DRY-RUN 예정] {label}:")
            for line in text.splitlines():
                emit(f"    {line}")
        else:
            get_discord().send_dm(ohyun_id, text)

    # 1. 못 알아들은 메시지 → 반드시 안내 DM 전송
    if not commands:
        unknown_dm = format_unknown_command_dm(cleaned)
        emit(f"  [DM 명령] 해석 실패: {cleaned!r}")
        try:
            send_dm_text(unknown_dm, "명령 안내 DM")
        except Exception as exc:
            emit(f"  [DM 전송 오류] 명령 안내 DM 전송 실패: {exc}")
        return [{"action": "unknown", "ok": False, "raw_text": cleaned, "dm_text": unknown_dm}]

    # 2. 알아들은 명령 → 처리 시작 전에 즉시 접수 답장 전송
    ack_dm = ""
    if should_send_ack(commands):
        ack_dm = format_ack_dm(commands, today_mmdd=today_mmdd)
        emit(f"  [DM 명령] 접수: {ack_dm}")
        try:
            send_dm_text(ack_dm, "즉시 접수 DM")
        except Exception as exc:
            emit(f"  [DM 전송 오류] 즉시 접수 DM 전송 실패: {exc}")

    # 3. 명령을 차례대로 실행하고 건마다 결과 DM 보장
    results: list[dict[str, Any]] = []
    for cmd in commands:
        emit(f"  [DM 명령] 실행: {format_command_label(cmd, today_mmdd=today_mmdd)}")
        res = execute_dm_command(
            command=cmd,
            state=state,
            config=config,
            now=now,
            dry_run=dry_run,
            log_file=log_file,
            get_discord=get_discord,
            get_git=get_git,
            emit=emit,
        )
        if ack_dm:
            res["ack_dm"] = ack_dm
        results.append(res)
        if on_after_command is not None and not dry_run:
            on_after_command()

    return results
