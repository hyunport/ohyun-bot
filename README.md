# 오비서 (ohyun-bot)

팀 프로젝트의 귀찮은 일을 대신 챙겨 주는 개인 업무 봇입니다.

## 왜 만들었나

최종 프로젝트 「놀다가」에서 백엔드와 공용 서버를 맡으면서, 코드보다 **확인하는 일**에 시간이 많이 들었습니다.

- 팀 Discord 채널 다섯 곳에서 나를 부른 요청을 놓치지 않고 찾기
- 팀원 네 명의 브랜치에 새로 올라온 커밋이 무엇을 바꿨는지, 내 담당 파일을 건드렸는지 보기
- 시연용 노트북이 제대로 떠 있는지 확인하기

매일 반복되는 일이라 도구로 바꿨습니다.

## 무엇을 하나

| 주기 | 하는 일 |
| --- | --- |
| 10분마다 | Discord에서 나를 멘션한 새 요청을 찾아, AI 코딩 에이전트(agy)가 전용 작업 폴더에서 반영·시험까지 한 뒤 결과를 DM으로 알립니다 |
| 10분마다 | 팀원 브랜치의 새 커밋을 날짜별 기록 파일에 한 줄씩 남기고, 내 담당 파일을 건드리면 표시합니다 (AI 없이 기록만) |
| 10분마다 | DM 명령(`진행`, `무시`, `초안`, `상태`)을 먼저 처리합니다 |
| 하루 한 번 (18:00) | 그날 팀원 작업 기록을 AI로 정리합니다 |

안전 장치
- 중복 실행 잠금
- `main` 브랜치 push 금지
- 하루 AI 실행 횟수 상한
- 위험한 변경(DB 마이그레이션 등)은 자동 반영하지 않고 사람에게 넘김

## 어떻게 돌아가나

```mermaid
flowchart LR
  C[cron 10분마다] --> B[오비서]
  B --> D[Discord API<br>멘션·DM 읽기]
  B --> G[git fetch<br>팀원 브랜치]
  D --> A[agy 에이전트<br>전용 worktree에서 반영·시험]
  A --> M[DM으로 결과 보고]
  G --> L[날짜별 팀원 작업 기록]
  L --> S[18:00 AI 하루 정리]
```

- Python 3.14 표준 라이브러리만 씁니다 (외부 패키지 없음).
- 판단 규칙은 `config.json`에 모았습니다. 채널, 팀원, 감시 브랜치, 내 담당 경로, 자동 반영 기준이 들어 있습니다.
- 시험 70개(`tests/`)가 있고, 가짜 입력 예시 7종(`examples/`)으로 외부 호출 없이 돌려 볼 수 있습니다.

## 결과

- 2026-11-27부터 12-11까지 집 PC에서 10분마다 돌았습니다. 12-11에 사용자 요청으로 멈췄습니다.
- 팀원 작업 기록 12일치, 371줄을 자동으로 남겼습니다.
- 내가 직접 확인하던 일을, DM으로 온 요약을 보고 판단하는 일로 바꿨습니다.

## 함께 만든 팀 운영 도구 (`team-tools/`)

| 도구 | 하는 일 |
| --- | --- |
| `collect_discord.py`, `sync_discord.py` | 팀 Discord 대화를 파일로 모으고, 새 메시지를 요약 |
| `build_member_index.py` | 모은 자료를 팀원별 목차로 정리 |
| `extract_sources.py` | 수업·프로젝트 PDF·HTML 자료를 AI가 읽을 글자로 추출 |
| `laptop_conflict_watch.py` | 공용 서버 자동 갱신 기록에서 백엔드 충돌을 찾아 알림 |
| `nol_laptop_deploy.sh`, `nol-status` | 집 PC의 완성본을 시연 노트북에 그대로 배포하고, 상태를 한 줄로 점검 |
| `notes_push.py` | 프로젝트 문서를 폰에서 볼 수 있게 비공개 저장소로 동기화 |

## 실행 방법

```bash
# 외부 호출 없이 가짜 입력으로 한 바퀴
python3 ohyun_bot.py --dry-run --fake-input examples/example_3_mention_only_green.json

# 시험
python3 -m unittest discover -s tests
```

실제로 쓰려면 `config.json`의 Discord 서버·채널·팀원 ID와 저장소 경로를 바꾸고, 봇 토큰 파일 경로(`discord.token_file`)를 준비해야 합니다.

## 참고

- 공개용 사본입니다. 팀원 이름은 `팀원A~D`로, Discord ID와 내부 주소는 예시 값으로 바꿨습니다.
- 자세한 동작 설명은 [docs/DETAILS.md](docs/DETAILS.md)에 있습니다.

## 회고 (Velog)

- [Personal 2 | 팀 프로젝트의 귀찮은 Discord·GitHub 확인을 개인 봇(ohyun-bot)으로 자동화하기 🤖](https://velog.io/@hyunport/Personal-2-%ED%8C%80-%ED%94%84%EB%A1%9C%EC%A0%9D%ED%8A%B8%EC%9D%98-%EA%B7%80%EC%B0%AE%EC%9D%80-DiscordGitHub-%ED%99%95%EC%9D%B8%EC%9D%84-%EA%B0%9C%EC%9D%B8-%EB%B4%87ohyun-bot%EC%9C%BC%EB%A1%9C-%EC%9E%90%EB%8F%99%ED%99%94%ED%95%98%EA%B8%B0)
