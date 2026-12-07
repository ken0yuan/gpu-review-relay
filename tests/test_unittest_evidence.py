import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'api-adaptation/scripts'))
import step1_wsl_gpu as gpu
from step1_unittest_evidence import git_blob


class NativeArtifacts(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.art = Path(self.temp) / 'run/evidence/artifacts-1'
        self.art.mkdir(parents=True)
        self.blob = b'test source'
        self.file = 'test/a.py'
        self.raw = json.dumps(dict(torch_index='url/nightly/cu132',
                                   files={self.file: hashlib.sha256(self.blob).hexdigest()},
                                   results=[dict(api='demo', test_files=[self.file])])).encode()
        self.tree = {self.file:git_blob(self.blob), 'step1-manifest.json':git_blob(self.raw)}
        self.enterContext(patch.object(gpu, 'api', side_effect=self.lookup))
        self.state = dict(head_sha='a'*40, branch='check/example', cuda_build='cu132', run_id=55)
        self.run = dict(id=55, head_sha='a'*40, head_branch='check/example', run_attempt=1,
                        event='workflow_dispatch', html_url='run/55')
        self.env = dict(device_kind='GPU', device_model='GPU model', gpu_count=1,
                        cuda_version='13.2', torch_version='2.16.0.dev1+cu132')
        self.write('environment.json', self.env)
        (self.art/'commit.txt').write_text(self.run['head_sha'])
        (self.art/'selected-files.txt').write_text(self.file)
        (self.art/'selected-test-ids.txt').write_text('test.a.C.good\ntest.a.C.other')
        self.outcomes()

    def lookup(self, path):
        if path == 'git/blobs/' + git_blob(self.blob):
            return dict(content=base64.b64encode(self.blob).decode())
        self.assertEqual(path, 'git/trees/' + self.run['head_sha'] + '?recursive=1')
        return dict(tree=[dict(type='blob', path=k, sha=v) for k,v in self.tree.items()])

    def write(self, name, data):
        (self.art/name).write_text(json.dumps(data))

    def outcomes(self, tag=''):
        totals = dict(tests=2, failures=int(tag=='failure'), errors=0, skipped=int(tag=='skipped'))
        status = int(tag=='failure')
        self.write('unittest-summary.json', dict(tests_run=2, failures=totals['failures'], errors=0,
                                                skipped=totals['skipped'], junit=totals))
        self.write('execution-result.json', dict(self.env, test_started=True, junit_generated=True,
                                                selected_files=[self.file], test_exit_code=status, junit=totals))
        (self.art/'test-exit-code.txt').write_text(str(status))
        case = '<testcase classname="test.a.C" file="/tmp/imports/_gpu_tests/a.py" name="{}">{}</testcase>'
        child = '<' + tag + '/>' if tag else ''
        (self.art/'junit.xml').write_text('<testsuite>'+case.format('good','')+case.format('other',child)+'</testsuite>')

    def analyze(self):
        return gpu.analyze(self.raw, self.state, self.run, self.art)

    def test_native_results_without_tar_or_cached_bundle(self):
        for tag,expected in [('', 'pass'), ('failure', 'fail'), ('skipped', 'partial')]:
            with self.subTest(tag=tag):
                self.outcomes(tag)
                report = self.analyze()
                self.assertEqual(report['execution'], expected, report.get('reason'))
                self.assertEqual(sum(report['results'][0]['counts'].values()), 2)
                self.assertTrue(report['unittest_receipt'])

    def test_duplicate_id_cannot_replace_a_missing_case(self):
        (self.art/'selected-test-ids.txt').write_text('test.a.C.good\ntest.a.C.good')
        self.assertEqual(self.analyze()['execution'], 'blocked')

    def test_foreign_manifest_is_blocked(self):
        self.tree['step1-manifest.json'] = '0'*40
        self.assertEqual(self.analyze()['execution'], 'blocked')
