#!/usr/bin/env bash
# LangBot 架构对比：串行 6 轮（上一轮产出后才开下一轮）
# 用法：bash zcbot/tools/langbot_compare/run_rounds.sh
set -u

cd /c/zc-repos || exit 1
DIR="zcbot/tools/langbot_compare"
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
LOG="$DIR/run.log"
MODEL="opencode/big-pickle"
MAX_TRY=4
ROUND_TIMEOUT=600

echo "=== LangBot 对比开始 $(date) ===" >> "$LOG"

for i in 01 02 03 04 05 06; do
  OUT="$DIR/round_${i}.md"
  [ "$i" = "06" ] && OUT="$DIR/REPORT.md"

  if [ -s "$OUT" ]; then
    echo "[$(date +%H:%M:%S)] 第 $i 轮已有产出，跳过" >> "$LOG"
    continue
  fi

  ok=0
  for attempt in $(seq 1 "$MAX_TRY"); do
    echo "[$(date +%H:%M:%S)] 第 $i 轮 attempt $attempt 开始" >> "$LOG"
    timeout "$ROUND_TIMEOUT" "$OC" run --auto --model "$MODEL" \
      "只读 $DIR/BRIEF.md 和 $DIR/task_${i}.md 里点名的文件，按 BRIEF.md 的规则和结构执行。产出写到 $OUT。不要碰任何产品代码，不要 git 操作。" \
      >> "$LOG" 2>&1
    if [ -s "$OUT" ]; then
      echo "[$(date +%H:%M:%S)] 第 $i 轮完成 ($(wc -c < "$OUT") 字节)" >> "$LOG"
      ok=1
      break
    fi
    echo "[$(date +%H:%M:%S)] 第 $i 轮 attempt $attempt 未产出，重试" >> "$LOG"
  done

  if [ "$ok" -eq 0 ]; then
    echo "[$(date +%H:%M:%S)] 第 $i 轮失败（$MAX_TRY 次均未产出）" >> "$LOG"
  fi
done

echo "=== 对比结束 $(date) ===" >> "$LOG"
