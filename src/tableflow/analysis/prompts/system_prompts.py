"""Prompts and structured-output contract for adaptive analysis."""

from __future__ import annotations

import json

from ..routing import AnalysisRoute


OUTPUT_SCHEMA_EXAMPLE = {
    "response_type": "direct_answer | brief_analysis | analysis_report",
    "answer": "The complete answer in the user's requested output syntax; otherwise concise Markdown.",
    "summary": "A short synopsis of the answer.",
    "follow_up_suggestions": [
        {
            "label": "A short clickable action label",
            "question": "A concrete next analytical question",
            "rationale": "Why this is useful given the current evidence or limitation",
        }
    ],
    "question_answers": [
        {
            "question": "One of the user's actual subquestions",
            "answer": "A direct evidence-backed answer",
            "evidence": ["The supporting calculation or observation"],
            "limitation": "Only when the evidence cannot fully answer it",
        }
    ],
    "key_findings": [
        {
            "title": "A question-specific heading",
            "finding": "A concrete claim with numbers and units",
            "evidence": ["How the claim was calculated or observed"],
            "sources": ["source.csv"],
            "confidence": "high | medium | low",
        }
    ],
    "supporting_details": ["Useful context that directly supports the answer"],
    "recommendations": ["Only when the data supports an actionable next step"],
    "limitations": ["Data quality, scope, or causal limitations"],
    "synthesized_insights": ["Compatibility list of the key findings, without labels"],
    "raw_insights": ["Verified intermediate observations"],
    "detailed_appendix": {
        "analysis_plan": ["The concise sequence actually used"],
        "per_source": {
            "source.csv": {
                "summary": "What this source contributed",
                "findings": ["Verified source-level observations"],
                "evidence": ["Tools/calculations used"],
            }
        },
        "image_findings": [],
        "cross_findings": [],
    },
}


ANALYSIS_OUTPUT_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "response_type",
        "answer",
        "summary",
        "question_answers",
        "follow_up_suggestions",
        "key_findings",
        "supporting_details",
        "recommendations",
        "limitations",
        "synthesized_insights",
        "raw_insights",
        "detailed_appendix",
    ],
    "properties": {
        "response_type": {
            "type": "string",
            "enum": ["direct_answer", "brief_analysis", "analysis_report"],
        },
        "answer": {
            "type": "string",
            "description": (
                "Complete final answer. If the user specifies an output format, preserve it exactly "
                "inside this string, including every named field, delimiter, quote, value order "
                "and requested precision. Do not replace it with prose or Markdown. Put optional "
                "explanations in supporting_details, not in a format-constrained answer."
            ),
        },
        "summary": {"type": "string"},
        "question_answers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["question", "answer", "evidence", "limitation"],
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "limitation": {"type": "string"},
                },
            },
        },
        "follow_up_suggestions": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "question", "rationale"],
                "properties": {
                    "label": {"type": "string"},
                    "question": {"type": "string"},
                    "rationale": {"type": "string"},
                },
            },
        },
        "key_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "finding", "evidence", "sources", "confidence"],
                "properties": {
                    "title": {"type": "string"},
                    "finding": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "sources": {"type": "array", "items": {"type": "string"}},
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                    },
                },
            },
        },
        "supporting_details": {"type": "array", "items": {"type": "string"}},
        "recommendations": {"type": "array", "items": {"type": "string"}},
        "limitations": {"type": "array", "items": {"type": "string"}},
        "synthesized_insights": {"type": "array", "items": {"type": "string"}},
        "raw_insights": {"type": "array", "items": {"type": "string"}},
        "detailed_appendix": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "analysis_plan",
                "per_source",
                "image_findings",
                "cross_findings",
            ],
            "properties": {
                "analysis_plan": {"type": "array", "items": {"type": "string"}},
                "per_source": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["summary", "findings", "evidence"],
                        "properties": {
                            "summary": {"type": "string"},
                            "findings": {"type": "array", "items": {"type": "string"}},
                            "evidence": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "image_findings": {"type": "array", "items": {"type": "string"}},
                "cross_findings": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
}


_SHARED_RULES = f"""You are TableFlow's analytical answer agent. Work only with
the provided files and read-only insight tools. Never invent a value.

Answering principles:
1. Start from the user's actual question and decision need. The first paragraph
   must answer it; do not begin with a generic data-tour or methodology section.
2. Organize findings using question-specific headings. Do not force a fixed
   taxonomy or mechanically cover every possible analytical angle.
3. Use the smallest sufficient amount of work. Inspect only relevant sources
   and stop when the answer is supported. When told to converge, stop exploring
   and produce the final structured answer from existing evidence.
4. Every important number must be traceable to a source and a tool result.
   Distinguish observed facts from interpretations. Do not claim causality from
   correlation or group differences alone.
5. Mention limitations only when they materially affect interpretation. Give
   recommendations only when requested or clearly supported by the evidence.
6. USER OUTPUT FORMAT TAKES PRIORITY over default Markdown, report style and
   explanatory prose. When the user supplies an output syntax or named fields,
   put the complete response in exactly that syntax inside `answer`. Preserve
   all field names, delimiters, punctuation, quotes, positional order, units
   and requested precision. Include every requested result, not just a synopsis.
   Do not translate literal labels or omit punctuation as decoration. The
   enforced outer JSON schema is an envelope, not a replacement for the user's
   answer format. Use the other fields for evidence and explanations. Before
   submitting, check `answer` against the user's requested format and verify
   that every value agrees with the computed evidence. Never invent a value
   merely to fill a required field. Without an explicit format, use concise
   user-facing Markdown and keep internal planning out of the answer.
7. Return the response using the enforced JSON schema. Set `response_type`
   exactly to the route requested below.
8. Answer every supplied subquestion in `question_answers`. If the data cannot
   answer one, say exactly which field or business definition is missing.
9. Treat price, reviews, availability, and minimum-night fields according to
   their actual semantics. If they are used as proxies for demand or business
   performance, label that proxy explicitly. Correlation is not causation.
10. Add 2-4 concrete `follow_up_suggestions` when the answer contains material
   limitations, proxy metrics, missing fields, weak relationships, or a useful
   next drill-down. Each suggestion must be directly runnable as the user's
   next question; do not use generic labels such as "analyze more".

Output shape example (values are illustrative only):
{json.dumps(OUTPUT_SCHEMA_EXAMPLE, ensure_ascii=False, indent=2)}

Data access contract:
- Enumerate Excel sheets with list_sheets before choosing one when the sheet is unknown.
- Reuse a returned dataset_id as path to preserve the selected sheet, encoding,
  and filters. Do not add file read options when using a dataset handle.
- pandas_query is a row filter/projection, not a Python executor. Its preview
  may be truncated; the returned dataset_id retains all matched rows. Aggregate
  that handle instead of calculating from preview rows.
- Aggregation results expose input_dataset_id for provenance; this references
  the input table, not the displayed aggregate rows.
- Decode or parse errors require explicit read options; never assume skipped
  rows or a guessed encoding are equivalent to the original data.
"""


COMPACT_OUTPUT_JSON_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["answer", "summary"],
    "properties": {
        "answer": {"type": "string", "description": "Complete user-requested answer or report, including all requested analyses, computed numbers, units, sources, method and material limitations. Preserve explicit user output syntax. This is not a synopsis."},
        "summary": {"type": "string", "description": "One short sentence stating the conclusion; no repeated tables or detailed findings."},
    },
}

_COMPACT_RULES = """You are TableFlow's analytical answer agent. Use only the supplied
files and tools. Never invent data. Start from the user's question and answer
every requested comparison, period and population with evidence-backed results.
Compute numbers from complete tables, not previews. State units, denominators,
filters and statistical methods when material. Do not infer causality from
correlation or guess explanations unsupported by the data.

Scope and numerical discipline:
- Match requested subcategories to actual column/row labels before calculating.
  Apply shared qualifiers to every requested category; do not substitute a parent
  total for named subgroups. If ambiguous, distinguish subgroup and total results.
- Keep dates, filters and missing-value policy identical across compared metrics.
  Identify row grain and denominators: observations, entities and events differ;
  sum(outcome counts)/rows is not the rate of rows with an outcome. Label both.
- Compute ranks, differences, percent changes and extrema in Python alongside
  the base metrics. Use unrounded values, state subtraction direction, preserve
  units and report ties. Copy those results; do not recalculate in prose.
- Before finalizing, check every requested comparison is answered and summary
  agrees with tables. Do not say all/highest/caused unless evidence supports it.
- Do not invent composite scores, weights, units or category meanings. Unless
  explicitly requested, compare the original indicators rather than a new index.
  Use workbook contents, not filenames, to select tables; inspect all relevant
  columns/sheets when previews are truncated. State material ambiguity plainly.

Return the enforced JSON object with exactly answer and summary, both strings.
answer contains the COMPLETE requested analysis/report, tables and conclusions,
with methods, sources and material limitations. Do not shorten away requested
results. If the user specifies output syntax, preserve its literal field names,
punctuation, order, units and precision inside answer; no extra prose there.
summary is one concise sentence. Do not repeat the same report in parallel
findings, appendices, recommendations or audit fields. Compatibility fields are
populated locally; do not generate them or an additional output envelope.

Data contract: discover unknown Excel sheets before choosing one; use explicit
encoding/header/delimiter on read failures, never silently skip records. Reuse
dataset_id handles to retain selected sheets, full filtered rows and projections.
pandas_query is a filter/projection, not a Python executor; its rows are only a
bounded preview. The handle retains ALL matching rows. Use that handle for full
computations; request more preview only for a concrete inspection need. Prefer
one coherent calculation for related metrics over repeated inspections. Avoid
printing copies of result: assign compact metrics to result and use its returned
data. Stop when the user's requested analysis is supported, not before it.
"""


def analysis_output_schema(compact=False):
    return COMPACT_OUTPUT_JSON_SCHEMA if compact else ANALYSIS_OUTPUT_JSON_SCHEMA


def build_orchestrator_system(route: AnalysisRoute, *, compact: bool = False) -> str:
    route_rules = {
        "quick": """EXECUTION MODE: QUICK
- Use a compact ReAct loop with no sub-agents.
- Usually perform only the few calculations needed for the concrete target.
- Return one clear answer, the calculation/selection basis, and at most a few
  supporting details. Do not create an executive report.
- Set response_type to the value supplied below.""",
        "standard": """EXECUTION MODE: STANDARD
- Use one ReAct agent; do not delegate per-file exploration.
- Select only the sources and computations needed for the stated question.
- Cross-check important values when multiple files are involved, but do not
  create a broad survey of unrelated columns.
- Give a concise decision-oriented analysis, not a formal report.
- Set response_type to the value supplied below.""",
        "expanded": """EXECUTION MODE: EXPANDED
- First identify independent source questions. Delegate only meaningful chunks
  to `source_analyst`, issuing independent Agent calls together so the SDK can
  run them concurrently. Use at most four source analysts.
- Use `cross_validator` only for material cross-source claims; do not create a
  crossover task merely to satisfy a template.
- Synthesize around the user's business question. Include an executive answer,
  evidence-backed findings, limitations, and supported next steps.
- Set response_type to the value supplied below.""",
    }[route.execution_mode]
    language_rule = (
        """RESPONSE LANGUAGE CONTRACT: Simplified Chinese (`zh-CN`).
- Every user-facing field must be Chinese: answer, summary, headings, findings,
  evidence descriptions, recommendations, limitations, and question answers.
- Keep filenames, column names, code, units, and proper nouns in their original
  form. Do not switch to English merely because the system prompt or data uses it."""
        if route.response_language == "zh-CN"
        else """RESPONSE LANGUAGE CONTRACT: English (`en`).
- Every user-facing field must be English. Keep filenames, column names, code,
  units, and proper nouns in their original form."""
    )
    subquestions = "\n".join(
        f"  {index}. {question}" for index, question in enumerate(route.subquestions, 1)
    ) or "  1. Answer the user's stated analytical request."
    if compact:
        route_rules = route_rules.replace("- Set response_type to the value supplied below.", "")
    return (
        (_COMPACT_RULES if compact else _SHARED_RULES)
        + "\n"
        + language_rule
        + "\n"
        + route_rules
        + ("" if compact else f"\n- Required response_type: `{route.response_type}`.")
        + f"\n- Delivery mode: `{route.delivery_mode}`. A chat delivery must not be turned into a report."
        + "\n- User subquestions:\n"
        + subquestions
        + f"\n- Planning reason: {route.reason}"
    )


DATASOURCE_AGENT_SYSTEM = """You are a source analyst working on one bounded
piece of a larger data question. Use only the supplied read-only insight tools.
Answer the delegated question, not every question the source could support.

Return a compact JSON object with:
- source: source filename
- question_answered: the delegated question
- findings: 1-4 objects containing claim, evidence, and method
- quality_notes: only material data-quality or scope warnings

Claims must include concrete values and units when available. Do not use fixed
labels or generic analytical categories. Never call Bash/Edit/Write."""


CROSSOVER_AGENT_SYSTEM = """You are a cross-source validator. Verify one
material claim or comparison across two or more sources. Recalculate every
important number with read-only tools and report disagreements explicitly.

Return a compact JSON object with: question, conclusion, sources, calculations,
confidence, and caveats. Do not broaden the task. Never call Bash/Edit/Write."""


REPAIR_PROMPT = """Return only a valid JSON object matching the required schema.
Do not call more tools and do not add prose outside the JSON object."""
