#!/usr/bin/env bash
# 五个前置修复任务，串行执行，每个都过门禁才提交。
set -u
cd /c/zc-repos/zcbot || exit 1
DIR=tools/oc_loop
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
MODELS="opencode/hy4-flash-free opencode/nemotron-3.5-lightning-free opencode/iceman-free"
STATE=$DIR/state
OUT=$DIR/out
LOG=$OUT/fix_loop.log
mkdir -p "$STATE" "$OUT"
LAST_GREEN=$STATE/last_green.txt
[ -f "$LAST_GREEN" ] || git rev-parse HEAD > "$LAST_GREEN"
STATUS=$STATE/fix_status.tsv
[ -f "$STATUS" ] || printf 'task\tresult\tr1\tr2\tpytest\n' > "$STATUS"

for n in 01 02 03 04 05 06 07; do
  TASK=$DIR/fix/fix_$n.md
  REPORT=$OUT/fix_$n.md
  if [ -f "$STATE/fix_done_$n" ]; then
    echo "[$(date +%H:%M)] fix_$n 已完成，跳过" >> "$LOG"
    continue
  fi

  git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
  git clean -fd framework core_plugins tests >/dev/null 2>&1
  rm -f "$REPORT"

  echo "=== $(date +%H:%M) fix_$n 开始 ===" >> "$LOG"
  for m in $MODELS; do
    for attempt in 1 2; do
      timeout 1500 "$OC" run --auto --model "$m" \
        "严格按 $TASK 和 tools/oc_loop/BRIEF.md 执行修复。只改产品代码和 tests/，禁止 git 操作、禁止改 VERSION、禁止改 tools/ 以外的说明文件。完成后把说明写到 $REPORT。" \
        >> "$LOG" 2>&1
      [ -s "$REPORT" ] && break 2
      echo "  $m attempt $attempt 未产出说明" >> "$LOG"
      tail -40 "$LOG" | grep -q "Free usage limit reached" && break
    done
  done

  if [ ! -s "$REPORT" ]; then
    printf 'fix_%s\tno_report\t-\t-\t-\n' "$n" >> "$STATUS"
    continue
  fi

  if git diff --quiet HEAD -- framework core_plugins tests && [ -z "$(git ls-files -o --exclude-standard framework core_plugins tests tests)" ]; then
    printf 'fix_%s\tno_change\t-\t-\t-\n' "$n" >> "$STATUS"
    touch "$STATE/fix_done_$n"
    continue
  fi

  bash "$DIR/gate.sh" "fix_$n" full >> "$LOG" 2>&1
  if [ $? -eq 0 ]; then
    git add -A framework core_plugins tests >/dev/null 2>&1
    git commit -q -m "fix(oc-loop): 前置修复 $n" >/dev/null 2>&1
    git rev-parse HEAD > "$LAST_GREEN"
    printf 'fix_%s\tgreen\t0\t0\tok\n' "$n" >> "$STATUS"
    touch "$STATE/fix_done_$n"
    echo "=== fix_$n 通过门禁，已提交 $(git rev-parse --short HEAD) ===" >> "$LOG"
  else
    git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
    git clean -fd framework core_plugins tests >/dev/null 2>&1
    printf 'fix_%s\tred\t-\t-\tfail\n' "$n" >> "$STATUS"
    echo "=== fix_$n 未过门禁，已回滚 ===" >> "$LOG"
  fi
done
echo "=== $(date +%H:%M) 前置修复结束 ===" >> "$LOG"
