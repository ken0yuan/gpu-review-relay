"""Submit a validated server ticket or reconnect it to its existing GitHub run."""
import base64
import datetime
import hashlib
import json
import re
import time

from connection import Connection, parser, w


def read(path):
    return json.loads(path.read_bytes())


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def save(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf8')
    tmp.replace(path)


def retry_reads(api):
    def request(path, *args):
        for i in range(5):
            try:
                return api(path, *args)
            except (RuntimeError, OSError) as error:
                retryable = not args or path in ('git/blobs', 'git/trees', 'git/commits')
                transient = ('eof','timeout','reset','tls','502','503','504','connect')
                if i == 4 or not retryable or not any(s in str(error).lower() for s in transient):
                    raise
                time.sleep(1+i)
    return request


def discover(conn, pending=()):
    return conn.call(f'result=discover({pending!r})')


def ticket_update(conn, job, values):
    return conn.call(f'update_ticket({job!r},{values!r});result=True')


def file_bytes(conn, job, name):
    return base64.b64decode(conn.call(
        f'result=base64.b64encode(regular(job_base({job!r}),{name!r}).read_bytes()).decode()'))


def branch_head(gpu, branch):
    try:
        return gpu.api('git/ref/heads/' + branch)['object']['sha']
    except RuntimeError as error:
        if '404' not in str(error):
            raise
        return None


def recover_run(runs, branch, head):
    matches = [run for run in runs if run['head_sha'] == head and run['head_branch'] == branch]
    if len(matches) != 1:
        raise ValueError('Existing branch has no unique GPU run; retaining request for reconciliation')
    return matches[0]['id']


def restore(gpu, job, out, raw, run_id, known_head):
    run = gpu.api('actions/runs/' + str(run_id))
    branch = 'check/' + job['name']
    head = run['head_sha']
    if (str(run['id']) != str(run_id) or run['event'] != 'workflow_dispatch' or run['head_branch'] != branch
            or run['path'] != '.github/workflows/' + gpu.WORKFLOW or not re.fullmatch('[a-f0-9]{40}', head)
            or (known_head and head != known_head)):
        raise ValueError('GitHub run identity does not match ticket')
    # A ticket without a runner SHA needs independent evidence tying the run to this export.
    if not job.get('runner_head'):
        content = gpu.api('contents/step1-manifest.json?ref=' + head)
        if base64.b64decode(content['content']) != raw:
            raise ValueError('GitHub run contains a different manifest')
    manifest = json.loads(raw)
    state = dict(repository=gpu.REPO, workflow=gpu.WORKFLOW, branch=branch, phase='dispatched',
                 run_id=run['id'], head_sha=head, python_version='.'.join(map(str, manifest['python_minor'])),
                 cuda_build=manifest['torch_index'].rstrip('/').rsplit('/',1)[-1])
    out.mkdir(exist_ok=True)
    (out/'manifest.json').write_bytes(raw)
    save(out/'submission.json', state)
    return state


def submit(conn, job, runs):
    gpu = conn.gpu
    runs.mkdir(exist_ok=True)
    out = runs / job['name']
    branch = 'check/' + job['name']
    state_file = out / 'submission.json'
    raw = (out/'manifest.json').read_bytes() if (out/'manifest.json').exists() else file_bytes(conn, job, 'manifest.json')
    if (hashlib.sha256(raw).hexdigest() != job['digest']
            or json.loads(raw)['source_commit'] != job.get('source_commit',job['head'])):
        raise ValueError('Manifest belongs to another request')
    state = read(state_file) if state_file.exists() else {}
    if state and (state['branch'], state['repository'], state['workflow']) != (branch, gpu.REPO, gpu.WORKFLOW):
        raise ValueError('Local submission belongs to a different GitHub target')
    if job.get('run'):
        if (str(job['run']) == str(state.get('run_id')) and state.get('head_sha')
                and (not job.get('runner_head') or state['head_sha'] == job['runner_head'])
                and state.get('cuda_build') and state.get('python_version')):
            return state
        return restore(gpu, job, out, raw, job['run'], job.get('runner_head'))

    if state.get('run_id'):
        return state
    if state.get('phase') in ('dispatch_requested', 'dispatched'):
        gpu.fetch(out, 0)  # The helper resolves an ambiguous dispatch by branch, SHA and timestamp.
        return read(state_file)
    existing = branch_head(gpu, branch)
    if state.get('phase') == 'committed':
        head = state['head_sha']
        if not existing:
            existing = gpu.api('git/refs', {'ref':'refs/heads/'+branch, 'sha':head})['object']['sha']
        if existing != head:
            raise ValueError('GitHub branch changed after preparation')
        # A second workstation may already have finished this dispatch.
        runs_page = gpu.api(f'actions/workflows/{gpu.WORKFLOW}/runs?event=workflow_dispatch&branch={branch}')
        if any(item['head_sha'] == head for item in runs_page['workflow_runs']):
            return restore(gpu, job, out, raw, recover_run(runs_page['workflow_runs'], branch, head), head)
        state.update(phase='dispatch_requested', requested_at=now())
        save(state_file, state)
        response = gpu.api('actions/workflows/'+gpu.WORKFLOW+'/dispatches',
                           {'ref':branch,'inputs':{k:state[k] for k in ('python_version','cuda_build')}})
        state.update(phase='dispatched',run_id=response['workflow_run_id'])
        save(state_file, state)
        return state
    if existing:
        page = gpu.api(f'actions/workflows/{gpu.WORKFLOW}/runs?event=workflow_dispatch&branch={branch}')
        return restore(gpu, job, out, raw, recover_run(page['workflow_runs'], branch, existing), existing)
    if job['status'] == 'running':
        raise ValueError('Running ticket has no identifiable GitHub run')
    if out.exists():
        if state and (state['phase'] != 'preparing' or state.get('head_sha')):
            raise ValueError('Ambiguous local preparation state')
        out.rename(out.with_name(out.name + '.preparing-' + str(time.time_ns())))
    bundle = runs / (job['name'] + '.bundle.zip')
    if not bundle.exists():
        tmp = bundle.with_suffix('.part')
        tmp.write_bytes(file_bytes(conn, job, 'bundle.zip'))
        tmp.replace(bundle)
    if gpu.bundle_files(bundle)[1] != raw:
        raise ValueError('Bundle and request manifest differ')
    return gpu.submit(bundle, out, branch)


if __name__ == '__main__':
    cli = parser(__doc__)
    cli.add_argument('prs', nargs='+')
    args = cli.parse_args()
    with Connection(args).session() as conn:
        conn.gpu.api = retry_reads(conn.gpu.api)
        for job in discover(conn):
            if job.get('pr') in args.prs and job['status'] != 'result_received':
                state = submit(conn, job, w / 'runs')
                ticket_update(conn, job, dict(status='running', run_id=state['run_id'], head_sha=state['head_sha']))
                print(job['pr'], state['run_id'], flush=True)
