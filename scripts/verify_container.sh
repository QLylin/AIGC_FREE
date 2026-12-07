#!/usr/bin/env bash
# 容器化部署冒烟验证：迁移是否真建表、鉴权是否真拦截、AI 标识字体是否可用。
# 不调用任何付费 AI 接口。
#
# 注意：脚本会 `docker compose up` 起服务并使用仓库的数据卷，结束时只停容器、不删卷。
set -euo pipefail

cd "$(dirname "$0")/.."

fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() {
    docker rm -f aigc-verify-api >/dev/null 2>&1 || true
    docker compose down >/dev/null 2>&1 || true
}
trap cleanup EXIT

IMAGE="${IMAGE_TAG:-aigc-free:verify}"

echo "== 1. 镜像内字体与迁移脚本 =="
docker run --rm "$IMAGE" bash -lc '
  set -e
  test -f /app/alembic.ini
  test -d /app/migrations/versions
  ls /app/migrations/versions/*.py >/dev/null
  # 必须用 fc-match 解析出真实字体文件：只装 fontconfig 而没有 CJK 字体时，
  # drawtext 会静默画成方框/空白，光看退出码会误判为通过。
  FONT=$(fc-match -f "%{file}" "Noto Sans CJK SC")
  echo "font=$FONT"
  test -f "$FONT" || { echo "缺少中文字体"; exit 1; }
  ffmpeg -v error -f lavfi -i color=c=black:s=320x180:d=1 \
    -vf "drawtext=fontfile=$FONT:text=AI生成:fontsize=24:fontcolor=white:x=10:y=10:box=1:boxcolor=black@0.45" \
    -frames:v 1 -y /tmp/label.png
  test -s /tmp/label.png
  # 纯黑 320x180 PNG 通常不到 1KB；能画出字必然明显更大
  SIZE=$(stat -c %s /tmp/label.png)
  echo "label.png=${SIZE}B"
  test "$SIZE" -gt 1500 || { echo "标识图过小，疑似未渲染出字形"; exit 1; }
  echo "字体与标识渲染 OK"
'

echo "== 2. 拉起 postgres / redis / migrate =="
docker compose up -d postgres redis migrate
state=""
for _ in $(seq 1 90); do
  state=$(docker compose ps -a --format '{{.Service}} {{.State}}' | awk '$1=="migrate"{print $2}')
  [[ "$state" == "exited" ]] && break
  sleep 2
done
[[ "$state" == "exited" ]] || fail "migrate 未在预期时间内结束（state=$state）"

code=$(docker compose ps -a --format '{{.Service}} {{.ExitCode}}' | awk '$1=="migrate"{print $2}')
[[ "$code" == "0" ]] || { docker compose logs migrate; fail "migrate 退出码 $code"; }

echo "== 3. 校验表与列 =="
tables=$(docker compose exec -T postgres psql -U postgres -d aigc -Atc \
  "select count(*) from information_schema.tables where table_schema='public' and table_name='video_projects'")
[[ "$tables" == "1" ]] || fail "video_projects 表不存在"
has_owner=$(docker compose exec -T postgres psql -U postgres -d aigc -Atc \
  "select count(*) from information_schema.columns where table_name='video_projects' and column_name='owner_id'")
[[ "$has_owner" == "1" ]] || fail "owner_id 列不存在（迁移 0002 未生效）"
echo "alembic: $(docker compose run --rm migrate alembic current 2>/dev/null | tail -1)"

echo "== 4. api 鉴权验证（临时注入 API_KEYS） =="
docker rm -f aigc-verify-api >/dev/null 2>&1 || true
docker compose run -d --name aigc-verify-api -p 127.0.0.1:18000:8000 \
  -e API_KEYS=verify-key api >/dev/null

ready=0
for _ in $(seq 1 60); do
  if python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:18000/health', timeout=2)" 2>/dev/null; then
    ready=1; break
  fi
  sleep 2
done
[[ "$ready" == "1" ]] || { docker logs aigc-verify-api; fail "api 未就绪"; }

python - <<'PY'
import json
import urllib.error
import urllib.request


def call(path: str, key: str | None = None) -> tuple[int, str]:
    req = urllib.request.Request("http://127.0.0.1:18000" + path)
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode()[:120]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()[:120]


status_health, _ = call("/health")
status_anon, _ = call("/api/v1/videos")
status_key, body = call("/api/v1/videos", "verify-key")
status_bad, _ = call("/api/v1/videos", "wrong-key")

print(json.dumps({
    "health": status_health,
    "list_without_key": status_anon,
    "list_with_key": status_key,
    "list_with_wrong_key": status_bad,
}, ensure_ascii=False))

assert status_health == 200, "健康检查不可用"
assert status_anon == 401, f"无密钥竟然放行：{status_anon}"
assert status_bad == 401, f"错误密钥竟然放行：{status_bad}"
assert status_key == 200, f"正确密钥被拒：{status_key} {body}"
PY

echo "ALL OK"
