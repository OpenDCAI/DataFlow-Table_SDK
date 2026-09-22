"""Check the real analysis container backend without any model/API calls."""

import argparse
import json
import os
from pathlib import Path
import tempfile

import pandas as pd

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools.executor import DockerAnalysisExecutor, SandboxUnavailable, ExecutionLimit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=os.environ.get("INSIGHT_SANDBOX_IMAGE"))
    parser.add_argument("--output", type=Path, required=True, help="new audit directory")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output directory already exists")
    args.output.mkdir(parents=True)
    report = {"ready": False, "new_api_cost_usd": 0, "checks": {}}
    try:
        if not args.image:
            raise SandboxUnavailable("set INSIGHT_SANDBOX_IMAGE to an installed digest-pinned image")
        executor = DockerAnalysisExecutor(args.image, args.output / "executions", timeout=15)
        executor.preflight()
        with tempfile.TemporaryDirectory(prefix="tableflow-sandbox-check-") as tmp:
            root = Path(tmp)
            pd.DataFrame({"a": [1, 2, 3, 4], "b": [5, 7, 9, 11]}).to_csv(root / "input.csv", index=False)
            session = DatasetSession(root)
            handle = session.load({"path": "input.csv"}).handle
            code = """import os, socket
from pathlib import Path
from scipy.stats import shapiro
from sklearn.linear_model import LinearRegression
write_blocked = False
try:
    Path('/inputs/forbidden').write_text('blocked')
except OSError:
    write_blocked = True
network_blocked = False
try:
    socket.create_connection(('1.1.1.1', 443), timeout=1)
except OSError:
    network_blocked = True
fit = LinearRegression().fit(df[['a']], df.b)
result = {'uid': os.getuid(), 'write_blocked': write_blocked,
          'network_blocked': network_blocked, 'api_key_present': 'TABLE_API_KEY' in os.environ,
          'mean': float((df.a + df.b).mean()), 'std': float((df.a + df.b).std(ddof=1)),
          'slope': float(fit.coef_[0]), 'shapiro_p': float(shapiro(df.a).pvalue)}
"""
            outcome = executor.execute(session, code, {"data": handle})
            report["execution"] = outcome
            if outcome["ok"]:
                result = outcome["result"]
                report["checks"] = {
                    "non_root": result["uid"] == 65534,
                    "read_only_inputs": result["write_blocked"] is True,
                    "network_disabled": result["network_blocked"] is True,
                    "no_inherited_api_key": result["api_key_present"] is False,
                    "mean": abs(result["mean"] - 10.5) < 1e-9,
                    "std": abs(result["std"] - 3.872983346207417) < 1e-9,
                    "sklearn": abs(result["slope"] - 2.0) < 1e-9,
                    "scipy": 0 <= result["shapiro_p"] <= 1,
                }
                limited = DockerAnalysisExecutor(args.image, args.output / "timeout", timeout=1)
                deadline = limited.execute(session, "while True: pass", {"data": handle})
                report["checks"]["timeout_enforced"] = not deadline["ok"] and deadline["error"]["type"] == "execution_limit"
                report["ready"] = all(report["checks"].values())
    except (SandboxUnavailable, ExecutionLimit, ValueError, OSError) as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)[:1000]}
    (args.output / "preflight.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report["ready"] else 2)


if __name__ == "__main__":
    main()
