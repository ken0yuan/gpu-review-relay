"""Linux worker and workspace-lock regressions. All external services are fakes."""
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
    return dict(cases=[dict(
        api='scale', case='scale CPU tensor', functionality='match', execution_logic='match',
        gpu=dict(evidence='gpu.py:12 and GPU log', observation='Synchronize stream, check scaled tensor'),
        npu=dict(evidence='npu.py:25 and NPU log', observation='Check scaled tensor after a blocking call'),
        reason='Both paths check the same values on the same input after the operation completes.')])




class ReturnTest(unittest.TestCase):
    def test_documented_device_default_is_reported_without_repair(self):
        review = comparison()
        case = review['cases'][0]
        case.update(execution_logic='expected_default_difference',
                    default_contract='options.py:180-200 selects the default by device.')
        self.assertEqual(backfill.review_decision(review, ['scale']), 'match')
        del case['default_contract']
        self.assertEqual(backfill.review_decision(review, ['scale']), 'needs_evidence')
        case['functionality'] = 'mismatch'
        self.assertEqual(backfill.review_decision(review, ['scale']), 'repair')

    def test_review_with_summary_and_fenced_json(self):
        review = comparison()
        body = json.dumps(review)
        reply = f'## 核对结论摘要\r\n\r\n```json\r\n{body}\r\n```\r\n处理完毕'
        self.assertEqual(backfill.parse_review(reply), review)
        self.assertEqual(backfill.parse_review(body), review)
        for invalid in (reply + '\n' + reply, reply.replace(body, '{"cases":'), '[]', '{}'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                backfill.parse_review(invalid)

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
        self.job = dict(run=15, run_attempt=1, pr='123', remote_skill_root=str(self.root.parent),
                        path=str(self.base / 'step1-request.json'),
                        digest=self.digest, runner_head='runner', head='source')
        put(self.folder / 'request.json', self.job)
        put(self.base / 'evidence/report.json', dict(run_id=15, run_attempt=1, manifest_sha256=self.digest,
            head_sha='runner', device='cuda', url='https://example.invalid/run/15'))
        (self.root / 'docs').mkdir()
        (self.root / 'docs/start-ai-loop.md').write_text('## 终端运行\n```bash\nclaude --add-dir '
            + '"/old server/skills" --permission-mode acceptEdits --allowedTools Read,Glob,Grep,Edit\n```\n')
        put(self.batch/'api-loop/result.json', dict(results=[
            dict(api='scale', database_api='canonical.scale', status='支持', next_step='step4'),
            dict(api='other', status='支持', next_step='step4')]))
        put(self.batch/'adapt-information.json', {'api-status': {'canonical.scale':'支持', 'other':'支持'}})
        self.lockpath = self.root / 'data/.pr-review-cycle.lock'

    def test_stale_extra_launch_path_is_rejected(self):
        doc = self.root / 'docs/start-ai-loop.md'
        doc.write_text(doc.read_text().replace('--allowedTools', '--settings /old/settings.json --allowedTools'))
        with self.assertRaisesRegex(ValueError, 'terminal options'):
            backfill.claude_options(self.root)

    def test_wrong_remote_root_is_rejected(self):
        with self.assertRaises((ValueError, FileNotFoundError)):
            backfill.job_root(dict(self.job, remote_skill_root='/unrelated/server/skills'), self.root)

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

    def exercise(self, review, initial_head='source', push=True):
        actions = []
        scope = {'state':'open','head':{'sha':initial_head},'body':'|GPU|done|'}
        def fake(args, **kwargs):
            if args[0] == 'gitcode':
                data = [] if '/comments' in args[-1] else scope
                if '/comments' in args[-1]:
                    data = [dict(id=1,body='https://example.invalid/run/15')]
                return json.dumps(data).encode()
            self.assertEqual(args[0], 'claude')
            self.assertEqual(kwargs['cwd'], self.root)
            self.assertEqual(args[args.index('--add-dir') + 1], str(self.root.parent))
            self.assertNotIn('/old server/skills', args)
            if '--tools' in args:
                return json.dumps(dict(result=json.dumps(review))).encode()
            actions.append(args[-1])
            decision = backfill.read(self.folder / 'review.json')['decision']
            if decision == 'match':
                (self.batch/'pr-body.md').write_text(scope['body'])
                put(self.batch/'api-loop/result.json',dict(results=[dict(api='scale',
                    device_validation=dict(cuda=dict(run_id=15,run_attempt=1)))]))
            elif decision == 'repair':
                self.assertIn('subagent', actions[-1])
                self.assertIn('原 PR !123', actions[-1])
                self.assertEqual(kwargs['env']['CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS'], '0')
                request = 'api-loop/new/step1-request.json'
                manifest = (self.batch/request).parent/'manifest.json'
                put(manifest, dict(source_commit='repair-commit',results=[dict(api='scale')]))
                put(self.batch/request, dict(request_id='new',manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest()))
                put(self.batch/'review-handling.json',dict(gpu_returns={f'15/1/{self.digest}':dict(
                    status='awaiting_retest', repair_head='repair-commit', retest_request=request)}))
                scope['body']='|GPU| https://example.invalid/run/15 | pending retest |'
                (self.batch/'pr-body.md').write_text(scope['body'])
                if push:
                    scope['head']['sha']='repair-commit'
            else:
                put(self.batch/'review-handling.json',dict(gpu_returns={f'15/1/{self.digest}':dict(
                    status='awaiting_evidence',
                    source_commit='source', agentname='original',reason='see review',next_evidence='req2')}))
                scope['head']['sha']='repair-commit'
            return json.dumps(dict(result='done')).encode()
        with patch.object(backfill.subprocess,'check_output',side_effect=fake):
            status=backfill.process(self.folder,self.root,42)
        self.assertEqual(len(actions),1)
        return status

    def test_warmup_hides_first_result(self):
        review = comparison()
        case = review['cases'][0]
        case['gpu']['observation'] = 'Discard first result and assert the warmed-up result'
        case['npu']['observation'] = 'Assert the first result before warmup'
        case.update(execution_logic='mismatch', reason='GPU can miss a wrong initial result.')
        self.assertEqual(self.exercise(review), 'awaiting_retest')
        self.assertEqual(backfill.read(self.folder/'readback.json')['head'], 'repair-commit')
        affected, other = backfill.read(self.batch/'api-loop/result.json')['results']
        self.assertEqual((affected['next_step'], other['next_step']), ('step0.1', 'step4'))
        self.assertIn('GPU can miss a wrong initial result.', affected['notes'])
        affected['next_step'] = 'step1'
        put(self.batch/'api-loop/result.json', dict(results=[affected, other]))
        backfill.route_testcase_repair(self.batch, self.folder, backfill.read(self.folder/'review.json'))
        self.assertEqual(backfill.read(self.batch/'api-loop/result.json')['results'][0]['next_step'], 'step1')
        self.assertEqual(backfill.read(self.batch/'adapt-information.json')['api-status'],
                         {'canonical.scale':'补充testcase', 'other':'支持'})
        self.assertEqual(backfill.read(self.folder/'before-step0.1.json')[0]['next_step'], 'step4')

    def test_different_sync_same_behavior(self):
        self.assertEqual(self.exercise(comparison()), 'published')

    def test_same_calls_different_functional_coverage(self):
        review = comparison()
        case = review['cases'][0]
        case['gpu']['observation'] = 'Scale once, then check shape only'
        case['npu']['observation'] = 'Scale once, then check the numerical result'
        case.update(functionality='mismatch', reason='A wrong value with the right shape passes GPU.')
        self.assertEqual(self.exercise(review), 'awaiting_retest')

    def test_handoff_without_remote_repair_does_not_complete(self):
        review = comparison()
        review['cases'][0]['functionality'] = 'mismatch'
        with self.assertRaisesRegex(ValueError, 'Repair commit not confirmed'):
            self.exercise(review, push=False)
        self.assertFalse((self.folder/'readback.json').exists())

    def test_resume_after_push_uses_original_review(self):
        review = comparison()
        review['cases'][0]['functionality'] = 'mismatch'
        self.assertEqual(self.exercise(review), 'awaiting_retest')
        self.assertEqual(self.exercise(None, initial_head='repair-commit'), 'awaiting_retest')

    def test_incomplete_evidence(self):
        review = comparison()
        review['cases'][0].update(functionality='insufficient', execution_logic='insufficient',
                                  reason='NPU trace absent', npu={})
        self.assertEqual(self.exercise(review), 'awaiting_evidence')

    def test_unknown_path_with_known_contract_needs_evidence(self):
        review = comparison()
        review['cases'][0].update(execution_logic='insufficient',
                                  reason='The tested contract matches, but backend selection was not recorded.')
        self.assertEqual(self.exercise(review), 'awaiting_evidence')

    def test_previous_revision_mismatch_does_not_rewind_current_batch(self):
        review = comparison()
        review['cases'][0]['functionality'] = 'mismatch'
        self.assertEqual(self.exercise(review, initial_head='new'), 'awaiting_evidence')
        self.assertEqual(backfill.read(self.batch/'api-loop/result.json')['results'][0]['next_step'], 'step4')

    def test_unrelated_head_change(self):
        self.assertEqual(self.exercise(comparison(),initial_head='someone-else'),'awaiting_evidence')

    def test_incomplete_review_fails(self):
        with self.assertRaises(ValueError):
            backfill.review_decision(comparison(), ['scale','update'])
