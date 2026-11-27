from pathlib import Path
import hashlib,json,sys,base64,time,datetime,os
from connection import w,call,ALIAS,NativeClient,SourceShell
import step1_wsl_gpu as gpu
from connection import remote

def read(p):return json.loads(p.read_bytes())
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def save(p,v):
 tmp=p.with_suffix('.tmp');tmp.write_text(json.dumps(v,indent=2,ensure_ascii=False),encoding='utf8');tmp.replace(p)
original=gpu.api
def retry_api(path,*args):
 for i in range(5):
  try:return original(path,*args)
  except (RuntimeError,OSError) as ex:
   if i==4 or (args and path not in ('git/blobs','git/trees','git/commits')) or not any(x in str(ex).lower() for x in ('eof','timeout','reset','tls','502','503','504','connect')):raise
   time.sleep(1+i)
gpu.api=retry_api
def discover():
 return call("""import hashlib,re
out=[]
for row in json.loads((r/'data/pr-tracking.json').read_bytes()):
 if row['pr_status']!='open':continue
 n=row['pr_url'].rsplit('/',1)[-1]
 if not n.isdigit():continue
 base=(r/row['run_data']).resolve()
 assert base.parent==r/'data/run_data'
 review_name=re.compile(r'(?:pr'+n+r'-(?:review|revisit)-gpu-[A-Za-z0-9_.-]+|review[0-9]+-[0-9]{8}-'+n+r'-gpu)')
 paths=[p for p in (base/'api-loop/reports').glob('*/step1-request.json') if review_name.fullmatch(p.parent.name)]
 if not paths:continue
 try:pr=json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+n],timeout=50))
 except (ValueError,OSError,subprocess.SubprocessError) as err:
  out.append(dict(rejected=n,reason=type(err).__name__,unavailable=True));continue
 if pr['state']!='open':continue
 for p in paths:
  try:
   raw=(p.parent/'manifest.json').read_bytes();m=json.loads(raw);t=json.loads(p.read_bytes())
   if t.get('status') not in ('needs_workstation','running','result_received'):continue
   assert m['device']=='cuda' and hashlib.sha256(raw).hexdigest()==t['manifest_sha256']
   assert t['type']=='step1_wsl_gpu' and t['schema_version']==1 and t['request_path']==str(p) and t['branch']=='check/'+p.parent.name
   assert p.parent.resolve().parent==base/'api-loop/reports' and Path(t['source']['output']).resolve()==p.parent
   assert Path(t['source']['config']).resolve().is_relative_to(base)
   assert Path(t['source']['skill_dir']).resolve()==r.parent/'api-adaptation'
   repo=r/json.loads((base/'basic_information.json').read_bytes())['torch_npu_latest_source']
   source_commit=m.get('source_commit','');head=pr['head']['sha']
   if not re.fullmatch('[0-9a-f]{40}',source_commit):continue
   if source_commit!=head:
    trees=subprocess.run(['git','-C',str(repo),'rev-parse',source_commit+'^{tree}',head+'^{tree}'],capture_output=True,text=True)
    revisions=trees.stdout.splitlines()
    if trees.returncode or len(revisions)!=2 or revisions[0]!=revisions[1]:
     if not t.get('run_id'):continue
     head=source_commit  # Returned evidence still belongs to the original source.
   for f,sha in m['files'].items():
    assert not Path(f).is_absolute() and '..' not in Path(f).parts
    assert hashlib.sha256(subprocess.check_output(['git','-C',str(repo),'show',head+':'+f])).hexdigest()==sha
   out.append(dict(pr=n,head=head,source_commit=source_commit,path=str(p),name=p.parent.name,digest=t['manifest_sha256'],status=t['status'],run=t.get('run_id'),run_attempt=t.get('run_attempt'),runner_head=t.get('head_sha'),config=t['source']['config']))
  except (OSError,ValueError,KeyError,AssertionError,subprocess.CalledProcessError) as err:
   out.append(dict(rejected=str(p),reason=type(err).__name__+" "+str(err)[:200]))
result=out""")
def ticket_update(e,values):
 return call('p=Path('+repr(e['path'])+');expected='+repr(e['digest'])+';values='+repr(values)+'\n'+"""t=json.loads(p.read_bytes());assert t['manifest_sha256']==expected
if t.get('run_id') and values.get('run_id'):assert str(t['run_id'])==str(values['run_id'])
t.update(values);tmp=p.with_suffix('.gpu-relay.tmp');tmp.write_text(json.dumps(t,ensure_ascii=False,indent=2));tmp.replace(p)
result=t['status']""")
def submit(e):
 out=w/'runs'/e['name'];out.parent.mkdir(exist_ok=True);branch='check/'+e['name']
 bundle=out.with_suffix('.bundle.zip')
 if not bundle.exists():
  c=NativeClient(ALIAS)
  try:
   s=SourceShell(c,'python3 -B')
   data=s.call('import base64\nfrom pathlib import Path\nresult=base64.b64encode(Path('+repr(e['path'].rsplit('/',1)[0]+'/bundle.zip')+').read_bytes()).decode()',timeout=120)
   tmp=bundle.with_suffix('.part');tmp.write_bytes(base64.b64decode(data));tmp.replace(bundle)
  finally:c.close()
 m,raw,_=gpu.bundle_files(bundle)
 assert hashlib.sha256(raw).hexdigest()==e['digest'] and m['source_commit']==e.get('source_commit',e['head'])
 state_file=out/'submission.json'
 if not state_file.exists() and e.get('run'):
  out.mkdir(exist_ok=True);(out/'manifest.json').write_bytes(raw);save(state_file,dict(repository=gpu.REPO,branch=branch,workflow=gpu.WORKFLOW,phase='dispatched',head_sha=e['runner_head'],run_id=e['run']))
 if state_file.exists():
  state=read(state_file);assert state['branch']==branch and (out/'manifest.json').read_bytes()==raw
  if state.get('run_id'):return state
  if state['phase']=='preparing':
   # The upstream submitter persists committed before creating the ref.
   if state.get('head_sha') or e.get('run'):raise ValueError('Ambiguous preparation state')
   out.rename(out.with_name(out.name+'.preparing-'+str(time.time_ns())))
  elif state['phase']=='committed':
   ref='refs/heads/'+branch
   try:found=gpu.api('git/ref/heads/'+branch)['object']['sha']
   except RuntimeError as ex:
    if '404' not in str(ex):raise
    found=gpu.api('git/refs',{'ref':ref,'sha':state['head_sha']})['object']['sha']
   assert found==state['head_sha']
   state.update(phase='dispatch_requested',requested_at=now());save(state_file,state)
   conf=gpu.api('actions/workflows/'+gpu.WORKFLOW+'/dispatches',{'ref':branch,'inputs':{k:state[k] for k in ('python_version','cuda_build')}})
   state.update(phase='dispatched',run_id=conf['workflow_run_id']);save(state_file,state);return state
  else:
   gpu.fetch(out,0);return read(state_file)
 return gpu.submit(bundle,out,branch)
def run_selected():
 items=discover()
 for e in items:
  if e['pr'] not in sys.argv[1:]:continue
  try:
   state=submit(e)
   if e['status']!='result_received':ticket_update(e,dict(status='running',run_id=state['run_id'],head_sha=state['head_sha']))
   print(e['pr'],e['head'][:8],state['run_id'],flush=True)
  except Exception as ex:print(e['pr'],str(ex)[:550],flush=True)
if __name__=='__main__':run_selected()
