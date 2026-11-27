from connection import w,call,json
for p in (w/'queue').glob('*.json'):
 e=json.loads(p.read_bytes())['job']
 print(call('e='+repr(e)+'\n'+"""j=Path(e['path']).parent/('gpu-pr-backfill-'+str(e['run']))
pid=(j/'pid').read_text()
proc=Path('/proc')/pid
kids=(proc/'task'/pid/'children').read_text().split() if proc.is_dir() else []
result=[e['pr'],pid,[(k,(Path('/proc')/k/'comm').read_text().strip()) for k in kids if (Path('/proc')/k/'comm').exists()],(j/'status').read_text() if (j/'status').exists() else None]"""))
