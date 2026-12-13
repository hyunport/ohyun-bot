#!/usr/bin/env python3
"""오비서 CLI 진입점.

10분마다 cron으로 한 바퀴씩 실행되어 팀원의 Discord 멘션 처리,
팀원 브랜치 커밋 일일 기록(AI 없이), 노트북 경고 알림을 수행하며
`--daily-summary`로 하루 한 번 AI 정리를 실행한다.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ohyun_bot_lib.config import load_config
from ohyun_bot_lib.runner import RunOptions, run_once


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ohyun_bot.py",
        description="권오현 개인 자동화 도구 '오비서' (한 번 실행 = 한 바퀴)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="git push·Discord 전송·노트북 SSH·파일 쓰기·agy 실행 없이 할 일만 출력한다",
    )
    parser.add_argument(
        "--fake-input",
        metavar="JSON",
        help="실제 Discord·git·노트북 대신 가짜 입력 JSON 파일로 실행한다",
    )
    parser.add_argument(
        "--no-agy",
        nargs="?",
        const="__INLINE__",
        default=None,
        metavar="RESULT_JSON",
        help="실제 agy 대신 준비된 결과 JSON(또는 fake-input 내부 결과)을 사용한다",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="현재 Discord·git·노트북 위치만 상태 파일에 기록하고 과거 건은 처리하지 않는다",
    )
    parser.add_argument(
        "--daily-summary",
        nargs="?",
        const="__TODAY__",
        default=None,
        metavar="YYYY-MM-DD",
        help="지정한 날짜(기본 오늘 KST)의 팀원 작업 기록을 하루 정리한다",
    )
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent / "config.json"),
        help="설정 파일 경로 (기본: config.json)",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="상태 파일 저장 폴더 경로 재정의 (기본: config.json의 state)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.config)
    options = RunOptions(
        dry_run=bool(args.dry_run),
        fake_input=args.fake_input,
        no_agy=args.no_agy,
        init_only=bool(args.init),
        state_dir=args.state_dir,
        daily_summary=args.daily_summary,
    )
    run_once(config, options)
    return 0


if __name__ == "__main__":
    sys.exit(main())
