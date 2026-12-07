"""No-PTY regression coverage for polling, uploads, and result framing."""
import contextlib
import hashlib
import io
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from connection import Connection, parser


def connection(host='relay-fixture', *options):
    return Connection(parser('test').parse_args([
        '--ssh-host', host, '--remote-skill-root', '/skills', *options]))


class FramedChannel:
    closed = False

    def __init__(self):
        self.sent = []
        self.data = b''
        self.commands = []

    def exec_command(self, command):
        self.commands.append(command)

    def sendall(self, command):
        self.sent.append(command)
        if command.startswith('stty'):
            return
        python, option, flag, wrapper = shlex.split(command)
        assert (python, option, flag) == ('python3', '-B', '-c')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            exec(wrapper, {})
        self.data += output.getvalue().encode()

    def recv_ready(self):
        return bool(self.data)

    def recv(self, size):
        result, self.data = self.data[:size], self.data[size:]
        return result


class TransportMode(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = Path(temp.name) / 'relay.local.json'
        config.write_text(
            '{"pipe_hosts":["relay-fixture","relay-fixture-batch","192.0.2.10"]}',
            encoding='utf-8',
        )
        override = patch('connection.LOCAL_SETTINGS', config)
        override.start()
        self.addCleanup(override.stop)

    def test_configured_aliases_and_address_use_pipe(self):
        for host in ('relay-fixture', 'relay-fixture-batch',
                     '192.0.2.10', 'root@192.0.2.10'):
            with self.subTest(host=host):
                conn = connection(host)
                self.assertFalse(conn.use_pty)
                self.assertEqual(conn.host, host)

    def test_other_servers_and_explicit_overrides(self):
        self.assertTrue(connection('legacy-fixture').use_pty)
        self.assertTrue(connection('fixture').use_pty)
        self.assertTrue(connection('relay-fixture', '--ssh-mode', 'pty').use_pty)
        self.assertFalse(connection('fixture', '--ssh-mode', 'pipe').use_pty)
        with tempfile.TemporaryDirectory() as temp:
            with patch('connection.LOCAL_SETTINGS', Path(temp) / 'missing.json'):
                self.assertTrue(connection('relay-fixture').use_pty)

    def test_session_routes_key_and_password_modes_without_pty(self):
        for password in (False, True):
            with self.subTest(password=password):
                options = ('--password-env', 'RELAY_TEST_SECRET') if password else ()
                conn = connection('relay-fixture', *options)
                client = Mock()
                with patch.object(conn.bridge, 'NativeClient', return_value=client) as native, \
                        patch('password_auth.connect', return_value=client) as auth, \
                        patch.object(conn.bridge, 'SourceShell') as source:
                    with conn.session():
                        source.assert_called_once_with(client, 'python3 -B', use_pty=False)
                    if password:
                        auth.assert_called_once_with(conn.host, None, 'RELAY_TEST_SECRET')
                        native.assert_not_called()
                    else:
                        native.assert_called_once_with(conn.host, use_pty=False)
                        auth.assert_not_called()
                    client.close.assert_called_once()


class NativeTransport(unittest.TestCase):
    def test_no_pty_argv_and_eof_shutdown(self):
        bridge = connection().bridge
        process = Mock(stdin=io.BytesIO(), stdout=io.BytesIO())
        with patch.object(bridge.subprocess, 'Popen', return_value=process) as start, \
                patch.object(bridge.threading, 'Thread'):
            client = bridge.NativeClient('fixture', use_pty=False)
            argv = start.call_args.args[0]
            self.assertIn('-T', argv)
            self.assertNotIn('-tt', argv)
            self.assertEqual(argv[-2:], ['fixture', 'bash -s'])
            client.channel.sendall('printf probe\n')
            self.assertEqual(process.stdin.getvalue(), b'printf probe\n')
            client.close()
            self.assertTrue(process.stdin.closed)
            process.terminate.assert_not_called()
            process.wait.assert_called_once_with(timeout=10)

    def test_legacy_channel_keeps_pty_and_timeout_is_bounded(self):
        bridge = connection().bridge
        process = Mock(stdin=io.BytesIO(), stdout=io.BytesIO())
        with patch.object(bridge.subprocess, 'Popen', return_value=process) as start, \
                patch.object(bridge.threading, 'Thread'):
            client = bridge.NativeClient('legacy')
            self.assertIn('-tt', start.call_args.args[0])
            client.close()
            process.terminate.assert_called_once()
        process = Mock(stdin=io.BytesIO(), stdout=io.BytesIO())
        process.wait.side_effect = [subprocess.TimeoutExpired('ssh', 10), 0]
        with patch.object(bridge.subprocess, 'Popen', return_value=process), \
                patch.object(bridge.threading, 'Thread'):
            client = bridge.NativeClient('fixture', use_pty=False)
            client.close()
            process.terminate.assert_called_once()


class CommandFraming(unittest.TestCase):
    def test_native_poll_upload_and_return_roundtrip(self):
        source = connection().bridge.SourceShell
        channel = FramedChannel()
        client = Mock(spec=['open_command_channel'])
        client.open_command_channel.return_value = channel
        shell = source(client, 'python3 -B', use_pty=False)
        self.assertEqual(shell.call("result={'status':'running','attempt':2}"),
                         {'status': 'running', 'attempt': 2})
        payload = bytes(range(256)) * 16
        with tempfile.TemporaryDirectory() as temporary:
            path = str(Path(temporary) / 'result package.zip')
            shell.upload(path, payload)
            returned = shell.call('from pathlib import Path\nimport hashlib\nresult=hashlib.sha256(Path(' + repr(path) + ').read_bytes()).hexdigest()')
            self.assertEqual(returned, hashlib.sha256(payload).hexdigest())
        self.assertFalse(any(command.startswith('stty') for command in channel.sent))

    def test_paramiko_command_channel_skips_terminal_request(self):
        source = connection().bridge.SourceShell
        channel = FramedChannel()
        client = Mock(spec=['get_transport', 'invoke_shell'])
        client.get_transport.return_value.open_session.return_value = channel
        shell = source(client, 'python3 -B', use_pty=False)
        self.assertEqual(channel.commands, ['bash -s'])
        client.invoke_shell.assert_not_called()
        self.assertEqual(shell.call('result=42'), 42)

    def test_legacy_initialization_and_remote_errors_are_preserved(self):
        source = connection().bridge.SourceShell
        channel = FramedChannel()
        client = Mock(spec=['invoke_shell'])
        client.invoke_shell.return_value = channel
        shell = source(client, 'python3 -B')
        client.invoke_shell.assert_called_once_with(width=200, height=40)
        self.assertTrue(channel.sent[0].startswith('stty'))
        with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
            shell.call("raise ValueError('fixture failure')")
