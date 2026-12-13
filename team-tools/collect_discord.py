# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""승인된 파이널 Discord 서버를 채널별로 로컬 파일에 저장한다.

2026-11-16부터 파일 전용: AI는 저장된 파일을 직접 읽는다. final_project DB는 삭제했다.
예전 DB 색인 버전은 backups/retired-final-project-db-20261116/collect_discord.py.with-db-index
"""
import argparse
import hashlib
import json
import os
import re
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
DEFAULT_PROJECT = "aio-final-project"

API = "https://discord.com/api/v10"
GUILD = "100000000000000001"
BOT = "100000000000000013"
SCOPE_FILE = HERE / ".discord-scope.json"
SSL = (ssl.create_default_context(cafile="/etc/ssl/cert.pem") if Path("/etc/ssl/cert.pem").exists()
       else ssl.create_default_context())  # 맥은 cert.pem, 리눅스는 시스템 기본


def load_scope():
    scope = json.loads(SCOPE_FILE.read_text())
    if not scope.get("enabled") or not scope.get("approved_at"):
        raise ValueError("Discord 수집 승인이 설정되지 않았습니다")
    if scope.get("guild_id") != GUILD or scope.get("project") != DEFAULT_PROJECT:
        raise ValueError("승인된 파이널 서버·프로젝트와 다릅니다")
    root = Path(scope["output"]).resolve()
    if not root.is_relative_to(HERE / "discord"):
        raise ValueError("저장 경로는 프로젝트 discord 폴더 안이어야 합니다")
    return scope


def api_get(path, token):
    request = Request(API + path, headers={"Authorization": "Bot " + token,
                                          "User-Agent": "final-project-obiseo/1.0"})
    for attempt in range(6):
        try:
            with urlopen(request, timeout=30, context=SSL) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 429 and attempt < 5:
                delay = float(json.loads(exc.read()).get("retry_after", 2))
                if delay > 60:
                    raise RuntimeError("Discord 제한: 잠시 후 다시 실행하세요") from exc
                time.sleep(max(.5, delay))
            elif exc.code >= 500 and attempt < 5:
                time.sleep(min(2 ** attempt, 8))
            else:
                raise RuntimeError(f"Discord HTTP {exc.code}: {path.split('?')[0]}") from exc
    raise RuntimeError("Discord 재시도 한도 초과")


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    suffix = Path(name).suffix
    if len(suffix.encode("utf-8")) > 12:
        suffix = ""
    stem = name[:-len(suffix)] if suffix else name
    return (stem.encode("utf-8")[:120-len(suffix.encode("utf-8"))].decode("utf-8", "ignore") + suffix) or "unnamed"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def pages(path, key, token):
    result = []
    while True:
        page = api_get(path + ("&" if "?" in path else "?") + "limit=100", token)
        items = page[key]
        result.extend(items)
        if not page.get("has_more") or not items:
            return result
        before = items[-1]["thread_metadata"]["archive_timestamp"]
        path = path.split("&before=")[0] + "&before=" + before


def download(attachment, folder):
    parsed = urlparse(attachment["url"])
    if parsed.scheme != "https" or parsed.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}:
        raise ValueError("Discord 첨부파일 호스트가 아닙니다")
    destination = folder / (attachment["id"] + "_" + safe_name(attachment["filename"]))
    folder.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_size == attachment.get("size"):
        return destination
    temporary = destination.with_suffix(destination.suffix + ".part")
    try:
        request = Request(attachment["url"], headers={"User-Agent": "final-project-obiseo/1.0", "Accept-Encoding": "identity"})
        with urlopen(request, timeout=30, context=SSL) as response, temporary.open("wb") as output:
            expected_length = response.headers.get("Content-Length")
            while data := response.read(1024 * 1024):
                output.write(data)
        if expected_length is not None and temporary.stat().st_size != int(expected_length):
            raise ValueError("첨부 응답의 Content-Length와 받은 크기가 일치하지 않습니다")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def archive(scope):
    token = Path(scope["token_file"]).read_text().strip()
    if api_get("/users/@me", token)["id"] != BOT:
        raise ValueError("기존 오비서 봇이 아닙니다")
    guild = api_get("/guilds/" + GUILD, token)
    root = Path(scope["output"])
    root.mkdir(parents=True, exist_ok=True)
    channels = api_get("/guilds/" + GUILD + "/channels", token)
    active = api_get("/guilds/" + GUILD + "/threads/active", token)["threads"]
    threads = {c["id"]: c for c in active}
    errors = []
    for channel in channels:
        if channel["type"] in (0, 5, 15, 16):
            for kind in ("public", "private"):
                # 비공개 스레드는 봇이 참여한 것만 조회한다.
                prefix = "/users/@me" if kind == "private" else ""
                path = f"/channels/{channel['id']}{prefix}/threads/archived/{kind}?"
                try:
                    for thread in pages(path, "threads", token):
                        threads[thread["id"]] = thread
                except RuntimeError as exc:
                    errors.append({"channel_id": channel["id"], "stage": "threads", "error": str(exc)})
    channels.extend(threads.values())
    write_json(root / "channels.json", channels)
    messages, files = [], []
    for channel in channels:
        if channel["type"] not in (0, 2, 5, 10, 11, 12, 13):
            continue
        if str(channel.get("guild_id", GUILD)) != GUILD:
            raise ValueError("다른 서버의 채널이 반환되었습니다")
        folder = root / "channels" / (safe_name(channel["name"]) + "-" + channel["id"])
        items, before = [], None
        try:
            while True:
                params = {"limit": 100}
                if before:
                    params["before"] = before
                page = api_get(f"/channels/{channel['id']}/messages?" + urlencode(params), token)
                if not isinstance(page, list):
                    raise ValueError("메시지 응답 형식이 올바르지 않습니다")
                items.extend(page)
                if len(page) < 100:
                    break
                before = page[-1]["id"]
            items.sort(key=lambda x: int(x["id"]))
            write_json(folder / "messages.json", items)
            markdown = [f"# Discord · {guild['name']} / {channel['name']}",
                        "자료 성격: 팀 대화 원문. 제안·논의·확정 결정을 구분해서 읽습니다.", ""]
            for item in items:
                item["_channel_name"] = channel["name"]
                item["_local_path"] = str(folder / "messages.md")
                url = f"https://discord.com/channels/{GUILD}/{channel['id']}/{item['id']}"
                author = item.get("author", {})
                name = item.get("member", {}).get("nick") or author.get("global_name") or author.get("username", "unknown")
                item["_author_name"] = name
                markdown.extend([f"## {item['timestamp']} · {name}", f"원본: {url}", "", item.get("content") or "(본문 없음)", ""])
                item["_files"] = []
                for att in item.get("attachments", []):
                    try:
                        path = download(att, folder / "attachments")
                        record = {"path": str(path), "filename": att["filename"], "message_url": url,
                                  "channel_id": channel["id"], "message_id": item["id"],
                                  "metadata_size": att.get("size"), "downloaded_size": path.stat().st_size,
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                        files.append(record)
                        item["_files"].append(record)
                        markdown.append(f"- 첨부: [{att['filename']}](attachments/{path.name})")
                    except Exception as exc:
                        errors.append({"message_id": item["id"], "stage": "attachment", "error": str(exc)})
                for embed in item.get("embeds", []):
                    markdown.append("```json\n" + json.dumps(embed, ensure_ascii=False, indent=2) + "\n```")
                messages.append(item)
            (folder / "messages.md").write_text("\n".join(markdown) + "\n")
            print(f"채널 {channel['name']} ({channel['id']}): {len(items)}개", flush=True)
        except Exception as exc:
            errors.append({"channel_id": channel["id"], "stage": "messages", "error": str(exc)})
    messages.sort(key=lambda x: int(x["id"]))
    write_json(root / "messages.json", messages)
    result = {"guild_id": GUILD, "guild_name": guild["name"], "project": DEFAULT_PROJECT,
              "collected_at": datetime.now(timezone.utc).isoformat(), "message_count": len(messages),
              "files": files, "errors": errors, "channel_ids": [c["id"] for c in channels]}
    write_json(root / "manifest.json", result)
    print(json.dumps({"messages": len(messages), "attachments": len(files), "errors": errors}, ensure_ascii=False))
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-only", action="store_true", help="(기본 동작, 예전 명령 호환용)")
    parser.parse_args()
    archive(load_scope())


if __name__ == "__main__":
    main()
