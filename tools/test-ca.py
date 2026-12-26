#!/usr/bin/env python3
"""Run with python3 tools/test-ca.py build/src/rtty and the openssl CLI installed."""

import socket
import ssl
import struct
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


def recv_exact(peer, size):
    data = b''
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            raise AssertionError('unexpected EOF')
        data += chunk
    return data


def recv_msg(peer):
    kind, size = struct.unpack('!BH', recv_exact(peer, 3))
    return kind, recv_exact(peer, size)


def check_http(expected, *options, secure_main=False):
    """Forward a real HTTPS request through rtty's HTTP protocol."""
    with socket.create_server(('127.0.0.1', 0)) as control, \
            socket.create_server(('127.0.0.1', 0)) as upstream:
        control.settimeout(5)
        upstream.settimeout(5)
        args = [rtty, '-I', 'test-http-ca', '-h', '127.0.0.1',
                '-p', str(control.getsockname()[1]), '--http-timeout', '5']
        if secure_main:
            args += ['-s', '-C', 'other.crt']
        with subprocess.Popen([*args, *options], cwd=root) as proc:
            try:
                peer = control.accept()[0]
                peer.settimeout(5)
                if secure_main:
                    peer = control_tls.wrap_socket(peer, server_side=True)
                with peer:
                    assert recv_msg(peer)[0] == 0, 'missing registration'
                    peer.sendall(b'\x00\x00\x01\x00')
                    address = bytes(18)
                    request = b'GET / HTTP/1.0\r\nHost: localhost\r\n\r\n'
                    payload = (b'\x01' + address + socket.inet_aton('127.0.0.1') +
                               struct.pack('!H', upstream.getsockname()[1]) + request)
                    peer.sendall(struct.pack('!BH', 8, len(payload)) + payload)
                    received = False
                    with upstream.accept()[0] as conn:
                        conn.settimeout(5)
                        try:
                            with tls.wrap_socket(conn, server_side=True) as target:
                                data = b''
                                while not data.endswith(b'\r\n\r\n'):
                                    chunk = target.recv(4096)
                                    if not chunk:
                                        break
                                    data += chunk
                                received = data == request
                                if received:
                                    response = b'HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nOK'
                                    target.sendall(response)
                                    forwarded = b''
                                    while len(forwarded) < len(response):
                                        kind, body = recv_msg(peer)
                                        assert kind == 8 and body[:18] == address
                                        assert body[18:], 'proxy closed before response'
                                        forwarded += body[18:]
                                    assert forwarded == response
                        except (ssl.SSLError, ConnectionResetError):
                            if expected:
                                raise
                    assert received == expected, f'{options}: forwarded={received}'
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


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
        control_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        control_tls.load_cert_chain(root / 'other.crt', root / 'other.key')
        ini = root / 'test.ini'
        ini.write_text('[ssl]\ncacert = server.crt\n')

        check(False)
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

        # Proxy trust must not enable main-server trust, or vice versa.
        check(False, '--http-cacert', 'server.crt')
        check(True, '-C', 'server.crt', '--http-cacert', 'other.crt')
        check_http(False)
        check_http(False, '-C', 'server.crt')
        check_http(True, '--http-cacert', 'server.crt')
        check_http(False, '--http-cacert', 'other.crt')
        check_http(True, '--http-cacert', 'server.crt', secure_main=True)
        check_http(False, '--http-cacert', 'other.crt', secure_main=True)

        ini.write_text('[ssl]\nhttp-cacert = server.crt\n')
        check_http(True, '--conf', 'test.ini')
        check_http(False, '--conf', 'test.ini', '--http-cacert', 'other.crt')
        check_http(False, '--http-cacert', 'other.crt', '--conf', 'test.ini')
        check_http(True, '--http-cacert', 'server.crt', '--http-cacert', 'other.crt')
        failed = subprocess.run([rtty, '-I', 'test-http-ca', '--http-cacert', 'missing.crt', '--http-cacert', 'server.crt'], cwd=root, timeout=5)
        assert failed.returncode > 0, 'every HTTP CA file must be readable'
        ini.write_text('[ssl]\nhttp-cacert = missing.crt\n')
        check_http(True, '--http-cacert', 'server.crt', '--conf', 'test.ini')
        for options in [('--http-cacert', 'missing.crt'), ('--conf', 'test.ini')]:
            failed = subprocess.run([rtty, '-I', 'test-http-ca', *options],
                                    cwd=root, timeout=5)
            assert failed.returncode > 0, 'unreadable HTTP CA must fail at startup'

    print('Main and HTTPS proxy CA selection tests passed')
