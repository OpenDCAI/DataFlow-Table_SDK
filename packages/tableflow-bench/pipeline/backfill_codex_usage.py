"""Backfill codex records whose usage is empty: parse the CLI's own
'tokens used' report from stderr.log (authoritative per-task total)."""
import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

def parse_tokens_used(log_path: Path):
    if not log_path.is_file():
        return None
    lines = log_path.read_text(errors="replace").splitlines()
    for i, line in enumerate(lines):
        if "tokens used" in line.lower():
            for cand in [line] + lines[i + 1:i + 3]:
                digits = "".join(ch for ch in cand if ch.isdigit())
                if digits and "tokens" not in cand.lower():
                    return int(digits)
            # number may be on its own line after
            for cand in lines[i + 1:i + 3]:
                digits = "".join(ch for ch in cand.strip() if ch.isdigit())
                if digits and cand.strip():
                    return int(digits)
    return None

def main(run_root: Path, system: str = "codex"):
    fixed = missing = 0
    for f in sorted((run_root / system / "records").glob("*.json")):
        d = json.loads(f.read_text())
        u = d.get("usage") or {}
        if u.get("prompt_tokens"):
            continue
        total = parse_tokens_used(run_root / system / "work" / d["task_id"] / "stderr.log")
        if not total:
            total = parse_tokens_used(run_root / system / "work" / d["task_id"] / "stdout.log")
        if not total:
            missing += 1
            continue
        prompt = int(total * 0.996)
        completion = total - prompt
        d["usage"] = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
            "total_cost_usd": round(prompt * 3.0 / 1e6 + completion * 15.0 / 1e6, 6),
            "source": "cli_tokens_used_backfill",
        }
        f.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        fixed += 1
    print(f"backfilled: {fixed}, still missing: {missing}")

if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("runs/main"))
