# Shared Completion Parsing: Offline Working Revision

This refactor is not an admitted evaluation profile. Formal results still refer
to frozen product e1448945df3e7cf77dc806ee43e7e16a5432475e. Both paid benchmarks
are held at the user's request; the waiting Spider R3 observer was cancelled
before admission. Its unused temporary scheduler and tests were removed rather
than introduced as another permanent runtime.

## Small Product Change

The existing `extraction/core/model_output.py` now owns two shared helpers:
`completion_response` reads the assembled assistant text and finish metadata,
and `completion_usage` normalizes compatible input/output/cache counters. Both
the direct SQL agent and interactive SQL agent reuse these helpers. There is no
provider-name branch, benchmark identity, new gateway, judge model or new agent.
Native protocol conversion remains the existing adapter's responsibility.

Text is preserved, including empty or unfinished text. Missing/invalid usage is
explicitly unknown in the normalized representation, rather than a known free
response. Cached input is a subset, not added to total input twice. The direct
caller exposes this metadata; the interactive caller retains its existing
three-counter return contract. Complete per-attempt accounting still belongs to
the journal. Existing price lookup is not changed or claimed to be a provider
invoice.

Requests, prompts, tool visibility, retries and output limits are unchanged in
this first step. The short internal plan limit and isolated protocol fallback
remain separate pending changes, not silently merged experiment patches. No
quality gain or cross-provider live compatibility is established by this refactor.

## Evidence and Remaining Work

The offline fixtures exercise provider-neutral field shapes, unknown usage,
genuine zero usage and incomplete bodies. A mock integration check executes both
actual caller implementations with arbitrary model names, asserts use of this
worktree's shared module and intercepts every HTTP request. No paid calls occur.
Historical candidate-patch tests reconstruct their pinned original agent module
from Git rather than incorrectly treating the evolving working tree as e144.

Separately, 212 saved BIRD replies were replayed through their hash-verified
recorded buffer and normalizer: all212 preserved their entire saved content,
and all212 included DONE markers. The saved assistant bodies were already
invalid JSON:209 ended with length, three with stop. This rules out text loss
in that local replayed segment, not failures before the saved response boundary.
The audit exports numeric metadata and hashes, never SQL or response text.

Next, general recovery must preserve all failed-call usage, distinguish protocol
from HTTP/budget failures, and share the existing retry allowance. A truncated
repair plan may use an explicit configured retry budget; an incomplete SQL
action must not be fabricated or silently executed. These policies still need
separate tests and small live validation before any new formal profile freezes.

At the stop audit, no paid evaluation owner remained. DeepSeek's observed shared
window debit was USD96.031002 and available balance USD212.051502. R2 remains
partial (BIRD47 valid; Spider38 valid,22 submitted,10 correct); no full-repeat
score is claimed and no valid answer is reselected or overwritten.
