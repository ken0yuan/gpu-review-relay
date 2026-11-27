"""Password entry points and a local SSH protocol exchange using disposable credentials."""
import contextlib
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import connection
import password_auth

try:
    import paramiko
except ImportError:
    paramiko = None


def cli(*args):
    return connection.parser('test').parse_args(['--ssh-host', 'fixture', '--remote-skill-root', '/skills', *args])


class PasswordOptions(unittest.TestCase):
    def test_plain_interactive_and_environment(self):
        self.assertEqual(cli('--password=example').password, 'example')
        with patch('sys.stdin.isatty', return_value=True), patch('getpass.getpass', return_value='typed') as prompt:
            self.assertEqual(password_auth.password_value(cli('--password').password, None), 'typed')
            prompt.assert_called_once()
        with patch.dict(os.environ, {'RELAY_TEST_PASSWORD':'value with spaces'}):
            self.assertEqual(password_auth.password_value(None, cli('--password-env','RELAY_TEST_PASSWORD').password_env),
                             'value with spaces')

    def test_unattended_prompt_and_missing_password_fail(self):
        with patch('sys.stdin.isatty', return_value=False), self.assertRaisesRegex(ValueError, 'terminal'):
            password_auth.password_value(cli('--password').password, None)
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, 'empty or missing'):
            password_auth.password_value(None, 'RELAY_TEST_PASSWORD')
        with self.assertRaisesRegex(ValueError, 'empty'):
            password_auth.password_value('', None)

    def test_session_selects_password_transport_and_closes_it(self):
        conn = connection.Connection(cli('--password-env', 'RELAY_TEST_PASSWORD'))
        client = Mock()
        with patch.object(password_auth, 'connect', return_value=client) as dial, patch.object(conn.bridge, 'SourceShell'), \
                patch.object(conn.bridge, 'NativeClient', side_effect=AssertionError('key-only SSH')):
            with conn.session():
                dial.assert_called_once_with('fixture', None, 'RELAY_TEST_PASSWORD')
        client.close.assert_called_once()

    def test_resolve_alias_and_refuse_to_bypass_proxy(self):
        output = 'user tester\nhostname 127.0.0.1\nport 2022\n'
        with patch('subprocess.check_output', return_value=output) as ssh:
            self.assertEqual(password_auth.ssh_settings('fixture')['port'], '2022')
            self.assertEqual(ssh.call_args.args[0], ['ssh','-G','fixture'])
        for proxy in ('proxyjump gateway', 'proxycommand gateway'):
            with patch('subprocess.check_output', return_value=output+proxy), self.assertRaisesRegex(ValueError, 'proxy'):
                password_auth.ssh_settings('fixture')


@unittest.skipUnless(paramiko, 'optional password dependency')
class PasswordExchange(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = paramiko.RSAKey.generate(2048)

    def exchange(self, known_key, secret, alias=None):
        credentials = []
        shell_ready = threading.Event()

        class Server(paramiko.ServerInterface):
            def get_allowed_auths(self, username):
                return 'password'

            def check_auth_password(self, username, password):
                credentials.append((username, password))
                return paramiko.AUTH_SUCCESSFUL if password == 'test 密 42&' else paramiko.AUTH_FAILED

            def check_channel_request(self, kind, chanid):
                return paramiko.OPEN_SUCCEEDED

            def check_channel_pty_request(self, *args):
                return True

            def check_channel_shell_request(self, channel):
                shell_ready.set()
                return True

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            known = Path(tmp) / 'known hosts'
            identity = alias or '[127.0.0.1]:2022'
            known.write_text(f'{identity} {known_key.get_name()} {known_key.get_base64()}\n' if known_key else '')
            settings = {'hostname':'127.0.0.1', 'port':'2022', 'user':'fixture-user',
                        'userknownhostsfile':str(known), 'hostkeyalias':alias}
            listener = stack.enter_context(socket.socket())
            listener.bind(('127.0.0.1',0))
            listener.listen(1)
            listener.settimeout(4)
            client_socket = stack.enter_context(socket.create_connection(listener.getsockname(),timeout=4))
            server_socket, _ = listener.accept()
            transport = paramiko.Transport(server_socket)
            stack.callback(transport.close)
            transport.add_server_key(self.key)
            transport.start_server(event=threading.Event(), server=Server())
            def serve():
                channel = transport.accept(4)
                if channel is not None and shell_ready.wait(4):
                    channel.sendall(b'shell-ready')
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                with patch.object(password_auth,'ssh_settings',return_value=settings), \
                        patch('socket.create_connection',return_value=client_socket) as dial:
                    try:
                        client = password_auth.connect('fixture', secret, None)
                    except paramiko.SSHException as error:
                        return credentials, type(error)
                    with client, client.invoke_shell() as channel:
                        channel.settimeout(4)
                        self.assertEqual(channel.recv(32), b'shell-ready')
                    dial.assert_called_once_with(('127.0.0.1',2022),timeout=20)
                    return credentials, None
            finally:
                transport.close()
                thread.join(5)
                self.assertFalse(thread.is_alive())

    def test_revoked_entry_blocks_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'known hosts'
            public = f'{self.key.get_name()} {self.key.get_base64()}'
            path.write_text(f'fixture {public}\n@revoked fixture {public}\n')
            with self.assertRaisesRegex(ValueError, 'revoked'):
                password_auth.load_host_keys(paramiko.SSHClient(), 'fixture', {'userknownhostsfile':str(path)})

    def test_accept_password_and_open_shell(self):
        credentials, error = self.exchange(self.key, 'test 密 42&', 'fixture-key-alias')
        self.assertIsNone(error)
        self.assertEqual(credentials, [('fixture-user', 'test 密 42&')])

    def test_wrong_password(self):
        credentials, error = self.exchange(self.key, 'wrong')
        self.assertEqual(credentials, [('fixture-user','wrong')])
        self.assertEqual(error, paramiko.AuthenticationException)

    def test_unknown_and_changed_keys_reject_before_authentication(self):
        for key in (None, paramiko.RSAKey.generate(2048)):
            with self.subTest(known=key is not None):
                credentials, error = self.exchange(key, 'test 密 42&')
                self.assertEqual(credentials, [])
                self.assertTrue(issubclass(error, paramiko.SSHException))
