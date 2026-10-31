"""Zero-network validation of the proposed module diagnostic's paid-call guard."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import requests

import run_catalog_replay as replay


class ReplaySafety(unittest.TestCase):
    def test_combined_common_transport_and_profile_guards_count_exact_dispatches(self):
        sent = []

        def fake(session, method, url, **kwargs):
            sent.append(kwargs)
            response = requests.Response()
            response.status_code = 200
            return response

        trial = replay.helpers.load('replay_budget_test', replay.helpers.SCRIPTS / 'run_spider2_module_trial.py')
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {'BIRD_API_BASE': 'http://model.invalid/v1'}), \
                patch.object(requests.sessions.Session, 'request', fake):
            output = Path(folder)
            common = trial.install_budget(4, SimpleNamespace(runtime_metadata={}), output, native_output_limit=8192)
            profiles = replay.helpers.install_guard('model.invalid', output, per_cell_limit=2)
            original_payload = {'max_tokens': 1200, 'model': 'offline'}
            for profile in ('baseline', 'candidate'):
                profiles['cell'] = profile
                for _ in range(2):
                    response = requests.post('http://model.invalid/v1/chat/completions', json=original_payload)
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(requests.post('http://model.invalid/v1/chat/completions').status_code, 400)
            profiles['cell'] = 'unauthorized_extra'
            self.assertEqual(requests.post('http://model.invalid/v1/chat/completions').status_code, 400)
            self.assertEqual(common['used'], profiles['used'])
            self.assertEqual(common['used'], len(sent))
            self.assertEqual(len(sent), 4)
            self.assertTrue(all(row['json']['max_tokens'] == 8192 for row in sent))
            self.assertTrue(all(row['allow_redirects'] is False for row in sent))
            self.assertEqual(original_payload['max_tokens'], 1200)

    def test_journal_helper_distinguishes_start_only_attempts(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / 'attempt-starts').mkdir()
            (output / 'attempt-starts/test.jsonl').write_text('{"attempt_id":"inflight"}\n', encoding='utf-8')
            self.assertEqual(len(replay.journal_rows(output, 'attempt-starts')), 1)
            self.assertEqual(replay.journal_rows(output, 'usage-ledger'), [])


if __name__ == '__main__':
    unittest.main()
