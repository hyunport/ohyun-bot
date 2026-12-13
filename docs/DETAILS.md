# 오비서 (`ohyun-bot`)

권오현(팀 프로젝트 **"놀다가(NOLDAGA)"** 백엔드 담당)의 개인 자동화 도구입니다.
Python 3.14 표준 라이브러리만 사용하며 외부 패키지에 의존하지 않습니다.

## 무엇을 하는가
10분마다 한 바퀴씩 실행되어 아래 일을 자동으로 처리하고, 하루 한 번(18:00) 팀원 작업 기록을 AI로 정리합니다.

1. **중복 실행 방지(잠금)**: 이전 실행이 아직 돌고 있으면(`state/ohyun_bot.lock`) 일반 10분 회차는 즉시 종료합니다. 하루 정리(`--daily-summary`)는 잠금이 바쁘면 30초 간격으로 최대 20분 기다렸다가 실행합니다.
2. **DM 명령 먼저 처리**: 오현↔오비서 DM 채널에 오현이 새로 보낸 명령(`진행`, `무시`, `초안`, `상태`, 한 메시지에 여러 개 가능)을 먼저 처리합니다. 알아들은 명령은 처리 전에 즉시 접수 답장을 보내고, 못 알아들은 글도 반드시 사용법을 안내합니다.
3. **팀원 Git 커밋 기록 (AI 없이 기록만)**:
   - `~/work/Final3team`에서 `git fetch origin` 후 감시 브랜치(`origin/member-a`, `origin/member-b`, `origin/member-d`, `origin/member-c`)의 **모든 새 커밋**(백엔드·화면·문서·에이전트 포함)을 찾습니다.
   - 커밋에 대해서는 `agy` 실행·시험·판정·답장 초안·DM·`자동처리_기록.md` 기록을 하지 않고, `~/docs/LastPj/진행/팀원작업/YYYY-MM-DD.md`(커밋 시각 KST 날짜)의 `## 기록` 섹션에만 한 줄씩 남깁니다.
   - 바뀐 파일은 `backend/api` · `마이그레이션` · `tests` · `agents` · `frontend` · `문서` · `기타` 순서로 묶고, 오현 담당 파일(`config.policy.ohyun_owned_paths` / `ohyun_owned_keywords`)을 건드리면 줄 끝에 `⭐오현 담당: ...`을 붙입니다.
   - 병합 커밋(부모 2개 이상)은 두 번째 부모가 `config.git.foreign_merge_refs`(`origin/ohyun`, `origin/ohyun-web`, `origin/main`)의 조상이면 남의 작업을 받아온 병합으로 보아 직접 만든 차이(`--cc`)만 집계하고 메시지 앞에 `[병합·<ref> 받아옴]`을 붙입니다(직접 바꾼 파일이 0개면 `직접 바꾼 파일 없음`). 자기 작업 브랜치를 합친 병합은 첫 번째 부모 대비(`-m --first-parent`) 전체 파일로 묶고 `[병합]`을 붙입니다.
   - 처음 실행(`--init` 또는 상태 파일 없음) 때는 현재 HEAD 위치만 기록하고 과거 커밋은 기록하지 않습니다.
4. **시연 노트북 경고 알림 (AI 없이, 10분 회차마다)**:
   - `ssh laptop`으로 `~/noldaga-autoupdate.log` 끝 300줄을 읽어 `⚠ 백엔드 합치기 충돌`·`⚠ 새 백엔드 기동 실패` 줄을 찾습니다.
   - 처음 실행(상태에 `laptop_alert_seen` 없음)에는 현재 로그의 경고를 모두 "본 것"으로만 기록해 DM을 보내지 않고, 이후 새로 발생한 경고만 1회씩 고정 형식 DM으로 알립니다.
   - `ssh` 실패·시간 초과 시 DM 없이 `cron.log`에 한 줄만 남기고 다음 단계를 계속 진행합니다.
5. **Discord @멘션 검토·반영·시험(`agy`)**:
   - 지정된 5개 채널(`일반`, `수다방`, `깃허브`, `팀장공지방`, `ui공유`)과 활성 스레드에서 마지막으로 본 메시지 이후 오현(`<@100000000000000002>`)을 직접 멘션한 새 메시지를 찾습니다. (오현 본인 글, 봇 글, `@everyone`/`@here` 공지는 제외)
   - 멘션 요청만 `WorkItem`으로 만들어 전용 worktree(`~/automation/Final3team-auto`)에서 `origin/ohyun` 기준 새 브랜치(`auto/YYYYMMDD-HHMM-<작성자>`)를 만들고 `agy`를 실행해 반영·시험합니다.
   - `agy`의 제안보다 **코드가 더 엄격하게 최종 판정**한 뒤 🟢/🟡/🔴에 따라 처리하고 결과를 오현에게 고정 형식 DM + `~/docs/LastPj/진행/자동처리_기록.md`로 남깁니다.
6. **하루 한 번 팀원 작업 정리 (`--daily-summary [YYYY-MM-DD]`)**:
   - 매일 18:00에 해당 날짜(기본 오늘 KST)의 `팀원작업/YYYY-MM-DD.md`를 읽습니다.
   - 커밋이 없으면 `agy`와 DM 없이 `## 하루 정리`에 `- 오늘 팀원 커밋 없음`만 기록합니다.
   - 커밋이 있으면 코드가 커밋별 `git show --stat`과 주요 파일(`backend/api/`·마이그레이션·`⭐오현 담당`) diff를 모아 지시문에 붙인 뒤, `agy`(`config.daily_summary.model`, 기본 `gemini-4-neon-high`, `--add-dir state/daily_summary/YYYY-MM-DD/` 전용 폴더만)를 1회 실행해 팀원별 ① 오현 관련 / ② 알아만 두기 / ③ 한 줄 요약을 JSON으로 받아 검증한 뒤 `## 하루 정리` 섹션에 덧붙입니다(이미 있으면 교체).
   - **① 오현 관련이 1건 이상일 때만** 오현에게 요약 DM 1통을 보냅니다.
   - `agy` 실패·시간 초과·JSON 이상·일일 한도 초과 시에는 AI 없이 코드로 정리(`⭐` 줄은 ①, 나머지는 팀원별 커밋 수를 ②로 기록)하고 `⭐` 줄이 있으면 DM을 보냅니다.

---

## 🟢 / 🟡 / 🔴 판정 기준 (Discord @멘션 요청 대상)

> 팀원 브랜치 커밋은 이제 판정·자동 반영 대상이 아니라 `팀원작업/YYYY-MM-DD.md` 기록 + 18:00 하루 정리로 처리합니다.

| 단계 | 판정 조건 | 동작 |
|---|---|---|
| **🔴 손대지 않음** | - 메시지·변경 파일이 키·토큰·비밀번호·계정, `main` 브랜치, 삭제 요청, `.env`·비밀 파일을 다룸<br>- 생성된 백엔드 파일에 Git 충돌 표시(`<<<<<<< `, `=======`, `>>>>>>> `)가 있음<br>- `agy`가 🔴 제안 | `agy` 실행 안 함(사전 감지 시), push·채널 답장 안 함, **오현에게 고정 틀 DM** + 기록. DM `진행` 명령도 거절 |
| **🟢 자동** | 아래 조건을 **모두** 만족:<br>1) **Discord @멘션 요청** (팀원 커밋은 묶이지 않음)<br>2) **오현 작업 중 파일과 겹침 없음** — `~/work/Final3team`의 `ohyun-*` 작업 브랜치(`ohyun-web`, `ohyun-web-fix` 제외)의 `origin/ohyun` 대비 변경 파일 + 해당 worktree 미커밋 변경 파일 + `extra_busy_paths`와 겹치면 🟡<br>3) 백엔드 시험 실패 0건(통과 확인)<br>4) 변경 파일 1~5개이고 전부 `backend/` 안<br>5) 마이그레이션·SQL 파일(`*.sql`, `migrations/`, `Docs/Step 2/db/`) 변경 없음<br>6) 기존 API 동작 변경 없음(`behavior_change == false`)<br>7) `origin/ohyun`에 fast-forward 또는 충돌 없는 병합 가능<br>8) `agy` 제안도 🟢 | 1) `auto` 브랜치를 `origin/ohyun`에 push (`main`은 코드 차원에서 절대 금지)<br>2) 임시 브랜치로 `origin/ohyun-web` 병합·push (충돌이면 **🟡로 강등**)<br>3) 시연 노트북 갱신(`ssh laptop ~/noldaga_demo.sh update`)<br>4) 원래 Discord 메시지에 답글(`🤖 오비서: ...`)<br>5) 오현에게 고정 틀 🟢 DM + 기록 |
| **🟡 확인 필요** | - 오현 작업 중 파일(`ohyun-*` 브랜치·worktree, `extra_busy_paths`)과 겹치는 건<br>- 마이그레이션·SQL 파일 변경 포함 건<br>- 그 밖에 🟢 조건을 하나라도 어기거나 애매한 모든 경우(일일 한도 초과, `agy` 시간 초과·실패, `ohyun-web` 충돌 포함) | push·채널 답장 안 함, 대기 목록에 등록 후 **오현에게 고정 틀 🟡 DM**, `~/docs/LastPj/진행/디스코드_모아보내기.md` 맨 위 `★` 바로 아래에 답장 초안 추가 + 기록 |

---

## DM 형식

### 🟢 자동 반영 완료 DM 예시 (멘션 요청)
```text
🟢 오비서 자동 반영 완료 #1127-1  (11/27 11:40)
👤 누가: 팀원A — #ui공유 메시지
📝 무슨 일: 동행 글 목록 응답에 festival_name(축제 이름) 필드를 추가하고 백엔드 시험 통과를 확인했습니다.
🔍 확인한 것:
 - 바뀐 백엔드 파일: companions.py, test_companions.py (2개)
 - 시험: 통과 744 / 실패 0
👉 추천: 자동 반영까지 완료되어 별도 조치가 필요 없습니다.
✅ 반영: ohyun c3d4e5f · ohyun-web def5678 · 노트북 갱신 · #ui공유에 답글
📎 브랜치: auto/20261127-1140-member-a
```

### 📋 하루 정리 DM 예시 (① 오현 관련 1건 이상일 때만)
```text
📋 오비서 팀원 작업 정리 11/30 (18:00) — 오현 관련 2건
👤 팀원D: ① … / ① …
👤 팀원A: ① …
📄 전체: ~/docs/LastPj/진행/팀원작업/2026-11-30.md
```

### ⚠ 노트북 경고 알림 DM 예시
```text
⚠ 오비서 노트북 알림  (11/30 10:20)
🖥 무슨 일: 백엔드 합치기 충돌 — ohyun-web 80f6228 + member-a 58fb1a1
📌 노트북 상태: 이전 버전 그대로 켜져 있어요(시연 영향 없음)
👉 추천: 집 컴퓨터에서 ohyun-web에 origin/member-a을 합쳐 충돌 위치를 확인 → 팀원A님과 정리
```

---

## DM 답장 명령 사용법

오현이 오비서 DM 방에 아래 명령을 보내면 다음 실행 바퀴(최대 10분 이내)에 오비서가 읽고 처리한 뒤, 건마다 성공·실패·거절 결과를 DM으로 반드시 보내 줍니다.

### 입력 규칙 (너그러운 파싱)
- **띄어쓰기·`#` 유무 자유**: `진행1`, `진행 1`, `진행 #1`, `진행 1127-1` 모두 같은 뜻으로 알아듣습니다. `무시`·`초안`도 똑같습니다.
- **한 메시지에 여러 명령 가능**: 쉼표(`,`), 줄바꿈, 공백, `"그리고"`로 여러 개를 함께 보낼 수 있습니다.
  - 예: `진행1, 진행2` · `진행1,2` · `진행 1 2` · `진행 1 그리고 진행 2` · `진행 1, 무시 2`
- **번호 해석**: 숫자만 쓰면 그날 건 번호(`1` → `#1127-1`)로 해석하고, 다른 날 건은 `1127-1`처럼 `MMDD-N` 형식으로 적을 수 있습니다.
- **`상태`는 번호 없이 단독**으로 씁니다(`상태 1`처럼 번호를 붙이면 안내 메시지가 나갑니다).

### 명령 종류
| 명령 | 하는 일 |
|---|---|
| `진행 1` (또는 `진행1`, `진행1,2`) | 대기 중인 🟡 건 `#1127-1`의 `auto/` 브랜치를 최신 `origin/ohyun` 위로 다시 올려(`rebase`) 오프라인 백엔드 시험을 다시 돌립니다. 충돌 표시가 없고 시험이 통과하면 `ohyun`·`ohyun-web` push → 시연 노트북 갱신 → 원 Discord 메시지 답글까지 자동으로 마무리합니다. 실패하거나 예외가 나도 이유를 DM으로 알려 줍니다. **🔴 건과 `main` 브랜치 관련 건은 거절합니다. 코드 변경이 없는(`changed_files`가 비어 있는) 🟡 건은 push하지 않고 안내 후 대기를 유지합니다.** |
| `무시 1` (또는 `무시1,2`) | 건 `#1127-1`을 대기 목록에서 빼고 `자동처리_기록.md`에 기록만 남깁니다. |
| `초안 1` (또는 `초안1,2`) | 건 `#1127-1`에 대해 팀원에게 보낼 답장 초안을 DM으로 다시 보여 줍니다. |
| `상태` | 지금 확인을 기다리고 있는 🟡 건 목록(번호 · 누가 · 한 줄 요약)을 바로 보여 줍니다. |

---

## 안전장치
- **`main` 브랜치 절대 push 금지**: 코드에서 `main`/`master`로 push하려 하면 `GitSafetyError`로 즉시 차단하며, DM `진행` 명령에서도 거절합니다.
- **팀원 커밋 AI 무개입**: 팀원 브랜치 커밋은 기록만 남기고 자동 반영이나 코드 수정을 시도하지 않습니다.
- **하루 정리 저장소 격리**: `--daily-summary`의 `agy`는 그날 정리 전용 폴더(`state/daily_summary/YYYY-MM-DD/`) 하나만 `--add-dir`로 열며 원본 저장소(`~/work/Final3team`)에 접근하지 않습니다. 커밋 내용은 코드가 미리 모아 지시문에 붙여 전달합니다.
- **일일 `agy` 실행 상한**: 하루 최대 **20회**(KST 기준, 멘션 처리와 `--daily-summary` 합산). 넘으면 `agy`를 실행하지 않고 멘션은 🟡 DM, 하루 정리는 코드 대체 정리로 처리합니다.
- **1회 최대 실행 시간**: `agy` 실행 최대 **40분(2400초)**. 넘으면 중단 후 멘션은 🟡, 하루 정리는 코드 대체 정리로 처리합니다.
- **오프라인 시험만 실행**: TMAP 등 실제 외부 경로 API를 부르는 시험은 금지하고 지정된 오프라인 `pytest` 명령만 사용합니다.
- **DM 2000자 분할**: Discord 메시지 길이 제한(2000자)을 넘으면 자동으로 나눠 보냅니다.
- **노트북 SSH 장애 격리**: 노트북이 꺼져 있거나 SSH 시간 초과(20초)가 나도 DM 없이 로그 한 줄만 남기고 나머지 회차를 정상 진행합니다.

---

## 주요 명령 옵션

```bash
# 1) 현재 Discord·Git·DM·노트북 위치만 상태 파일에 기록 (최초 1회 권장)
python3 ohyun_bot.py --init

# 2) 가짜 입력으로 실제 외부 호출 없이 시뮬레이션 (dry-run)
python3 ohyun_bot.py --dry-run --no-agy --fake-input examples/example_3_mention_only_green.json
python3 ohyun_bot.py --dry-run --no-agy --fake-input examples/example_4_busy_overlap_yellow.json
python3 ohyun_bot.py --dry-run --fake-input examples/example_6_commits_log_only.json
python3 ohyun_bot.py --dry-run --fake-input examples/example_7_laptop_conflict.json

# 3) 하루 팀원 작업 정리 (기본 오늘 KST, 날짜 지정·dry-run·--no-agy RESULT_JSON 가능)
python3 ohyun_bot.py --daily-summary
python3 ohyun_bot.py --daily-summary 2026-11-30 --dry-run
python3 ohyun_bot.py --daily-summary 2026-11-30 --no-agy /path/to/summary_result.json

# 4) 단위 테스트 실행
python3 -m unittest discover -s tests -v
```

---

## 켜기 / 끄기 (cron 등록은 사용자가 직접 확인 후 수행)

### 처음 켤 때
1. 먼저 `--dry-run`과 `--init`으로 동작을 확인합니다.
   ```bash
   cd ~/automation/ohyun-bot
   python3 ohyun_bot.py --init
   ```
2. `crontab -e`를 열고 아래 두 줄을 추가합니다 (10분마다 일반 회차 + 매일 18:00 하루 정리):
   ```cron
   */10 * * * * cd ~/automation/ohyun-bot && python3 ohyun_bot.py >> state/cron.log 2>&1
   0 18 * * *   cd ~/automation/ohyun-bot && python3 ohyun_bot.py --daily-summary >> state/cron.log 2>&1
   ```

### 잠시 끌 때
- `crontab -e`에서 위 줄 맨 앞에 `#`을 붙여 주석 처리하거나 삭제합니다.
- 실행 로그는 `~/automation/ohyun-bot/state/cron.log`, 상태 파일은 `~/automation/ohyun-bot/state/state.json`에 저장됩니다(`state/`는 `.gitignore`로 git 추적 제외).

---

## 파일 구성
- `ohyun_bot.py` — CLI 진입점 (`--daily-summary`, `--dry-run`, `--fake-input`, `--no-agy`, `--init`)
- `ohyun_bot_lib/` — 설정·상태/잠금·Discord API·감지·팀원 커밋 일일 기록/하루 정리(`team_log.py`)·노트북 경고 감시(`laptop_monitor.py`)·단계 판정/충돌 검사·고정 DM 포맷·DM 명령 처리·Git 조작·agy 실행·기록·오케스트레이터
- `config.json` — 채널·팀원·브랜치·오현 담당 파일·하루 정리·노트북·안전장치 고정 설정
- `prompts/agy_task.md` — 멘션 처리용 `agy` 지시문 템플릿
- `prompts/daily_summary.md` — 하루 팀원 작업 정리용 `agy` 지시문 템플릿(읽기 전용)
- `examples/` — 가짜 입력 예시 7종 (`example_1`~`example_7`)
- `tests/` — 표준 `unittest` 시험 모음
