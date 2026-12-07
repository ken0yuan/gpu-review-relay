"""Offline migration coverage. Real Step1 and SSH framing, simulated external services."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import connection
import jobs
import relay


class Channel:
    """Run exactly the Python command sent by the interactive-shell transport locally."""
    closed = False

    def sendall(self, command):
        if command.startswith('stty'):
            return
        python, flag, execute, wrapper = shlex.split(command)
        assert (python, flag, execute) == ('python3','-B','-c')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            exec(wrapper, {})
        self.data = output.getvalue().encode()

    def recv_ready(self):
        return bool(self.data)

    def recv(self, size):
        data, self.data = self.data, b''
        return data


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf8')


class CLI(unittest.TestCase):
    def test_selected_skill_installation(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Windows skills'
            shutil.copytree(connection.w/'api-adaptation/scripts', root/'api-adaptation/scripts',
                            ignore=shutil.ignore_patterns('__pycache__'))
            cli = ['--ssh-host','gpu-moved','--remote-skill-root','/srv/other skills','--local-skill-root',str(root)]
            script = ('import sys; from pathlib import Path; from connection import Connection,parser; '
                      'c=Connection(parser("test").parse_args()); '
                      'assert Path(c.gpu.__file__).parents[2]==Path(sys.argv[-1]); '
                      'assert c.host=="gpu-moved" and c.root=="/srv/other skills"')
            subprocess.run([sys.executable,'-B','-c',script,*cli],cwd=connection.w, check=True)


    @unittest.skipUnless(os.name == 'nt', 'Windows entry point')
    def test_cli_from_an_unrelated_working_directory(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workstation, skills = root/'relay copy', root/'other skills'
            (workstation/'server').mkdir(parents=True)
            for name in ('relay.py','connection.py','password_auth.py','jobs.py','server/relay_requests.py'):
                shutil.copyfile(connection.w/name,workstation/name)
            scripts = skills/'api-adaptation/scripts'
            scripts.mkdir(parents=True)
            (scripts/'step1_wsl_gpu.py').write_text('def api(path): raise AssertionError(path)\n')
            (scripts/'step1_wsl_bridge.py').write_text(
                "class NativeClient:\n def __init__(self, host): assert host=='new-host'\n def close(self): pass\n"
                "class SourceShell:\n def __init__(self,c,p): pass\n def upload(self,path,data): pass\n"
                " def call(self,code,**kwargs):\n  if 'NamedTemporaryFile' in code: return '/tmp/fake.py'\n"
                "  if 'unlink' in code: return True\n  import base64,zlib,ast\n"
                "  payload=ast.literal_eval(code.split('b64decode(')[1].split(')')[0])\n"
                "  assert b'/srv/new skills' in zlib.decompress(base64.b64decode(payload))\n  return []\n")
            subprocess.run([sys.executable,'-B',str(workstation/'relay.py'),'--ssh-host','new-host',
                            '--remote-skill-root','/srv/new skills','--local-skill-root',str(skills)],
                           cwd=root, check=True)
            self.assertTrue((workstation/'queue').is_dir())
            self.assertFalse((root/'queue').exists())


@unittest.skipUnless(sys.platform == 'linux', 'simulated source uses Linux paths and flock')
class Migration(unittest.TestCase):
    def setUp(self):
        import fcntl
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp/'server B'/'skills'
        self.ai = self.root/'AI_LOOP'
        self.batch = self.ai/'data/run_data/demo'
        self.name = 'wsl-publish-261127'
        self.base = self.batch/'exports'/self.name
        self.ticket = self.base/'step1-request.json'
        self.branch = 'check/'+self.name
        self.station = self.tmp/'station'
        self.station.mkdir()
        self.source, self.head = 'a'*40, 'b'*40
        self.testfile = 'test/test_demo.py'
        self.code = b'def test_demo(): pass\n'
        self.sha = hashlib.sha256(self.code).hexdigest()
        manifest = dict(device='cuda', python_minor=[3,11], torch_index='https://download.pytorch.org/whl/nightly/cu132',
                        files={self.testfile:self.sha}, source_commit=self.source,
                        results=[dict(api='demo',test_files=[self.testfile])])
        put(self.base/'manifest.json', manifest)
        self.raw = (self.base/'manifest.json').read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        with zipfile.ZipFile(self.base/'bundle.zip','w') as z:
            z.writestr('manifest.json',self.raw)
            z.writestr('tests/'+self.testfile,self.code)
            z.writestr('requirements.txt',b'')
        old = Path('/former/installation')
        saved = old/self.base.relative_to(self.root)
        self.old = saved
        put(self.ticket, dict(type='step1_wsl_gpu',schema_version=1,manifest_sha256=self.digest,
            request_path=str(saved/'step1-request.json'),status='needs_workstation',branch=self.branch,
            source=dict(skill_dir=str(old/'api-adaptation'),output=str(saved),config=str(old/self.batch.relative_to(self.root)/'config.json'))))
        put(self.batch/'basic_information.json', dict(torch_npu_latest_source=str(old/'AI_LOOP/source')))
        put(self.batch/'config.json', {})
        put(self.batch/'pr.json',dict(repository='Ascend/pytorch',number=42))
        self.pr_state = 'open'
        self.block = self.enterContext((self.ai/'data/.pr-review-cycle.lock').open('a'))
        fcntl.flock(self.block, fcntl.LOCK_EX)
        args = connection.parser('test').parse_args(['--ssh-host','moved-test','--remote-skill-root',str(self.root)])
        self.conn = connection.Connection(args)
        self.conn.gpu.register_existing(self.ticket)
        client = self.enterContext(patch.object(self.conn.bridge, 'NativeClient'))
        client.return_value.invoke_shell.return_value = Channel()
        self.enterContext(self.conn.session())
        client.assert_called_once_with('moved-test')
        self.dispatched = 0
        self.api_calls = []
        self.exists = False
        self.enterContext(patch.object(self.conn.gpu, 'api', side_effect=self.github))
        self.enterContext(patch.object(self.conn.gpu, 'gh', side_effect=self.artifact))
        self.enterContext(patch('subprocess.check_output',side_effect=self.server_command))
        self.run = dict(id=75, head_sha=self.head, head_branch=self.branch, run_attempt=1, status='completed',
                        conclusion='success', path='.github/workflows/'+self.conn.gpu.WORKFLOW,
                        event='workflow_dispatch',html_url='https://example.invalid/run/75')

    def server_command(self, args, **kwargs):
        if args == ['gitcode','api','repos/Ascend/pytorch/pulls/42']:
            return json.dumps(dict(state=self.pr_state,head=dict(sha=self.source))).encode()
        self.assertEqual(args, ['git','-C',str(self.ai/'source'),'show',self.source+':'+self.testfile])
        return self.code

    def github(self, path, payload=None):
        self.api_calls.append(path)
        if path == 'actions/runs/75':
            return self.run
        if path.startswith('contents/step1-manifest.json?ref='):
            self.assertEqual(path.split('=')[-1],self.head)
            return dict(content=base64.b64encode(self.raw).decode())
        if '/runs?' in path:
            return dict(workflow_runs=[self.run] if self.exists else [])
        if path.endswith('/dispatches'):
            self.dispatched += 1
            self.exists = True
            return dict(workflow_run_id=75)
        if path == 'git/ref/heads/'+self.branch:
            if self.exists:
                return dict(object=dict(sha=self.head))
            raise RuntimeError('404 Not Found')
        fixtures = {'':dict(default_branch='main'),'git/ref/heads/main':dict(object=dict(sha='base')),
                    'git/commits/base':dict(tree=dict(sha='tree')),'git/trees/tree?recursive=1':dict(tree=[]),
                    'git/blobs':dict(sha='blob'),'git/trees':dict(sha='new-tree'),
                    'git/commits':dict(sha=self.head),'git/refs':dict(object=dict(sha=self.head))}
        return fixtures[path]

    def artifact(self, *args):
        self.assertEqual(args[:3], ('run','download','75'))
        dest = Path(args[-1])
        (dest/'commit.txt').write_text(self.head)
        (dest/'selected-files.txt').write_text(self.testfile)
        (dest/'junit.xml').write_text('<testsuite/>')
        audit = dict(manifest_sha256=self.digest, run_flag='1', environment=dict(cuda_available=True,
                     cuda_build='13.2',torch='2.15.0.dev20261101+cu132',gpu_name='fake GPU'),
                     files={self.testfile:dict(sha256=self.sha,selected_device='cuda',collected=1)},
                     reports=[dict(nodeid=self.testfile+'::test_demo',when=phase,outcome='passed',wasxfail=False)
                              for phase in ('setup','call','teardown')])
        raw = json.dumps(audit).encode()
        with tarfile.open(dest/'test-output.tar.gz','w:gz') as tar:
            info = tarfile.TarInfo('step1-audit.json')
            info.size = len(raw)
            tar.addfile(info,io.BytesIO(raw))

    def queue(self):
        return jobs.read(next((self.station/'queue').glob('*.json')))

    def assert_return(self):
        relay.poll(self.conn, self.station)
        self.assertEqual(self.queue().get('last_error'), None)
        self.assertEqual(self.queue()['phase'], 'queued')
        self.assertEqual(jobs.read(self.ticket)['status'], 'result_received')
        report = jobs.read(self.base/'evidence/report.json')
        self.assertEqual((report['execution'], report['run_id']), ('pass',75))
        request = jobs.read(self.base/'gpu-pr-backfill-75/request.json')
        self.assertEqual((request['remote_skill_root'], request['config']), (str(self.root), str(self.batch/'config.json')))

    def test_new_then_received_on_empty_station(self):
        self.assert_return()
        self.assertEqual(self.dispatched, 1)
        self.station = self.tmp/'another station'
        self.station.mkdir()
        # Historical result receipt can lack runner SHA and still name the former report directory.
        ticket = jobs.read(self.ticket)
        ticket.pop('head_sha')
        ticket['report'] = str(self.old/'evidence/report.json')
        put(self.ticket, ticket)
        self.api_calls.clear()
        self.assert_return()
        (self.base/'gpu-pr-backfill-75/status').write_text('published')
        for _ in range(2):
            relay.poll(self.conn,self.station)
            self.assertEqual(self.queue()['phase'], 'published')
        self.assertEqual(self.api_calls, [])
        self.assertFalse((self.station/'runs').exists())

    def test_running_without_bundle_or_local_queue(self):
        put(self.ticket, dict(jobs.read(self.ticket),status='running',run_id=75))
        (self.base/'bundle.zip').unlink()
        self.assert_return()
        self.assertEqual(self.dispatched, 0)
        self.assertEqual(jobs.read(self.station/'runs'/self.name/'submission.json')['cuda_build'],'cu132')

    def test_dispatch_succeeded_before_ticket_was_updated(self):
        self.exists = True
        self.assert_return()
        self.assertEqual(self.dispatched, 0)

    def test_wrong_github_identity_stays_pending(self):
        self.run['head_branch'] = 'other'
        put(self.ticket, dict(jobs.read(self.ticket),status='running',run_id=75))
        with self.assertLogs(level='ERROR'):
            relay.poll(self.conn,self.station)
        self.assertIn('identity', self.queue()['last_error'])
        self.assertEqual(self.dispatched, 0)
        self.assertFalse((self.base/'evidence').exists())

    def test_before_publication_then_handoff_after_receipt(self):
        receipt = self.batch/'pr.json'
        receipt.unlink()
        relay.poll(self.conn, self.station)
        self.assertEqual(self.queue()['phase'], 'awaiting_pr')
        self.assertEqual(jobs.read(self.ticket)['status'], 'result_received')
        self.assertEqual(self.dispatched, 1)
        self.api_calls.clear()
        put(receipt, dict(repository='Ascend/pytorch',number=42))
        relay.poll(self.conn, self.station)
        self.assertEqual(self.queue()['phase'], 'queued')
        self.assertEqual(self.api_calls, [])
        self.assertEqual(self.dispatched, 1)

    def test_tracking_closes_while_an_accepted_run_is_in_progress(self):
        self.run['status'] = 'in_progress'
        relay.poll(self.conn, self.station)
        self.assertEqual(self.queue()['phase'], 'running')
        self.pr_state = 'closed'
        self.run['status'] = 'completed'
        self.assert_return()
        self.assertEqual(self.dispatched, 1)

    def test_old_return_cannot_replace_a_newer_attempt(self):
        self.assert_return()
        local_job = self.queue()['job']
        report_path = self.base/'evidence/report.json'
        newer_report = dict(jobs.read(report_path), run_attempt=2)
        put(report_path, newer_report)
        put(self.ticket, dict(jobs.read(self.ticket), run_attempt=2))
        with self.assertRaisesRegex(RuntimeError, 'Different evidence already returned'):
            relay.archive(self.conn, local_job, self.station/'runs'/self.name)
        self.assertEqual(jobs.read(report_path), newer_report)
        self.assertEqual(jobs.read(self.ticket)['run_attempt'], 2)

    def test_ambiguous_branch_never_redispatches(self):
        self.exists = True
        api = self.github
        def ambiguous(path, *args):
            if '/runs?' in path:
                return dict(workflow_runs=[self.run, dict(self.run, id=76)])
            return api(path, *args)
        with patch.object(self.conn.gpu, 'api', side_effect=ambiguous), self.assertLogs(level='ERROR'):
            relay.poll(self.conn, self.station)
        self.assertIn('no unique GPU run', self.queue()['last_error'])
        self.assertEqual(self.dispatched, 0)

    def test_wrong_report_or_path_is_rejected_before_handoff(self):
        self.assert_return()
        ticket = jobs.read(self.ticket)
        put(self.ticket,dict(ticket, report='/outside/report.json'))
        self.assertIn('evidence path',jobs.discover(self.conn)[0]['reason'])
        put(self.ticket,ticket)
        report = jobs.read(self.base/'evidence/report.json')
        put(self.base/'evidence/report.json',dict(report,run_id=2))
        self.assertIn('identity mismatch',jobs.discover(self.conn)[0]['reason'])
