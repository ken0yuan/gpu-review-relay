"""On the source server, start the review only when its workspace is free."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import traceback


def read(path):
    return json.loads(path.read_bytes())


def write(path, text):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def launch(worker, job, root):
    base = Path(job['path']).parent
    report = read(base / 'evidence/report.json')
    attempt = report['run_attempt']
    if type(attempt) is not int or attempt < 1 or str(report['run_id']) != str(job['run']):
        raise ValueError('Unexpected GPU run or attempt')
    name = 'gpu-pr-backfill-' + str(job['run'])
    folder = base / (name if attempt == 1 else f'{name}-attempt-{attempt}')
    folder.mkdir(exist_ok=True)
    with (folder / 'launch.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        status = folder / 'status'
        phase = status.read_text().strip() if status.exists() else 'queued'
        if phase not in ('queued', 'needs_attention'):
            return phase
        # Older workers record just a PID. Never replace a live legacy request.
        pidfile = folder / 'pid'
        if pidfile.exists() and (Path('/proc') / pidfile.read_text().strip() / 'cmdline').is_file():
            pid = pidfile.read_text().strip()
            try:
                command = (Path('/proc') / pid / 'cmdline').read_bytes().split(b'\0')
            except FileNotFoundError:
                command = []
            if any(os.fsdecode(arg).startswith(str(folder) + '/worker') for arg in command):
                return 'active'
        failures = len(list(folder.glob('failed-attempt-*.txt')))
        if phase == 'needs_attention':
            if failures >= 2:
                return phase
            if time.time() - status.stat().st_mtime < 900 * (1 + failures):
                return 'queued'
        request = dict(job, run_attempt=attempt)
        write(folder / 'request.json', json.dumps(request, ensure_ascii=False))
        if not status.exists():
            write(status, 'queued')
        with (root / 'data/.pr-review-cycle.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'queued'
            if phase == 'needs_attention':
                status.rename(folder / f'failed-attempt-{time.time_ns()}.txt')
            with (folder / 'launcher').open('a') as log:
                proc = subprocess.Popen([sys.executable, '-B', str(worker), str(folder), str(root),
                                         str(lock.fileno())], cwd=folder, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=log, pass_fds=(lock.fileno(),),
                                        start_new_session=True)
            write(pidfile, str(proc.pid))
            return 'active'


def review_decision(review, apis):
    rows = review['cases']
    if not rows or {r['api'] for r in rows} != set(apis):
        raise ValueError('Review must account for every manifest API')
    verdicts = set()
    for row in rows:
        verdict = row['verdict']
        if not row['case'] or not row['reason'] or verdict not in ('match', 'mismatch', 'insufficient'):
            raise ValueError('Incomplete case review')
        if verdict != 'insufficient':
            for device in ('gpu', 'npu'):
                side = row[device]
                if not all(side.get(k) for k in ('evidence', 'inputs', 'initial_state', 'calls', 'assertion')):
                    raise ValueError('Missing device evidence or comparison fields')
                if not isinstance(side['calls'], list) or type(side.get('asserted_call')) is not int or not 1 <= side['asserted_call'] <= len(side['calls']):
                    raise ValueError('Invalid ordinal for asserted operation')
            for field in ('inputs', 'initial_state', 'calls', 'asserted_call', 'assertion'):
                if row['gpu'][field] != row['npu'][field]:
                    verdict = 'mismatch'
        verdicts.add(verdict)
    if 'mismatch' in verdicts:
        return 'repair'
    return 'needs_evidence' if 'insufficient' in verdicts else 'match'


def process(folder, root, fd):
    job = read(folder / 'request.json')
    base = Path(job['path']).parent
    batch = base.parents[2]
    run, attempt, pr = str(job['run']), job['run_attempt'], job['pr']
    manifest = read(base / 'manifest.json')
    report = read(base / 'evidence/report.json')
    if (hashlib.sha256((base / 'manifest.json').read_bytes()).hexdigest() != job['digest']
            or report['manifest_sha256'] != job['digest'] or str(report['run_id']) != run
            or report['run_attempt'] != attempt or report['device'] != 'cuda'
            or report['head_sha'] != job['runner_head']):
        raise ValueError('Evidence identity changed')
    apis = [row['api'] for row in manifest['results']]
    api_path = 'repos/Ascend/pytorch/pulls/' + pr

    def api(suffix=''):
        return json.loads(subprocess.check_output(['gitcode', 'api', api_path + suffix], timeout=90))

    before = api()
    if before['state'] != 'open':
        return 'superseded'
    head = before['head']['sha']
    doc = (root / 'docs/start-ai-loop.md').read_text()
    block = doc.split('## 终端运行')[1].split(chr(96) * 3)[1].replace(chr(92) + '\n', ' ')
    args = shlex.split(next(line for line in block.splitlines() if line.startswith('claude ')))[1:]
    if args[:4] != ['--add-dir', str(root.parent), '--permission-mode', 'acceptEdits']:
        raise ValueError('Unrecognized AI_LOOP invocation')

    def claude(prompt, review=False):
        options = ['--add-dir', str(root.parent), '--tools', 'Read,Glob,Grep'] if review else args
        with (folder / 'claude.log').open('a') as log:
            output = subprocess.check_output(['/usr/bin/claude', '-p', *options, '--output-format',
                                              'json', '--', prompt], cwd=root, stderr=log, pass_fds=(fd,))
            log.write(output.decode() + '\n')
        envelope = json.loads(output)
        if envelope.get('is_error'):
            raise RuntimeError('Claude reported an error')
        return envelope['result']

    scope = (f'原批次 {batch}，PR !{pr}，当前 PR head {head}，本批 source_commit '
             f'{manifest["source_commit"]}，GPU run {run} attempt {attempt}。manifest 和 GPU 证据目录 {base}。'
             f'从 {batch}/api-loop/result.json 对应 API 的 device_validation.npu 找原 NPU 报告和快照。')
    prompt = scope + """
按 api-adaptation Step 1 逐 API、逐用例读取两端原始证据、对应源码及设备分支。定位实际输入、初始状态、调用次序、
同步点、断言使用的是第几次调用的返回值或状态，以及被验证的结果。两端都 pass 不能替代这项核对。
只输出 JSON 对象，cases 数组覆盖 manifest 全部 API 及其所有场景。每项含 api、case、reason、verdict
（match/mismatch/insufficient）。有证据时 gpu、npu 各含 evidence（文件和行号或日志位置）、inputs、initial_state、
calls（按次序的操作数组）、asserted_call（从 1 起，指向被断言的操作）、assertion（断言的行为和值）。
对等设备操作使用同样的规范写法，记录影响结果的区别。证据缺失、跳过、未实际执行记 insufficient 并列缺项。
"""
    review = json.loads(claude(prompt, review=True).strip().removeprefix('```json').removesuffix('```').strip())
    decision = review_decision(review, apis)
    key = f'{run}/{attempt}/{job["digest"]}'
    latest = api()
    if latest['state'] != 'open':
        return 'superseded'
    if (head != job['head'] or latest['head']['sha'] != head) and decision == 'match':
        decision = 'needs_evidence'
    if read(base / 'evidence/report.json') != report:
        raise ValueError('Evidence changed during review')
    review.update(decision=decision, key=key, source_commit=manifest['source_commit'], head=head)
    write(folder / 'review.json', json.dumps(review, indent=2, ensure_ascii=False))
    handoff = (f'按 AI_LOOP Step 5 的原计划项 agentname 交给原开发任务，核实最新 head，修用例或适配代码，'
               f'复测 NPU 并请求对应版本 GPU。已有同一请求先接续。缺证据时指明缺项和补证责任。'
               f'把实际交接原子合并进 {batch}/review-handling.json 的 gpu_returns["{key}"]，记录 '
               'status（awaiting_retest 或 awaiting_evidence）、agentname、reason、source_commit、'
               'next_evidence（可追踪的复测请求 ID 或具体待补材料）。已有交接先核实后续办。'
               '等待设备时结束本次会话释放锁。')
    if decision != 'match':
        expected_status = 'awaiting_retest' if decision == 'repair' else 'awaiting_evidence'
        handoff += f'本次记录状态 {expected_status}，source_commit 填本批 {manifest["source_commit"]}。'
    action = handoff if decision != 'match' else (
        f'按 Step 4.2 合并本批 {batch}/api-loop/result.json 的真实 cuda 结果。保留其他设备和人工修改的正文。'
        'cuda 记录包含 run_id 和 run_attempt。失败、部分与阻塞如实标注。原 PR 正文保留一行六列 GPU 验证表，详细证据及链接放评论，'
        f'按 run/attempt 回读去重，并同步 {batch}/pr-body.md。发布前再次核对 open、head、文件哈希和正文。'
        '不触发新检视。')
    claude(scope + f' 当前已独占工作区。读取 {folder}/review.json，处理结论 {decision}。' + action)
    if decision != 'match':
        entry = read(batch / 'review-handling.json')['gpu_returns'][key]
        status = 'awaiting_retest' if decision == 'repair' else 'awaiting_evidence'
        if (entry['status'] != status or entry.get('source_commit') != manifest['source_commit'] or
                not all(entry.get(k) for k in ('agentname', 'reason', 'next_evidence'))):
            raise ValueError('Missing Step 5 handoff receipt')
        return status
    current = api()
    if current['state'] != 'open' or current['head']['sha'] != head:
        raise ValueError('PR changed during publication; reconcile on retry')
    body = current['body'].replace('\r\n', '\n')
    if body.strip() != (batch / 'pr-body.md').read_text().strip():
        raise ValueError('PR body readback mismatch')
    rows = [line for line in body.splitlines() if line.strip().startswith('|') and 'GPU' in line.split('|')[1].upper()]
    canonical = {v['api']: v for v in read(batch / 'api-loop/result.json')['results']}
    for name in apis:
        cuda = canonical[name]['device_validation']['cuda']
        if str(cuda['run_id']) != run or cuda.get('run_attempt') != attempt:
            raise ValueError('Canonical GPU return mismatch: ' + name)
    link = report['url']
    comments = []
    for page in range(1, 51):
        records = api(f'/comments?per_page=100&page={page}')
        comments.extend(c['id'] for c in records if link in c.get('body', ''))
        if len(records) < 100:
            break
    if not rows or not (comments or link in body):
        raise ValueError('Missing published GPU readback')
    write(folder / 'readback.json', json.dumps(dict(head=head, run=run, attempt=attempt, gpu=rows, comments=comments)))
    return 'published'


def main():
    folder, root = map(Path, sys.argv[1:3])
    fd = int(sys.argv[3])
    try:
        phase = process(folder, root, fd)
    except Exception:
        write(folder / 'error', traceback.format_exc())
        phase = 'needs_attention'
    write(folder / 'status', phase)


if __name__ == '__main__':
    main()
