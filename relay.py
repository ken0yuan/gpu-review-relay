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
 ticket_update(e,dict(status='result_received',run_id=e['run'],execution=report['execution'],report=e['path'].rsplit('/',1)[0]+'/evidence/report.json'))
def backfill(e):
 c=NativeClient(ALIAS)
 try:
  s=SourceShell(c,'python3 -B')
  pre='e='+repr(e)+'\nj=Path(e["path"]).parent/("gpu-pr-backfill-"+str(e["run"]))\n'
  existing=remote(s,pre+"""j.mkdir(exist_ok=True)
result=(j/'status').read_text() if (j/'status').exists() else ('active' if (j/'pid').exists() and Path('/proc/'+(j/'pid').read_text()).exists() else None)""")
  if existing=='needs_attention':
   existing=remote(s,pre+'''import time
failure=j/'status'
logs=list(j.glob('failed-attempt-*.txt'))
if len(logs)<2 and time.time()-failure.stat().st_mtime>=900*(1+len(logs)):
 timestamp=str(time.time_ns())
 failure.rename(j/('failed-attempt-'+timestamp+'.txt'))
 if (j/'error').exists():(j/'error').rename(j/('error-'+timestamp+'.txt'))
 result=None
else:result='needs_attention' if len(logs)>=2 else 'active'
''')
  if existing:return existing
  s.upload(str(e['path'].rsplit('/',1)[0]+'/gpu-pr-backfill-'+str(e['run'])+'/worker.py'),(w/'backfill.py').read_bytes())
  return remote(s,pre+"""import fcntl
with (j/'launch.lock').open('a') as f:
 fcntl.flock(f,fcntl.LOCK_EX)
 if not (j/'pid').exists() or not Path('/proc/'+(j/'pid').read_text()).exists():
  (j/'request.json').write_text(json.dumps(e))
  with (j/'launcher').open('a') as log:
   p=subprocess.Popen(['python3','-B',str(j/'worker.py')],cwd=j,stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
  (j/'pid').write_text(str(p.pid))
result='active'""")
 finally:c.close()
def process(e,statefile):
 state=read(statefile)
 if state.get('phase') in ('published','superseded','needs_attention'):return
 if not e.get('run'):
  submitted=submit(e);e['run']=submitted['run_id'];e['runner_head']=submitted['head_sha']
  ticket_update(e,dict(status='running',run_id=e['run'],head_sha=e['runner_head']))
  state.update(job=e,phase='running');save(statefile,state)
 if state.get('phase')=='new' and e.get('run'):
  state.update(job=e,phase='running');save(statefile,state)
 out=w/'runs'/e['name']
 if state.get('phase') not in ('returned','publishing'):
  if not (out/'submission.json').exists():submit(e)
  report=gpu.fetch(out,0)
  if report is None:return
  artifact=out/'evidence'/('artifacts-'+str(report['run_attempt']))
  if not artifact.exists() and (out/'evidence/download-error.log').exists():
   attempts=state.get('download_attempts',0)+1;state['download_attempts']=attempts;save(statefile,state)
   if attempts<4:raise RuntimeError('GPU artifact download pending retry')
  archive(e,out,report);state.update(phase='returned',execution=report['execution']);save(statefile,state)
  logging.info('PR %s returned run %s %s',e['pr'],e['run'],report['execution'])
 result=backfill(e)
 state.update(phase='publishing' if result=='active' else result);save(statefile,state)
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
   if not f.exists() and e['status']!='result_received':
    save(f,dict(job=e,phase='new'));logging.info('PR %s accepted %s',e['pr'],e['head'])
  current={v['path']:v for v in all_jobs}
  for f in sorted(queue.glob('*.json')):
   st=read(f);e=st['job']
   if st['phase'] in ('published','superseded','needs_attention'):continue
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

