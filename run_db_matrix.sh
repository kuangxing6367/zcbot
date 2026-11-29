#!/usr/bin/env bash
# 真实 MySQL / MariaDB 数据库层测试矩阵（与 tools/oc_queue/jobs/05_db_matrix.md 配套）。
#
#   bash run_db_matrix.sh [实例名...]     # 缺省四个全跑
#
# 只能同时起一个实例（机器内存有限）。每个实例结束后无论成败都 shutdown，
# 并确认端口已释放才进入下一个；Ctrl-C / 中途失败也由 trap 兜底清理。
# 结果摘要写到 tools/oc_queue/out/job_04.matrix.tsv。
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CTL="${DB_MATRIX_HOME:-/c/zc-repos/_dbmatrix}/dbctl.sh"
OUT="$REPO/tools/oc_queue/out/job_04.matrix.tsv"
LOG_DIR="$REPO/.db_matrix_logs"
mkdir -p "$(dirname "$OUT")" "$LOG_DIR"

instances=("$@")
if [ "${#instances[@]}" -eq 0 ]; then
  instances=(mysql57 mysql80 mysql84 mariadb114)
fi

current=''
serve_pid=''
cleanup() {
  if [ -n "$current" ]; then
    bash "$CTL" shutdown "$current" >/dev/null 2>&1 || true
  fi
  if [ -n "$serve_pid" ]; then
    kill "$serve_pid" >/dev/null 2>&1 || true
    wait "$serve_pid" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

printf 'name\tpassed\tfailed\telapsed\tstatus\n' > "$OUT"

for name in "${instances[@]}"; do
  current="$name"
  serve_pid=''
  started=$(date +%s)
  passed=0
  failed=0
  status='ok'
  log="$LOG_DIR/$name.log"

  if ! bash "$CTL" init "$name" > "$log" 2>&1; then
    status='init_failed'
  else
    bash "$CTL" serve "$name" >> "$log" 2>&1 &
    serve_pid=$!
    if ! bash "$CTL" ready "$name" 120; then
      status='start_timeout'
    else
      port="$(bash "$CTL" info "$name" | sed -n 's/^.*port=\([0-9]*\).*$/\1/p')"
      if [ -z "$port" ]; then
        status='no_port'
      else
        ( cd "$REPO" && ZC_DB_MATRIX=1 ZC_MYSQL_PORT="$port" \
            python -m pytest -q tests/db ) >> "$log" 2>&1
        rc=$?
        counts="$(python - "$log" <<'PY'
import re
import sys

with open(sys.argv[1], encoding='utf-8', errors='replace') as fh:
    text = fh.read()
passed = sum(int(x) for x in re.findall(r'(\d+)\s+passed', text))
failed = sum(int(x) for x in re.findall(r'(\d+)\s+failed', text))
errors = sum(int(x) for x in re.findall(r'(\d+)\s+error', text))
print(passed, failed + errors)
PY
)"
        passed="${counts%% *}"
        failed="${counts##* }"
        if [ "$rc" -ne 0 ] || [ "$failed" -ne 0 ]; then
          status='pytest_failed'
        fi
      fi
    fi

    bash "$CTL" shutdown "$name" >> "$log" 2>&1 || status="${status}+shutdown_failed"
    serve_pid=''
    # ready 返回非 0 说明端口确实已释放，可以安全起下一个实例。
    if bash "$CTL" ready "$name" 1 >/dev/null 2>&1; then
      status="${status}+port_busy"
    fi
  fi

  elapsed=$(( $(date +%s) - started ))
  printf '%s\t%s\t%s\t%ss\t%s\n' "$name" "$passed" "$failed" "$elapsed" "$status" >> "$OUT"
  echo "$name: $status (passed=$passed failed=$failed ${elapsed}s)"
  current=''
done
