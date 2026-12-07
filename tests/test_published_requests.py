"""Exercise PR ownership and SHA checks with the three request shapes from !50457."""
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from connection import Connection, parser
from server import relay_requests as server


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf8')


class PublishedRequests(unittest.TestCase):
    head = '7' * 40
    baseline = 'd' * 40

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root).resolve() / 'AI_LOOP'
        self.enterContext(patch.object(server, 'r', self.root, create=True))
        self.batch = self.root / 'data/run_data/demo'
        put(self.batch/'pr.json', dict(repository='Ascend/pytorch',number=50457))
        args = parser('test').parse_args(['--ssh-host','fixture','--remote-skill-root','/skills'])
        self.producer = Connection(args).gpu
        self.files = {f'test/test_{i}.py': f'published {i}'.encode() for i in range(30)}
        self.enterContext(patch.object(subprocess,'check_output',side_effect=self.git_or_gitcode))
        trees = subprocess.CompletedProcess([],0,stdout='old-tree\nnew-tree\n')
        self.enterContext(patch.object(subprocess,'run',return_value=trees))

    def git_or_gitcode(self, argv, **kwargs):
        if argv[0]=='gitcode':
            return json.dumps(dict(state='open',head=dict(sha=self.head))).encode()
        self.assertEqual(argv[3], 'show')
        head, name = argv[4].split(':',1)
        self.assertEqual(head,self.head)
        return self.files[name]

    def request(self, name, commit, count=24, matches=24, run=None, batch=None, register=True):
        batch = batch or self.batch
        base = batch/'exports/any/subfolder'/name
        put(batch/'basic_information.json', dict(torch_npu_latest_source='source'))
        files = {key:hashlib.sha256(data if i<matches else b'changed').hexdigest()
                 for i,(key,data) in enumerate(list(self.files.items())[:count])}
        manifest = base/'manifest.json'
        put(manifest, dict(device='cuda',source_commit=commit,files=files))
        path = base/'step1-request.json'
        put(path, dict(schema_version=1,type='step1_wsl_gpu',status='running' if run else 'needs_workstation',
                       run_id=run, manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                       request_path=str(path),branch='check/'+name,source=dict(output=str(base),
                       skill_dir=str(self.root.parent/'api-adaptation'),config=str(batch/'config.json'))))
        if register:
            self.producer.register_existing(path)
        return path

    def test_pre_pr_request_and_late_result_after_one_api_changes(self):
        (self.batch/'pr.json').unlink()
        path = self.request('pre-pr', self.baseline, count=2, register=False)
        base = path.parent
        manifest = json.loads((base/'manifest.json').read_bytes())
        manifest.update(results=[], npu_snapshots={})
        rows = []
        for index, (name, sha) in enumerate(manifest['files'].items()):
            api = f'api.{index}'
            entry = dict(api=api, test_files=[name])
            snap = self.batch/f'api-loop/attempt-{index}/snapshot.json'
            put(snap, dict(entry, files={name: sha}))
            manifest['results'].append(entry)
            manifest['npu_snapshots'][api] = dict(path=snap.relative_to(self.batch).as_posix(),
                                                  sha256=hashlib.sha256(snap.read_bytes()).hexdigest())
            rows.append(dict(entry, device_validation={'npu': {'handoff_files': {name: sha}}}))
        result = self.batch/'api-loop/result.json'
        put(result, {'results': rows})
        put(base/'manifest.json', manifest)
        raw = (base/'manifest.json').read_bytes()
        with zipfile.ZipFile(base/'bundle.zip', 'w') as bundle:
            bundle.writestr('manifest.json', raw)
            for name in manifest['files']:
                bundle.writestr('tests/'+name, self.files[name])
        ticket = json.loads(path.read_bytes())
        ticket['manifest_sha256'] = hashlib.sha256(raw).hexdigest()
        put(path, ticket)
        self.producer.register_existing(path)
        with patch.object(subprocess, 'check_output', side_effect=AssertionError('no PR or committed tests')):
            job, = server.discover()
        self.assertIsNone(job['pr'])
        self.assertEqual(job['current_apis'], ['api.0', 'api.1'])
        put(path, dict(ticket, status='running', run_id=43))
        rows[1]['device_validation']['npu']['handoff_files'] = {'test/test_1.py': 'changed'}
        put(result, {'results': rows})
        put(self.batch/'pr.json', dict(repository='Ascend/pytorch', number=50457))
        job, = server.discover()
        self.assertEqual((job['pr'], job['run'], job['current_apis']), ('50457', 43, ['api.0']))
        with zipfile.ZipFile(base/'bundle.zip', 'w') as bundle:
            bundle.writestr('manifest.json', raw)
            for name in manifest['files']:
                bundle.writestr('tests/'+name, b'wrong version')
        self.assertIn('Bundle hash mismatch', server.discover()[0]['reason'])

    def test_publish_without_pr_in_name_is_discovered(self):
        self.request('wsl-publish-261127',self.head)
        jobs=server.discover()
        self.assertEqual([(j['pr'],j['name'],j['status']) for j in jobs],
                         [('50457','wsl-publish-261127','needs_workstation')])

    def test_only_head_request_resumes_and_both_old_requests_are_explained(self):
        old=self.request('wsl-publish-261127',self.baseline)
        batch=self.request('wsl-batch-261127',self.baseline,count=30,matches=22)
        self.request('pr50457-review-gpu-7718330f',self.head,run=45935408545)
        for _ in range(2):
            jobs=server.discover()
            runnable=[j for j in jobs if 'rejected' not in j]
            self.assertEqual([j['run'] for j in runnable],[45935408545])
            blocked={j['rejected']:j['reason'] for j in jobs if 'rejected' in j}
            self.assertIn('24/24',blocked[old.relative_to(self.root).as_posix()])
            self.assertIn('22/30',blocked[batch.relative_to(self.root).as_posix()])
            self.assertIn(self.head,blocked[old.relative_to(self.root).as_posix()])

    def test_unregistered_and_unrelated_metadata_are_never_scanned(self):
        self.request('pr50457-review-gpu-not-registered',self.head,register=False)
        put(self.root/'data/pr-tracking.json', {'malformed':True})
        with patch.object(Path,'glob',side_effect=AssertionError('directory scan')), \
                patch.object(Path,'iterdir',side_effect=AssertionError('directory scan')):
            self.assertEqual(server.discover(),[])
            self.request('not-a-pr-name',self.head)
            self.assertEqual([j['name'] for j in server.discover()],['not-a-pr-name'])

    def test_export_registers_new_and_retried_requests_once(self):
        path=self.request('any-name',self.head,register=False)
        path.unlink()
        manifest=path.parent/'manifest.json'
        data=json.loads(manifest.read_bytes())
        data.update(torch_index='index',results=[dict(api='a')])
        put(manifest,data)
        cfg=self.batch/'config.json'
        put(cfg,dict(run_dir=str(self.batch),device='cuda',torch_index='index',results=str(self.batch/'result.json')))
        put(self.batch/'result.json',{})
        with patch.object(self.producer,'bundle_files',return_value=(data,manifest.read_bytes(),{})), \
                patch.object(self.producer,'export_inputs'):
            with ThreadPoolExecutor(max_workers=4) as pool:
                exports=list(pool.map(lambda _:self.producer.request(cfg,path.parent),range(8)))
            existing=dict(exports[0],status='running',run_id=654)
            put(path,existing)
            self.assertEqual(self.producer.request(cfg,path.parent),existing)
            with closing(sqlite3.connect(self.root/'data/gpu-requests.sqlite3')) as db:
                self.assertEqual(db.execute('select request_path from requests').fetchall(),
                                 [(path.relative_to(self.root).as_posix(),)])
        # A different manifest at the same path cannot replace this registration.
        put(manifest,dict(data,device='other'))
        with self.assertRaises(ValueError):
            self.producer.register_existing(path)

    def test_missing_or_invalid_registered_path_is_visible_and_isolated(self):
        gone=self.request('removed',self.head)
        gone.unlink()
        self.request('valid',self.head)
        with closing(sqlite3.connect(self.root/'data/gpu-requests.sqlite3')) as db, db:
            db.execute('insert into requests values (?,?)',('../outside/step1-request.json','bad'))
        rows=server.discover()
        self.assertEqual([j['name'] for j in rows if 'name' in j],['valid'])
        self.assertEqual(len([j for j in rows if 'rejected' in j]),2)

    def test_conflicting_github_branches_are_reported(self):
        self.request('wsl-publish-261127',self.head)
        self.request('wsl-publish-261127',self.head,batch=self.batch.parent/'other')
        findings=server.discover()
        self.assertEqual(len(findings),2)
        self.assertTrue(all('Conflicting output name' in j['reason'] for j in findings))

    def test_new_collision_does_not_strand_existing_run(self):
        self.request('shared', self.head, run=75)
        self.request('shared', self.head, batch=self.batch.parent/'other')
        rows = server.discover()
        self.assertEqual([row['run'] for row in rows if 'run' in row], [75])
        self.assertEqual(len([row for row in rows if 'rejected' in row]), 1)

    def test_wrong_hash_or_branch_stays_rejected(self):
        path=self.request('no-pr-here',self.head,matches=22)
        self.assertIn('Source hash mismatch',server.discover()[0]['reason'])
        spec=json.loads(path.read_bytes())
        put(path,dict(spec,branch='check/other'))
        self.assertIn('schema or branch',server.discover()[0]['reason'])
