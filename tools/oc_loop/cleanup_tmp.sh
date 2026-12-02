#!/usr/bin/env bash
# 清理 agent 在仓库根目录留下的临时脚本/日志。
# ruff 门禁扫全仓 `.`，这些未跟踪文件里的 import 顺序错误会让整轮修复假红。
# 只删根目录（不递归）中 git 未跟踪的 .py/.txt/.bat/.log，产品文件都在 git 里，安全。
set -u
cd /c/zc-repos/zcbot || exit 1
for f in *.py *.txt *.bat *.log; do
  [ -f "$f" ] || continue
  # git ls-files 能查到就是产品文件，跳过
  git ls-files --error-unmatch "$f" >/dev/null 2>&1 && continue
  rm -f "$f"
done
