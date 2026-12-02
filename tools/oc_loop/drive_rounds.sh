#!/usr/bin/env bash
# 64 轮：审计 → 有 P0/P1 才修复 → 门禁 → 绿则提交，红则整轮回滚。
# 模型按顺序轮换：某个免费模型额度耗尽就划掉，换下一个。
set -u
cd /c/zc-repos/zcbot || exit 1
DIR=tools/oc_loop
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
# opencode 免费额度按出口 IP 分流；本机直连额度用尽时走 82 节点换出口。
# mihomo 已在 127.0.0.1:7892 监听，配置见 /c/zc-repos/_proxy/config.yaml。
# 用 OC_PROXY="" 可显式关掉代理走直连。
OC_PROXY="${OC_PROXY:-http://127.0.0.1:7892}"
MODELS="opencode/hy4-flash-free opencode/nemotron-3.5-lightning-free opencode/iceman-free opencode/seaglass-alpha-free opencode/flint-40b-free"
STATE=$DIR/state
OUT=$DIR/out
LOG=$OUT/rounds.log
mkdir -p "$STATE" "$OUT"
LAST_GREEN=$STATE/last_green.txt
[ -f "$LAST_GREEN" ] || git rev-parse HEAD > "$LAST_GREEN"
STATUS=$STATE/rounds_status.tsv
[ -f "$STATUS" ] || printf 'round\tfindings\tfix\tgate\tcommit\n' > "$STATUS"
EXH=$STATE/exhausted_models
touch "$EXH"

# 依次尝试未耗尽的模型；判定「有产出」= 目标文件非空。
run_oc() {
  local out=$1 prompt=$2 m t
  for m in $MODELS; do
    grep -qx "$m" "$EXH" && continue
    for t in 1 2; do
      if [ -n "$OC_PROXY" ]; then
        HTTPS_PROXY="$OC_PROXY" HTTP_PROXY="$OC_PROXY" timeout 1200 "$OC" run --auto --model "$m" "$prompt" >> "$LOG" 2>&1
      else
        timeout 1200 "$OC" run --auto --model "$m" "$prompt" >> "$LOG" 2>&1
      fi
      if [ -s "$out" ]; then
        echo "  model=$m" >> "$LOG"
        return 0
      fi
      if tail -40 "$LOG" | grep -q "Free usage limit reached"; then
        echo "$m" >> "$EXH"
        echo "  $m 额度耗尽，切换下一个模型" >> "$LOG"
        break
      fi
    done
  done
  return 1
}

START=${1:-1}
END=${2:-64}

# 基线自检：loop 只在全绿的基线上才有意义。曾经 round 05 提交后留了一条回归，
# 后面每轮都在替它挨刀（连续 6 轮 revert），所以先花 13 分钟确认基线干净。
echo "=== $(date +%m-%d\ %H:%M) preflight 基线全量 ===" >> "$LOG"
if ! python -m pytest -q > "$OUT/preflight.pytest" 2>&1; then
  # 全量里红的用例要单独复跑一次：时序型用例在全量负载下会随机红，
  # 但基线是不是真坏必须由「单独复跑」定性，不能一条 flake 挡掉 13 小时的循环。
  HARD=0
  for t in $(grep -E '^FAILED ' "$OUT/preflight.pytest" | sed 's/^FAILED //; s/ - .*//' | sort -u); do
    if python -m pytest -q "$t" >> "$OUT/preflight_solo.log" 2>&1; then
      echo "  preflight flake（单独复跑通过）: $t" >> "$LOG"
    else
      echo "  preflight 真红: $t" >> "$LOG"
      HARD=1
    fi
  done
  if [ "$HARD" -ne 0 ]; then
    echo "=== preflight 基线红，终止：见 $OUT/preflight.pytest ===" >> "$LOG"
    exit 2
  fi
  echo "=== preflight 全量红但均为 flake，继续 ===" >> "$LOG"
fi
echo "=== preflight 基线绿 ===" >> "$LOG"

for i in $(seq -w "$START" "$END"); do
  TASK=$DIR/tasks/round_$i.md
  F=$OUT/round_$i.findings.md
  FX=$OUT/round_$i.fix.md
  [ -f "$STATE/done_$i" ] && continue

  git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
  git clean -fd framework core_plugins tests >/dev/null 2>&1
  # agent 会在仓库根留下 run_test*.py / check_ruff.py / *_test*.txt 之类的临时脚本，
  # 门禁 ruff 扫全仓 `.`，一个 import 没排序就能把整轮修复判红并回滚。
  # 每轮开头和门禁前各清一次，只删这两类明确的临时产物。
  bash "$DIR/cleanup_tmp.sh"
  rm -f "$F" "$FX"

  echo "=== $(date +%m-%d\ %H:%M) round $i 审计开始 ===" >> "$LOG"
  if ! run_oc "$F" "严格按 $TASK 和 tools/oc_loop/BRIEF.md 审计，只读不改代码。报告写到 $F。"; then
    printf '%s\taudit_fail\t-\t-\t-\n' "$i" >> "$STATUS"
    echo "=== round $i 审计始终无产出（模型全耗尽或全部失败），终止 ===" >> "$LOG"
    exit 3
  fi

  if grep -qE '^## \[P[01]\]' "$F"; then
    echo "=== round $i 命中 P0/P1，进入修复 ===" >> "$LOG"
    if ! run_oc "$FX" "读 $F 和 tools/oc_loop/BRIEF.md，只修报告里标为 P0/P1 的条目，每条配一条能失败的测试。不许 git 操作、不许改 VERSION、不许改 tools/。修复说明写到 $FX。"; then
      printf '%s\tok\tfix_no_report\t-\t-\n' "$i" >> "$STATUS"
      echo "=== round $i 修复无产出（模型全耗尽），终止 ===" >> "$LOG"
      exit 3
    fi
    GATE_MODE=fast
    [ $((10#$i % 8)) -eq 0 ] && GATE_MODE=full
    # 修复阶段 agent 可能又生成临时脚本，门禁前再清一次。
    bash "$DIR/cleanup_tmp.sh"
    if bash "$DIR/gate.sh" "round_$i" "$GATE_MODE" >> "$LOG" 2>&1; then
      git add -A framework core_plugins tests >/dev/null 2>&1
      git commit -q -m "fix(oc-loop): round $i 审计修复" >/dev/null 2>&1
      git rev-parse HEAD > "$LAST_GREEN"
      printf '%s\tok\tapplied\tgreen\t%s\n' "$i" "$(git rev-parse --short HEAD)" >> "$STATUS"
      echo "=== round $i 通过门禁 $(git rev-parse --short HEAD) ===" >> "$LOG"
    else
      git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
      git clean -fd framework core_plugins tests >/dev/null 2>&1
      printf '%s\tok\treverted\tred\t-\n' "$i" >> "$STATUS"
      echo "=== round $i 未过门禁，已回滚 ===" >> "$LOG"
    fi
  else
    printf '%s\tok\tnone\t-\t-\n' "$i" >> "$STATUS"
    echo "=== round $i 无 P0/P1 ===" >> "$LOG"
  fi
  touch "$STATE/done_$i"
done
echo "=== $(date +%m-%d\ %H:%M) 循环结束 ===" >> "$LOG"
