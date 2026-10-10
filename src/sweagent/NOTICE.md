# SWE-agent runtime

This package contains the MIT-licensed SWE-agent workspace loop used by
TableFlow Processing. Original project: https://github.com/SWE-agent/SWE-agent.
Copyright and license terms are preserved in `LICENSE`.

This source includes SpreadsheetBench-2 integration changes: additional
reasoning fields and workbook-oriented submission handling. TableFlow supplies
its own workspace, provider adapters, tool contracts, explicit submission and
accounting. This is not an unmodified upstream PyPI release.

Embedded-package resource defaults and console-only encoding adaptation are
provided by TableFlow; audit file handlers retain unmodified UTF-8 records.

The SDK wheel includes this runtime to make installation independent of a
local editable vendor checkout. Use a clean environment; do not install a
different `sweagent` distribution into the same namespace.
