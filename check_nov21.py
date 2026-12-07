"""Read the historical PR diagnostic from the configured AI_LOOP tree."""
from connection import Connection, parser
from jobs import discover


if __name__ == '__main__':
    with Connection(parser(__doc__).parse_args()).session() as conn:
        for e in discover(conn):
            if e.get('pr') not in ('49930','50072'):continue
            print(conn.call('e='+repr(e)+'\n'+"""import re
d=Path(e['path']).parent
j=d/('gpu-pr-backfill-'+str(e['run']))
p=json.loads(subprocess.check_output(['gitcode','api','repos/Ascend/pytorch/pulls/'+e['pr']]))
body=p['body'].replace('\\r\\n','\\n')
rows=[x for x in body.splitlines() if x.startswith('|') and any(v in x.split('|')[1].lower() for v in ('gpu','950'))]
receipt=json.loads((j/'readback.json').read_bytes()) if (j/'readback.json').exists() else {}
report=json.loads((d/'evidence/report.json').read_bytes()) if (d/'evidence/report.json').exists() else {}
fresh={f['file']:f['counts'] for row in report.get('results',[]) for f in row['files']}
result=[e['pr'],p['head']['sha'][:10],p['state'],(j/'status').read_text() if (j/'status').exists() else None,receipt.get('comments'),len(fresh),{k:sum(v.get(k,0) for v in fresh.values()) for k in ('passed','failed','skipped')},rows,(j/'error').read_text()[-600:] if (j/'error').exists() else None]"""),flush=True)
