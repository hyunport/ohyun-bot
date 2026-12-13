"""고정 DM 형식 생성기.

모든 오비서 DM(🟢 자동 반영 완료, 🟡 확인 필요, 🔴 손대지 않음, DM 명령 결과)은
동일한 틀을 사용하며 빈 항목은 줄째 생략한다.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .classifier import ClassificationResult, LEVEL_GREEN, LEVEL_RED, LEVEL_YELLOW
from .detector import WorkItem

HEADER_META = {
    LEVEL_GREEN: ("🟢", "자동 반영 완료"),
    LEVEL_YELLOW: ("🟡", "확인 필요"),
    LEVEL_RED: ("🔴", "손대지 않음"),
}

CONFLICT_IMPACT_TEXT = "팀원 컴퓨터에서 백엔드가 안 켜짐, main 병합 시 문제"


def short_member_name(full_name: str) -> str:
    """한국어 3글자 이름(예: 팀원A)이면 성을 뺀 이름(팀원A)으로 줄인다."""
    name = full_name.strip()
    if len(name) == 3 and all("\uac00" <= ch <= "\ud7a3" for ch in name):
        return name[1:]
    return name or "팀원"


def format_backend_files_summary(files: list[str], backend_prefix: str = "backend/") -> str:
    """바뀐 백엔드 파일 목록을 읽기 쉽게 요약한다. 예: mock_companions.py (1개)"""
    backend_only = [f for f in files if f.startswith(backend_prefix)] or list(files)
    if not backend_only:
        return ""
    basenames = [Path(f).name for f in backend_only]
    counts: dict[str, int] = {}
    for bn in basenames:
        counts[bn] = counts.get(bn, 0) + 1

    labels: list[str] = []
    for path_str in backend_only:
        p = Path(path_str)
        if counts[p.name] > 1 and p.parent.name:
            labels.append(f"{p.parent.name}/{p.name}")
        else:
            labels.append(p.name)
    return f"{', '.join(labels)} ({len(backend_only)}개)"


def format_conflict_problem_line(conflict_markers: dict[str, list[int]]) -> str:
    """충돌 표시 감지 내역을 한 줄로 만든다."""
    if not conflict_markers:
        return ""
    if len(conflict_markers) == 1:
        _, lines = next(iter(conflict_markers.items()))
        line_text = "·".join(str(n) for n in lines)
        return f"⚠ 충돌 표시가 남아 있음 ({line_text}줄)"
    parts = []
    for path_str, lines in conflict_markers.items():
        bn = Path(path_str).name
        line_text = "·".join(str(n) for n in lines)
        parts.append(f"{bn} {line_text}줄")
    return f"⚠ 충돌 표시가 남아 있음 ({', '.join(parts)})"


def format_conflict_fix_command(conflict_markers: dict[str, list[int]], ohyun_web_branch: str = "ohyun-web") -> str:
    """충돌 표시가 커밋된 파일을 origin/ohyun-web 버전으로 되돌리는 명령 문자열."""
    files = " ".join(sorted(conflict_markers.keys()))
    return f"git checkout origin/{ohyun_web_branch} -- {files} → commit → push"


def format_conflict_reply_draft(
    author_name: str,
    git_branch: str,
    conflict_markers: dict[str, list[int]],
    ohyun_web_branch: str = "ohyun-web",
) -> str:
    """충돌 표시가 커밋되었을 때 팀원에게 보낼 안내 초안을 만든다."""
    branch_short = git_branch.removeprefix("origin/") if git_branch else "팀원"
    name = short_member_name(author_name)
    file_parts: list[str] = []
    for path_str, lines in conflict_markers.items():
        line_text = "·".join(str(n) for n in lines)
        file_parts.append(f"`{path_str}` ({line_text}줄)")
    files_arg = " ".join(sorted(conflict_markers.keys()))
    return (
        f"{name}님, `{branch_short}` 브랜치의 {', '.join(file_parts)}에 Git 충돌 표시(`<<<<<<<` / `=======` / `>>>>>>>`)가 그대로 커밋되어 있어요. "
        f"이 상태면 백엔드가 안 켜지고 나중에 main 병합할 때도 문제가 생깁니다. "
        f"아래 명령으로 백엔드 파일을 최신 버전으로 맞춰서 커밋·푸시해 주시면 바로 해결돼요!\n"
        f"`git checkout origin/{ohyun_web_branch} -- {files_arg}` 실행 후 commit → push"
    )


def describe_work_item_plain(work_item: WorkItem, agy_result: dict[str, Any] | None = None) -> str:
    """사건 내용을 비전공자도 바로 이해할 수 있는 쉬운 한 줄로 요약한다."""
    if agy_result:
        summary = str(agy_result.get("summary", "")).strip()
        if summary:
            first_line = summary.splitlines()[0].strip()
            return first_line

    if work_item.commits and not work_item.messages:
        latest = work_item.commits[-1]
        branch_short = (work_item.git_branch or latest.branch).removeprefix("origin/")
        name = short_member_name(work_item.author_name)
        merge_match = re.search(
            r"merge\s+(?:remote-tracking\s+)?branch\s+['\"]?(?:origin/)?([\w./-]+)['\"]?\s+into\s+['\"]?([\w./-]+)['\"]?",
            latest.subject,
            re.IGNORECASE,
        )
        if merge_match:
            src, dst = merge_match.group(1), merge_match.group(2)
            return f"{name}님이 {src}을 {dst}에 합친 커밋"
        if latest.merged_from_ohyun:
            return f"{name}님이 ohyun-web을 {branch_short}에 합친 커밋"
        return f"{name}님이 {branch_short} 브랜치에 올린 커밋: {latest.subject}"

    if work_item.messages:
        first_line = work_item.messages[0].content.strip().splitlines()[0]
        cleaned = re.sub(r"<@!?\d+>", "", first_line).strip()
        return cleaned or first_line

    return work_item.short_title


def format_who_line(work_item: WorkItem) -> str:
    """👤 누가: 줄의 내용을 만든다."""
    parts: list[str] = []
    if work_item.messages:
        ch = work_item.messages[0].channel_name
        parts.append(f"#{ch} 메시지")
    if work_item.commits:
        branch_short = (work_item.git_branch or work_item.commits[-1].branch).removeprefix("origin/")
        shas = ", ".join(c.sha[:7] for c in work_item.commits)
        parts.append(f"{branch_short} 브랜치 커밋 {shas}")
    detail = " / ".join(parts)
    if detail:
        return f"{work_item.author_name} — {detail}"
    return work_item.author_name


def format_dm(
    *,
    level: str,
    now: datetime,
    bot_name: str = "오비서",
    case_id: str | None = None,
    status_override: str | None = None,
    who: str = "",
    what: str = "",
    checked_items: list[str] | None = None,
    reason: str = "",
    recommendation: str = "",
    draft_text: str = "",
    applied_summary: str = "",
    command_hint: str = "",
    auto_branch: str = "",
) -> str:
    """고정 DM 틀로 메시지를 생성한다. 빈 항목은 줄째 생략한다."""
    emoji, default_status = HEADER_META.get(level, ("🟡", "확인 필요"))
    status_label = status_override or default_status
    time_str = now.strftime("%m/%d %H:%M")
    case_part = f" #{case_id}" if case_id else ""
    lines = [f"{emoji} {bot_name} {status_label}{case_part}  ({time_str})"]

    if who.strip():
        lines.append(f"👤 누가: {who.strip()}")
    if what.strip():
        lines.append(f"📝 무슨 일: {what.strip()}")

    valid_checked = [item.strip() for item in (checked_items or []) if item and item.strip()]
    if valid_checked:
        lines.append("🔍 확인한 것:")
        for item in valid_checked:
            lines.append(f" - {item}")

    if reason.strip():
        lines.append(f"⏸ 이유: {reason.strip()}")
    if recommendation.strip():
        lines.append(f"👉 추천: {recommendation.strip()}")
    if draft_text.strip():
        lines.append(f"📨 안내 초안: {draft_text.strip()}")

    if applied_summary.strip():
        lines.append(f"✅ 반영: {applied_summary.strip()}")
    elif command_hint.strip():
        lines.append(f"💬 답장으로 명령: {command_hint.strip()}")

    if auto_branch.strip():
        lines.append(f"📎 브랜치: {auto_branch.strip()}")

    return "\n".join(lines)


def build_command_hint(seq: int | None, allow_proceed: bool = True) -> str:
    """💬 답장으로 명령 줄 텍스트를 만든다."""
    if seq is None:
        return '"상태" 대기 목록'
    if allow_proceed:
        return f'"진행 {seq}" 반영 · "무시 {seq}" 기록만 · "초안 {seq}" 팀원 답장 초안 보기 · "상태" 대기 목록'
    return f'"무시 {seq}" 기록만 · "초안 {seq}" 팀원 답장 초안 보기 · "상태" 대기 목록'


def format_work_item_dm(
    *,
    work_item: WorkItem,
    classification: ClassificationResult,
    now: datetime,
    case_id: str,
    seq: int,
    bot_name: str = "오비서",
    agy_result: dict[str, Any] | None = None,
    auto_branch: str = "",
    ohyun_sha: str = "",
    ohyun_web_sha: str = "",
    laptop_updated: bool = True,
    replied_channel: str = "",
    ohyun_web_branch: str = "ohyun-web",
    backend_prefix: str = "backend/",
) -> str:
    """WorkItem 처리 결과를 고정 DM 틀로 변환한다."""
    who = format_who_line(work_item)
    what = describe_work_item_plain(work_item, agy_result)

    checked_items: list[str] = []
    files_for_display = classification.changed_files or sorted(classification.conflict_markers.keys())
    if not files_for_display and work_item.diff_backend_files:
        files_for_display = list(work_item.diff_backend_files)
    files_summary = format_backend_files_summary(files_for_display, backend_prefix=backend_prefix)
    if files_summary:
        checked_items.append(f"바뀐 백엔드 파일: {files_summary}")

    if classification.conflict_markers:
        checked_items.append(f"문제: {format_conflict_problem_line(classification.conflict_markers)}")

    if classification.tests_ran and (classification.tests_passed > 0 or classification.tests_failed > 0):
        checked_items.append(f"시험: 통과 {classification.tests_passed} / 실패 {classification.tests_failed}")
    elif classification.tests_not_run_reason:
        checked_items.append(f"시험: 안 돌림 — {classification.tests_not_run_reason}")
    elif not classification.tests_ran:
        checked_items.append("시험: 안 돌림 — 사전 단계에서 중단됨")

    reason = ""
    recommendation = ""
    draft_text = ""
    applied_summary = ""
    command_hint = ""

    if classification.level == LEVEL_GREEN:
        applied_parts: list[str] = []
        if ohyun_sha:
            applied_parts.append(f"ohyun {ohyun_sha[:7]}")
        if ohyun_web_sha:
            applied_parts.append(f"ohyun-web {ohyun_web_sha[:7]}")
        applied_parts.append("노트북 갱신" if laptop_updated else "노트북 갱신 실패")
        if replied_channel:
            applied_parts.append(f"#{replied_channel}에 답글")
        applied_summary = " · ".join(applied_parts)
        recommendation = "자동 반영까지 완료되어 별도 조치가 필요 없습니다."
    elif classification.level == LEVEL_RED:
        if classification.conflict_markers:
            reason = f"{'; '.join(classification.reasons)} ({CONFLICT_IMPACT_TEXT})"
            fix_cmd = format_conflict_fix_command(classification.conflict_markers, ohyun_web_branch=ohyun_web_branch)
            recommendation = f"팀원에게 아래 명령 안내 후 정리 요청: `{fix_cmd}`"
            draft_text = format_conflict_reply_draft(
                author_name=work_item.author_name,
                git_branch=work_item.git_branch,
                conflict_markers=classification.conflict_markers,
                ohyun_web_branch=ohyun_web_branch,
            )
            command_hint = build_command_hint(seq, allow_proceed=False)
        else:
            reason = "; ".join(classification.reasons) or "금지 항목 감지"
            recommendation = "민감·금지 작업이므로 직접 확인하고 수동으로 처리하세요."
            command_hint = build_command_hint(seq, allow_proceed=False)
    else:
        # 🟡 확인 필요
        reason = "; ".join(classification.reasons) or "수동 확인 필요"
        if auto_branch:
            recommendation = f'변경 내용을 확인한 뒤 괜찮으면 "진행 {seq}", 넘기려면 "무시 {seq}"라고 답장하세요.'
        else:
            recommendation = '내용을 직접 확인하고 필요 없으면 "무시 ' + str(seq) + '"라고 답장하세요.'
        command_hint = build_command_hint(seq, allow_proceed=True)

    return format_dm(
        level=classification.level,
        now=now,
        bot_name=bot_name,
        case_id=case_id,
        who=who,
        what=what,
        checked_items=checked_items,
        reason=reason,
        recommendation=recommendation,
        draft_text=draft_text,
        applied_summary=applied_summary,
        command_hint=command_hint,
        auto_branch=auto_branch,
    )
