"""Gateway quota probe for the scheduled progress check.

The gateway exposes OpenAI-style billing endpoints:
  /v1/dashboard/billing/subscription -> hard_limit_usd
  /v1/dashboard/billing/usage        -> total_usage (cents)

A one-token chat probe is a false positive when only a few thousandths of a
dollar remain: it can pass while every real task request gets 403. This script
therefore checks the actual remaining balance.

Exit codes: 0 QUOTA_OK, 2 QUOTA_EXHAUSTED, 3 GATEWAY_ERROR,
4 MODEL_UNAVAILABLE (billing is fine but the group has no channel for the
model; measured 2026-11-16 as 503 model_not_found).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

MIN_REMAINING_USD = float(os.environ.get("DS_MIN_QUOTA_USD", "5"))


def load_key() -> str:
    key = os.environ.get("DS_GATEWAY_API_KEY", "")
    if key:
        return key
    env_file = Path.home() / ".tableflow-eval.env"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("export DS_GATEWAY_API_KEY="):
                return line.split("=", 1)[1]
    return ""


def get_json(url: str, key: str) -> dict:
    req = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + key}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def main() -> None:
    key = load_key()
    if not key:
        print("GATEWAY_ERROR no key")
        sys.exit(3)
    base = os.environ.get(
        "DS_GATEWAY_BASE_URL", "http://39.96.222.203:3000/v1"
    ).rstrip("/")
    try:
        subscription = get_json(base + "/dashboard/billing/subscription", key)
        usage = get_json(base + "/dashboard/billing/usage", key)
        hard_limit = float(subscription.get("hard_limit_usd") or 0.0)
        used_usd = float(usage.get("total_usage") or 0.0) / 100.0
        remaining = hard_limit - used_usd
    except urllib.error.HTTPError as exc:
        print(f"GATEWAY_ERROR HTTP {exc.code}")
        sys.exit(3)
    except Exception as exc:
        print(f"GATEWAY_ERROR billing probe failed: {exc!r}")
        sys.exit(3)

    if remaining < MIN_REMAINING_USD:
        print(
            f"QUOTA_EXHAUSTED remaining=${remaining:.4f} "
            f"(hard_limit=${hard_limit:.2f}, used=${used_usd:.2f})"
        )
        sys.exit(2)
    # Billing can be fine while the token's group has no channel for the
    # requested model. Probe the actual chat endpoint; a 1-token request is
    # cheap, and a 503 model_not_found must pause the queue just like a 403.
    body = json.dumps(
        {
            "model": os.environ.get("DS_MODEL", "claude-sonnet-5-so"),
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode()
    req = urllib.request.Request(
        base + "/chat/completions",
        data=body,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        low = text.lower()
        if exc.code == 403 and (
            "token quota" in low or "pre_consume" in low or "quota" in low
        ):
            print(f"QUOTA_EXHAUSTED HTTP 403 {text[:160]}")
            sys.exit(2)
        if "model_not_found" in low or "no available channel" in low:
            print(f"MODEL_UNAVAILABLE HTTP {exc.code} {text[:200]}")
            sys.exit(4)
        print(f"GATEWAY_ERROR HTTP {exc.code} {text[:160]}")
        sys.exit(3)
    except Exception as exc:
        print(f"GATEWAY_ERROR model probe failed: {exc!r}")
        sys.exit(3)

    print(f"QUOTA_OK remaining=${remaining:.2f} (used=${used_usd:.2f})")
    sys.exit(0)


if __name__ == "__main__":
    main()
