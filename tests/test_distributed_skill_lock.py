import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


class DistributedLockTest(unittest.TestCase):
    def setUp(self):
        if os.name != 'posix' or not Path('/proc/self/fdinfo').is_dir():
            self.skipTest('Linux flock test')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.script = self.root/'scripts/workspace_lock.py'
        self.script.parent.mkdir()
        src = Path(__file__).resolve().parents[1]/'server/skill-entry/scripts/workspace_lock.py'
        shutil.copyfile(src, self.script)

    def run_lock(self, *args):
        return subprocess.run(['python3','-B',str(self.script),*args], capture_output=True,
                              text=True, timeout=4)

    def test_two_generic_callers_release_only_their_task(self):
        first = self.run_lock('enter')
        self.assertEqual(first.returncode, 0, first.stderr)
        ticket = first.stdout.strip()
        try:
            self.assertEqual(self.run_lock('enter',ticket).stdout.strip(), ticket)
            self.assertNotEqual(self.run_lock('enter').returncode, 0)
            self.assertEqual(self.run_lock('leave','0'*32).returncode, 0)
            self.assertNotEqual(self.run_lock('enter').returncode, 0)
        finally:
            self.run_lock('leave',ticket).check_returncode()
        second = self.run_lock('enter')
        second.check_returncode()
        self.run_lock('leave',second.stdout.strip()).check_returncode()

    def test_outer_scheduler_and_owner_exit(self):
        (self.root/'data').mkdir()
        result = subprocess.check_output(['flock','-x',str(self.root/'data/.pr-review-cycle.lock'),
                                          'python3','-B',str(self.script),'enter'],text=True)
        self.assertEqual(result.strip(),'inherited')
        owner = subprocess.Popen(['sleep','60'])
        try:
            first = self.run_lock('enter','--owner-pid',str(owner.pid))
            first.check_returncode()
        finally:
            owner.terminate()
            owner.wait()
        for _ in range(20):
            acquired = self.run_lock('enter')
            if acquired.returncode == 0:
                self.run_lock('leave',acquired.stdout.strip()).check_returncode()
                break
            time.sleep(.05)
        else:
            self.fail('Lock still held after task exit')
