import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

if sys.platform != 'linux':
    raise unittest.SkipTest('Linux workspace lock')

import fcntl
from server.ai_loop_lock import install

HOOK = Path(__file__).resolve().parents[1] / 'server/ai_loop_lock.py'
DRIVER = """
import json, subprocess, sys
for line in sys.stdin:
    p = subprocess.run([sys.executable, '-I', '-B', sys.argv[1], '--root', sys.argv[2]],
                       input=line, text=True, capture_output=True, timeout=6)
    print(json.dumps([p.returncode,p.stderr]), flush=True)
"""


class ManualLockTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root/'data').mkdir()
        (self.root/'SKILL.md').touch()
        self.fake_cli = self.root/'claude'
        shutil.copyfile(sys.executable, self.fake_cli)
        self.fake_cli.chmod(0o700)
        self.lock = self.root/'data/.pr-review-cycle.lock'

    def session(self, prefix=()):
        p = subprocess.Popen([*prefix, str(self.fake_cli), '-c', DRIVER, str(HOOK), str(self.root)],
                             text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        def close():
            p.kill()
            p.wait(timeout=5)
            p.stdin.close()
            p.stdout.close()
        self.addCleanup(close)
        return p

    def invoke(self, session, name='/AI_LOOP arg', tool=False):
        event = (dict(hook_event_name='PreToolUse', tool_name='Skill', tool_input={'skill':name})
                 if tool else dict(hook_event_name='UserPromptSubmit', prompt=name))
        session.stdin.write(json.dumps(event)+'\n')
        session.stdin.flush()
        rc, detail = json.loads(session.stdout.readline())
        if rc:
            self.assertIn('占用', detail)
        return rc

    def test_manual_session_reentry_competition_and_crash(self):
        first, second = self.session(), self.session()
        self.assertEqual(self.invoke(first, '/help'), 0)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.invoke(first), 0)
        self.assertEqual(self.invoke(first, 'ai-loop', tool=True), 0)
        with self.lock.open('a') as probe, self.assertRaises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.invoke(second, '/ai-loop'), 2)
        self.assertEqual(self.invoke(second, 'ai-loop', tool=True), 2)
        first.kill()
        first.wait(timeout=5)
        for _ in range(40):
            if self.invoke(second) == 0:
                break
            time.sleep(.02)
        else:
            self.fail('Lock did not release after Claude exited')

    def test_background_or_relay_holds_lock(self):
        session = self.session()
        # Hold the lock in a separate process so the test driver itself is not
        # an ancestor owning it.
        command = [sys.executable, '-c', "import fcntl,sys; f=open(sys.argv[1],'a');"
                   "fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); input()", str(self.lock)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as job:
            try:
                self.assertEqual(job.stdout.readline().strip(), 'ready')
                self.assertEqual(self.invoke(session), 2)
            finally:
                job.stdin.write('\n')
                job.stdin.flush()
        self.assertEqual(self.invoke(session), 0)

    def test_real_flock_wrapper_and_noninheriting_scheduler(self):
        for prefix in (['flock','-x',str(self.lock)],
                       ['bash','-c','exec 9>>"$1"; flock -x 9; shift; exec "$@"','sh',str(self.lock)],
                       [sys.executable,'-c',"import fcntl,subprocess,sys; f=open(sys.argv[1],'a');"
                        "fcntl.flock(f,fcntl.LOCK_EX); sys.exit(subprocess.call(sys.argv[2:]))",
                        str(self.lock)]):
            with self.subTest(prefix=prefix[0]):
                session = self.session(prefix)
                try:
                    self.assertEqual(self.invoke(session), 0)
                    self.assertFalse((self.root/'data/.manual-claude-owner.json').exists())
                finally:
                    session.stdin.close()
                    session.wait(timeout=5)

    def test_install_preserves_existing_hooks(self):
        settings = self.root/'settings.json'
        settings.write_text('{"hooks":{"Stop":[]},"other":1}')
        install(self.root, settings)
        install(self.root, settings)
        config = json.loads(settings.read_bytes())
        self.assertEqual(config['other'], 1)
        self.assertEqual(config['hooks']['Stop'], [])
        self.assertEqual(len(config['hooks']['UserPromptSubmit']), 1)
        self.assertEqual(config['hooks']['PreToolUse'][0]['matcher'], 'Skill')
