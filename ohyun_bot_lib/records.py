"""자동처리 기록(자동처리_기록.md)과 답장 초안(디스코드_모아보내기.md) 관리."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .classifier import ClassificationResult, LEVEL_LABEL
from .detector import WorkItem


def format_draft_block(
    work_item: WorkItem,
    auto_branch: str,
    classification: ClassificationResult,
    agy_result: dict[str, Any] | None,
    now: datetime,
) -> str:
    """🟡(확인 필요) 건의 답장 초안을 디스코드_모아보내기.md 형식으로 만든다."""
    time_str = now.strftime("%m/%d %H:%M")
    channel_label = f"#{work_item.primary_message.channel_name}" if work_item.primary_message else "Git 감지"
    reasons_text = "; ".join(classification.reasons) or "수동 확인 필요"
    reply_draft = (
        str((agy_result or {}).get("reply_text", "")).strip()
        or f"@{work_item.author_name}님 요청하신 내용 확인 중입니다. 검토 마치고 바로 반영해 드릴게요!"
    )
    test_summary = (
        f"통과 {classification.tests_passed} / 실패 {classification.tests_failed} / 건너뜀 {classification.tests_skipped}"
    )

    lines = [
        f"### [오비서 초안 · {time_str}] {work_item.author_name}님 답장 ({channel_label})",
        f"> 🟡 멈춘 이유: {reasons_text}",
        f"> 브랜치: `{auto_branch}` · 시험: {test_summary}",
        "```",
        reply_draft,
        "```",
    ]
    return "\n".join(lines)


def insert_draft_below_star(draft_file: Path, block: str) -> str:
    """파일 맨 위 '★'가 포함된 줄 바로 아래에 답장 초안 블록을 덧붙인다."""
    if not draft_file.exists():
        new_content = f"# 디스코드 모아 보내기\n\n## ★ 최신\n\n{block}\n"
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text(new_content, encoding="utf-8")
        return new_content

    original = draft_file.read_text(encoding="utf-8")
    lines = original.splitlines()

    star_idx: int | None = None
    for idx, line in enumerate(lines):
        if "★" in line:
            star_idx = idx
            break

    block_lines = ["", *block.splitlines(), ""]
    if star_idx is not None:
        updated_lines = lines[: star_idx + 1] + block_lines + lines[star_idx + 1 :]
    else:
        updated_lines = block_lines + lines

    new_content = "\n".join(updated_lines).rstrip() + "\n"
    draft_file.write_text(new_content, encoding="utf-8")
    return new_content


def format_log_line(
    now: datetime,
    work_item: WorkItem,
    level: str,
    result_text: str,
) -> str:
    """자동처리_기록.md에 추가할 한 줄을 만든다."""
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    extra_labels = {
        "skip": "⚪ 생략",
        "ignored": "⚪ 무시",
    }
    label = LEVEL_LABEL.get(level, extra_labels.get(level, level))
    clean_result = " ".join(result_text.splitlines()).strip()
    return f"- {ts} | [{work_item.author_name}] {work_item.short_title} | {label} | {clean_result}"


def format_plain_log_line(
    now: datetime,
    actor: str,
    title: str,
    level: str,
    result_text: str,
) -> str:
    """WorkItem 없이(DM 명령 처리 등) 자동처리_기록.md에 추가할 한 줄을 만든다."""
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    extra_labels = {
        "skip": "⚪ 생략",
        "ignored": "⚪ 무시",
    }
    label = LEVEL_LABEL.get(level, extra_labels.get(level, level))
    clean_title = " ".join(title.splitlines()).strip()
    clean_result = " ".join(result_text.splitlines()).strip()
    return f"- {ts} | [{actor}] {clean_title} | {label} | {clean_result}"


def append_log_line(log_file: Path, line: str) -> None:
    """자동처리_기록.md 끝에 한 줄을 추가한다."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    if not log_file.exists():
        header = "# 오비서 자동처리 기록\n\n- 시각 | 건 | 단계 | 결과\n"
        log_file.write_text(header + line + "\n", encoding="utf-8")
        return
    with log_file.open("a", encoding="utf-8") as fp:
        fp.write(line + "\n")
