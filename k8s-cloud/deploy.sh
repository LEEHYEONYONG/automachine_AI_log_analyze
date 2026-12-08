#!/usr/bin/env bash
# 서버(hyeonyong-k3s) 배포 — WSL 의 이 저장소 폴더에서 실행
#   bash k8s-cloud/deploy.sh                  이미지 빌드 → ghcr.io 푸시 → 비밀값(없을 때만) → 적용 → 매뉴얼 임베딩
#   bash k8s-cloud/deploy.sh runs <런ID>...   PC 의 logs/·ground_truth/ 런을 서버로 올리고 DB 에 적재
#                                             (올린 런은 ConfigMap imported-runs 에 적혀 매일 정리에서 빠진다)
# 이미지 태그는 kustomization.yaml 의 newTag 하나로 정한다 (바꾸면 새 버전). 서버는 Windows ssh 로 접속(Cloudflare Access).
# 비밀값은 명령줄이 아니라 표준 입력으로 보낸다. DB 비밀번호는 서버용으로 새로 만든다 (PC .env 와 다름).
set -euo pipefail
cd "$(dirname "$0")/.."

SSH="ssh.exe -o BatchMode=yes hyeonyong-k3s"
NS=automachine
REG=ghcr.io/leehyeonyong
TAG=$(sed -n 's/.*newTag: "\([^"]*\)".*/\1/p' k8s-cloud/kustomization.yaml | head -1)
[ -n "$TAG" ] || { echo "kustomization.yaml 에서 newTag 를 못 찾음"; exit 1; }

if [ "${1:-}" = runs ]; then
  shift
  [ $# -gt 0 ] || { echo "사용법: bash k8s-cloud/deploy.sh runs <런ID>..."; exit 2; }
  for r in "$@"; do
    [[ "$r" =~ ^[0-9]{8}_[0-9]{4}_[0-9a-f]{6}$ ]] || { echo "런 ID 형식이 아님: $r"; exit 2; }
    [ -d "logs/$r" ] || { echo "logs/$r 없음"; exit 2; }
  done
  gts=(); for r in "$@"; do [ -d "ground_truth/$r" ] && gts+=("ground_truth/$r"); done
  echo "올리기: $# 런 ($(du -sch "${@/#/logs/}" | tail -1 | cut -f1))"
  # 시뮬레이터 파드가 logs·ground_truth 볼륨을 쓰기로 붙이고 있다 → 그 안에 푼다
  tar -cf - "${@/#/logs/}" "${gts[@]}" | $SSH "kubectl -n $NS exec -i deploy/sim -- tar -xf - -C /app"
  # 정리 작업에서 빼기: 이미 있는 목록 + 새 런
  { $SSH "kubectl -n $NS get configmap imported-runs -o jsonpath='{.data.runs}'" 2>/dev/null || true; printf '%s\n' "$@"; } \
    | grep -E '^[0-9]{8}_[0-9]{4}_[0-9a-f]{6}$' | sort -u \
    | $SSH "kubectl -n $NS create configmap imported-runs --from-file=runs=/dev/stdin --dry-run=client -o yaml | kubectl apply -f -" >/dev/null
  # DB 적재 (analysis 파드 안에서. logs 는 읽기 전용으로 붙어 있다)
  $SSH "kubectl -n $NS exec deploy/analysis -- python -m app.ingest $*"
  echo "완료: $# 런"
  exit 0
fi

# 1) 이미지
docker build -q -t $REG/automachine-sim:$TAG .
docker build -q -t $REG/automachine-analysis:$TAG analysis
docker build -q -t $REG/automachine-web:$TAG -f web/Dockerfile.prod web
docker build -q -t $REG/automachine-ops:$TAG ops
for name in sim analysis web ops; do docker push -q $REG/automachine-$name:$TAG; done

# 2) 비밀값과 ConfigMap (없을 때만 만들고, 있으면 그대로 둔다)
$SSH "kubectl create namespace $NS --dry-run=client -o yaml | kubectl apply -f -" >/dev/null
$SSH "set -e
  if ! kubectl -n $NS get secret db-credentials >/dev/null 2>&1; then
    kubectl -n $NS create secret generic db-credentials --from-literal=DB_USER=automachine \
      --from-literal=DB_PASS=\$(openssl rand -hex 24) --from-literal=DB_NAME=automachine
  fi
  kubectl -n $NS get secret ops-token >/dev/null 2>&1 || kubectl -n $NS create secret generic ops-token --from-literal=token=\$(openssl rand -hex 16)
  kubectl -n $NS get secret ops-db    >/dev/null 2>&1 || kubectl -n $NS create secret generic ops-db --from-literal=password=\$(openssl rand -hex 16)
  for s in ghcr-pull r2-backup; do
    kubectl -n $NS get secret \$s >/dev/null 2>&1 || kubectl -n codequest get secret \$s -o json \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); m=d[\"metadata\"]; d[\"metadata\"]={\"name\":m[\"name\"],\"namespace\":\"$NS\"}; print(json.dumps(d))' \
      | kubectl apply -f -
  done
  kubectl -n $NS get configmap imported-runs >/dev/null 2>&1 || kubectl -n $NS create configmap imported-runs --from-literal=runs=
  kubectl -n $NS get secret bedrock >/dev/null 2>&1 || echo 'WARNING: Secret bedrock 없음 → AI 설명·매뉴얼 검색이 안 됨'"
kubectl -n $NS create configmap db-init --from-file=db/init --dry-run=client -o yaml | $SSH "kubectl apply -f -" >/dev/null

# 3) 적용. set -e: ssh 는 마지막 명령의 결과만 돌려주므로 중간 실패에서 멈추게
kubectl kustomize k8s-cloud | $SSH "kubectl apply -f -"
$SSH "set -e
  kubectl -n $NS annotate deploy sim analysis web ops watch kubernetes.io/change-cause=$TAG --overwrite >/dev/null
  kubectl -n $NS rollout status statefulset/db --timeout=300s
  for d in sim analysis web ops watch; do kubectl -n $NS rollout status deploy/\$d --timeout=300s; done"
# 운영 화면의 DB 읽기 계정 (크기·연결 수만 본다). 비밀번호는 hex 라 SQL 따옴표 안에서 안전
OPS_DB_PASS=$($SSH "kubectl -n $NS get secret ops-db -o jsonpath='{.data.password}'" | base64 -d)
$SSH "kubectl -n $NS exec -i db-0 -- sh -c 'psql -q -v ON_ERROR_STOP=1 -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\"'" <<SQL
SELECT 'CREATE ROLE ops_reader LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ops_reader') \gexec
ALTER ROLE ops_reader PASSWORD '$OPS_DB_PASS';
SQL
# 관리 주소: Cloudflare Access 가 로그인 화면으로 돌려보낼 때만 연결 (Access 는 Cloudflare 쪽이라 연결 전에도 확인된다)
ADMIN=https://automachine-admin.hyeonyong.com/
if curl -s -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 15 "$ADMIN" | grep -qE '^302 https://[a-z0-9-]+\.cloudflareaccess\.com/'; then
  $SSH "kubectl apply -f -" < k8s-cloud/ingress-admin.yaml
else
  $SSH "kubectl -n $NS delete ingress automachine-admin --ignore-not-found"
  echo "WARNING: $ADMIN 에 Cloudflare Access 가 없어 관리 주소(운영 탭)를 연결하지 않음. Access 앱을 만든 뒤 다시 배포"
fi
# 4) 매뉴얼 임베딩 (Bedrock Titan). 키가 아직 없으면 나중에: kubectl -n automachine exec deploy/analysis -- python -m app.manual
$SSH "kubectl -n $NS exec deploy/analysis -- python -m app.manual" \
  || echo "매뉴얼을 못 넣음 (Secret bedrock 확인). 나중에: kubectl -n $NS exec deploy/analysis -- python -m app.manual"
echo "완료: https://automachine.hyeonyong.com  (운영: https://automachine-admin.hyeonyong.com)"
