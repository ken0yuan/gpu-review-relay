"""Linux worker and workspace-lock regressions. All external services are fakes."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

if os.name == 'nt':
    raise unittest.SkipTest('Linux source-server tests')

import fcntl
import backfill


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def comparison():
    side = dict(evidence='source:12 and test log', inputs='tensor([1,2])', initial_state='scale 8',
                calls=['scale'], asserted_call=1, assertion='[8,16]')
    return dict(cases=[dict(api='scale', case='scale CPU tensor', reason='device paths compared',
                            verdict='match', gpu=copy.deepcopy(side), npu=copy.deepcopy(side))])


class ReturnTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'AI_LOOP'
        self.batch = self.root / 'data/run_data/demo'
        self.base = self.batch / 'api-loop/reports/request'
        self.folder = self.base / 'gpu-pr-backfill-15'
        self.folder.mkdir(parents=True)
        manifest = self.base / 'manifest.json'
        put(manifest, dict(source_commit='source', results=[dict(api='scale')]))
        self.digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        self.job = dict(run=15, run_attempt=1, pr='123', path=str(self.base / 'step1-request.json'),
                        digest=self.digest, runner_head='runner', head='source')
        put(self.folder / 'request.json', self.job)
        put(self.base / 'evidence/report.json', dict(run_id=15, run_attempt=1, manifest_sha256=self.digest,
            head_sha='runner', device='cuda', url='https://example.invalid/run/15'))
        (self.root / 'docs').mkdir()
        (self.root / 'docs/start-ai-loop.md').write_text('## 终端运行\n```bash\nclaude --add-dir '
            + str(self.root.parent) + ' --permission-mode acceptEdits\n```\n')
        self.lockpath = self.root / 'data/.pr-review-cycle.lock'

    def test_real_workspace_lock_and_duplicate(self):
        worker = self.folder / 'worker-fake.py'
        worker.write_text("from pathlib import Path\nimport time\np=Path('starts')\n"
                          "with p.open('a') as f:f.write('started\\n')\n"
                          "while not Path('release').exists():time.sleep(.01)\n"
                          "Path('status').write_text('published')\n")
        with self.lockpath.open('a') as occupied:
            fcntl.flock(occupied, fcntl.LOCK_EX)
            for _ in range(2):
                self.assertEqual(backfill.launch(worker,self.job,self.root), 'queued')
            self.assertFalse((self.folder / 'starts').exists())
            self.assertTrue((self.folder / 'request.json').is_file())
        children = []
        spawn = backfill.subprocess.Popen
        def start(*args, **kwargs):
            children.append(spawn(*args, **kwargs))
            return children[-1]
        with patch.object(backfill.subprocess, 'Popen', side_effect=start):
            self.assertEqual(backfill.launch(worker,self.job,self.root), 'active')
        try:
            for _ in range(300):
                if (self.folder / 'starts').exists():break
                time.sleep(.01)
            self.assertEqual(backfill.launch(worker,self.job,self.root), 'active')
            with self.lockpath.open('a') as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            (self.folder / 'release').touch()
            children[0].wait(timeout=5)
        self.assertEqual(backfill.launch(worker,self.job,self.root), 'published')
        self.assertEqual((self.folder/'starts').read_text().splitlines(), ['started'])
        with self.lockpath.open('a') as freed:
            fcntl.flock(freed, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def exercise(self, review, initial_head='source'):
        actions = []
        scope = {'state':'open','head':{'sha':initial_head},'body':'|GPU|done|'}
        def fake(args, **kwargs):
            if args[0] == 'gitcode':
                data = [] if '/comments' in args[-1] else scope
                if '/comments' in args[-1]:
                    data = [dict(id=1,body='https://example.invalid/run/15')]
                return json.dumps(data).encode()
            if '--tools' in args:
                return json.dumps(dict(result=json.dumps(review))).encode()
            actions.append(args[-1])
            decision = backfill.read(self.folder / 'review.json')['decision']
            if decision == 'match':
                (self.batch/'pr-body.md').write_text(scope['body'])
                put(self.batch/'api-loop/result.json',dict(results=[dict(api='scale',
                    device_validation=dict(cuda=dict(run_id=15,run_attempt=1)))]))
            else:
                put(self.batch/'review-handling.json',dict(gpu_returns={f'15/1/{self.digest}':dict(
                    status='awaiting_retest' if decision == 'repair' else 'awaiting_evidence',
                    source_commit='source', agentname='original',reason='see review',next_evidence='req2')}))
                scope['head']['sha']='repair-commit'
            return json.dumps(dict(result='done')).encode()
        with patch.object(backfill.subprocess,'check_output',side_effect=fake):
            status=backfill.process(self.folder,self.root,42)
        self.assertEqual(len(actions),1)
        return status

    def test_second_scale_is_not_first(self):
        review=comparison()
        review['cases'][0]['gpu'].update(calls=['scale','scale'],asserted_call=2)
        self.assertEqual(self.exercise(review),'awaiting_retest')
        self.assertFalse((self.folder/'readback.json').exists())

    def test_match_and_readback(self):
        self.assertEqual(self.exercise(comparison()),'published')

    def test_incomplete_evidence(self):
        review=comparison()
        review['cases'][0].update(verdict='insufficient',reason='NPU trace absent',npu={})
        self.assertEqual(self.exercise(review),'awaiting_evidence')

    def test_unrelated_head_change(self):
        self.assertEqual(self.exercise(comparison(),initial_head='someone-else'),'awaiting_evidence')

    def test_incomplete_review_fails(self):
        with self.assertRaises(ValueError):
            backfill.review_decision(comparison(), ['scale','update'])
