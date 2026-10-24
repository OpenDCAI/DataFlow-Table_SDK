#!/bin/zsh
# 每 10 分钟驱动一次 loop_monitor.py；已运行则跳过（防重入）
PY=/opt/homebrew/Caskroom/miniconda/base/envs/tableflow/bin/python
MON=/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline/loop_monitor.py
while true; do
    if ! pgrep -f "loop_monitor.py" > /dev/null; then
        $PY "$MON" >> /Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline/runs/loop.log 2>&1
    fi
    sleep 600
done
