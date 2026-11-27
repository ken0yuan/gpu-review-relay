"""Executed on the source server via connection.py with the current AI_LOOP root as r."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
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
    require(len(parts) == 5 and parts[1:3] == ('api-loop', 'reports') and
            parts[-2:] == (job['name'], 'step1-request.json'), 'Unexpected request layout')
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


def discover_request(batch, path, number, pr):
    base = path.parent
    ticket = read(regular(batch, path.relative_to(batch)))
    if ticket.get('status') not in ('needs_workstation', 'running', 'result_received'):
        return
    manifest_path = regular(base, 'manifest.json')
    manifest = read(manifest_path)
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    require(manifest['device'] == 'cuda' and digest == ticket['manifest_sha256'], 'CUDA manifest digest mismatch')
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
    commit, head = manifest['source_commit'], pr['head']['sha']
    require(re.fullmatch('[a-f0-9]{40}', commit) and re.fullmatch('[a-f0-9]{40}', head), 'Invalid Git revision')
    if head != commit:
        trees = subprocess.run(['git', '-C', str(repo), 'rev-parse', commit+'^{tree}', head+'^{tree}'],
                               capture_output=True, text=True)
        revisions = trees.stdout.splitlines()
        if trees.returncode or len(revisions) != 2 or revisions[0] != revisions[1]:
            if not ticket.get('run_id'):
                return
            head = commit
    for name, sha in manifest['files'].items():
        require(not Path(name).is_absolute() and '..' not in Path(name).parts, 'Invalid manifest filename')
        data = subprocess.check_output(['git', '-C', str(repo), 'show', head + ':' + name])
        require(hashlib.sha256(data).hexdigest() == sha, 'Source hash mismatch: ' + name)
    job = dict(pr=number, head=head, source_commit=commit, path=str(path), name=base.name, digest=digest,
               status=ticket['status'], run=ticket.get('run_id'), run_attempt=ticket.get('run_attempt'),
               runner_head=ticket.get('head_sha'), config=str(config), remote_skill_root=str(r.parent))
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


def discover(pending=()):
    jobs = []
    pending = set(pending)
    pending_prs = {number for number, _, _ in pending}
    for row in read(r / 'data/pr-tracking.json'):
        number = row['pr_url'].rsplit('/', 1)[-1]
        if not number.isdigit() or (row['pr_status'] != 'open' and number not in pending_prs):
            continue
        try:
            recorded = Path(row['run_data'])
            if recorded.is_absolute():
                require(recorded.parent.parts[-3:] == ('AI_LOOP', 'data', 'run_data'), 'Invalid tracked batch')
                recorded = Path('data/run_data') / recorded.name
            batch = regular(r, recorded)
            require(batch.parent == r / 'data/run_data', 'Invalid batch directory')
            pattern = rf'(?:pr{number}-(?:review|revisit)-gpu-[A-Za-z0-9_.-]+|review[0-9]+-[0-9]{{8}}-{number}-gpu)'
            paths = [p for p in (batch/'api-loop/reports').glob('*/step1-request.json') if re.fullmatch(pattern, p.parent.name)]
            if not paths:
                continue
            pr = json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+number], timeout=50))
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
            jobs.append(dict(rejected=number, reason=str(exc), unavailable=True))
            continue
        open_pr = row['pr_status'] == 'open' and pr['state'] == 'open'
        for path in paths:
            try:
                job = discover_request(batch, path, number, pr)
                if job and (open_pr or (job['run'] and (number, job['name'], job['digest']) in pending)):
                    jobs.append(job)
            except (IndexError, KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
                jobs.append(dict(rejected=str(path), reason=str(exc)))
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
