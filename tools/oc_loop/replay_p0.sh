#!/usr/bin/env bash
# 对已被回滚的轮次重放：只修该轮 findings 里的 P0，P1/P2 一律不碰。
# 用法：bash tools/oc_loop/replay_p0.sh [起始轮] [结束轮]
set -u
cd /c/zc-repos/zcbot || exit 1
DIR=tools/oc_loop
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
MODEL="opencode/big-pickle"
STATE=$DIR/state
OUT=$DIR/out
LOG=$OUT/replay.log
LAST_GREEN=$STATE/last_green.txt
mkdir -p "$STATE" "$OUT"

START=${1:-01}
END=${2:-64}

for i in $(seq -w "$START" "$END"); do
  F=$OUT/round_$i.findings.md
  [ -f "$STATE/replay_done_$i" ] && continue
  [ -s "$F" ] || continue
  grep -qE '^## \[P0\]' "$F" || continue
  if ! grep -qE "^$i	.*reverted" "$STATE/rounds_status.tsv" 2>/dev/null; then
    continue
  fi

  FX=$OUT/round_$i.p0fix.md
  rm -f "$FX"
  git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
  git clean -fd framework core_plugins tests >/dev/null 2>&1
  echo "=== $(date +%m-%d\ %H:%M) round $i 只补 P0 ===" >> "$LOG"

  ok=0
  for attempt in 1 2; do
    timeout 1500 "$OC" run --auto --model "$MODEL" \
      "读 $F 与 tools/oc_loop/BRIEF.md。只修其中标为 P0 的条目，P1/P2 一律不动，不要顺手改。每条 P0 配一条能失败的测试，改动尽量小。不许 git 操作、不许改 VERSION、不许改 tools/。说明写到 $FX。" >> "$LOG" 2>&1
    [ -s "$FX" ] && { ok=1; break; }
  done
  [ "$ok" -eq 0 ] && { echo "round $i 无说明产出，跳过" >> "$LOG"; continue; }

  if bash "$DIR/gate.sh" "round_${i}_p0" full >> "$LOG" 2>&1; then
    git add -A framework core_plugins tests >/dev/null 2>&1
    git commit -q -m "fix(oc-loop): round $i 仅补 P0" >/dev/null 2>&1
    git rev-parse HEAD > "$LAST_GREEN"
    printf '%s\tp0_green\t%s\n' "$i" "$(git rev-parse --short HEAD)" >> "$STATE/replay_status.tsv"
    echo "=== round $i P0 已提交 ===" >> "$LOG"
  else
    git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
    git clean -fd framework core_plugins tests >/dev/null 2>&1
    printf '%s\tp0_red\t-\n' "$i" >> "$STATE/replay_status.tsv"
    echo "=== round $i P0 仍未过门禁 ===" >> "$LOG"
  fi
  touch "$STATE/replay_done_$i"
done
