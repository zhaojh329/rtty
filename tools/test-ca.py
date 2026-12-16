#!/usr/bin/env python3
"""Run with python3 tools/test-ca.py build/src/rtty and the openssl CLI installed."""

import socket
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path


def check(expected, *options):
    with socket.create_server(('127.0.0.1', 0)) as listener:
        listener.settimeout(5)
        args = [rtty, '-s', '-I', 'test-ca', '-h', '127.0.0.1',
                '-p', str(listener.getsockname()[1]), *options]
        with subprocess.Popen(args, cwd=root) as proc:
            try:
                with listener.accept()[0] as conn:
                    conn.settimeout(5)
                    try:
                        with tls.wrap_socket(conn, server_side=True) as peer:
                            # Mbed TLS can finish the handshake before rtty checks
                            # the certificate, so wait for registration data.
                            registered = bool(peer.recv(1))
                    except (ssl.SSLError, ConnectionResetError):
                        registered = False

                if proc.wait(timeout=5) != 0 or registered != expected:
                    raise AssertionError(f'{options}: registered={registered}, exit={proc.returncode}')
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == '__main__':
    rtty = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ('server', 'other'):
            subprocess.run([
                'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                '-keyout', name + '.key', '-out', name + '.crt', '-subj', '/CN=' + name,
                '-addext', 'subjectAltName=IP:127.0.0.1'
            ], cwd=root, check=True, stderr=subprocess.PIPE)

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(root / 'server.crt', root / 'server.key')
        ini = root / 'test.ini'
        ini.write_text('[ssl]\ncacert = server.crt\n')

        check(False)
        check(True, '--insecure')
        check(True, '--conf', 'test.ini')
        check(True, '-C', 'server.crt')
        check(False, '-C', 'other.crt')
        check(False, '--conf', 'test.ini', '--cacert', 'other.crt')
        check(False, '-C', 'server.crt', '-C', 'other.crt')
        check(True, '-C', 'missing.crt', '-C', 'server.crt')

        failed = subprocess.run([rtty, '-s', '-I', 'test-ca', '-h', '127.0.0.1', '-p', '0',
                                 '--conf', 'test.ini', '-C', 'missing.crt'], cwd=root, timeout=5)
        if failed.returncode <= 0:
            raise AssertionError('an unreadable CA override must cause a startup error')

        ini.write_text('[ssl]\ncacert = missing.crt\n')
        check(True, '--cacert', 'server.crt', '--conf', 'test.ini')

    print('CA selection tests passed')
