# Stage 6 Grouped Split Summary

Dataset: `RITBench_sample`
Tasks: `90`
Groups: `90`
Splits: `{'dev': 18, 'test': 18, 'train': 54}`
Folds: `{'0': 12, '1': 20, '2': 18, '3': 21, '4': 19}`

## Operator Families

- `aggregation+fallback+filter+join+numeric+pivot+sort`: 1
- `aggregation+fallback+filter+join+numeric+pivot+sort+string`: 2
- `aggregation+fallback+filter+join+numeric+sort`: 1
- `aggregation+fallback+filter+join+numeric+sort+string`: 6
- `aggregation+fallback+filter+join+pivot`: 1
- `aggregation+fallback+filter+join+pivot+sort`: 3
- `aggregation+fallback+filter+join+pivot+sort+string`: 2
- `aggregation+fallback+filter+join+sort`: 2
- `aggregation+fallback+filter+join+sort+string`: 4
- `aggregation+fallback+join+numeric`: 2
- `aggregation+fallback+join+numeric+pivot+sort`: 1
- `aggregation+fallback+join+numeric+pivot+sort+string`: 2
- `aggregation+fallback+join+numeric+sort`: 1
- `aggregation+fallback+join+numeric+sort+string`: 2
- `aggregation+fallback+join+numeric+string`: 1
- `aggregation+fallback+join+pivot+sort`: 1
- `aggregation+fallback+join+pivot+sort+string`: 1
- `aggregation+fallback+join+sort`: 1
- `aggregation+fallback+join+sort+string`: 3
- `aggregation+fallback+join+string`: 1
- `aggregation+fallback+numeric+pivot+sort+string`: 1
- `aggregation+filter+join+numeric+pivot`: 1
- `aggregation+filter+join+numeric+pivot+sort`: 2
- `aggregation+filter+join+numeric+pivot+sort+string`: 1
- `aggregation+filter+join+numeric+sort`: 6
- `aggregation+filter+join+numeric+sort+string`: 2
- `aggregation+filter+join+pivot+sort`: 1
- `aggregation+filter+join+pivot+sort+string`: 4
- `aggregation+filter+join+pivot+string`: 1
- `aggregation+filter+join+sort`: 3
- `aggregation+filter+join+sort+string`: 4
- `aggregation+join+numeric+pivot`: 1
- `aggregation+join+numeric+sort+string`: 2
- `aggregation+join+pivot+sort+string`: 1
- `aggregation+join+sort`: 3
- `aggregation+pivot+sort+string`: 1
- `fallback+filter+join+numeric+sort`: 2
- `fallback+filter+join+numeric+sort+string`: 2
- `fallback+filter+join+sort`: 2
- `fallback+filter+join+sort+string`: 5
- `fallback+join+numeric+sort`: 1
- `fallback+join+sort+string`: 1
- `filter+join+numeric+sort+string`: 1
- `filter+join+sort`: 2
- `filter+join+sort+string`: 1
- `join+sort+string`: 1

## Leakage Warnings

- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+filter+join+numeric+sort+string|multi_table|unknown', 'folds': [0, 1, 2, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+filter+join+pivot+sort|multi_table|unknown', 'folds': [1, 3]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+filter+join+sort+string|multi_table|unknown', 'folds': [3, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+join+numeric+pivot+sort+string|multi_table|unknown', 'folds': [3, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+join+numeric+sort+string|multi_table|unknown', 'folds': [0, 3]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+join+numeric|multi_table|unknown', 'folds': [0, 2]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+fallback+join+sort+string|multi_table|medium', 'folds': [2, 3]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+filter+join+numeric+pivot+sort|multi_table|unknown', 'folds': [1, 3]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+filter+join+numeric+sort|multi_table|unknown', 'folds': [0, 1, 2, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+filter+join+pivot+sort+string|multi_table|unknown', 'folds': [2, 3, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+filter+join+sort+string|multi_table|unknown', 'folds': [2, 3]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+join+numeric+sort+string|multi_table|unknown', 'folds': [1, 2]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'aggregation+join+sort|multi_table|unknown', 'folds': [1, 2, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'fallback+filter+join+sort+string|multi_table|unknown', 'folds': [1, 4]}`
- `similar_group_cross_fold`: `{'type': 'similar_group_cross_fold', 'similar_group_key': 'fallback+filter+join+sort|multi_table|unknown', 'folds': [3, 4]}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+fallback+filter+join+sort+string|multi_table|unknown', 'splits': ['test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+fallback+join+numeric+pivot+sort+string|multi_table|unknown', 'splits': ['test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+fallback+join+numeric+sort+string|multi_table|unknown', 'splits': ['test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+filter+join+numeric+sort|multi_table|unknown', 'splits': ['dev', 'test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+filter+join+pivot+sort+string|multi_table|unknown', 'splits': ['dev', 'test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'aggregation+join+sort|multi_table|unknown', 'splits': ['test', 'train']}`
- `similar_group_train_test`: `{'type': 'similar_group_train_test', 'similar_group_key': 'fallback+filter+join+sort|multi_table|unknown', 'splits': ['test', 'train']}`
