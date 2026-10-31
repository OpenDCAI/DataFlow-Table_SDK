"""Offline checks: no real HTTP requests are made."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

spec = importlib.util.spec_from_file_location('four_call_probe', Path(__file__).with_name('diagnose_four_calls.py'))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class GuardTest(unittest.TestCase):
    def test_two_cells_cannot_exceed_two_each_or_four_total(self):
        def fake(*args, **kwargs):
            result = requests.Response()
            result.status_code = 200
            return result
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(requests.sessions.Session, 'request', fake):
                state = probe.install_guard('model.invalid', Path(folder), per_cell_limit=2)
                for cell in ('baseline', 'candidate'):
                    state['cell'] = cell
                    for _ in range(2):
                        self.assertEqual(requests.post('http://model.invalid/v1/chat/completions').status_code, 200)
                    self.assertEqual(requests.post('http://model.invalid/v1/chat/completions').status_code, 400)
                state['cell'] = 'extra'
                self.assertEqual(requests.post('http://model.invalid/v1/chat/completions').status_code, 400)
                self.assertEqual(state['used'], 4)
                self.assertEqual(state['per_cell'], {'baseline': 2, 'candidate': 2})

    def test_incomplete_context_blocks_paid_launch_before_any_network_request(self):
        flags = ('formal_connector_context_replayed', 'prior_agent_yaml_edits_replayed',
                 'formal_untrusted_sql_proposal_context_supplied')
        with patch.object(requests.sessions.Session, 'request') as upstream:
            for missing in flags:
                manifest = dict.fromkeys(flags, True)
                manifest[missing] = False
                with self.assertRaisesRegex(ValueError, 'Paid dispatch disabled'):
                    probe.require_complete_replay(manifest)
            upstream.assert_not_called()

    def test_total_and_per_cell_include_errors_and_disable_transport_retries(self):
        calls = []

        def fake(session, method, url, **kwargs):
            calls.append(kwargs)
            response = requests.Response()
            response.status_code = 503
            return response

        with tempfile.TemporaryDirectory() as folder:
            with patch.object(requests.sessions.Session, 'request', fake):
                state = probe.install_guard('model.invalid', Path(folder))
                session = requests.Session()
                url = 'http://model.invalid/v1/chat/completions'
                self.assertEqual(session.post(url).status_code, 400)
                for index in range(4):
                    state['cell'] = str(index)
                    self.assertEqual(session.post(url).status_code, 503)
                    self.assertEqual(session.post(url).status_code, 400)
                state['cell'] = 'extra'
                self.assertEqual(session.post(url).status_code, 400)
                self.assertEqual(state['used'], 4)
                self.assertEqual(len(calls), 4)
                self.assertTrue(all(row['allow_redirects'] is False for row in calls))
                self.assertEqual(session.get_adapter(url).max_retries.total, 0)

    def test_only_known_completion_route_is_authorized(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(requests.sessions.Session, 'request') as upstream:
                state = probe.install_guard('model.invalid', Path(folder))
                state['cell'] = 'one'
                result = requests.post('http://model.invalid/v1/responses')
                self.assertEqual(result.status_code, 400)
                self.assertEqual(state['used'], 0)
                upstream.assert_not_called()


if __name__ == '__main__':
    unittest.main()
