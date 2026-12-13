"""오비서 표준 unittest 시험 모음.

실제 Discord API, git push, agy 실행, 외부 파일 수정 없이
전부 가짜 입력과 스파이(fake) 객체로 검증한다.
"""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ohyun_bot_lib.agy_runner import AgyRunner, build_agy_command, render_daily_summary_prompt
from ohyun_bot_lib.classifier import (
    CONFLICT_MARKER_REASON,
    LEVEL_GREEN,
    LEVEL_RED,
    LEVEL_YELLOW,
    TEAM_DIRECT_COMMIT_REASON,
    check_red_flags,
    evaluate_level,
    find_busy_overlaps,
    find_conflict_markers_in_diff,
    find_conflict_markers_in_files,
    find_conflict_markers_in_text,
)
from ohyun_bot_lib.commands import (
    UNKNOWN_COMMAND_TEXT,
    execute_dm_command,
    format_ack_dm,
    format_unknown_command_dm,
    handle_dm_message,
    is_ohyun_dm_message,
    parse_dm_command,
    parse_dm_commands,
)
from ohyun_bot_lib.config import load_config
from ohyun_bot_lib.detector import (
    CommitEvent,
    MentionEvent,
    WorkItem,
    bundle_events,
    detect_git_commits,
    filter_backend_commits,
    is_ohyun_mention,
)
from ohyun_bot_lib.discord_api import split_message
from ohyun_bot_lib.formatter import CONFLICT_IMPACT_TEXT, format_dm, format_work_item_dm
from ohyun_bot_lib.git_ops import (
    GitOps,
    GitSafetyError,
    is_busy_work_branch,
    parse_pytest_summary,
    parse_status_porcelain,
    parse_worktree_list,
)
from ohyun_bot_lib.laptop_monitor import (
    check_laptop_alerts,
    format_laptop_alert_dm,
    parse_laptop_alerts,
)
from ohyun_bot_lib.records import append_log_line, format_draft_block, format_log_line, insert_draft_below_star
from ohyun_bot_lib.runner import RunOptions, RuntimeDeps, run_once
from ohyun_bot_lib.state import BotState, LockBusyError, ProcessLock
from ohyun_bot_lib.team_log import (
    append_team_commit_line,
    build_fallback_summary,
    classify_changed_files,
    classify_file_bucket,
    extract_commit_shas_from_lines,
    find_ohyun_owned_files,
    format_team_commit_line,
    read_commit_lines,
    upsert_daily_summary_section,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OHYUN_ID = "100000000000000002"
YEJIN_ID = "100000000000000008"
YUBEEN_ID = "100000000000000009"


class SpyFailObject:
    """dry-run 중에 어떤 메서드라도 호출되면 즉시 테스트를 실패시키는 스파이."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.calls: list[str] = []

    def __getattr__(self, attr: str):
        def _fail(*args, **kwargs):
            self.calls.append(attr)
            raise AssertionError(f"dry-run 중에 외부 객체 {self._name}.{attr}()가 호출되었습니다!")

        return _fail


class FakeDiscordClient:
    """실제 네트워크 없이 호출 내역만 기록하는 가짜 Discord 클라이언트."""

    def __init__(
        self,
        dm_messages: list[dict] | None = None,
        channel_messages: dict[str, list[dict]] | None = None,
    ) -> None:
        self.dms: list[tuple[str, str]] = []
        self.replies: list[tuple[str, str, str]] = []
        self.dm_messages = list(dm_messages or [])
        self.channel_messages = dict(channel_messages or {})

    def get_active_threads(self, guild_id: str) -> list[dict]:
        return []

    def get_latest_message_id(self, channel_id: str) -> str | None:
        return "100"

    def get_messages_after(self, channel_id: str, after_id: str) -> list[dict]:
        return list(self.channel_messages.get(channel_id, []))

    def get_dm_messages_after(
        self,
        user_id: str,
        after_id: str | None = None,
        dm_channel_id: str | None = None,
    ) -> tuple[str, list[dict], str | None]:
        ch_id = dm_channel_id or "dm-channel-ohyun"
        if not after_id:
            return ch_id, [], "500"
        msgs = [m for m in self.dm_messages if int(str(m["id"])) > int(after_id)]
        latest = str(msgs[-1]["id"]) if msgs else after_id
        return ch_id, msgs, latest

    def send_dm(self, user_id: str, content: str):
        self.dms.append((user_id, content))
        return [{"id": "dm1"}]

    def reply_message(self, channel_id: str, message_id: str, content: str):
        self.replies.append((channel_id, message_id, content))
        return [{"id": "rep1"}]


class FakeGitOps:
    """실제 git 명령 대신 가짜 저장소 상태를 반환하는 객체."""

    def __init__(
        self,
        heads: dict[str, str],
        commits_by_branch: dict[str, list[dict]],
        web_conflict: bool = False,
        busy_files: set[str] | None = None,
        changed_files: list[str] | None = None,
        diff_files_between: list[str] | None = None,
        diff_text_between: str = "",
        file_contents: dict[str, str] | None = None,
        rebase_ok: bool = True,
        rebase_err: str = "최신 origin/ohyun 위로 다시 올리는 중 충돌이 발생했습니다",
        test_ok: bool = True,
        test_counts: dict[str, int] | None = None,
        daily_summary_details: str = "",
    ):
        self.heads = heads
        self.commits_by_branch = commits_by_branch
        self.web_conflict = web_conflict
        self.busy_files = set(busy_files or set())
        self.changed_files = (
            list(changed_files) if changed_files is not None else ["backend/api/schemas/companions.py"]
        )
        self.diff_files_between = diff_files_between
        self.diff_text_between = diff_text_between
        self.file_contents = dict(file_contents or {})
        self.rebase_ok = rebase_ok
        self.rebase_err = rebase_err
        self.test_ok = test_ok
        self.test_counts = dict(test_counts or {"passed": 739, "failed": 0, "skipped": 98, "errors": 0})
        self.daily_summary_details = daily_summary_details
        self.collected_detail_shas: list[list[str]] = []
        self.fetched = False
        self.pushed: list[tuple[str, str]] = []
        self.rebased: list[str] = []
        self.tests_ran: list[str] = []
        self.laptop_updated = False

    def assert_push_allowed(self, remote_branch: str) -> None:
        cleaned = remote_branch.strip().removeprefix("refs/heads/")
        if cleaned in {"main", "master"}:
            raise GitSafetyError(f"금지된 브랜치({remote_branch})에는 절대 push할 수 없습니다")

    def fetch_origin(self) -> None:
        self.fetched = True

    def get_branch_head(self, branch: str) -> str | None:
        return self.heads.get(branch)

    def get_commits_between(self, branch: str, since_sha: str) -> list[dict]:
        return list(self.commits_by_branch.get(branch, []))

    def collect_daily_summary_commit_details(
        self,
        commit_shas: list[str],
        *,
        owned_paths=None,
        owned_keywords=None,
        max_diff_per_commit: int = 4000,
        max_total_diff: int = 24000,
    ) -> str:
        self.collected_detail_shas.append(list(commit_shas))
        if self.daily_summary_details:
            return self.daily_summary_details
        return "\n\n".join(f"### {sha}\n```text\n{sha} 테스트 커밋\n```" for sha in commit_shas)

    def get_commit_backend_diff(self, sha: str, backend_prefix: str = "backend/") -> str:
        return f"diff --git a/{backend_prefix}sample.py b/{backend_prefix}sample.py"

    def get_diff_files_between(
        self,
        base_ref: str,
        target_ref: str,
        paths: list[str] | None = None,
    ) -> list[str]:
        if self.diff_files_between is not None:
            return list(self.diff_files_between)
        return list(paths or [])

    def get_diff_text_between(
        self,
        base_ref: str,
        target_ref: str,
        paths: list[str] | None = None,
        max_chars: int = 20000,
    ) -> str:
        return self.diff_text_between

    def get_file_content_at_ref(self, ref: str, path: str) -> str | None:
        if f"{ref}:{path}" in self.file_contents:
            return self.file_contents[f"{ref}:{path}"]
        return self.file_contents.get(path)

    def prepare_worktree(self, auto_branch: str) -> Path:
        return Path("/tmp/fake-worktree")

    def rebase_auto_branch_onto_ohyun(self, auto_branch: str) -> tuple[bool, Path | None, str]:
        self.rebased.append(auto_branch)
        if not self.rebase_ok:
            return False, None, self.rebase_err
        return True, Path("/tmp/fake-worktree"), "abc1234567890def"

    def run_backend_tests(
        self,
        worktree_path: Path,
        test_command: str,
        timeout_seconds: int = 600,
    ) -> tuple[bool, dict[str, int], str]:
        self.tests_ran.append(test_command)
        return self.test_ok, dict(self.test_counts), "739 passed"

    def get_changed_files_from_ohyun(self, worktree_path: Path, auto_branch: str) -> list[str]:
        return list(self.changed_files)

    def collect_busy_files(
        self,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ) -> set[str]:
        return set(self.busy_files)

    def get_head_commit(self, worktree_path: Path) -> str:
        return "1234567890abcdef"

    def check_can_merge_ohyun(self, worktree_path: Path, auto_branch: str) -> bool:
        return True

    def push_branch(self, worktree_path: Path, local_branch: str, remote_branch: str) -> None:
        self.assert_push_allowed(remote_branch)
        self.pushed.append((local_branch, remote_branch))

    def merge_and_push_ohyun_web(self, worktree_path: Path, auto_branch: str, tag: str) -> tuple[bool, str]:
        self.assert_push_allowed("ohyun-web")
        if self.web_conflict:
            return False, "origin/ohyun-web 병합 중 충돌이 발생해 자동 반영을 멈췄습니다"
        self.pushed.append((auto_branch, "ohyun-web"))
        return True, "fedcba0987654321"

    def update_demo_laptop(self) -> tuple[bool, str]:
        self.laptop_updated = True
        return True, "ok"


class FakeAgyRunner:
    def __init__(self, result: dict | None, error: str | None = None) -> None:
        self.result = result
        self.error = error
        self.calls = 0
        self.summary_calls = 0
        self.last_summary_kwargs: dict | None = None

    def run(self, **kwargs):
        self.calls += 1
        return self.result, self.error

    def run_daily_summary(self, **kwargs):
        self.summary_calls += 1
        self.last_summary_kwargs = dict(kwargs)
        return self.result, self.error


class FakeLaptopLogReader:
    """실제 ssh 없이 지정된 로그 문자열이나 오류를 반환하는 가짜 리더."""

    def __init__(self, log_text: str | None = "", error: str | None = None) -> None:
        self.log_text = log_text
        self.error = error
        self.calls = 0

    def read_tail(self) -> tuple[str | None, str | None]:
        self.calls += 1
        return self.log_text, self.error


class TestMentionDetection(unittest.TestCase):
    """1. Discord 멘션 감지 시험."""

    def test_direct_mention_formats(self) -> None:
        msg_normal = {
            "author": {"id": YEJIN_ID, "bot": False},
            "content": f"<@{OHYUN_ID}> 피드 API 확인 부탁드려요",
            "mention_everyone": False,
        }
        msg_bang = {
            "author": {"id": YEJIN_ID, "bot": False},
            "content": f"<@!{OHYUN_ID}> 확인해 주세요",
            "mention_everyone": False,
        }
        self.assertTrue(is_ohyun_mention(msg_normal, OHYUN_ID))
        self.assertTrue(is_ohyun_mention(msg_bang, OHYUN_ID))

    def test_no_mention_returns_false(self) -> None:
        msg = {
            "author": {"id": YEJIN_ID, "bot": False},
            "content": "오늘 점심 뭐 드실래요?",
            "mention_everyone": False,
            "mentions": [],
        }
        self.assertFalse(is_ohyun_mention(msg, OHYUN_ID))

    def test_everyone_and_here_ignored(self) -> None:
        msg_everyone_flag = {
            "author": {"id": YUBEEN_ID, "bot": False},
            "content": f"@everyone <@{OHYUN_ID}> 오늘 공지입니다",
            "mention_everyone": True,
        }
        msg_everyone_text = {
            "author": {"id": YUBEEN_ID, "bot": False},
            "content": f"@everyone <@{OHYUN_ID}> 전체 안내",
            "mention_everyone": False,
        }
        msg_here_text = {
            "author": {"id": YUBEEN_ID, "bot": False},
            "content": f"@here <@{OHYUN_ID}> 잠깐 모여주세요",
            "mention_everyone": False,
        }
        self.assertFalse(is_ohyun_mention(msg_everyone_flag, OHYUN_ID))
        self.assertFalse(is_ohyun_mention(msg_everyone_text, OHYUN_ID))
        self.assertFalse(is_ohyun_mention(msg_here_text, OHYUN_ID))

    def test_self_and_bot_messages_ignored(self) -> None:
        self_msg = {
            "author": {"id": OHYUN_ID, "bot": False},
            "content": f"<@{OHYUN_ID}> 테스트 메모",
            "mention_everyone": False,
        }
        bot_msg = {
            "author": {"id": "9999999999", "bot": True},
            "content": f"<@{OHYUN_ID}> 자동 알림",
            "mention_everyone": False,
        }
        self.assertFalse(is_ohyun_mention(self_msg, OHYUN_ID))
        self.assertFalse(is_ohyun_mention(bot_msg, OHYUN_ID))


class TestCommitDetectionAndBundling(unittest.TestCase):
    """2. 커밋 감지(backend 변경만) 및 30분 묶기 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")

    def test_filter_backend_commits_only(self) -> None:
        raw = [
            {
                "sha": "aaa111",
                "changed_files": ["frontend/src/App.tsx", "README.md"],
            },
            {
                "sha": "bbb222",
                "changed_files": [
                    "frontend/src/App.tsx",
                    "backend/api/schemas/companions.py",
                    "backend/tests/api/test_companions.py",
                ],
            },
        ]
        filtered = filter_backend_commits(raw, backend_prefix="backend/")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["sha"], "bbb222")
        self.assertEqual(
            filtered[0]["backend_files"],
            ["backend/api/schemas/companions.py", "backend/tests/api/test_companions.py"],
        )

    def test_first_run_only_records_git_heads(self) -> None:
        fake_git = FakeGitOps(
            heads={"origin/member-a": "head111", "origin/member-b": "head222"},
            commits_by_branch={
                "origin/member-a": [
                    {
                        "sha": "old111",
                        "timestamp": "2026-11-27T09:00:00+09:00",
                        "subject": "과거 커밋",
                        "changed_files": ["backend/api/main.py"],
                    }
                ]
            },
        )
        state = BotState(initialized=False)
        commits, new_heads = detect_git_commits(fake_git, self.config, state, init_only=False)
        self.assertTrue(fake_git.fetched)
        self.assertEqual(commits, [])
        self.assertEqual(new_heads["origin/member-a"], "head111")
        self.assertEqual(new_heads["origin/member-b"], "head222")

    def test_bundle_same_member_within_30_minutes(self) -> None:
        """팀원 커밋은 WorkItem에 묶지 않고 Discord 멘션만으로 WorkItem을 만든다."""
        mention = MentionEvent(
            message_id="m1",
            channel_id="100000000000000007",
            channel_name="ui공유",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp="2026-11-27T10:46:00+09:00",
            content=f"<@{OHYUN_ID}> 피드 API 반영 부탁드려요",
        )
        commit_near = CommitEvent(
            sha="7f64f07",
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp="2026-11-27T10:31:00+09:00",
            subject="피드 API 추가",
            changed_files=["backend/api/schemas/companions.py"],
            backend_files=["backend/api/schemas/companions.py"],
        )
        commit_far = CommitEvent(
            sha="9999999",
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp="2026-11-27T12:00:00+09:00",
            subject="1시간 뒤 별도 수정",
            changed_files=["backend/api/main.py"],
            backend_files=["backend/api/main.py"],
        )
        commit_other_member = CommitEvent(
            sha="8888888",
            branch="origin/member-b",
            author_id=YUBEEN_ID,
            author_name="팀원B",
            author_slug="member-b",
            timestamp="2026-11-27T10:40:00+09:00",
            subject="다른 팀원 수정",
            changed_files=["backend/api/health.py"],
            backend_files=["backend/api/health.py"],
        )

        items = bundle_events([mention], [commit_near, commit_far, commit_other_member], window_minutes=30)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].event_id, "msg:m1")
        self.assertEqual(len(items[0].messages), 1)
        self.assertEqual(items[0].commits, [])


class TestLevelClassification(unittest.TestCase):
    """3. 단계 판정 시험 (🟢 조건 하나씩 깨기 → 🟡, 비밀/금지 항목 → 🔴)."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        # 새 규칙상 🟢 후보는 멘션 단독 요청(팀원 커밋 없음)뿐이다.
        self.base_item = WorkItem(
            event_id="msg:1",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            detected_at="2026-11-27T11:30:00+09:00",
            messages=[
                MentionEvent(
                    message_id="1",
                    channel_id="100000000000000007",
                    channel_name="ui공유",
                    author_id=YEJIN_ID,
                    author_name="팀원A",
                    author_slug="member-a",
                    timestamp="2026-11-27T11:30:00+09:00",
                    content=f"<@{OHYUN_ID}> 동행 글 목록에 축제 이름 칸 추가해 주세요. 기존 API는 삭제하거나 변경하지 않았으면 좋겠어요.",
                )
            ],
            commits=[],
            git_branch="",
        )
        self.sample_commit = CommitEvent(
            sha="7f64f07",
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp="2026-11-27T10:31:00+09:00",
            subject="피드 API 추가",
            changed_files=[
                "backend/api/repositories/companions.py",
                "backend/api/routers/community/companions.py",
                "backend/api/schemas/companions.py",
                "backend/api/services/mock_companions.py",
                "backend/tests/api/test_companions.py",
            ],
            backend_files=[
                "backend/api/repositories/companions.py",
                "backend/api/routers/community/companions.py",
                "backend/api/schemas/companions.py",
                "backend/api/services/mock_companions.py",
                "backend/tests/api/test_companions.py",
            ],
        )
        self.base_agy_result = {
            "level": "green",
            "summary": "동행 글 목록에 festival_name 필드 추가 완료",
            "changed_files": [
                "backend/api/repositories/companions.py",
                "backend/api/routers/community/companions.py",
                "backend/api/schemas/companions.py",
                "backend/api/services/mock_companions.py",
                "backend/tests/api/test_companions.py",
            ],
            "tests": {"passed": 739, "failed": 0, "skipped": 98},
            "behavior_change": False,
            "behavior_change_reason": "신규 필드만 추가",
            "reply_text": "반영 완료했습니다.",
            "commit": "abcdef1",
        }

    def test_all_green_conditions_pass(self) -> None:
        res = evaluate_level(self.base_item, self.base_agy_result, True, self.config)
        self.assertEqual(res.level, LEVEL_GREEN)

    def test_commit_only_item_always_yellow(self) -> None:
        commit_only = WorkItem(
            event_id="git:7f64f07",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            detected_at="2026-11-27T10:31:00+09:00",
            messages=[],
            commits=[copy.deepcopy(self.sample_commit)],
            git_branch="origin/member-a",
        )
        res = evaluate_level(commit_only, self.base_agy_result, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)
        self.assertIn(TEAM_DIRECT_COMMIT_REASON, res.reasons)

    def test_mention_bundled_with_commit_always_yellow(self) -> None:
        bundled = copy.deepcopy(self.base_item)
        bundled.commits = [copy.deepcopy(self.sample_commit)]
        bundled.git_branch = "origin/member-a"
        res = evaluate_level(bundled, self.base_agy_result, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)
        self.assertIn(TEAM_DIRECT_COMMIT_REASON, res.reasons)

    def test_busy_files_overlap_becomes_yellow_and_non_overlap_stays_green(self) -> None:
        non_overlapping = {"backend/api/routers/plans/itinerary.py"}
        res_green = evaluate_level(
            self.base_item,
            self.base_agy_result,
            True,
            self.config,
            busy_files=non_overlapping,
        )
        self.assertEqual(res_green.level, LEVEL_GREEN)

        overlapping = {
            "backend/api/schemas/companions.py",
            "backend/api/routers/plans/itinerary.py",
        }
        res_yellow = evaluate_level(
            self.base_item,
            self.base_agy_result,
            True,
            self.config,
            busy_files=overlapping,
        )
        self.assertEqual(res_yellow.level, LEVEL_YELLOW)
        self.assertTrue(
            any("backend/api/schemas/companions.py" in r for r in res_yellow.reasons),
            msg=f"겹친 파일이 사유에 포함되어야 합니다: {res_yellow.reasons}",
        )

    def test_extra_busy_paths_prefix_and_exact_match(self) -> None:
        cfg_prefix = copy.deepcopy(self.config)
        cfg_prefix["policy"]["extra_busy_paths"] = ["backend/api/schemas/"]
        res_prefix = evaluate_level(self.base_item, self.base_agy_result, True, cfg_prefix)
        self.assertEqual(res_prefix.level, LEVEL_YELLOW)
        self.assertTrue(any("backend/api/schemas/companions.py" in r for r in res_prefix.reasons))

        cfg_dir_no_slash = copy.deepcopy(self.config)
        cfg_dir_no_slash["policy"]["extra_busy_paths"] = ["backend/api/repositories"]
        res_dir = evaluate_level(self.base_item, self.base_agy_result, True, cfg_dir_no_slash)
        self.assertEqual(res_dir.level, LEVEL_YELLOW)
        self.assertTrue(any("backend/api/repositories/companions.py" in r for r in res_dir.reasons))

        cfg_unrelated = copy.deepcopy(self.config)
        cfg_unrelated["policy"]["extra_busy_paths"] = ["backend/api/plans/"]
        res_ok = evaluate_level(self.base_item, self.base_agy_result, True, cfg_unrelated)
        self.assertEqual(res_ok.level, LEVEL_GREEN)

        # 유사 이름 경로 오탐 방지 (backend/api/schemas 가 backend/api/schemas_v2 에 걸리지 않음)
        self.assertEqual(
            find_busy_overlaps(
                ["backend/api/schemas_v2/foo.py"],
                busy_files=set(),
                extra_busy_paths=["backend/api/schemas"],
            ),
            [],
        )

    def test_break_tests_failed_becomes_yellow(self) -> None:
        bad = copy.deepcopy(self.base_agy_result)
        bad["tests"]["failed"] = 1
        res = evaluate_level(self.base_item, bad, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_break_more_than_5_files_becomes_yellow(self) -> None:
        bad = copy.deepcopy(self.base_agy_result)
        bad["changed_files"].append("backend/api/extra.py")
        res = evaluate_level(self.base_item, bad, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_break_outside_backend_becomes_yellow(self) -> None:
        bad = copy.deepcopy(self.base_agy_result)
        bad["changed_files"] = ["backend/api/main.py", "frontend/src/App.tsx"]
        res = evaluate_level(self.base_item, bad, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_break_sql_migration_docs_db_becomes_yellow(self) -> None:
        for path in [
            "backend/query.sql",
            "backend/migrations/0031_init.py",
            "Docs/Step 2/db/schema.md",
        ]:
            bad = copy.deepcopy(self.base_agy_result)
            bad["changed_files"] = ["backend/api/main.py", path]
            res = evaluate_level(self.base_item, bad, True, self.config)
            self.assertEqual(res.level, LEVEL_YELLOW, msg=f"{path}는 🟡여야 합니다")

    def test_break_behavior_change_true_becomes_yellow(self) -> None:
        bad = copy.deepcopy(self.base_agy_result)
        bad["behavior_change"] = True
        res = evaluate_level(self.base_item, bad, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_break_cannot_merge_ohyun_becomes_yellow(self) -> None:
        res = evaluate_level(self.base_item, self.base_agy_result, False, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_agy_proposes_yellow_stays_yellow(self) -> None:
        bad = copy.deepcopy(self.base_agy_result)
        bad["level"] = "yellow"
        res = evaluate_level(self.base_item, bad, True, self.config)
        self.assertEqual(res.level, LEVEL_YELLOW)

    def test_red_flags_secret_main_delete_env(self) -> None:
        red_messages = [
            "TMAP API 키를 .env에 넣어주세요",
            "봇 토큰 교체 부탁해요",
            "DB 비밀번호 바꿔주세요",
            "main 브랜치에 바로 push 해주세요",
            "이전 테이블을 삭제해 주세요",
            "계정 권한 변경 부탁드립니다",
        ]
        for text in red_messages:
            item = copy.deepcopy(self.base_item)
            item.messages[0].content = f"<@{OHYUN_ID}> {text}"
            reasons = check_red_flags(item)
            self.assertTrue(len(reasons) > 0, msg=f"🔴 감지 실패: {text}")
            res = evaluate_level(item, self.base_agy_result, True, self.config)
            self.assertEqual(res.level, LEVEL_RED, msg=f"🔴 판정 실패: {text}")

        # 비밀 파일 변경
        secret_res = copy.deepcopy(self.base_agy_result)
        secret_res["changed_files"] = ["backend/.env.local"]
        res = evaluate_level(self.base_item, secret_res, True, self.config)
        self.assertEqual(res.level, LEVEL_RED)


class TestBusyFilesCollection(unittest.TestCase):
    """3-2. 오현 작업 중 브랜치·worktree 파일 수집 시험 (가짜 git 결과 사용)."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")

    def test_is_busy_work_branch_patterns(self) -> None:
        includes = self.config["policy"]["busy_branch_include_patterns"]
        excludes = self.config["policy"]["busy_branch_exclude_patterns"]

        self.assertTrue(is_busy_work_branch("ohyun-5type", includes, excludes))
        self.assertTrue(is_busy_work_branch("ohyun-fix-search", includes, excludes))
        self.assertFalse(is_busy_work_branch("ohyun-web", includes, excludes))
        self.assertFalse(is_busy_work_branch("ohyun-web-fix", includes, excludes))
        self.assertFalse(is_busy_work_branch("ohyun", includes, excludes))
        self.assertFalse(is_busy_work_branch("main", includes, excludes))
        self.assertFalse(is_busy_work_branch("member-a", includes, excludes))

    def test_parse_worktree_list_and_status_porcelain(self) -> None:
        wt_out = (
            "worktree /home/koh15/work/Final3team\n"
            "HEAD aaa111\n"
            "branch refs/heads/ohyun\n\n"
            "worktree /home/koh15/work/Final3team-w5\n"
            "HEAD bbb222\n"
            "branch refs/heads/ohyun-5type\n\n"
            "worktree /home/koh15/work/Final3team-detached\n"
            "HEAD ccc333\n"
            "detached\n"
        )
        parsed_wt = parse_worktree_list(wt_out)
        self.assertEqual(
            parsed_wt,
            {
                "ohyun": Path("/home/koh15/work/Final3team"),
                "ohyun-5type": Path("/home/koh15/work/Final3team-w5"),
            },
        )

        status_out = (
            " M backend/api/schemas/companions.py\n"
            "?? backend/api/services/new_service.py\n"
            "R  backend/api/old.py -> backend/api/new.py\n"
        )
        self.assertEqual(
            parse_status_porcelain(status_out),
            [
                "backend/api/new.py",
                "backend/api/old.py",
                "backend/api/schemas/companions.py",
                "backend/api/services/new_service.py",
            ],
        )

    def test_collect_busy_files_with_fake_git_excludes_web_branches(self) -> None:
        git_ops = GitOps(self.config)

        def fake_run_git(args: list[str], cwd: Path | None = None, check: bool = True):
            target = str(cwd or git_ops.repo_path)
            if args == ["worktree", "list", "--porcelain"]:
                stdout = (
                    "worktree /home/koh15/work/Final3team\n"
                    "HEAD 111\n"
                    "branch refs/heads/ohyun\n\n"
                    "worktree /home/koh15/work/Final3team-w5\n"
                    "HEAD 222\n"
                    "branch refs/heads/ohyun-5type\n\n"
                    "worktree /home/koh15/work/Final3team-webfix\n"
                    "HEAD 333\n"
                    "branch refs/heads/ohyun-web-fix\n"
                )
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            if args == ["branch", "--format=%(refname:short)"]:
                stdout = "main\nohyun\nohyun-5type\nohyun-local-only\nohyun-web\nohyun-web-fix\n"
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            if args == ["diff", "--name-only", "origin/ohyun...ohyun-5type"]:
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "backend/api/schemas/companions.py\n", ""
                )
            if args == ["diff", "--name-only", "origin/ohyun...ohyun-local-only"]:
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "backend/api/repositories/festivals.py\n", ""
                )
            if args == ["diff", "--name-only", "origin/ohyun...ohyun-web"]:
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "backend/api/ignored_web.py\n", ""
                )
            if args == ["diff", "--name-only", "origin/ohyun...ohyun-web-fix"]:
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "backend/api/ignored_webfix.py\n", ""
                )
            if args[:2] == ["-c", "core.quotepath=false"] and "status" in args:
                if target.endswith("Final3team-w5"):
                    stdout = " M backend/api/routers/plans/itinerary.py\n?? backend/api/services/draft_5type.py\n"
                    return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
                if target.endswith("Final3team-webfix"):
                    stdout = " M backend/api/ignored_webfix_dirty.py\n"
                    return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        git_ops._run_git = fake_run_git  # type: ignore[method-assign]

        policy = self.config["policy"]
        busy = git_ops.collect_busy_files(
            include_patterns=policy["busy_branch_include_patterns"],
            exclude_patterns=policy["busy_branch_exclude_patterns"],
        )

        # ohyun-5type(diff + 미커밋)과 ohyun-local-only(diff)는 포함
        self.assertEqual(
            busy,
            {
                "backend/api/schemas/companions.py",
                "backend/api/routers/plans/itinerary.py",
                "backend/api/services/draft_5type.py",
                "backend/api/repositories/festivals.py",
            },
        )
        # ohyun-web · ohyun-web-fix 파일은 절대 포함되지 않음
        self.assertNotIn("backend/api/ignored_web.py", busy)
        self.assertNotIn("backend/api/ignored_webfix.py", busy)
        self.assertNotIn("backend/api/ignored_webfix_dirty.py", busy)

        # 수집된 busy 집합으로 evaluate_level 검증 (겹침 → 🟡, 안 겹침 → 🟢)
        mention_item = WorkItem(
            event_id="msg:busy-check",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            detected_at="2026-11-27T11:30:00+09:00",
            messages=[
                MentionEvent(
                    message_id="busy-check",
                    channel_id="100000000000000007",
                    channel_name="ui공유",
                    author_id=YEJIN_ID,
                    author_name="팀원A",
                    author_slug="member-a",
                    timestamp="2026-11-27T11:30:00+09:00",
                    content=f"<@{OHYUN_ID}> 동행 글 목록에 축제 이름 칸 추가해 주세요",
                )
            ],
        )
        agy_overlap = {
            "level": "green",
            "changed_files": ["backend/api/schemas/companions.py", "backend/tests/api/test_companions.py"],
            "tests": {"passed": 744, "failed": 0, "skipped": 98},
            "behavior_change": False,
        }
        agy_clean = {
            "level": "green",
            "changed_files": ["backend/api/ignored_web.py", "backend/tests/api/test_companions.py"],
            "tests": {"passed": 744, "failed": 0, "skipped": 98},
            "behavior_change": False,
        }
        res_overlap = evaluate_level(mention_item, agy_overlap, True, self.config, busy_files=busy)
        res_clean = evaluate_level(mention_item, agy_clean, True, self.config, busy_files=busy)
        self.assertEqual(res_overlap.level, LEVEL_YELLOW)
        self.assertTrue(any("backend/api/schemas/companions.py" in r for r in res_overlap.reasons))
        self.assertEqual(res_clean.level, LEVEL_GREEN)


class TestMessageSplitting(unittest.TestCase):
    """4. DM 2000자 분할 시험."""

    def test_short_message_single_chunk(self) -> None:
        self.assertEqual(split_message("짧은 메시지", limit=2000), ["짧은 메시지"])

    def test_long_message_split_respects_limit(self) -> None:
        lines = [f"{i:04d}번째 알림 줄입니다. 확인해 주세요." for i in range(250)]
        long_text = "\n".join(lines)
        self.assertGreater(len(long_text), 4000)

        chunks = split_message(long_text, limit=2000)
        self.assertGreaterEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 2000)
            self.assertTrue(len(chunk) > 0)
        self.assertIn("0000번째", chunks[0])
        self.assertIn("0249번째", chunks[-1])

    def test_no_whitespace_long_string(self) -> None:
        raw = "가" * 4500
        chunks = split_message(raw, limit=2000)
        self.assertEqual([len(c) for c in chunks], [2000, 2000, 500])
        self.assertEqual("".join(chunks), raw)


class TestDryRunAndSafety(unittest.TestCase):
    """5. dry-run 무부작용 검증, 안전장치, 기록 파일 삽입 검증."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 27, 11, 40, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_dry_run_makes_zero_external_calls_and_writes_no_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            spy_discord = SpyFailObject("discord")
            spy_git = SpyFailObject("git")
            spy_agy = SpyFailObject("agy")
            spy_laptop = SpyFailObject("laptop")
            logs: list[str] = []

            deps = RuntimeDeps(
                discord_client=spy_discord,
                git_ops=spy_git,
                agy_runner=spy_agy,
                laptop_reader=spy_laptop,
                now_fn=lambda: self.fixed_now,
                emit_fn=logs.append,
            )

            # 예시 1: 커밋은 기록만(logged_commits 1건), 멘션은 단독 요청으로 🟢
            res1 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_1_member_a_feed_yellow.json"),
                ),
                deps=deps,
            )
            self.assertEqual(len(res1["logged_commits"]), 1)
            self.assertEqual(res1["processed"][0]["level"], LEVEL_GREEN)

            # 예시 2 (마이그레이션 SQL → 🟡, 커밋은 별도 기록)
            res2 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_2_migration_yellow.json"),
                ),
                deps=deps,
            )
            self.assertEqual(len(res2["logged_commits"]), 1)
            self.assertEqual(res2["processed"][0]["level"], LEVEL_YELLOW)

            # 예시 3 (멘션 단독 + 조건 충족 → 🟢)
            res3 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_3_mention_only_green.json"),
                ),
                deps=deps,
            )
            self.assertEqual(res3["processed"][0]["level"], LEVEL_GREEN)

            # 예시 4 (멘션 단독이지만 작업 중 파일과 겹침 → 🟡)
            res4 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_4_busy_overlap_yellow.json"),
                ),
                deps=deps,
            )
            self.assertEqual(res4["processed"][0]["level"], LEVEL_YELLOW)
            self.assertTrue(
                any("backend/api/schemas/companions.py" in r for r in res4["processed"][0]["reasons"])
            )

            # 예시 6 (커밋 기록만), 예시 7 (노트북 충돌)
            res6 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_6_commits_log_only.json"),
                ),
                deps=deps,
            )
            self.assertEqual(len(res6["logged_commits"]), 2)
            self.assertEqual(res6["processed"], [])

            res7 = run_once(
                cfg,
                RunOptions(
                    dry_run=True,
                    fake_input=str(PROJECT_ROOT / "examples/example_7_laptop_conflict.json"),
                ),
                deps=deps,
            )
            self.assertEqual(len(res7["laptop_alerts"]), 1)

            # 스파이 호출 0건, 생성된 파일 0건
            self.assertEqual(spy_discord.calls, [])
            self.assertEqual(spy_git.calls, [])
            self.assertEqual(spy_agy.calls, [])
            self.assertEqual(spy_laptop.calls, [])
            self.assertFalse((tmp / "state").exists())
            self.assertFalse((tmp / "디스코드_모아보내기.md").exists())
            self.assertFalse((tmp / "자동처리_기록.md").exists())
            self.assertFalse((tmp / "팀원작업").exists())

    def test_main_branch_push_blocked(self) -> None:
        git_ops = GitOps(self.config)
        with self.assertRaises(GitSafetyError):
            git_ops.assert_push_allowed("main")
        with self.assertRaises(GitSafetyError):
            git_ops.assert_push_allowed("refs/heads/main")
        # 허용 브랜치는 통과
        git_ops.assert_push_allowed("ohyun")
        git_ops.assert_push_allowed("ohyun-web")

    def test_insert_draft_below_star_and_append_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            draft_path = Path(tmpdir) / "디스코드_모아보내기.md"
            draft_path.write_text(
                "# 디스코드 모아 보내기\n\n## ★ 11/27 최신\n\n### 기존 항목\n내용\n",
                encoding="utf-8",
            )
            block = "### [오비서 초안] 테스트\n```\n답장 초안\n```"
            insert_draft_below_star(draft_path, block)
            updated = draft_path.read_text(encoding="utf-8")
            star_pos = updated.index("## ★ 11/27 최신")
            draft_pos = updated.index("### [오비서 초안] 테스트")
            old_pos = updated.index("### 기존 항목")
            self.assertLess(star_pos, draft_pos)
            self.assertLess(draft_pos, old_pos)

            log_path = Path(tmpdir) / "자동처리_기록.md"
            item = WorkItem(
                event_id="e1",
                author_id=YEJIN_ID,
                author_name="팀원A",
                author_slug="member-a",
                detected_at="2026-11-27T11:40:00+09:00",
            )
            append_log_line(log_path, format_log_line(self.fixed_now, item, LEVEL_GREEN, "반영 완료"))
            self.assertIn("🟢 자동 | 반영 완료", log_path.read_text(encoding="utf-8"))

    def test_daily_agy_limit_and_web_conflict_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            # 일일 한도(설정값)에 이미 도달한 상태 저장
            state_path = tmp / "state" / "state.json"
            limit = int(cfg["agy"]["max_daily_runs"])
            state = BotState(initialized=True, daily_agy_runs={"2026-11-27": limit})
            state.save(state_path)

            fake_discord = FakeDiscordClient()
            fake_agy = FakeAgyRunner(result={"level": "green"})
            fake_git = FakeGitOps(heads={}, commits_by_branch={})

            res = run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_3_mention_only_green.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res["processed"][0]["level"], LEVEL_YELLOW)
            self.assertEqual(fake_agy.calls, 0)
            self.assertIn("오늘 한도", fake_discord.dms[0][1])

            # ohyun-web 병합 충돌 시 🟡로 강등되는지 확인 (멘션 단독 🟢 후보 예시 3 사용)
            state2 = BotState(initialized=True, daily_agy_runs={"2026-11-27": 0})
            state2.save(state_path)
            fake_discord2 = FakeDiscordClient()
            fake_git_conflict = FakeGitOps(heads={}, commits_by_branch={}, web_conflict=True)
            example3 = json.loads(
                (PROJECT_ROOT / "examples/example_3_mention_only_green.json").read_text(encoding="utf-8")
            )
            fake_agy2 = FakeAgyRunner(result=example3["mock_agy_result"])

            res2 = run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_3_mention_only_green.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord2,
                    git_ops=fake_git_conflict,
                    agy_runner=fake_agy2,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res2["processed"][0]["level"], LEVEL_YELLOW)
            self.assertEqual(fake_discord2.replies, [])
            self.assertIn("ohyun-web", fake_discord2.dms[0][1])

    def test_yellow_reasons_visible_in_dm_log_and_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            draft_path = tmp / "디스코드_모아보내기.md"
            log_path = tmp / "자동처리_기록.md"
            team_log_dir = tmp / "팀원작업"
            cfg["paths"]["draft_file"] = str(draft_path)
            cfg["paths"]["log_file"] = str(log_path)
            cfg["paths"]["team_log_dir"] = str(team_log_dir)

            state = BotState(initialized=True, daily_agy_runs={"2026-11-27": 0})
            state.save(tmp / "state" / "state.json")

            # 1) 예시 2: 마이그레이션 SQL 🟡 사유가 DM·기록·답장 초안에 그대로 보이고, 커밋은 팀원작업 파일에 기록
            ex2 = json.loads(
                (PROJECT_ROOT / "examples/example_2_migration_yellow.json").read_text(encoding="utf-8")
            )
            fake_discord1 = FakeDiscordClient()
            fake_git1 = FakeGitOps(
                heads={},
                commits_by_branch={},
                changed_files=ex2["mock_agy_result"]["changed_files"],
            )
            run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_2_migration_yellow.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord1,
                    git_ops=fake_git1,
                    agy_runner=FakeAgyRunner(result=ex2["mock_agy_result"]),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(fake_git1.pushed, [])
            expected_migration = "마이그레이션·SQL 파일 변경 포함"
            self.assertIn(expected_migration, fake_discord1.dms[0][1])
            self.assertIn(expected_migration, draft_path.read_text(encoding="utf-8"))
            self.assertIn(expected_migration, log_path.read_text(encoding="utf-8"))
            self.assertTrue((team_log_dir / "2026-11-27.md").exists())

            # 2) 예시 4: 작업 중 파일 겹침 사유와 파일명이 DM·기록·답장 초안에 그대로 보이는지 확인
            ex4 = json.loads(
                (PROJECT_ROOT / "examples/example_4_busy_overlap_yellow.json").read_text(encoding="utf-8")
            )
            fake_discord4 = FakeDiscordClient()
            fake_git4 = FakeGitOps(
                heads={},
                commits_by_branch={},
                changed_files=ex4["mock_agy_result"]["changed_files"],
            )
            run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_4_busy_overlap_yellow.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord4,
                    git_ops=fake_git4,
                    agy_runner=FakeAgyRunner(result=ex4["mock_agy_result"]),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(fake_git4.pushed, [])
            expected_overlap = "오현 작업 중 파일과 겹침: backend/api/schemas/companions.py"
            self.assertIn(expected_overlap, fake_discord4.dms[0][1])
            self.assertIn(expected_overlap, draft_path.read_text(encoding="utf-8"))
            self.assertIn(expected_overlap, log_path.read_text(encoding="utf-8"))

    def test_process_lock_prevents_concurrent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "ohyun_bot.lock"
            lock1 = ProcessLock(lock_path)
            lock2 = ProcessLock(lock_path)
            lock1.acquire()
            try:
                with self.assertRaises(LockBusyError):
                    lock2.acquire()
            finally:
                lock1.release()
            # 해제 후 재획득 가능
            with lock2:
                self.assertTrue(lock_path.exists())


class TestActualDiffAndMergeDetection(unittest.TestCase):
    """6. 팀원 커밋 일일 기록(AI·DM 없음) 및 병합 커밋 첫 번째 부모 대비 파일 집계 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 27, 12, 20, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_no_actual_diff_records_silently_without_dm_or_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            draft_path = tmp / "디스코드_모아보내기.md"
            log_path = tmp / "자동처리_기록.md"
            team_log_dir = tmp / "팀원작업"
            cfg["paths"]["draft_file"] = str(draft_path)
            cfg["paths"]["log_file"] = str(log_path)
            cfg["paths"]["team_log_dir"] = str(team_log_dir)

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={"origin/member-a": "old000"},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
                laptop_alert_seen=[],
            )
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient()
            fake_agy = FakeAgyRunner(result={"level": "green"})
            fake_git = FakeGitOps(
                heads={"origin/member-a": "new111"},
                commits_by_branch={
                    "origin/member-a": [
                        {
                            "sha": "new111aaaa",
                            "timestamp": "2026-11-27T12:15:00+09:00",
                            "subject": "Merge remote-tracking branch 'origin/ohyun-web' into member-a",
                            "parents": ["old000", "ohyunweb999"],
                            "merged_from_ohyun": True,
                            "changed_files": ["backend/api/schemas/companions.py"],
                        }
                    ]
                },
            )

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy,
                    laptop_reader=FakeLaptopLogReader(""),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )

            self.assertEqual(res["processed"], [])
            self.assertEqual(len(res["logged_commits"]), 1)
            self.assertEqual(fake_agy.calls, 0)
            self.assertEqual(fake_discord.dms, [])
            self.assertFalse(draft_path.exists())
            self.assertFalse(log_path.exists())
            day_log = (team_log_dir / "2026-11-27.md").read_text(encoding="utf-8")
            self.assertIn("[병합] Merge remote-tracking branch", day_log)
            self.assertIn("⭐오현 담당: companions.py", day_log)

    def test_merge_commit_from_ohyun_uses_combined_diff_only(self) -> None:
        """남의 작업(origin/ohyun-web) 받아온 병합: 직접 수정 0개면 --cc 빈 목록·'직접 바꾼 파일 없음'·⭐ 없음."""
        git_ops = GitOps(self.config)
        seen_diff_args: list[list[str]] = []

        def fake_run_git(args: list[str], cwd: Path | None = None, check: bool = True):
            if args[:2] == ["log", "--reverse"]:
                stdout = "8e820ab\x1f2026-11-27T12:17:12+09:00\x1f9616b82 e7a5e15\x1fMerge remote-tracking branch 'origin/ohyun-web' into member-a\n"
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            if args[:2] == ["merge-base", "--is-ancestor"]:
                if args[2] == "e7a5e15" and args[3] == "origin/ohyun-web":
                    return subprocess.CompletedProcess(["git", *args], 0, "", "")
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
            if args[0] == "diff-tree":
                seen_diff_args.append(args)
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        git_ops._run_git = fake_run_git  # type: ignore[method-assign]
        commits = git_ops.get_commits_between("origin/member-a", "9616b82")
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]["parents"], ["9616b82", "e7a5e15"])
        self.assertEqual(commits[0]["foreign_merge_ref"], "origin/ohyun-web")
        self.assertTrue(commits[0]["merged_from_ohyun"])
        self.assertEqual(commits[0]["changed_files"], [])
        self.assertEqual(
            seen_diff_args,
            [["diff-tree", "--cc", "--name-only", "--no-commit-id", "-r", "8e820ab"]],
        )

        # 줄 포맷 확인: [병합·ohyun-web 받아옴] · 직접 바꾼 파일 없음 · ⭐ 없음
        ev = CommitEvent(
            sha=commits[0]["sha"],
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp=commits[0]["timestamp"],
            subject=commits[0]["subject"],
            changed_files=commits[0]["changed_files"],
            backend_files=[],
            parents=commits[0]["parents"],
            merged_from_ohyun=commits[0]["merged_from_ohyun"],
            foreign_merge_ref=commits[0]["foreign_merge_ref"],
        )
        _, md_line, files_summary = format_team_commit_line(ev, self.config)
        self.assertIn("| [병합·ohyun-web 받아옴] Merge remote-tracking branch", md_line)
        self.assertEqual(files_summary, "직접 바꾼 파일 없음")
        self.assertNotIn("⭐", md_line)

    def test_foreign_merge_conflict_resolution_on_ohyun_file_marks_star_and_picks_first_ref(self) -> None:
        """남의 작업 병합 중 충돌 해결로 오현 담당 파일 1개를 직접 고치면 ⭐가 붙고, 복수 ref 매칭 시 첫 번째를 쓴다."""
        git_ops = GitOps(self.config)
        seen_diff_args: list[list[str]] = []

        def fake_run_git(args: list[str], cwd: Path | None = None, check: bool = True):
            if args[:2] == ["log", "--reverse"]:
                stdout = (
                    "9f931cd\x1f2026-11-30T11:10:00+09:00\x1faaa1111 bbb2222\x1fMerge origin/ohyun-web into member-a\n"
                    "7c720ef\x1f2026-11-30T11:20:00+09:00\x1f9f931cd ccc3333\x1fMerge origin/ohyun into member-a\n"
                )
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            if args[:2] == ["merge-base", "--is-ancestor"]:
                # bbb2222는 origin/ohyun-web 조상, ccc3333은 origin/ohyun과 origin/ohyun-web 둘 다의 조상
                if args[2] == "bbb2222" and args[3] == "origin/ohyun-web":
                    return subprocess.CompletedProcess(["git", *args], 0, "", "")
                if args[2] == "ccc3333" and args[3] in {"origin/ohyun", "origin/ohyun-web"}:
                    return subprocess.CompletedProcess(["git", *args], 0, "", "")
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
            if args[0] == "diff-tree":
                seen_diff_args.append(args)
                if args[-1] == "9f931cd":
                    return subprocess.CompletedProcess(
                        ["git", *args], 0, "backend/api/services/mock_companions.py\n", ""
                    )
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        git_ops._run_git = fake_run_git  # type: ignore[method-assign]
        commits = git_ops.get_commits_between("origin/member-a", "aaa1111")
        self.assertEqual(len(commits), 2)
        self.assertEqual(
            seen_diff_args,
            [
                ["diff-tree", "--cc", "--name-only", "--no-commit-id", "-r", "9f931cd"],
                ["diff-tree", "--cc", "--name-only", "--no-commit-id", "-r", "7c720ef"],
            ],
        )

        # 1) 충돌 해결 1개가 오현 담당 파일 → ⭐오현 담당 표시
        c1 = commits[0]
        self.assertEqual(c1["foreign_merge_ref"], "origin/ohyun-web")
        self.assertEqual(c1["changed_files"], ["backend/api/services/mock_companions.py"])
        ev1 = CommitEvent(
            sha=c1["sha"],
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp=c1["timestamp"],
            subject=c1["subject"],
            changed_files=c1["changed_files"],
            backend_files=c1["changed_files"],
            parents=c1["parents"],
            merged_from_ohyun=c1["merged_from_ohyun"],
            foreign_merge_ref=c1["foreign_merge_ref"],
        )
        _, md1, summary1 = format_team_commit_line(ev1, self.config)
        self.assertIn("| [병합·ohyun-web 받아옴] Merge origin/ohyun-web into member-a |", md1)
        self.assertEqual(summary1, "backend/api 1 · ⭐오현 담당: mock_companions.py")

        # 2) 여러 ref(origin/ohyun, origin/ohyun-web)에 동시 해당 → 설정 순서 첫 번째(origin/ohyun) 사용
        c2 = commits[1]
        self.assertEqual(c2["foreign_merge_ref"], "origin/ohyun")
        ev2 = CommitEvent(
            sha=c2["sha"],
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp=c2["timestamp"],
            subject=c2["subject"],
            changed_files=c2["changed_files"],
            backend_files=[],
            parents=c2["parents"],
            merged_from_ohyun=c2["merged_from_ohyun"],
            foreign_merge_ref=c2["foreign_merge_ref"],
        )
        _, md2, summary2 = format_team_commit_line(ev2, self.config)
        self.assertIn("| [병합·ohyun 받아옴] Merge origin/ohyun into member-a |", md2)
        self.assertEqual(summary2, "직접 바꾼 파일 없음")

    def test_self_branch_merge_uses_first_parent_full_files(self) -> None:
        """자기 작업 브랜치를 합친 병합(foreign_merge_refs 미해당)은 -m --first-parent 전체 파일과 '[병합]'을 유지한다."""
        git_ops = GitOps(self.config)
        seen_diff_args: list[list[str]] = []

        def fake_run_git(args: list[str], cwd: Path | None = None, check: bool = True):
            if args[:2] == ["log", "--reverse"]:
                stdout = "5a1b2c3\x1f2026-11-30T13:00:00+09:00\x1f111aaa1 222bbb2\x1fMerge branch 'feat/feed-ui' into member-a\n"
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
            if args[:2] == ["merge-base", "--is-ancestor"]:
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
            if args[0] == "diff-tree":
                seen_diff_args.append(args)
                return subprocess.CompletedProcess(
                    ["git", *args],
                    0,
                    "backend/api/routers/community/companions.py\nfrontend/src/App.tsx\n",
                    "",
                )
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        git_ops._run_git = fake_run_git  # type: ignore[method-assign]
        commits = git_ops.get_commits_between("origin/member-a", "111aaa1")
        self.assertEqual(len(commits), 1)
        self.assertIsNone(commits[0]["foreign_merge_ref"])
        self.assertFalse(commits[0]["merged_from_ohyun"])
        self.assertEqual(
            commits[0]["changed_files"],
            ["backend/api/routers/community/companions.py", "frontend/src/App.tsx"],
        )
        self.assertEqual(
            seen_diff_args,
            [["diff-tree", "--no-commit-id", "--name-only", "-m", "--first-parent", "-r", "5a1b2c3"]],
        )

        ev = CommitEvent(
            sha=commits[0]["sha"],
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp=commits[0]["timestamp"],
            subject=commits[0]["subject"],
            changed_files=commits[0]["changed_files"],
            backend_files=["backend/api/routers/community/companions.py"],
            parents=commits[0]["parents"],
            foreign_merge_ref=commits[0]["foreign_merge_ref"],
        )
        _, md_line, files_summary = format_team_commit_line(ev, self.config)
        self.assertIn("| [병합] Merge branch 'feat/feed-ui' into member-a |", md_line)
        self.assertNotIn("받아옴", md_line)
        self.assertEqual(files_summary, "backend/api 1 · frontend 1 · ⭐오현 담당: companions.py")


class TestConflictMarkerDetection(unittest.TestCase):
    """7. 충돌 표시 검사(🔴 + 줄 번호 + 영향 + 고치는 명령 + 안내 초안, agy 미실행) 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 27, 12, 20, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_find_conflict_markers_exact_line_rules(self) -> None:
        sample = "\n".join(
            [
                "def foo():",
                "    # ======= 주석은 아님",
                "    x = '=========='",
                "<<<<<<< HEAD",
                "    return 1",
                "=======",
                "    return 2",
                ">>>>>>> origin/ohyun-web",
                "    <<<<<<< 들여쓰기는 줄 시작이 아님",
            ]
        )
        self.assertEqual(find_conflict_markers_in_text(sample), [4, 6, 8])

    def test_find_conflict_markers_in_diff_exact_file_lines(self) -> None:
        ex5 = json.loads(
            (PROJECT_ROOT / "examples/example_5_conflict_marker_red.json").read_text(encoding="utf-8")
        )
        diff_text = ex5["git_commits"][0]["backend_diff"]
        hits = find_conflict_markers_in_diff(diff_text)
        self.assertEqual(
            hits,
            {"backend/api/services/mock_companions.py": [135, 137, 140, 151, 153, 154]},
        )

    def test_example_5_conflict_marker_red_skips_agy_and_formats_dm(self) -> None:
        """예시 5(팀원 커밋 단독)는 이제 AI·DM·자동처리_기록 없이 팀원작업 파일에만 기록한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            log_path = tmp / "자동처리_기록.md"
            team_log_dir = tmp / "팀원작업"
            cfg["paths"]["log_file"] = str(log_path)
            cfg["paths"]["team_log_dir"] = str(team_log_dir)

            state = BotState(initialized=True)
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient()
            fake_git = FakeGitOps(heads={}, commits_by_branch={})
            fake_agy = FakeAgyRunner(result={"level": "green"})

            res = run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_5_conflict_marker_red.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )

            self.assertEqual(res["processed"], [])
            self.assertEqual(len(res["logged_commits"]), 1)
            self.assertEqual(fake_agy.calls, 0)
            self.assertEqual(fake_git.pushed, [])
            self.assertEqual(fake_discord.dms, [])
            self.assertFalse(log_path.exists())

            day_text = (team_log_dir / "2026-11-27.md").read_text(encoding="utf-8")
            self.assertIn("8e820ab", day_text)
            self.assertIn("[병합] Merge remote-tracking branch", day_text)
            self.assertIn("backend/api 1 · frontend 2 · ⭐오현 담당: mock_companions.py", day_text)


class TestDmTemplateFormat(unittest.TestCase):
    """8. 고정 DM 틀 각 줄과 빈 항목 생략, 일련번호 발급 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 27, 12, 20, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_dm_template_omits_empty_lines_and_switches_green_line(self) -> None:
        dm_green = format_dm(
            level=LEVEL_GREEN,
            now=self.fixed_now,
            case_id="1127-2",
            who="팀원A — #ui공유 메시지",
            what="동행 글 목록에 축제 이름 칸 추가",
            checked_items=[
                "바뀐 백엔드 파일: companions.py, test_companions.py (2개)",
                "시험: 통과 744 / 실패 0",
            ],
            recommendation="자동 반영까지 완료되어 별도 조치가 필요 없습니다.",
            applied_summary="ohyun abc1234 · ohyun-web def5678 · 노트북 갱신 · #ui공유에 답글",
            command_hint="이 줄은 🟢에서 나오면 안 됨",
            auto_branch="auto/20261127-1220-member-a",
        )
        lines = dm_green.splitlines()
        self.assertEqual(lines[0], "🟢 오비서 자동 반영 완료 #1127-2  (11/27 12:20)")
        self.assertIn("👤 누가: 팀원A — #ui공유 메시지", lines)
        self.assertIn("📝 무슨 일: 동행 글 목록에 축제 이름 칸 추가", lines)
        self.assertIn("🔍 확인한 것:", lines)
        self.assertIn(" - 바뀐 백엔드 파일: companions.py, test_companions.py (2개)", lines)
        self.assertIn(" - 시험: 통과 744 / 실패 0", lines)
        self.assertIn("✅ 반영: ohyun abc1234 · ohyun-web def5678 · 노트북 갱신 · #ui공유에 답글", lines)
        self.assertIn("📎 브랜치: auto/20261127-1220-member-a", lines)
        # 빈 항목(이유·문제·초안) 및 🟢에서의 💬 줄은 생략
        self.assertNotIn("⏸ 이유:", dm_green)
        self.assertNotIn("💬 답장으로 명령:", dm_green)
        self.assertNotIn("📨 안내 초안:", dm_green)

    def test_daily_case_sequence_resets_next_day(self) -> None:
        state = BotState()
        d1 = datetime(2026, 11, 27, 12, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))
        d2 = datetime(2026, 11, 28, 9, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))
        self.assertEqual(state.next_case_id(d1), ("1127-1", 1))
        self.assertEqual(state.next_case_id(d1), ("1127-2", 2))
        self.assertEqual(state.next_case_id(d2), ("1128-1", 1))


class TestDmCommands(unittest.TestCase):
    """9. DM 명령 4종 파싱·처리 및 🔴·main 진행 거절 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 27, 12, 30, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_parse_dm_commands_and_sender_filter(self) -> None:
        c1 = parse_dm_command("진행 3")
        self.assertEqual((c1.action, c1.target), ("proceed", "3"))
        c2 = parse_dm_command("  무시 #1127-3  ")
        self.assertEqual((c2.action, c2.target), ("ignore", "1127-3"))
        c3 = parse_dm_command("초안 2")
        self.assertEqual((c3.action, c3.target), ("draft", "2"))
        c4 = parse_dm_command("상태")
        self.assertEqual((c4.action, c4.target), ("status", None))
        c5 = parse_dm_command("안녕하세요")
        self.assertEqual(c5.action, "unknown")
        c6 = parse_dm_command("진행")
        self.assertEqual(c6.action, "unknown")

        self.assertTrue(is_ohyun_dm_message({"author": {"id": OHYUN_ID, "bot": False}}, OHYUN_ID))
        self.assertFalse(is_ohyun_dm_message({"author": {"id": YEJIN_ID, "bot": False}}, OHYUN_ID))
        self.assertFalse(is_ohyun_dm_message({"author": {"id": OHYUN_ID, "bot": True}}, OHYUN_ID))

    def test_parse_pytest_summary(self) -> None:
        out = ".........\n739 passed, 98 skipped in 11.42s\n"
        self.assertEqual(parse_pytest_summary(out), {"passed": 739, "failed": 0, "skipped": 98, "errors": 0})
        out_fail = "737 passed, 2 failed, 1 error in 9.10s\n"
        self.assertEqual(parse_pytest_summary(out_fail), {"passed": 737, "failed": 2, "skipped": 0, "errors": 1})

    def test_dm_commands_status_draft_ignore_proceed_and_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log_path = tmp / "자동처리_기록.md"
            state = BotState(initialized=True)
            state.register_case(
                {
                    "case_id": "1127-1",
                    "date": "2026-11-27",
                    "seq": 1,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원A",
                    "author_slug": "member-a",
                    "summary": "팀원A님이 피드 API를 추가한 커밋",
                    "auto_branch": "auto/20261127-1200-member-a",
                    "git_branch": "origin/member-a",
                    "target_branch": "ohyun",
                    "reply_draft": "팀원A님 피드 API 확인하고 반영했어요!",
                    "channel_id": "100000000000000007",
                    "channel_name": "ui공유",
                    "message_id": "100000000000000012",
                    "changed_files": ["backend/api/schemas/companions.py"],
                    "reasons": [TEAM_DIRECT_COMMIT_REASON],
                    "created_at": "2026-11-27T12:00:00+09:00",
                }
            )
            state.register_case(
                {
                    "case_id": "1127-2",
                    "date": "2026-11-27",
                    "seq": 2,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원B",
                    "author_slug": "member-b",
                    "summary": "마이그레이션 SQL 추가",
                    "auto_branch": "auto/20261127-1210-member-b",
                    "git_branch": "origin/member-b",
                    "target_branch": "ohyun",
                    "reply_draft": "팀원B님 마이그레이션 확인했습니다.",
                    "channel_id": "",
                    "channel_name": "",
                    "message_id": "",
                    "changed_files": ["backend/migrations/0031.sql"],
                    "reasons": ["마이그레이션·SQL 파일 변경 포함"],
                    "created_at": "2026-11-27T12:10:00+09:00",
                }
            )

            fake_discord = FakeDiscordClient()
            fake_git = FakeGitOps(
                heads={},
                commits_by_branch={},
                changed_files=["backend/api/schemas/companions.py"],
                file_contents={"backend/api/schemas/companions.py": "class CleanSchema:\n    pass\n"},
                rebase_ok=True,
                test_ok=True,
                test_counts={"passed": 742, "failed": 0, "skipped": 98, "errors": 0},
            )

            # 1) 상태
            r_status = execute_dm_command(
                command=parse_dm_command("상태"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )
            self.assertTrue(r_status["ok"])
            self.assertEqual(r_status["pending_count"], 2)
            self.assertIn("#1127-1 팀원A", r_status["dm_text"])
            self.assertIn("#1127-2 팀원B", r_status["dm_text"])

            # 2) 초안 1
            r_draft = execute_dm_command(
                command=parse_dm_command("초안 1"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )
            self.assertTrue(r_draft["ok"])
            self.assertIn("팀원A님 피드 API 확인하고 반영했어요!", r_draft["dm_text"])

            # 3) 무시 2
            r_ignore = execute_dm_command(
                command=parse_dm_command("무시 2"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )
            self.assertTrue(r_ignore["ok"])
            self.assertEqual(state.cases["1127-2"]["status"], "ignored")
            self.assertEqual(len(state.list_pending_cases()), 1)
            self.assertIn("무시 처리", log_path.read_text(encoding="utf-8"))

            # 4) 진행 1 (rebase → 시험 재실행 → push ohyun·ohyun-web → 노트북 갱신 → 원 메시지 답글)
            r_proceed = execute_dm_command(
                command=parse_dm_command("진행 1"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )
            self.assertTrue(r_proceed["ok"])
            self.assertEqual(state.cases["1127-1"]["status"], "done")
            self.assertEqual(fake_git.rebased, ["auto/20261127-1200-member-a"])
            self.assertEqual(len(fake_git.tests_ran), 1)
            self.assertEqual(
                fake_git.pushed,
                [
                    ("auto/20261127-1200-member-a", "ohyun"),
                    ("auto/20261127-1200-member-a", "ohyun-web"),
                ],
            )
            self.assertTrue(fake_git.laptop_updated)
            self.assertEqual(len(fake_discord.replies), 1)
            self.assertIn("✅ 반영: ohyun abc1234 · ohyun-web fedcba0 · 노트북 갱신 · #ui공유에 답글", r_proceed["dm_text"])

            # 5) 알 수 없는 명령
            r_unknown = execute_dm_command(
                command=parse_dm_command("오늘 날씨 어때?"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )
            self.assertFalse(r_unknown["ok"])
            self.assertIn(UNKNOWN_COMMAND_TEXT, r_unknown["dm_text"])

    def test_proceed_rejects_red_case_and_main_branch_and_test_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log_path = tmp / "자동처리_기록.md"
            state = BotState(initialized=True)
            state.register_case(
                {
                    "case_id": "1127-3",
                    "date": "2026-11-27",
                    "seq": 3,
                    "status": "red",
                    "level": LEVEL_RED,
                    "author_name": "팀원A",
                    "summary": "충돌 표시 커밋",
                    "auto_branch": "",
                    "git_branch": "origin/member-a",
                    "target_branch": "ohyun",
                    "reasons": [CONFLICT_MARKER_REASON],
                    "created_at": "2026-11-27T12:20:00+09:00",
                }
            )
            state.register_case(
                {
                    "case_id": "1127-4",
                    "date": "2026-11-27",
                    "seq": 4,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원B",
                    "summary": "main 반영 테스트",
                    "auto_branch": "auto/20261127-1225-member-b",
                    "git_branch": "origin/main",
                    "target_branch": "main",
                    "reasons": [],
                    "created_at": "2026-11-27T12:25:00+09:00",
                }
            )
            state.register_case(
                {
                    "case_id": "1127-5",
                    "date": "2026-11-27",
                    "seq": 5,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원C",
                    "summary": "시험 실패 테스트",
                    "auto_branch": "auto/20261127-1226-tk",
                    "git_branch": "origin/member-c",
                    "target_branch": "ohyun",
                    "reasons": [TEAM_DIRECT_COMMIT_REASON],
                    "created_at": "2026-11-27T12:26:00+09:00",
                }
            )

            fake_discord = FakeDiscordClient()
            fake_git_fail = FakeGitOps(
                heads={},
                commits_by_branch={},
                changed_files=["backend/api/main.py"],
                file_contents={"backend/api/main.py": "print('ok')\n"},
                rebase_ok=True,
                test_ok=False,
                test_counts={"passed": 738, "failed": 1, "skipped": 98, "errors": 0},
            )

            # 1) 🔴 건 거절
            r_red = execute_dm_command(
                command=parse_dm_command("진행 3"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git_fail,
                emit=lambda _: None,
            )
            self.assertFalse(r_red["ok"])
            self.assertEqual(r_red["rejected"], "red")
            self.assertIn("🔴 오비서 손대지 않음 #1127-3", r_red["dm_text"])
            self.assertEqual(fake_git_fail.rebased, [])
            self.assertEqual(fake_git_fail.pushed, [])

            # 2) main 브랜치 건 거절
            r_main = execute_dm_command(
                command=parse_dm_command("진행 4"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git_fail,
                emit=lambda _: None,
            )
            self.assertFalse(r_main["ok"])
            self.assertEqual(r_main["rejected"], "main")
            self.assertIn("main", r_main["dm_text"])
            self.assertEqual(fake_git_fail.rebased, [])
            self.assertEqual(fake_git_fail.pushed, [])

            # 3) 재시험 실패 시 반영 중단 + 실패 이유 DM
            r_fail = execute_dm_command(
                command=parse_dm_command("진행 5"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git_fail,
                emit=lambda _: None,
            )
            self.assertFalse(r_fail["ok"])
            self.assertEqual(r_fail["reason"], "tests_failed")
            self.assertEqual(state.cases["1127-5"]["status"], "pending")
            self.assertEqual(fake_git_fail.pushed, [])
            self.assertIn("통과 738 / 실패 1", r_fail["dm_text"])

    def test_run_once_polls_dm_commands_even_without_new_mentions_or_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "sha1" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
            )
            state.register_case(
                {
                    "case_id": "1127-1",
                    "date": "2026-11-27",
                    "seq": 1,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원A",
                    "summary": "테스트 대기 건",
                    "auto_branch": "auto/20261127-1200-member-a",
                    "git_branch": "origin/member-a",
                    "target_branch": "ohyun",
                    "created_at": "2026-11-27T12:00:00+09:00",
                }
            )
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient(
                dm_messages=[
                    # 봇이 보낸 메시지는 무시되어야 함
                    {"id": "501", "author": {"id": "99999", "bot": True}, "content": "진행 1"},
                    # 오현이 보낸 명령만 처리
                    {"id": "502", "author": {"id": OHYUN_ID, "bot": False}, "content": "상태"},
                ]
            )
            fake_git = FakeGitOps(
                heads={b: "sha1" for b in cfg["git"]["watch_branches"]},
                commits_by_branch={},
            )

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=FakeLaptopLogReader(""),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(len(res["commands"]), 1)
            self.assertEqual(res["commands"][0]["action"], "status")
            self.assertEqual(len(fake_discord.dms), 1)
            self.assertIn("#1127-1 팀원A", fake_discord.dms[0][1])

            reloaded = BotState.load(tmp / "state" / "state.json")
            self.assertEqual(reloaded.dm_last_message_id, "502")
            self.assertIn("502", reloaded.processed_dm_message_ids)

    def test_parse_dm_commands_flexible_examples(self) -> None:
        """너그러운 다중 명령 파싱: 띄어쓰기 없음·구분자·MMDD-N·잘못된 입력 전부 검증."""
        valid_cases = [
            ("진행1", [("proceed", "1127-1")]),
            ("진행 1", [("proceed", "1127-1")]),
            ("진행 #1", [("proceed", "1127-1")]),
            ("진행#1", [("proceed", "1127-1")]),
            ("진행 1127-1", [("proceed", "1127-1")]),
            ("진행 #1126-3", [("proceed", "1126-3")]),
            ("진행1,2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행 1 2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행1, 진행2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행 1\n진행 2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행 1 그리고 진행 2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행 1 그리고 2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("진행1그리고진행2", [("proceed", "1127-1"), ("proceed", "1127-2")]),
            ("무시1,2", [("ignore", "1127-1"), ("ignore", "1127-2")]),
            ("무시 #1 1126-4", [("ignore", "1127-1"), ("ignore", "1126-4")]),
            ("초안1", [("draft", "1127-1")]),
            ("초안 1, 2", [("draft", "1127-1"), ("draft", "1127-2")]),
            ("진행 1, 무시 2, 초안 3", [("proceed", "1127-1"), ("ignore", "1127-2"), ("draft", "1127-3")]),
            ("상태", [("status", None)]),
        ]
        for raw, expected in valid_cases:
            parsed = parse_dm_commands(raw, today_mmdd="1127")
            got = [(c.action, c.target) for c in parsed]
            self.assertEqual(got, expected, msg=f"입력 {raw!r} 파싱 실패: got={got}")

        invalid_cases = [
            "",
            "   ",
            "안녕하세요",
            "진행",
            "무시",
            "초안",
            "상태 1",
            "상태1",
            "1, 2",
            "진행 무시 1",
            "진행 1 그리고",
            "그리고 진행 1",
            "진행 그리고 1",
            "진행 1 해줘",
            "진행 1-2",
            "진행1, 이거 뭐야?",
        ]
        for raw in invalid_cases:
            parsed = parse_dm_commands(raw, today_mmdd="1127")
            self.assertEqual(parsed, [], msg=f"잘못된 입력 {raw!r}이 파싱되면 안 됩니다: {parsed}")

    def test_multiple_commands_send_ack_before_execution_and_run_in_order(self) -> None:
        """'진행1, 진행2' 수신 시 접수 답장이 처리보다 먼저 가고, 1→2 순서대로 처리·결과 DM 전송."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "sha1" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
            )
            for seq, (author, slug, branch) in enumerate(
                [
                    ("팀원A", "member-a", "auto/20261127-1200-member-a"),
                    ("팀원B", "member-b", "auto/20261127-1210-member-b"),
                ],
                start=1,
            ):
                state.register_case(
                    {
                        "case_id": f"1127-{seq}",
                        "date": "2026-11-27",
                        "seq": seq,
                        "status": "pending",
                        "level": LEVEL_YELLOW,
                        "author_name": author,
                        "author_slug": slug,
                        "summary": f"{author}님 백엔드 수정 #{seq}",
                        "auto_branch": branch,
                        "git_branch": f"origin/{slug}",
                        "target_branch": "ohyun",
                        "reply_draft": f"{author}님 반영 완료했습니다.",
                        "channel_id": "",
                        "channel_name": "",
                        "message_id": "",
                        "changed_files": [f"backend/api/schemas/item_{seq}.py"],
                        "reasons": [TEAM_DIRECT_COMMIT_REASON],
                        "created_at": f"2026-11-27T12:0{seq}:00+09:00",
                    }
                )
            state.save(tmp / "state" / "state.json")

            timeline: list[str] = []

            class TimelineDiscord(FakeDiscordClient):
                def send_dm(self, user_id: str, content: str):
                    if content.startswith("📥 받았어요:"):
                        timeline.append("dm:ack")
                    elif "#1127-1" in content:
                        timeline.append("dm:result:1127-1")
                    elif "#1127-2" in content:
                        timeline.append("dm:result:1127-2")
                    else:
                        timeline.append("dm:other")
                    return super().send_dm(user_id, content)

            class TimelineGit(FakeGitOps):
                def rebase_auto_branch_onto_ohyun(self, auto_branch: str):
                    timeline.append(f"rebase:{auto_branch}")
                    return super().rebase_auto_branch_onto_ohyun(auto_branch)

                def push_branch(self, worktree_path: Path, local_branch: str, remote_branch: str):
                    timeline.append(f"push:{local_branch}:{remote_branch}")
                    return super().push_branch(worktree_path, local_branch, remote_branch)

            fake_discord = TimelineDiscord(
                dm_messages=[
                    {"id": "510", "author": {"id": OHYUN_ID, "bot": False}, "content": "진행1, 진행2"},
                ]
            )
            fake_git = TimelineGit(
                heads={b: "sha1" for b in cfg["git"]["watch_branches"]},
                commits_by_branch={},
                changed_files=["backend/api/schemas/item_1.py"],
                file_contents={"backend/api/schemas/item_1.py": "x = 1\n"},
            )

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=FakeLaptopLogReader(""),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )

            self.assertEqual(len(res["commands"]), 2)
            self.assertEqual([r["case_id"] for r in res["commands"]], ["1127-1", "1127-2"])
            self.assertTrue(all(r["ok"] for r in res["commands"]))

            # DM 총 3통: 0번 접수 답장, 1번 #1127-1 결과, 2번 #1127-2 결과
            self.assertEqual(len(fake_discord.dms), 3)
            self.assertEqual(
                fake_discord.dms[0][1],
                "📥 받았어요: 진행 #1127-1, 진행 #1127-2 — 차례대로 처리할게요 (건마다 약 5~10분, 끝나면 결과를 보내 드려요)",
            )
            self.assertIn("🟢 오비서 자동 반영 완료 #1127-1", fake_discord.dms[1][1])
            self.assertIn("🟢 오비서 자동 반영 완료 #1127-2", fake_discord.dms[2][1])

            # 타임라인 순서: 접수 DM → 1번 rebase/push/결과 DM → 2번 rebase/push/결과 DM
            self.assertEqual(
                timeline,
                [
                    "dm:ack",
                    "rebase:auto/20261127-1200-member-a",
                    "push:auto/20261127-1200-member-a:ohyun",
                    "dm:result:1127-1",
                    "rebase:auto/20261127-1210-member-b",
                    "push:auto/20261127-1210-member-b:ohyun",
                    "dm:result:1127-2",
                ],
            )

            reloaded = BotState.load(tmp / "state" / "state.json")
            self.assertEqual(reloaded.cases["1127-1"]["status"], "done")
            self.assertEqual(reloaded.cases["1127-2"]["status"], "done")

    def test_exception_during_command_still_sends_failure_dm_and_continues(self) -> None:
        """첫 번째 명령 처리 중 예외가 나도 실패 DM을 반드시 보내고 다음 명령을 계속 처리한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log_path = tmp / "자동처리_기록.md"
            state = BotState(initialized=True)
            state.register_case(
                {
                    "case_id": "1127-1",
                    "date": "2026-11-27",
                    "seq": 1,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원A",
                    "summary": "예외 발생 테스트 건",
                    "auto_branch": "auto/20261127-1200-member-a",
                    "git_branch": "origin/member-a",
                    "target_branch": "ohyun",
                    "changed_files": ["backend/api/main.py"],
                    "created_at": "2026-11-27T12:00:00+09:00",
                }
            )
            state.register_case(
                {
                    "case_id": "1127-2",
                    "date": "2026-11-27",
                    "seq": 2,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원B",
                    "summary": "정상 무시 테스트 건",
                    "auto_branch": "auto/20261127-1210-member-b",
                    "git_branch": "origin/member-b",
                    "target_branch": "ohyun",
                    "changed_files": ["backend/api/health.py"],
                    "created_at": "2026-11-27T12:10:00+09:00",
                }
            )

            class ExplodingGit(FakeGitOps):
                def rebase_auto_branch_onto_ohyun(self, auto_branch: str):
                    raise RuntimeError("네트워크 연결이 끊어졌습니다")

            fake_discord = FakeDiscordClient()
            fake_git = ExplodingGit(heads={}, commits_by_branch={})

            results = handle_dm_message(
                raw_text="진행 1 그리고 무시 2",
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git,
                emit=lambda _: None,
            )

            self.assertEqual(len(results), 2)
            self.assertFalse(results[0]["ok"])
            self.assertIn("네트워크 연결이 끊어졌습니다", results[0]["error"])
            self.assertTrue(results[1]["ok"])
            self.assertEqual(state.cases["1127-1"]["status"], "pending")
            self.assertEqual(state.cases["1127-2"]["status"], "ignored")

            # DM 3통: 접수 답장 + #1127-1 실패 DM + #1127-2 무시 완료 DM
            self.assertEqual(len(fake_discord.dms), 3)
            self.assertIn("📥 받았어요: 진행 #1127-1, 무시 #1127-2", fake_discord.dms[0][1])
            self.assertIn("#1127-1", fake_discord.dms[1][1])
            self.assertIn("네트워크 연결이 끊어졌습니다", fake_discord.dms[1][1])
            self.assertIn("무시 처리 완료 #1127-2", fake_discord.dms[2][1])

    def test_already_processed_case_returns_status_message(self) -> None:
        """이미 처리된 건(done/ignored)에 진행·무시를 보내면 '이미 처리된 건이에요(상태: …)'로 답한다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log_path = tmp / "자동처리_기록.md"
            state = BotState(initialized=True)
            state.register_case(
                {
                    "case_id": "1127-1",
                    "date": "2026-11-27",
                    "seq": 1,
                    "status": "done",
                    "level": LEVEL_GREEN,
                    "author_name": "팀원A",
                    "summary": "이미 반영된 건",
                    "auto_branch": "auto/20261127-1100-member-a",
                    "changed_files": ["backend/api/main.py"],
                    "created_at": "2026-11-27T11:00:00+09:00",
                }
            )
            state.register_case(
                {
                    "case_id": "1127-2",
                    "date": "2026-11-27",
                    "seq": 2,
                    "status": "ignored",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원B",
                    "summary": "이미 무시된 건",
                    "auto_branch": "auto/20261127-1110-member-b",
                    "changed_files": ["backend/api/health.py"],
                    "created_at": "2026-11-27T11:10:00+09:00",
                }
            )

            fake_discord = FakeDiscordClient()
            spy_git = SpyFailObject("git")

            for raw_cmd, expected_status in [
                ("진행 1", "done"),
                ("무시 1", "done"),
                ("진행 2", "ignored"),
                ("무시 2", "ignored"),
            ]:
                res = execute_dm_command(
                    command=parse_dm_command(raw_cmd, today_mmdd="1127"),
                    state=state,
                    config=self.config,
                    now=self.fixed_now,
                    dry_run=False,
                    log_file=log_path,
                    get_discord=lambda: fake_discord,
                    get_git=lambda: spy_git,
                    emit=lambda _: None,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "already_processed")
                self.assertIn("이미 처리된 건이에요(상태:", res["dm_text"])
                self.assertIn(expected_status, res["dm_text"])

            self.assertEqual(spy_git.calls, [])
            self.assertEqual(len(fake_discord.dms), 4)

    def test_proceed_on_yellow_case_with_no_changed_files_does_not_push(self) -> None:
        """코드 변경 없는(changed_files=[]) 🟡 건에 진행이 오면 push하지 않고 안내 후 대기 유지."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log_path = tmp / "자동처리_기록.md"
            state = BotState(initialized=True)
            # 케이스 A: 레코드의 changed_files가 빈 리스트인 건 (git 호출 없이 즉시 차단)
            state.register_case(
                {
                    "case_id": "1127-1",
                    "date": "2026-11-27",
                    "seq": 1,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원A",
                    "summary": "API 설계 방향 결정 요청",
                    "auto_branch": "auto/20261127-1200-member-a",
                    "git_branch": "",
                    "target_branch": "ohyun",
                    "reply_draft": "팀원A님 확인 후 방향 정리해서 알려드릴게요.",
                    "changed_files": [],
                    "created_at": "2026-11-27T12:00:00+09:00",
                }
            )
            # 케이스 B: 레코드에는 파일이 있었으나 rebase 후 실제 diff가 빈 건
            state.register_case(
                {
                    "case_id": "1127-2",
                    "date": "2026-11-27",
                    "seq": 2,
                    "status": "pending",
                    "level": LEVEL_YELLOW,
                    "author_name": "팀원B",
                    "summary": "rebase 후 변경 0건",
                    "auto_branch": "auto/20261127-1210-member-b",
                    "git_branch": "origin/member-b",
                    "target_branch": "ohyun",
                    "changed_files": ["backend/api/main.py"],
                    "created_at": "2026-11-27T12:10:00+09:00",
                }
            )

            fake_discord = FakeDiscordClient()
            spy_git = SpyFailObject("git")
            res_a = execute_dm_command(
                command=parse_dm_command("진행1", today_mmdd="1127"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: spy_git,
                emit=lambda _: None,
            )
            self.assertFalse(res_a["ok"])
            self.assertEqual(res_a["reason"], "no_changed_files")
            self.assertEqual(state.cases["1127-1"]["status"], "pending")
            self.assertEqual(spy_git.calls, [])
            self.assertIn(
                "이 건은 코드 변경이 없어서 반영할 게 없어요. 초안 1으로 답장 초안을 보거나, 오현이 직접 처리해 주세요",
                res_a["dm_text"],
            )

            fake_git_empty = FakeGitOps(heads={}, commits_by_branch={}, changed_files=[])
            res_b = execute_dm_command(
                command=parse_dm_command("진행2", today_mmdd="1127"),
                state=state,
                config=self.config,
                now=self.fixed_now,
                dry_run=False,
                log_file=log_path,
                get_discord=lambda: fake_discord,
                get_git=lambda: fake_git_empty,
                emit=lambda _: None,
            )
            self.assertFalse(res_b["ok"])
            self.assertEqual(res_b["reason"], "no_changed_files")
            self.assertEqual(state.cases["1127-2"]["status"], "pending")
            self.assertEqual(fake_git_empty.pushed, [])
            self.assertIn(
                "이 건은 코드 변경이 없어서 반영할 게 없어요. 초안 2으로 답장 초안을 보거나, 오현이 직접 처리해 주세요",
                res_b["dm_text"],
            )

    def test_unknown_command_always_sends_guidance_dm(self) -> None:
        """못 알아들은 명령이 오면 조용히 넘기지 않고 정확한 안내 DM을 반드시 보낸다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "sha1" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
            )
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient(
                dm_messages=[
                    {"id": "520", "author": {"id": OHYUN_ID, "bot": False}, "content": "이거 진행해줘"},
                    {"id": "521", "author": {"id": OHYUN_ID, "bot": False}, "content": "상태 1"},
                ]
            )
            fake_git = FakeGitOps(
                heads={b: "sha1" for b in cfg["git"]["watch_branches"]},
                commits_by_branch={},
            )

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=FakeLaptopLogReader(""),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )

            self.assertEqual(len(res["commands"]), 2)
            self.assertEqual(len(fake_discord.dms), 2)
            self.assertEqual(
                fake_discord.dms[0][1],
                '🤔 명령을 못 알아들었어요: "이거 진행해줘" — 쓸 수 있는 명령: 진행 1 / 무시 1 / 초안 1 / 상태 (여러 개는 "진행 1, 진행 2")',
            )
            self.assertEqual(
                fake_discord.dms[1][1],
                '🤔 명령을 못 알아들었어요: "상태 1" — 쓸 수 있는 명령: 진행 1 / 무시 1 / 초안 1 / 상태 (여러 개는 "진행 1, 진행 2")',
            )
            self.assertEqual(format_unknown_command_dm("테스트"), '🤔 명령을 못 알아들었어요: "테스트" — ' + UNKNOWN_COMMAND_TEXT)
            self.assertIn("📥 받았어요:", format_ack_dm(parse_dm_commands("진행1, 진행2", today_mmdd="1127"), "1127"))


class TestTeamCommitLogOnly(unittest.TestCase):
    """10. 팀원 커밋 AI 없이 기록만(형식·파일 묶음·⭐ 판정·병합 커밋·중복 방지·## 하루 정리 앞 삽입)."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 30, 10, 30, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_commit_line_format_buckets_star_merge_truncation_and_kst(self) -> None:
        # 1) 모든 7개 묶음 분류 및 순서 확인 (마이그레이션은 backend/api·문서에서 제외)
        mixed_files = [
            "backend/api/routers/festivals/catalog.py",
            "backend/api/routers/festivals/recommend.py",
            "backend/api/migrations/0040_add_idx.py",
            "Docs/Step 2/db/0041_schema.sql",
            "backend/migrations/0042.sql",
            "backend/tests/api/test_catalog.py",
            "backend/agents/planner.py",
            "frontend/src/App.tsx",
            "Docs/Step 1/기획서.md",
            "README.md",
            "backend/requirements.txt",
        ]
        counts = classify_changed_files(mixed_files)
        self.assertEqual(
            list(counts.items()),
            [
                ("backend/api", 2),
                ("마이그레이션", 3),
                ("tests", 1),
                ("agents", 1),
                ("frontend", 1),
                ("문서", 2),
                ("기타", 1),
            ],
        )

        # 2) ⭐ 오현 담당 판정: 경로 접두어 + 키워드 + festival 예외(recommend·facilit·data_source) + 3개 초과 외 N
        owned_candidates = [
            "backend/api/routers/festivals/catalog.py",  # owned (path)
            "backend/api/routers/community/companions.py",  # owned (prefix)
            "backend/api/providers/tmap.py",  # owned (path)
            "backend/api/services/festival_service.py",  # owned (keyword festival)
            "backend/api/services/festival_recommend.py",  # excluded (recommend)
            "backend/api/schemas/festival_facilities.py",  # excluded (facilit)
            "backend/api/repositories/festival_data_source.py",  # excluded (data_source)
            "backend/api/repositories/auth_tokens.py",  # owned (keyword auth)
            "backend/tests/api/test_festival.py",  # not owned (tests/)
            "frontend/src/festival.tsx",  # not owned (frontend/)
        ]
        owned = find_ohyun_owned_files(
            owned_candidates,
            owned_paths=self.config["policy"]["ohyun_owned_paths"],
            owned_keywords=self.config["policy"]["ohyun_owned_keywords"],
        )
        self.assertEqual(
            owned,
            [
                "backend/api/routers/festivals/catalog.py",
                "backend/api/routers/community/companions.py",
                "backend/api/providers/tmap.py",
                "backend/api/services/festival_service.py",
                "backend/api/repositories/auth_tokens.py",
            ],
        )

        # 3) 병합 커밋 + 80자 초과 말줄임 + UTC -> KST 날짜·시각 변환 + ⭐ 외 N
        long_subject = "Merge remote-tracking branch 'origin/main' into member-a with a very very very long commit message exceeding eighty characters"
        commit = CommitEvent(
            sha="50b7f50abcdef1234567890",
            branch="origin/member-a",
            author_id=YEJIN_ID,
            author_name="팀원A",
            author_slug="member-a",
            timestamp="2026-11-29T16:28:00Z",  # KST 2026-11-30 01:28
            subject=long_subject,
            changed_files=owned_candidates,
            backend_files=[f for f in owned_candidates if f.startswith("backend/")],
            parents=["p1", "p2"],
        )
        date_str, md_line, _ = format_team_commit_line(commit, self.config)
        self.assertEqual(date_str, "2026-11-30")
        self.assertTrue(md_line.startswith("- 01:28 | 팀원A | member-a | 50b7f50 | [병합] "))
        parts = [p.strip() for p in md_line.lstrip("- ").split("|")]
        self.assertLessEqual(len(parts[4]), 80)
        self.assertTrue(parts[4].endswith("…"))
        self.assertIn("⭐오현 담당: catalog.py, companions.py, tmap.py 외 2", parts[5])

    def test_append_dedup_and_insert_before_daily_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "2026-11-30.md"
            line1 = "- 09:28 | 팀원D | member-d | 50b7f50 | Cover source and time errors | agents 3 · tests 2 · 문서 1"
            line2 = "- 10:15 | 팀원A | member-a | 8a4c2d1 | 동행 상세 보완 | backend/api 2 · frontend 2 · ⭐오현 담당: companions.py"

            # 첫 줄 기록 시 파일 헤더와 ## 기록 자동 생성
            self.assertTrue(append_team_commit_line(log_path, "2026-11-30", "50b7f50aaa", line1))
            text1 = log_path.read_text(encoding="utf-8")
            self.assertIn("# 팀원 작업 기록 2026-11-30", text1)
            self.assertIn("시각 | 누구 | 브랜치 | 커밋 | 메시지 | 바뀐 파일", text1)
            self.assertIn("## 기록", text1)

            # 같은 sha 중복 쓰기 방지
            self.assertFalse(append_team_commit_line(log_path, "2026-11-30", "50b7f50bbb", line1))
            self.assertEqual(text1.count("50b7f50"), 1)

            # 이미 '## 하루 정리'가 있을 때 새 커밋은 '## 하루 정리' 바로 앞에 삽입
            upsert_daily_summary_section(log_path, "2026-11-30", "## 하루 정리 (18:00 · agy test)\n### 팀원D\n- ③ 한 줄: 요약")
            self.assertTrue(append_team_commit_line(log_path, "2026-11-30", "8a4c2d1999", line2))
            text_after = log_path.read_text(encoding="utf-8")
            self.assertLess(text_after.index(line1), text_after.index(line2))
            self.assertLess(text_after.index(line2), text_after.index("## 하루 정리"))
            self.assertEqual(read_commit_lines(log_path), [line1, line2])

    def test_commits_only_zero_agy_zero_dm_zero_auto_log_and_includes_non_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            draft_path = tmp / "디스코드_모아보내기.md"
            auto_log_path = tmp / "자동처리_기록.md"
            team_log_dir = tmp / "팀원작업"
            cfg["paths"]["draft_file"] = str(draft_path)
            cfg["paths"]["log_file"] = str(auto_log_path)
            cfg["paths"]["team_log_dir"] = str(team_log_dir)

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "base000" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
                laptop_alert_seen=[],
            )
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient()
            fake_agy = FakeAgyRunner(result={"level": "green"})
            fake_git = FakeGitOps(
                heads={
                    "origin/member-d": "50b7f50999",
                    "origin/member-a": "fe00112233",
                    "origin/member-b": "base000",
                    "origin/member-c": "base000",
                },
                commits_by_branch={
                    "origin/member-d": [
                        {
                            "sha": "50b7f50999",
                            "timestamp": "2026-11-30T09:28:00+09:00",
                            "subject": "Cover source and time errors",
                            "changed_files": [
                                "backend/agents/a.py",
                                "backend/agents/b.py",
                                "backend/agents/c.py",
                                "backend/tests/t1.py",
                                "backend/tests/t2.py",
                                "Docs/agent.md",
                            ],
                        }
                    ],
                    "origin/member-a": [
                        {
                            "sha": "fe00112233",
                            "timestamp": "2026-11-30T10:05:00+09:00",
                            "subject": "프론트 버튼 간격만 수정",
                            "changed_files": ["frontend/src/components/Button.tsx"],
                        }
                    ],
                },
            )
            emitted: list[str] = []

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy,
                    laptop_reader=FakeLaptopLogReader(""),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=emitted.append,
                ),
            )

            self.assertEqual(res["processed"], [])
            self.assertEqual(len(res["logged_commits"]), 2)
            self.assertEqual(fake_agy.calls, 0)
            self.assertEqual(fake_discord.dms, [])
            self.assertFalse(draft_path.exists())
            self.assertFalse(auto_log_path.exists())

            day_text = (team_log_dir / "2026-11-30.md").read_text(encoding="utf-8")
            self.assertIn("- 09:28 | 팀원D | member-d | 50b7f50 | Cover source and time errors | tests 2 · agents 3 · 문서 1", day_text)
            self.assertIn("- 10:05 | 팀원A | member-a | fe00112 | 프론트 버튼 간격만 수정 | frontend 1", day_text)
            self.assertTrue(any("[오비서] 팀원 커밋 기록: 팀원D member-d 50b7f50" in line for line in emitted))
            self.assertTrue(any("[오비서] 팀원 커밋 기록: 팀원A member-a fe00112" in line for line in emitted))

            reloaded = BotState.load(tmp / "state" / "state.json")
            self.assertEqual(reloaded.git_last_commits["origin/member-d"], "50b7f50999")
            self.assertEqual(reloaded.git_last_commits["origin/member-a"], "fe00112233")
            self.assertIn("50b7f50999", reloaded.processed_commit_shas)
            self.assertIn("fe00112233", reloaded.processed_commit_shas)

    def test_run_git_includes_core_quotepath_off(self) -> None:
        git_ops = GitOps(self.config)
        custom_cwd = Path("/tmp/custom-worktree")
        dummy = subprocess.CompletedProcess(["git"], 0, "", "")

        with mock.patch("ohyun_bot_lib.git_ops.subprocess.run", return_value=dummy) as mocked_run:
            git_ops._run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", "abc1234"])
            git_ops._run_git(["status", "--porcelain"], cwd=custom_cwd, check=False)

        self.assertEqual(mocked_run.call_count, 2)
        first_cmd = mocked_run.call_args_list[0].args[0]
        second_cmd = mocked_run.call_args_list[1].args[0]
        self.assertEqual(
            first_cmd,
            [
                "git",
                "-c",
                "core.quotepath=off",
                "-C",
                str(git_ops.repo_path),
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "abc1234",
            ],
        )
        self.assertEqual(
            second_cmd,
            [
                "git",
                "-c",
                "core.quotepath=off",
                "-C",
                str(custom_cwd),
                "status",
                "--porcelain",
            ],
        )

    def test_korean_paths_classified_as_docs_and_migration(self) -> None:
        doc_path = "Docs/Step 3/한글이름.md"
        sql_path = "Docs/Step 2/db/011_한글.sql"

        self.assertEqual(classify_file_bucket(doc_path), "문서")
        self.assertEqual(classify_file_bucket(sql_path), "마이그레이션")
        self.assertEqual(
            classify_changed_files([doc_path, sql_path]),
            {"마이그레이션": 1, "문서": 1},
        )

        # 실제 로컬 임시 git 저장소(core.quotepath=true 기본값)에서도 한글 경로가 깨지지 않고 분류되는지 검증
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(repo), "config", "core.quotepath", "true"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "tester@example.com"], check=True)

            (repo / doc_path).parent.mkdir(parents=True, exist_ok=True)
            (repo / doc_path).write_text("# 한글 문서\n", encoding="utf-8")
            (repo / sql_path).parent.mkdir(parents=True, exist_ok=True)
            (repo / sql_path).write_text("SELECT 1;\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "한글 경로 추가"], check=True, capture_output=True)
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            cfg = copy.deepcopy(self.config)
            cfg["git"]["repo_path"] = str(repo)
            cfg["git"]["worktree_path"] = str(Path(tmpdir) / "wt")
            git_ops = GitOps(cfg)
            changed_files, _ = git_ops._get_commit_files_and_foreign_ref(sha, parents=[])

            self.assertEqual(changed_files, sorted([doc_path, sql_path]))
            self.assertEqual(
                classify_changed_files(changed_files),
                {"마이그레이션": 1, "문서": 1},
            )


class TestDailySummary(unittest.TestCase):
    """11. 하루 한 번 AI 정리(--daily-summary) 시험."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        self.fixed_now = datetime(2026, 11, 30, 18, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def _make_cfg(self, tmp: Path) -> dict:
        cfg = copy.deepcopy(self.config)
        cfg["paths"]["state_dir"] = str(tmp / "state")
        cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
        cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
        cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")
        return cfg

    def test_empty_or_missing_file_writes_no_commits_without_agy_or_dm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            fake_discord = FakeDiscordClient()
            fake_agy = FakeAgyRunner(result={})

            res = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30"),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    agy_runner=fake_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res["status"], "empty")
            self.assertFalse(res["dm_sent"])
            self.assertEqual(fake_agy.summary_calls, 0)
            self.assertEqual(fake_discord.dms, [])
            content = (tmp / "팀원작업" / "2026-11-30.md").read_text(encoding="utf-8")
            self.assertIn("## 하루 정리\n- 오늘 팀원 커밋 없음", content)

    def test_normal_json_with_related_sends_dm_and_increments_agy_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            day_file = tmp / "팀원작업" / "2026-11-30.md"
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "8a4c2d1",
                "- 10:15 | 팀원A | member-a | 8a4c2d1 | 동행 응답 스키마 보완 | backend/api 2 · ⭐오현 담당: companions.py",
            )
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "50b7f50",
                "- 09:28 | 팀원D | member-d | 50b7f50 | 에이전트 에러 처리 | agents 3 · tests 2",
            )

            agy_json = {
                "members": [
                    {
                        "name": "팀원A",
                        "related": ["companions.py 응답에 새 선택 필드 추가"],
                        "fyi": [],
                        "one_line": "동행 모집글 상세 화면과 응답 스키마를 보완함",
                    },
                    {
                        "name": "팀원D",
                        "related": [],
                        "fyi": ["에이전트 소스·시간 파싱 예외 처리 보강"],
                        "one_line": "에이전트 오류 처리와 단위 테스트를 보강함",
                    },
                ],
                "has_related": True,
            }
            fake_discord = FakeDiscordClient()
            fake_agy = FakeAgyRunner(result=agy_json)
            fake_git = FakeGitOps(
                heads={},
                commits_by_branch={},
                daily_summary_details="### 8a4c2d1\n```text\n8a4c2d1 팀원A 동행 응답 스키마 보완\n```",
            )

            res = run_once(
                cfg,
                RunOptions(daily_summary="__TODAY__"),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res["status"], "ok")
            self.assertTrue(res["dm_sent"])
            self.assertEqual(fake_agy.summary_calls, 1)
            self.assertEqual(fake_git.collected_detail_shas, [["8a4c2d1", "50b7f50"]])
            expected_summary_dir = tmp / "state" / "daily_summary" / "2026-11-30"
            self.assertIsNotNone(fake_agy.last_summary_kwargs)
            self.assertEqual(fake_agy.last_summary_kwargs["summary_dir"], expected_summary_dir)
            self.assertEqual(fake_agy.last_summary_kwargs["result_json_path"], expected_summary_dir / "result.json")
            self.assertEqual(fake_agy.last_summary_kwargs["stdout_path"], expected_summary_dir / "agy.out.log")
            self.assertEqual(fake_agy.last_summary_kwargs["stderr_path"], expected_summary_dir / "agy.err.log")
            self.assertIn("8a4c2d1 팀원A 동행 응답 스키마 보완", fake_agy.last_summary_kwargs["commit_details"])
            self.assertEqual(len(fake_discord.dms), 1)

            dm = fake_discord.dms[0][1]
            self.assertIn("📋 오비서 팀원 작업 정리 11/30 (18:00) — 오현 관련 1건", dm)
            self.assertIn("👤 팀원A: ① companions.py 응답에 새 선택 필드 추가", dm)
            self.assertNotIn("👤 팀원D:", dm)
            self.assertIn("📄 전체:", dm)

            text = day_file.read_text(encoding="utf-8")
            self.assertIn("## 하루 정리 (18:00 · agy gemini-4-neon-high)", text)
            self.assertIn("### 팀원A", text)
            self.assertIn("- ① 오현 관련: companions.py 응답에 새 선택 필드 추가", text)
            self.assertIn("### 팀원D", text)
            self.assertIn("- ① 오현 관련: 없음", text)

            reloaded = BotState.load(tmp / "state" / "state.json")
            self.assertEqual(reloaded.get_daily_agy_count("2026-11-30"), 1)

            # 지시문에 커밋 내용과 금지 문구가 들어가고, 원본 저장소 경로·git 명령 지시가 없는지 확인
            prompt = render_daily_summary_prompt(
                cfg,
                target_date="2026-11-30",
                commit_lines=read_commit_lines(day_file),
                commit_details=fake_git.daily_summary_details,
                result_json_path=expected_summary_dir / "result.json",
            )
            self.assertIn("아래 붙인 커밋 내용만 근거로 판단, 파일 수정 금지", prompt)
            self.assertIn("8a4c2d1 팀원A 동행 응답 스키마 보완", prompt)
            self.assertNotIn("Final3team", prompt)
            self.assertNotIn("git -C", prompt)
            self.assertNotIn("git show", prompt)

    def test_normal_json_without_related_sends_zero_dm_and_supports_no_agy_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            day_file = tmp / "팀원작업" / "2026-11-30.md"
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "50b7f50",
                "- 09:28 | 팀원D | member-d | 50b7f50 | 에이전트 정리 | agents 2 · tests 1",
            )
            result_file = tmp / "summary_ok.json"
            result_file.write_text(
                json.dumps(
                    {
                        "members": [
                            {
                                "name": "팀원D",
                                "related": [],
                                "fyi": ["에이전트 내부 리팩토링"],
                                "one_line": "에이전트 코드 정리",
                            }
                        ],
                        "has_related": False,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_discord = FakeDiscordClient()
            spy_agy = SpyFailObject("agy")
            spy_git = SpyFailObject("git")

            res = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30", no_agy=str(result_file)),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=spy_git,
                    agy_runner=spy_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res["status"], "ok")
            self.assertFalse(res["dm_sent"])
            self.assertEqual(fake_discord.dms, [])
            self.assertEqual(spy_agy.calls, [])
            self.assertEqual(spy_git.calls, [])
            self.assertIn("- ① 오현 관련: 없음", day_file.read_text(encoding="utf-8"))

    def test_fallback_on_agy_failure_and_section_replacement_and_daily_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            day_file = tmp / "팀원작업" / "2026-11-30.md"
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "8a4c2d1",
                "- 10:15 | 팀원A | member-a | 8a4c2d1 | 동행 수정 | backend/api 1 · ⭐오현 담당: companions.py",
            )
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "9b5d3e2",
                "- 11:00 | 팀원A | member-a | 9b5d3e2 | 버튼 스타일 | frontend 1",
            )

            # 1) agy 실패 → 코드 대체 정리 + ⭐ 줄 있으므로 DM 전송(첫 줄에 AI 정리 실패)
            fake_discord = FakeDiscordClient()
            fake_agy_fail = FakeAgyRunner(result=None, error="agy 실행 시간 초과(40분 제한 초과로 중단)")
            fake_git = FakeGitOps(heads={}, commits_by_branch={})
            res_fail = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30"),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=fake_agy_fail,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res_fail["status"], "fallback")
            self.assertTrue(res_fail["dm_sent"])
            self.assertEqual(len(fake_discord.dms), 1)
            self.assertIn("AI 정리 실패", fake_discord.dms[0][1])
            self.assertIn("⭐오현 담당: companions.py", fake_discord.dms[0][1])

            text_fail = day_file.read_text(encoding="utf-8")
            self.assertIn("## 하루 정리 (18:00 · AI 정리 실패: agy 실행 시간 초과", text_fail)
            self.assertIn("- ② 알아만 두기: 기타 커밋 1건", text_fail)

            # 2) 같은 날짜에 정상 결과로 다시 실행하면 기존 '## 하루 정리' 섹션을 통째로 교체
            fake_discord2 = FakeDiscordClient()
            fake_agy_ok = FakeAgyRunner(
                result={
                    "members": [
                        {
                            "name": "팀원A",
                            "related": ["companions.py 응답 보완"],
                            "fyi": ["버튼 스타일 조정"],
                            "one_line": "동행 백엔드·화면 수정",
                        }
                    ],
                    "has_related": True,
                }
            )
            res_replace = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30"),
                deps=RuntimeDeps(
                    discord_client=fake_discord2,
                    git_ops=FakeGitOps(heads={}, commits_by_branch={}),
                    agy_runner=fake_agy_ok,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res_replace["status"], "ok")
            text_replaced = day_file.read_text(encoding="utf-8")
            self.assertEqual(text_replaced.count("## 하루 정리"), 1)
            self.assertNotIn("AI 정리 실패", text_replaced)
            self.assertIn("## 하루 정리 (18:00 · agy gemini-4-neon-high)", text_replaced)

            # 3) 일일 agy 한도 초과 → agy 호출 0회, 대체 정리로 전환
            state_path = tmp / "state" / "state.json"
            state = BotState.load(state_path)
            state.daily_agy_runs["2026-11-30"] = int(cfg["agy"]["max_daily_runs"])
            state.save(state_path)

            spy_agy = SpyFailObject("agy")
            spy_git_limit = SpyFailObject("git")
            fake_discord3 = FakeDiscordClient()
            res_limit = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30"),
                deps=RuntimeDeps(
                    discord_client=fake_discord3,
                    git_ops=spy_git_limit,
                    agy_runner=spy_agy,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res_limit["status"], "fallback")
            self.assertEqual(spy_agy.calls, [])
            self.assertEqual(spy_git_limit.calls, [])
            self.assertIn("한도", day_file.read_text(encoding="utf-8"))

            # 4) 잘못된 JSON 구조 → 코드 대체 정리로 전환
            state.daily_agy_runs["2026-11-30"] = 0
            state.save(state_path)
            fake_agy_bad_json = FakeAgyRunner(result={"members": "not-a-list"})
            fake_discord4 = FakeDiscordClient()
            res_bad = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30"),
                deps=RuntimeDeps(
                    discord_client=fake_discord4,
                    git_ops=FakeGitOps(heads={}, commits_by_branch={}),
                    agy_runner=fake_agy_bad_json,
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res_bad["status"], "fallback")
            self.assertIn("JSON 이상", day_file.read_text(encoding="utf-8"))

    def test_daily_summary_lock_wait_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            cfg["daily_summary"]["lock_wait_interval_seconds"] = 30
            cfg["daily_summary"]["lock_wait_max_seconds"] = 60

            lock_path = tmp / "state" / "ohyun_bot.lock"
            holder = ProcessLock(lock_path)
            holder.acquire()
            now_t = [0.0]
            sleeps: list[float] = []

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                now_t[0] += sec

            try:
                res_locked = run_once(
                    cfg,
                    RunOptions(daily_summary="2026-11-30"),
                    deps=RuntimeDeps(
                        now_fn=lambda: self.fixed_now,
                        emit_fn=lambda _: None,
                        sleep_fn=fake_sleep,
                        monotonic_fn=lambda: now_t[0],
                    ),
                )
            finally:
                holder.release()

            self.assertEqual(res_locked["status"], "locked")
            self.assertEqual(sleeps, [30.0, 30.0])

            # --dry-run은 파일 쓰기·agy·DM 없이 종료
            day_file = tmp / "팀원작업" / "2026-11-30.md"
            append_team_commit_line(
                day_file,
                "2026-11-30",
                "50b7f50",
                "- 09:28 | 팀원D | member-d | 50b7f50 | 작업 | agents 1",
            )
            before_text = day_file.read_text(encoding="utf-8")
            res_dry = run_once(
                cfg,
                RunOptions(daily_summary="2026-11-30", dry_run=True),
                deps=RuntimeDeps(
                    discord_client=SpyFailObject("discord"),
                    git_ops=SpyFailObject("git"),
                    agy_runner=SpyFailObject("agy"),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(res_dry["status"], "dry_run")
            self.assertEqual(day_file.read_text(encoding="utf-8"), before_text)
            self.assertFalse((tmp / "state" / "daily_summary").exists())

    def test_collect_daily_summary_commit_details_filtering_truncation_and_missing(self) -> None:
        """GitOps가 커밋별 stat·대상 파일 diff(--cc 포함)·자르기(4000/24000)·누락 커밋을 올바르게 수집한다."""
        git_ops = GitOps(self.config)
        seen_diff_cmds: list[list[str]] = []

        big_diff_1 = "A" * 4500  # 커밋당 4000자 초과 → 4000자 + …(생략, 500자)
        diff_foreign_merge = "diff --cc backend/api/services/mock_companions.py\n++resolved line"

        # 6개 커밋이 4000자씩 채워 총 24000자에 도달하도록 구성하고, 7번째 커밋에서 전체 상한 자르기 검증
        filler_shas = [f"fill{i:03d}" for i in range(1, 7)]  # 6 * 3500 = 21000? Let's make exact 24000 test!

        def fake_run_git(args: list[str], cwd: Path | None = None, check: bool = True):
            # 1) stat 조회
            if args[:3] == ["show", "--stat", "--format=%h %an %s"]:
                sha = args[3]
                if sha == "missing9":
                    return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad object missing9")
                return subprocess.CompletedProcess(
                    ["git", *args],
                    0,
                    f"{sha} 팀원A 테스트 커밋 {sha}\n backend/api/main.py | 2 +-\n",
                    "",
                )
            # 2) 부모 조회
            if args[:3] == ["show", "-s", "--format=%P"]:
                sha = args[3]
                if sha == "fmerge1":
                    return subprocess.CompletedProcess(["git", *args], 0, "p1 p2_ohyunweb\n", "")
                return subprocess.CompletedProcess(["git", *args], 0, "p1\n", "")
            # 3) 조상 확인
            if args[:2] == ["merge-base", "--is-ancestor"]:
                if args[2] == "p2_ohyunweb" and args[3] == "origin/ohyun-web":
                    return subprocess.CompletedProcess(["git", *args], 0, "", "")
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
            # 4) diff-tree 파일 목록
            if args[0] == "diff-tree":
                sha = args[-1]
                if sha == "norm111":
                    return subprocess.CompletedProcess(
                        ["git", *args],
                        0,
                        "backend/api/routers/festivals/catalog.py\nDocs/Step 2/db/0045.sql\nfrontend/src/App.tsx\n",
                        "",
                    )
                if sha == "fmerge1":
                    return subprocess.CompletedProcess(
                        ["git", *args], 0, "backend/api/services/mock_companions.py\n", ""
                    )
                if sha in filler_shas or sha == "tail999":
                    return subprocess.CompletedProcess(["git", *args], 0, "backend/api/main.py\n", "")
            # 5) diff 본문 조회
            if args[0] == "show" and "--" in args:
                seen_diff_cmds.append(args)
                sha_idx = args.index("--") - 1
                sha = args[sha_idx]
                if sha == "norm111":
                    return subprocess.CompletedProcess(["git", *args], 0, big_diff_1, "")
                if sha == "fmerge1":
                    return subprocess.CompletedProcess(["git", *args], 0, diff_foreign_merge, "")
                if sha in filler_shas:
                    return subprocess.CompletedProcess(["git", *args], 0, "B" * 3500, "")
                if sha == "tail999":
                    return subprocess.CompletedProcess(["git", *args], 0, "C" * 1200, "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        git_ops._run_git = fake_run_git  # type: ignore[method-assign]
        policy = self.config["policy"]
        shas = ["norm111", "missing9", "fmerge1", *filler_shas, "tail999"]
        details = git_ops.collect_daily_summary_commit_details(
            shas,
            owned_paths=policy["ohyun_owned_paths"],
            owned_keywords=policy["ohyun_owned_keywords"],
        )

        # norm111: frontend 제외, backend/api + 마이그레이션만 diff 요청 + 4000자 자르기
        self.assertEqual(
            seen_diff_cmds[0],
            [
                "show",
                "--format=",
                "norm111",
                "--",
                "Docs/Step 2/db/0045.sql",
                "backend/api/routers/festivals/catalog.py",
            ],
        )
        self.assertIn("norm111 팀원A 테스트 커밋 norm111", details)
        self.assertIn("…(생략, 500자)", details)

        # missing9: 찾을 수 없으면 (내용 확인 불가)로 두고 계속 진행
        self.assertIn("### missing9\n(내용 확인 불가)", details)

        # fmerge1: 남의 작업 병합은 --cc로 diff 조회
        self.assertEqual(
            seen_diff_cmds[1],
            ["show", "--cc", "--format=", "fmerge1", "--", "backend/api/services/mock_companions.py"],
        )
        self.assertIn("++resolved line", details)

        # 전체 24000자 예산 확인:
        # norm111(4000) + fmerge1(len=65) + fill001..fill005(17500) = 21565 → fill006 남은 예산 2435(생략 1065자)
        # → tail999 남은 예산 0(생략 1200자)
        expected_fill6_omitted = 3500 - (24000 - 4000 - len(diff_foreign_merge) - 5 * 3500)
        self.assertIn(f"…(생략, {expected_fill6_omitted}자)", details)
        self.assertIn("…(생략, 1200자)", details)

    def test_daily_summary_agy_command_uses_isolated_dir_only_without_final3team(self) -> None:
        """AgyRunner.run_daily_summary는 --add-dir에 정리 전용 폴더 하나만 넣고 Final3team 경로를 전혀 넣지 않는다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = self._make_cfg(tmp)
            summary_dir = tmp / "state" / "daily_summary" / "2026-11-30"
            captured: dict = {}

            runner = AgyRunner(cfg)

            def fake_execute_for_json(*, cmd, result_json_path, stdout_path, stderr_path):
                captured["cmd"] = list(cmd)
                captured["result_json_path"] = result_json_path
                captured["stdout_path"] = stdout_path
                captured["stderr_path"] = stderr_path
                return {"members": [{"name": "팀원A", "related": [], "fyi": [], "one_line": "요약"}], "has_related": False}, None

            runner._execute_for_json = fake_execute_for_json  # type: ignore[method-assign]

            commit_lines = [
                "- 10:15 | 팀원A | member-a | 8a4c2d1 | 동행 스키마 | backend/api 1 · ⭐오현 담당: companions.py"
            ]
            commit_details = "### 8a4c2d1\n```text\n8a4c2d1 팀원A 동행 스키마\n```\n```diff\n+field: str…(생략, 500자)\n```"

            res, err = runner.run_daily_summary(
                target_date="2026-11-30",
                commit_lines=commit_lines,
                commit_details=commit_details,
                summary_dir=summary_dir,
                result_json_path=summary_dir / "result.json",
                stdout_path=summary_dir / "agy.out.log",
                stderr_path=summary_dir / "agy.err.log",
            )
            self.assertIsNone(err)
            self.assertIsNotNone(res)

            cmd = captured["cmd"]
            self.assertEqual(cmd.count("--add-dir"), 1)
            add_dir_value = cmd[cmd.index("--add-dir") + 1]
            self.assertEqual(Path(add_dir_value), summary_dir.resolve())
            self.assertTrue(summary_dir.exists())

            # 명령 전체 어디에도 Final3team 경로가 없어야 한다
            repo_path_str = str((Path.home() / "work" / "Final3team").resolve())
            for arg in cmd:
                self.assertNotIn("Final3team", arg)
                self.assertNotIn(repo_path_str, arg)

            prompt_arg = next(a for a in cmd if a.startswith("-p="))
            self.assertIn("아래 붙인 커밋 내용만 근거로 판단, 파일 수정 금지", prompt_arg)
            self.assertIn("8a4c2d1 팀원A 동행 스키마", prompt_arg)
            self.assertIn("…(생략, 500자)", prompt_arg)
            self.assertNotIn("git -C", prompt_arg)
            self.assertEqual(captured["result_json_path"], summary_dir / "result.json")
            self.assertEqual(captured["stdout_path"], summary_dir / "agy.out.log")
            self.assertEqual(captured["stderr_path"], summary_dir / "agy.err.log")
            self.assertEqual(extract_commit_shas_from_lines(commit_lines), ["8a4c2d1"])


class TestLaptopMonitor(unittest.TestCase):
    """12. 노트북 경고 알림(처음 무알림·충돌 1건 DM·중복 무시·기동 실패 문구·ssh 실패 시 계속 진행)."""

    def setUp(self) -> None:
        self.config = load_config(PROJECT_ROOT / "config.json")
        # 실제 설정은 12/3부터 노트북 감시를 끔. 이 묶음은 감시 기능 자체를 시험하므로 켠다.
        self.config.setdefault("laptop", {})["enabled"] = True
        self.fixed_now = datetime(2026, 11, 30, 10, 25, 0, tzinfo=ZoneInfo("Asia/Seoul"))

    def test_disabled_monitor_never_touches_laptop(self) -> None:
        """laptop.enabled=false면 노트북에 ssh로 접속하지 않고 경고도 남기지 않는다."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["laptop"]["enabled"] = False
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")
            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "base000" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
                laptop_alert_seen=[],
            )
            state.save(tmp / "state" / "state.json")
            emitted: list[str] = []
            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=FakeDiscordClient(),
                    git_ops=FakeGitOps(heads={b: "base000" for b in cfg["git"]["watch_branches"]}, commits_by_branch={}),
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=SpyFailObject("laptop"),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=emitted.append,
                ),
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["laptop_alerts"], [])
            self.assertFalse(any("노트북 로그" in ln for ln in emitted))

    def test_first_run_silent_then_new_conflict_once_and_startup_failure_format(self) -> None:
        initial_log = (
            "== 2026-11-30 09:00:01 새 커밋: ohyun-web 1111111 + member-a 2222222\n"
            "⚠ 백엔드 합치기 충돌: ohyun-web 1111111 + member-a 2222222 — 이전 버전 유지\n"
        )
        state = BotState(initialized=True)
        self.assertIsNone(state.laptop_alert_seen)

        # 1) 처음 실행(키 목록 아직 없음): 현재 경고를 본 것으로만 기록하고 DM 0통
        was_init, notifs1 = check_laptop_alerts(initial_log, state, now=self.fixed_now)
        self.assertTrue(was_init)
        self.assertEqual(notifs1, [])
        self.assertEqual(len(state.laptop_alert_seen or []), 1)

        # 2) 같은 로그 재실행: DM 0통
        was_init2, notifs2 = check_laptop_alerts(initial_log, state, now=self.fixed_now)
        self.assertFalse(was_init2)
        self.assertEqual(notifs2, [])

        # 3) 새 충돌 1건 추가 → DM 1통
        conflict_log = initial_log + (
            "== 2026-11-30 10:20:03 새 커밋: ohyun-web 80f6228 + member-a 58fb1a1\n"
            "⚠ 백엔드 합치기 충돌: ohyun-web 80f6228 + member-a 58fb1a1 — 이전 버전 유지\n"
        )
        was_init3, notifs3 = check_laptop_alerts(conflict_log, state, now=self.fixed_now)
        self.assertFalse(was_init3)
        self.assertEqual(len(notifs3), 1)
        dm_conflict = notifs3[0][1]
        self.assertEqual(
            dm_conflict,
            "\n".join(
                [
                    "⚠ 오비서 노트북 알림  (11/30 10:20)",
                    "🖥 무슨 일: 백엔드 합치기 충돌 — ohyun-web 80f6228 + member-a 58fb1a1",
                    "📌 노트북 상태: 이전 버전 그대로 켜져 있어요(시연 영향 없음)",
                    "👉 추천: 집 컴퓨터에서 ohyun-web에 origin/member-a을 합쳐 충돌 위치를 확인 → 팀원A님과 정리",
                ]
            ),
        )

        # 4) 같은 충돌 로그 재실행 → 0통
        _, notifs4 = check_laptop_alerts(conflict_log, state, now=self.fixed_now)
        self.assertEqual(notifs4, [])

        # 5) 기동 실패 경고 1건 추가 → 기동 실패 문구 DM 1통
        startup_log = conflict_log + (
            "== 2026-11-30 10:30:11 새 커밋: ohyun-web 80f6228 + member-a 99aa112\n"
            "⚠ 새 백엔드 기동 실패 — 이전 버전(80f6228)으로 되돌림\n"
        )
        _, notifs5 = check_laptop_alerts(startup_log, state, now=self.fixed_now)
        self.assertEqual(len(notifs5), 1)
        dm_startup = notifs5[0][1]
        self.assertEqual(
            dm_startup,
            "\n".join(
                [
                    "⚠ 오비서 노트북 알림  (11/30 10:30)",
                    "🖥 무슨 일: 새 백엔드 기동 실패 — 이전 버전(80f6228)으로 되돌림",
                    "📌 노트북 상태: 이전 버전 그대로 켜져 있어요(시연 영향 없음)",
                    "👉 추천: ssh laptop 으로 노트북 API 로그 확인 → 팀원A님 member-a 백엔드 변경 중 원인 찾기",
                ]
            ),
        )

    def test_ssh_failure_logs_and_continues_cycle_without_dm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            team_log_dir = tmp / "팀원작업"
            cfg["paths"]["team_log_dir"] = str(team_log_dir)

            state = BotState(
                initialized=True,
                discord_last_ids={cid: "100" for cid in cfg["discord"]["channels"]},
                git_last_commits={b: "base000" for b in cfg["git"]["watch_branches"]},
                dm_channel_id="dm-channel-ohyun",
                dm_last_message_id="500",
                laptop_alert_seen=[],
            )
            state.save(tmp / "state" / "state.json")

            fake_discord = FakeDiscordClient()
            fake_git = FakeGitOps(
                heads={
                    "origin/member-d": "abc1111222",
                    "origin/member-a": "base000",
                    "origin/member-b": "base000",
                    "origin/member-c": "base000",
                },
                commits_by_branch={
                    "origin/member-d": [
                        {
                            "sha": "abc1111222",
                            "timestamp": "2026-11-30T10:20:00+09:00",
                            "subject": "문서 갱신",
                            "changed_files": ["Docs/note.md"],
                        }
                    ]
                },
            )
            emitted: list[str] = []

            res = run_once(
                cfg,
                RunOptions(dry_run=False),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=fake_git,
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=FakeLaptopLogReader(log_text=None, error="ssh 시간 초과(20초)"),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=emitted.append,
                ),
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["laptop_alerts"], [])
            self.assertEqual(fake_discord.dms, [])
            self.assertEqual(len(res["logged_commits"]), 1)
            self.assertTrue((team_log_dir / "2026-11-30.md").exists())
            self.assertTrue(any("노트북 로그 확인 실패" in ln and "ssh 시간 초과" in ln for ln in emitted))

    def test_example_7_laptop_conflict_sends_dm_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg = copy.deepcopy(self.config)
            cfg["paths"]["state_dir"] = str(tmp / "state")
            cfg["paths"]["draft_file"] = str(tmp / "디스코드_모아보내기.md")
            cfg["paths"]["log_file"] = str(tmp / "자동처리_기록.md")
            cfg["paths"]["team_log_dir"] = str(tmp / "팀원작업")

            fake_discord = FakeDiscordClient()
            res = run_once(
                cfg,
                RunOptions(
                    dry_run=False,
                    fake_input=str(PROJECT_ROOT / "examples/example_7_laptop_conflict.json"),
                ),
                deps=RuntimeDeps(
                    discord_client=fake_discord,
                    git_ops=SpyFailObject("git"),
                    agy_runner=SpyFailObject("agy"),
                    laptop_reader=SpyFailObject("laptop"),
                    now_fn=lambda: self.fixed_now,
                    emit_fn=lambda _: None,
                ),
            )
            self.assertEqual(len(res["laptop_alerts"]), 1)
            self.assertEqual(len(fake_discord.dms), 1)
            self.assertIn("백엔드 합치기 충돌 — ohyun-web 80f6228 + member-a 58fb1a1", fake_discord.dms[0][1])

        # laptop_alert_seen 최근 200개 상한 유지 검증
        big_state = BotState(initialized=True, laptop_alert_seen=[f"k-{i}" for i in range(250)])
        self.assertEqual(len(big_state.to_dict()["laptop_alert_seen"]), 200)
        self.assertEqual(big_state.to_dict()["laptop_alert_seen"][0], "k-50")
        self.assertEqual(big_state.to_dict()["laptop_alert_seen"][-1], "k-249")



class PruneEmptyAutoBranchesTests(unittest.TestCase):
    """커밋 없이 끝난 auto/* 브랜치만 지우고, ohyun에 없는 커밋이 있는 브랜치는 남긴다(실제 git)."""

    def _git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def test_prunes_only_branches_without_unique_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            origin = tmp / "origin.git"
            repo = tmp / "repo"
            worktree = tmp / "repo-auto"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "ohyun", str(origin)], check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
            for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
                self._git(repo, "config", key, value)
            self._git(repo, "checkout", "-q", "-b", "ohyun")
            (repo / "a.txt").write_text("a\n")
            self._git(repo, "add", "a.txt")
            self._git(repo, "commit", "-q", "-m", "base")
            self._git(repo, "push", "-q", "origin", "ohyun")
            self._git(repo, "fetch", "-q", "origin")

            # 검토만 하고 커밋 없음(지울 대상) — worktree가 이 브랜치에 있음
            self._git(repo, "worktree", "add", "-q", "-B", "auto/20261203-1250-member-d", str(worktree), "origin/ohyun")
            # 다른 커밋 없는 브랜치(지울 대상)
            self._git(repo, "branch", "auto/20261203-1220-member-d", "origin/ohyun")
            # ohyun에 없는 수정 커밋이 있는 브랜치(남길 대상, "진행 N" 대기)
            self._git(repo, "branch", "auto/20261203-1300-member-a", "origin/ohyun")
            self._git(repo, "checkout", "-q", "auto/20261203-1300-member-a")
            (repo / "b.txt").write_text("b\n")
            self._git(repo, "add", "b.txt")
            self._git(repo, "commit", "-q", "-m", "fix")
            self._git(repo, "checkout", "-q", "ohyun")

            git_ops = GitOps({"git": {"repo_path": str(repo), "worktree_path": str(worktree)}})
            deleted = git_ops.prune_empty_auto_branches()

            self.assertEqual(sorted(deleted), ["auto/20261203-1220-member-d", "auto/20261203-1250-member-d"])
            remaining = self._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/auto/").split()
            self.assertEqual(remaining, ["auto/20261203-1300-member-a"])
            # worktree는 남고 detached 상태가 되어 다음 실행에서 checkout -B로 다시 쓸 수 있다
            self.assertTrue(worktree.exists())
            head = subprocess.run(
                ["git", "-C", str(worktree), "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True,
            )
            self.assertNotEqual(head.returncode, 0)
            git_ops.prepare_worktree("auto/20261203-1400-tk")
            self.assertEqual(self._git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "auto/20261203-1400-tk")

    def test_no_auto_branches_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git_ops = GitOps({"git": {"repo_path": str(repo), "worktree_path": str(Path(tmpdir) / "wt")}})
            self.assertEqual(git_ops.prune_empty_auto_branches(), [])


if __name__ == "__main__":
    unittest.main()
