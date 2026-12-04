"""Offline contract/fault tests. No account, public shares, or network secrets."""
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from providers.baidu import BaiduProvider, Candidate, ProviderError, ShareRef, order_episodes, parse_shares
from providers.baidu.__main__ import main
from providers.baidu.download import Downloader, atomic_json, file_lock, fingerprint
from providers.baidu.models import episode_number
from providers.baidu.provider import attach_local_files
from providers.baidu.transport import HttpTransport, SafeRedirect, trusted_url


class MemoryCredentials:
    def get(self, account):
        return {"access_token": "PRIVATE_TOKEN", "expires_at": 0}


def row(fid="1", name="第1集.mp4", **extra):
    return {"fs_id": fid, "server_filename": name, "path": "/剧/" + name,
            "size": 8, "isdir": 0, "md5": "transformed-cloud-hash", "server_mtime": 11, **extra}


class ScriptedAPI:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def json(self, path, query, form=None, *, multipart=False):
        self.calls.append((path, query, form, multipart))
        return self.responses.pop(0)


def good(data):
    return {"errno": 0, "data": data}


def probe_stub(path):
    if path.read_bytes().startswith(b"INVALID"):
        raise ProviderError("INVALID_MEDIA", "invalid test media")
    return {"streams": [{"codec_type": "video"}], "duration": "1.0"}


class ParsingTests(unittest.TestCase):
    def test_copy_text_query_and_no_secret_repr(self):
        refs = parse_shares("剧集链接：https://pan.baidu.com/s/1Abcd_ef?pwd=a2c4\n提取码：a2c4")
        self.assertEqual(refs[0].short_url, "Abcd_ef")
        self.assertEqual(refs[0].extraction_code, "a2c4")
        self.assertNotIn("a2c4", repr(refs))
        self.assertNotIn("a2c4", json.dumps(refs[0].public()))

    def test_multilink_codes_are_associated(self):
        refs = parse_shares("pan.baidu.com/s/1aaaa 提取码:abcd\nyun.baidu.com/share/init?surl=bbbb 密码:1234")
        self.assertEqual([(x.short_url, x.extraction_code) for x in refs], [("aaaa", "abcd"), ("bbbb", "1234")])

    def test_duplicate_link_keeps_code(self):
        self.assertEqual(len(parse_shares("https://pan.baidu.com/s/1aaaa?pwd=abcd https://pan.baidu.com/s/1aaaa")), 1)

    def test_conflicting_code_requires_user_choice(self):
        with self.assertRaisesRegex(ProviderError, "不同提取码"):
            parse_shares("https://pan.baidu.com/s/1aaaa?pwd=abcd https://pan.baidu.com/s/1aaaa?pwd=efgh")

    def test_explicit_code_overrides(self):
        self.assertEqual(parse_shares("https://pan.baidu.com/s/1aaaa?pwd=abcd", "4567")[0].extraction_code, "4567")

    def test_unsupported_domains(self):
        for text in ["https://pan.baidu.com.evil.test/s/1aaaa", "https://evil.test/s/1aaaa", "https://pan.baidu.com/group/invite/x"]:
            with self.subTest(text=text), self.assertRaises(ProviderError):
                parse_shares(text)

    def test_episode_patterns(self):
        for name, value in [("第十二集.mp4", 12), ("第一〇一集.mp4", 101), ("第１０集.mp4", 10), ("EP002.mp4", 2), ("01-开场.mp4", 1), ("剧名_03.mp4", 3), ("预告.mp4", None)]:
            self.assertEqual(episode_number(name), value)

    def test_order_and_human_override(self):
        files = [Candidate.from_api(row("10", "第10集.mp4")), Candidate.from_api(row("1")), Candidate.from_api(row("2", "第2集.mp4"))]
        self.assertEqual([x.file_id for x in order_episodes(files)], ["1", "2", "10"])
        self.assertEqual([x.file_id for x in order_episodes(files, ["10", "1"])], ["10", "1"])

    def test_ambiguous_missing_first_and_duplicates_require_order(self):
        for names in [["第2集.mp4"], ["第1集.mp4", "EP1.mp4"], ["第1集.mp4", "预告.mp4"]]:
            with self.subTest(names=names), self.assertRaises(ProviderError) as caught:
                order_episodes([Candidate.from_api(row(str(i), n)) for i, n in enumerate(names)])
            self.assertEqual(caught.exception.code, "EPISODE_ORDER_REQUIRED")

    def test_bad_selection(self):
        files = [Candidate.from_api(row())]
        for ids in [[], ["2"], ["1", "1"]]:
            with self.subTest(ids=ids), self.assertRaises(ProviderError):
                order_episodes(files, ids)


class ProviderTests(unittest.TestCase):
    def provider(self, api, **kwargs):
        return BaiduProvider(MemoryCredentials(), app_id="123", transport=api, probe=probe_stub, **kwargs)

    def test_verify_list_and_download_signature(self):
        api = ScriptedAPI(good({"spwd": "ENCRYPTED_PRIVATE"}), good({"list": [row()]}),
                          good({"dlink": "https://d.pcs.baidu.com/private", "file_meta": row()}))
        p = self.provider(api)
        ref = p.resolve("https://pan.baidu.com/s/1aaaa?pwd=abcd")
        files = p.list(ref)
        with patch("providers.baidu.provider.time.time", return_value=12345):
            self.assertTrue(p._download_link(ref, files[0]).startswith("https://"))
        self.assertEqual(api.calls[0][0], "/apaas/1.0/share/verify")
        self.assertEqual(api.calls[0][1]["short_url"], "aaaa")
        self.assertEqual(api.calls[0][2], {"pwd": "abcd"})
        self.assertTrue(api.calls[0][3])
        call = api.calls[2]
        self.assertEqual(call[1]["sign"], hashlib.sha256(b"123-aaaa-1-12345").hexdigest())
        self.assertEqual(json.loads(call[2]["fsid_list"]), ["1"])
        self.assertFalse(call[3])
        self.assertEqual(call[1]["use_traffic"], 0)

    def test_recursive_and_paginated_list(self):
        api = ScriptedAPI(good({"spwd": "x"}), good({"list": [row("999", "目录", isdir=1, path="/剧")]}),
                          good({"list": [row(str(i), f"第{i}集.mp4") for i in range(1, 101)]}), good({"list": [row("101", "第101集.mp4")]}))
        p = self.provider(api)
        self.assertEqual(len(p.list(p.resolve("https://pan.baidu.com/s/1aaaa"))), 101)
        self.assertEqual(api.calls[-1][2]["page"], 2)

    def test_multilink_does_not_authorize_any(self):
        api = ScriptedAPI()
        with self.assertRaises(ProviderError) as caught:
            self.provider(api).resolve("https://pan.baidu.com/s/1aaaa https://pan.baidu.com/s/1bbbb")
        self.assertEqual(caught.exception.code, "SHARE_SELECTION_REQUIRED")
        self.assertFalse(api.calls)

    def test_wrong_code_expiry_permissions_and_size_limit(self):
        expected = {13003: "EXTRACTION_CODE_INVALID", 13002: "SHARE_UNAVAILABLE", -6: "AUTH_EXPIRED",
                    20016: "AUTH_EXPIRED", 13998: "LOCAL_IMPORT_REQUIRED", 13047: "LOCAL_IMPORT_REQUIRED", 31034: "PROVIDER_BUSY"}
        for code, name in expected.items():
            api = ScriptedAPI({"errno": code, "show_msg": "PRIVATE_TOKEN abcd https://secret"})
            with self.subTest(code=code), self.assertRaises(ProviderError) as caught:
                self.provider(api).resolve("https://pan.baidu.com/s/1aaaa?pwd=abcd")
            result = caught.exception.public("same-project")
            self.assertEqual(result["error"]["code"], name)
            self.assertEqual(result["fallback"]["project_id"], "same-project")
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
            self.assertNotIn("abcd", json.dumps(result))

    def test_expired_local_credential_never_calls_api(self):
        class Expired:
            def get(self, account):
                return {"access_token": "PRIVATE_TOKEN", "expires_at": 1}
        api = ScriptedAPI()
        with self.assertRaises(ProviderError) as caught:
            BaiduProvider(Expired(), app_id="1", transport=api).resolve("https://pan.baidu.com/s/1aaaa")
        self.assertEqual(caught.exception.code, "AUTH_EXPIRED")
        self.assertFalse(api.calls)

    def test_metadata_change_prevents_download(self):
        api = ScriptedAPI(good({"spwd": "x"}), good({"file_meta": row(size=10), "dlink": "https://d.pcs.baidu.com/a"}))
        p = self.provider(api)
        ref = p.resolve("https://pan.baidu.com/s/1aaaa")
        with self.assertRaises(ProviderError) as caught:
            p._download_link(ref, Candidate.from_api(row()))
        self.assertEqual(caught.exception.code, "SOURCE_CHANGED")

    def test_authorized_drive_listing_and_metadata(self):
        api = ScriptedAPI({"errno": 0, "list": [row()]}, {"errno": 0, "list": [{**row(), "dlink": "https://d.pcs.baidu.com/a"}]})
        p = self.provider(api)
        files = p.list_drive("/已转存的短剧")
        self.assertEqual(len(files), 1)
        self.assertEqual(parse_qs(urlsplit(p._drive_link(files[0])).query)["access_token"], ["PRIVATE_TOKEN"])

    def test_untrusted_download_and_redirect(self):
        for url in ["http://d.pcs.baidu.com/a", "https://baidu.com.evil/a", "file:///x", "https://localhost/a", "https://u:p@pan.baidu.com/a"]:
            with self.subTest(url=url), self.assertRaises(ProviderError):
                trusted_url(url)
        with self.assertRaises(ProviderError):
            SafeRedirect().redirect_request(Request("https://pan.baidu.com/a"), None, 302, "", {}, "https://evil.test/a")

    def test_json_transport_multipart_and_malformed_body(self):
        class Response(io.BytesIO):
            status = 200
        class Opener:
            def open(self, req, timeout):
                self.request = req
                return Response(b'{"errno":0,"data":{}}')
        t = HttpTransport()
        t.opener = Opener()
        t.json("/apaas/1.0/share/verify", {"short_url": "aaaa"}, {"pwd": "abcd"}, multipart=True)
        self.assertIn(b'name="pwd"\r\n\r\nabcd', t.opener.request.data)
        t.opener.open = lambda *args, **kwargs: Response(b"PRIVATE_TOKEN invalid response")
        with self.assertRaises(ProviderError) as caught:
            t.json("/api", {})
        self.assertEqual(caught.exception.code, "INVALID_PROVIDER_RESPONSE")
        self.assertNotIn("PRIVATE_TOKEN", str(caught.exception))


class LocalTransport:
    def open(self, url, *, headers=None):
        return urlopen(Request(url, headers=headers or {}), timeout=5)


@contextlib.contextmanager
def media_server(payload, mode="range"):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(dict(self.headers))
            start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
            ranged = start > 0 and mode != "ignore"
            body = payload[start:] if ranged else payload
            self.send_response(206 if ranged else 200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "video/mp4")
            if mode != "no-validator":
                self.send_header("ETag", '"new"' if mode == "changed" and ranged else '"v1"')
            self.send_header("Accept-Ranges", "bytes")
            if ranged:
                actual = start + 1 if mode == "bad-range" else start
                self.send_header("Content-Range", f"bytes {actual}-{len(payload)-1}/{len(payload)}")
            self.end_headers()
            if mode == "interrupt" and len(calls) == 1:
                self.wfile.write(body[:1048576 + 100])
                self.wfile.flush()
                self.close_connection = True
            else:
                self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/video", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.payload = b"video-bytes" * 300000
        self.item = Candidate("1", "第1集.mp4", "/第1集.mp4", len(self.payload), "cloud", 11, 1)

    def tearDown(self):
        self.tmp.cleanup()

    def interrupt(self, url):
        def stop(event):
            raise ProviderError("CANCELLED", "test interruption")
        with self.assertRaisesRegex(ProviderError, "test interruption"):
            Downloader(LocalTransport(), probe_stub, attempts=1).fetch(self.item, self.root, "source", lambda: url, stop)
        self.assertEqual(len(list(self.root.glob("*.part"))), 1)
        self.assertFalse(list(self.root.glob("*.mp4")))

    def test_resume_rehash_and_idempotence(self):
        with media_server(self.payload) as (url, calls):
            self.interrupt(url)
            result = Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertEqual(calls[-1]["Range"], "bytes=1048576-")
            self.assertEqual(calls[-1]["If-Range"], '"v1"')
            self.assertEqual(Path(result["path"]).read_bytes(), self.payload)
            self.assertEqual(result["sha256"], "sha256:" + hashlib.sha256(self.payload).hexdigest())
            count = len(calls)
            Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertEqual(len(calls), count)
            self.assertNotIn("http", next(self.root.glob("*.verified.json")).read_text())

    def test_range_ignored_restarts_without_appending(self):
        with media_server(self.payload, "ignore") as (url, calls):
            self.interrupt(url)
            result = Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertIn("Range", calls[-1])
            self.assertEqual(Path(result["path"]).read_bytes(), self.payload)

    def test_no_validator_restarts(self):
        with media_server(self.payload, "no-validator") as (url, calls):
            self.interrupt(url)
            Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertNotIn("Range", calls[-1])

    def test_socket_interruption_retries_from_partial_bytes(self):
        with media_server(self.payload, "interrupt") as (url, calls), patch("providers.baidu.download.time.sleep"):
            result = Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertGreaterEqual(len(calls), 2)
            self.assertIn("Range", calls[-1])
            self.assertEqual(Path(result["path"]).read_bytes(), self.payload)

    def test_size_mismatch_prevents_publication(self):
        with media_server(self.payload) as (url, calls):
            smaller = Candidate("1", "第1集.mp4", "/1.mp4", len(self.payload) - 1)
            with self.assertRaises(ProviderError) as caught:
                Downloader(LocalTransport(), probe_stub).fetch(smaller, self.root, "source", lambda: url)
            self.assertEqual(caught.exception.code, "SIZE_MISMATCH")
            self.assertFalse(list(self.root.glob("*.mp4")))

    def test_wrong_range_rejected(self):
        with media_server(self.payload, "bad-range") as (url, calls):
            self.interrupt(url)
            with self.assertRaises(ProviderError) as caught:
                Downloader(LocalTransport(), probe_stub, attempts=1).fetch(self.item, self.root, "source", lambda: url)
            self.assertEqual(caught.exception.code, "INVALID_RANGE_RESPONSE")
            self.assertFalse(list(self.root.glob("*.mp4")))

    def test_changed_etag_restarts(self):
        with media_server(self.payload, "changed") as (url, calls), patch("providers.baidu.download.time.sleep"):
            self.interrupt(url)
            result = Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
            self.assertNotIn("Range", calls[-1])
            self.assertEqual(Path(result["path"]).read_bytes(), self.payload)

    def test_size_checksum_media_and_disk_full_not_published(self):
        with media_server(self.payload) as (url, calls):
            with patch("providers.baidu.download.shutil.disk_usage") as usage:
                usage.return_value.free = 0
                with self.assertRaises(ProviderError) as caught:
                    Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url)
                self.assertEqual(caught.exception.code, "DISK_FULL")
            with self.assertRaises(ProviderError) as caught:
                Downloader(LocalTransport(), probe_stub).fetch(self.item, self.root, "source", lambda: url, expected_sha256="sha256:wrong")
            self.assertEqual(caught.exception.code, "CHECKSUM_MISMATCH")
            self.assertFalse(list(self.root.glob("*.mp4")))
        with media_server(b"INVALID!") as (url, calls):
            item = Candidate("2", "2.mp4", "/2.mp4", 8)
            with self.assertRaises(ProviderError) as caught:
                Downloader(LocalTransport(), probe_stub).fetch(item, self.root, "other", lambda: url)
            self.assertEqual(caught.exception.code, "INVALID_MEDIA")
            self.assertFalse(list(self.root.glob("*.mp4")))

    def test_kernel_lock_blocks_concurrent_import(self):
        with file_lock(self.root / "lock"), self.assertRaises(ProviderError) as caught:
            with file_lock(self.root / "lock"):
                pass
        self.assertEqual(caught.exception.code, "DOWNLOAD_BUSY")

    def test_manifest_each_asset_and_same_project_local_fallback(self):
        p = BaiduProvider(MemoryCredentials(), transport=LocalTransport(), probe=probe_stub)
        with media_server(self.payload) as (url, calls):
            p._download_link = lambda ref, item: url
            events = []
            manifest = p.fetch(ShareRef("aaaa"), [self.item], "p17", self.root, progress=events.append)
        self.assertEqual(manifest["state"], "ready")
        self.assertEqual(events[-1]["state"], "asset_ready")
        original = self.root / manifest["files"][0]["path"]
        fallback = attach_local_files("p17", self.root, [original], probe=probe_stub)
        self.assertEqual(fallback["project_id"], "p17")
        self.assertTrue(original.exists())
        self.assertEqual(fallback["files"][0]["sha256"], fingerprint(original))

    def test_second_episode_failure_preserves_first_asset_manifest(self):
        second = Candidate("2", "第2集.mp4", "/2.mp4", self.item.size, episode=2)
        p = BaiduProvider(MemoryCredentials(), transport=LocalTransport(), probe=probe_stub)
        with media_server(self.payload) as (url, calls):
            def link(ref, item):
                if item.file_id == "2":
                    raise ProviderError("AUTH_EXPIRED", "synthetic expiry")
                return url
            p._download_link = link
            with self.assertRaises(ProviderError):
                p.fetch(ShareRef("aaaa"), [self.item, second], "p17", self.root)
        saved = json.loads((self.root / "source-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "fetching")
        self.assertEqual(saved["files"][0]["file_id"], "1")
        self.assertTrue((self.root / saved["files"][0]["path"]).exists())

    def test_project_mismatch_leaves_original_manifest_untouched(self):
        old = {"schema_version": 1, "project_id": "original", "state": "ready", "files": []}
        atomic_json(self.root / "source-manifest.json", old)
        with self.assertRaises(ProviderError) as caught:
            attach_local_files("different", self.root, [self.root / "missing.mp4"], probe=probe_stub)
        self.assertEqual(caught.exception.code, "PROJECT_MISMATCH")
        self.assertEqual(json.loads((self.root / "source-manifest.json").read_text(encoding="utf-8")), old)

    def test_cli_full_disk_can_still_return_actionable_json(self):
        request = self.root / "request.json"
        request.write_text('{"project_id":"p17","files":[]}', encoding="utf-8")
        output = io.StringIO()
        with patch("providers.baidu.__main__.atomic_json", side_effect=OSError("disk full")), contextlib.redirect_stdout(output):
            code = main(["local", "--input", str(request), "--project-dir", str(self.root)])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(output.getvalue())["status_persisted"])

    def test_cli_parse_and_error_are_json_without_credentials(self):
        request = self.root / "request.json"
        request.write_text(json.dumps({"project_id": "p17", "text": "https://pan.baidu.com/s/1aaaa?pwd=abcd"}), encoding="utf-8")
        output = []
        with patch("providers.baidu.__main__.emit", side_effect=lambda value, *args: output.append(value)):
            self.assertEqual(main(["parse", "--input", str(request)]), 0)
        self.assertEqual(output[0]["project_id"], "p17")
        self.assertNotIn("abcd", json.dumps(output))

    def test_auth_refuses_noninteractive_secret_entry(self):
        output = io.StringIO()
        with patch("sys.stdin.isatty", return_value=False), patch("getpass.getpass") as prompt, contextlib.redirect_stdout(output):
            self.assertEqual(main(["auth"]), 2)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "AUTH_INTERACTIVE_REQUIRED")
        prompt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
