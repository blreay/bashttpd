"""Run with python3 tests/test_download.py; no bashttpd instance required."""
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'test.sh'


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        code, data = {
            '/web.bin': (200, b'web'),
            '/os_root/web.bin': (200, b'wrong file'),
            '/os_root/tmp/file.bin': (200, b'\x00\xff'),
            '/denied': (403, b'denied'),
            '/error': (500, b'error'),
            '/web/': (200, b'web listing\n'),
            '/os_root/tmp/': (200, b'fallback listing\n'),
            # 真实 bashttpd 的 data-href 是 percent-encoded 完整文件名 (awk: enc = seg[nh]),
            # test.sh 的 render_list 以 data-href 为名字来源, mock 须与之一致。
            '/os_root/html/': (200, b'<tr data-href="file.txt"><td></td><td>rw</td><td>u</td>'
                                    b'<td>g</td><td>1</td><td>today</td><td>file.txt</td></tr>'),
            '/denied/': (403, b'denied'),
            '/error/': (500, b'error'),
        }.get(self.path, (404, b'not found'))
        self.reply(code, data, 'text/html' if self.path.endswith('/html/') else 'text/plain')

    def do_POST(self):
        self.server.paths.append(self.path)
        self.server.uploads.append((self.headers.get('X-Bas-Action'), self.headers.get('X-Bas-Name'),
                                    self.rfile.read(int(self.headers['Content-Length']))))
        code = {'/web/': 200, '/os_root/tmp/': 200, '/denied/': 403, '/error/': 500}.get(self.path, 404)
        self.reply(code, b'uploaded' if code == 200 else b'failed', 'text/plain')

    def reply(self, code, data, content_type):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class PathRetryTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:%d' % self.server.server_port

    def cli(self, mode, *args):
        self.server.paths = []
        self.server.uploads = []
        return subprocess.run(['bash', str(SCRIPT), '-m', mode, '-U', self.url, *args],
                              env=dict(os.environ, no_proxy='127.0.0.1'),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)

    def test_only_retry_absolute_paths_on_404(self):
        cases = [
            ('/web.bin', ['/web.bin'], b'web'),
            ('/tmp/file.bin', ['/tmp/file.bin', '/os_root/tmp/file.bin'], b'\x00\xff'),
            ('/missing', ['/missing', '/os_root/missing'], None),
            ('/denied', ['/denied'], None),
            ('/error', ['/error'], None),
            ('/os_root/missing', ['/os_root/missing'], None),
            ('tmp/file.bin', ['/tmp/file.bin'], None),
        ]
        for mode in ('python', 'curl'):
            for remote, paths, expected in cases:
                with self.subTest(mode=mode, remote=remote), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / 'download.bin'
                    run = self.cli(mode, 'download', remote, str(out))
                    self.assertEqual(self.server.paths, paths)
                    self.assertEqual(run.returncode == 0, expected is not None, run.stderr)
                    self.assertEqual(out.read_bytes() if out.exists() else None, expected)

    def test_directory_commands(self):
        cases = [
            ('/web/', ['/web/'], b'web listing'),
            ('/tmp/', ['/tmp/', '/os_root/tmp/'], b'fallback listing'),
            ('/missing/', ['/missing/', '/os_root/missing/'], None),
            ('/denied/', ['/denied/'], None),
            ('/error/', ['/error/'], None),
            ('/os_root/missing/', ['/os_root/missing/'], None),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'sample.bin'
            payload = bytes(range(256)) * 300
            source.write_bytes(payload)
            for mode in ('python', 'curl'):
                for action in ('list', 'upload', 'upload_stream'):
                    for remote, paths, listing in cases:
                        with self.subTest(mode=mode, action=action, remote=remote):
                            args = [] if action == 'list' else [str(source)]
                            run = self.cli(mode, action, *args, remote)
                            self.assertEqual(self.server.paths, paths)
                            self.assertEqual(run.returncode == 0, listing is not None, run.stderr)
                            if action != 'list':
                                self.assertEqual(self.server.uploads, [('upload', 'sample.bin', payload)] * len(paths))
                            if listing:
                                self.assertIn(listing if action == 'list' else b'uploaded', run.stdout)
                with self.subTest(mode=mode, action='list HTML'):
                    run = self.cli(mode, 'list', '/html/')
                    self.assertEqual(self.server.paths, ['/html/', '/os_root/html/'])
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertIn(b'file.txt', run.stdout)


class ServerTest(unittest.TestCase):
    def test_upload_missing_directory_returns_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            request = (b'POST /missing/ HTTP/1.0\r\nX-Bas-Action: upload\r\n'
                       b'X-Bas-Name: sample.bin\r\nContent-Length: 1\r\n\r\nx')
            run = subprocess.run(['bash', str(SCRIPT.parent / 'bashttpd')], cwd=SCRIPT.parent,
                                 env=dict(os.environ, HOME=tmp), input=request,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            self.assertIn(b' 404 ', run.stdout.split(b'\r\n')[0])


if __name__ == '__main__':
    unittest.main()
