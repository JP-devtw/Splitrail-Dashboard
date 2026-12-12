import datetime
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


def load_dashboard_module():
    path = Path(__file__).resolve().parent.parent / "splitrail-dashboard.py"
    spec = importlib.util.spec_from_file_location("splitrail_dashboard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dash = load_dashboard_module()


class TestCodexPricing(unittest.TestCase):
    def test_gpt_6_2_sol_normal(self):
        # 200K input (<= 272K, no cache), 100K output -> 0.2*2.0 + 0.1*10.0 = 1.4
        cost = dash.codex_event_cost("gpt-6.2-sol", 200_000, 0, 100_000, False)
        self.assertAlmostEqual(cost, 1.4, places=6)

    def test_gpt_6_2_sol_with_cache(self):
        # 200K input (100K cached, 100K uncached), 50K output -> (0.1*2.0 + 0.1*0.1 + 0.05*10.0) = 0.71
        cost = dash.codex_event_cost("gpt-6.2-sol", 200_000, 100_000, 50_000, False)
        self.assertAlmostEqual(cost, 0.71, places=6)

    def test_gpt_6_2_sol_long_context(self):
        # > 272K input: (4.0, 0.2, 15.0)
        # 300K input (100K cached, 200K uncached), 100K output -> 0.2*4.0 + 0.1*0.2 + 0.1*15.0 = 2.32
        cost = dash.codex_event_cost("gpt-6.2-sol", 300_000, 100_000, 100_000, False)
        self.assertAlmostEqual(cost, 2.32, places=6)

    def test_gpt_6_2_sol_fast(self):
        # fast_mult = 2.0: 200K input, 100K output -> 1.4 * 2.0 = 2.8
        cost = dash.codex_event_cost("gpt-6.2-sol-fast", 200_000, 0, 100_000, True)
        self.assertAlmostEqual(cost, 2.8, places=6)


class TestGeminiPricing(unittest.TestCase):
    def test_neon_and_carbon_canonical(self):
        self.assertEqual(dash.gemini_canonical("unknown-id", "Gemini 4 Neon"), "gemini-4-neon")
        self.assertEqual(dash.gemini_canonical("gemini-4-neon-exp", ""), "gemini-4-neon")
        self.assertEqual(dash.gemini_canonical("unknown-id", "Gemini 4 Carbon"), "gemini-4-carbon")
        self.assertEqual(dash.gemini_canonical("gemini-4-carbon-001", ""), "gemini-4-carbon")

    def test_neon_and_carbon_cost(self):
        day = datetime.date(2026, 12, 12)
        # Neon: (3.0, 15.0, 0.15)
        neon_cost = dash.gemini_cost("gemini-4-neon", day, 1_000_000, 1_000_000, 1_000_000)
        self.assertAlmostEqual(neon_cost, 18.15, places=6)
        # Carbon: (4.0, 20.0, 0.2)
        carbon_cost = dash.gemini_cost("gemini-4-carbon", day, 1_000_000, 1_000_000, 1_000_000)
        self.assertAlmostEqual(carbon_cost, 24.2, places=6)


class TestBuildProvidersUnpriced(unittest.TestCase):
    def _make_data(self, model_stats):
        today = datetime.date(2026, 12, 12)
        total_cost_cents = sum(m["cost"] * 100 for m in model_stats.values())
        total_in = sum(m["inputTokens"] for m in model_stats.values())
        total_out = sum(m["outputTokens"] for m in model_stats.values())
        total_cached = sum(m["cachedTokens"] for m in model_stats.values())
        return today, {
            "analyzer_stats": [{
                "analyzer_name": "Codex CLI",
                "daily_stats": {
                    today.isoformat(): {
                        "stats": {
                            "costCents": total_cost_cents,
                            "inputTokens": total_in,
                            "outputTokens": total_out,
                            "cachedTokens": total_cached,
                        },
                        "model_stats": model_stats,
                    }
                },
            }]
        }

    def test_unpriced_model_only(self):
        today, data = self._make_data({
            "mystery-model": {"cost": 0.0, "inputTokens": 1000, "outputTokens": 500, "cachedTokens": 0},
        })
        providers = dash.build_providers(data, today, quotas={"Codex CLI": None})
        spend = providers[0]["spend"]["today"]
        self.assertEqual(spend["unpriced_tokens"], 1500)
        self.assertTrue(spend["models"][0]["unpriced"])

    def test_tiny_cost_model_not_marked_unpriced(self):
        today, data = self._make_data({
            "tiny-model": {"cost": 0.004, "inputTokens": 100, "outputTokens": 50, "cachedTokens": 0},
        })
        providers = dash.build_providers(data, today, quotas={"Codex CLI": None})
        spend = providers[0]["spend"]["today"]
        self.assertEqual(spend["unpriced_tokens"], 0)
        self.assertFalse(spend["models"][0]["unpriced"])
        self.assertEqual(spend["models"][0]["cost"], 0.0)

    def test_mixed_priced_and_unpriced(self):
        today, data = self._make_data({
            "gpt-6.2-sol": {"cost": 1.25, "inputTokens": 2000, "outputTokens": 1000, "cachedTokens": 0},
            "mystery-model": {"cost": 0.0, "inputTokens": 4000, "outputTokens": 1000, "cachedTokens": 500},
        })
        providers = dash.build_providers(data, today, quotas={"Codex CLI": None})
        spend = providers[0]["spend"]["today"]
        self.assertEqual(spend["unpriced_tokens"], 5500)
        by_name = {m["name"]: m for m in spend["models"]}
        self.assertFalse(by_name["gpt-6.2-sol"]["unpriced"])
        self.assertTrue(by_name["mystery-model"]["unpriced"])


class TestSavedPage(unittest.TestCase):
    """開啟時先給上次的資料：存檔壞掉時必須退回重新抓，不能讓伺服器開不起來。"""

    def test_roundtrip_and_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "page.html")
            self.assertIsNone(dash.load_saved_page(path))
            Path(path).write_text(dash.build_html([{"name": "測試</script>"}], "2026-12-12 10:00"), encoding="utf-8")
            self.assertEqual(dash.load_saved_page(path), dash.build_html([{"name": "測試</script>"}], "2026-12-12 10:00", "saved"))
            for broken in ("", "const DATA = {", "const DATA = [];", "const DATA = {};"):
                Path(path).write_text(broken, encoding="utf-8")
                self.assertIsNone(dash.load_saved_page(path), broken)


class TestAntigravityDiskCache(unittest.TestCase):
    """快取只能省時間，不能改變數字：沒變的檔不重讀、有變的檔一定重讀、快取壞掉照樣算對。"""

    def scan(self, parse):
        dash._ANTIGRAVITY_DB_CACHE.clear()  # 模擬重新啟動程式
        parse.reset_mock()
        daily, count = dash.scan_antigravity_daily()
        return daily["2026-12-12"]["stats"]["inputTokens"], count, parse.call_count

    def test_cache_survives_restart_and_detects_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            dbs = [os.path.join(tmp, "a.db"), os.path.join(tmp, "b.db")]
            for db in dbs:
                Path(db).write_text("100", encoding="utf-8")
            cache = os.path.join(tmp, "cache.json")
            parse = mock.Mock(side_effect=lambda db: [
                (datetime.date(2026, 12, 12), "gemini-4-hydrogen", int(Path(db).read_text(encoding="utf-8")), 10, 5)])
            with mock.patch.object(dash.glob, "glob", return_value=dbs), \
                    mock.patch.object(dash, "parse_antigravity_db", parse), \
                    mock.patch.object(dash, "_antigravity_cache_path", return_value=cache):
                self.addCleanup(dash._ANTIGRAVITY_DB_CACHE.clear)
                self.assertEqual(self.scan(parse), (200, 2, 2))
                self.assertEqual(self.scan(parse), (200, 2, 0))
                Path(dbs[0]).write_text("5000", encoding="utf-8")
                self.assertEqual(self.scan(parse), (5100, 2, 1))
                Path(cache).write_text("{壞掉", encoding="utf-8")
                self.assertEqual(self.scan(parse), (5100, 2, 2))
                with mock.patch.object(dash, "__file__", dbs[1]):  # 程式本身換了版本
                    self.assertEqual(self.scan(parse), (5100, 2, 2))


if __name__ == "__main__":
    unittest.main()
