#!/usr/bin/env python3
"""~/docs/LastPj의 md 문서만 비공개 GitHub 저장소(hyunport/LastPj-notes)로 올린다.

- 폰에서 읽기 전용으로 보기 위한 사본. 원본은 집 PC ~/docs/LastPj에서만 고친다.
- 사본 위치: ~/automation/LastPj-notes (git 저장소, 매번 원본에서 새로 만듦 → 지운 문서도 반영)
- 비밀값(키·토큰·비밀번호·IP·ngrok 주소 등)은 그 부분만 [가림]으로 바꿔서 올린다.
- 사용: python3 ~/docs/LastPj/DB/tools/notes_push.py [--dry-run] [-m "메시지"]
"""

import argparse
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SRC = Path.home() / "docs/LastPj"
DST = Path.home() / "automation/LastPj-notes"

# 빼는 폴더 (SRC 기준 앞부분)
EXCLUDE_PREFIXES = (
    "DB/discord/",          # 팀 디스코드 원본 전체 (비밀번호 등 섞임)
    "DB/extracted/",        # 수업자료 추출본 (양 많음, 원본은 수업 저장소)
    "DB/backups/",
    "진행/5유형_실행기록/",   # 실행 당시 코드 사본
)

MASK = "[가림]"
PATTERNS = [
    # 키·토큰 형태
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"[MN][A-Za-z\d]{23,}\.[\w-]{6}\.[\w-]{27,}"),  # Discord 봇 토큰
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    # 주소
    re.compile(r"[\w.-]+\.ngrok(-free)?\.(dev|app|io)\S*"),
    re.compile(r"(?<![\d.])(?!127\.0\.0\.1)(?!0\.0\.0\.0)(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),  # IPv4
    # 알려진 시연 비밀번호
    re.compile(r"Noldaga\d+!?"),
    re.compile(r"Demo-pass-\d+!?"),
]
# "이메일 / 비밀번호" 형태 (시연·시험 계정)
EMAIL_PW = re.compile(r"(?P<e>[\w.+-]+@[\w-]+\.[\w.-]+`?\s*/\s*`?)(?P<v>[^\s`,)]{6,})")
# NAME=값 / NAME: 값 형태에서 이름에 비밀 단어가 있으면 값만 가림
KV = re.compile(
    r"(?P<k>\b[A-Z0-9_]*(PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|APIKEY|SERVICE_KEY|ACCESS_KEY)[A-Z0-9_]*\s*[=:]\s*)"
    r"(?P<q>[\"']?)(?P<v>[^\s\"'`|,;]{6,})"
)
PLACEHOLDER = re.compile(r"^(\$\{?|<|\.\.\.|xxx|changeme|example|your|dummy|test|mock|\*+|\[)", re.I)


def redact(text: str) -> tuple[str, int]:
    count = 0

    def kv(m: re.Match) -> str:
        nonlocal count
        if PLACEHOLDER.match(m["v"]):
            return m[0]
        count += 1
        return f"{m['k']}{m['q']}{MASK}"

    text = KV.sub(kv, text)
    text, n = EMAIL_PW.subn(lambda m: m["e"] + MASK, text)
    count += n
    for p in PATTERNS:
        text, n = p.subn(MASK, text)
        count += n
    return text, count


def wanted(rel: str) -> bool:
    return rel.endswith(".md") and not rel.startswith(EXCLUDE_PREFIXES) and "/." not in "/" + rel


def build() -> tuple[int, dict[str, int]]:
    for child in DST.iterdir():
        if child.name == ".git":
            continue
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    files, masked = 0, {}
    for path in sorted(SRC.rglob("*.md")):
        rel = path.relative_to(SRC).as_posix()
        if not wanted(rel):
            continue
        text, n = redact(path.read_text(encoding="utf-8", errors="replace"))
        out = DST / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        files += 1
        if n:
            masked[rel] = n
    (DST / "README.md").write_text(
        "# LastPj-notes (읽기 전용 사본)\n\n"
        "집 PC `~/docs/LastPj`의 md 문서만 모은 **비공개** 사본입니다. 폰에서 보기용이며 여기서 고치지 않습니다.\n"
        "비밀값(키·토큰·비밀번호·IP·ngrok 주소)은 `[가림]`으로 바꿨습니다.\n\n"
        "- 시작: [`진행/HANDOFF.md`](진행/HANDOFF.md) · [`진행/현황.md`](진행/현황.md) · [`진행/피드백/`](진행/피드백) · [`진행/메모/`](진행/메모)\n"
        f"- 마지막 갱신: {datetime.now():%Y-%m-%d %H:%M}\n",
        encoding="utf-8",
    )
    return files, masked


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(DST), *args], text=True, capture_output=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="사본만 만들고 올리지 않음")
    ap.add_argument("-m", "--message", default="")
    a = ap.parse_args()
    if not (DST / ".git").is_dir():
        print(f"사본 저장소가 없습니다: {DST}", file=sys.stderr)
        return 1
    files, masked = build()
    print(f"문서 {files}개 · 가린 곳 {sum(masked.values())}군데 ({len(masked)}개 파일)")
    git("add", "-A")
    changed = git("diff", "--cached", "--name-only").stdout.split()
    print(f"바뀐 파일 {len(changed)}개")
    if a.dry_run or not changed:
        return 0
    msg = a.message or f"notes: {datetime.now():%m-%d %H:%M} 갱신 ({len(changed)}개)"
    r = git("commit", "-q", "-m", msg)
    if r.returncode:
        print(r.stderr, file=sys.stderr)
        return 1
    r = git("push", "-q", "origin", "HEAD:main")
    if r.returncode:
        print(r.stderr, file=sys.stderr)
        return 1
    print("올림 완료 → https://github.com/hyunport/LastPj-notes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
