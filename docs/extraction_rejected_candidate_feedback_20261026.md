# Bounded feedback for rejected extraction candidates

## Observed gap

ExtractionEntry retained `last_sql` when an explicit output contract rejected a
result. The DBT caller recorded that SQL privately but omitted it from the tool
failure returned to the planning model. Counts could therefore explain that a
key was duplicated without showing which generated join produced the result.
The old behavior did not prove the model could repair that defect efficiently.

## General API change

An enforced output-contract rejection now includes
`output_contract_repair_evidence` with the exact selected SQL, its SHA256 and
the structured contract observations. It is explicitly rejected and not an
accepted delivery. It contains no result rows and does not execute a repair,
call a model, add steps or change the source/output data.

SQL up to12,000characters is preserved in full. Larger SQL is represented by
its hash and character count; no executable-looking truncated prefix is sent.
The packet names its module-input namespace and warns against arbitrary
DISTINCT, filtering, NULL filling or weakening requirements. A caller must
resolve bindings and repair using evidence within its existing budget.

The DBT adapter forwards the same packet to the ordinary tool-failure/repair
handoff and records it for audit. A failed candidate is still not written to a
project file. Successful results, observe-only checks and unrelated upstream
failures do not receive this packet. There is no new default judge, planner or
additional model allowance. Forwarding SQL may increase a repair prompt's
input tokens, so zero additional calls does not mean zero downstream token
overhead.

## Verification and pending model experiment

Offline real-Entry and task-loop tests verify that rejected duplicate-key SQL
and its violation reach the repair model context, without writing a model,
deduplicating rows or issuing an extra generation. Boundary tests cover
hash-only oversized candidates and preserve successful/observe-only behavior.

The fixed Pendo off/on pair is frozen and both full offline gates passed:
same product source, public inputs, base harness,600-second request protection,
20shared model calls per arm,360-second official scoring protection and zero
grace. Native extraction and official gold self-match work in both gates.
Only the declared public-constraint adapter is switched off/on. Both arms
contain the general feedback code; it activates only on actual contract
rejection. The known-failure selection is diagnostic, not a held-out sample.

Preparation made **zero model calls and zero quota queries**. The separately
authorized paid pair subsequently closed with40known-usage HTTP200requests,
observed account movement$0.379268 and official0/1in both arms. The candidate
had no contract rejection, so this test did not exercise the new repair packet
and does not establish its effectiveness. There was no implicit reset of the
prior USD20allowance or automatic retry. The earlier18/62confirmed result is
unchanged. See `docs/extraction_pendo_contract_pair_20261026.md` for the closed
results and the distinct post-run adapter false-rejection replay.

Evidence directory:
`runs/spider33_20261026/pendo_public_contract_pair_r1/` contains the frozen
product, runtime archive/lock, off/on factory receipts, smoke test log, complete
offline proofs and the original pre-authorization manifest. A separate new
authorization receipt and terminal accounting preserve the paid phase.
