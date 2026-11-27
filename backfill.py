"""Runs on .2.2 with the same PR-cycle lock as the scheduled scan."""
from pathlib import Path
import fcntl, hashlib, json, os, shlex, subprocess, traceback
j=Path(__file__).resolve().parent
root=Path('/home/workspace-ycy/SKILLS/AI_LOOP')
job=json.loads((j/'request.json').read_bytes())
n,head,run=job['pr'],job['head'],str(job['run'])
base=Path(job['path']).parent
batch=base.parents[2]
def api(s=''):
 return json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+n+s],timeout=90))
def process():
 with (root/'data/.pr-review-cycle.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  p=api()
  if p['state']!='open' or p['head']['sha']!=head:return 'superseded'
  assert hashlib.sha256((base/'manifest.json').read_bytes()).hexdigest()==job['digest']
  doc=(root/'docs/start-ai-loop.md').read_text()
  line=next(x for x in doc.split('## 终端运行')[1].split(chr(96)*3)[1].replace(chr(92)+'\n',' ').splitlines() if x.startswith('claude '))
  args=shlex.split(line);assert args[:5]==['claude','--add-dir',str(root.parent),'--permission-mode','acceptEdits']
  prompt=f"""当前 .2.2 正式工作树，执行 GPU 复测回传后原 PR 的纯验证信息回填。目标 Ascend/pytorch !{n}，已审核 GitCode head {head}；GitHub GPU run {run}，报告及对应 JUnit/审计已在 {base}/evidence，manifest 在该文件夹的父目录。RTX GPU 的 runner 提交与 GitCode 的源提交是两个不同字段，依 manifest.source_commit 和逐文件 SHA256 核验。调度器已持有定时任务锁。请亲自更新本批 {batch} 的正式 api-loop/result.json 中涉及的 device_validation.cuda 及现有评审待办，先检查 {job['config']} 指向正式 result.json 还是子集，必要时把匹配项并入正式记录，保留其他设备、未改项的证据。按当前 PR 最终文件逐一核对新旧报告/哈希，合并真实 GPU 总数。保留纯 Python 契约及可核实的限制；失败、部分或受阻必须如实写。用 gitcode pr edit --body-file 更新原 PR；GPU 最终结果用一行六列且简洁。不得在表格单元格列文件名、旧 run ID、提交或分轮算式。设备、包版本、最终范围、JUnit（说明适用范围）、退出码（说明适用范围）、最终通过数各占一格；历史轮次与证据链接统一放评论。细节、复测范围、运行链接及对原始退出码的说明放验证评论，按 run ID 回读去重。不要修改其他硬件结果、代码、评审审批或触发新检视，不需要跑全量扫描。保留现有标题和人类修改。紧邻发布重新回读 head/open 及正文，同步 pr-body.md。完成后回读线上正文与评论。"""
  with (j/'claude.log').open('a') as log:
   proc=subprocess.run(['/usr/bin/claude','-p',*args[1:],'--output-format','json','--',prompt],cwd=root,stdout=log,stderr=log)
  if proc.returncode:raise RuntimeError('Claude exit '+str(proc.returncode))
  p=api()
  if p['head']['sha']!=head or p['state']!='open':return 'superseded'
  body=p['body'].replace('\r\n','\n')
  assert body.strip()==(batch/'pr-body.md').read_text().strip()
  rows=[v for v in body.splitlines() if v.strip().startswith('|') and 'GPU' in v.split('|')[1].upper()]
  assert len(rows)>=1
  manifest=json.loads((base/'manifest.json').read_bytes())
  canonical=json.loads((batch/'api-loop/result.json').read_bytes())['results']
  for entry in manifest['results']:
   result=next(v for v in canonical if v['api']==entry['api'])
   assert str(result['device_validation']['cuda']['run_id'])==run,entry['api']
  link='https://github.com/the-fall-moon/git_test_demo/actions/runs/'+run
  comments=[]
  for i in range(1,51):
   page=api('/comments?per_page=100&page='+str(i))
   comments.extend(x['id'] for x in page if link in x.get('body',''))
   if len(page)<100:break
  assert comments or link in body
  (j/'readback.json').write_text(json.dumps(dict(head=head,run=run,gpu=rows,comments=comments),ensure_ascii=False))
  return 'published'
try:status=process()
except Exception:
 (j/'error').write_text(traceback.format_exc());status='needs_attention'
(j/'status').write_text(status)
