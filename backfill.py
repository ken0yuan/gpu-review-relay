"""On the source server, start the review only when its workspace is free."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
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


def job_root(job, root):
    # Workers already queued before the upgrade received the AI_LOOP path as argv[2].
    configured = Path(job.get('remote_skill_root', root.parent))
    if not configured.is_absolute() or (configured / 'AI_LOOP').resolve(strict=True) != root.resolve(strict=True):
        raise ValueError('Backfill and relay skill roots differ')
    base = Path(job['path']).parent
    parts = base.relative_to(root / 'data/run_data').parts
    if len(parts) != 4 or parts[1:3] != ('api-loop', 'reports') or base.resolve() != base:
        raise ValueError('Backfill request outside current batch')
    return (configured / 'AI_LOOP').resolve(strict=True)


def claude_options(root):
    doc = (root / 'docs/start-ai-loop.md').read_text(encoding='utf8')
    block = doc.split('## 终端运行', 1)[1].split(chr(96) * 3)[1].replace(chr(92) + '\n', ' ')
    args = shlex.split(next(line.strip() for line in block.splitlines() if line.strip().startswith('claude ')))[1:]
    if len(args) < 4 or args[0] != '--add-dir' or args[2:4] != ['--permission-mode', 'acceptEdits']:
        raise ValueError('Unrecognized AI_LOOP invocation')
    # The installed guide may still quote the previous root. Forward only the
    # supported path-free tool list and construct the directory from the job.
    tail = args[4:]
    if tail and (len(tail) != 2 or tail[0] != '--allowedTools'
                 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*(?:,[A-Za-z][A-Za-z0-9]*)*', tail[1])):
        raise ValueError('Unrecognized AI_LOOP terminal options: ' + repr(tail))
    return ['--add-dir', str(root.parent), '--permission-mode', 'acceptEdits', *tail]


def launch(worker, job, root):
    root = job_root(job, root)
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
        request = dict(job, run_attempt=attempt, remote_skill_root=str(root.parent))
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
        judgments = (row['functionality'], row['execution_logic'])
        if not row['case'] or not row['reason'] or any(
            judgment not in ('match', 'mismatch', 'insufficient') for judgment in judgments
        ):
            raise ValueError('Incomplete case review')
        if any(judgment != 'insufficient' for judgment in judgments):
            for device in ('gpu', 'npu'):
                side = row[device]
                if not side.get('evidence') or not side.get('observation'):
                    raise ValueError('Missing device evidence or observation')
        verdicts.update(judgments)
    if 'mismatch' in verdicts:
        return 'repair'
    return 'needs_evidence' if 'insufficient' in verdicts else 'match'


def route_testcase_repair(batch, folder, review):
    """Update the original batch, using the same results lock as api-adaptation."""
    problems = {}
    for case in review['cases']:
        if 'mismatch' in (case['functionality'], case['execution_logic']):
            problems.setdefault(case['api'], []).append(f"{case['case']}: {case['reason']}")
    affected = set(problems)
    results_path = batch / 'api-loop/result.json'
    adapt_path = batch / 'adapt-information.json'
    with results_path.with_suffix('.npu.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        receipt = folder / 'step0.1-routed.json'
        completed = read(receipt) if receipt.exists() else {}
        if completed.get('key') == review['key'] and set(completed['apis']) == affected:
            return  # A handoff retry must not rewind APIs which have since advanced.
        results, adapt = read(results_path), read(adapt_path)
        rows = [row for row in results['results'] if row['api'] in affected]
        if len(rows) != len(affected) or {row['api'] for row in rows} != affected:
            raise ValueError('Missing or duplicate API in canonical batch results')
        status_map = adapt['api-status']
        previous = folder / 'before-step0.1.json'
        if not previous.exists():
            write(previous, json.dumps(rows, indent=2, ensure_ascii=False))
        for row in rows:
            note = 'GPU/NPU 核对 ' + review['key'] + '：' + '；'.join(problems[row['api']])
            old_notes = row.get('notes') or ''
            if note not in old_notes:
                row['notes'] = (old_notes + '\n' + note).strip()
            row.update(next_step='step0.1', status='补充testcase')
            status_map[row.get('database_api') or row['api']] = '补充testcase'
        write(results_path, json.dumps(results, indent=2, ensure_ascii=False))
        write(adapt_path, json.dumps(adapt, indent=2, ensure_ascii=False))
        persisted = [row for row in read(results_path)['results'] if row['api'] in affected]
        statuses = read(adapt_path)['api-status']
        if ({row['api'] for row in persisted} != affected or
                any(row['next_step'] != 'step0.1' or row['status'] != '补充testcase' or
                    statuses.get(row.get('database_api') or row['api']) != '补充testcase' for row in persisted)):
            raise ValueError('Step 0.1 routing readback failed')
        write(receipt, json.dumps(dict(key=review['key'], apis=sorted(affected))))


def process(folder, root, fd):
    job = read(folder / 'request.json')
    root = job_root(job, root)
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
    args = claude_options(root)

    def claude(prompt, review=False):
        options = ['--add-dir', str(root.parent), '--tools', 'Read,Glob,Grep'] if review else args
        with (folder / 'claude.log').open('a') as log:
            output = subprocess.check_output(['claude', '-p', *options, '--output-format',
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
按 api-adaptation Step 1，对 manifest 每个 API 的每个场景，读取 GPU 和 NPU 各自实际运行的用例版本、设备分支和原始报告。
先分别说明两端实际测了什么、执行了什么、检查了什么结果。然后独立回答：
1. 两端验证的功能是否一致？结合 API 契约，比较场景、预期行为，以及断言实际上能够证明什么。区分返回值、状态变化、副作用和异常。
2. 两端的执行逻辑是否等价？追踪相关输入、前置状态、实际分支、数据流以及被检查的结果。说明差异是否会使其中一端漏掉另一端能发现的错误。
允许等价的设备实现、同步方式和辅助步骤。调用次数或顺序只有在改变上述行为或验证范围时才构成偏差。两端都通过也要查证。
输出 JSON 对象，cases 数组每项含 api、case、gpu、npu、functionality、execution_logic、reason。
gpu 和 npu 分别写 observation（实际执行和验证的行为）与 evidence（对应源码位置和本轮运行证据）。
两个判断各填 match、mismatch 或 insufficient。在 reason 中解释两个判断及关键依据。缺少快照、运行证据或场景未执行时，
将无法判断的项记为 insufficient，指出缺什么；有运行失败时区分用例逻辑差异与同一测试发现的实现行为差异。
"""
    review = json.loads(claude(prompt, review=True).strip().removeprefix('```json').removesuffix('```').strip())
    decision = review_decision(review, apis)
    key = f'{run}/{attempt}/{job["digest"]}'
    latest = api()
    if latest['state'] != 'open':
        return 'superseded'
    if head != job['head'] or latest['head']['sha'] != head:
        decision = 'needs_evidence'
    if read(base / 'evidence/report.json') != report:
        raise ValueError('Evidence changed during review')
    review.update(decision=decision, key=key, source_commit=manifest['source_commit'], head=head)
    write(folder / 'review.json', json.dumps(review, indent=2, ensure_ascii=False))
    if decision == 'repair':
        route_testcase_repair(batch, folder, review)
    status = 'awaiting_step0.1' if decision == 'repair' else 'awaiting_evidence'
    handoff = (f'按 AI_LOOP Step 5 找到原计划项的 agentname，把本次判定和证据交回原开发任务。'
               f'将交接合并进 {batch}/review-handling.json 的 gpu_returns["{key}"]，记录 '
               f'status={status}、agentname、reason、source_commit={manifest["source_commit"]}、next_evidence。'
               '已登记的交接按相同标识去重。')
    if decision == 'repair':
        handoff += ('已将确认不一致的 API 设为 step0.1。next_evidence 指向原批次结果和 review.json，'
                    '本轮只登记交接，由后续 Step 0.1 修用例。保留程序刚写入的路由和已归档的证据。')
    elif decision == 'needs_evidence':
        handoff += '写明待核实版本、缺失材料和补证责任。保留现有步骤。'
    action = handoff if decision != 'match' else (
        f'按 Step 4.2 合并本批 {batch}/api-loop/result.json 的真实 cuda 结果。保留其他设备和人工修改的正文。'
        'cuda 记录包含 run_id 和 run_attempt。失败、部分与阻塞如实标注。原 PR 正文保留一行六列 GPU 验证表，详细证据及链接放评论，'
        f'按 run/attempt 回读去重，并同步 {batch}/pr-body.md。发布前再次核对 open、head、文件哈希和正文。'
        '不触发新检视。')
    claude(scope + f' 当前已独占工作区。读取 {folder}/review.json，处理结论 {decision}。' + action)
    if decision != 'match':
        entry = read(batch / 'review-handling.json')['gpu_returns'][key]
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
