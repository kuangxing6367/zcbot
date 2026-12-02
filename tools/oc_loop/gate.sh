#!/usr/bin/env bash
# 门禁：ruff 两道 + pytest。
# 用法：bash tools/oc_loop/gate.sh <tag> [fast|full]
#   fast：ruff + 按改动推断的测试子集（缺省）
#   full：ruff + 全量测试
# 红的用例会单独复跑定位：单独两次都过 → 判 flake，整道门禁重跑一次；
# 单独复跑仍红 → 真红，交给调用方回滚。
set -u
cd /c/zc-repos/zcbot || exit 1
OUT=tools/oc_loop/out
TAG="${1:-manual}"
MODE="${2:-fast}"
mkdir -p "$OUT"

ruff check --isolated --select F821 . > "$OUT/$TAG.ruff_f821" 2>&1
R1=$?
ruff check --select UP009,I001,UP032,F541,PIE790,RET501,PLR1711,RUF022,FURB167,UP006,UP045,RUF100 . \
  > "$OUT/$TAG.ruff_sel" 2>&1
R2=$?

run_pytest() {
  if [ "$MODE" = "full" ]; then
    python -m pytest -q -x > "$OUT/$TAG.pytest" 2>&1
  else
    KW=$(python tools/oc_loop/gate_select.py 2>/dev/null)
    if [ -z "$KW" ]; then
      python -m pytest -q -x > "$OUT/$TAG.pytest" 2>&1
    else
      python -m pytest -q -x -k "$KW" > "$OUT/$TAG.pytest" 2>&1
    fi
  fi
}

run_pytest
R3=$?

if [ "$R3" -ne 0 ]; then
  # 并发跑测试时 _sec_dl_tmp.db 会被两个进程抢，导致这条用例假红。
  rm -f _sec_dl_tmp.db
  T=$(grep -E '^FAILED ' "$OUT/$TAG.pytest" | sed 's/^FAILED //; s/ - .*//' | head -1)
  if [ -n "$T" ]; then
    cp "$OUT/$TAG.pytest" "$OUT/$TAG.pytest.firstfail"
    : > "$OUT/$TAG.solo"
    if python -m pytest -q "$T" >> "$OUT/$TAG.solo" 2>&1 \
       && python -m pytest -q "$T" >> "$OUT/$TAG.solo" 2>&1; then
      echo "GATE-FLAKE $TAG: $T 单独复跑两次均通过，重跑整道门禁"
      run_pytest
      R3=$?
    else
      echo "GATE-REAL $TAG: $T 单独复跑仍失败"
    fi
  fi
fi

echo "GATE $TAG mode=$MODE r1=$R1 r2=$R2 pytest=$R3"
tail -2 "$OUT/$TAG.pytest" | sed 's/^/  pytest: /'
[ "$R1" -ne 0 ] && tail -5 "$OUT/$TAG.ruff_f821" | sed 's/^/  ruffF821: /'
[ "$R2" -ne 0 ] && tail -5 "$OUT/$TAG.ruff_sel" | sed 's/^/  ruffSel: /'

[ "$R1" -eq 0 ] && [ "$R2" -eq 0 ] && [ "$R3" -eq 0 ] && exit 0
exit 1
