"""Run with python3 tests/test_cli_paths.py (requires ncat and curl)."""

import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from urllib.parse import quote


REPO = Path(__file__).resolve().parents[1]
MODES = ("python", "curl")
PAYLOAD = bytes(range(256)) * 4


class CliPaths(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ("ncat", "curl"):
            if not shutil.which(tool):
                raise unittest.SkipTest("requires " + tool)
        tmp = tempfile.TemporaryDirectory(prefix="bashttpd-paths-")
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.doc = cls.root / "doc"
        cls.doc.mkdir()
        cls.favorites = cls.root / "favorites.json"
        shutil.copy2(REPO / "bashttpd", cls.root / "bashttpd")
        (cls.root / "bashttpd.conf").write_text(
            'if [[ $REQUEST_URI == /plain/* ]]; then\n'
            '  serve_dir() { serve_dir_with_ls "$@"; }\n'
            'fi\n'
            'on_uri_match "^/exact$" serve_dir_with_ls "$TEST_DOCROOT/exact contents"\n'
            'on_uri_match "^/(.*)" serve_dir_or_file_from "$TEST_DOCROOT"\n',
            encoding="utf-8",
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            ["ncat", "-4lk", "127.0.0.1", str(port), "-e", "./bashttpd"],
            cwd=cls.root,
            env=dict(os.environ, TEST_DOCROOT=str(cls.doc), TMPDIR=tmp.name,
                     FAVORITES_FILE=str(cls.favorites)),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.addClassCleanup(cls.stop_server, server)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), 0.1):
                    return
            except OSError:
                if server.poll() is not None:
                    break
                time.sleep(0.02)
        raise RuntimeError("local bashttpd listener did not start")

    @staticmethod
    def stop_server(server):
        try:
            os.killpg(server.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        server.wait(timeout=5)

    def cli(self, mode, *args, cwd=None, remote_dir="/", success=True):
        result = subprocess.run(
            [str(REPO / "test.sh"), "-m", mode, "-U", self.url, *args],
            cwd=cwd or self.root,
            env=dict(os.environ, REMOTE_DIR=remote_dir, NO_PROXY="127.0.0.1",
                     no_proxy="127.0.0.1"),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result

    def test_upload_and_stream_use_raw_or_encoded_directories(self):
        local = self.root / "本地 目录"
        local.mkdir()
        for name in ("报告 1.bin", "流式 上传.bin", "-- 报告.bin"):
            (local / name).write_bytes(PAYLOAD)
        for mode in MODES:
            directory = f"/{mode} 上传/子 目录"
            dest = self.doc / directory.lstrip("/")
            dest.mkdir(parents=True)
            for action, name, args in (
                ("upload", "报告 1.bin", (directory,)),
                ("upload_stream", "流式 上传.bin", ()),
                ("upload", "报告 1.bin", (quote(directory),)),
                ("upload", "-- 报告.bin", (directory,)),
            ):
                with self.subTest(mode=mode, action=action, name=name, directory=args):
                    (dest / name).unlink(missing_ok=True)
                    source = name if name.startswith("--") else str(local / name)
                    self.cli(mode, action, source, *args, cwd=local, remote_dir=directory)
                    self.assertTrue((dest / name).is_file(), f"upload missing in {dest}")
                    self.assertEqual((dest / name).read_bytes(), PAYLOAD)

    def test_download_recovers_original_name_and_bytes(self):
        directory = "/中文 下载/子 目录/"
        name = "报告 1.bin"
        remote = directory + name
        dest = self.doc / directory.lstrip("/")
        dest.mkdir(parents=True)
        (dest / name).write_bytes(PAYLOAD)
        other_name = " 保留%20#?.bin "
        (dest / other_name).write_bytes(PAYLOAD)
        for mode in MODES:
            cases = (
                (remote, (), name),
                (remote, (".",), name),
                (quote(remote) + "?view=1&tag=a%26b#页", ("本地 目录",), "本地 目录/" + name),
                (remote + "#页", (), name),
                (remote, ("自定 文件.bin",), "自定 文件.bin"),
                (quote(directory + other_name), (), other_name),
            )
            for uri, args, output in cases:
                with self.subTest(mode=mode, uri=uri, args=args):
                    with tempfile.TemporaryDirectory(dir=self.root) as cwd:
                        cwd = Path(cwd)
                        (cwd / "本地 目录").mkdir()
                        self.cli(mode, "download", uri, *args, cwd=cwd)
                        self.assertTrue((cwd / output).is_file(), f"download missing: {output!r}")
                        self.assertEqual((cwd / output).read_bytes(), PAYLOAD)

    def test_tree_listing_preserves_original_names(self):
        if not shutil.which("tree"):
            self.skipTest("requires tree")
        directory = "/中文 列表/子 目录"
        dest = self.doc / directory.lstrip("/")
        dest.mkdir(parents=True)
        names = (" 报告 1.bin ", "子 目录 & 样例 ")
        (dest / names[0]).write_bytes(PAYLOAD)
        (dest / names[1]).mkdir()
        for mode in MODES:
            for uri in (directory + "?sort=1#页", quote(directory), None):
                with self.subTest(mode=mode, uri=uri):
                    output = self.cli(mode, "list", *([uri] if uri else []), remote_dir=directory).stdout
                    self.assertIn("total 2", output)
                    for name in names:
                        self.assertTrue(any(line.endswith("  " + name) for line in output.splitlines()),
                                        f"missing exact tree name {name!r}")

    def test_curl_preserves_exact_directory_route(self):
        dest = self.doc / "exact contents"
        dest.mkdir()
        name = "报告 1.bin"
        (dest / name).write_bytes(PAYLOAD)
        self.assertIn(name, self.cli("curl", "list", "/exact").stdout)

    def test_plain_listing_preserves_edge_spaces(self):
        dest = self.doc / "plain" / "中文 目录"
        dest.mkdir(parents=True)
        name = " 报告 1.bin "
        (dest / name).write_bytes(PAYLOAD)
        for mode in MODES:
            for uri in ("/plain/中文 目录/", quote("/plain/中文 目录/")):
                with self.subTest(mode=mode, uri=uri):
                    output = self.cli(mode, "list", uri).stdout
                    self.assertTrue(any(line.endswith(" " + name) for line in output.splitlines()),
                                    f"missing exact ls name {name!r}")

    def test_management_handles_both_directories_and_multiple_names(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                parent = f"/{mode} 管理"
                root = self.doc / parent.lstrip("/")
                root.mkdir()
                source, copy, cut = ("源 目录", "复制 目录", "剪切 目录")
                for directory in (source, copy, cut):
                    self.cli(mode, "mkdir", directory, parent)
                    self.assertTrue((root / directory).is_dir())
                src_uri, copy_uri, cut_uri = (parent + "/" + name for name in (source, copy, cut))
                old, new = "待 改名.bin", " 改名 后.bin "
                src, copied, moved = (root / name for name in (source, copy, cut))
                (src / old).write_bytes(PAYLOAD)
                self.cli(mode, "rename", old, new, src_uri)
                self.assertFalse((src / old).exists())
                self.assertEqual((src / new).read_bytes(), PAYLOAD)
                self.cli(mode, "copy", new, src_uri, quote(copy_uri))
                self.assertEqual((copied / new).read_bytes(), PAYLOAD)
                self.assertTrue((src / new).is_file())
                self.cli(mode, "cut", new, quote(copy_uri), cut_uri)
                self.assertFalse((copied / new).exists())
                self.assertEqual((moved / new).read_bytes(), PAYLOAD)
                other = "再 删除.bin"
                (moved / other).touch()
                # An invalid relative destination must not turn into a second name to delete.
                result = self.cli(mode, "delete", new, other, remote_dir=cut_uri, success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((moved / new).is_file())
                self.assertTrue((moved / other).is_file())
                self.cli(mode, "delete", new, other, cut_uri)
                self.assertFalse((moved / new).exists())
                self.assertFalse((moved / other).exists())
                self.cli(mode, "delete", new, remote_dir=src_uri)
                self.assertFalse((src / new).exists())

    def test_view_and_favorite_accept_raw_paths(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                directory = f"/{mode} 文本 收藏"
                dest = self.doc / directory.lstrip("/")
                dest.mkdir()
                (dest / "文 本.txt").write_bytes(b"view payload\n")
                result = self.cli(mode, "view", directory + "/文 本.txt")
                self.assertIn("view payload", result.stdout)
                self.cli(mode, "favorite", "add", directory)
                self.assertIn(quote(directory), json.loads(self.favorites.read_text(encoding="utf-8")))
                result = self.cli(mode, "favorite", "list", remote_dir=directory)
                self.assertIn(quote(directory), result.stdout)

    def test_existing_http_error_statuses(self):
        def code(*args):
            return subprocess.check_output(
                ["curl", "--noproxy", "*", "--path-as-is", "-sS", "-o", os.devnull,
                 "-w", "%{http_code}", *args], timeout=5, text=True,
            )

        self.assertEqual(code(self.url + "/missing"), "404")
        self.assertEqual(code(self.url + "/dir/../missing"), "400")
        (self.doc / "exists").mkdir()
        self.assertEqual(code("-X", "POST", "-H", "X-Bas-Action: mkdir", "-H",
                              "X-Bas-Name: exists", self.url + "/"), "403")
        for mode in MODES:
            with self.subTest(mode=mode):
                result = self.cli(mode, "list", "/缺失 目录", success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("404", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
