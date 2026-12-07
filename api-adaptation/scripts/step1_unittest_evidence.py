"""Read native unittest artifacts emitted by the GitHub GPU workflow."""
import base64
import hashlib
import json
from pathlib import PurePosixPath
import re
import xml.etree.ElementTree as ET
import zipfile

from adaptation_target import matches_build


def read(path):
    return json.loads(path.read_bytes())


def git_blob(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def verify_sources(api, artifact, raw, files, head):
    tree = api('git/trees/' + head + '?recursive=1')
    blobs = {e['path']: e['sha'] for e in tree['tree'] if e['type'] == 'blob'}
    if tree.get('truncated') or blobs.get('step1-manifest.json') != git_blob(raw):
        raise ValueError('Run commit does not contain the complete expected manifest')
    output = artifact.parent.parent
    bundle = output.with_name(output.name + '.bundle.zip')
    # Restored workstations may only have the run ID and the server manifest.
    archive = zipfile.ZipFile(bundle) if bundle.exists() else None
    try:
        for path, expected in files.items():
            blob = blobs[path]
            data = (archive.read('tests/' + path) if archive else
                    base64.b64decode(api('git/blobs/' + blob)['content']))
            if git_blob(data) != blob or hashlib.sha256(data).hexdigest() != expected:
                raise ValueError('Run commit differs from exported file: ' + path)
    finally:
        if archive:
            archive.close()


def case_counts(artifact, selected, receipt):
    counts = {file: dict(passed=0, failed=0, skipped=0) for file in selected}
    ids = (artifact / 'selected-test-ids.txt').read_text(encoding='utf8').splitlines()
    observed = set()
    totals = dict(tests=0, failures=0, errors=0, skipped=0)
    for case in ET.parse(artifact / 'junit.xml').iter('testcase'):
        file = case.attrib['file']
        # xmlrunner records the temporary import root while classname uses test.*.
        match = re.fullmatch(r'(?:/[^\n]*/)?_gpu_tests/(.+)', file)
        if match:
            file = 'test/' + match[1]
        name = case.attrib['classname'] + '.' + case.attrib['name']
        module = '.'.join(PurePosixPath(file).with_suffix('').parts)
        if file not in selected or not name.startswith(module + '.') or name in observed:
            raise ValueError('Unmatched or duplicate JUnit case: ' + name)
        observed.add(name)
        tag = next((k for k in ('failure','error','skipped') if case.find(k) is not None), None)
        counts[file][{'failure':'failed', 'error':'failed', 'skipped':'skipped', None:'passed'}[tag]] += 1
        totals['tests'] += 1
        if tag:
            totals[{'failure':'failures', 'error':'errors', 'skipped':'skipped'}[tag]] += 1
    summary = read(artifact / 'unittest-summary.json')
    if (not observed or set(ids) != observed or len(ids) != len(observed)
            or totals != receipt['junit'] or totals != summary['junit']
            or summary['tests_run'] != totals['tests']
            or any(summary[key] != totals[key] for key in ('failures', 'errors', 'skipped'))):
        raise ValueError('Unittest selection, summary and JUnit cases disagree')
    if (receipt['test_exit_code'] == 0) != (totals['errors'] + totals['failures'] == 0):
        raise ValueError('Unittest exit code and JUnit outcomes disagree')
    return counts


def collect(artifact, raw, state, selected, api):
    manifest = json.loads(raw)
    receipt = read(artifact / 'execution-result.json')
    env = read(artifact / 'environment.json')
    if (receipt['test_started'] is not True or receipt['junit_generated'] is not True
            or receipt['test_exit_code'] != int((artifact / 'test-exit-code.txt').read_text())
            or set(receipt['selected_files']) != selected
            or receipt['device_kind'] != 'GPU' or not env['device_model'] or env['gpu_count'] < 1
            or any(receipt[k] != env[k] for k in ('device_kind','device_model','cuda_version','torch_version'))
            or 'cu' + env['cuda_version'].replace('.', '') != state['cuda_build']
            or not matches_build(env['torch_version'], manifest.get('torch_requirement', 'torch'),
                                 '/nightly/' in manifest['torch_index'])):
        raise ValueError('Unittest execution receipt or GPU environment mismatch')
    counts = case_counts(artifact, selected, receipt)
    verify_sources(api, artifact, raw, manifest['files'], state['head_sha'])
    return counts, dict(env, torch=env['torch_version'], cuda_build=env['cuda_version'], gpu_name=env['device_model'])
