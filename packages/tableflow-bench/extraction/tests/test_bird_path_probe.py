from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from probe_simulator_path import recognizable_action


@pytest.mark.parametrize('content', [
    '<think>reason</think>\n- Action:\n<s>labeled("quality metric")</s>',
    '<s>unlabeled("WHERE")</s>', '<s>unanswerable()</s>', 'labeled("name")',
])
def test_actual_official_function_protocol(content):
    assert recognizable_action(content)


@pytest.mark.parametrize('content', ['AMB', '<s>labeled()</s>', '<s>other("x")</s>',
    '<s>unanswerable("extra")</s>', 'Please try again', '<s>__import__("os").system("cmd")</s>'])
def test_diagnostic_does_not_treat_non_actions_as_success(content):
    assert not recognizable_action(content)
