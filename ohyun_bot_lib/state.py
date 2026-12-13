"""실행 잠금(lock)과 상태 파일(state.json) 관리."""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


class LockBusyError(RuntimeError):
    """이전 오비서 실행이 아직 끝나지 않았을 때 발생한다."""


class ProcessLock:
    """fcntl 기반 비차단 파일 잠금."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise LockBusyError(f"이미 실행 중인 오비서가 있습니다: {self.lock_path}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        self._fd = fd

    def acquire_with_wait(
        self,
        *,
        interval_seconds: float = 30.0,
        max_wait_seconds: float = 1200.0,
        sleep_fn: Callable[[float], None] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        on_wait: Callable[[float], None] | None = None,
    ) -> None:
        """잠금이 바쁘면 interval_seconds 간격으로 최대 max_wait_seconds까지 기다려 획득한다."""
        sleeper = sleep_fn or time.sleep
        clock = monotonic_fn or time.monotonic
        deadline = clock() + max(0.0, float(max_wait_seconds))
        interval = max(0.0, float(interval_seconds))

        while True:
            try:
                self.acquire()
                return
            except LockBusyError:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise LockBusyError(
                        f"잠금 대기 시간({int(max_wait_seconds)}초) 초과: {self.lock_path}"
                    )
                wait_sec = min(interval, remaining) if interval > 0 else remaining
                if on_wait is not None:
                    on_wait(wait_sec)
                sleeper(wait_sec)

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


MAX_HISTORY_ITEMS = 2000
MAX_CASE_RECORDS = 300
MAX_LAPTOP_ALERTS = 200


@dataclass
class BotState:
    """오비서의 마지막 확인 위치와 처리 이력."""

    initialized: bool = False
    discord_last_ids: dict[str, str] = field(default_factory=dict)
    processed_message_ids: list[str] = field(default_factory=list)
    git_last_commits: dict[str, str] = field(default_factory=dict)
    processed_commit_shas: list[str] = field(default_factory=list)
    daily_agy_runs: dict[str, int] = field(default_factory=dict)
    failed_event_ids: list[str] = field(default_factory=list)
    # DM 명령 수신 및 건 번호·대기 건 관리
    dm_channel_id: str = ""
    dm_last_message_id: str = ""
    processed_dm_message_ids: list[str] = field(default_factory=list)
    daily_case_seq: dict[str, int] = field(default_factory=dict)
    cases: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 노트북 경고 알림 중복 방지 (None = 아직 초기화 안 됨, list = 본 경고 키 목록)
    laptop_alert_seen: list[str] | None = None

    @classmethod
    def load(cls, path: Path) -> BotState:
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw_laptop_seen = raw.get("laptop_alert_seen")
        laptop_seen = [str(k) for k in raw_laptop_seen] if isinstance(raw_laptop_seen, list) else None
        return cls(
            initialized=bool(raw.get("initialized", False)),
            discord_last_ids=dict(raw.get("discord_last_ids", {})),
            processed_message_ids=list(raw.get("processed_message_ids", [])),
            git_last_commits=dict(raw.get("git_last_commits", {})),
            processed_commit_shas=list(raw.get("processed_commit_shas", [])),
            daily_agy_runs=dict(raw.get("daily_agy_runs", {})),
            failed_event_ids=list(raw.get("failed_event_ids", [])),
            dm_channel_id=str(raw.get("dm_channel_id", "")),
            dm_last_message_id=str(raw.get("dm_last_message_id", "")),
            processed_dm_message_ids=list(raw.get("processed_dm_message_ids", [])),
            daily_case_seq={str(k): int(v) for k, v in dict(raw.get("daily_case_seq", {})).items()},
            cases={str(k): dict(v) for k, v in dict(raw.get("cases", {})).items()},
            laptop_alert_seen=laptop_seen,
        )

    def to_dict(self) -> dict[str, Any]:
        # 최근 MAX_CASE_RECORDS 건만 유지 (대기 중인 건은 우선 보존)
        trimmed_cases = self._trimmed_cases()
        payload: dict[str, Any] = {
            "initialized": self.initialized,
            "discord_last_ids": self.discord_last_ids,
            "processed_message_ids": self.processed_message_ids[-MAX_HISTORY_ITEMS:],
            "git_last_commits": self.git_last_commits,
            "processed_commit_shas": self.processed_commit_shas[-MAX_HISTORY_ITEMS:],
            "daily_agy_runs": self.daily_agy_runs,
            "failed_event_ids": self.failed_event_ids[-MAX_HISTORY_ITEMS:],
            "dm_channel_id": self.dm_channel_id,
            "dm_last_message_id": self.dm_last_message_id,
            "processed_dm_message_ids": self.processed_dm_message_ids[-MAX_HISTORY_ITEMS:],
            "daily_case_seq": self.daily_case_seq,
            "cases": trimmed_cases,
        }
        if self.laptop_alert_seen is not None:
            payload["laptop_alert_seen"] = self.laptop_alert_seen[-MAX_LAPTOP_ALERTS:]
        return payload

    def _trimmed_cases(self) -> dict[str, dict[str, Any]]:
        if len(self.cases) <= MAX_CASE_RECORDS:
            return dict(self.cases)
        items = list(self.cases.items())
        pending = [(k, v) for k, v in items if v.get("status") == "pending"]
        others = [(k, v) for k, v in items if v.get("status") != "pending"]
        keep_others = others[-(MAX_CASE_RECORDS - len(pending)) :] if len(pending) < MAX_CASE_RECORDS else []
        return dict(pending + keep_others)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(path.suffix + ".part")
        temp_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp_path.replace(path)

    def mark_message_processed(self, message_id: str) -> None:
        if message_id and message_id not in self.processed_message_ids:
            self.processed_message_ids.append(message_id)

    def mark_commit_processed(self, sha: str) -> None:
        if sha and sha not in self.processed_commit_shas:
            self.processed_commit_shas.append(sha)

    def mark_event_failed(self, event_id: str) -> None:
        if event_id and event_id not in self.failed_event_ids:
            self.failed_event_ids.append(event_id)

    def mark_dm_processed(self, message_id: str) -> None:
        if message_id and message_id not in self.processed_dm_message_ids:
            self.processed_dm_message_ids.append(message_id)

    def get_daily_agy_count(self, date_key: str) -> int:
        return int(self.daily_agy_runs.get(date_key, 0))

    def increment_daily_agy_count(self, date_key: str) -> int:
        new_count = self.get_daily_agy_count(date_key) + 1
        self.daily_agy_runs[date_key] = new_count
        return new_count

    def next_case_id(self, now: datetime) -> tuple[str, int]:
        """날짜별 일련번호(예: ('1127-3', 3))를 발급한다."""
        date_key = now.strftime("%Y-%m-%d")
        mmdd = now.strftime("%m%d")
        seq = int(self.daily_case_seq.get(date_key, 0)) + 1
        self.daily_case_seq[date_key] = seq
        return f"{mmdd}-{seq}", seq

    def register_case(self, record: dict[str, Any]) -> None:
        case_id = str(record.get("case_id", "")).strip()
        if case_id:
            self.cases[case_id] = dict(record)

    def find_case(self, ref: str, today_mmdd: str | None = None) -> dict[str, Any] | None:
        """건 번호('3', '#3', '1127-3', '#1127-3')로 저장된 건을 찾는다."""
        cleaned = ref.strip().lstrip("#")
        if not cleaned:
            return None
        if cleaned in self.cases:
            return self.cases[cleaned]
        if cleaned.isdigit():
            seq = int(cleaned)
            if today_mmdd:
                direct = self.cases.get(f"{today_mmdd}-{seq}")
                if direct is not None:
                    return direct
            # 오늘 날짜에 없으면 같은 일련번호의 가장 최근 건(대기 건 우선)을 찾는다.
            matches = [rec for rec in self.cases.values() if int(rec.get("seq", -1)) == seq]
            if not matches:
                return None
            pending_matches = [rec for rec in matches if rec.get("status") == "pending"]
            pool = pending_matches or matches
            pool.sort(key=lambda r: str(r.get("created_at", "")))
            return pool[-1]
        return None

    def list_pending_cases(self) -> list[dict[str, Any]]:
        """대기 중인(status == 'pending') 🟡 건 목록을 오래된 순으로 반환한다."""
        pending = [rec for rec in self.cases.values() if rec.get("status") == "pending"]
        pending.sort(key=lambda r: (str(r.get("created_at", "")), int(r.get("seq", 0))))
        return pending
