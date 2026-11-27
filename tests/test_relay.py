"""Windows polling tests; no SSH, GitHub or Claude calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if os.name != 'nt':
    raise unittest.SkipTest('Windows workstation tests')

import logging
with patch('logging.handlers.RotatingFileHandler', return_value=logging.NullHandler()):
    import relay


class PollTest(unittest.TestCase):
    def test_received_job_restores_queue_without_resubmission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = dict(pr='42', head='source', name='case', digest='a'*64, path='/batch/request',
                       status='result_received', run=19, run_attempt=1)
            with (patch.object(relay, 'w', root), patch.object(relay, 'discover', return_value=[job]),
                  patch.object(relay, 'backfill', side_effect=['queued', 'active', 'awaiting_step0.1',
                                                            'awaiting_evidence']) as worker,
                  patch.object(relay, 'submit', side_effect=AssertionError('dispatched GPU')),
                  patch.object(relay.gpu, 'fetch', side_effect=AssertionError('fetched existing report'))):
                for expected in ('queued', 'publishing', 'awaiting_step0.1', 'awaiting_step0.1'):
                    relay.cycle()
                    saved=json.loads(next((root/'queue').glob('*.json')).read_bytes())
                    self.assertEqual(saved['phase'],expected)
                self.assertEqual(worker.call_count,3)
                job['run_attempt']=2
                relay.cycle()
                self.assertEqual(worker.call_count,4)
                self.assertEqual(json.loads(next((root/'queue').glob('*.json')).read_bytes())['phase'],
                                 'awaiting_evidence')
