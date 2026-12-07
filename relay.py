"""Poll AI_LOOP GPU review requests once from a Windows workstation."""
import hashlib
import io
import logging
import logging.handlers
import time
import zipfile

from connection import Connection, parser, w
from jobs import discover, now, read, retry_reads, save, submit, ticket_update


TERMINAL = {'published', 'superseded', 'needs_attention', 'awaiting_retest', 'awaiting_step0.1', 'awaiting_evidence'}


def archive(conn, job, out):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w', zipfile.ZIP_DEFLATED) as archive_file:
        for path in [out/'submission.json', out/'run.json', *(out/'evidence').rglob('*')]:
            name = path.relative_to(out)
            if path.is_file() and not any(p.startswith('download-') and p != 'download-error.log' for p in name.parts):
                archive_file.write(path, name.as_posix())
    data = payload.getvalue()
    temp = conn.call("result=temp_path(prefix='gpu-review-return-')")
    try:
        conn.shell.upload(temp, data)
        conn.call(f'receive({job!r},{temp!r},{hashlib.sha256(data).hexdigest()!r});result=True')
    finally:
        conn.call(f'Path({temp!r}).unlink(missing_ok=True);result=True')


def backfill(conn, job):
    source = (w / 'backfill.py').read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    setup = (f'e={job!r}\nbase=job_base(e)\nj=regular(base,"gpu-pr-backfill-"+str(e["run"]))\n'
             f'j.mkdir(exist_ok=True)\nworker=regular(j,"worker-{digest}.py")\n')
    stage = conn.call(setup + 'result=None if worker.exists() else temp_path(dir=j)')
    if stage:
        try:
            conn.shell.upload(stage, source)
            conn.call(setup + f'p=Path({stage!r})\nrequire(hashlib.sha256(p.read_bytes()).hexdigest()=={digest!r},'
                      '"Worker upload checksum mismatch")\nos.replace(p,worker);result=True')
        finally:
            conn.call(f'Path({stage!r}).unlink(missing_ok=True);result=True')
    return conn.call(setup + 'import runpy\nresult=runpy.run_path(str(worker))["launch"](worker,e,r)')


def failed_before_tests(gpu, report, artifact):
    if report.get('execution') != 'blocked' or report.get('workflow_conclusion') not in ('failure', 'timed_out'):
        return False
    receipt = artifact / 'execution-result.json'
    try:
        started = read(receipt).get('test_started') if receipt.is_file() else None
    except (ValueError, AttributeError):
        started = None
    if started is True:
        return False
    endpoint = f"actions/runs/{report['run_id']}/attempts/{report['run_attempt']}/jobs?per_page=100"
    jobs = gpu.api(endpoint)['jobs']
    for job in jobs:
        if job['name'] != 'test':
            continue
        if job['conclusion'] == 'skipped':
            return any(j['conclusion'] in ('failure', 'timed_out') for j in jobs)
        test_steps = [s for s in job.get('steps', []) if 'unittest' in s['name'].lower()]
        if job['conclusion'] in ('failure', 'timed_out'):
            if test_steps and all(s['conclusion'] == 'skipped' for s in test_steps):
                return True
            return started is False
    return False


def retry_failed_setup(gpu, report, artifact, state, statefile):
    run, attempt = report['run_id'], report['run_attempt']
    previous = state.get('setup_retry', {})
    if previous.get('run_id') == run:
        # GitHub may still show the old attempt after accepting a rerun.
        if attempt < previous['attempt']:
            return True
        if attempt == previous['attempt'] and time.time() < previous['requested_at'] + 600:
            return True
    if not failed_before_tests(gpu, report, artifact):
        return False
    state['setup_retry'] = dict(run_id=run, attempt=attempt, requested_at=time.time())
    state.pop('download_attempts', None)
    save(statefile, state)
    gpu.gh('run', 'rerun', str(run), '--repo', gpu.REPO)
    logging.info('Requested a rerun after GPU setup failed: run %s attempt %s', run, attempt)
    return True


def process(conn, job, statefile, runs):
    state = read(statefile)
    if job['status'] != 'result_received':
        submission = submit(conn, job, runs)
        run, head = submission['run_id'], submission['head_sha']
        if not job.get('run') or not job.get('runner_head') or job['status'] != 'running':
            ticket_update(conn, job, dict(status='running', run_id=run, head_sha=head))
        job.update(run=run, runner_head=head, status='running')
        state.update(job=job, phase='running')
        save(statefile, state)
        out = runs / job['name']
        report = conn.gpu.fetch(out, 0)
        if report is None:
            return
        artifact = out/'evidence'/('artifacts-'+str(report['run_attempt']))
        if retry_failed_setup(conn.gpu, report, artifact, state, statefile):
            return
        if not artifact.exists() and (out/'evidence/download-error.log').exists():
            attempts = state.get('download_attempts', 0) + 1
            state['download_attempts'] = attempts
            save(statefile, state)
            if attempts < 4:
                raise RuntimeError('GPU artifact download pending retry')
        archive(conn, job, out)
        job.update(status='result_received', run_attempt=report['run_attempt'])
        state.update(phase='returned', execution=report['execution'], job=job)
        save(statefile, state)
        logging.info('PR %s returned run %s %s',job['pr'],run,report['execution'])
    if not job.get('run'):
        raise ValueError('Received ticket is missing its original run ID')
    if not job.get('pr'):
        state.update(job=job, phase='awaiting_pr')
        save(statefile, state)
        return
    result = backfill(conn, job)
    state.update(job=job, phase='publishing' if result=='active' else result)
    state.pop('last_error', None)
    state.pop('last_error_at', None)
    save(statefile, state)
    if result != 'active':
        logging.info('PR %s run %s %s', job['pr'], job['run'], result)


def poll(conn, workspace):
    queue = workspace / 'queue'
    queue.mkdir(exist_ok=True)
    for job in discover(conn):
        if 'rejected' in job:
            logging.warning('Skipped %s: %s', job['rejected'], job['reason'])
            continue
        f = queue / (job['name']+'-'+job['digest'][:12]+'.json')
        try:
            previous = read(f) if f.exists() else {}
            old = previous.get('job', {})
            if previous.get('host') != conn.host or old.get('path') != job['path']:
                previous = {}
            if previous.get('phase') in TERMINAL and job['status'] == 'result_received' and (
                    str(old.get('run')), old.get('run_attempt') or 1) == (str(job['run']), job.get('run_attempt') or 1):
                continue
            if not previous:
                save(f, dict(host=conn.host, job=job, phase='new'))
            process(conn, job, f, workspace/'runs')
        except Exception as error:
            state = read(f) if f.exists() else dict(host=conn.host, job=job, phase='new')
            state.update(last_error=str(error)[:600], last_error_at=now())
            save(f, state)
            logging.exception('PR %s run %s', job['pr'], job.get('run'))


def cycle(conn, workspace):
    import msvcrt
    with (workspace/'poll.lock').open('a+b') as lock:
        if not lock.tell():
            lock.write(b'0')
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        with conn.session():
            poll(conn, workspace)


def main():
    args = parser(__doc__).parse_args()
    conn = Connection(args)
    conn.gpu.api = retry_reads(conn.gpu.api)
    handler = logging.handlers.RotatingFileHandler(w/'relay.log', maxBytes=2000000, backupCount=3, encoding='utf8')
    logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
    try:
        cycle(conn, w)
    except Exception:
        logging.exception('Poll failed')
        raise


if __name__ == '__main__':
    main()
