"""SSH transport for one workstation poll. Skill roots are supplied by the caller."""
import argparse
import base64
from contextlib import contextmanager
import json
from pathlib import Path, PurePosixPath
import re
import sys
import zlib

import password_auth

w = Path(__file__).resolve().parent
LOCAL_SETTINGS = w / 'relay.local.json'


def parser(description):
    cli = argparse.ArgumentParser(description=description)
    cli.add_argument('--ssh-host', required=True, help='OpenSSH host alias or user@host')
    cli.add_argument('--ssh-mode', choices=('auto', 'pipe', 'pty'), default='auto',
                     help='SSH channel: auto uses relay.local.json; pipe disables PTY; pty enables PTY')
    cli.add_argument('--remote-skill-root', required=True, help='Absolute Linux parent of AI_LOOP and api-adaptation')
    cli.add_argument('--local-skill-root', type=Path, default=w, help='Windows parent of api-adaptation (default: relay directory)')
    auth = cli.add_mutually_exclusive_group()
    auth.add_argument('--password', nargs='?', const=password_auth.PROMPT, metavar='VALUE',
                      help='SSH password; omit VALUE to enter it privately in the terminal')
    auth.add_argument('--password-env', metavar='NAME', help='Read the SSH password from this environment variable')
    return cli


class Connection:
    def __init__(self, args):
        self.host = args.ssh_host
        root = PurePosixPath(args.remote_skill_root)
        if not self.host or self.host.startswith('-') or not root.is_absolute() or '..' in root.parts:
            raise ValueError('Expected an SSH destination and an absolute remote skill root')
        mode = getattr(args, 'ssh_mode', 'auto')
        self.use_pty = mode != 'pipe'
        settings = json.loads(LOCAL_SETTINGS.read_text(encoding='utf-8')) if LOCAL_SETTINGS.is_file() else {}
        if not isinstance(settings, dict):
            raise ValueError('relay.local.json must contain a JSON object')
        github_repo = settings.get('github_repo')
        if github_repo is not None and (not isinstance(github_repo, str)
                or not re.fullmatch(r'[\w.-]+/[\w.-]+', github_repo)):
            raise ValueError('relay.local.json github_repo must use owner/repository')
        if mode == 'auto':
            pipe_hosts = settings.get('pipe_hosts', [])
            if not isinstance(pipe_hosts, list) or any(
                    not isinstance(host, str) or not host.strip() for host in pipe_hosts):
                raise ValueError('relay.local.json pipe_hosts must be a list of hostnames')
            destination = self.host.rsplit('@', 1)[-1].lower()
            self.use_pty = destination not in {host.strip().lower() for host in pipe_hosts}
        self.root = str(root)
        self.password = args.password
        self.password_env = args.password_env
        scripts = args.local_skill_root.resolve() / 'api-adaptation/scripts'
        for name in ('step1_wsl_gpu', 'step1_wsl_bridge'):
            if not (scripts / (name + '.py')).is_file():
                raise FileNotFoundError(scripts / (name + '.py'))
        # Each CLI process uses one installation, including the helper modules it imports.
        sys.path.insert(0, str(scripts))
        import step1_wsl_gpu
        import step1_wsl_bridge
        if any(Path(mod.__file__).resolve().parent != scripts for mod in (step1_wsl_gpu, step1_wsl_bridge)):
            raise RuntimeError('A different api-adaptation installation is already loaded in this process')
        if github_repo is not None:
            step1_wsl_gpu.REPO = github_repo
        self.gpu = step1_wsl_gpu
        self.bridge = step1_wsl_bridge

    @contextmanager
    def session(self):
        if self.password is None and self.password_env is None:
            client = (self.bridge.NativeClient(self.host) if self.use_pty else
                      self.bridge.NativeClient(self.host, use_pty=False))
        else:
            client = password_auth.connect(self.host, self.password, self.password_env)
        try:
            self.shell = (self.bridge.SourceShell(client, 'python3 -B') if self.use_pty else
                          self.bridge.SourceShell(client, 'python3 -B', use_pty=False))
            helper = self.shell.call("import tempfile\nwith tempfile.NamedTemporaryFile(suffix='.py',delete=False) as f: result=f.name")
            try:
                self.shell.upload(helper, (w / 'server/relay_requests.py').read_bytes())
                self.prefix = (f"import runpy\nfrom pathlib import Path\nr=(Path({self.root!r})/'AI_LOOP').resolve(strict=True)\n"
                               f"globals().update(runpy.run_path({helper!r}, init_globals={{'r':r}}))\n")
                yield self
            finally:
                self.shell.call(f'from pathlib import Path\nPath({helper!r}).unlink(missing_ok=True);result=True')
        finally:
            client.close()

    def call(self, code):
        encoded = base64.b64encode(zlib.compress((self.prefix + code).encode('utf8'))).decode('ascii')
        command = f'import base64,zlib\nexec(zlib.decompress(base64.b64decode({encoded!r})))'
        if len(command) <= 2000:
            return self.shell.call(command, timeout=120)
        # SourceShell wraps commands for an interactive terminal with a 4000-byte limit.
        temp = self.shell.call("import tempfile\nwith tempfile.NamedTemporaryFile(delete=False) as f: result=f.name")
        try:
            self.shell.upload(temp, (self.prefix + code).encode('utf8'))
            return self.shell.call(f'from pathlib import Path\nexec(Path({temp!r}).read_bytes())', timeout=120)
        finally:
            self.shell.call(f'from pathlib import Path\nPath({temp!r}).unlink(missing_ok=True);result=True')
