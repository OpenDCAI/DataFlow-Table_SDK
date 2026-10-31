"""Existing bounded task queue with the frozen ordering-context trial adapter."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))
import run_spider2_module_paired as queue


def configure():
    original = queue.trial_command

    def command(args, job, root, base):
        argv = original(args, job, root, base)
        argv[1] = str(Path(__file__).with_name('run_calculation_context_trial.py'))
        return argv + ['--calculation-context-arm', 'on', '--ordering-context-pair']

    queue.trial_command = command


if __name__ == '__main__':
    configure()
    queue.main()
