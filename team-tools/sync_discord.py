#!/usr/bin/env python3
"""디스코드 대화 최신화 및 신규 메시지 요약 스크립트"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
MESSAGES_FILE = HERE / "discord" / "팀원B이네조" / "messages.json"
COLLECT_SCRIPT = HERE / "collect_discord.py"
USER_MAP = {
    "jyeyeyej": "팀원A",
    "darongeee": "팀원D",
    "sinyubin9199": "팀원B(팀장)",
    "gweonohyeon0709": "권오현",
    "eoni_64023": "이수언",
    "htk2410": "팀원C",
}

def get_author_name(author_obj):
    uname = author_obj.get("username", "")
    global_name = author_obj.get("global_name", "")
    if uname in USER_MAP:
        return USER_MAP[uname]
    for k, v in USER_MAP.items():
        if k in global_name:
            return v
    return global_name or uname or "알수없음"

def get_messages():
    if MESSAGES_FILE.is_file():
        try:
            return json.loads(MESSAGES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []

def main():
    old_messages = get_messages()
    old_ids = {m["id"] for m in old_messages if "id" in m}

    # 수집 실행 (archive-only)
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")  # cron·비대화형 셸에서도 찾도록
    cmd = [uv, "run", str(COLLECT_SCRIPT), "--archive-only"]
    res = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True)
    if res.returncode != 0:
        print(f"Error running collect_discord.py: {res.stderr}", file=sys.stderr)
        sys.exit(res.returncode)

    new_messages = get_messages()
    diff = [m for m in new_messages if m.get("id") not in old_ids]


    print(f"=== 디스코드 최신화 완료 (총 {len(new_messages)}개 메시지) ===")
    if diff:
        print(f"\n[신규 수집 메시지: {len(diff)}건]")
        for m in diff:
            author = get_author_name(m.get("author", {}))
            ts = m.get("timestamp", "")
            content = m.get("content", "").strip().replace("\n", " ")
            if len(content) > 80:
                content = content[:80] + "..."
            atts = [a.get("filename") for a in m.get("attachments", [])]
            att_str = f" [첨부: {', '.join(atts)}]" if atts else ""
            print(f"- [{ts}] {author}: {content}{att_str}")
    else:
        print("\n새로운 신규 메시지는 없습니다. 최신 상태입니다.")
        if new_messages:
            last = new_messages[-1]
            last_author = get_author_name(last.get("author", {}))
            last_ts = last.get("timestamp", "")
            print(f"마지막 메시지: [{last_ts}] {last_author}")

    # 팀원별 자료 목차(파생 파일) 갱신 — 실패해도 수집 결과에는 영향 없음
    idx = subprocess.run([sys.executable, str(HERE / "build_member_index.py")], capture_output=True, text=True)
    print("\n" + (idx.stdout.strip() if idx.returncode == 0 else f"[경고] 팀원별 자료목차 갱신 실패: {idx.stderr.strip()[-300:]}"))

if __name__ == "__main__":
    main()
