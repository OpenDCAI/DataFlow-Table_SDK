import { useMemo, useState } from "react";
import type {
  AnalysisDetails,
  EvidenceTrace,
  FollowUpSuggestion,
} from "../types";
import { ArrowRightIcon, CompassIcon } from "./Icons";
import { useT } from "../lib/i18n";

interface EvidenceProps {
  details: AnalysisDetails;
}

interface FollowUpProps {
  suggestions: FollowUpSuggestion[];
  disabled?: boolean;
  onSelect?: (question: string) => void;
}

function formatResult(result: unknown): string {
  if (typeof result === "string") return result;
  try {
    return JSON.stringify(result, null, 2);
  } catch {
    return String(result ?? "");
  }
}

function TraceDetail({ trace }: { trace: EvidenceTrace }) {
  const t = useT();
  const [tab, setTab] = useState<"code" | "result">("result");
  const [copied, setCopied] = useState(false);
  const content = tab === "code" ? trace.code : formatResult(trace.result);

  async function copyContent() {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="evidence-trace-detail">
      <div className="evidence-trace-head">
        <div>
          <strong>{trace.title}</strong>
          <span>
            {trace.source || t("evidence.currentData")}
            {trace.duration_ms ? ` · ${trace.duration_ms} ms` : ""}
          </span>
        </div>
        <button type="button" onClick={copyContent}>
          {copied ? t("common.copied") : t("common.copy")}
        </button>
      </div>
      {trace.explanation && (
        <div className="evidence-code-explanation">
          <strong>{t("evidence.whatItDoes")}</strong>
          <p>{trace.explanation}</p>
        </div>
      )}
      <div className="evidence-tabs" role="tablist" aria-label={t("evidence.detailsAria")}>
        <button
          type="button"
          className={tab === "result" ? "active" : ""}
          onClick={() => setTab("result")}
        >
          {t("evidence.result")}
        </button>
        <button
          type="button"
          className={tab === "code" ? "active" : ""}
          onClick={() => setTab("code")}
        >
          {t("evidence.code")}
        </button>
      </div>
      <pre>
        <code>{content}</code>
      </pre>
      <p className="evidence-reproduce-note">{t("evidence.reproHint")}</p>
    </div>
  );
}

export function AnalysisEvidence({ details }: EvidenceProps) {
  const t = useT();
  const [expanded, setExpanded] = useState(false);
  const [openTrace, setOpenTrace] = useState<string | null>(null);
  const traceMap = useMemo(
    () => new Map(details.evidence_traces.map((trace) => [trace.evidence_id, trace])),
    [details.evidence_traces]
  );
  const items = details.question_answers.length
    ? details.question_answers.map((item) => ({
        title: item.question,
        statement: item.answer,
        evidence: item.evidence,
        refs: item.evidence_refs ?? [],
      }))
    : details.key_findings.map((item) => ({
        title: item.title,
        statement: item.finding,
        evidence: item.evidence,
        refs: item.evidence_refs ?? [],
      }));

  if (items.length === 0 || details.evidence_traces.length === 0) return null;

  return (
    <section className="analysis-evidence">
      <button
        type="button"
        className="analysis-evidence-heading"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        <div>
          <strong>{t("evidence.verifiable")}</strong>
          <span>{t("evidence.verifiableSub")}</span>
        </div>
        <span className="analysis-evidence-heading-side">
          <span className="analysis-evidence-count">
            {t("evidence.traceCount", { count: details.evidence_traces.length })}
          </span>
          <span className="analysis-evidence-toggle">
            {expanded ? t("common.collapse") : t("common.expand")}
          </span>
        </span>
      </button>
      {expanded && (
        <div className="analysis-evidence-content">
          {details.analysis_logic && (
            <div className="analysis-logic-overview">
              <strong>{t("evidence.overallLogic")}</strong>
              <p>{details.analysis_logic.summary}</p>
              {(details.analysis_logic.planned_steps.length > 0 ||
                details.analysis_logic.actual_steps.length > 0) && (
                <details>
                  <summary>{t("evidence.viewFullPath")}</summary>
                  {details.analysis_logic.planned_steps.length > 0 && (
                    <ol>
                      {details.analysis_logic.planned_steps.map((step) => (
                        <li key={step}>{step}</li>
                      ))}
                    </ol>
                  )}
                  {details.analysis_logic.actual_steps.length > 0 && (
                    <div className="analysis-logic-actual">
                      {details.analysis_logic.actual_steps.map((step, index) => (
                        <div key={`${step.title}-${index}`}>
                          <strong>{step.title}</strong>
                          <p>{step.description}</p>
                        </div>
                      ))}
                    </div>
                  )}
                </details>
              )}
            </div>
          )}
          <div className="analysis-evidence-list">
            {items.map((item, index) => {
              const traces = item.refs
                .map((id) => traceMap.get(id))
                .filter((trace): trace is EvidenceTrace => Boolean(trace));
              return (
                <details className="analysis-evidence-item" key={`${item.title}-${index}`}>
                  <summary>
                    <span className="analysis-evidence-index">{index + 1}</span>
                    <span className="analysis-evidence-summary-text">
                      <strong>{item.title}</strong>
                      <span>{item.statement}</span>
                    </span>
                    <span className="analysis-evidence-item-toggle">
                      {t("evidence.expandEvidence")}
                    </span>
                  </summary>
                  <div className="analysis-evidence-body">
                    {item.evidence.length > 0 && (
                      <ul>
                        {item.evidence.map((evidence, evidenceIndex) => (
                          <li key={`${evidence}-${evidenceIndex}`}>{evidence}</li>
                        ))}
                      </ul>
                    )}
                    {traces.length > 0 && (
                      <div className="evidence-trace-links">
                        {traces.map((trace) => (
                          <button
                            type="button"
                            key={trace.evidence_id}
                            className={openTrace === trace.evidence_id ? "active" : ""}
                            onClick={() =>
                              setOpenTrace((current) =>
                                current === trace.evidence_id ? null : trace.evidence_id
                              )
                            }
                          >
                            <span className="evidence-trace-link-text">
                              <strong>{trace.summary || trace.title}</strong>
                              {trace.explanation && <small>{trace.explanation}</small>}
                            </span>
                            <span>
                              {openTrace === trace.evidence_id
                                ? t("common.collapse")
                                : t("evidence.codeAndResult")}
                            </span>
                          </button>
                        ))}
                      </div>
                    )}
                    {openTrace && traces.some((trace) => trace.evidence_id === openTrace) && (
                      <TraceDetail trace={traceMap.get(openTrace)!} />
                    )}
                  </div>
                </details>
              );
            })}
          </div>
        </div>
      )}
    </section>
  );
}

export function FollowUpSuggestions({
  suggestions,
  disabled,
  onSelect,
}: FollowUpProps) {
  const t = useT();
  if (suggestions.length === 0) return null;
  return (
    <section className="follow-up-suggestions">
      <div className="follow-up-heading">
        <CompassIcon size={15} />
        <strong>{t("evidence.followUp")}</strong>
      </div>
      <div className="follow-up-chips">
        {suggestions.map((suggestion) => (
          <button
            type="button"
            key={suggestion.question}
            disabled={disabled || !onSelect}
            title={suggestion.rationale || suggestion.question}
            onClick={() => onSelect?.(suggestion.question)}
          >
            <ArrowRightIcon size={14} />
            <span className="follow-up-chip-text">
              <span className="follow-up-chip-label">{suggestion.label}</span>
              {suggestion.rationale && (
                <span className="follow-up-chip-desc">{suggestion.rationale}</span>
              )}
            </span>
          </button>
        ))}
      </div>
    </section>
  );
}
