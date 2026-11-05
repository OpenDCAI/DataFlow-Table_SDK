# Same-run BIRD-Interact continuation

This is a continuation of the fixed 300-task Claude Sonnet 5 / Our measurement,
not a new replicate or a new model comparison. Spider is not started.

- Output: `runs/claude_our_bird_20261101_finish01`.
- All 28 valid old outcomes, correct and incorrect, are retained unchanged;
  272 tasks remain eligible. Retained records are separate from new records,
  so canonical cross-segment auditing does not count them twice.
- Product sources, official prompts/scorer, legal actions, semantic contract,
  feedback-repair policy, 20 actual agent requests, output limits and task
  manifest are unchanged. Official simulator requests are separately recorded.
- One startup task precedes automatic expansion to four isolated workers.
  The 1800-second infrastructure watchdog is not a solving-time cutoff.
- The existing observed USD100 shared-debit stop and USD20 reserve remain in
  force, including setup/Spider costs from earlier segments. Preparation read
  USD81.988424 available, USD39.849182 cumulative observed debit. These are
  account observations, not a provider invoice or a guaranteed hard spend cap.
- No valid incorrect answer is retried. Remaining infrastructure events can
  receive at most one finite retry in this continuation; persistent/auth/unknown
  billing problems still stop admissions rather than running an unlimited loop.

The prior `archeology_M_1` response was HTTP200 SSE containing an upstream
`bad_response_status_code` error frame, then a usage frame (12692 input tokens,
zero output), then DONE. The old local parser returned at the error frame and
missed its accounting tail. The continuation preserves the error and collects
the later usage; it never turns an error or partial response into an answer.
Original receipts are not overwritten. Product inference logic is unchanged.

The official Query and Management scorer oracle checks both passed P1/P2
with zero model calls before task dispatch. They are infrastructure checks,
not successful agent tasks. Forty-seven focused regression tests passed,
including retained-wrong-outcome protection and SSE error/usage-tail behavior.

Entry point: `experiments/resume_bird_formal.py`; shared single-benchmark
quota broker: `experiments/resume_spider_formal.py` with `--kind bird`.
The manifest records runtime revisions, original source/scoring hashes and
continuation provenance. Monitor: `experiments/watch_claude_our_formal.ps1`.
