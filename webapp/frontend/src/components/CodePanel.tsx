import { useEffect, useMemo, useRef, useState } from "react";
import type { AnalysisEvent } from "../types";
import { languageLabel, tokenizeLine } from "../lib/highlight";
import { stageLabel } from "../lib/activityModel";
import { useT } from "../lib/i18n";
import { CopyIcon, TerminalIcon } from "./Icons";

export interface CodeStep {
  id: string;
  /** Stage that produced it, e.g. "processing" / "extraction". */
  stage?: string;
  language: string;
  code: string;
  output?: string;
  failed?: boolean;
  /** Saved script path when the agent re-ran a file instead of inline source. */
  ref?: string;
}

/** Pull every code-bearing step out of a run's structured events, in order. */
export function codeStepsFromEvents(events: AnalysisEvent[]): CodeStep[] {
  const steps: CodeStep[] = [];
  for (const event of events) {
    if (!event.code && !event.code_ref) continue;
    steps.push({
      id: `${event.analysis_id}-${event.attempt_id ?? 1}-${event.seq}`,
      stage: event.stage,
      language: event.code_language || "python",
      code: event.code ?? "",
      output: event.output,
      failed: event.output_failed,
      ref: event.code_ref,
    });
  }
  return steps;
}

function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

/**
 * Progressive line reveal for a freshly arrived block.
 *
 * The agent's tool call arrives whole (the model finishes writing before the
 * workspace executes it), so this is a deliberate presentation effect rather
 * than real streaming: it paces the block in over ~0.5s so the panel reads as
 * "being written" instead of flashing complete. Honors reduced-motion, and
 * never animates a block the user scrolled back to.
 */
function useRevealedLines(code: string, animate: boolean): number {
  const lines = useMemo(() => code.split("\n"), [code]);
  const [revealed, setRevealed] = useState(() => (animate ? 0 : lines.length));
  const timer = useRef<number | null>(null);

  useEffect(() => {
    if (timer.current !== null) window.clearInterval(timer.current);
    if (!animate || prefersReducedMotion()) {
      setRevealed(lines.length);
      return;
    }
    setRevealed(0);
    // Cap total duration: long scripts reveal several lines per tick.
    const step = Math.max(1, Math.ceil(lines.length / 24));
    timer.current = window.setInterval(() => {
      setRevealed((current) => {
        const next = current + step;
        if (next >= lines.length) {
          if (timer.current !== null) window.clearInterval(timer.current);
          return lines.length;
        }
        return next;
      });
    }, 20);
    return () => {
      if (timer.current !== null) window.clearInterval(timer.current);
    };
  }, [code, animate, lines.length]);

  return revealed;
}

function CodeBody({ code, language, animate }: { code: string; language: string; animate: boolean }) {
  const lines = useMemo(() => code.split("\n"), [code]);
  const revealed = useRevealedLines(code, animate);
  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (animate && revealed < lines.length) {
      endRef.current?.scrollIntoView({ block: "nearest" });
    }
  }, [revealed, animate, lines.length]);

  return (
    <pre className="code-body">
      <code>
        {lines.slice(0, revealed).map((line, index) => (
          <span className="code-line" key={index}>
            <span className="code-gutter">{index + 1}</span>
            <span className="code-text">
              {tokenizeLine(line, language).map((token, ti) => (
                <span className={`tok-${token.kind}`} key={ti}>
                  {token.text}
                </span>
              ))}
              {line === "" ? " " : null}
            </span>
          </span>
        ))}
        {revealed < lines.length && (
          <span className="code-line">
            <span className="code-gutter">{revealed + 1}</span>
            <span className="code-text">
              <span className="code-caret" />
            </span>
          </span>
        )}
      </code>
      <div ref={endRef} />
    </pre>
  );
}

interface Props {
  steps: CodeStep[];
  /** True while the run is still streaming (enables the reveal animation). */
  running: boolean;
}

/** Manus-style code view: what the agent wrote, and what it printed. */
export function CodePanel({ steps, running }: Props) {
  const t = useT();
  const [selected, setSelected] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const latestId = steps.length > 0 ? steps[steps.length - 1].id : null;

  // Follow the newest block unless the user picked an earlier one. When a new
  // block arrives, jump back to live — mirroring the timeline's behaviour.
  const [pinned, setPinned] = useState(false);
  const previousLatest = useRef<string | null>(null);
  useEffect(() => {
    if (latestId && latestId !== previousLatest.current) {
      previousLatest.current = latestId;
      if (!pinned) setSelected(latestId);
    }
  }, [latestId, pinned]);

  const activeId = selected ?? latestId;
  const active = steps.find((step) => step.id === activeId) ?? steps[steps.length - 1];

  if (steps.length === 0) {
    return (
      <div className="workbench-empty">
        <TerminalIcon size={22} />
        <p>{t("code.empty")}</p>
      </div>
    );
  }

  const isLatest = active?.id === latestId;

  return (
    <div className="code-panel">
      {steps.length > 1 && (
        <div className="code-steps" role="tablist">
          {steps.map((step, index) => (
            <button
              type="button"
              role="tab"
              aria-selected={step.id === active?.id}
              className={`code-step-chip ${step.id === active?.id ? "active" : ""} ${step.failed ? "failed" : ""}`}
              key={step.id}
              onClick={() => {
                setSelected(step.id);
                setPinned(step.id !== latestId);
              }}
            >
              <span className="code-step-index">{index + 1}</span>
              {languageLabel(step.language)}
            </button>
          ))}
        </div>
      )}

      {active && (
        <>
          <div className="code-head">
            <span className="code-lang">{languageLabel(active.language)}</span>
            {active.stage && (
              <span className="code-stage">{stageLabel(active.stage, t)}</span>
            )}
            <button
              type="button"
              className="code-copy"
              onClick={() => {
                navigator.clipboard?.writeText(active.code).then(
                  () => {
                    setCopied(true);
                    window.setTimeout(() => setCopied(false), 1500);
                  },
                  () => undefined
                );
              }}
              title={copied ? t("common.copied") : t("common.copy")}
            >
              <CopyIcon size={13} />
            </button>
          </div>

          {active.ref && !active.code ? (
            <div className="code-ref">{t("code.savedScript", { path: active.ref })}</div>
          ) : (
            <CodeBody
              code={active.code}
              language={active.language}
              animate={running && isLatest}
            />
          )}

          {active.output && (
            <div className={`code-output ${active.failed ? "failed" : ""}`}>
              <div className="code-output-head">
                <TerminalIcon size={12} />
                <span>{active.failed ? t("code.outputFailed") : t("code.output")}</span>
              </div>
              <pre>{active.output}</pre>
            </div>
          )}
        </>
      )}
    </div>
  );
}
