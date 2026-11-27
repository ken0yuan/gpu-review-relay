"""Linux Claude Code hook for the AI_LOOP workspace. Install per server account."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile


def targets_skill(event):
    if event['hook_event_name'] == 'UserPromptSubmit':
        words = event['prompt'].lstrip().split(maxsplit=1)
        if not words or not words[0].startswith('/'):
            return False
        name = words[0][1:]
    elif event['hook_event_name'] == 'PreToolUse' and event['tool_name'] == 'Skill':
        name = event['tool_input']['skill']
    else:
        return False
    return name.rsplit(':', 1)[-1].casefold().replace('_', '-') == 'ai-loop'


def ancestry():
    pid = os.getppid()
    while pid > 1:
        proc = Path('/proc') / str(pid)
        # comm in /proc/PID/stat may contain spaces or parentheses.
        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        yield proc, fields[19]  # starttime, counted from field 3
        pid = int(fields[1])


def is_claude(proc):
    exe = (proc / 'exe').resolve(strict=True)
    installed = shutil.which('claude')
    if installed and exe == Path(installed).resolve() and exe.name not in ('node', 'bun'):
        return True
    if exe.name in ('claude', 'claude-code') or (
            exe.parent.parts[-4:] == ('.local', 'share', 'claude', 'versions')):
        return True
    if exe.name in ('node', 'bun'):
        args = (proc / 'cmdline').read_bytes().split(b'\0')[1:]
        return any(os.fsdecode(a).endswith('/@anthropic-ai/claude-code/cli.js') for a in args)
    return False


def holds_lock(proc, identity):
    """Only accept an open file description with an exclusive flock on this inode."""
    try:
        for fd in (proc / 'fd').iterdir():
            try:
                if os.path.samestat(fd.stat(), identity):
                    info = (proc / 'fdinfo' / fd.name).read_text()
                    if any(line.startswith('lock:') and line.split()[2:5] ==
                           ['FLOCK', 'ADVISORY', 'WRITE'] for line in info.splitlines()):
                        return True
            except (OSError, ValueError):
                continue
    except (FileNotFoundError, PermissionError):
        pass
    return False


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write('\n')
    try:
        if path.exists():
            temp.chmod(path.stat().st_mode & 0o777)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def acquire(root):
    lockpath = root / 'data/.pr-review-cycle.lock'
    record = lockpath.with_name('.manual-claude-owner.json')
    # Fast path for scheduled jobs and the relay, including parents that keep
    # the descriptor themselves instead of passing it through exec.
    parents = list(ancestry())
    with lockpath.open('a') as workspace:
        identity = os.fstat(workspace.fileno())
        if any(holds_lock(proc, identity) for proc, _ in parents):
            return
        owner, birth = next(((p, start) for p, start in parents if is_claude(p)), (None, None))
        if owner is None:
            raise RuntimeError('无法识别启动 AI_LOOP 的 Claude Code 进程。')
        try:
            fcntl.flock(workspace, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if record.exists():
                previous = json.loads(record.read_bytes())
                family = {(int(proc.name), start) for proc, start in parents}
                if ((previous['owner'], previous['birth']) in family and
                        holds_lock(Path('/proc') / str(previous['keeper']), identity)):
                    return
            raise RuntimeError('AI_LOOP 工作区正在被占用，本次调用已阻止；释放后可重试。') from None

        # The pidfd becomes readable on exit, including SIGKILL. Unlike a PID
        # poll, it can never follow a recycled process ID.
        owner_fd = os.pidfd_open(int(owner.name))
        try:
            child = subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
                                      '--hold', str(owner_fd)], pass_fds=(workspace.fileno(), owner_fd),
                                     start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                atomic_json(record, dict(owner=int(owner.name), birth=birth, keeper=child.pid))
            except BaseException:
                child.kill()
                child.wait()
                raise
        finally:
            os.close(owner_fd)


def install(root, settings):
    if not (root / 'SKILL.md').is_file() or not (root / 'data').is_dir():
        raise ValueError('Expected the AI_LOOP skill root containing SKILL.md and data/')
    settings.parent.mkdir(parents=True, exist_ok=True)
    config = json.loads(settings.read_bytes()) if settings.exists() else {}
    if config.get('disableAllHooks'):
        raise ValueError('Claude Code hooks are disabled in the selected settings')
    command = shlex.join([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
                          '--root', str(root)]) + ' || exit 2'
    handler = dict(type='command', command=command, timeout=10, onFailure='block')
    hooks = config.setdefault('hooks', {})
    for event, matcher in [('UserPromptSubmit', None), ('PreToolUse', 'Skill')]:
        rule = dict(hooks=[handler])
        if matcher:
            rule['matcher'] = matcher
        rules = hooks.setdefault(event, [])
        if rule not in rules:
            rules.append(rule)
    atomic_json(settings, config)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--install', type=Path, metavar='SETTINGS_JSON')
    parser.add_argument('--hold', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.hold is not None:
        watch = select.poll()
        watch.register(args.hold, select.POLLIN)
        watch.poll()
    elif args.install:
        install(args.root.resolve(), args.install.expanduser())
    elif targets_skill(json.load(sys.stdin)):
        acquire(args.root.resolve())


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('AI_LOOP 锁检查失败：' + str(exc), file=sys.stderr)
        sys.exit(2)
