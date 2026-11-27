from connection import w,call
from pathlib import Path
import json
for f in sorted((w/'queue').glob('*.json')):
 e=json.loads(f.read_bytes())['job']
 if e['pr'] not in ('49930','50072'):continue
 print(call('e='+repr(e)+'\n'+"""import re
d=Path(e['path']).parent
j=d/('gpu-pr-backfill-'+str(e['run']))
p=json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+e['pr']]))
body=p['body'].replace('\\r\\n','\\n')
rows=[x for x in body.splitlines() if x.startswith('|') and any(v in x.split('|')[1].lower() for v in ('gpu','950'))]
receipt=json.loads((j/'readback.json').read_bytes()) if (j/'readback.json').exists() else {}
report=json.loads((d/'evidence/report.json').read_bytes()) if (d/'evidence/report.json').exists() else {}
fresh={f['file']:f['counts'] for row in report.get('results',[]) for f in row['files']}
result=[e['pr'],p['head']['sha'][:10],p['state'],(j/'status').read_text() if (j/'status').exists() else None,receipt.get('comments'),len(fresh),{k:sum(v.get(k,0) for v in fresh.values()) for k in ('passed','failed','skipped')},rows,(j/'error').read_text()[-600:] if (j/'error').exists() else None]"""),flush=True)
