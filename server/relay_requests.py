"""Executed on the source server via connection.py with the current AI_LOOP root as r."""
from collections import defaultdict
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing
import subprocess
import tempfile
import zipfile


def temp_path(**kwargs):
    with tempfile.NamedTemporaryFile(delete=False, **kwargs) as handle:
        return handle.name


def read(path):
    return json.loads(path.read_bytes())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(base, relative):
    path = base / relative
    require(path.resolve() == path and path.is_relative_to(base), f'Unexpected path: {path}')
    return path


def job_base(job):
    path = Path(job['path'])
    parts = path.relative_to(r / 'data/run_data').parts
    require(len(parts) >= 2 and path.name == 'step1-request.json' and path.parent.name == job['name'],
            'Unexpected request path')
    regular(r, path.relative_to(r))
    base = path.parent
    require(read(path)['manifest_sha256'] == job['digest'] ==
            hashlib.sha256(regular(base, 'manifest.json').read_bytes()).hexdigest(), 'Request digest changed')
    return base


def validate_report(base, job, report):
    require(str(report['run_id']) == str(job['run']) and report['manifest_sha256'] == job['digest']
            and report['device'] == 'cuda' and report['branch'] == 'check/' + job['name']
            and re.fullmatch('[a-f0-9]{40}', report['head_sha'])
            and type(report['run_attempt']) is int and report['run_attempt'] > 0, 'GPU report identity mismatch')
    if job.get('runner_head'):
        require(report['head_sha'] == job['runner_head'], 'GPU runner SHA mismatch')
    else:
        state = read(regular(base, 'submission.json'))
        require(str(state['run_id']) == str(job['run']) and state['head_sha'] == report['head_sha']
                and state['branch'] == report['branch'], 'GPU report disagrees with returned submission')


def check_npu_export(batch, base, manifest, digest):
    """Check the immutable inputs, even before the tests have a Git commit."""
    rows = {row['api']: row for row in read(regular(batch, 'api-loop/result.json'))['results']}
    expected = {}
    current = {}
    refs = manifest['npu_snapshots']
    require(refs and set(refs) == {row['api'] for row in manifest['results']}, 'Incomplete NPU snapshots')
    for entry in manifest['results']:
        api = entry['api']
        raw = regular(batch, refs[api]['path']).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == refs[api]['sha256'], 'NPU snapshot checksum mismatch')
        snap = json.loads(raw)
        require(snap['api'] == api and snap['test_files'] == entry['test_files']
                and set(snap['test_files']).issubset(snap['files']), 'NPU test scope mismatch')
        for name, sha in snap['files'].items():
            require(expected.setdefault(name, sha) == sha, 'Inconsistent shared NPU file')
        row = rows.get(api, {})
        npu = row.get('device_validation', {}).get('npu', {})
        if row.get('test_files') == snap['test_files'] and npu.get('handoff_files') == snap['files']:
            current[api] = snap['files']
    require(expected == manifest['files'], 'GPU files differ from accepted NPU snapshots')
    with zipfile.ZipFile(regular(base, 'bundle.zip')) as archive:
        require(hashlib.sha256(archive.read('manifest.json')).hexdigest() == digest, 'Bundle manifest mismatch')
        for name, sha in expected.items():
            require(hashlib.sha256(archive.read('tests/' + name)).hexdigest() == sha, 'Bundle hash mismatch: ' + name)
    return current


def discover_request(batch, path, registered_sha, number, pr):
    base = path.parent
    ticket = read(regular(batch, path.relative_to(batch)))
    if ticket.get('status') not in ('needs_workstation', 'running', 'result_received'):
        return
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', base.name) and '..' not in base.name and
            not base.name.endswith(('.', '.lock')) and
            not re.fullmatch(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', base.name, re.I),
            'Request name cannot be used as a Git branch and Windows run directory')
    manifest_path = regular(base, 'manifest.json')
    manifest = read(manifest_path)
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    require(manifest['device'] == 'cuda' and digest == ticket['manifest_sha256'] == registered_sha, 'CUDA manifest digest mismatch')
    require(ticket['type'] == 'step1_wsl_gpu' and ticket['schema_version'] == 1 and
            ticket['branch'] == 'check/' + base.name, 'Unexpected request schema or branch')

    # A copied ticket retains absolute export paths. Bind their common original
    # root to the *discovered* relative request, never read from the old prefix.
    old_request = Path(ticket['request_path'])
    relative = path.relative_to(r.parent)
    old_root = old_request.parents[len(relative.parts)-1]
    require(old_request.is_absolute() and '..' not in old_request.parts and old_root / relative == old_request,
            'Ticket and discovered request differ')
    source = ticket['source']
    require(Path(source['output']) == old_request.parent and
            Path(source['skill_dir']) == old_root / 'api-adaptation', 'Unexpected ticket source')
    old_batch = old_root / batch.relative_to(r.parent)
    config = regular(batch, Path(source['config']).relative_to(old_batch))
    repo = Path(read(batch / 'basic_information.json')['torch_npu_latest_source'])
    if repo.is_relative_to(old_root):
        repo = r.parent / repo.relative_to(old_root)
    repo = r / repo
    commit = manifest['source_commit']
    head = pr['head']['sha'] if pr else commit
    require(re.fullmatch('[a-f0-9]{40}', commit) and re.fullmatch('[a-f0-9]{40}', head), 'Invalid Git revision')
    needs_reexport = False
    pinned = 'npu_snapshots' in manifest
    current = check_npu_export(batch, base, manifest, digest) if pinned else {}
    if pinned and not current:
        if not ticket.get('run_id'):
            raise ValueError('NPU inputs changed; use the request for the new tests')
        number, pr, head = None, None, commit  # Collect this run as historical evidence.
    if head != commit and not pinned:
        trees = subprocess.run(['git', '-C', str(repo), 'rev-parse', commit+'^{tree}', head+'^{tree}'],
                               capture_output=True, text=True)
        revisions = trees.stdout.splitlines()
        if trees.returncode or len(revisions) != 2 or revisions[0] != revisions[1]:
            if ticket.get('run_id'):
                head = commit  # Existing runs still belong to their original source.
            else:
                needs_reexport = True
    matched = set()
    files = manifest['files']
    for name, sha in files.items():
        require(not Path(name).is_absolute() and '..' not in Path(name).parts, 'Invalid manifest filename')
        if pinned and not pr:
            continue
        try:
            data = subprocess.check_output(['git', '-C', str(repo), 'show', head + ':' + name], stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            if needs_reexport or pinned:
                continue
            raise
        if hashlib.sha256(data).hexdigest() == sha:
            matched.add(name)
        elif not needs_reexport and not pinned:
            raise ValueError('Source hash mismatch: ' + name)
    if pinned and pr:
        current = {api: paths for api, paths in current.items() if matched.issuperset(paths)}
        if not current:
            if not ticket.get('run_id'):
                raise ValueError('Published PR has no matching GPU tests; use the current request')
            number, head = None, commit
    if needs_reexport:
        raise ValueError(f'PR !{number}: request source {commit} differs from published head {head}; '
                         f'{len(matched)}/{len(files)} manifest files match the head. Re-export for this head.')
    job = dict(pr=number, head=head, source_commit=commit, path=str(path), name=base.name, digest=digest,
               status=ticket['status'], run=ticket.get('run_id'), run_attempt=ticket.get('run_attempt'),
               runner_head=ticket.get('head_sha'), config=str(config), remote_skill_root=str(r.parent))
    if pinned:
        job['current_apis'] = list(current)
    if job['run'] is not None:
        require(re.fullmatch('[1-9][0-9]*', str(job['run'])), 'Invalid run ID')
    if job['status'] == 'result_received':
        target = regular(base, 'evidence/report.json')
        if ticket.get('report'):
            require(Path(ticket['report']) in (target, old_request.parent / 'evidence/report.json'),
                    'Unexpected ticket evidence path')
        report = read(target)
        validate_report(base, job, report)
        require(job['run_attempt'] in (None, report['run_attempt']), 'Ticket and report attempts differ')
        job.update(runner_head=report['head_sha'], run_attempt=report['run_attempt'])
    return job


def discover():
    registry = regular(r, 'data/gpu-requests.sqlite3')
    if not registry.exists():
        return []
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True, timeout=20)) as db:
        entries = db.execute('SELECT request_path, manifest_sha256 FROM requests ORDER BY request_path').fetchall()
    jobs = []
    prs = {}
    for relative, sha in entries:
        try:
            require(not Path(relative).is_absolute(), 'Registry requires a root-relative request_path')
            path = regular(r, relative)
            parts = path.relative_to(r / 'data/run_data').parts
            require(len(parts) >= 2 and path.name == 'step1-request.json', 'Invalid registered request path')
            batch = r / 'data/run_data' / parts[0]
            # The request path is already known. A publication receipt is only
            # needed for PR validation and backfill; no number is inferred from a name.
            receipt_path = regular(batch, 'pr.json')
            number = None
            if receipt_path.exists():
                receipt = read(receipt_path)
                if receipt.get('number') is not None:
                    number = str(receipt['number'])
                    require(number.isdigit() and receipt.get('repository') == 'Ascend/pytorch',
                            'Invalid publication receipt')
                    if number not in prs:
                        prs[number] = json.loads(subprocess.check_output(
                            ['gitcode', 'api', 'repos/Ascend/pytorch/pulls/' + number], timeout=50))
            job = discover_request(batch, path, sha, number, prs.get(number))
            if job and (not number or prs[number]['state'] == 'open' or job.get('run')):
                jobs.append(job)
        except (IndexError, KeyError, TypeError, OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
            jobs.append(dict(rejected=relative, reason=str(exc)))
    # The GitHub branch and Windows run cache both derive from the output name.
    # A collision between batches must not let one request reuse the other's run.
    names = defaultdict(list)
    for index, job in enumerate(jobs):
        if 'name' in job:
            names[job['name'].casefold()].append(index)
    for group in names.values():
        if len(group) == 1:
            continue
        active = [index for index in group if jobs[index].get('run')]
        paths = ', '.join(jobs[index]['path'] for index in group)
        for index in group:
            if [index] != active:  # A later name collision must not strand an existing run.
                jobs[index] = dict(rejected=jobs[index]['path'], reason='Conflicting output name across requests: ' + paths)
    return jobs


def update_ticket(job, values):
    base = job_base(job)
    path = base / 'step1-request.json'
    ticket = read(path)
    if ticket.get('run_id'):
        require(str(ticket['run_id']) == str(values['run_id']), 'Ticket run ID changed')
    if ticket['status'] == 'result_received' and values['status'] != 'result_received':
        raise ValueError('Result already returned')
    ticket.update(values)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=base, delete=False) as stage:
        json.dump(ticket, stage, ensure_ascii=False, indent=2)
    os.replace(stage.name, path)


def receive(job, temp, digest):
    base = job_base(job)
    require(hashlib.sha256(Path(temp).read_bytes()).hexdigest() == digest, 'Return archive checksum mismatch')
    with zipfile.ZipFile(temp) as archive:
        report = json.loads(archive.read('evidence/report.json'))
        validate_report(base, job, report)
        ticket = read(base / 'step1-request.json')
        require(str(ticket.get('run_id')) == str(job['run']), 'Ticket run changed before return')
        if ticket['status'] == 'result_received':
            previous = read(regular(base, 'evidence/report.json'))
            require(previous == report, 'Different evidence already returned; rediscover the ticket')
            return
        state, run = (json.loads(archive.read(n)) for n in ('submission.json', 'run.json'))
        require(str(state['run_id']) == str(run['id']) == str(job['run']) and
                state['head_sha'] == run['head_sha'] == report['head_sha'] and
                state['branch'] == run['head_branch'] == report['branch'] and
                run['run_attempt'] == report['run_attempt'], 'Inconsistent GitHub return archive')
        for name in archive.namelist():
            require(name in ('submission.json', 'run.json') or name.startswith('evidence/'), 'Unexpected return file')
            dest = regular(base, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as stage:
                stage.write(archive.read(name))
            os.replace(stage.name, dest)
    update_ticket(job, dict(status='result_received', run_id=job['run'], head_sha=report['head_sha'],
                            run_attempt=report['run_attempt'], execution=report['execution'],
                            report=str(base / 'evidence/report.json')))
