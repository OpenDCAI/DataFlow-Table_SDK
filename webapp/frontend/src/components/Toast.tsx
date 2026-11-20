import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useT } from "../lib/i18n";
import { CheckCircleIcon, ErrorIcon, InfoIcon, UndoIcon, XIcon } from "./Icons";

export interface ToastAction {
  label: string;
  onClick: () => void;
}

export interface ToastOptions {
  message: string;
  kind?: "info" | "success" | "error";
  action?: ToastAction;
  /** Auto-dismiss after this many ms. 0 = manual close only. Default 4500. */
  duration?: number;
}

interface ToastItem extends ToastOptions {
  id: number;
}

interface ToastContextValue {
  showToast: (options: ToastOptions) => void;
  dismiss: (id: number) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error("useToast must be used within ToastProvider");
  return ctx;
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const t = useT();
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const idRef = useRef(0);

  const dismiss = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const showToast = useCallback(
    (options: ToastOptions) => {
      const id = ++idRef.current;
      const duration = options.duration ?? 4500;
      setToasts((prev) => [...prev.slice(-3), { ...options, id }]);
      if (duration > 0) {
        window.setTimeout(() => dismiss(id), duration);
      }
    },
    [dismiss]
  );

  return (
    <ToastContext.Provider value={{ showToast, dismiss }}>
      {children}
      <div className="toast-stack" role="region" aria-label={t("toast.aria")}>
        {toasts.map((t) => (
          <ToastCard key={t.id} toast={t} onClose={() => dismiss(t.id)} />
        ))}
      </div>
    </ToastContext.Provider>
  );
}

function ToastCard({ toast, onClose }: { toast: ToastItem; onClose: () => void }) {
  const t = useT();
  const [leaving, setLeaving] = useState(false);
  const timerRef = useRef<number | null>(null);

  // Graceful exit animation
  const handleClose = useCallback(() => {
    if (timerRef.current) return;
    setLeaving(true);
    timerRef.current = window.setTimeout(onClose, 180);
  }, [onClose]);

  useEffect(() => {
    return () => {
      if (timerRef.current) window.clearTimeout(timerRef.current);
    };
  }, []);

  const kind = toast.kind ?? "info";
  const Icon =
    kind === "success" ? CheckCircleIcon : kind === "error" ? ErrorIcon : InfoIcon;

  return (
    <div
      className={`toast toast-${kind}${leaving ? " leaving" : ""}`}
      role="status"
      onMouseEnter={() => {
        /* pause handled by parent timeout; keep simple */
      }}
    >
      <span className="toast-icon">
        <Icon size={16} />
      </span>
      <span className="toast-message">{toast.message}</span>
      {toast.action && (
        <button
          type="button"
          className="toast-action"
          onClick={() => {
            toast.action!.onClick();
            handleClose();
          }}
        >
          <UndoIcon size={13} />
          {toast.action.label}
        </button>
      )}
      <button
        type="button"
        className="toast-close"
        onClick={handleClose}
        aria-label={t("common.close")}
      >
        <XIcon size={14} />
      </button>
    </div>
  );
}
