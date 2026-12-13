"""오비서 한 바퀴 실행 오케스트레이터."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .agy_runner import AgyRunner
from .classifier import (
    CONFLICT_MARKER_REASON,
    LEVEL_GREEN,
    LEVEL_RED,
    LEVEL_YELLOW,
    ClassificationResult,
    check_red_flags,
    evaluate_level,
    find_conflict_markers_in_files,
)
from .commands import handle_dm_message, is_ohyun_dm_message
from .config import expand_path, get_base_dir, member_by_branch, member_by_user_id
from .detector import (
    CommitEvent,
    MentionEvent,
    WorkItem,
    bundle_events,
    detect_discord_mentions,
    detect_git_commits,
    inspect_actual_backend_diff,
    is_ohyun_mention,
)
from .discord_api import DiscordClient
from .formatter import (
    describe_work_item_plain,
    format_conflict_reply_draft,
    format_dm,
    format_work_item_dm,
)
from .git_ops import GitOps
from .laptop_monitor import LaptopLogReader, check_laptop_alerts
from .records import append_log_line, format_draft_block, format_log_line, insert_draft_below_star
from .state import BotState, LockBusyError, ProcessLock
from .team_log import (
    append_team_commit_line,
    build_fallback_summary,
    extract_commit_shas_from_lines,
    format_daily_summary_dm,
    format_team_commit_line,
    read_commit_lines,
    render_daily_summary_section,
    upsert_daily_summary_section,
    validate_daily_summary_json,
)


@dataclass
class RunOptions:
    dry_run: bool = False
    fake_input: str | None = None
    no_agy: str | None = None  # None: 미사용, "__INLINE__": 내장 모의 결과, 그 외: JSON 경로
    init_only: bool = False
    state_dir: str | None = None
    daily_summary: str | None = None  # None: 일반 회차, "__TODAY__": 오늘 KST, 또는 YYYY-MM-DD


@dataclass
class RuntimeDeps:
    """테스트 시 외부 호출을 대체하기 위한 의존성 묶음."""

    discord_client: Any = None
    git_ops: Any = None
    agy_runner: Any = None
    laptop_reader: Any = None
    now_fn: Callable[[], datetime] | None = None
    emit_fn: Callable[[str], None] = print
    sleep_fn: Callable[[float], None] | None = None
    monotonic_fn: Callable[[], float] | None = None


@dataclass
class FakeInputBundle:
    """--fake-input JSON에서 파싱한 가짜 입력 묶음."""

    work_items: list[WorkItem]
    commits: list[CommitEvent]
    dm_messages: list[dict[str, Any]]
    cases: dict[str, dict[str, Any]]
    has_laptop_log: bool = False
    laptop_log: str = ""
    has_laptop_alert_seen: bool = False
    laptop_alert_seen: list[str] | None = None


def _now_kst(config: dict[str, Any], deps: RuntimeDeps) -> datetime:
    if deps.now_fn is not None:
        return deps.now_fn()
    tz = ZoneInfo(str(config.get("timezone", "Asia/Seoul")))
    return datetime.now(tz)


def load_fake_input_bundle(fake_path: Path, config: dict[str, Any]) -> FakeInputBundle:
    """--fake-input JSON에서 멘션 WorkItem, 팀원 커밋, DM 명령, 사전 등록 건, 노트북 로그를 읽는다."""
    raw = json.loads(fake_path.read_text(encoding="utf-8"))
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    backend_prefix = str(config["git"].get("backend_prefix", "backend/"))

    mentions: list[MentionEvent] = []
    for msg in raw.get("discord_messages", []):
        if not is_ohyun_mention(msg, ohyun_id):
            continue
        author = msg.get("author") or {}
        author_id = str(author.get("id", ""))
        info = member_by_user_id(config, author_id)
        author_name = info["name"] if info else (author.get("global_name") or author.get("username") or "알수없음")
        author_slug = info["slug"] if info else "unknown"
        channel_id = str(msg.get("channel_id", ""))
        channel_name = str(
            msg.get("channel_name") or config["discord"]["channels"].get(channel_id, channel_id or "채널")
        )
        mentions.append(
            MentionEvent(
                message_id=str(msg["id"]),
                channel_id=channel_id,
                channel_name=channel_name,
                author_id=author_id,
                author_name=author_name,
                author_slug=author_slug,
                timestamp=str(msg["timestamp"]),
                content=str(msg.get("content", "")),
                is_thread=bool(msg.get("is_thread", False)),
            )
        )

    # 팀원 커밋은 backend 파일만이 아니라 모든 커밋을 기록용 CommitEvent로 읽는다.
    commits: list[CommitEvent] = []
    for item in list(raw.get("git_commits", [])):
        branch = str(item.get("branch", ""))
        uid, info = member_by_branch(config, branch)
        author_name = info["name"] if info else str(item.get("author_name") or branch.removeprefix("origin/"))
        author_slug = info["slug"] if info else str(item.get("author_slug") or branch.removeprefix("origin/"))
        changed_files = [str(f) for f in item.get("changed_files", [])]
        backend_files = [f for f in changed_files if f.startswith(backend_prefix)]
        raw_foreign_ref = item.get("foreign_merge_ref")
        foreign_merge_ref = str(raw_foreign_ref).strip() if raw_foreign_ref else None
        commits.append(
            CommitEvent(
                sha=str(item["sha"]),
                branch=branch,
                author_id=uid or str(item.get("author_id", "")),
                author_name=author_name,
                author_slug=author_slug,
                timestamp=str(item["timestamp"]),
                subject=str(item.get("subject", "")),
                changed_files=changed_files,
                backend_files=backend_files,
                backend_diff=str(item.get("backend_diff", "")),
                parents=list(item.get("parents", [])),
                merged_from_ohyun=bool(item.get("merged_from_ohyun", False)),
                foreign_merge_ref=foreign_merge_ref,
            )
        )

    # 팀원 커밋은 WorkItem에 묶지 않고 Discord 멘션만으로 WorkItem을 만든다.
    items = bundle_events(mentions)
    mock_result = raw.get("mock_agy_result")
    mock_can_merge = raw.get("can_merge_ohyun", True)
    mock_web_conflict = bool(raw.get("ohyun_web_conflict", False))
    raw_busy_files = raw.get("busy_files")
    mock_busy_files = [str(p) for p in raw_busy_files] if isinstance(raw_busy_files, list) else None
    raw_diff_files = raw.get("diff_backend_files")
    mock_diff_files = [str(p) for p in raw_diff_files] if isinstance(raw_diff_files, list) else None
    raw_contents = raw.get("branch_file_contents")
    mock_contents = (
        {str(k): str(v) for k, v in raw_contents.items()} if isinstance(raw_contents, dict) else None
    )

    for item in items:
        item.mock_agy_result = mock_result
        item.mock_can_merge_ohyun = bool(mock_can_merge)
        item.mock_ohyun_web_conflict = mock_web_conflict
        item.mock_busy_files = list(mock_busy_files) if mock_busy_files is not None else None
        item.mock_diff_backend_files = list(mock_diff_files) if mock_diff_files is not None else None
        item.mock_branch_file_contents = dict(mock_contents) if mock_contents is not None else None

    fake_dm_messages = list(raw.get("dm_messages", []))
    fake_cases = {str(k): dict(v) for k, v in dict(raw.get("cases", {})).items()}
    has_laptop_log = "laptop_log" in raw and isinstance(raw.get("laptop_log"), str)
    laptop_log = str(raw.get("laptop_log", "")) if has_laptop_log else ""
    has_laptop_alert_seen = "laptop_alert_seen" in raw
    raw_seen = raw.get("laptop_alert_seen")
    laptop_alert_seen = [str(x) for x in raw_seen] if isinstance(raw_seen, list) else None

    return FakeInputBundle(
        work_items=items,
        commits=commits,
        dm_messages=fake_dm_messages,
        cases=fake_cases,
        has_laptop_log=has_laptop_log,
        laptop_log=laptop_log,
        has_laptop_alert_seen=has_laptop_alert_seen,
        laptop_alert_seen=laptop_alert_seen,
    )


def load_fake_work_items(fake_path: Path, config: dict[str, Any]) -> list[WorkItem]:
    """기존 호환용 래퍼: --fake-input JSON에서 WorkItem 목록만 반환한다."""
    return load_fake_input_bundle(fake_path, config).work_items


def _load_no_agy_result(options: RunOptions, work_item: WorkItem) -> dict[str, Any] | None:
    if options.no_agy and options.no_agy != "__INLINE__":
        path = Path(options.no_agy).expanduser().resolve()
        return json.loads(path.read_text(encoding="utf-8"))
    if work_item.mock_agy_result is not None:
        return dict(work_item.mock_agy_result)
    return None


def _mark_work_item_processed(state: BotState, work_item: WorkItem) -> None:
    for msg in work_item.messages:
        state.mark_message_processed(msg.message_id)
    for commit in work_item.commits:
        state.mark_commit_processed(commit.sha)


def _init_dm_cursor(discord_client: Any, ohyun_id: str, state: BotState) -> None:
    """DM 채널의 현재 최신 메시지 ID를 기준점으로 기록한다(과거 DM 재생 방지)."""
    if not hasattr(discord_client, "get_dm_messages_after"):
        return
    dm_ch_id, _, latest_id = discord_client.get_dm_messages_after(
        ohyun_id,
        after_id=None,
        dm_channel_id=state.dm_channel_id or None,
    )
    if dm_ch_id:
        state.dm_channel_id = dm_ch_id
    if latest_id:
        state.dm_last_message_id = latest_id


def _advance_dm_cursor(state: BotState, msg_id: str) -> None:
    """DM 마지막 확인 메시지 ID를 더 큰 숫자 ID일 때만 앞으로 옮긴다."""
    if msg_id and msg_id.isdigit() and (
        not state.dm_last_message_id.isdigit() or int(msg_id) > int(state.dm_last_message_id)
    ):
        state.dm_last_message_id = msg_id


def _poll_and_handle_dm_commands(
    *,
    config: dict[str, Any],
    options: RunOptions,
    state: BotState,
    state_file: Path,
    now: datetime,
    log_file: Path,
    get_discord: Callable[[], Any],
    get_git: Callable[[], Any],
    emit: Callable[[str], None],
    fake_dm_messages: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """오현↔봇 DM 채널에서 오현이 보낸 새 명령 메시지를 읽어 처리한다."""
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    results: list[dict[str, Any]] = []
    latest_id: str | None = None

    if fake_dm_messages is not None:
        incoming = list(fake_dm_messages)
    else:
        if options.dry_run:
            return results
        discord_client = get_discord()
        if not hasattr(discord_client, "get_dm_messages_after"):
            return results
        dm_ch_id, incoming, latest_id = discord_client.get_dm_messages_after(
            ohyun_id,
            after_id=state.dm_last_message_id or None,
            dm_channel_id=state.dm_channel_id or None,
        )
        if dm_ch_id:
            state.dm_channel_id = dm_ch_id
        if not incoming and latest_id:
            _advance_dm_cursor(state, latest_id)

    def save_progress() -> None:
        if not options.dry_run:
            state.save(state_file)

    processed_dm_ids = set(state.processed_dm_message_ids)
    for msg in incoming:
        msg_id = str(msg.get("id", ""))
        if msg_id and msg_id in processed_dm_ids:
            _advance_dm_cursor(state, msg_id)
            continue
        if not is_ohyun_dm_message(msg, ohyun_id):
            if msg_id:
                state.mark_dm_processed(msg_id)
                processed_dm_ids.add(msg_id)
                _advance_dm_cursor(state, msg_id)
            continue

        content = str(msg.get("content", "")).strip()
        emit(f"  [DM 명령] 수신: {content!r}")
        msg_results = handle_dm_message(
            raw_text=content,
            state=state,
            config=config,
            now=now,
            dry_run=options.dry_run,
            log_file=log_file,
            get_discord=get_discord,
            get_git=get_git,
            emit=emit,
            on_after_command=save_progress,
        )
        results.extend(msg_results)
        if msg_id:
            state.mark_dm_processed(msg_id)
            processed_dm_ids.add(msg_id)
            _advance_dm_cursor(state, msg_id)
            save_progress()

    if latest_id and not incoming:
        _advance_dm_cursor(state, latest_id)

    return results


def _build_case_record(
    *,
    case_id: str,
    seq: int,
    now: datetime,
    level: str,
    status: str,
    work_item: WorkItem,
    classification: ClassificationResult,
    agy_result: dict[str, Any] | None,
    auto_branch: str,
    reply_draft: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    pm = work_item.primary_message
    return {
        "case_id": case_id,
        "date": now.strftime("%Y-%m-%d"),
        "seq": seq,
        "status": status,
        "level": level,
        "author_name": work_item.author_name,
        "author_slug": work_item.author_slug,
        "summary": describe_work_item_plain(work_item, agy_result),
        "auto_branch": auto_branch,
        "git_branch": work_item.git_branch,
        "target_branch": str(config["git"].get("ohyun_branch", "ohyun")),
        "reply_draft": reply_draft,
        "channel_id": pm.channel_id if pm else "",
        "channel_name": pm.channel_name if pm else "",
        "message_id": pm.message_id if pm else "",
        "changed_files": list(classification.changed_files),
        "reasons": list(classification.reasons),
        "created_at": now.isoformat(),
    }


def _record_team_commits(
    *,
    commits: list[CommitEvent],
    config: dict[str, Any],
    options: RunOptions,
    state: BotState,
    team_log_dir: Path,
    bot_name: str,
    emit: Callable[[str], None],
) -> list[dict[str, Any]]:
    """감지된 팀원 커밋을 AI 없이 일일 마크다운 파일(팀원작업/YYYY-MM-DD.md)에 기록한다."""
    logged: list[dict[str, Any]] = []
    for commit in commits:
        date_str, md_line, files_summary = format_team_commit_line(commit, config)
        branch_short = commit.branch.strip().removeprefix("origin/")
        log_path = team_log_dir / f"{date_str}.md"
        emit(f"[{bot_name}] 팀원 커밋 기록: {commit.author_name} {branch_short} {commit.sha[:7]} ({files_summary})")
        if options.dry_run:
            emit(f"  [DRY-RUN 예정] 팀원 작업 기록 ({log_path.name}): {md_line}")
            logged.append(
                {
                    "sha": commit.sha[:7],
                    "branch": branch_short,
                    "author_name": commit.author_name,
                    "date": date_str,
                    "line": md_line,
                    "written": False,
                    "path": str(log_path),
                }
            )
        else:
            written = append_team_commit_line(log_path, date_str, commit.sha, md_line)
            state.mark_commit_processed(commit.sha)
            logged.append(
                {
                    "sha": commit.sha[:7],
                    "branch": branch_short,
                    "author_name": commit.author_name,
                    "date": date_str,
                    "line": md_line,
                    "written": written,
                    "path": str(log_path),
                }
            )
    return logged


def _check_laptop_warnings(
    *,
    config: dict[str, Any],
    options: RunOptions,
    state: BotState,
    now: datetime,
    ohyun_id: str,
    bot_name: str,
    get_discord: Callable[[], Any],
    get_laptop_reader: Callable[[], Any],
    emit: Callable[[str], None],
    fake_bundle: FakeInputBundle | None = None,
) -> list[dict[str, Any]]:
    """노트북 자동갱신 로그의 충돌·기동 실패 경고를 확인해 DM으로 알린다(AI 없음)."""
    results: list[dict[str, Any]] = []

    if fake_bundle is not None:
        if not fake_bundle.has_laptop_log:
            if options.dry_run:
                emit(f"[{bot_name}][DRY-RUN] 노트북 로그 확인 생략(dry-run)")
            return results
        log_text = fake_bundle.laptop_log
        if fake_bundle.has_laptop_alert_seen:
            target_state = (
                BotState(laptop_alert_seen=list(fake_bundle.laptop_alert_seen) if fake_bundle.laptop_alert_seen is not None else None)
                if options.dry_run
                else state
            )
            if not options.dry_run:
                state.laptop_alert_seen = (
                    list(fake_bundle.laptop_alert_seen) if fake_bundle.laptop_alert_seen is not None else None
                )
            force_initialized = False
        else:
            target_state = BotState(laptop_alert_seen=list(state.laptop_alert_seen or [])) if options.dry_run else state
            force_initialized = target_state.laptop_alert_seen is None
    else:
        if not config.get("laptop", {}).get("enabled", True):
            # 12/3부터 노트북은 docker compose 배포라 예전 자동갱신 로그가 없다
            return results
        if options.dry_run:
            emit(f"[{bot_name}][DRY-RUN] 노트북 로그 확인 생략(dry-run)")
            return results
        try:
            log_text, err = get_laptop_reader().read_tail()
        except Exception as exc:
            log_text, err = None, f"ssh 예외: {exc}"
        if err is not None or log_text is None:
            emit(f"[{bot_name}] 노트북 로그 확인 실패 (다음 단계 계속 진행): {err}")
            return results
        target_state = state
        force_initialized = False

    was_first_init, notifications = check_laptop_alerts(
        log_text,
        target_state,
        now=now,
        bot_name=bot_name,
        force_initialized=force_initialized,
    )
    if was_first_init:
        count = len(target_state.laptop_alert_seen or [])
        emit(f"[{bot_name}] 노트북 알림 첫 실행: 기존 경고 {count}건을 본 것으로 기록했습니다(DM 생략).")
        return results

    for alert, dm_text in notifications:
        if options.dry_run:
            emit(f"[{bot_name}][DRY-RUN] 노트북 경고 감지: {alert.raw_line}")
            _emit_dm_preview(emit, dm_text)
        else:
            get_discord().send_dm(ohyun_id, dm_text)
            emit(f"[{bot_name}] 노트북 경고 알림 전송: {alert.raw_line}")
        results.append(
            {
                "kind": alert.kind,
                "key": alert.key,
                "raw_line": alert.raw_line,
                "dm_text": dm_text,
            }
        )
    return results


def run_daily_summary(
    config: dict[str, Any],
    options: RunOptions,
    deps: RuntimeDeps | None = None,
) -> dict[str, Any]:
    """지정한 날짜(기본 오늘 KST)의 팀원 작업 기록을 하루 정리한다(--daily-summary)."""
    deps = deps or RuntimeDeps()
    emit = deps.emit_fn
    base_dir = get_base_dir(config)
    state_dir = expand_path(options.state_dir or config["paths"]["state_dir"], base_dir=base_dir)
    state_file = state_dir / "state.json"
    lock_file = state_dir / "ohyun_bot.lock"
    team_log_dir = expand_path(
        config["paths"].get("team_log_dir", "~/docs/LastPj/진행/팀원작업"),
        base_dir=base_dir,
    )
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    bot_name = str(config.get("bot_name", "오비서"))
    max_daily_runs = int(config["agy"].get("max_daily_runs", 20))
    summary_cfg = config.get("daily_summary", {})
    model = str(summary_cfg.get("model") or config["agy"].get("model", "gemini-4-neon-high"))
    wait_interval = float(summary_cfg.get("lock_wait_interval_seconds", 30))
    wait_max = float(summary_cfg.get("lock_wait_max_seconds", 1200))

    now = _now_kst(config, deps)
    today_key = now.strftime("%Y-%m-%d")

    raw_date = options.daily_summary or "__TODAY__"
    if raw_date == "__TODAY__":
        target_date = today_key
    else:
        try:
            datetime.strptime(raw_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"--daily-summary 날짜 형식이 잘못되었습니다(YYYY-MM-DD 필요): {raw_date}") from exc
        target_date = raw_date

    # 잠금이 바쁘면 30초 간격으로 최대 20분 기다렸다가 실행 (--dry-run은 잠금 파일 생성 안 함)
    lock_ctx: ProcessLock | None = None
    if not options.dry_run:
        lock_ctx = ProcessLock(lock_file)
        try:
            lock_ctx.acquire_with_wait(
                interval_seconds=wait_interval,
                max_wait_seconds=wait_max,
                sleep_fn=deps.sleep_fn,
                monotonic_fn=deps.monotonic_fn,
                on_wait=lambda sec: emit(f"[{bot_name}] 다른 실행이 진행 중입니다 — {int(sec)}초 후 잠금 재시도..."),
            )
        except LockBusyError as exc:
            emit(f"[{bot_name}] {exc} → 하루 정리를 종료합니다.")
            return {"status": "locked", "date": target_date, "dm_sent": False}

    try:
        state = BotState.load(state_file)
        log_path = team_log_dir / f"{target_date}.md"
        commit_lines = read_commit_lines(log_path)

        def get_discord() -> Any:
            if deps.discord_client is None:
                dcfg = config["discord"]
                deps.discord_client = DiscordClient(
                    token_file=expand_path(dcfg["token_file"]),
                    api_base=str(dcfg.get("api_base", "https://discord.com/api/v10")),
                    user_agent=str(dcfg.get("user_agent", "DiscordBot (local, 1)")),
                    max_message_length=int(dcfg.get("max_message_length", 2000)),
                )
            return deps.discord_client

        def get_git() -> Any:
            if deps.git_ops is None:
                deps.git_ops = GitOps(config)
            return deps.git_ops

        def get_agy() -> Any:
            if deps.agy_runner is None:
                deps.agy_runner = AgyRunner(config)
            return deps.agy_runner

        # 1. 기록 파일 없음 또는 '## 기록' 비어 있음 → agy 없이 '- 오늘 팀원 커밋 없음'만 기록(DM 없음)
        if not commit_lines:
            section_text = render_daily_summary_section(None, now=now, empty=True)
            if options.dry_run:
                emit(
                    f"[{bot_name}][DRY-RUN] 하루 정리 ({target_date}): 팀원 커밋 없음 "
                    f"— 파일 쓰기({log_path.name})·agy·DM 생략"
                )
                for ln in section_text.splitlines():
                    emit(f"  {ln}")
                return {
                    "status": "empty",
                    "dry_run": True,
                    "date": target_date,
                    "commit_count": 0,
                    "dm_sent": False,
                    "section": section_text,
                }
            upsert_daily_summary_section(log_path, target_date, section_text)
            emit(f"[{bot_name}] 하루 정리 완료 ({target_date}): 팀원 커밋 없음 ({log_path.name})")
            return {
                "status": "empty",
                "dry_run": False,
                "date": target_date,
                "commit_count": 0,
                "dm_sent": False,
                "section": section_text,
            }

        # 2. --dry-run이면 파일 쓰기·agy·DM 없이 할 일만 출력
        if options.dry_run:
            emit(
                f"[{bot_name}][DRY-RUN] 하루 정리 ({target_date}): 커밋 {len(commit_lines)}건 "
                f"— agy({model}) 1회 실행 및 {log_path.name} 갱신 예정 (파일 쓰기·agy·DM 생략)"
            )
            preview_section: str | None = None
            preview_dm: str | None = None
            if options.no_agy and options.no_agy != "__INLINE__":
                no_agy_path = Path(options.no_agy).expanduser().resolve()
                try:
                    raw_preview = json.loads(no_agy_path.read_text(encoding="utf-8"))
                    validated_preview, val_err = validate_daily_summary_json(raw_preview)
                except Exception as exc:
                    validated_preview, val_err = None, str(exc)
                if validated_preview is not None and val_err is None:
                    preview_section = render_daily_summary_section(validated_preview, now=now, model=model)
                    preview_dm = format_daily_summary_dm(
                        validated_preview,
                        date_str=target_date,
                        now=now,
                        log_path=log_path,
                        bot_name=bot_name,
                    )
                else:
                    fb = build_fallback_summary(commit_lines)
                    fail_msg = f"JSON 이상({val_err})"
                    preview_section = render_daily_summary_section(fb, now=now, failure_reason=fail_msg)
                    preview_dm = format_daily_summary_dm(
                        fb,
                        date_str=target_date,
                        now=now,
                        log_path=log_path,
                        bot_name=bot_name,
                        failure_reason=fail_msg,
                    )
                emit("  [DRY-RUN 예정] 추가할 '## 하루 정리' 내용:")
                for ln in preview_section.splitlines():
                    emit(f"    {ln}")
                if preview_dm:
                    _emit_dm_preview(emit, preview_dm)
                else:
                    emit("  [DRY-RUN 예정] ① 오현 관련 0건 — DM 전송 안 함")
            return {
                "status": "dry_run",
                "dry_run": True,
                "date": target_date,
                "commit_count": len(commit_lines),
                "dm_sent": False,
                "section": preview_section,
                "dm_text": preview_dm,
            }

        # 3. agy 결과 획득 (--no-agy RESULT_JSON 또는 실제/주입 agy 1회 실행)
        raw_result: dict[str, Any] | None = None
        failure_reason: str | None = None

        if options.no_agy and options.no_agy != "__INLINE__":
            no_agy_path = Path(options.no_agy).expanduser().resolve()
            try:
                raw_result = json.loads(no_agy_path.read_text(encoding="utf-8"))
            except Exception as exc:
                failure_reason = f"--no-agy JSON 읽기 실패({exc})"
        else:
            daily_count = state.get_daily_agy_count(today_key)
            if daily_count >= max_daily_runs:
                failure_reason = f"오늘 agy 한도({max_daily_runs}회) 초과"
            else:
                state.increment_daily_agy_count(today_key)
                state.save(state_file)
                summary_dir = state_dir / "daily_summary" / target_date
                summary_dir.mkdir(parents=True, exist_ok=True)
                commit_shas = extract_commit_shas_from_lines(commit_lines)
                policy = config.get("policy", {})
                commit_details = get_git().collect_daily_summary_commit_details(
                    commit_shas,
                    owned_paths=policy.get("ohyun_owned_paths"),
                    owned_keywords=policy.get("ohyun_owned_keywords"),
                )
                raw_result, agy_err = get_agy().run_daily_summary(
                    target_date=target_date,
                    commit_lines=commit_lines,
                    commit_details=commit_details,
                    summary_dir=summary_dir,
                    result_json_path=summary_dir / "result.json",
                    stdout_path=summary_dir / "agy.out.log",
                    stderr_path=summary_dir / "agy.err.log",
                )
                if agy_err:
                    failure_reason = agy_err

        validated: dict[str, Any] | None = None
        if failure_reason is None:
            validated, val_err = validate_daily_summary_json(raw_result)
            if val_err is not None:
                failure_reason = f"JSON 이상({val_err})"

        if failure_reason is not None or validated is None:
            final_summary = build_fallback_summary(commit_lines)
            section_text = render_daily_summary_section(
                final_summary,
                now=now,
                failure_reason=failure_reason or "알 수 없는 오류",
            )
            status = "fallback"
        else:
            final_summary = validated
            section_text = render_daily_summary_section(final_summary, now=now, model=model)
            status = "ok"

        upsert_daily_summary_section(log_path, target_date, section_text)

        dm_text = format_daily_summary_dm(
            final_summary,
            date_str=target_date,
            now=now,
            log_path=log_path,
            bot_name=bot_name,
            failure_reason=failure_reason,
        )
        dm_sent = False
        if dm_text is not None:
            get_discord().send_dm(ohyun_id, dm_text)
            dm_sent = True

        state.save(state_file)
        emit(
            f"[{bot_name}] 하루 정리 완료 ({target_date}, 상태={status}, "
            f"커밋 {len(commit_lines)}건, 오현 관련 {final_summary.get('total_related', 0)}건, "
            f"DM={'전송' if dm_sent else '생략'})"
        )
        return {
            "status": status,
            "dry_run": False,
            "date": target_date,
            "commit_count": len(commit_lines),
            "dm_sent": dm_sent,
            "dm_text": dm_text,
            "section": section_text,
            "failure_reason": failure_reason,
            "summary": final_summary,
        }
    finally:
        if lock_ctx is not None:
            lock_ctx.release()


def run_once(
    config: dict[str, Any],
    options: RunOptions,
    deps: RuntimeDeps | None = None,
) -> dict[str, Any]:
    """오비서 한 바퀴를 실행하고 요약 사전을 반환한다."""
    if options.daily_summary is not None:
        return run_daily_summary(config, options, deps=deps)

    deps = deps or RuntimeDeps()
    emit = deps.emit_fn
    base_dir = get_base_dir(config)
    state_dir = expand_path(options.state_dir or config["paths"]["state_dir"], base_dir=base_dir)
    state_file = state_dir / "state.json"
    lock_file = state_dir / "ohyun_bot.lock"
    draft_file = expand_path(config["paths"]["draft_file"], base_dir=base_dir)
    log_file = expand_path(config["paths"]["log_file"], base_dir=base_dir)
    team_log_dir = expand_path(
        config["paths"].get("team_log_dir", "~/docs/LastPj/진행/팀원작업"),
        base_dir=base_dir,
    )
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    bot_name = str(config.get("bot_name", "오비서"))
    max_daily_runs = int(config["agy"].get("max_daily_runs", 20))
    now = _now_kst(config, deps)
    today_key = now.strftime("%Y-%m-%d")

    # --dry-run일 때는 잠금 파일도 만들지 않는다(파일 쓰기 0건 보장).
    lock_ctx: ProcessLock | None = None
    if not options.dry_run:
        lock_ctx = ProcessLock(lock_file)
        try:
            lock_ctx.acquire()
        except LockBusyError as exc:
            emit(f"[{bot_name}] {exc} → 이번 실행을 건너뜁니다.")
            return {
                "status": "locked",
                "processed": [],
                "commands": [],
                "logged_commits": [],
                "laptop_alerts": [],
            }

    try:
        state = BotState.load(state_file)
        summary: dict[str, Any] = {
            "status": "ok",
            "dry_run": options.dry_run,
            "processed": [],
            "commands": [],
            "logged_commits": [],
            "laptop_alerts": [],
            "planned_actions": [],
        }

        def get_discord() -> Any:
            if deps.discord_client is None:
                dcfg = config["discord"]
                deps.discord_client = DiscordClient(
                    token_file=expand_path(dcfg["token_file"]),
                    api_base=str(dcfg.get("api_base", "https://discord.com/api/v10")),
                    user_agent=str(dcfg.get("user_agent", "DiscordBot (local, 1)")),
                    max_message_length=int(dcfg.get("max_message_length", 2000)),
                )
            return deps.discord_client

        def get_git() -> Any:
            if deps.git_ops is None:
                deps.git_ops = GitOps(config)
            return deps.git_ops

        def get_agy() -> Any:
            if deps.agy_runner is None:
                deps.agy_runner = AgyRunner(config)
            return deps.agy_runner

        def get_laptop_reader() -> Any:
            if deps.laptop_reader is None:
                deps.laptop_reader = LaptopLogReader(config)
            return deps.laptop_reader

        # 1. --init 모드: 현재 위치만 기록
        if options.init_only:
            if options.dry_run:
                emit(f"[{bot_name}][DRY-RUN] --init: 실제 Discord/Git/노트북 조회 및 상태 파일 쓰기를 생략합니다.")
                summary["status"] = "init_dry_run"
                return summary
            discord_client = get_discord()
            _, new_discord_ids = detect_discord_mentions(discord_client, config, state, init_only=True)
            _, new_git_commits = detect_git_commits(get_git(), config, state, init_only=True)
            _init_dm_cursor(discord_client, ohyun_id, state)
            _check_laptop_warnings(
                config=config,
                options=options,
                state=state,
                now=now,
                ohyun_id=ohyun_id,
                bot_name=bot_name,
                get_discord=get_discord,
                get_laptop_reader=get_laptop_reader,
                emit=emit,
                fake_bundle=None,
            )
            state.discord_last_ids = new_discord_ids
            state.git_last_commits = new_git_commits
            state.initialized = True
            state.save(state_file)
            emit(
                f"[{bot_name}] 초기화 완료: Discord 채널 {len(new_discord_ids)}개, "
                f"Git 브랜치 {len(new_git_commits)}개 현재 위치를 기록했습니다."
            )
            summary["status"] = "initialized"
            return summary

        # 2. 감지 단계
        new_discord_ids = dict(state.discord_last_ids)
        new_git_commits = dict(state.git_last_commits)
        first_run_init = False

        if options.fake_input:
            fake_path = Path(options.fake_input).expanduser().resolve()
            fake_bundle = load_fake_input_bundle(fake_path, config)
            work_items = fake_bundle.work_items
            for cid, rec in fake_bundle.cases.items():
                if cid not in state.cases:
                    state.cases[cid] = rec
            emit(
                f"[{bot_name}] 가짜 입력({fake_path.name})에서 멘션 {len(work_items)}건 · 커밋 {len(fake_bundle.commits)}건 감지"
                + (" (DRY-RUN 모드)" if options.dry_run else "")
            )
            if fake_bundle.commits:
                logged = _record_team_commits(
                    commits=fake_bundle.commits,
                    config=config,
                    options=options,
                    state=state,
                    team_log_dir=team_log_dir,
                    bot_name=bot_name,
                    emit=emit,
                )
                summary["logged_commits"].extend(logged)

            laptop_res = _check_laptop_warnings(
                config=config,
                options=options,
                state=state,
                now=now,
                ohyun_id=ohyun_id,
                bot_name=bot_name,
                get_discord=get_discord,
                get_laptop_reader=get_laptop_reader,
                emit=emit,
                fake_bundle=fake_bundle,
            )
            summary["laptop_alerts"].extend(laptop_res)

            if fake_bundle.dm_messages:
                cmd_results = _poll_and_handle_dm_commands(
                    config=config,
                    options=options,
                    state=state,
                    state_file=state_file,
                    now=now,
                    log_file=log_file,
                    get_discord=get_discord,
                    get_git=get_git,
                    emit=emit,
                    fake_dm_messages=fake_bundle.dm_messages,
                )
                summary["commands"].extend(cmd_results)
        else:
            if options.dry_run:
                emit(
                    f"[{bot_name}][DRY-RUN] --fake-input 없이 실행되어 외부 Discord/Git 조회를 생략합니다. "
                    f"가짜 입력으로 점검하려면 --fake-input <json>을 지정하세요."
                )
                emit(f"[{bot_name}][DRY-RUN] 노트북 로그 확인 생략(dry-run)")
                summary["status"] = "dry_run_no_input"
                return summary

            first_run_init = not state.initialized
            discord_client = get_discord()
            mentions, new_discord_ids = detect_discord_mentions(discord_client, config, state, init_only=first_run_init)
            commits, new_git_commits = detect_git_commits(get_git(), config, state, init_only=first_run_init)
            state.discord_last_ids = new_discord_ids
            state.git_last_commits = new_git_commits
            if first_run_init:
                _init_dm_cursor(discord_client, ohyun_id, state)
                _check_laptop_warnings(
                    config=config,
                    options=options,
                    state=state,
                    now=now,
                    ohyun_id=ohyun_id,
                    bot_name=bot_name,
                    get_discord=get_discord,
                    get_laptop_reader=get_laptop_reader,
                    emit=emit,
                    fake_bundle=None,
                )
                state.initialized = True
                state.save(state_file)
                emit(
                    f"[{bot_name}] 첫 실행이므로 현재 위치만 기록했습니다 "
                    f"(Discord {len(new_discord_ids)}곳, Git {len(new_git_commits)}개 브랜치)."
                )
                summary["status"] = "first_init"
                return summary

            # 매 회차 오현↔봇 DM 명령 먼저 처리
            cmd_results = _poll_and_handle_dm_commands(
                config=config,
                options=options,
                state=state,
                state_file=state_file,
                now=now,
                log_file=log_file,
                get_discord=get_discord,
                get_git=get_git,
                emit=emit,
                fake_dm_messages=None,
            )
            summary["commands"].extend(cmd_results)
            if cmd_results:
                state.save(state_file)

            # 팀원 커밋은 AI 없이 일일 파일에만 기록
            if commits:
                logged = _record_team_commits(
                    commits=commits,
                    config=config,
                    options=options,
                    state=state,
                    team_log_dir=team_log_dir,
                    bot_name=bot_name,
                    emit=emit,
                )
                summary["logged_commits"].extend(logged)
                state.save(state_file)

            # 시연 노트북 경고 확인 (AI 없이)
            laptop_res = _check_laptop_warnings(
                config=config,
                options=options,
                state=state,
                now=now,
                ohyun_id=ohyun_id,
                bot_name=bot_name,
                get_discord=get_discord,
                get_laptop_reader=get_laptop_reader,
                emit=emit,
                fake_bundle=None,
            )
            summary["laptop_alerts"].extend(laptop_res)

            # Discord 멘션만으로 WorkItem 생성
            work_items = bundle_events(mentions)
            if not work_items:
                state.save(state_file)
                if not cmd_results and not summary["logged_commits"] and not summary["laptop_alerts"]:
                    emit(f"[{bot_name}] 새 요청이나 팀원 커밋이 없습니다.")
                return summary

        # 3. 오현 작업 중 파일 수집 준비 (실제 실행 시 매 바퀴 1회 수집)
        policy_cfg = config.get("policy", {})
        busy_include_patterns = list(policy_cfg.get("busy_branch_include_patterns", ["ohyun-*"]))
        busy_exclude_patterns = list(policy_cfg.get("busy_branch_exclude_patterns", ["ohyun-web", "ohyun-web-fix"]))
        cached_git_busy_files: set[str] | None = None

        def get_item_busy_files(item: WorkItem) -> set[str]:
            nonlocal cached_git_busy_files
            if item.mock_busy_files is not None:
                return set(item.mock_busy_files)
            if options.dry_run:
                return set()
            if cached_git_busy_files is None:
                cached_git_busy_files = get_git().collect_busy_files(
                    include_patterns=busy_include_patterns,
                    exclude_patterns=busy_exclude_patterns,
                )
            return set(cached_git_busy_files)

        # 4. 건별 처리
        for idx, work_item in enumerate(work_items, start=1):
            if work_item.event_id in state.failed_event_ids:
                emit(f"[{bot_name}] 이전 실패 기록 건({work_item.event_id})은 재시도하지 않고 건너뜁니다.")
                continue

            auto_branch = f"auto/{now.strftime('%Y%m%d-%H%M')}-{work_item.author_slug}"
            if len(work_items) > 1:
                auto_branch = f"{auto_branch}-{idx}"

            emit("-" * 60)
            emit(
                f"[{bot_name}] 건 #{idx}: {work_item.author_name} ({work_item.author_slug}) "
                f"| 메시지 {len(work_item.messages)}개 · 커밋 {len(work_item.commits)}개"
            )
            emit(f"  제목: {work_item.short_title}")
            emit(f"  예정 브랜치: {auto_branch}")

            try:
                outcome = _process_single_item(
                    config=config,
                    options=options,
                    state=state,
                    work_item=work_item,
                    auto_branch=auto_branch,
                    now=now,
                    today_key=today_key,
                    max_daily_runs=max_daily_runs,
                    ohyun_id=ohyun_id,
                    bot_name=bot_name,
                    state_dir=state_dir,
                    draft_file=draft_file,
                    log_file=log_file,
                    get_discord=get_discord,
                    get_git=get_git,
                    get_agy=get_agy,
                    get_busy_files=lambda item=work_item: get_item_busy_files(item),
                    emit=emit,
                )
                summary["processed"].append(outcome)
                summary["planned_actions"].extend(outcome.get("actions", []))
                if not options.dry_run:
                    _mark_work_item_processed(state, work_item)
                    state.save(state_file)
            except Exception as exc:
                err_msg = f"처리 중 예외 발생({work_item.event_id}): {exc}"
                emit(f"  [오류] {err_msg}")
                if not options.dry_run:
                    state.mark_event_failed(work_item.event_id)
                    _mark_work_item_processed(state, work_item)
                    state.save(state_file)
                    try:
                        err_dm = format_dm(
                            level=LEVEL_YELLOW,
                            now=now,
                            bot_name=bot_name,
                            status_override="처리 오류",
                            who=work_item.author_name,
                            what=work_item.short_title,
                            reason=f"{err_msg} (재시도 방지 기록 완료)",
                        )
                        get_discord().send_dm(ohyun_id, err_dm)
                    except Exception:
                        pass
                    try:
                        append_log_line(log_file, format_log_line(now, work_item, LEVEL_YELLOW, f"예외: {exc}"))
                    except Exception:
                        pass
                summary["processed"].append(
                    {"event_id": work_item.event_id, "level": LEVEL_YELLOW, "error": str(exc)}
                )

        # 5. 커밋 없이 끝난 자동 브랜치 정리 (실제 실행에서만, 실패해도 본 작업에 영향 없음)
        if not options.dry_run and options.no_agy is None and work_items:
            try:
                git_for_prune = get_git()
                if hasattr(git_for_prune, "prune_empty_auto_branches"):
                    pruned = git_for_prune.prune_empty_auto_branches()
                    if pruned:
                        emit(f"[{bot_name}] 커밋 없는 자동 브랜치 정리: {', '.join(pruned)}")
                        summary["pruned_auto_branches"] = pruned
            except Exception as exc:  # noqa: BLE001 — 정리는 부가 작업
                emit(f"[{bot_name}] [경고] 자동 브랜치 정리 실패: {exc}")

        if not options.dry_run:
            state.initialized = True
            state.save(state_file)
        return summary
    finally:
        if lock_ctx is not None:
            lock_ctx.release()


def _emit_dm_preview(emit: Callable[[str], None], dm_text: str) -> None:
    emit("  [DRY-RUN 예정] 오현 DM 전송 내용:")
    for line in dm_text.splitlines():
        emit(f"    {line}")


def _process_single_item(
    *,
    config: dict[str, Any],
    options: RunOptions,
    state: BotState,
    work_item: WorkItem,
    auto_branch: str,
    now: datetime,
    today_key: str,
    max_daily_runs: int,
    ohyun_id: str,
    bot_name: str,
    state_dir: Path,
    draft_file: Path,
    log_file: Path,
    get_discord: Callable[[], Any],
    get_git: Callable[[], Any],
    get_agy: Callable[[], Any],
    get_busy_files: Callable[[], set[str]],
    emit: Callable[[str], None],
) -> dict[str, Any]:
    actions: list[str] = []
    backend_prefix = str(config["git"].get("backend_prefix", "backend/"))
    ohyun_web_branch = str(config["git"].get("ohyun_web_branch", "ohyun-web"))

    # 3-0. 팀원 커밋 건이면 origin/ohyun과 팀원 브랜치의 실제 backend 차이 조사
    diff_backend_files: list[str] = []
    branch_file_contents: dict[str, str] = {}
    if work_item.commits:
        git_for_diff = None if options.dry_run else get_git()
        diff_backend_files, branch_file_contents = inspect_actual_backend_diff(
            work_item=work_item,
            git_ops=git_for_diff,
            config=config,
            dry_run=options.dry_run,
        )
        # 커밋 단독 건인데 origin/ohyun과 실제 backend 차이가 없으면 조용히 기록만 (DM 없음, agy 안 돌림)
        if not work_item.messages and len(diff_backend_files) == 0:
            log_line = format_log_line(now, work_item, "skip", "이미 반영됨 (origin/ohyun과 실제 backend 차이 없음)")
            emit("  판정: ⚪ 이미 반영됨 (DM 없음, 기록만)")
            if options.dry_run:
                emit("  [DRY-RUN 예정] DM 전송 안 함")
                emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
                actions.append("append_log")
            else:
                append_log_line(log_file, log_line)
                actions.append("append_log")
            return {
                "event_id": work_item.event_id,
                "level": "skip",
                "reasons": ["이미 반영됨"],
                "changed_files": [],
                "actions": actions,
            }

        # 3-0-2. 차이 나는 backend 파일에 Git 충돌 표시가 남아 있는지 검사 → 🔴(agy 미실행)
        conflict_markers = find_conflict_markers_in_files(
            file_contents=branch_file_contents,
            backend_diff=work_item.backend_diff,
            target_files=diff_backend_files if diff_backend_files else None,
        )
        if conflict_markers:
            case_id, seq = state.next_case_id(now)
            classification = ClassificationResult(
                level=LEVEL_RED,
                reasons=[CONFLICT_MARKER_REASON],
                changed_files=sorted(conflict_markers.keys()),
                tests_ran=False,
                tests_not_run_reason="충돌 표시가 커밋되어 agy를 실행하지 않음",
                conflict_markers=conflict_markers,
            )
            dm_text = format_work_item_dm(
                work_item=work_item,
                classification=classification,
                now=now,
                case_id=case_id,
                seq=seq,
                bot_name=bot_name,
                ohyun_web_branch=ohyun_web_branch,
                backend_prefix=backend_prefix,
            )
            reply_draft = format_conflict_reply_draft(
                author_name=work_item.author_name,
                git_branch=work_item.git_branch,
                conflict_markers=conflict_markers,
                ohyun_web_branch=ohyun_web_branch,
            )
            state.register_case(
                _build_case_record(
                    case_id=case_id,
                    seq=seq,
                    now=now,
                    level=LEVEL_RED,
                    status="red",
                    work_item=work_item,
                    classification=classification,
                    agy_result=None,
                    auto_branch="",
                    reply_draft=reply_draft,
                    config=config,
                )
            )
            conflict_desc = ", ".join(
                f"{p}({'·'.join(str(n) for n in nos)}줄)" for p, nos in conflict_markers.items()
            )
            log_line = format_log_line(now, work_item, LEVEL_RED, f"{CONFLICT_MARKER_REASON}: {conflict_desc}")
            emit(f"  판정: 🔴 손대지 않음 (agy 미실행) — {CONFLICT_MARKER_REASON}: {conflict_desc}")
            if options.dry_run:
                emit("  [DRY-RUN 예정] agy 실행·push·채널 답장 안 함")
                _emit_dm_preview(emit, dm_text)
                emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
                actions.extend(["dm_red", "append_log"])
            else:
                get_discord().send_dm(ohyun_id, dm_text)
                append_log_line(log_file, log_line)
                actions.extend(["dm_red", "append_log"])
            return {
                "event_id": work_item.event_id,
                "case_id": case_id,
                "level": LEVEL_RED,
                "reasons": [CONFLICT_MARKER_REASON],
                "changed_files": classification.changed_files,
                "conflict_markers": conflict_markers,
                "dm_text": dm_text,
                "actions": actions,
            }

    # 3-1. 사전 🔴 검사 (agy 실행 없이 즉시 차단)
    pre_red_reasons = check_red_flags(work_item)
    if pre_red_reasons:
        case_id, seq = state.next_case_id(now)
        reason_text = "; ".join(pre_red_reasons)
        classification = ClassificationResult(
            level=LEVEL_RED,
            reasons=pre_red_reasons,
            changed_files=list(diff_backend_files),
            tests_ran=False,
            tests_not_run_reason="금지 항목 감지",
        )
        dm_text = format_work_item_dm(
            work_item=work_item,
            classification=classification,
            now=now,
            case_id=case_id,
            seq=seq,
            bot_name=bot_name,
            ohyun_web_branch=ohyun_web_branch,
            backend_prefix=backend_prefix,
        )
        state.register_case(
            _build_case_record(
                case_id=case_id,
                seq=seq,
                now=now,
                level=LEVEL_RED,
                status="red",
                work_item=work_item,
                classification=classification,
                agy_result=None,
                auto_branch="",
                reply_draft="",
                config=config,
            )
        )
        log_line = format_log_line(now, work_item, LEVEL_RED, reason_text)
        emit(f"  판정: 🔴 손대지 않음 (agy 미실행) — {reason_text}")
        if options.dry_run:
            _emit_dm_preview(emit, dm_text)
            emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
            actions.extend(["dm_red", "append_log"])
        else:
            get_discord().send_dm(ohyun_id, dm_text)
            append_log_line(log_file, log_line)
            actions.extend(["dm_red", "append_log"])
        return {
            "event_id": work_item.event_id,
            "case_id": case_id,
            "level": LEVEL_RED,
            "reasons": pre_red_reasons,
            "dm_text": dm_text,
            "actions": actions,
        }

    # 3-2. 일일 agy 실행 한도 확인 (설정값 max_daily_runs회)
    daily_count = state.get_daily_agy_count(today_key)
    if daily_count >= max_daily_runs:
        case_id, seq = state.next_case_id(now)
        reason = f"오늘 한도({max_daily_runs}회) 초과 — agy 실행 생략"
        classification = ClassificationResult(
            level=LEVEL_YELLOW,
            reasons=[reason],
            changed_files=list(diff_backend_files),
            tests_ran=False,
            tests_not_run_reason=f"오늘 한도({max_daily_runs}회) 초과",
        )
        dm_text = format_work_item_dm(
            work_item=work_item,
            classification=classification,
            now=now,
            case_id=case_id,
            seq=seq,
            bot_name=bot_name,
            ohyun_web_branch=ohyun_web_branch,
            backend_prefix=backend_prefix,
        )
        state.register_case(
            _build_case_record(
                case_id=case_id,
                seq=seq,
                now=now,
                level=LEVEL_YELLOW,
                status="pending",
                work_item=work_item,
                classification=classification,
                agy_result=None,
                auto_branch="",
                reply_draft="",
                config=config,
            )
        )
        log_line = format_log_line(now, work_item, LEVEL_YELLOW, reason)
        emit(f"  판정: 🟡 확인 필요 — {reason}")
        if options.dry_run:
            _emit_dm_preview(emit, dm_text)
            emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
            actions.extend(["dm_daily_limit", "append_log"])
        else:
            get_discord().send_dm(ohyun_id, dm_text)
            append_log_line(log_file, log_line)
            actions.extend(["dm_daily_limit", "append_log"])
        return {
            "event_id": work_item.event_id,
            "case_id": case_id,
            "level": LEVEL_YELLOW,
            "reasons": [reason],
            "dm_text": dm_text,
            "actions": actions,
        }

    # 3-3. agy 실행 또는 모의 결과 사용
    agy_result: dict[str, Any] | None = None
    agy_error: str | None = None
    actual_changed_files: list[str] | None = None
    can_merge_ohyun = True
    worktree_path = expand_path(config["git"]["worktree_path"])

    use_mock_agy = options.dry_run or options.no_agy is not None
    if use_mock_agy:
        agy_result = _load_no_agy_result(options, work_item)
        can_merge_ohyun = True if work_item.mock_can_merge_ohyun is None else bool(work_item.mock_can_merge_ohyun)
        if agy_result is None:
            agy_error = "모의 agy 결과가 제공되지 않음(dry-run/no-agy)"
        else:
            actual_changed_files = list(agy_result.get("changed_files", []))
            emit("  agy 실행: 생략(모의 결과 JSON 사용)")
    else:
        git_ops = get_git()
        worktree_path = git_ops.prepare_worktree(auto_branch)
        run_tag = now.strftime("%Y%m%d-%H%M%S") + "-" + work_item.author_slug
        run_dir = state_dir / "runs" / run_tag
        result_json_path = run_dir / "result.json"
        stdout_path = run_dir / "agy.out.log"
        stderr_path = run_dir / "agy.err.log"

        state.increment_daily_agy_count(today_key)
        agy_result, agy_error = get_agy().run(
            work_item=work_item,
            worktree_path=worktree_path,
            auto_branch=auto_branch,
            result_json_path=result_json_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        if agy_result is not None:
            actual_changed_files = git_ops.get_changed_files_from_ohyun(worktree_path, auto_branch)
            can_merge_ohyun = git_ops.check_can_merge_ohyun(worktree_path, auto_branch)

    # agy 오류/타임아웃 시 🟡로 처리
    post_conflicts: dict[str, list[int]] = {}
    if agy_error is not None:
        classification = ClassificationResult(
            level=LEVEL_YELLOW,
            reasons=[agy_error],
            tests_ran=False,
            tests_not_run_reason=agy_error,
        )
    else:
        if not use_mock_agy and actual_changed_files:
            git_ops = get_git()
            if hasattr(git_ops, "get_file_content_at_ref"):
                wt_contents: dict[str, str] = {}
                for rel in actual_changed_files:
                    if rel.startswith(backend_prefix):
                        text = git_ops.get_file_content_at_ref(auto_branch, rel)
                        if text is not None:
                            wt_contents[rel] = text
                post_conflicts = find_conflict_markers_in_files(wt_contents)

        busy_files = get_busy_files()
        classification = evaluate_level(
            work_item=work_item,
            agy_result=agy_result,
            can_merge_ohyun=can_merge_ohyun,
            config=config,
            actual_changed_files=actual_changed_files,
            busy_files=busy_files,
            conflict_markers=post_conflicts or None,
        )

    case_id, seq = state.next_case_id(now)

    # 3-4. 🟢 실행 (실제 모드에서 ohyun-web 병합 충돌 시 🟡로 강등)
    if classification.level == LEVEL_GREEN:
        reply_text = str((agy_result or {}).get("reply_text", "")).strip() or "반영하고 시험 통과까지 확인했습니다."
        commit_hash = str((agy_result or {}).get("commit", "")).strip()
        short_hash = commit_hash[:7] if commit_hash else "HEAD"
        web_short_hash = "병합예정" if options.dry_run else ""
        laptop_ok = True

        if not options.dry_run:
            git_ops = get_git()
            if not commit_hash:
                commit_hash = git_ops.get_head_commit(worktree_path)
                short_hash = commit_hash[:7]

            if options.no_agy is None:
                # 1) origin/ohyun push
                git_ops.push_branch(worktree_path, auto_branch, config["git"]["ohyun_branch"])
                actions.append("push_ohyun")

                # 2) origin/ohyun-web 병합 push (충돌 시 🟡로 강등)
                web_ok, web_info = git_ops.merge_and_push_ohyun_web(
                    worktree_path,
                    auto_branch,
                    tag=now.strftime("%Y%m%d-%H%M%S"),
                )
                if not web_ok:
                    classification = ClassificationResult(
                        level=LEVEL_YELLOW,
                        reasons=[f"ohyun에는 반영했으나 {web_info}"],
                        changed_files=classification.changed_files,
                        tests_passed=classification.tests_passed,
                        tests_failed=classification.tests_failed,
                        tests_skipped=classification.tests_skipped,
                        tests_ran=classification.tests_ran,
                    )
                else:
                    web_short_hash = web_info[:7]
                    actions.append("push_ohyun_web")
                    laptop_ok, laptop_out = git_ops.update_demo_laptop()
                    actions.append("update_laptop")
                    if not laptop_ok:
                        emit(f"  [경고] 시연 노트북 갱신 실패: {laptop_out}")
            else:
                # --no-agy 모의 실행에서 강제 충돌 테스트 지원
                if work_item.mock_ohyun_web_conflict:
                    classification = ClassificationResult(
                        level=LEVEL_YELLOW,
                        reasons=["origin/ohyun-web 병합 중 충돌이 발생해 자동 반영을 멈췄습니다"],
                        changed_files=classification.changed_files,
                        tests_passed=classification.tests_passed,
                        tests_failed=classification.tests_failed,
                        tests_skipped=classification.tests_skipped,
                        tests_ran=classification.tests_ran,
                    )

        if classification.level == LEVEL_GREEN:
            reply_message = f"🤖 {bot_name}: {reply_text} (반영 커밋 `{short_hash}`)"
            replied_channel = work_item.primary_message.channel_name if work_item.primary_message else ""
            dm_text = format_work_item_dm(
                work_item=work_item,
                classification=classification,
                now=now,
                case_id=case_id,
                seq=seq,
                bot_name=bot_name,
                agy_result=agy_result,
                auto_branch=auto_branch,
                ohyun_sha=short_hash,
                ohyun_web_sha=web_short_hash,
                laptop_updated=laptop_ok,
                replied_channel=replied_channel,
                ohyun_web_branch=ohyun_web_branch,
                backend_prefix=backend_prefix,
            )
            state.register_case(
                _build_case_record(
                    case_id=case_id,
                    seq=seq,
                    now=now,
                    level=LEVEL_GREEN,
                    status="done",
                    work_item=work_item,
                    classification=classification,
                    agy_result=agy_result,
                    auto_branch=auto_branch,
                    reply_draft=reply_text,
                    config=config,
                )
            )
            log_line = format_log_line(
                now,
                work_item,
                LEVEL_GREEN,
                f"ohyun·ohyun-web 반영 완료(커밋 {short_hash}, 시험 통과 {classification.tests_passed})",
            )
            emit(
                f"  판정: 🟢 자동 (파일 {len(classification.changed_files)}개, "
                f"시험 통과 {classification.tests_passed} / 실패 {classification.tests_failed}, "
                f"기존 API 동작 변경 없음)"
            )
            if options.dry_run:
                emit(f"  [DRY-RUN 예정] git push origin {auto_branch}:{config['git']['ohyun_branch']}")
                emit(f"  [DRY-RUN 예정] 임시 브랜치로 origin/{ohyun_web_branch} 병합 후 push")
                emit(f"  [DRY-RUN 예정] 시연 노트북 갱신: {' '.join(config['deploy']['laptop_update_command'])}")
                if work_item.primary_message:
                    pm = work_item.primary_message
                    emit(f"  [DRY-RUN 예정] #{pm.channel_name} 메시지({pm.message_id})에 답글 전송:")
                    emit(f"    {reply_message}")
                else:
                    emit("  [DRY-RUN 예정] 연결된 Discord 메시지가 없어 채널 답글은 생략")
                _emit_dm_preview(emit, dm_text)
                emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
                actions.extend(["push_ohyun", "push_ohyun_web", "update_laptop", "reply_discord", "dm_green", "append_log"])
            else:
                discord_client = get_discord()
                if work_item.primary_message:
                    pm = work_item.primary_message
                    discord_client.reply_message(pm.channel_id, pm.message_id, reply_message)
                    actions.append("reply_discord")
                discord_client.send_dm(ohyun_id, dm_text)
                actions.append("dm_green")
                append_log_line(log_file, log_line)
                actions.append("append_log")

            return {
                "event_id": work_item.event_id,
                "case_id": case_id,
                "level": LEVEL_GREEN,
                "auto_branch": auto_branch,
                "commit": short_hash,
                "changed_files": classification.changed_files,
                "reasons": classification.reasons,
                "dm_text": dm_text,
                "actions": actions,
            }

    # 3-5. 🔴 실행 (agy 판정 후 🔴로 떨어진 경우)
    if classification.level == LEVEL_RED:
        reason_text = "; ".join(classification.reasons)
        dm_text = format_work_item_dm(
            work_item=work_item,
            classification=classification,
            now=now,
            case_id=case_id,
            seq=seq,
            bot_name=bot_name,
            agy_result=agy_result,
            auto_branch=auto_branch,
            ohyun_web_branch=ohyun_web_branch,
            backend_prefix=backend_prefix,
        )
        reply_draft = (
            format_conflict_reply_draft(
                author_name=work_item.author_name,
                git_branch=work_item.git_branch,
                conflict_markers=classification.conflict_markers,
                ohyun_web_branch=ohyun_web_branch,
            )
            if classification.conflict_markers
            else str((agy_result or {}).get("reply_text", "")).strip()
        )
        state.register_case(
            _build_case_record(
                case_id=case_id,
                seq=seq,
                now=now,
                level=LEVEL_RED,
                status="red",
                work_item=work_item,
                classification=classification,
                agy_result=agy_result,
                auto_branch=auto_branch,
                reply_draft=reply_draft,
                config=config,
            )
        )
        log_line = format_log_line(now, work_item, LEVEL_RED, reason_text)
        emit(f"  판정: 🔴 손대지 않음 — {reason_text}")
        if options.dry_run:
            emit("  [DRY-RUN 예정] push·채널 답장 안 함")
            _emit_dm_preview(emit, dm_text)
            emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
            actions.extend(["dm_red", "append_log"])
        else:
            get_discord().send_dm(ohyun_id, dm_text)
            append_log_line(log_file, log_line)
            actions.extend(["dm_red", "append_log"])
        return {
            "event_id": work_item.event_id,
            "case_id": case_id,
            "level": LEVEL_RED,
            "auto_branch": auto_branch,
            "changed_files": classification.changed_files,
            "reasons": classification.reasons,
            "dm_text": dm_text,
            "actions": actions,
        }

    # 3-6. 🟡 실행 (push·채널 답장 안 함, 오현 DM + 디스코드_모아보내기.md 초안 추가 + 기록)
    reply_draft = (
        str((agy_result or {}).get("reply_text", "")).strip()
        or f"@{work_item.author_name}님 요청하신 내용 확인 중입니다. 검토 마치고 바로 반영해 드릴게요!"
    )
    dm_text = format_work_item_dm(
        work_item=work_item,
        classification=classification,
        now=now,
        case_id=case_id,
        seq=seq,
        bot_name=bot_name,
        agy_result=agy_result,
        auto_branch=auto_branch,
        ohyun_web_branch=ohyun_web_branch,
        backend_prefix=backend_prefix,
    )
    state.register_case(
        _build_case_record(
            case_id=case_id,
            seq=seq,
            now=now,
            level=LEVEL_YELLOW,
            status="pending",
            work_item=work_item,
            classification=classification,
            agy_result=agy_result,
            auto_branch=auto_branch,
            reply_draft=reply_draft,
            config=config,
        )
    )
    draft_block = format_draft_block(work_item, auto_branch, classification, agy_result, now)
    reason_summary = "; ".join(classification.reasons)
    log_line = format_log_line(now, work_item, LEVEL_YELLOW, f"수동 확인 대기({reason_summary})")

    emit(f"  판정: 🟡 확인 필요 — {reason_summary}")
    if options.dry_run:
        emit("  [DRY-RUN 예정] git push·채널 답장 안 함")
        _emit_dm_preview(emit, dm_text)
        emit(f"  [DRY-RUN 예정] {draft_file} 맨 위 '★' 바로 아래에 초안 추가:")
        for line in draft_block.splitlines():
            emit(f"    {line}")
        emit(f"  [DRY-RUN 예정] 자동처리 기록 추가: {log_line}")
        actions.extend(["dm_yellow", "insert_draft", "append_log"])
    else:
        get_discord().send_dm(ohyun_id, dm_text)
        insert_draft_below_star(draft_file, draft_block)
        append_log_line(log_file, log_line)
        actions.extend(["dm_yellow", "insert_draft", "append_log"])

    return {
        "event_id": work_item.event_id,
        "case_id": case_id,
        "level": LEVEL_YELLOW,
        "auto_branch": auto_branch,
        "changed_files": classification.changed_files,
        "reasons": classification.reasons,
        "dm_text": dm_text,
        "actions": actions,
    }
