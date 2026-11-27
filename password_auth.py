"""Password authentication for a directly reachable SSH server."""
import getpass
import os
from pathlib import Path
import re
import socket
import subprocess
import sys


PROMPT = object()


def password_value(value, variable):
    if variable is not None:
        value = os.environ.get(variable)
        if not value:
            raise ValueError(f'SSH password environment variable {variable!r} is empty or missing')
    elif value is PROMPT:
        if not sys.stdin or not sys.stdin.isatty():
            raise ValueError('Interactive SSH password requires a terminal; use --password-env for scheduled tasks')
        value = getpass.getpass('SSH password: ')
    if not value:
        raise ValueError('SSH password must not be empty')
    return value


def ssh_settings(alias):
    # Let native OpenSSH resolve Host/HostName, Include, User and Port on Windows.
    output = subprocess.check_output(['ssh', '-G', alias], text=True, encoding='utf8',
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    settings = dict(line.split(' ', 1) for line in output.splitlines() if ' ' in line)
    if any(settings.get(key, 'none').lower() != 'none' for key in ('proxyjump', 'proxycommand')):
        raise ValueError('Password mode requires a directly reachable SSH host; the selected alias uses an SSH proxy')
    if any(settings.get(key, 'none').lower() != 'none' for key in ('revokedhostkeys', 'knownhostscommand')):
        raise ValueError('Password mode cannot apply this alias\'s external host key policy')
    return settings


def known_hosts_paths(value):
    # ssh -G joins paths without quoting embedded spaces. Start a new name only
    # at an absolute-path boundary; never treat a filename suffix as a trust file.
    for name in re.split(r' +(?=(?:[A-Za-z]:[\\/]|/|~[\\/]|__PROGRAMDATA__[\\/]|\\\\))', value):
        if not name or name.lower() == 'none':
            continue
        if os.name == 'nt':
            name = name.replace('__PROGRAMDATA__', os.environ.get('ProgramData', 'C:/ProgramData'))
        path = Path(name).expanduser()
        if path.is_file():
            yield path



def load_host_keys(client, identity, settings):
    from paramiko.hostkeys import HostKeyEntry

    for option in ('globalknownhostsfile', 'userknownhostsfile'):
        for path in known_hosts_paths(settings.get(option, '')):
            lookup = subprocess.run(['ssh-keygen', '-F', identity, '-f', str(path)],
                                    capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if lookup.returncode == 1 and not lookup.stderr:
                continue  # No entry for this server in this file.
            lookup.check_returncode()
            for line in lookup.stdout.decode('utf8').splitlines():
                if not line or line.startswith('#'):
                    continue
                if line.startswith('@revoked '):
                    raise ValueError('SSH host has a revoked key in ' + str(path))
                if line.startswith('@'):
                    continue  # Only explicitly trusted host keys can authenticate the server.
                entry = HostKeyEntry.from_line(line)
                if entry and entry.key:
                    client.get_host_keys().add(identity, entry.key.get_name(), entry.key)


def connect(alias, value, variable):
    try:
        import paramiko
    except ImportError as error:
        raise RuntimeError('Password authentication requires Paramiko. Run python -m pip install paramiko '
                           'with the Python interpreter used by the relay') from error

    settings = ssh_settings(alias)
    host, port = settings['hostname'], int(settings['port'])
    # OpenSSH uses HostKeyAlias verbatim, even for a non-default port.
    key_alias = settings.get('hostkeyalias')
    aliased = bool(key_alias and key_alias.lower() != 'none')
    identity = key_alias if aliased else (host if port == 22 else f'[{host}]:{port}')
    client = paramiko.SSHClient()
    load_host_keys(client, identity, settings)
    password = password_value(value, variable)
    sock = socket.create_connection((host, port), timeout=20)
    try:
        client.connect(key_alias if aliased else host, port=22 if aliased else port,
                       username=settings['user'], password=password, sock=sock, timeout=20,
                       auth_timeout=20, banner_timeout=20, allow_agent=False, look_for_keys=False)
        client.get_transport().set_keepalive(15)
        return client
    except BaseException:
        client.close()
        sock.close()
        raise
