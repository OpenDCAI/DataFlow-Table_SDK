import type { AnalysisEvent, PlanEvent, PlanStep } from "../types";
import { stageKeyFromExecutor, stageLabel } from "../lib/activityModel";
import { useT, type Translate } from "../lib/i18n";

interface Props {
  plan: PlanEvent;
  /** Structured run events — drive each step's live status. */
  events: AnalysisEvent[];
  running: boolean;
}

type StepStatus = "pending" | "active" | "done" | "failed";

/** Derive one plan step's status from the run's structured events.
 *
 * A step is matched to its stage via the PLAN executor text; the stage's
 * latest complete-event decides done/failed, any earlier event means active.
 * Steps without an event-producing stage (deliver lines, unknown executors)
 * simply resolve when the run ends — the plan card is an overview, not a
 * source of truth.
 */
function stepStatus(
  step: PlanStep,
  events: AnalysisEvent[],
  running: boolean
): StepStatus {
  const key = stageKeyFromExecutor(step.executor);
  if (!key || step.kind === "deliver") {
    return running ? "pending" : "done";
  }
  const stageEvents = events.filter((event) => event.stage === key);
  if (key === "router") {
    // Direct handling has no completion marker; activity means in progress.
    if (stageEvents.length === 0) return running ? "pending" : "done";
    return running ? "active" : "done";
  }
  const completes = stageEvents.filter((event) => event.phase === "complete");
  const last = completes[completes.length - 1];
  if (last) return last.status === "completed" ? "done" : "failed";
  if (stageEvents.length > 0) return "active";
  return "pending";
}

function executorLabel(step: PlanStep, t: Translate): string | null {
  const key = stageKeyFromExecutor(step.executor);
  if (key === "router") return t("plan.direct");
  if (key) return stageLabel(key, t);
  if (step.kind === "deliver") return t("plan.deliver");
  return null;
}

function StatusIcon({ status }: { status: StepStatus }) {
  if (status === "done") {
    return (
      <svg className="plan-step-icon done" viewBox="0 0 16 16" width="16" height="16">
        <circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" strokeWidth="1.5" />
        <polyline
          points="4.5 8.3 7 10.6 11.5 5.6"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (status === "failed") {
    return (
      <svg className="plan-step-icon failed" viewBox="0 0 16 16" width="16" height="16">
        <circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" strokeWidth="1.5" />
        <line x1="5.5" y1="5.5" x2="10.5" y2="10.5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        <line x1="10.5" y1="5.5" x2="5.5" y2="10.5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
      </svg>
    );
  }
  return (
    <span
      className={`plan-step-icon ${status === "active" ? "active" : "pending"}`}
      aria-hidden
    />
  );
}

/** Manus-style todo card: the router's decomposition plan as a live checklist. */
export function PlanCard({ plan, events, running }: Props) {
  const t = useT();
  const steps = plan.steps ?? [];
  if (steps.length === 0) return null;
  const statuses = steps.map((step) => stepStatus(step, events, running));
  const doneCount = statuses.filter((status) => status === "done").length;

  return (
    <section className="plan-card">
      <div className="plan-card-head">
        <span className="plan-card-title">{t("plan.title")}</span>
        {plan.revised && <span className="plan-card-revised">{t("plan.revised")}</span>}
        <span className="plan-card-progress">
          {doneCount}/{steps.length}
        </span>
      </div>
      <ol className="plan-card-steps">
        {steps.map((step, index) => {
          const label = executorLabel(step, t);
          return (
            <li className={`plan-step ${statuses[index]}`} key={step.id}>
              <StatusIcon status={statuses[index]} />
              <span className="plan-step-title">{step.title}</span>
              {label && <span className="plan-step-executor">{label}</span>}
            </li>
          );
        })}
      </ol>
    </section>
  );
}
