"""One workstation polling pass. Task Scheduler repeats it in the signed-in user session."""
import io,msvcrt,subprocess,time,zipfile,logging,logging.handlers
from jobs import ALIAS,NativeClient,SourceShell,call,remote,discover,submit,ticket_update,gpu,read,save,now,w,Path,json,hashlib
handler=logging.handlers.RotatingFileHandler(w/'relay.log',maxBytes=2000000,backupCount=3,encoding='utf8')
logging.basicConfig(level=logging.INFO,handlers=[handler],format='%(asctime)s %(levelname)s %(message)s')
def archive(e,out,report):
 payload=io.BytesIO()
 with zipfile.ZipFile(payload,'w',zipfile.ZIP_DEFLATED) as z:
  for p in [out/'submission.json',out/'run.json',*(out/'evidence').rglob('*')]:
   if p.is_file() and not any(x.startswith('download-') and x!='download-error.log' for x in p.relative_to(out).parts):
    z.write(p,p.relative_to(out).as_posix())
 data=payload.getvalue();c=NativeClient(ALIAS)
 try:
  s=SourceShell(c,'python3 -B')
  temp=remote(s,"result=tempfile.NamedTemporaryFile(prefix='gpu-review-return-',delete=False).name")
  s.upload(temp,data)
  remote(s,'path,tmp,digest,rid='+repr((e['path'],temp,hashlib.sha256(data).hexdigest(),e['run']))+'\n'+"""import hashlib,zipfile
p=Path(path);base=p.parent
assert hashlib.sha256(Path(tmp).read_bytes()).hexdigest()==digest
with zipfile.ZipFile(tmp) as z:
 report=json.loads(z.read('evidence/report.json'))
 assert str(report['run_id'])==str(rid) and report['manifest_sha256']==hashlib.sha256((base/'manifest.json').read_bytes()).hexdigest()
 for name in z.namelist():
  dest=(base/name).resolve();assert dest.is_relative_to(base) and (name in ('run.json','submission.json') or name.startswith('evidence/'))
  dest.parent.mkdir(parents=True,exist_ok=True)
  raw=z.read(name)
  with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as f:f.write(raw);stage=f.name
  os.replace(stage,dest)
Path(tmp).unlink();result=True""")
 finally:c.close()
 ticket_update(e,dict(status='result_received',run_id=e['run'],run_attempt=report['run_attempt'],execution=report['execution'],report=e['path'].rsplit('/',1)[0]+'/evidence/report.json'))
TERMINAL = {'published', 'superseded', 'needs_attention', 'awaiting_retest', 'awaiting_step0.1', 'awaiting_evidence'}


def backfill(e):
    source = (w / 'backfill.py').read_bytes()
    worker_name = 'worker-' + hashlib.sha256(source).hexdigest() + '.py'
    client = NativeClient(ALIAS)
    try:
        shell = SourceShell(client, 'python3 -B')
        setup = ('e=' + repr(e) + '\n' +
                 'base=Path(e["path"]).parent\n' +
                 'j=base/("gpu-pr-backfill-"+str(e["run"]))\n' +
                 'j.mkdir(exist_ok=True)\nworker=j/' + repr(worker_name) + '\n')
        stage = remote(shell, setup + "result=None if worker.exists() else tempfile.NamedTemporaryFile(dir=j,delete=False).name")
        if stage:
            shell.upload(stage, source)
            remote(shell, setup + 'import hashlib\np=Path(' + repr(stage) + ')\n' +
                   'assert hashlib.sha256(p.read_bytes()).hexdigest()==' + repr(hashlib.sha256(source).hexdigest()) +
                   '\nos.replace(p,worker);result=True')
        return remote(shell, setup + 'import runpy\nresult=runpy.run_path(str(worker))["launch"](worker,e,r)')
    finally:
        client.close()


def process(e,statefile):
 state=read(statefile)
 if state.get('phase') in TERMINAL:return
 if e['status']=='result_received' and not e.get('run'):
  raise ValueError('Received ticket is missing its original run ID')
 if not e.get('run'):
  submitted=submit(e);e['run']=submitted['run_id'];e['runner_head']=submitted['head_sha']
  ticket_update(e,dict(status='running',run_id=e['run'],head_sha=e['runner_head']))
  state.update(job=e,phase='running');save(statefile,state)
 if state.get('phase')=='new' and e.get('run'):
  state.update(job=e,phase='running');save(statefile,state)
 out=w/'runs'/e['name']
 if e['status'] != 'result_received' and state.get('phase') not in ('returned','publishing','queued'):
  if not (out/'submission.json').exists():submit(e)
  report=gpu.fetch(out,0)
  if report is None:return
  artifact=out/'evidence'/('artifacts-'+str(report['run_attempt']))
  if not artifact.exists() and (out/'evidence/download-error.log').exists():
   attempts=state.get('download_attempts',0)+1;state['download_attempts']=attempts;save(statefile,state)
   if attempts<4:raise RuntimeError('GPU artifact download pending retry')
  archive(e,out,report);e['run_attempt']=report['run_attempt'];state.update(phase='returned',execution=report['execution']);save(statefile,state)
  logging.info('PR %s returned run %s %s',e['pr'],e['run'],report['execution'])
 result=backfill(e)
 state.update(job=e,phase='publishing' if result=='active' else result);save(statefile,state)
 if result!='active':logging.info('PR %s run %s %s',e['pr'],e['run'],result)
def cycle():
 queue=w/'queue';queue.mkdir(exist_ok=True)
 with (w/'poll.lock').open('a+b') as lock:
  if not lock.tell():lock.write(b'0');lock.flush()
  lock.seek(0)
  try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
  except OSError:return
  discovery=discover()
  all_jobs=[e for e in discovery if 'rejected' not in e]
  unavailable={e['rejected'] for e in discovery if e.get('unavailable')}
  for item in discovery:
   if 'rejected' in item:logging.warning('Skipped %s: %s',item['rejected'],item['reason'])
  for e in all_jobs:
   f=queue/(e['name']+'-'+e['digest'][:12]+'.json')
   if not f.exists():
    save(f,dict(job=e,phase='new'));logging.info('PR %s accepted %s',e['pr'],e['head'])
  current={v['path']:v for v in all_jobs}
  for f in sorted(queue.glob('*.json')):
   st=read(f);e=st['job']
   fresh=current.get(e['path'])
   if st['phase'] in TERMINAL:
    if not fresh or fresh['status']!='result_received' or not fresh.get('run_attempt'):continue
    if (str(fresh['run']),fresh['run_attempt']) == (str(e.get('run')),e.get('run_attempt') or 1):continue
    st.update(job=fresh,phase='returned');save(f,st);e=fresh
   try:
    if e['pr'] in unavailable:continue
    if not e.get('run') and e['path'] not in current:
     save(f,dict(st,phase='superseded'));continue
    process(current.get(e['path'],e),f)
   except Exception as err:
    st=read(f);st.update(last_error=str(err)[:600],last_error_at=now());save(f,st)
    logging.exception('PR %s run %s',e['pr'],e.get('run'))
if __name__=='__main__':
 try:cycle()
 except Exception:logging.exception('Poll failed');raise

