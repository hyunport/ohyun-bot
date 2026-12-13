"""팀원 커밋 일일 기록(팀원작업/YYYY-MM-DD.md) 및 하루 정리 생성·삽입 유틸리티."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .detector import CommitEvent, parse_iso_timestamp
from .git_ops import normalize_repo_path

# 바뀐 파일 묶음 표시 순서 (0개인 묶음은 생략)
BUCKET_ORDER: tuple[str, ...] = (
    "backend/api",
    "마이그레이션",
    "tests",
    "agents",
    "frontend",
    "문서",
    "기타",
)

# 키워드 기반 오현 담당 판정 대상 하위 경로
OWNED_KEYWORD_PREFIXES: tuple[str, ...] = (
    "backend/api/schemas/",
    "backend/api/services/",
    "backend/api/repositories/",
)

# 'festival' 키워드 예외 조각 (포함되면 festival 키워드로 잡지 않음)
FESTIVAL_KEYWORD_EXCLUDES: tuple[str, ...] = (
    "recommend",
    "facilit",
    "data_source",
)

DEFAULT_OHYUN_OWNED_PATHS: tuple[str, ...] = (
    "backend/api/routers/festivals/catalog.py",
    "backend/api/routers/festivals/info.py",
    "backend/api/routers/routes/",
    "backend/api/routers/accounts/",
    "backend/api/routers/community/",
    "backend/api/routers/assistant/",
    "backend/api/routers/admin/festival_review.py",
    "backend/api/providers/tmap.py",
    "backend/api/providers/kakao.py",
    "backend/api/realtime/chat_socket.py",
    "backend/api/realtime/job_events.py",
    "backend/api/main.py",
)

DEFAULT_OHYUN_OWNED_KEYWORDS: tuple[str, ...] = (
    "festival",
    "route",
    "account",
    "auth",
    "companion",
    "chat",
    "friend",
    "notification",
    "report",
    "assistant",
    "crowd",
    "festival_review",
)


def is_migration_path(path: str) -> bool:
    """Docs/Step 2/db/ 아래, 경로에 migrations/ 포함, 또는 *.sql 여부를 판별한다."""
    norm_path = normalize_repo_path(path)
    lower = norm_path.lower()
    if lower.startswith("docs/step 2/db/"):
        return True
    if "migrations/" in lower:
        return True
    if lower.endswith(".sql"):
        return True
    return False


_is_migration_path = is_migration_path


def classify_file_bucket(path: str) -> str:
    """단일 파일 경로를 7개 묶음 중 하나로 분류한다."""
    norm = normalize_repo_path(path)
    lower = norm.lower()
    if is_migration_path(norm):
        return "마이그레이션"
    if norm.startswith("backend/api/"):
        return "backend/api"
    if norm.startswith("backend/tests/"):
        return "tests"
    if norm.startswith("backend/agents/"):
        return "agents"
    if norm.startswith("frontend/"):
        return "frontend"
    if lower.startswith("docs/") or lower.endswith(".md"):
        return "문서"
    return "기타"


def classify_changed_files(changed_files: list[str]) -> dict[str, int]:
    """변경 파일 목록을 지정 순서대로 묶어 0보다 큰 묶음의 개수를 반환한다."""
    counts: dict[str, int] = {bucket: 0 for bucket in BUCKET_ORDER}
    seen: set[str] = set()
    for raw in changed_files:
        norm = normalize_repo_path(str(raw))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        counts[classify_file_bucket(norm)] += 1
    return {bucket: counts[bucket] for bucket in BUCKET_ORDER if counts[bucket] > 0}


def format_file_buckets(changed_files: list[str], empty_label: str = "변경 파일 없음") -> str:
    """바뀐 파일 묶음 요약을 '묶음 개수 · ...' 형태로 만든다."""
    counts = classify_changed_files(changed_files)
    if not counts:
        return empty_label
    return " · ".join(f"{bucket} {cnt}" for bucket, cnt in counts.items())


def is_ohyun_owned_file(
    path: str,
    owned_paths: list[str] | tuple[str, ...] | None = None,
    owned_keywords: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """오현 담당 파일인지 경로 접두어 및 schemas|services|repositories 키워드로 판별한다."""
    norm = normalize_repo_path(path)
    if not norm:
        return False

    paths = DEFAULT_OHYUN_OWNED_PATHS if owned_paths is None else owned_paths
    keywords = DEFAULT_OHYUN_OWNED_KEYWORDS if owned_keywords is None else owned_keywords

    for raw_prefix in paths:
        prefix = normalize_repo_path(str(raw_prefix))
        if not prefix:
            continue
        if prefix.endswith("/"):
            if norm.startswith(prefix):
                return True
        else:
            if norm == prefix or norm.startswith(prefix + "/"):
                return True

    matched_base = ""
    for base in OWNED_KEYWORD_PREFIXES:
        if norm.startswith(base):
            matched_base = base
            break

    if matched_base:
        fname_lower = Path(norm).name.lower()
        rel_lower = norm[len(matched_base) :].lower()
        for raw_kw in keywords:
            kw = str(raw_kw).strip().lower()
            if not kw:
                continue
            if kw == "festival" and any(ex in rel_lower for ex in FESTIVAL_KEYWORD_EXCLUDES):
                continue
            if kw in fname_lower:
                return True

    return False


def find_ohyun_owned_files(
    changed_files: list[str],
    owned_paths: list[str] | tuple[str, ...] | None = None,
    owned_keywords: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """변경 파일 중 오현 담당 파일 목록을 중복 없이 원래 순서(정규화 기준)로 반환한다."""
    hits: list[str] = []
    seen: set[str] = set()
    for raw in changed_files:
        norm = normalize_repo_path(str(raw))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        if is_ohyun_owned_file(norm, owned_paths=owned_paths, owned_keywords=owned_keywords):
            hits.append(norm)
    return hits


def format_ohyun_owned_suffix(owned_files: list[str], max_names: int = 3) -> str:
    """오현 담당 파일 표시 문자열을 만든다. 예: '⭐오현 담당: catalog.py, main.py'."""
    if not owned_files:
        return ""
    basenames = [Path(p).name for p in owned_files]
    name_counts: dict[str, int] = {}
    for bn in basenames:
        name_counts[bn] = name_counts.get(bn, 0) + 1

    labels: list[str] = []
    for path_str in owned_files:
        p = Path(path_str)
        if name_counts[p.name] > 1 and p.parent.name:
            labels.append(f"{p.parent.name}/{p.name}")
        else:
            labels.append(p.name)

    shown = labels[:max_names]
    overflow = len(labels) - len(shown)
    text = ", ".join(shown)
    if overflow > 0:
        text = f"{text} 외 {overflow}"
    return f"⭐오현 담당: {text}"


def is_daily_summary_diff_target(
    path: str,
    owned_paths: list[str] | tuple[str, ...] | None = None,
    owned_keywords: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """하루 정리 지시문에 diff를 붙일 대상(backend/api/·마이그레이션·⭐오현 담당)인지 판별한다."""
    norm = normalize_repo_path(path)
    if not norm:
        return False
    if norm.startswith("backend/api/"):
        return True
    if is_migration_path(norm):
        return True
    return is_ohyun_owned_file(norm, owned_paths=owned_paths, owned_keywords=owned_keywords)


def format_foreign_ref_name(ref: str) -> str:
    """'origin/ohyun-web' 같은 ref 이름에서 표시용 짧은 이름('ohyun-web')을 뽑는다."""
    cleaned = ref.strip()
    for prefix in ("refs/remotes/origin/", "refs/remotes/", "refs/heads/", "origin/"):
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :]
    return cleaned


def format_commit_subject(
    subject: str,
    is_merge: bool = False,
    max_len: int = 80,
    foreign_merge_ref: str | None = None,
) -> str:
    """커밋 첫 줄을 정리한다(남의 작업 병합 '[병합·<ref> 받아옴] ', 자기 병합 '[병합] ', max_len 초과 시 '…')."""
    lines = [ln.strip() for ln in subject.splitlines() if ln.strip()]
    first = lines[0] if lines else "(메시지 없음)"
    if foreign_merge_ref:
        ref_name = format_foreign_ref_name(foreign_merge_ref)
        prefix = f"[병합·{ref_name} 받아옴]"
        if not first.startswith(prefix):
            first = f"{prefix} {first}"
    elif is_merge and not first.startswith("[병합]"):
        first = f"[병합] {first}"
    if len(first) > max_len:
        return first[: max_len - 1].rstrip() + "…"
    return first


def format_team_commit_line(
    commit: CommitEvent,
    config: dict[str, Any],
) -> tuple[str, str, str]:
    """CommitEvent 1건을 팀원 작업 기록 마크다운 줄로 변환한다.

    반환값: (KST 날짜 YYYY-MM-DD, 마크다운 줄 '- HH:MM | ...', 바뀐 파일 요약 문자열)
    """
    tz = ZoneInfo(str(config.get("timezone", "Asia/Seoul")))
    dt_kst = parse_iso_timestamp(commit.timestamp).astimezone(tz)
    date_str = dt_kst.strftime("%Y-%m-%d")
    time_str = dt_kst.strftime("%H:%M")

    branch_short = commit.branch.strip().removeprefix("origin/")
    short_sha = commit.sha[:7]
    msg = format_commit_subject(
        commit.subject,
        is_merge=commit.is_merge,
        max_len=80,
        foreign_merge_ref=commit.foreign_merge_ref,
    )

    policy = config.get("policy", {})
    owned_paths = policy.get("ohyun_owned_paths")
    owned_keywords = policy.get("ohyun_owned_keywords")

    empty_label = "직접 바꾼 파일 없음" if commit.foreign_merge_ref else "변경 파일 없음"
    buckets_text = format_file_buckets(commit.changed_files, empty_label=empty_label)
    owned_files = find_ohyun_owned_files(
        commit.changed_files,
        owned_paths=owned_paths,
        owned_keywords=owned_keywords,
    )
    owned_suffix = format_ohyun_owned_suffix(owned_files)
    files_summary = f"{buckets_text} · {owned_suffix}" if owned_suffix else buckets_text

    md_line = f"- {time_str} | {commit.author_name} | {branch_short} | {short_sha} | {msg} | {files_summary}"
    return date_str, md_line, files_summary


def _make_daily_header(date_str: str) -> str:
    return (
        f"# 팀원 작업 기록 {date_str}\n\n"
        "시각 | 누구 | 브랜치 | 커밋 | 메시지 | 바뀐 파일\n\n"
        "## 기록\n"
    )


def _commit_sha_exists_in_text(text: str, short_sha: str) -> bool:
    needle = f"| {short_sha.lower()} |"
    for line in text.splitlines():
        if line.lstrip().startswith("- ") and needle in line.lower():
            return True
    return False


def append_team_commit_line(
    log_path: Path,
    date_str: str,
    sha: str,
    md_line: str,
) -> bool:
    """팀원 작업 기록 파일의 '## 기록' 끝('## 하루 정리' 앞)에 커밋 줄을 추가한다.

    같은 커밋(sha[:7])이 이미 있으면 쓰지 않고 False를 반환한다.
    """
    short_sha = sha[:7]
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(_make_daily_header(date_str) + md_line + "\n", encoding="utf-8")
        return True

    original = log_path.read_text(encoding="utf-8")
    if _commit_sha_exists_in_text(original, short_sha):
        return False

    lines = original.splitlines()
    record_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == "## 기록":
            record_idx = idx
            break

    if record_idx is None:
        # '## 기록' 섹션이 없는 기존 파일이면 '## 하루 정리' 앞 또는 끝에 섹션을 추가
        summary_idx = _find_summary_header_index(lines)
        if summary_idx is not None:
            before = lines[:summary_idx]
            while before and not before[-1].strip():
                before.pop()
            updated = before + ["", "## 기록", md_line, ""] + lines[summary_idx:]
        else:
            body = list(lines)
            while body and not body[-1].strip():
                body.pop()
            updated = body + ["", "## 기록", md_line]
        log_path.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")
        return True

    # '## 기록' 이후 다음 '##' 섹션(예: '## 하루 정리') 위치 탐색
    next_section_idx: int | None = None
    for idx in range(record_idx + 1, len(lines)):
        if lines[idx].startswith("## "):
            next_section_idx = idx
            break

    if next_section_idx is not None:
        before = lines[:next_section_idx]
        while before and not before[-1].strip():
            before.pop()
        updated = before + [md_line, ""] + lines[next_section_idx:]
    else:
        body = list(lines)
        while body and not body[-1].strip():
            body.pop()
        updated = body + [md_line]

    log_path.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")
    return True


def _find_summary_header_index(lines: list[str]) -> int | None:
    for idx, line in enumerate(lines):
        if line.strip().startswith("## 하루 정리"):
            return idx
    return None


def read_commit_lines(log_path: Path) -> list[str]:
    """기록 파일의 '## 기록' 섹션에서 '- '로 시작하는 커밋 줄 목록을 읽는다."""
    if not log_path.exists():
        return []
    lines = log_path.read_text(encoding="utf-8").splitlines()
    in_record = False
    result: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == "## 기록":
            in_record = True
            continue
        if in_record and stripped.startswith("## "):
            break
        if in_record and stripped.startswith("- "):
            result.append(stripped)
    return result


def extract_commit_shas_from_lines(commit_lines: list[str]) -> list[str]:
    """'## 기록' 커밋 줄 목록('- HH:MM | 누구 | 브랜치 | 커밋 | ...')에서 커밋 SHA를 중복 없이 순서대로 뽑는다."""
    shas: list[str] = []
    seen: set[str] = set()
    for raw_line in commit_lines:
        body = raw_line.strip()
        if body.startswith("- "):
            body = body[2:].strip()
        parts = [p.strip() for p in body.split("|")]
        if len(parts) < 4:
            continue
        sha = parts[3]
        if sha and sha not in seen:
            seen.add(sha)
            shas.append(sha)
    return shas


def _clean_short_item(text: str, max_len: int = 120) -> str:
    cleaned = " ".join(str(text).splitlines()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def validate_daily_summary_json(data: Any) -> tuple[dict[str, Any] | None, str | None]:
    """agy가 생성한 하루 정리 JSON을 검증·정규화한다."""
    if not isinstance(data, dict):
        return None, "JSON 최상위가 객체가 아님"
    raw_members = data.get("members")
    if not isinstance(raw_members, list) or len(raw_members) == 0:
        return None, "members 목록이 비어 있거나 리스트가 아님"

    normalized_members: list[dict[str, Any]] = []
    total_related = 0
    for idx, entry in enumerate(raw_members):
        if not isinstance(entry, dict):
            return None, f"members[{idx}] 항목이 객체가 아님"
        name = str(entry.get("name", "")).strip()
        if not name:
            return None, f"members[{idx}].name 이 비어 있음"

        raw_related = entry.get("related")
        raw_fyi = entry.get("fyi")
        raw_one_line = entry.get("one_line")
        if not isinstance(raw_related, list) or not isinstance(raw_fyi, list):
            return None, f"members[{idx}]의 related/fyi가 리스트가 아님"
        if not isinstance(raw_one_line, str) or not raw_one_line.strip():
            return None, f"members[{idx}].one_line 이 비어 있음"

        related = [_clean_short_item(str(x), 120) for x in raw_related if str(x).strip()]
        fyi = [_clean_short_item(str(x), 120) for x in raw_fyi if str(x).strip()]
        one_line = _clean_short_item(raw_one_line, 120)
        total_related += len(related)
        normalized_members.append(
            {
                "name": name,
                "related": related,
                "fyi": fyi,
                "one_line": one_line,
            }
        )

    has_related_raw = data.get("has_related")
    if has_related_raw is not None and not isinstance(has_related_raw, bool):
        return None, "has_related 필드가 불리언이 아님"

    return {
        "members": normalized_members,
        "has_related": total_related > 0,
        "total_related": total_related,
    }, None


def build_fallback_summary(commit_lines: list[str]) -> dict[str, Any]:
    """agy 실패 시 코드만으로 팀원별 ⭐ 줄과 커밋 수를 정리한다."""
    members_order: list[str] = []
    grouped: dict[str, dict[str, Any]] = {}

    for raw_line in commit_lines:
        body = raw_line.lstrip("- ").strip()
        parts = [p.strip() for p in body.split("|")]
        if len(parts) >= 2 and parts[1]:
            name = parts[1]
        else:
            name = "알수없음"

        if name not in grouped:
            members_order.append(name)
            grouped[name] = {"star_lines": [], "other_count": 0, "total_count": 0}

        grouped[name]["total_count"] += 1
        if "⭐오현 담당" in body or "⭐" in body:
            grouped[name]["star_lines"].append(body)
        else:
            grouped[name]["other_count"] += 1

    members: list[dict[str, Any]] = []
    total_related = 0
    for name in members_order:
        info = grouped[name]
        star_lines: list[str] = info["star_lines"]
        other_count: int = info["other_count"]
        total_count: int = info["total_count"]
        total_related += len(star_lines)

        fyi = [f"기타 커밋 {other_count}건"] if other_count > 0 else []
        if star_lines:
            one_line = f"커밋 {total_count}건 (⭐오현 담당 {len(star_lines)}건)"
        else:
            one_line = f"커밋 {total_count}건"
        members.append(
            {
                "name": name,
                "related": star_lines,
                "fyi": fyi,
                "one_line": one_line,
            }
        )

    return {
        "members": members,
        "has_related": total_related > 0,
        "total_related": total_related,
    }


def _format_bullet_field(label: str, items: list[str]) -> list[str]:
    if not items:
        return [f"- {label}: 없음"]
    if len(items) == 1:
        return [f"- {label}: {items[0]}"]
    lines = [f"- {label}:"]
    for item in items:
        lines.append(f"  - {item}")
    return lines


def render_daily_summary_section(
    summary: dict[str, Any] | None,
    *,
    now: datetime,
    model: str = "",
    failure_reason: str | None = None,
    empty: bool = False,
) -> str:
    """'## 하루 정리 ...' 마크다운 섹션 문자열을 만든다."""
    if empty or summary is None:
        return "## 하루 정리\n- 오늘 팀원 커밋 없음"

    hhmm = now.strftime("%H:%M")
    if failure_reason:
        header = f"## 하루 정리 ({hhmm} · AI 정리 실패: {failure_reason})"
    else:
        model_label = f" · agy {model}" if model else ""
        header = f"## 하루 정리 ({hhmm}{model_label})"

    lines: list[str] = [header]
    for member in summary.get("members", []):
        lines.append(f"### {member['name']}")
        lines.extend(_format_bullet_field("① 오현 관련", list(member.get("related", []))))
        lines.extend(_format_bullet_field("② 알아만 두기", list(member.get("fyi", []))))
        lines.append(f"- ③ 한 줄: {member.get('one_line', '')}")
    return "\n".join(lines)


def upsert_daily_summary_section(
    log_path: Path,
    date_str: str,
    section_text: str,
) -> str:
    """기록 파일 끝에 '## 하루 정리' 섹션을 붙인다(이미 있으면 해당 섹션을 통째로 교체)."""
    section_lines = section_text.rstrip().splitlines()
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        content = _make_daily_header(date_str) + "\n" + "\n".join(section_lines) + "\n"
        log_path.write_text(content, encoding="utf-8")
        return content

    original = log_path.read_text(encoding="utf-8")
    lines = original.splitlines()
    start_idx = _find_summary_header_index(lines)

    if start_idx is not None:
        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            if lines[idx].startswith("## "):
                end_idx = idx
                break
        before = lines[:start_idx]
        while before and not before[-1].strip():
            before.pop()
        after = lines[end_idx:]
        updated = before + ["", *section_lines]
        if after:
            updated.extend(["", *after])
    else:
        body = list(lines)
        while body and not body[-1].strip():
            body.pop()
        updated = body + ["", *section_lines]

    content = "\n".join(updated).rstrip() + "\n"
    log_path.write_text(content, encoding="utf-8")
    return content


def _shorten_home_path(path: Path) -> str:
    home = str(Path.home())
    full = str(path)
    if full == home:
        return "~"
    if full.startswith(home + "/"):
        return "~" + full[len(home) :]
    return full


def format_daily_summary_dm(
    summary: dict[str, Any],
    *,
    date_str: str,
    now: datetime,
    log_path: Path,
    bot_name: str = "오비서",
    failure_reason: str | None = None,
) -> str | None:
    """① 오현 관련 항목이 1건 이상 있을 때 오현에게 보낼 하루 정리 DM을 만든다. 없으면 None."""
    member_lines: list[str] = []
    total_related = 0
    for member in summary.get("members", []):
        related = [str(r).strip() for r in member.get("related", []) if str(r).strip()]
        if not related:
            continue
        total_related += len(related)
        joined = " / ".join(f"① {item}" for item in related)
        member_lines.append(f"👤 {member['name']}: {joined}")

    if total_related == 0:
        return None

    try:
        mmdd = datetime.strptime(date_str, "%Y-%m-%d").strftime("%m/%d")
    except ValueError:
        mmdd = date_str
    hhmm = now.strftime("%H:%M")

    if failure_reason:
        first_line = (
            f"📋 {bot_name} 팀원 작업 정리 {mmdd} ({hhmm}) — AI 정리 실패 · 오현 관련 {total_related}건"
        )
    else:
        first_line = f"📋 {bot_name} 팀원 작업 정리 {mmdd} ({hhmm}) — 오현 관련 {total_related}건"

    lines = [first_line, *member_lines, f"📄 전체: {_shorten_home_path(log_path)}"]
    return "\n".join(lines)
