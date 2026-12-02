#!/usr/bin/env bash
# 重做被回滚轮次的修复：findings/fix 说明都在，跳过审计直接按 fix 说明实施。
# 用法：bash tools/oc_loop/replay_fixes.sh 32 33 34 ...
# 断点续跑：成功或 definitive 失败的轮次会 touch done_NN，重跑自动跳过。
set -u
cd /c/zc-repos/zcbot || exit 1
DIR=tools/oc_loop
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
# opencode 免费额度按出口 IP 分流；走 82 节点换出口。OC_PROXY="" 可关掉。
OC_PROXY="${OC_PROXY:-http://127.0.0.1:7892}"
MODELS="opencode/hy4-flash-free opencode/nemotron-3.5-lightning-free opencode/iceman-free opencode/seaglass-alpha-free opencode/flint-40b-free"
STATE=$DIR/state
OUT=$DIR/out
LOG=$OUT/rounds.log
LAST_GREEN=$STATE/last_green.txt
STATUS=$STATE/rounds_status.tsv
EXH=$STATE/exhausted_models
mkdir -p "$STATE" "$OUT"
touch "$EXH"

cleanup_tmp() {
  bash "$DIR/cleanup_tmp.sh"
}

run_oc() {
  local out=$1 prompt=$2 m t
  for m in $MODELS; do
    grep -qx "$m" "$EXH" && continue
    for t in 1 2; do
      echo "  replay attempt $t model=$m" >> "$LOG"
      if [ -n "$OC_PROXY" ]; then
        HTTPS_PROXY="$OC_PROXY" HTTP_PROXY="$OC_PROXY" timeout 1200 "$OC" run --auto --model "$m" "$prompt" >> "$LOG" 2>&1
      else
        timeout 1200 "$OC" run --auto --model "$m" "$prompt" >> "$LOG" 2>&1
      fi
      if [ -s "$out" ]; then
        echo "  replay model=$m" >> "$LOG"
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

for i in "$@"; do
  i=$(printf '%02d' "$((10#$i))")
  TASK=$DIR/tasks/round_$i.md
  F=$OUT/round_$i.findings.md
  FX=$OUT/round_$i.replay.md
  [ -f "$F" ] || { echo "round $i 无 findings，跳过"; continue; }
  [ -f "$STATE/done_$i" ] && { echo "round $i 已完成，跳过"; continue; }

  git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
  git clean -fd framework core_plugins tests >/dev/null 2>&1
  cleanup_tmp
  rm -f "$FX"

  echo "=== $(date +%m-%d\ %H:%M) replay round $i 修复开始 ===" >> "$LOG"
  if ! run_oc "$FX" "严格按 $F 和 $DIR/BRIEF.md 实施修复，只读 $TASK 作为背景。只修报告里标为 P0/P1 的条目，每条配一条能失败的测试。不许 git 操作、不许改 VERSION、不许改 tools/、不许在仓库根创建任何临时脚本。把修复说明写到 $FX。"; then
    printf '%s\treplay_no_report\t-\t-\t-\n' "$i" >> "$STATUS"
    echo "=== replay round $i 修复无产出（模型全耗尽），终止 ===" >> "$LOG"
    exit 3
  fi

  cleanup_tmp
  GATE_MODE=fast
  [ $((10#$i % 8)) -eq 0 ] && GATE_MODE=full
  if bash "$DIR/gate.sh" "replay_$i" "$GATE_MODE" >> "$LOG" 2>&1; then
    git add -A framework core_plugins tests >/dev/null 2>&1
    if git diff --cached --quiet; then
      printf '%s\treplay_nochange\t-\t-\t-\n' "$i" >> "$STATUS"
      echo "=== replay round $i 门禁绿但无改动 ===" >> "$LOG"
    else
      git commit -q -m "fix(oc-loop): round $i 审计修复（重做）" >/dev/null 2>&1
      git rev-parse HEAD > "$LAST_GREEN"
      printf '%s\tok\tapplied\tgreen\t%s\n' "$i" "$(git rev-parse --short HEAD)" >> "$STATUS"
      echo "=== replay round $i 通过门禁 $(git rev-parse --short HEAD) ===" >> "$LOG"
    fi
  else
    git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
    git clean -fd framework core_plugins tests >/dev/null 2>&1
    printf '%s\treplay_red\t-\t-\t-\n' "$i" >> "$STATUS"
    echo "=== replay round $i 未过门禁，已回滚 ===" >> "$LOG"
  fi
  cleanup_tmp
  touch "$STATE/done_$i"
done
echo "=== $(date +%m-%d\ %H:%M) replay 结束 ===" >> "$LOG"
