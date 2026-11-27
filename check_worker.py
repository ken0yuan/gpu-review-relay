"""Read backfill status for tickets discovered in the configured AI_LOOP tree."""
from pathlib import PurePosixPath
from connection import Connection, parser
from jobs import discover


if __name__ == '__main__':
    with Connection(parser(__doc__).parse_args()).session() as conn:
        for job in discover(conn):
            if not job.get('run'):
                continue
            name = 'gpu-pr-backfill-' + str(job['run'])
            if (job.get('run_attempt') or 1) > 1:
                name += '-attempt-' + str(job['run_attempt'])
            folder = PurePosixPath(job['path']).parent / name
            print(job['pr'], conn.call('j=Path(' + repr(str(folder)) + ')\n' +
                                  "result={k:(j/k).read_text() if (j/k).exists() else None for k in ('status','pid')}"))
