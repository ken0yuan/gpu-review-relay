"""Windows polling tests; no SSH, GitHub or Claude calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import Mock
from unittest.mock import patch

if os.name != 'nt':
    raise unittest.SkipTest('Windows workstation tests')

import relay


class PollTest(unittest.TestCase):
    def test_checkout_failures_retry_each_attempt_without_duplicate_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            statefile = root/'queue.json'
            gpu = Mock(REPO='owner/repo')
            gpu.api.return_value = {'jobs': [{'name': 'test', 'conclusion': 'failure', 'steps': [
                {'name': '检出触发时的提交', 'conclusion': 'failure'},
                {'name': '准备或复用 venv 并执行 unittest（JUnit XML）', 'conclusion': 'skipped'},
            ]}]}
            report = dict(run_id=19, run_attempt=1, execution='blocked', workflow_conclusion='failure')
            state = {'download_attempts': 3}
            with patch.object(relay.time, 'time', return_value=1000):
                self.assertTrue(relay.retry_failed_setup(gpu, report, root, state, statefile))
                saved = relay.read(statefile)
                self.assertNotIn('download_attempts', saved)
                self.assertTrue(relay.retry_failed_setup(gpu, report, root, saved, statefile))
            # A lost dispatch is retried once GitHub still reports the same
            # failed attempt after the reconciliation window.
            with patch.object(relay.time, 'time', return_value=1601):
                self.assertTrue(relay.retry_failed_setup(gpu, report, root, saved, statefile))
                for attempt in range(2, 8):
                    report['run_attempt'] = attempt
                    self.assertTrue(relay.retry_failed_setup(gpu, report, root, saved, statefile))
                    saved = relay.read(statefile)
                    self.assertTrue(relay.retry_failed_setup(gpu, report, root, saved, statefile))
                self.assertEqual(gpu.gh.call_count, 8)
                report.update(run_attempt=8, execution='pass', workflow_conclusion='success')
                self.assertFalse(relay.retry_failed_setup(gpu, report, root, saved, statefile))
            gpu.gh.assert_called_with('run', 'rerun', '19', '--repo', 'owner/repo')

    def test_test_failure_or_missing_evidence_does_not_trigger_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gpu = Mock()
            gpu.api.return_value = {'jobs': [{'name': 'test', 'conclusion': 'failure',
                'steps': [{'name': '执行 unittest', 'conclusion': 'failure'}]}]}
            report = dict(run_id=19, run_attempt=1, execution='fail', workflow_conclusion='failure')
            self.assertFalse(relay.failed_before_tests(gpu, report, root))
            gpu.api.assert_not_called()
            report['execution'] = 'blocked'
            self.assertFalse(relay.failed_before_tests(gpu, report, root))
            (root/'execution-result.json').write_text('{"test_started": false}')
            self.assertTrue(relay.failed_before_tests(gpu, report, root))
            (root/'execution-result.json').write_text('{"test_started": true}')
            self.assertFalse(relay.failed_before_tests(gpu, report, root))

    def test_received_job_restores_queue_without_resubmission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = dict(pr='42', head='source', name='case', digest='a'*64, path='/batch/request',
                       status='result_received', run=19, run_attempt=1)
            conn = Mock(host='workstation-test', session=nullcontext)
            with (patch.object(relay, 'discover', return_value=[job]),
                  patch.object(relay, 'backfill', side_effect=['queued', 'active', 'awaiting_step0.1',
                                                            'awaiting_evidence']) as worker,
                  patch.object(relay, 'submit', side_effect=AssertionError('dispatched GPU')),
                  patch.object(conn.gpu, 'fetch', side_effect=AssertionError('fetched existing report'))):
                for expected in ('queued', 'publishing', 'awaiting_step0.1', 'awaiting_step0.1'):
                    relay.cycle(conn, root)
                    saved=json.loads(next((root/'queue').glob('*.json')).read_bytes())
                    self.assertEqual(saved['phase'],expected)
                self.assertEqual(worker.call_count,3)
                job['run_attempt']=2
                relay.cycle(conn, root)
                self.assertEqual(worker.call_count,4)
                self.assertEqual(json.loads(next((root/'queue').glob('*.json')).read_bytes())['phase'],
                                 'awaiting_evidence')
