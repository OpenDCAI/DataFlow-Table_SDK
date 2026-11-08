"""Read-only local resource and process evidence; never calls a model provider."""

import argparse
import json
from pathlib import Path

import psutil


def inspect(root):
    memory = psutil.virtual_memory()
    processes = []
    for process in psutil.process_iter(['pid', 'ppid', 'name', 'cmdline', 'memory_info']):
        try:
            info = process.info
            command = info.get('cmdline') or []
            if any(root.name in part for part in command):
                processes.append({'pid': info['pid'], 'ppid': info['ppid'], 'name': info['name'],
                                  'rss_mib': round(info['memory_info'].rss / 1048576, 1)})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    progress = root / 'spider/progress.json'
    state = json.loads(progress.read_bytes()) if progress.is_file() else {}
    return {'available_memory_mib': round(memory.available / 1048576),
            'total_memory_mib': round(memory.total / 1048576),
            'free_disk_gib': round(psutil.disk_usage(root.anchor).free / 1073741824, 2),
            'processes': processes, 'checked_utc': state.get('checked_utc'),
            'jobs': [{k: job.get(k) for k in ('task_id', 'state', 'phase', 'pid')}
                     for job in state.get('jobs', [])], 'usage': state.get('usage')}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    print(json.dumps(inspect(parser.parse_args().root.resolve())))
