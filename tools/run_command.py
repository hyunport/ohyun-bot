"""오비서 DM 명령(진행 N / 무시 N / 초안 N / 상태)을 터미널에서 1회 실행한다.

사용: python3 tools/run_command.py "진행 3"   (DM으로 보내는 것과 같은 동작, 결과 DM도 감)
"""
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ohyun_bot_lib import commands as _cmd  # noqa: E402
from ohyun_bot_lib.commands import execute_dm_command  # noqa: E402
from ohyun_bot_lib.config import expand_path, get_base_dir, load_config  # noqa: E402
from ohyun_bot_lib.discord_api import DiscordClient  # noqa: E402
from ohyun_bot_lib.git_ops import GitOps  # noqa: E402
from ohyun_bot_lib.state import BotState, ProcessLock  # noqa: E402

text = sys.argv[1]
config = load_config()
base = get_base_dir(config)
state_dir = expand_path(config["paths"]["state_dir"], base_dir=base)
lock = ProcessLock(state_dir / "ohyun_bot.lock")
lock.acquire()
try:
    state = BotState.load(state_dir / "state.json")
    d = config["discord"]
    discord = DiscordClient(token_file=expand_path(d["token_file"]))
    git = GitOps(config)
    parse = getattr(_cmd, "parse_dm_commands", None)
    commands = parse(text) if parse else [_cmd.parse_dm_command(text)]
    if not commands:
        print("명령을 못 알아들었어요. 진행 N / 무시 N / 초안 N / 상태")
    for command in commands:
      res = execute_dm_command(
        command=command, state=state, config=config,
        now=datetime.now(ZoneInfo("Asia/Seoul")), dry_run=False,
        log_file=expand_path(config["paths"]["log_file"], base_dir=base),
        get_discord=lambda: discord, get_git=lambda: git, emit=print,
    )
      print({k: v for k, v in res.items() if k != "dm_text"})
      print(res.get("dm_text", ""))
    state.save(state_dir / "state.json")
finally:
    lock.release()
