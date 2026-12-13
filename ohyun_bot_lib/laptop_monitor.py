"""시연 노트북 자동갱신 로그 감시 및 경고 DM 생성 (AI 없이 코드로만 처리)."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .state import MAX_LAPTOP_ALERTS, BotState

MERGE_CONFLICT_MARKER = "⚠ 백엔드 합치기 충돌"
STARTUP_FAILURE_MARKER = "⚠ 새 백엔드 기동 실패"

ALERT_KIND_MERGE_CONFLICT = "merge_conflict"
ALERT_KIND_STARTUP_FAILURE = "startup_failure"

_HEADER_TIME_RE = re.compile(r"^==\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\b")
_TRAILING_KEEP_PREV_RE = re.compile(r"\s*[—-]\s*이전\s*버전\s*유지\s*$")


@dataclass
class LaptopAlert:
    """노트북 로그에서 추출한 경고 1건."""

    kind: str  # merge_conflict | startup_failure
    header_time: str
    raw_line: str
    key: str
    detail: str


class LaptopLogReader:
    """ssh로 시연 노트북의 자동갱신 로그 끝부분을 읽어 오는 주입 가능 클래스."""

    def __init__(self, config: dict[str, Any]) -> None:
        laptop_cfg = config.get("laptop", {})
        self.ssh_host = str(laptop_cfg.get("ssh_host", "laptop"))
        self.log_path = str(laptop_cfg.get("log_path", "~/noldaga-autoupdate.log"))
        self.tail_lines = int(laptop_cfg.get("tail_lines", 300))
        self.timeout_seconds = int(laptop_cfg.get("timeout_seconds", 20))

    def read_tail(self) -> tuple[str | None, str | None]:
        """노트북 로그 끝 tail_lines줄을 읽는다. 성공 시 (텍스트, None), 실패 시 (None, 오류 사유)."""
        remote_cmd = f"tail -n {self.tail_lines} {self.log_path}"
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.timeout_seconds}",
            self.ssh_host,
            remote_cmd,
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, f"ssh 시간 초과({self.timeout_seconds}초)"
        except OSError as exc:
            return None, f"ssh 실행 오류: {exc}"

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()
            detail = err[0] if err else f"종료 코드 {proc.returncode}"
            return None, f"ssh/tail 실패({proc.returncode}): {detail}"
        return proc.stdout, None


def _extract_detail(raw_line: str, marker: str, strip_keep_prev: bool = False) -> str:
    idx = raw_line.find(marker)
    if idx < 0:
        return ""
    rest = raw_line[idx + len(marker) :].strip()
    rest = re.sub(r"^[:—\-–\s]+", "", rest).strip()
    if strip_keep_prev:
        rest = _TRAILING_KEEP_PREV_RE.sub("", rest).strip()
    return rest


def parse_laptop_alerts(log_text: str) -> list[LaptopAlert]:
    """노트북 로그에서 '백엔드 합치기 충돌'·'새 백엔드 기동 실패' 경고를 순서대로 추출한다."""
    alerts: list[LaptopAlert] = []
    current_header_time = ""

    for line in log_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        header_match = _HEADER_TIME_RE.match(stripped)
        if header_match:
            current_header_time = header_match.group(1)
            continue

        if MERGE_CONFLICT_MARKER in stripped:
            detail = _extract_detail(stripped, MERGE_CONFLICT_MARKER, strip_keep_prev=True)
            key = f"{current_header_time}|{stripped}"
            alerts.append(
                LaptopAlert(
                    kind=ALERT_KIND_MERGE_CONFLICT,
                    header_time=current_header_time,
                    raw_line=stripped,
                    key=key,
                    detail=detail,
                )
            )
        elif STARTUP_FAILURE_MARKER in stripped:
            detail = _extract_detail(stripped, STARTUP_FAILURE_MARKER, strip_keep_prev=False)
            key = f"{current_header_time}|{stripped}"
            alerts.append(
                LaptopAlert(
                    kind=ALERT_KIND_STARTUP_FAILURE,
                    header_time=current_header_time,
                    raw_line=stripped,
                    key=key,
                    detail=detail,
                )
            )

    return alerts


def _format_alert_time(header_time: str, fallback_now: datetime) -> str:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(header_time, fmt).strftime("%m/%d %H:%M")
        except ValueError:
            continue
    return fallback_now.strftime("%m/%d %H:%M")


def format_laptop_alert_dm(
    alert: LaptopAlert,
    now: datetime,
    bot_name: str = "오비서",
) -> str:
    """노트북 경고 1건을 오현에게 보낼 DM 문자열로 만든다."""
    time_label = _format_alert_time(alert.header_time, now)
    if alert.kind == ALERT_KIND_MERGE_CONFLICT:
        what = f"백엔드 합치기 충돌 — {alert.detail}" if alert.detail else "백엔드 합치기 충돌"
        recommend = "집 컴퓨터에서 ohyun-web에 origin/member-a을 합쳐 충돌 위치를 확인 → 팀원A님과 정리"
    else:
        what = f"새 백엔드 기동 실패 — {alert.detail}" if alert.detail else "새 백엔드 기동 실패"
        recommend = "ssh laptop 으로 노트북 API 로그 확인 → 팀원A님 member-a 백엔드 변경 중 원인 찾기"

    lines = [
        f"⚠ {bot_name} 노트북 알림  ({time_label})",
        f"🖥 무슨 일: {what}",
        "📌 노트북 상태: 이전 버전 그대로 켜져 있어요(시연 영향 없음)",
        f"👉 추천: {recommend}",
    ]
    return "\n".join(lines)


def check_laptop_alerts(
    log_text: str,
    state: BotState,
    *,
    now: datetime,
    bot_name: str = "오비서",
    force_initialized: bool = False,
) -> tuple[bool, list[tuple[LaptopAlert, str]]]:
    """노트북 로그에서 아직 알리지 않은 새 경고를 찾고 state.laptop_alert_seen을 갱신한다.

    처음 실행(state.laptop_alert_seen is None이고 force_initialized=False)이면
    현재 로그의 경고를 전부 '본 것'으로만 기록하고 알림은 보내지 않는다.

    반환값: (처음 초기화 여부, [(LaptopAlert, dm_text), ...])
    """
    alerts = parse_laptop_alerts(log_text)

    if state.laptop_alert_seen is None and not force_initialized:
        unique_keys: list[str] = []
        seen_set: set[str] = set()
        for alert in alerts:
            if alert.key not in seen_set:
                seen_set.add(alert.key)
                unique_keys.append(alert.key)
        state.laptop_alert_seen = unique_keys[-MAX_LAPTOP_ALERTS:]
        return True, []

    seen_list = list(state.laptop_alert_seen or [])
    seen_set = set(seen_list)
    new_notifications: list[tuple[LaptopAlert, str]] = []

    for alert in alerts:
        if alert.key in seen_set:
            continue
        seen_set.add(alert.key)
        seen_list.append(alert.key)
        dm_text = format_laptop_alert_dm(alert, now=now, bot_name=bot_name)
        new_notifications.append((alert, dm_text))

    state.laptop_alert_seen = seen_list[-MAX_LAPTOP_ALERTS:]
    return False, new_notifications
