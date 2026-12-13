"""Discord 멘션 감지, Git backend 커밋 감지, 실제 차이 조회, 30분 단위 묶기."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import member_by_branch, member_by_user_id
from .state import BotState


def parse_iso_timestamp(value: str) -> datetime:
    """ISO-8601 타임스탬프를 UTC timezone-aware datetime으로 변환한다."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_ohyun_mention(message: dict[str, Any], ohyun_user_id: str) -> bool:
    """오현을 직접 @멘션한 팀원 메시지인지 판별한다.

    제외 조건:
    - 오현 본인이 작성한 글
    - 봇이 작성한 글
    - @everyone / @here 전체 공지
    """
    author = message.get("author") or {}
    author_id = str(author.get("id", ""))
    if author_id == str(ohyun_user_id):
        return False
    if bool(author.get("bot", False)):
        return False

    content = str(message.get("content", ""))
    if bool(message.get("mention_everyone", False)):
        return False
    if re.search(r"(?:^|\s)@(?:everyone|here)(?:\b|$)", content, re.IGNORECASE):
        return False

    mention_pattern = re.compile(rf"<@!?{re.escape(str(ohyun_user_id))}>")
    if mention_pattern.search(content):
        return True

    for mentioned in message.get("mentions") or []:
        if str(mentioned.get("id", "")) == str(ohyun_user_id):
            return True
    return False


@dataclass
class MentionEvent:
    """감지된 Discord 멘션 1건."""

    message_id: str
    channel_id: str
    channel_name: str
    author_id: str
    author_name: str
    author_slug: str
    timestamp: str
    content: str
    is_thread: bool = False


@dataclass
class CommitEvent:
    """감지된 팀원 브랜치의 새 커밋 1건(모든 파일 변경 포함)."""

    sha: str
    branch: str
    author_id: str
    author_name: str
    author_slug: str
    timestamp: str
    subject: str
    changed_files: list[str]
    backend_files: list[str]
    backend_diff: str = ""
    parents: list[str] = field(default_factory=list)
    merged_from_ohyun: bool = False
    foreign_merge_ref: str | None = None

    @property
    def is_merge(self) -> bool:
        return len(self.parents) >= 2


@dataclass
class WorkItem:
    """처리 단위 1건 (멘션 단독, 커밋 단독, 또는 30분 내 묶인 건)."""

    event_id: str
    author_id: str
    author_name: str
    author_slug: str
    detected_at: str
    messages: list[MentionEvent] = field(default_factory=list)
    commits: list[CommitEvent] = field(default_factory=list)
    git_branch: str = ""
    backend_diff: str = ""
    # origin/ohyun과 팀원 브랜치 사이의 실제 backend 차이 정보
    diff_backend_files: list[str] | None = None
    branch_file_contents: dict[str, str] = field(default_factory=dict)
    # 시험·dry-run 시 가짜 입력에서 전달할 수 있는 선택 값
    mock_agy_result: dict[str, Any] | None = None
    mock_can_merge_ohyun: bool | None = None
    mock_ohyun_web_conflict: bool = False
    mock_busy_files: list[str] | None = None
    mock_diff_backend_files: list[str] | None = None
    mock_branch_file_contents: dict[str, str] | None = None

    @property
    def primary_message(self) -> MentionEvent | None:
        return self.messages[-1] if self.messages else None

    @property
    def touched_backend_files(self) -> list[str]:
        files: set[str] = set()
        for commit in self.commits:
            files.update(commit.backend_files)
        return sorted(files)

    @property
    def short_title(self) -> str:
        if self.messages:
            first_line = self.messages[0].content.strip().splitlines()[0]
            cleaned = re.sub(r"<@!?\d+>", "", first_line).strip()
            text = cleaned or first_line
            return (text[:45] + "…") if len(text) > 45 else text
        if self.commits:
            subject = self.commits[-1].subject.strip()
            return (subject[:45] + "…") if len(subject) > 45 else subject
        return "요청 건"


def _resolve_author_info(config: dict[str, Any], user_id: str, fallback_name: str) -> tuple[str, str]:
    info = member_by_user_id(config, user_id)
    if info:
        return info["name"], info["slug"]
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "", fallback_name.lower()) or f"user-{user_id[-4:]}"
    return fallback_name or f"사용자({user_id})", safe_slug


def collect_monitored_channels(
    discord_client: Any,
    config: dict[str, Any],
) -> list[tuple[str, str, bool]]:
    """감시할 채널 5개와 그 아래 활성 스레드 목록을 반환한다."""
    discord_cfg = config["discord"]
    guild_id = str(discord_cfg["guild_id"])
    channels_map: dict[str, str] = discord_cfg["channels"]

    targets: list[tuple[str, str, bool]] = [
        (str(cid), str(cname), False) for cid, cname in channels_map.items()
    ]
    seen_ids = {cid for cid, _, _ in targets}

    active_threads = discord_client.get_active_threads(guild_id)
    for thread in active_threads:
        tid = str(thread.get("id", ""))
        parent_id = str(thread.get("parent_id", ""))
        if not tid or tid in seen_ids:
            continue
        if parent_id in channels_map:
            parent_name = channels_map[parent_id]
            tname = thread.get("name") or tid
            targets.append((tid, f"{parent_name}/{tname}", True))
            seen_ids.add(tid)
    return targets


def detect_discord_mentions(
    discord_client: Any,
    config: dict[str, Any],
    state: BotState,
    init_only: bool = False,
) -> tuple[list[MentionEvent], dict[str, str]]:
    """감시 채널·스레드에서 오현 멘션 새 메시지를 찾는다.

    처음 실행(해당 채널 last_id 없음)이나 init_only=True일 때는
    현재 최신 메시지 ID만 기록하고 과거 메시지는 처리하지 않는다.
    """
    ohyun_id = str(config["discord"]["ohyun_user_id"])
    targets = collect_monitored_channels(discord_client, config)
    new_last_ids = dict(state.discord_last_ids)
    mentions: list[MentionEvent] = []
    processed = set(state.processed_message_ids)

    for channel_id, channel_name, is_thread in targets:
        last_id = state.discord_last_ids.get(channel_id)
        if init_only or not state.initialized or not last_id:
            latest_id = discord_client.get_latest_message_id(channel_id)
            if latest_id:
                new_last_ids[channel_id] = latest_id
            continue

        messages = discord_client.get_messages_after(channel_id, last_id)
        for msg in messages:
            msg_id = str(msg["id"])
            if int(msg_id) > int(new_last_ids.get(channel_id, "0")):
                new_last_ids[channel_id] = msg_id
            if msg_id in processed:
                continue
            if not is_ohyun_mention(msg, ohyun_id):
                continue
            author = msg.get("author") or {}
            author_id = str(author.get("id", ""))
            fallback_name = author.get("global_name") or author.get("username") or "unknown"
            author_name, author_slug = _resolve_author_info(config, author_id, fallback_name)
            mentions.append(
                MentionEvent(
                    message_id=msg_id,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    author_id=author_id,
                    author_name=author_name,
                    author_slug=author_slug,
                    timestamp=str(msg.get("timestamp", "")),
                    content=str(msg.get("content", "")),
                    is_thread=is_thread,
                )
            )

    return mentions, new_last_ids


def filter_backend_commits(
    raw_commits: list[dict[str, Any]],
    backend_prefix: str = "backend/",
) -> list[dict[str, Any]]:
    """커밋 목록 중 backend/ 아래 파일을 고친 커밋만 추려낸다."""
    result: list[dict[str, Any]] = []
    for commit in raw_commits:
        files = [str(f) for f in commit.get("changed_files", [])]
        backend_files = [f for f in files if f.startswith(backend_prefix)]
        if backend_files:
            enriched = dict(commit)
            enriched["backend_files"] = backend_files
            result.append(enriched)
    return result


def detect_git_commits(
    git_ops: Any,
    config: dict[str, Any],
    state: BotState,
    init_only: bool = False,
) -> tuple[list[CommitEvent], dict[str, str]]:
    """git fetch origin 후 감시 브랜치에서 모든 새 커밋(화면·문서 포함)을 찾는다.

    처음 실행 때는 현재 HEAD 위치만 기록하고 과거 커밋은 처리하지 않는다.
    """
    git_cfg = config["git"]
    backend_prefix = str(git_cfg.get("backend_prefix", "backend/"))
    watch_branches: list[str] = list(git_cfg.get("watch_branches", []))

    git_ops.fetch_origin()
    new_last_commits = dict(state.git_last_commits)
    commits: list[CommitEvent] = []
    processed = set(state.processed_commit_shas)

    for branch in watch_branches:
        head_sha = git_ops.get_branch_head(branch)
        if not head_sha:
            continue
        last_sha = state.git_last_commits.get(branch)
        if init_only or not state.initialized or not last_sha:
            new_last_commits[branch] = head_sha
            continue

        new_last_commits[branch] = head_sha
        if last_sha == head_sha:
            continue

        raw_commits = git_ops.get_commits_between(branch, last_sha)
        user_id, member_info = member_by_branch(config, branch)
        author_name = member_info["name"] if member_info else branch.removeprefix("origin/")
        author_slug = member_info["slug"] if member_info else branch.removeprefix("origin/")

        for item in raw_commits:
            sha = str(item["sha"])
            if sha in processed:
                continue
            changed_files = [str(f) for f in item.get("changed_files", [])]
            backend_files = [f for f in changed_files if f.startswith(backend_prefix)]
            raw_foreign_ref = item.get("foreign_merge_ref")
            foreign_merge_ref = str(raw_foreign_ref).strip() if raw_foreign_ref else None
            commits.append(
                CommitEvent(
                    sha=sha,
                    branch=branch,
                    author_id=user_id or "",
                    author_name=author_name,
                    author_slug=author_slug,
                    timestamp=str(item.get("timestamp", "")),
                    subject=str(item.get("subject", "")),
                    changed_files=changed_files,
                    backend_files=backend_files,
                    backend_diff=str(item.get("backend_diff", "") or ""),
                    parents=list(item.get("parents", [])),
                    merged_from_ohyun=bool(item.get("merged_from_ohyun", False)),
                    foreign_merge_ref=foreign_merge_ref,
                )
            )

    return commits, new_last_commits


def inspect_actual_backend_diff(
    work_item: WorkItem,
    git_ops: Any | None,
    config: dict[str, Any],
    dry_run: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """팀원 커밋들이 건드린 backend 파일에 대해 origin/ohyun과 팀원 브랜치의 현재 내용 차이를 조사한다.

    반환값: (실제로 차이가 나는 backend 파일 목록, {파일경로: 팀원 브랜치 현재 파일 내용})
    """
    if not work_item.commits:
        return [], {}

    touched = work_item.touched_backend_files

    # 가짜 입력에서 실제 차이 목록이나 파일 내용을 명시한 경우 우선 사용
    if work_item.mock_diff_backend_files is not None or work_item.mock_branch_file_contents is not None:
        diff_files = (
            list(work_item.mock_diff_backend_files)
            if work_item.mock_diff_backend_files is not None
            else list(touched)
        )
        file_contents = dict(work_item.mock_branch_file_contents or {})
        work_item.diff_backend_files = diff_files
        work_item.branch_file_contents = file_contents
        return diff_files, file_contents

    if dry_run or git_ops is None or not hasattr(git_ops, "get_diff_files_between"):
        # dry-run이나 단순 테스트 fake에서는 커밋에서 건드린 파일을 그대로 사용
        diff_files = list(touched)
        work_item.diff_backend_files = diff_files
        return diff_files, dict(work_item.branch_file_contents)

    ohyun_branch = str(config["git"].get("ohyun_branch", "ohyun"))
    base_ref = f"origin/{ohyun_branch}"
    target_ref = work_item.git_branch or work_item.commits[-1].branch

    diff_files = git_ops.get_diff_files_between(base_ref, target_ref, touched)
    work_item.diff_backend_files = diff_files

    if not diff_files:
        work_item.backend_diff = ""
        work_item.branch_file_contents = {}
        return [], {}

    if hasattr(git_ops, "get_diff_text_between"):
        actual_diff = git_ops.get_diff_text_between(base_ref, target_ref, diff_files)
        if actual_diff:
            work_item.backend_diff = actual_diff

    file_contents: dict[str, str] = {}
    if hasattr(git_ops, "get_file_content_at_ref"):
        for path in diff_files:
            content = git_ops.get_file_content_at_ref(target_ref, path)
            if content is not None:
                file_contents[path] = content
    work_item.branch_file_contents = file_contents
    return diff_files, file_contents


def bundle_events(
    mentions: list[MentionEvent],
    commits: list[CommitEvent] | None = None,
    window_minutes: int = 30,
) -> list[WorkItem]:
    """감지된 Discord 멘션만으로 WorkItem 목록을 만든다.

    팀원 브랜치 커밋은 AI 검토 없이 별도 일일 파일에 기록하므로 WorkItem에 묶지 않는다.
    """
    _ = commits, window_minutes
    sorted_mentions = sorted(mentions, key=lambda m: parse_iso_timestamp(m.timestamp))
    items: list[WorkItem] = []

    for mention in sorted_mentions:
        items.append(
            WorkItem(
                event_id=f"msg:{mention.message_id}",
                author_id=mention.author_id,
                author_name=mention.author_name,
                author_slug=mention.author_slug,
                detected_at=mention.timestamp,
                messages=[mention],
                commits=[],
                git_branch="",
                backend_diff="",
            )
        )

    items.sort(key=lambda w: parse_iso_timestamp(w.detected_at))
    return items
