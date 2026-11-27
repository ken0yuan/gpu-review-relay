from pathlib import Path
import base64, json, sys, zlib
w=Path(__file__).resolve().parent
sys.path.insert(0, str(w / 'api-adaptation' / 'scripts'))
from step1_wsl_bridge import NativeClient, SourceShell

pre="""import base64,json,os,subprocess,tempfile
from pathlib import Path
r=Path('/home/workspace-ycy/SKILLS/AI_LOOP')
def git(*args,env=None,data=None):
 return subprocess.check_output(['git',*args],cwd=r,env=env,input=data)
def val(*args):return git(*args).decode().strip()
"""
def remote(s,code):
    b=base64.b64encode(zlib.compress((pre+code).encode())).decode()
    return s.call("import base64,zlib\nexec(zlib.decompress(base64.b64decode("+repr(b)+")))",timeout=100)

ALIAS='y00981897-npu-support-test'
def call(code):
 c=NativeClient(ALIAS)
 try:return remote(SourceShell(c,'python3 -B'),code)
 finally:c.close()
if __name__=='__main__':
 print(json.dumps(call("""out=[]
for row in json.loads((r/'data/pr-tracking.json').read_bytes()):
 n=row['pr_url'].split('/')[-1]
 if n not in ('49930','50072'):continue
 pr=json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+n]))
 for p in sorted((r/row['run_data']/'api-loop/reports').glob('pr'+n+'-review-gpu-*/step1-request.json')):
  t=json.loads(p.read_bytes());m=json.loads((p.parent/'manifest.json').read_bytes());out.append([n,pr['state'],pr['head']['sha'],p.parent.name,t['status'],t.get('run_id'),t['source'],t['branch'],m.get('source_commit'),m.get('source_root'),len(m['files']),m['results'][0]['test_files'][:1]])
result=out"""),indent=1))
