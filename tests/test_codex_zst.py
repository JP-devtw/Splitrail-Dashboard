import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "splitrail-dashboard.py"
ZSTD = shutil.which("zstd")
PRIVATE_TEXT = "私密對話測試文字"


class TestCodexZst(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temp) / "codex"
        self.cache = Path(temp) / "cache.json"
        self.today = datetime.date.today()
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}))
        self.restart()

    def restart(self):
        spec = importlib.util.spec_from_file_location("dashboard_zst_test", SCRIPT)
        self.dash = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.dash)
        self.dash._codex_cache_path = lambda: self.cache

    def path(self, name="parent", folder="sessions", age=7):
        day = self.today - datetime.timedelta(days=age)
        path = self.home / folder / f"rollout-{day}T12-00-00-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def session(self, model="gpt-6.2-sol", totals=(100,), child=False):
        timestamp = datetime.datetime.now().astimezone().isoformat()
        records = [
            {"type": "session_meta", "payload": {"forked_from_id": "parent"} if child else {}},
            {"type": "response_item", "payload": {"text": PRIVATE_TEXT}},
            {"type": "turn_context", "payload": {"model": model}},
        ]
        for total in totals:
            usage = {"input_tokens": total, "cached_input_tokens": total // 2, "output_tokens": total // 4}
            records.append({
                "timestamp": timestamp, "type": "event_msg",
                "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
            })
        return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records).encode("utf-8")

    def compress(self, path, data):
        if ZSTD is None:
            self.skipTest("PATH 沒有 zstd 執行檔")
        compressed = subprocess.run([ZSTD, "-q", "-c"], input=data, capture_output=True, check=True, timeout=10)
        target = path.with_suffix(".jsonl.zst")
        target.write_bytes(compressed.stdout)
        return target

    def assert_no_decompression(self):
        return mock.patch.object(self.dash, "_decompress_codex_session", side_effect=AssertionError("不應再次解壓"))

    def test_compressed_matches_plain_and_survives_restart(self):
        path = self.path()
        data = self.session()
        path.write_bytes(data)
        expected = self.dash.scan_codex_daily()
        self.assertEqual(expected[1], 1)
        compressed = self.compress(path, data)
        path.rename(self.home / "original")
        self.assertEqual(self.dash.scan_codex_daily(), expected)
        saved = self.cache.read_text(encoding="utf-8")
        self.assertNotIn(PRIVATE_TEXT, saved)
        self.assertEqual(list(json.loads(saved)["files"]), [str(compressed)])
        self.restart()
        with self.assert_no_decompression():
            self.assertEqual(self.dash.scan_codex_daily(), expected)
        compressed.rename(self.home / "old-compressed")
        self.assertEqual(self.dash.codex_events(), ([], 0))
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["files"], {})

    def test_plain_wins_within_sessions_and_sessions_win_over_archive(self):
        path = self.path()
        path.write_bytes(self.session())
        self.compress(path, self.session("gpt-6-sol", (200,)))
        self.path(folder="archived_sessions").write_bytes(self.session("gpt-6-astra", (300,)))
        with self.assert_no_decompression():
            events, count = self.dash.codex_events()
        self.assertEqual(count, 1)
        self.assertEqual([e[1] for e in events], ["gpt-6.2-sol"])
        path.rename(self.home / "original")
        events, count = self.dash.codex_events()
        self.assertEqual(count, 1)
        self.assertEqual([e[1] for e in events], ["gpt-6-sol"])

    def test_parent_replay_deduplication_survives_disk_roundtrip(self):
        self.compress(self.path(), self.session())
        self.path("child").write_bytes(self.session("gpt-6-sol", (100, 200), child=True))
        expected = self.dash.codex_events()
        events, count = expected
        self.assertEqual(count, 2)
        self.assertEqual([(e[1], e[2]) for e in events], [("gpt-6.2-sol", 100), ("gpt-6-sol", 100)])
        self.restart()
        with self.assert_no_decompression():
            self.assertEqual(self.dash.codex_events(), expected)

    def generate(self, html=False):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            mock.patch.object(self.dash, "run_splitrail", side_effect=lambda: {"analyzer_stats": []}),
            mock.patch.object(self.dash, "scan_antigravity_daily", return_value=({}, 0)),
            mock.patch.object(self.dash, "QUOTA_FETCHERS", {"Codex CLI": dict}),
        ):
            page = self.dash.generate(html, str(self.home / "test.html"), False)
        return page if html else output.getvalue()

    def test_failure_is_retried_and_warning_clears(self):
        path = self.path()
        self.compress(path, self.session())
        self.path("other").write_bytes(self.session(totals=(200,)))
        warning = "有 1 個舊紀錄讀不到，近 30 天可能少算"
        with mock.patch.object(self.dash, "_decompress_codex_session", side_effect=FileNotFoundError):
            self.assertIn(warning, self.generate())
            self.assertIn(warning, self.generate(html=True))
            self.assertEqual(self.dash.codex_events()[1], 1)
            self.assertEqual(self.dash.load_codex_cache(), {})
        self.assertNotIn(warning, self.generate())
        self.assertNotIn(warning, self.generate(html=True))
        self.assertEqual(self.dash.codex_events()[1], 2)
        self.assertEqual(len(self.dash.load_codex_cache()), 1)

    def test_old_failure_is_silent_and_unknown_date_counts(self):
        self.path(age=30).with_suffix(".jsonl.zst").write_bytes(b"invalid zstd")
        self.assertNotIn("可能少算", self.generate())
        (self.home / "sessions" / "unknown.jsonl.zst").write_bytes(b"invalid zstd")
        warning = "有 1 個舊紀錄讀不到，近 30 天可能少算"
        self.assertIn(warning, self.generate())
        self.assertIn(warning, self.generate(html=True))

    def test_plain_file_compressed_after_listing(self):
        path = self.path()
        data = self.session()
        path.write_bytes(data)
        expected = self.dash.codex_events()
        parse = self.dash.parse_codex_session_cached

        def compress_before_read(name):
            self.compress(path, data)
            path.rename(self.home / "original")
            return parse(name)

        with mock.patch.object(self.dash, "parse_codex_session_cached", side_effect=compress_before_read):
            self.assertEqual(self.dash.codex_events(), expected)

    def test_warning_fits_expanded_dashboard_at_1280_by_560(self):
        from playwright.sync_api import sync_playwright
        from test_p0 import make_sample_data

        now = datetime.datetime.now().astimezone()
        data = make_sample_data(now)
        warning = "有 1000 個舊紀錄讀不到，近 30 天可能少算"
        data["providers"][1]["warning"] = warning
        html = self.dash.build_html(data["providers"], data["generated_at"])
        path = self.home / "test.html"
        path.parent.mkdir()
        path.write_text(html, encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 560}, reduced_motion="reduce")
            page.route("http*://**/*", lambda route: route.abort())
            page.goto(path.as_uri())
            notice = page.locator('#usageTable [data-tool="Codex CLI"] .prov-warning')
            self.assertFalse(notice.is_visible())
            page.locator("#more").click()
            self.assertTrue(notice.is_visible())
            self.assertEqual(notice.inner_text(), warning)
            box = notice.bounding_box()
            self.assertGreaterEqual(box["y"], 0)
            self.assertLessEqual(box["y"] + box["height"], 560)
            width, height = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
            self.assertLessEqual(width, 1280)
            self.assertLessEqual(height, 560)
            browser.close()
