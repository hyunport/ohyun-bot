"""Discord API v10 통신 클라이언트 및 메시지 분할 유틸리티."""

from __future__ import annotations

import json
import ssl
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def _build_ssl_context() -> ssl.SSLContext:
    cert_file = Path("/etc/ssl/cert.pem")
    if cert_file.exists():
        return ssl.create_default_context(cafile=str(cert_file))
    return ssl.create_default_context()


def split_message(text: str, limit: int = 2000) -> list[str]:
    """긴 메시지를 Discord 제한(기본 2000자) 이하 조각으로 나눈다."""
    if limit <= 0:
        raise ValueError("limit은 1 이상이어야 합니다")
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        # 줄바꿈 기준으로 자르는 것을 우선한다.
        cut = window.rfind("\n")
        if cut < limit // 3:
            # 적당한 줄바꿈이 없으면 공백 기준으로 자른다.
            cut = window.rfind(" ")
        if cut <= 0:
            # 공백도 없으면 길이 제한에 맞춰 그대로 자른다.
            cut = limit
            part = remaining[:cut]
            remaining = remaining[cut:]
        else:
            part = remaining[:cut].rstrip()
            remaining = remaining[cut + 1 :].lstrip("\n")
            if not part:
                part = remaining[:limit]
                remaining = remaining[limit:]
        chunks.append(part)

    if remaining:
        chunks.append(remaining)
    return chunks


class DiscordClient:
    """표준 라이브러리(urllib)만 사용하는 Discord REST API v10 클라이언트."""

    def __init__(
        self,
        token_file: Path,
        api_base: str = "https://discord.com/api/v10",
        user_agent: str = "DiscordBot (local, 1)",
        max_message_length: int = 2000,
    ) -> None:
        self.token_file = token_file
        self.api_base = api_base.rstrip("/")
        self.user_agent = user_agent
        self.max_message_length = max_message_length
        self._token: str | None = None
        self._dm_channel_cache: dict[str, str] = {}
        self._ssl = _build_ssl_context()

    def _get_token(self) -> str:
        if self._token is None:
            token = self.token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise RuntimeError(f"Discord 봇 토큰 파일이 비어 있습니다: {self.token_file}")
            self._token = token
        return self._token

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self.api_base}{path}"
        headers = {
            "Authorization": f"Bot {self._get_token()}",
            "User-Agent": self.user_agent,
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        for attempt in range(6):
            req = Request(url, data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=30, context=self._ssl) as resp:
                    body = resp.read().decode("utf-8")
                    return json.loads(body) if body else {}
            except HTTPError as exc:
                raw_err = exc.read().decode("utf-8", "replace")
                if exc.code == 429 and attempt < 5:
                    try:
                        delay = float(json.loads(raw_err).get("retry_after", 2))
                    except Exception:
                        delay = 2.0
                    if delay > 60:
                        raise RuntimeError(f"Discord 속도 제한이 큽니다({delay}초): {path}") from exc
                    time.sleep(max(0.5, delay))
                elif exc.code >= 500 and attempt < 5:
                    time.sleep(min(2**attempt, 8))
                else:
                    raise RuntimeError(
                        f"Discord API 오류 HTTP {exc.code} ({method} {path.split('?')[0]}): {raw_err[:200]}"
                    ) from exc
        raise RuntimeError(f"Discord API 재시도 한도 초과: {method} {path}")

    def get_active_threads(self, guild_id: str) -> list[dict[str, Any]]:
        """서버의 활성 스레드 목록을 조회한다."""
        res = self._request("GET", f"/guilds/{guild_id}/threads/active")
        return list(res.get("threads", []))

    def get_latest_message_id(self, channel_id: str) -> str | None:
        """채널의 가장 최근 메시지 ID 1개를 반환한다(초기화용)."""
        items = self._request("GET", f"/channels/{channel_id}/messages?limit=1")
        if isinstance(items, list) and items:
            return str(items[0]["id"])
        return None

    def get_messages_after(self, channel_id: str, after_id: str) -> list[dict[str, Any]]:
        """지정한 메시지 ID 이후의 모든 새 메시지를 오래된 순으로 가져온다."""
        collected: list[dict[str, Any]] = []
        cursor = after_id
        while True:
            query = urlencode({"after": cursor, "limit": 100})
            page = self._request("GET", f"/channels/{channel_id}/messages?{query}")
            if not isinstance(page, list) or not page:
                break
            # Discord API는 최신순으로 내려주므로 ID 기준 오름차순 정렬한다.
            page.sort(key=lambda item: int(item["id"]))
            collected.extend(page)
            cursor = str(page[-1]["id"])
            if len(page) < 100:
                break
        return collected

    def reply_message(self, channel_id: str, message_id: str, content: str) -> list[dict[str, Any]]:
        """원래 메시지에 답글(reply)을 보낸다. 길면 2000자 단위로 나눠 보낸다."""
        chunks = split_message(content, limit=self.max_message_length)
        responses: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {"content": chunk}
            if idx == 0:
                payload["message_reference"] = {
                    "message_id": str(message_id),
                    "fail_if_not_exists": False,
                }
            responses.append(self._request("POST", f"/channels/{channel_id}/messages", payload))
        return responses

    def open_dm_channel(self, user_id: str) -> str:
        """사용자와 DM 채널을 열고 채널 ID를 반환한다."""
        key = str(user_id)
        if key not in self._dm_channel_cache:
            res = self._request("POST", "/users/@me/channels", {"recipient_id": key})
            self._dm_channel_cache[key] = str(res["id"])
        return self._dm_channel_cache[key]

    def send_dm(self, user_id: str, content: str) -> list[dict[str, Any]]:
        """오현에게 DM을 보낸다. 2000자를 넘으면 나눠서 보낸다."""
        dm_channel_id = self.open_dm_channel(user_id)
        chunks = split_message(content, limit=self.max_message_length)
        responses: list[dict[str, Any]] = []
        for chunk in chunks:
            responses.append(self._request("POST", f"/channels/{dm_channel_id}/messages", {"content": chunk}))
        return responses

    def get_dm_messages_after(
        self,
        user_id: str,
        after_id: str | None = None,
        dm_channel_id: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        """오현과의 DM 채널에서 after_id 이후의 새 메시지를 가져온다.

        after_id가 비어 있으면 최신 메시지 ID만 조회해 기준점으로 반환하고
        과거 DM은 재생하지 않는다.
        반환값: (dm_channel_id, 새 메시지 목록, 최신 메시지 ID)
        """
        channel_id = dm_channel_id or self.open_dm_channel(user_id)
        if not after_id:
            latest_id = self.get_latest_message_id(channel_id)
            return channel_id, [], latest_id
        messages = self.get_messages_after(channel_id, after_id)
        latest_id = str(messages[-1]["id"]) if messages else after_id
        return channel_id, messages, latest_id
