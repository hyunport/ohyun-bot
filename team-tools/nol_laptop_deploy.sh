#!/usr/bin/env bash
# 집 PC에서 돌아가는 nol-* 컨테이너(완성본)를 학원 노트북에 그대로 배포한다. (2026-12-03)
#
#   nol_laptop_deploy.sh            지금 집 PC 상태를 '배포 묶음'으로 고정하고 노트북에 보냄
#                                   (노트북이 꺼져 있으면 묶음은 대기 → cron이 5분마다 다시 시도)
#   nol_laptop_deploy.sh --pending  대기 중인 묶음이 있을 때만 보냄 (cron용)
#   nol_laptop_deploy.sh --status   대기 여부·마지막 배포 결과
#
# 묶음 = 실행 중인 이미지 3개(nol-backend·nol-agents·nol-frontend, 태그 nol-*:laptop-pending으로 고정)
#        + 집 DB 전체 덤프(pg_dumpall) + 저장소 docker/ 폴더 + 맨 위 .env
# 노트북(~/nol-deploy): 기존 DB 백업(최근 3개) → stop.sh → nol-db 볼륨 삭제 → start.sh(빈 DB면 묶음 덤프로 복원)
# 접속: 학원 와이파이 어디서든 https://<시연용-터널-주소> (학원 공인 IP만 허용, 노트북 ~/noldaga-tunnel)
set -euo pipefail

REPO="$HOME/work/Final3team"
STAGE="$HOME/.local/state/nol-laptop-deploy"
LOG="$STAGE/deploy.log"
REMOTE=laptop
RDIR=nol-deploy
URL=https://<시연용-터널-주소>
SSH=(ssh -o ConnectTimeout=8 -o BatchMode=yes "$REMOTE")
# 노트북에 보내는 .env에만 덮어쓰는 값 (집 PC .env는 그대로) — 2026-12-03 오현 결정
#   실제 경로로 동작 + TMAP은 노트북에서 하루 1회만, 넘으면 카카오로 (팀 TMAP 하루 10회 보호)
LAPTOP_ENV_OVERRIDES=(ROUTE_PROVIDER=real ROUTE_TMAP_DAILY_LIMIT=1)

mkdir -p "$STAGE"; chmod 700 "$STAGE"
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

exec 9>"$STAGE/lock"
flock -n 9 || { echo "다른 배포가 진행 중입니다."; exit 1; }

status() {
  if [[ -f "$STAGE/pending" ]]; then echo "대기 중인 묶음: $(cat "$STAGE/pending") (노트북이 켜지면 cron이 보냄)"; else echo "대기 중인 묶음 없음"; fi
  [[ -f "$STAGE/failed" ]] && echo "마지막 시도 실패 → 자동 재시도 멈춤 (인자 없이 다시 실행)"
  [[ -f "$STAGE/last_ok" ]] && echo "마지막 배포 성공: $(cat "$STAGE/last_ok")"
  tail -n 5 "$LOG" 2>/dev/null || true
}

# ── 1) 묶음 만들기 ──────────────────────────────────────────
stage() {
  for c in nol-api nol-web; do
    [[ "$(docker inspect -f '{{.State.Health.Status}}' "$c" 2>/dev/null)" == healthy ]] \
      || { log "실패: 집 PC $c 가 healthy가 아님 → 먼저 ./docker/start.sh"; exit 1; }
  done
  local svc img
  for pair in api:backend agent-worker:agents web:frontend; do
    svc="nol-${pair%%:*}"; img="nol-${pair##*:}"
    docker tag "$(docker inspect -f '{{.Image}}' "$svc")" "$img:laptop-pending"
  done
  rm -f "$STAGE"/db-backup-*.sql.gz
  local ts; ts="$(date +%y%m%d-%H%M)"
  docker exec nol-db pg_dumpall -U postgres --clean --if-exists | gzip -1 > "$STAGE/db-backup-$ts.sql.gz"
  rsync -a --delete --exclude backup/ --exclude '**/VERSION' --exclude compose/.env "$REPO/docker/" "$STAGE/docker/"
  install -m 600 "$REPO/.env" "$STAGE/.env"
  local kv key
  for kv in "${LAPTOP_ENV_OVERRIDES[@]}"; do
    key="${kv%%=*}"
    if grep -qE "^(export[[:space:]]+)?${key}=" "$STAGE/.env"; then
      sed -i -E "s|^(export[[:space:]]+)?${key}=.*$|${kv}|" "$STAGE/.env"
    else
      printf '%s\n' "$kv" >> "$STAGE/.env"
    fi
  done
  echo "$ts (집 브랜치 $(git -C "$REPO" branch --show-current) $(git -C "$REPO" rev-parse --short HEAD))" > "$STAGE/pending"
  log "노트북 .env 덮어씀: ${LAPTOP_ENV_OVERRIDES[*]}"
  log "묶음 고정: $(cat "$STAGE/pending"), DB 덤프 $(du -h "$STAGE"/db-backup-*.sql.gz | cut -f1)"
}

# ── 2) 노트북에 보내고 다시 띄우기 ───────────────────────────
send() {
  if ! "${SSH[@]}" true 2>/dev/null; then
    log "노트북 연결 안 됨 → 묶음 대기 (켜지면 cron이 5분 안에 보냄)"; return 2
  fi
  log "노트북 배포 시작: $(cat "$STAGE/pending")"
  local img id
  for img in nol-backend nol-agents nol-frontend; do
    id="$(docker image inspect -f '{{.Id}}' "$img:laptop-pending")"
    if "${SSH[@]}" "docker image inspect $id" >/dev/null 2>&1; then
      log "  $img: 노트북에 이미 있음(${id:7:12})"
    else
      log "  $img: 보내는 중(${id:7:12})"
      docker save "$img:laptop-pending" | gzip -1 | "${SSH[@]}" 'gzip -dc | docker load' >/dev/null
    fi
    "${SSH[@]}" "docker tag $id $img:latest"
  done
  "${SSH[@]}" "mkdir -p ~/$RDIR/docker/backup ~/$RDIR/laptop-db-backup && rm -f ~/$RDIR/docker/backup/db-backup-*"
  rsync -a --delete --exclude backup/ --exclude compose/.env "$STAGE/docker/" "$REMOTE:$RDIR/docker/"
  rsync -a "$STAGE"/db-backup-*.sql.gz "$REMOTE:$RDIR/docker/backup/"
  rsync -a --chmod=F600 "$STAGE/.env" "$REMOTE:$RDIR/.env"

  # 노트북: 기존 DB 백업 → 내리기 → DB 볼륨 새로 → 올리기(빈 DB라 묶음 덤프로 복원)
  { "${SSH[@]}" bash -s <<EOF 2>&1 || true; } | sed 's/^/  [노트북] /' | tee -a "$LOG"
set -euo pipefail
cd ~/$RDIR
if docker ps --format '{{.Names}}' | grep -qx nol-db; then
  docker exec nol-db pg_dumpall -U postgres | gzip -1 > laptop-db-backup/before-\$(date +%y%m%d-%H%M).sql.gz
  ls -1t laptop-db-backup/before-*.sql.gz | tail -n +4 | xargs -r rm -f
  echo "기존 노트북 DB 백업 완료"
fi
./docker/stop.sh </dev/null >/dev/null 2>&1 || true
docker volume rm nol-db >/dev/null 2>&1 || true
./docker/start.sh </dev/null 2>&1 | grep -E '복원|DB|오류|실패|Error' || true
for i in \$(seq 1 60); do
  [[ "\$(docker inspect -f '{{.State.Health.Status}}' nol-web 2>/dev/null)" == healthy ]] && break; sleep 3
done
echo "health: \$(curl -s -m 5 127.0.0.1:8000/api/v1/health | head -c 120)"
echo "화면: \$(curl -s -o /dev/null -w '%{http_code}' -m 10 127.0.0.1:3000/)"
docker image prune -f >/dev/null 2>&1 || true
~/noldaga-tunnel/run.sh
sleep 3
echo "ngrok 주소(학원 IP로 접속): \$(curl -s -o /dev/null -w '%{http_code}' -m 15 -H 'ngrok-skip-browser-warning: 1' $URL/)"
EOF
  local web
  web="$("${SSH[@]}" "curl -s -o /dev/null -w '%{http_code}' -m 10 127.0.0.1:3000/" || true)"
  if [[ "$web" == 200 ]]; then
    echo "$(date '+%F %T') ← $(cat "$STAGE/pending")" > "$STAGE/last_ok"
    # 노트북 nol-status가 보여 줄 배포 버전 기록
    "${SSH[@]}" "echo '$(cat "$STAGE/pending") · 배포 $(date '+%m-%d %H:%M')' > $RDIR/DEPLOYED" || true
    # 노트북 점검 명령도 최신으로
    scp -q "$(dirname "$0")/nol-status" "$REMOTE:.local/bin/nol-status" 2>/dev/null || true
    rm -f "$STAGE/pending"
    log "배포 성공 → $URL"
  else
    touch "$STAGE/failed"
    log "배포 실패: 노트북 화면 응답 $web → 자동 재시도 멈춤(다시 하려면 인자 없이 실행), 로그 $LOG"; return 1
  fi
}

case "${1:-}" in
  --status)  status ;;
  --pending) [[ -f "$STAGE/pending" && ! -f "$STAGE/failed" ]] || exit 0; send ;;
  "")        rm -f "$STAGE/failed"; stage; send ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
