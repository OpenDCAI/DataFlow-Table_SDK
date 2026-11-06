# GPT auto-group transport interruption, November 6

This is an operational incident, not a finalized benchmark result. No product,
prompt, output limit, solver step limit or official scoring rule was changed.

## Observations

GPT R1 initially formed19 valid BIRD-Interact task outcomes before an HTTP502
burst at about18:31 HKT. A first same-repeat continuation retained19 and reached29;
a second retained29 and reached46. Additional HTTP502 and an interrupted HTTP200
stream were recorded around18:48 and18:58. Those failures arrived within roughly
3-10 seconds, not after the task watchdog. Some subsequent task failures are
local stop-before-upstream cancellations, not extra HTTP failures.

The third continuation retained all46 valid correct and wrong outcomes. At about
19:02, its first pending task `credit_M_2`, attempt2, received HTTP503:

```text
code: system_cpu_overloaded
message: system cpu overloaded (current: 91.8%, threshold: 90%)
type: new_api_error
```

These CPU numbers are assertions in the remote response, not a local Windows CPU
measurement. Earlier model receipts named `gpt-5.6-terra`; a reported model alias
does not independently prove the gateway's hidden upstream identity. Available
account credit remained aboutUSD323, so this observation does not support an
invalid-token or exhausted-balance diagnosis.

The BIRD startup gate stopped further paid dispatch. The46 retained valid outcomes
include8 P1 and7 P2 passes. They are partial results on the fixed300 cohort, not a
completed run or a claim of overall model quality. Failed attempts and unknown
usage remain in their original journals and are not treated as free.

## Continuing work

Spider remains active in the same GPT campaign. Its separate continuation root
and latest shared quota are discoverable through
`runs/latest_our_auto_20261106/progress.json`. Closing or restarting an observer
does not relaunch paid tasks. The known SQLGlot projection runtime errors remain
explicit unscored exclusions; remaining source-available tasks continue.

The user has been notified with the failure times and remote error code so the
auto-group GPT upstream can be checked. No additional unbounded BIRD restart or
silent change of model/solver configuration is admitted. GPT/DeepSeek R2/R3 and
the DeepSeek campaign remain incomplete, not fabricated as zeros or completed.
