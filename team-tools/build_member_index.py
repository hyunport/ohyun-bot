#!/usr/bin/env python3
"""팀원별 자료 목차 만들기 (파생 파일, 원본은 건드리지 않음).

messages.json(원본)에서 팀원별 첨부파일·링크를 뽑아
discord/팀원B이네조/팀원별_자료목차.md 를 매번 새로 씁니다.
sync_discord.py("오비서~")가 끝날 때 자동으로 실행됩니다. 단독 실행도 됩니다.
"""
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE / "discord" / "팀원B이네조"
MESSAGES_FILE = ROOT / "messages.json"
OUT = ROOT / "팀원별_자료목차.md"
KST = timezone(timedelta(hours=9))

# Discord 아이디 → 실명 (AGENTS.md 5절). 순서 = 목차 순서
MEMBERS = {
    "sinyubin9199": "팀원B",
    "jyeyeyej": "팀원A",
    "darongeee": "팀원D",
    "gweonohyeon0709": "권오현",
    "eoni_64023": "이수언",
    "htk2410": "팀원C",
}
ROLES = {
    "팀원B": "팀장 · 인프라·DevOps",
    "팀원A": "PM·기획",
    "팀원D": "AI·에이전트",
    "권오현": "백엔드",
    "이수언": "프론트·UX",
    "팀원C": "QA·보안·문서",
}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp"}
URL_RE = re.compile(r"https?://[^\s<>()\[\]]+")


def member_name(msg):
    author = msg.get("author", {})
    if author.get("bot"):
        return None
    uname = author.get("username", "")
    if uname in MEMBERS:
        return MEMBERS[uname]
    shown = msg.get("_author_name") or author.get("global_name") or uname
    for real in MEMBERS.values():
        if real in shown:
            return real
    return shown or "알수없음"


def kst(ts):
    return datetime.fromisoformat(ts).astimezone(KST).strftime("%m/%d %H:%M")


def first_line(text, limit=50):
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    line = URL_RE.sub("(링크)", line).replace("|", "/")
    return line[:limit] + ("…" if len(line) > limit else "")


def rel(path):
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path


def display_name(att):
    """Discord가 한글을 지운 filename 대신 원래 이름(title)을 씀."""
    name, title = att.get("filename", ""), (att.get("title") or "").strip()
    if title and len(title) <= 80 and title != Path(name).stem:
        ext = Path(name).suffix
        return title if title.lower().endswith(ext.lower()) else title + ext
    return name


def version_key(filename):
    """같은 문서의 다른 버전을 묶기 위한 이름: 버전·날짜·(1) 같은 꼬리를 지움."""
    if filename.lower() == "message.txt":  # 긴 메시지를 Discord가 바꾼 파일, 버전 아님
        return None
    stem, ext = Path(filename).stem.lower(), Path(filename).suffix.lower()
    stem = re.sub(r"수정본|수정|최종본|최종|final|draft|초안", "", stem)
    stem = re.sub(r"\(\d+\)", "", stem)
    stem = re.sub(r"v?\d+(\.\d+)+", "", stem)          # v2.5, 1.0
    stem = re.sub(r"\bv\d+\b", "", stem)
    stem = re.sub(r"\d{4,8}", "", stem)                # 1117, 20261117
    stem = re.sub(r"[\s_\-.]+", "", stem)
    return (stem + ext) if stem else None


def main():
    messages = json.loads(MESSAGES_FILE.read_text(encoding="utf-8"))
    messages.sort(key=lambda m: m.get("timestamp", ""))
    docs, images, links = defaultdict(list), defaultdict(list), defaultdict(list)

    for m in messages:
        who = member_name(m)
        if not who:
            continue
        when, channel = kst(m["timestamp"]), m.get("_channel_name", "")
        summary = first_line(m.get("content"))
        files = {f.get("filename"): f for f in m.get("_files", [])}
        for att in m.get("attachments", []):
            rec = files.get(att["filename"], {})
            row = {"when": when, "ts": m["timestamp"], "channel": channel, "name": display_name(att),
                   "path": rel(rec["path"]) if rec.get("path") else None,
                   "url": rec.get("message_url"), "summary": summary}
            (images if Path(att["filename"]).suffix.lower() in IMAGE_EXT else docs)[who].append(row)
        for url in dict.fromkeys(URL_RE.findall(m.get("content") or "")):
            if "cdn.discordapp.com" in url or "media.discordapp.net" in url:
                continue
            links[who].append({"when": when, "channel": channel, "url": url.rstrip(".,"), "summary": summary})

    names = list(MEMBERS.values()) + sorted((set(docs) | set(images) | set(links)) - set(MEMBERS.values()))
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    out = [
        "# 팀원별 자료 목차 (자동 생성)",
        "",
        f"> 마지막 생성: {now} KST · 원본: `messages.json` ({len(messages)}개 메시지)",
        "> **이 파일은 고치지 마세요.** \"오비서~\"(`sync_discord.py`) 실행 때마다 새로 만들어집니다. 대화 앞뒤 맥락은 '원본' 링크나 채널별 `messages.md`에서 봅니다.",
        "> 누가 올렸는지 기준입니다(역할 기준 아님). 시각은 KST.",
        "",
        "## 한눈에 보기",
        "",
        "| 팀원 | 역할 | 문서 | 이미지 | 링크 | 마지막으로 올린 자료 |",
        "|---|---|---|---|---|---|",
    ]
    for n in names:
        latest = max(docs[n] + images[n], key=lambda r: r["ts"], default=None)
        last = f"{latest['when']} {latest['name']}" if latest else "-"
        out.append(f"| [{n}](#{n}) | {ROLES.get(n, '')} | {len(docs[n])} | {len(images[n])} | {len(links[n])} | {last} |")

    for n in names:
        if not (docs[n] or images[n] or links[n]):
            continue
        out += ["", f"## {n}", f"*{ROLES.get(n, '')}*", ""]

        groups = defaultdict(list)
        for r in docs[n]:
            k = version_key(r["name"])
            if k:
                groups[k].append(r)
        chains = [g for g in groups.values() if len({r["name"] for r in g}) > 1 or len(g) > 1]
        if chains:
            out += ["### 버전 묶음 (같은 문서를 여러 번 올린 것, 마지막이 최신)", ""]
            for g in sorted(chains, key=lambda g: g[-1]["ts"], reverse=True):
                steps = [f"{r['name']}({r['when']})" for r in g]
                steps[-1] = f"**{steps[-1]} ← 최신**"
                out.append("- " + " → ".join(steps))
            out.append("")

        if docs[n]:
            out += ["### 문서·파일 (최신순)", "", "| 시각 | 채널 | 파일 | 메시지 첫 줄 | 원본 |", "|---|---|---|---|---|"]
            for r in reversed(docs[n]):
                label = "긴 메시지(message.txt)" if r["name"] == "message.txt" else r["name"]
                f = f"[{label}]({r['path']})" if r["path"] else label + " (받지 못함)"
                src = f"[대화]({r['url']})" if r["url"] else ""
                out.append(f"| {r['when']} | {r['channel']} | {f} | {r['summary']} | {src} |")
            out.append("")
        if links[n]:
            out += ["### 공유 링크 (최신순)", "", "| 시각 | 채널 | 링크 | 메시지 첫 줄 |", "|---|---|---|---|"]
            for r in reversed(links[n]):
                out.append(f"| {r['when']} | {r['channel']} | <{r['url']}> | {r['summary']} |")
            out.append("")
        if images[n]:
            out += [f"<details><summary>이미지·캡처 {len(images[n])}개 (최신순)</summary>", ""]
            for r in reversed(images[n]):
                f = f"[{r['name']}]({r['path']})" if r["path"] else r["name"]
                out.append(f"- {r['when']} · {r['channel']} · {f} — {r['summary']}")
            out += ["", "</details>"]

    OUT.write_text("\n".join(out) + "\n", encoding="utf-8")
    total = sum(len(v) for v in docs.values()), sum(len(v) for v in images.values()), sum(len(v) for v in links.values())
    print(f"팀원별 자료목차 갱신: 문서 {total[0]} · 이미지 {total[1]} · 링크 {total[2]} → {OUT.relative_to(HERE.parent)}")


if __name__ == "__main__":
    main()
