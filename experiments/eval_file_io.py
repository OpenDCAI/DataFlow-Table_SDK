"""Atomic evaluation metadata writes that tolerate transient Windows read locks."""

import json
from pathlib import Path
import time
import uuid


def write_json_atomic(path, value, *, attempts=40, delay=0.1):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    try:
        for attempt in range(attempts):
            try:
                temporary.replace(path)
                return True
            except PermissionError:
                if attempt + 1 == attempts:
                    # An unavailable monitor frame must not kill paid workers.
                    # Results and ledgers remain mandatory durable writes.
                    if path.name == 'progress.json':
                        return False
                    raise
                time.sleep(delay)
    finally:
        if temporary.exists():
            temporary.unlink()
