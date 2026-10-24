#!/bin/bash
# 定时看护：每 15 分钟检查 A/B 批次进度，全部完成后自动评分并输出对比
cd /Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline
PY=/opt/homebrew/Caskroom/miniconda/base/envs/tableflow/bin/python
while true; do
    N=$(ls runs/ab-test/ours/records/*.json 2>/dev/null | wc -l | tr -d ' ')
    echo "[$(date '+%H:%M')] A/B 进度: $N/15" >> runs/ab-test/watch.log
    if [ "$N" -ge 15 ]; then
        echo "=== 完成，开始评分 ===" >> runs/ab-test/watch.log
        # 评分
        $PY dataspace_evaluation/evaluate.py --prediction-root runs/ab-test/ours/predictions --gold-root data/DataSpace-Benchmark/output --config-root data/DataSpace-Benchmark/evaluation/configs --output runs/ab-test/evaluation.json >> runs/ab-test/watch.log 2>&1
        # 与原版逐任务对比
        $PY - << 'PYEOF' >> runs/ab-test/watch.log 2>&1
import json
ev = json.load(open('runs/ab-test/evaluation.json'))
old = json.load(open('runs/main/evaluation_ours.json'))
cc = json.load(open('runs/main/evaluation_claude-code.json'))
ab_t = {t['task_id']: t for t in ev['tasks'] if t['task_id'] in {
    'task_10','task_24','task_35','task_23','task_58','task_259','task_86','task_87',
    'task_103','task_298','task_371','task_43','task_44','task_18','task_33'}}
old_t = {t['task_id']: t for t in old['tasks']}
cc_t = {t['task_id']: t for t in cc['tasks']}
fails = ['task_10','task_24','task_35','task_23','task_58','task_259','task_86','task_87']
passes = ['task_103','task_298','task_371','task_43','task_44']
near = ['task_18','task_33']
print("\n=== A/B 结果（契约环 vs 原版）===")
f_recovered = sum(1 for t in fails if ab_t.get(t, {}).get('passed'))
p_kept = sum(1 for t in passes if ab_t.get(t, {}).get('passed'))
n_gained = sum(1 for t in near if ab_t.get(t, {}).get('passed'))
print(f"独有失败 8 个 → 修复 {f_recovered}")
print(f"原通过 5 个 → 保持 {p_kept}（回归 {5-p_kept}）")
print(f"双失败近失 2 个 → 攻克 {n_gained}")
print(f"判定: {'✓ 通过（≥4修复且零回归）→ 放量' if f_recovered >= 4 and p_kept == 5 else '✗ 需迭代'}")
for t in fails:
    a, o = ab_t.get(t, {}).get('passed'), old_t[t]['passed']
    print(f"  {t}: 原{'对' if o else '错'}→新{'对' if a else '错'}")
PYEOF
        break
    fi
    sleep 900
done
