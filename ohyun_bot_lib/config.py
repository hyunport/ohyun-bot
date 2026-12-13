"""설정 파일 로드 및 경로 해석 유틸리티."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"


def expand_path(raw: str | Path, base_dir: Path | None = None) -> Path:
    """~ 와 상대 경로를 절대 경로로 변환한다."""
    path = Path(raw).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path.resolve()


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """config.json을 읽고 기준 디렉터리 정보를 덧붙여 반환한다."""
    path = Path(config_path).expanduser().resolve() if config_path else DEFAULT_CONFIG_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    data["_config_path"] = str(path)
    data["_base_dir"] = str(path.parent)
    return data


def get_base_dir(config: dict[str, Any]) -> Path:
    return Path(config.get("_base_dir", PROJECT_ROOT))


def member_by_user_id(config: dict[str, Any], user_id: str) -> dict[str, str] | None:
    return config.get("members", {}).get(str(user_id))


def member_by_branch(config: dict[str, Any], branch: str) -> tuple[str | None, dict[str, str] | None]:
    """브랜치 이름(origin/member-a 등)으로 팀원 (user_id, 정보)을 찾는다."""
    target = branch.strip()
    for user_id, info in config.get("members", {}).items():
        if info.get("branch") == target or info.get("slug") == target.removeprefix("origin/"):
            return user_id, info
    return None, None
