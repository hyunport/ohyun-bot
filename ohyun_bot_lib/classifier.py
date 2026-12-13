"""안전 단계(🔴/🟡/🟢) 판정 로직 및 충돌 표시 검사.

코드가 최종 판정을 내리며, agy 제안보다 항상 엄격하게 검사한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .detector import WorkItem

LEVEL_GREEN = "green"
LEVEL_YELLOW = "yellow"
LEVEL_RED = "red"

LEVEL_LABEL = {
    LEVEL_GREEN: "🟢 자동",
    LEVEL_YELLOW: "🟡 확인 필요",
    LEVEL_RED: "🔴 손대지 않음",
}

TEAM_DIRECT_COMMIT_REASON = "팀원이 백엔드를 직접 수정함 — 팀 규칙상 오현 확인 필요"
CONFLICT_MARKER_REASON = "충돌 표시가 커밋됨"

# 비밀·인증 파일 경로 패턴
SECRET_FILE_PATTERNS = [
    re.compile(r"(^|/)\.env($|\.)", re.IGNORECASE),
    re.compile(r"(^|/)\.bot_token$", re.IGNORECASE),
    re.compile(r"\.(pem|key|p12|pfx|jks)$", re.IGNORECASE),
    re.compile(r"(^|/)(id_rsa|id_ed25519|secrets?\.|credentials?\.)", re.IGNORECASE),
    re.compile(r"(^|/)(secret|secrets|credentials)(/|$)", re.IGNORECASE),
]

# 텍스트 내 🔴 금지 패턴
RED_TEXT_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "비밀 파일(.env·인증 파일) 언급/변경",
        re.compile(r"(?<!\w)\.env(?:\.[\w-]+)?\b|\.bot_token\b|id_ed25519\b|id_rsa\b|비밀\s*파일", re.IGNORECASE),
    ),
    (
        "키·토큰·비밀번호·계정 정보 관련 요청",
        re.compile(
            r"(?:api[\s_-]*키|api[\s_-]*key|secret[\s_-]*key|access[\s_-]*token|bot[\s_-]*token|"
            r"인증\s*키|개인\s*키|시크릿\s*키|비밀번호|패스워드|\bpassword\b|\bpasswd\b|"
            r"봇\s*토큰|토큰\s*(?:발급|교체|변경|추가|공유|넣|설정|확인)|"
            r"계정\s*(?:비밀번호|암호|변경|삭제|생성|추가|권한|키))",
            re.IGNORECASE,
        ),
    ),
    (
        "main 브랜치 대상 요청/변경",
        re.compile(
            r"(?:origin/main\b|\bmain\s*브랜치|\bmain(?:에|으로|에서)\s*(?:올려|푸시|push|머지|병합|반영|커밋)|"
            r"(?:push|머지|병합)\s*(?:to\s+)?main\b)",
            re.IGNORECASE,
        ),
    ),
]

# 삭제 요청 패턴 ("삭제하지 않았습니다" 같은 부정 문맥은 제외)
DELETE_REQUEST_PATTERN = re.compile(
    r"(?:삭제\s*(?:해\s*주|해줘|해주세요|부탁|요청|필요|해\s*버려|진행|하자)|"
    r"(?:파일|브랜치|테이블|데이터|DB|계정|폴더|디렉토리|코드)\s*(?:을|를)?\s*삭제|"
    r"지워\s*(?:줘|주세요|버려|달라)|"
    r"\bdrop\s+table\b|\btruncate\s+table\b|\brm\s+-rf\b)",
    re.IGNORECASE,
)
DELETE_NEGATION_PATTERN = re.compile(
    r"삭제(?:하거나\s*변경)?하지\s*않|삭제\s*안\s*했|삭제\s*없",
    re.IGNORECASE,
)

HUNK_HEADER_PATTERN = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class ClassificationResult:
    """단계 판정 결과."""

    level: str
    reasons: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    tests_passed: int = 0
    tests_failed: int = 0
    tests_skipped: int = 0
    tests_ran: bool = True
    tests_not_run_reason: str = ""
    conflict_markers: dict[str, list[int]] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return LEVEL_LABEL.get(self.level, self.level)


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").strip().removeprefix("./")


def is_conflict_marker_line(line: str) -> bool:
    """한 줄이 Git 충돌 표시(`<<<<<<< `, 단독 `=======`, `>>>>>>> `)인지 확인한다."""
    stripped_eol = line.rstrip("\r\n")
    return (
        stripped_eol.startswith("<<<<<<< ")
        or stripped_eol == "======="
        or stripped_eol.startswith(">>>>>>> ")
    )


def find_conflict_markers_in_text(text: str) -> list[int]:
    """파일 전체 내용에서 Git 충돌 표시가 있는 1-기반 줄 번호 목록을 반환한다."""
    lines: list[int] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if is_conflict_marker_line(line):
            lines.append(lineno)
    return lines


def find_conflict_markers_in_diff(diff_text: str) -> dict[str, list[int]]:
    """unified diff의 추가/문맥 줄에서 충돌 표시와 파일·줄 번호를 추출한다."""
    hits: dict[str, list[int]] = {}
    current_file: str | None = None
    new_lineno = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                if target.startswith("b/"):
                    target = target[2:]
                current_file = _normalize_path(target)
            continue
        if raw_line.startswith("--- ") or raw_line.startswith("diff --git "):
            continue
        hunk = HUNK_HEADER_PATTERN.match(raw_line)
        if hunk:
            new_lineno = int(hunk.group(1))
            continue
        if current_file is None or new_lineno <= 0:
            continue
        if raw_line.startswith("+"):
            content = raw_line[1:]
            if is_conflict_marker_line(content):
                hits.setdefault(current_file, []).append(new_lineno)
            new_lineno += 1
        elif raw_line.startswith(" "):
            content = raw_line[1:]
            if is_conflict_marker_line(content):
                hits.setdefault(current_file, []).append(new_lineno)
            new_lineno += 1
        elif raw_line.startswith("-"):
            # 삭제된 줄은 새 파일 줄 번호를 올리지 않는다.
            continue

    return {path: sorted(set(nos)) for path, nos in hits.items() if nos}


def find_conflict_markers_in_files(
    file_contents: dict[str, str] | None = None,
    backend_diff: str = "",
    target_files: list[str] | None = None,
) -> dict[str, list[int]]:
    """차이 나는 backend 파일 내용(없으면 diff 보조)에서 충돌 표시 줄 번호를 찾는다."""
    target_set = {_normalize_path(p) for p in target_files} if target_files is not None else None
    hits: dict[str, list[int]] = {}
    checked_paths: set[str] = set()

    for raw_path, content in (file_contents or {}).items():
        path = _normalize_path(raw_path)
        if target_set is not None and path not in target_set:
            continue
        checked_paths.add(path)
        nos = find_conflict_markers_in_text(content)
        if nos:
            hits[path] = nos

    if backend_diff:
        diff_hits = find_conflict_markers_in_diff(backend_diff)
        for path, nos in diff_hits.items():
            if path in checked_paths:
                continue
            if target_set is not None and path not in target_set:
                continue
            hits[path] = nos

    return dict(sorted(hits.items()))


def is_secret_file(path: str) -> bool:
    """비밀·인증 관련 파일 경로인지 확인한다."""
    normalized = _normalize_path(path)
    return any(pattern.search(normalized) for pattern in SECRET_FILE_PATTERNS)


def is_migration_or_sql(path: str, blocked_patterns: list[str] | None = None) -> bool:
    """마이그레이션 또는 SQL 관련 파일인지 확인한다."""
    normalized = _normalize_path(path)
    lower = normalized.lower()
    patterns = blocked_patterns or [".sql", "migrations/", "Docs/Step 2/db/"]
    for pat in patterns:
        pat_l = pat.lower()
        if pat_l.startswith("."):
            if lower.endswith(pat_l):
                return True
        else:
            if pat_l in lower:
                return True
    return False


def find_busy_overlaps(
    changed_files: list[str],
    busy_files: set[str] | list[str] | None = None,
    extra_busy_paths: list[str] | None = None,
) -> list[str]:
    """변경 파일 중 오현 작업 중 파일 집합 또는 수동 보호 경로(접두어 허용)와 겹치는 목록을 반환한다."""
    busy_set = {_normalize_path(p) for p in (busy_files or []) if str(p).strip()}
    extra_entries = [_normalize_path(p) for p in (extra_busy_paths or []) if str(p).strip()]

    overlaps: list[str] = []
    for raw_path in changed_files:
        norm = _normalize_path(raw_path)
        if not norm:
            continue
        if norm in busy_set:
            overlaps.append(norm)
            continue
        matched = False
        for entry in extra_entries:
            if entry.endswith("/"):
                if norm.startswith(entry):
                    matched = True
                    break
            else:
                if norm == entry or norm.startswith(entry + "/"):
                    matched = True
                    break
        if matched:
            overlaps.append(norm)
    return sorted(set(overlaps))


def _has_delete_request(text: str) -> bool:
    for line in text.splitlines():
        if DELETE_NEGATION_PATTERN.search(line):
            continue
        if DELETE_REQUEST_PATTERN.search(line):
            return True
    return False


def check_red_flags(work_item: WorkItem, extra_files: list[str] | None = None) -> list[str]:
    """🔴(손대지 않음) 해당 사유 목록을 반환한다. 비어 있으면 통과."""
    reasons: list[str] = []

    # 1. 파일 경로 검사 (Git 커밋 + agy 변경 파일)
    all_files: list[str] = []
    for commit in work_item.commits:
        all_files.extend(commit.changed_files)
    if extra_files:
        all_files.extend(extra_files)

    secret_hits = sorted({f for f in all_files if is_secret_file(f)})
    if secret_hits:
        reasons.append(f"비밀 파일 변경/포함: {', '.join(secret_hits)}")

    # 2. 브랜치 검사
    if work_item.git_branch in {"main", "origin/main", "master", "origin/master"}:
        reasons.append(f"금지된 브랜치 대상: {work_item.git_branch}")

    # 3. 메시지·커밋 제목 텍스트 검사
    texts: list[str] = [m.content for m in work_item.messages]
    texts.extend(c.subject for c in work_item.commits)
    combined = "\n".join(texts)

    for label, pattern in RED_TEXT_RULES:
        if pattern.search(combined):
            reasons.append(label)

    if _has_delete_request(combined):
        reasons.append("삭제 요청 포함")

    # 4. diff 안에 비밀 파일 경로가 들어있는지도 확인
    if work_item.backend_diff:
        for line in work_item.backend_diff.splitlines():
            if line.startswith(("+++ b/", "--- a/", "diff --git ")):
                if any(p.search(line) for p in SECRET_FILE_PATTERNS):
                    reasons.append("diff에 비밀 파일 경로 포함")
                    break

    # 중복 사유 제거 (순서 유지)
    return list(dict.fromkeys(reasons))


def evaluate_level(
    work_item: WorkItem,
    agy_result: dict[str, Any] | None,
    can_merge_ohyun: bool,
    config: dict[str, Any],
    actual_changed_files: list[str] | None = None,
    busy_files: set[str] | list[str] | None = None,
    conflict_markers: dict[str, list[int]] | None = None,
) -> ClassificationResult:
    """agy 결과와 실제 Git 검증 값을 종합해 최종 🟢/🟡/🔴를 판정한다."""
    policy = config.get("policy", {})
    max_files = int(policy.get("green_max_changed_files", 5))
    blocked_migrations = list(
        policy.get("blocked_migration_patterns", [".sql", "migrations/", "Docs/Step 2/db/"])
    )
    extra_busy_paths = list(policy.get("extra_busy_paths", []))
    backend_prefix = str(config.get("git", {}).get("backend_prefix", "backend/"))

    # 변경 파일 목록 확정 (실제 git diff와 agy 보고를 합집합으로 엄격 검증)
    merged_files: list[str] = []
    if actual_changed_files:
        merged_files.extend(actual_changed_files)
    if agy_result and isinstance(agy_result.get("changed_files"), list):
        merged_files.extend(str(f) for f in agy_result["changed_files"])
    changed_files = sorted({_normalize_path(str(f)) for f in merged_files if str(f).strip()})

    tests_info = (agy_result or {}).get("tests") or {}
    tests_passed = int(tests_info.get("passed", 0) or 0)
    tests_failed = int(tests_info.get("failed", 0) or 0)
    tests_skipped = int(tests_info.get("skipped", 0) or 0)
    tests_errors = int(tests_info.get("errors", 0) or 0)
    tests_ran = bool(agy_result is not None and tests_info)

    # 0단계: 충돌 표시 검사 (항상 🔴)
    detected_conflicts = dict(conflict_markers or {})
    if detected_conflicts:
        return ClassificationResult(
            level=LEVEL_RED,
            reasons=[CONFLICT_MARKER_REASON],
            changed_files=changed_files or sorted(detected_conflicts.keys()),
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_skipped=tests_skipped,
            tests_ran=tests_ran,
            tests_not_run_reason="" if tests_ran else "충돌 표시가 커밋되어 agy를 실행하지 않음",
            conflict_markers=detected_conflicts,
        )

    # 1단계: 🔴 검사 (항상 최우선)
    red_reasons = check_red_flags(work_item, extra_files=changed_files)
    if red_reasons:
        return ClassificationResult(
            level=LEVEL_RED,
            reasons=red_reasons,
            changed_files=changed_files,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_skipped=tests_skipped,
            tests_ran=tests_ran,
            tests_not_run_reason="" if tests_ran else "금지 항목 감지",
        )

    if agy_result and str(agy_result.get("level", "")).lower() == LEVEL_RED:
        return ClassificationResult(
            level=LEVEL_RED,
            reasons=["agy가 🔴(손대지 않음) 등급을 제안함"],
            changed_files=changed_files,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_skipped=tests_skipped,
            tests_ran=tests_ran,
        )

    # 2단계: 🟢 조건 전부 확인 — 하나라도 어기면 🟡
    yellow_reasons: list[str] = []

    # 팀원 브랜치에 직접 올라온 백엔드 커밋이 하나라도 포함되면 항상 🟡
    if work_item.commits:
        yellow_reasons.append(TEAM_DIRECT_COMMIT_REASON)

    # 오현이 작업 중인 브랜치·worktree 또는 수동 보호 경로와 겹치면 🟡
    busy_hits = find_busy_overlaps(
        changed_files,
        busy_files=busy_files,
        extra_busy_paths=extra_busy_paths,
    )
    if busy_hits:
        yellow_reasons.append(f"오현 작업 중 파일과 겹침: {', '.join(busy_hits)}")

    if not agy_result:
        yellow_reasons.append("agy 실행 결과가 없음")
    else:
        agy_level = str(agy_result.get("level", "")).lower()
        if agy_level != LEVEL_GREEN:
            yellow_reasons.append(f"agy 제안 등급이 🟢가 아님({agy_level or '미지정'})")

        if tests_failed != 0 or tests_errors != 0:
            yellow_reasons.append(f"백엔드 시험 실패/오류 발생(실패 {tests_failed}건, 오류 {tests_errors}건)")
        elif tests_passed <= 0:
            yellow_reasons.append("백엔드 시험 통과 결과가 확인되지 않음")

        if len(changed_files) == 0:
            yellow_reasons.append("변경된 파일이 없음")
        elif len(changed_files) > max_files:
            yellow_reasons.append(f"변경 파일 {len(changed_files)}개(자동 기준 최대 {max_files}개 초과)")

        outside_backend = [f for f in changed_files if not f.startswith(backend_prefix)]
        if outside_backend:
            yellow_reasons.append(f"{backend_prefix} 밖 파일 변경 포함: {', '.join(outside_backend)}")

        migration_hits = [f for f in changed_files if is_migration_or_sql(f, blocked_migrations)]
        if migration_hits:
            yellow_reasons.append(f"마이그레이션·SQL 파일 변경 포함: {', '.join(migration_hits)}")

        behavior_change = agy_result.get("behavior_change")
        if behavior_change is not False:
            reason_detail = str(agy_result.get("behavior_change_reason", "")).strip()
            suffix = f" ({reason_detail})" if reason_detail else ""
            yellow_reasons.append(f"기존 API 동작 변경 가능성 있음{suffix}")

        if not can_merge_ohyun:
            yellow_reasons.append("origin/ohyun과 fast-forward 또는 충돌 없는 병합 불가")

    if yellow_reasons:
        return ClassificationResult(
            level=LEVEL_YELLOW,
            reasons=yellow_reasons,
            changed_files=changed_files,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_skipped=tests_skipped,
            tests_ran=tests_ran,
        )

    return ClassificationResult(
        level=LEVEL_GREEN,
        reasons=["모든 자동 반영 조건 충족"],
        changed_files=changed_files,
        tests_passed=tests_passed,
        tests_failed=tests_failed,
        tests_skipped=tests_skipped,
        tests_ran=tests_ran,
    )
