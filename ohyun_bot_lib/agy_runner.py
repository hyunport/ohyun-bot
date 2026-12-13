"""agy 지시문 렌더링 및 비대화형 실행기."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .config import expand_path, get_base_dir
from .detector import WorkItem


def render_agy_prompt(
    config: dict[str, Any],
    work_item: WorkItem,
    worktree_path: Path,
    auto_branch: str,
    result_json_path: Path,
) -> str:
    """템플릿 파일(prompts/agy_task.md)에 사건 정보를 채워 지시문을 만든다."""
    base_dir = get_base_dir(config)
    template_path = expand_path(config["agy"]["prompt_template"], base_dir=base_dir)
    template = template_path.read_text(encoding="utf-8")

    if work_item.messages:
        channel_name = work_item.messages[0].channel_name
        message_timestamp = work_item.messages[0].timestamp
        message_content = "\n\n---\n\n".join(m.content for m in work_item.messages)
    else:
        channel_name = "(Discord 멘션 없음 · Git 커밋 단독 감지)"
        message_timestamp = "-"
        message_content = "(연결된 Discord 메시지 없음)"

    if work_item.commits:
        commit_lines = [
            f"- `{c.sha[:7]}` ({c.timestamp}) {c.subject} | backend 파일: {', '.join(c.backend_files)}"
            for c in work_item.commits
        ]
        commit_summary = "\n".join(commit_lines)
        git_branch = work_item.git_branch or work_item.commits[-1].branch
    else:
        commit_summary = "- (연결된 팀원 브랜치 backend 커밋 없음)"
        git_branch = "(없음)"

    return template.format(
        worktree_path=str(worktree_path),
        auto_branch=auto_branch,
        author_name=work_item.author_name,
        author_slug=work_item.author_slug,
        detected_at=work_item.detected_at,
        channel_name=channel_name,
        message_timestamp=message_timestamp,
        message_content=message_content,
        git_branch=git_branch,
        commit_summary=commit_summary,
        backend_diff=work_item.backend_diff or "(diff 없음)",
        test_command=config["testing"]["backend_test_command"],
        result_json_path=str(result_json_path),
    )


def render_daily_summary_prompt(
    config: dict[str, Any],
    *,
    target_date: str,
    commit_lines: list[str],
    result_json_path: Path,
    commit_details: str = "",
) -> str:
    """하루 정리 템플릿(prompts/daily_summary.md)에 날짜·커밋 목록·커밋 내용을 채워 지시문을 만든다."""
    base_dir = get_base_dir(config)
    summary_cfg = config.get("daily_summary", {})
    template_rel = str(summary_cfg.get("prompt_template", "prompts/daily_summary.md"))
    template_path = expand_path(template_rel, base_dir=base_dir)
    template = template_path.read_text(encoding="utf-8")
    details_text = commit_details.strip() if commit_details and commit_details.strip() else "(커밋 상세 내용 없음)"
    return template.format(
        target_date=target_date,
        commit_lines="\n".join(commit_lines),
        commit_details=details_text,
        result_json_path=str(result_json_path),
    )


def build_agy_command(
    config: dict[str, Any],
    worktree_path: Path,
    prompt: str,
    *,
    model_override: str | None = None,
) -> list[str]:
    """지정된 agy 실행 명령 인자 목록을 만든다."""
    agy_cfg = config["agy"]
    binary = str(expand_path(agy_cfg["binary"]))
    model = str(model_override or agy_cfg.get("model", "gemini-4-neon-high"))
    cmd = [
        binary,
        "--model",
        model,
        "--mode",
        str(agy_cfg.get("mode", "auto")),
    ]
    if agy_cfg.get("sandbox", True):
        cmd.append("--sandbox")
    cmd.extend(["--add-dir", str(worktree_path), f"-p={prompt}"])
    return cmd


class AgyRunner:
    """실제 agy 프로세스를 실행하고 결과 JSON을 읽어 온다."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.timeout_seconds = int(config["agy"].get("timeout_seconds", 2400))

    def _execute_for_json(
        self,
        *,
        cmd: list[str],
        result_json_path: Path,
        stdout_path: Path,
        stderr_path: Path,
    ) -> tuple[dict[str, Any] | None, str | None]:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        result_json_path.parent.mkdir(parents=True, exist_ok=True)
        if result_json_path.exists():
            result_json_path.unlink()

        try:
            with (
                stdout_path.open("w", encoding="utf-8") as out_f,
                stderr_path.open("w", encoding="utf-8") as err_f,
            ):
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=out_f,
                    stderr=err_f,
                    timeout=self.timeout_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            minutes = self.timeout_seconds // 60
            return None, f"agy 실행 시간 초과({minutes}분 제한 초과로 중단)"
        except OSError as exc:
            return None, f"agy 실행 실패: {exc}"

        if not result_json_path.exists():
            return None, f"agy 결과 JSON 파일이 생성되지 않음(종료 코드 {proc.returncode})"

        try:
            parsed = json.loads(result_json_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return None, f"agy 결과 JSON 파싱 실패: {exc}"

        if not isinstance(parsed, dict):
            return None, "agy 결과 JSON 형식이 객체가 아님"
        return parsed, None

    def run(
        self,
        work_item: WorkItem,
        worktree_path: Path,
        auto_branch: str,
        result_json_path: Path,
        stdout_path: Path,
        stderr_path: Path,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """agy를 실행한다. 성공 시 (result_dict, None), 실패 시 (None, 오류 사유)."""
        prompt = render_agy_prompt(
            self.config,
            work_item=work_item,
            worktree_path=worktree_path,
            auto_branch=auto_branch,
            result_json_path=result_json_path,
        )
        cmd = build_agy_command(self.config, worktree_path=worktree_path, prompt=prompt)
        return self._execute_for_json(
            cmd=cmd,
            result_json_path=result_json_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )

    def run_daily_summary(
        self,
        *,
        target_date: str,
        commit_lines: list[str],
        result_json_path: Path,
        stdout_path: Path,
        stderr_path: Path,
        commit_details: str = "",
        summary_dir: Path | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """하루 팀원 작업 정리를 위해 agy를 정리 전용 폴더(--add-dir state/daily_summary/YYYY-MM-DD만)로 1회 실행한다."""
        work_dir = (summary_dir or result_json_path.parent).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        prompt = render_daily_summary_prompt(
            self.config,
            target_date=target_date,
            commit_lines=commit_lines,
            commit_details=commit_details,
            result_json_path=result_json_path,
        )
        model = str(
            self.config.get("daily_summary", {}).get("model")
            or self.config["agy"].get("model", "gemini-4-neon-high")
        )
        cmd = build_agy_command(
            self.config,
            worktree_path=work_dir,
            prompt=prompt,
            model_override=model,
        )
        return self._execute_for_json(
            cmd=cmd,
            result_json_path=result_json_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
