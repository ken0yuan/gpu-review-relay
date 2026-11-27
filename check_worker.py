"""Read return status, including jobs queued before a worker has a PID."""
import json
from pathlib import PurePosixPath

from connection import call, w


for statefile in sorted((w / 'queue').glob('*.json')):
    job = json.loads(statefile.read_bytes())['job']
    if not job.get('run'):
        continue
    name = 'gpu-pr-backfill-' + str(job['run'])
    if (job.get('run_attempt') or 1) > 1:
        name += '-attempt-' + str(job['run_attempt'])
    folder = PurePosixPath(job['path']).parent / name
    print(job['pr'], call('j=Path(' + repr(str(folder)) + ')\n' +
                          "result={k:(j/k).read_text() if (j/k).exists() else None for k in ('status','pid')}"))
