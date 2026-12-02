#!/usr/bin/env bash
# oc-queue：按序号串行执行 jobs/*.md，每个 job 过全量门禁，绿则提交，红则整份回滚。
# 全部跑完后接着跑 64 轮审计循环（可用 QUEUE_CHAIN=0 关掉）。
#
# 用法：bash tools/oc_queue/run_queue.sh [起始序号] [结束序号]
# 断点续跑：已完成的 job 有 state/done_NN 标记，会被跳过。
set -u
cd /c/zc-repos/zcbot || exit 1
DIR=tools/oc_queue
LOOP=tools/oc_loop
OC="/c/Users/wb/AppData/Roaming/ai.opencode.desktop/cli/2.3.0-x64/opencode-cli.exe"
MODELS="opencode/hy4-flash-free opencode/nemotron-3.5-lightning-free opencode/iceman-free opencode/seaglass-alpha-free opencode/flint-40b-free"
STATE=$DIR/state
OUT=$DIR/out
LOG=$OUT/queue.log
mkdir -p "$STATE" "$OUT"

LAST_GREEN=$LOOP/state/last_green.txt
[ -f "$LAST_GREEN" ] || git rev-parse HEAD > "$LAST_GREEN"
STATUS=$STATE/jobs_status.tsv
[ -f "$STATUS" ] || printf 'job\ttitle\tgate\tcommit\n' > "$STATUS"
EXH=$LOOP/state/exhausted_models
touch "$EXH"

# 依次尝试未耗尽的模型；判定「有产出」= 说明文件非空。
run_oc() {
  local out=$1 prompt=$2 m t
  for m in $MODELS; do
    grep -qx "$m" "$EXH" && continue
    for t in 1 2; do
      echo "  attempt $t model=$m" >> "$LOG"
      timeout 1800 "$OC" run --auto --model "$m" "$prompt" >> "$LOG" 2>&1
      if [ -s "$out" ]; then
        echo "  model=$m 产出 $(wc -c < "$out") 字节" >> "$LOG"
        return 0
      fi
      if tail -60 "$LOG" | grep -q "Free usage limit reached"; then
        echo "$m" >> "$EXH"
        echo "  $m 额度耗尽，切换下一个模型" >> "$LOG"
        break
      fi
    done
  done
  return 1
}

START=${1:-1}
END=${2:-99}

# 基线自检：在红基线上跑功能任务毫无意义，失败会被误记到 job 头上。
# 先回到 last_green 并清掉上一轮被打断时留下的半成品，否则 preflight 检的是脏树。
git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
git clean -fd framework core_plugins tests docs >/dev/null 2>&1
echo "=== $(date +%m-%d\ %H:%M) queue preflight 基线全量 @ $(git rev-parse --short HEAD) ===" >> "$LOG"
if ! python -m pytest -q > "$OUT/preflight.pytest" 2>&1; then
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
    echo "=== preflight 基线红，终止。先修基线再跑队列：$OUT/preflight.pytest ===" >> "$LOG"
    exit 2
  fi
  echo "=== preflight 全量红但均为 flake，继续 ===" >> "$LOG"
fi
echo "=== preflight 基线绿 ===" >> "$LOG"

# 提交时排除 tools/ 与 data/：队列自己的状态、任务书、日志不该混进产品提交。
commit_job() {
  local i=$1 title=$2
  git add -A -- . ':(exclude)tools' ':(exclude)data' >/dev/null 2>&1
  local leaked
  leaked=$(git diff --cached --name-only | grep -c '^tools/' || true)
  if [ "$leaked" != "0" ]; then
    echo "=== job $i 暂存区混入 tools/，撤销暂存并放弃本轮 ===" >> "$LOG"
    git reset -q
    return 1
  fi
  if git diff --cached --quiet; then
    echo "=== job $i 无改动可提交 ===" >> "$LOG"
    return 2
  fi
  git commit -q -m "feat(oc-queue): job $i $title" || return 1
  return 0
}

for f in "$DIR"/jobs/*.md; do
  [ -f "$f" ] || continue
  base=$(basename "$f" .md)
  i=${base%%_*}
  [ $((10#$i)) -ge $((10#$START)) ] || continue
  [ $((10#$i)) -le $((10#$END)) ] || continue
  [ -f "$STATE/done_$i" ] && continue

  title=${base#*_}
  REPORT=$OUT/job_$i.md
  rm -f "$REPORT"

  git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
  git clean -fd framework core_plugins tests docs >/dev/null 2>&1
  # 注意：plugin.schema.json / llms.txt 是仓库跟踪文件，早先这里的 rm -f 会把它们删掉，
  # 导致 tests/test_create_plugin_scaffold.py::test_plugin_yaml_is_parseable_and_plugin_loads
  # 因找不到校验器而假红。产品文件一律不删，只还原到 HEAD。
  git checkout -- plugin.schema.json llms.txt 2>/dev/null || true

  echo "=== $(date +%m-%d\ %H:%M) job $i ($title) 开始 ===" >> "$LOG"
  if ! run_oc "$REPORT" "严格按 $f 和 $DIR/BRIEF.md 执行。只改产品代码、tests/、docs/ 与仓库根的新增文件，禁止 git 操作、禁止改 VERSION、禁止改 tools/ 下任何东西。完成后把说明写到 $REPORT。"; then
    printf '%s\t%s\tno_report\t-\n' "$i" "$title" >> "$STATUS"
    echo "=== job $i 始终无产出（模型全耗尽或全部失败），终止 ===" >> "$LOG"
    exit 3
  fi

  # 功能任务一律走全量门禁：新代码路径多，快速子集选不全。
  if bash "$LOOP/gate.sh" "job_$i" full >> "$LOG" 2>&1; then
    commit_job "$i" "$title"; RC=$?
    if [ "$RC" -eq 0 ]; then
      git rev-parse HEAD > "$LAST_GREEN"
      printf '%s\t%s\tgreen\t%s\n' "$i" "$title" "$(git rev-parse --short HEAD)" >> "$STATUS"
      echo "=== job $i 通过门禁 $(git rev-parse --short HEAD) ===" >> "$LOG"
      touch "$STATE/done_$i"
    elif [ "$RC" -eq 2 ]; then
      printf '%s\t%s\tnochange\t-\n' "$i" "$title" >> "$STATUS"
      echo "=== job $i 门禁绿但没有任何改动 ===" >> "$LOG"
      touch "$STATE/done_$i"
    else
      git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
      git clean -fd framework core_plugins tests docs >/dev/null 2>&1
      printf '%s\t%s\tnocommit\t-\n' "$i" "$title" >> "$STATUS"
      echo "=== job $i 门禁绿但提交失败 rc=$RC，已回滚 ===" >> "$LOG"
      touch "$STATE/done_$i"
    fi
  else
    git reset --hard "$(cat "$LAST_GREEN")" >/dev/null 2>&1
    git clean -fd framework core_plugins tests docs >/dev/null 2>&1
    printf '%s\t%s\tred\t-\n' "$i" "$title" >> "$STATUS"
    echo "=== job $i 未过门禁，已回滚（现场见 $OUT/job_$i.*） ===" >> "$LOG"
    touch "$STATE/done_$i"
  fi
done

echo "=== $(date +%m-%d\ %H:%M) queue 结束 ===" >> "$LOG"

if [ "${QUEUE_CHAIN:-1}" = "1" ]; then
  echo "=== $(date +%m-%d\ %H:%M) 转交 64 轮循环 ===" >> "$LOG"
  bash "$LOOP/drive_rounds.sh" 23 64 >> "$LOG" 2>&1
  echo "=== $(date +%m-%d\ %H:%M) 64 轮循环退出 code=$? ===" >> "$LOG"
fi
