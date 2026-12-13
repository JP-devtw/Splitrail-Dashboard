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

    def test_gpt_6_luna_and_gpt_6_3_astra_pricing(self):
        # Each request has 100K cached input tokens and 100K output tokens.
        # Expected USD for GPT-6 Luna and GPT-6.3 Astra, respectively.
        cases = (
            ("standard", 200_000, False, 0.061, 4.84),
            ("at threshold", 272_000, False, 0.0682, 5.416),
            ("above threshold", 272_001, False, 0.1114002, 8.832016),
            ("fast", 200_000, True, 0.122, 9.68),
        )
        for scenario, inp, is_fast, luna_cost, astra_cost in cases:
            for model, expected in (("gpt-6-luna", luna_cost), ("gpt-6.3-astra", astra_cost)):
                with self.subTest(model=model, scenario=scenario):
                    cost = dash.codex_event_cost(model, inp, 100_000, 100_000, is_fast)
                    self.assertAlmostEqual(cost, expected, places=10)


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


class TestDashboardRegressions(unittest.TestCase):
    def render(self, page, now, protocol="http:"):
        import json
        import subprocess

        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        harness = """
const vm = require("node:vm");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const elements = new Map();
const element = () => ({
  children: [], dataset: {}, style: {}, textContent: "", innerHTML: "",
  classList: { toggle() {}, contains() { return false; } },
  setAttribute() {}, addEventListener() {}, closest() { return null; },
  appendChild(child) { this.children.push(child); }, querySelector() { return element(); },
});
const get = id => {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
};
let refresh;
const sandbox = vm.createContext({
  Date: class extends Date { static now() { return Date.parse(input.now); } },
  document: { getElementById: get, querySelector: get, querySelectorAll: () => [], createElement: element,
              createElementNS: element, addEventListener() {}, timeline: { currentTime: 0 } },
  localStorage: { getItem: () => null },
  sessionStorage: { getItem: key => key === "splitrail_intro" ? "1" : null },
  matchMedia: () => ({ matches: true }), setInterval(fn) { refresh = fn; },
  location: { protocol: input.protocol }, fetch: () => new Promise(() => {}),
});
vm.runInContext(input.script, sandbox);
refresh();
console.log(JSON.stringify({
  quota: get("quota").innerHTML, warning: get("snapshotNotice").textContent,
  tabs: get("tabs").children.map(el => el.textContent),
  overview: get("usageBody").innerHTML,
  detail: vm.runInContext('DATA.providers.length ? detailHtml(DATA.providers[0]) : ""', sandbox),
}));
"""
        run = subprocess.run(
            ["node", "-e", harness], input=json.dumps(dict(script=script, now=now, protocol=protocol)),
            encoding="utf-8", capture_output=True, env={**os.environ, "TZ": "UTC"},
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    # A full quota must stay visible until the exact reset, so dispatch cannot resume early.
    def test_quota_still_full_29_seconds_before_reset(self):
        day = datetime.date(2026, 1, 2)
        windows = [{"label": label, "pct": 100, "secs": seconds, "resets_at": "2026-01-02T00:10:29Z"}
                   for label, seconds in (("5 小時", 18000), ("每週", 604800))]
        providers = dash.build_providers({"analyzer_stats": [{"analyzer_name": "Codex CLI"}]}, day,
                                         {"Codex CLI": {"windows": windows}})
        page = dash.build_html(providers, "2026-01-02 00:10")
        quota = self.render(page, "2026-01-02T00:10:00Z")["quota"]
        self.assertRegex(quota, r'use-val[^>]*>100%')
        self.assertEqual(quota.count("不到 1 分鐘後重置"), 2)
        self.assertIn('class="ring-bar"', quota)
        self.assertIn("width:100%", quota)
        quota = self.render(page, "2026-01-02T00:10:29Z")["quota"]
        self.assertEqual(quota.count("已重置"), 2)

    # Yesterday's spend needs its own date while a newer snapshot is pending.
    def test_snapshot_dates_and_warning(self):
        page = dash.build_html([], "2026-01-02 21:00", "saved")
        server = self.render(page, "2026-01-03T00:01:00Z")
        self.assertEqual(server["tabs"][:2], ["01-02", "01-01"])
        self.assertEqual(server["warning"], "這是 01-02 21:00 的資料，正在等新資料")
        file = self.render(page, "2026-01-03T00:01:00Z", "file:")
        self.assertEqual(file["warning"], "這是 01-02 21:00 的資料")
        fresh = self.render(page, "2026-01-02T21:10:00Z")
        self.assertEqual(fresh["tabs"][:2], ["今天", "昨天"])
        self.assertEqual(fresh["warning"], "")

    # Incompatible or malformed snapshots must fall through to the initial refresh.
    def test_saved_page_rejects_changed_script_and_invalid_providers(self):
        import io

        page = dash.build_html([], "2026-01-02 21:00")
        with mock.patch.object(dash, "open", return_value=io.StringIO(page), create=True), \
                mock.patch.object(dash, "_file_sig", return_value=[(0, 0)]):
            self.assertTrue(dash.load_saved_page("snapshot.html") is None)
        page = dash.build_html(None, "2026-01-02 21:00")
        with mock.patch.object(dash, "open", return_value=io.StringIO(page), create=True):
            self.assertTrue(dash.load_saved_page("snapshot.html") is None)

    # A sub-cent charge still contributes to the per-million rate and model breakdown.
    def test_sub_cent_cost_stays_priced(self):
        models = {
            "gpt-6.2-sol": {"cost": 0.004, "inputTokens": 2000, "outputTokens": 0, "cachedTokens": 0},
            "unknown-model": {"cost": 0, "inputTokens": 1000, "outputTokens": 0, "cachedTokens": 0},
        }
        today, data = TestBuildProvidersUnpriced()._make_data(models)
        providers = dash.build_providers(data, today, {"Codex CLI": None})
        spend = providers[0]["spend"]["today"]
        self.assertAlmostEqual(spend["cost"], 0.004)
        self.assertAlmostEqual(spend["models"][0]["raw_cost"], 0.004)
        page = dash.build_html(providers, today.isoformat() + " 21:00")
        result = self.render(page, today.isoformat() + "T21:00:00Z")
        self.assertIn('data-num="total:today/cpm">$2.00</span>', result["overview"])
        self.assertRegex(result["overview"], r'<tr data-tool="Codex CLI">[\s\S]+?<div>3\.0K[\s\S]+?估計費用</span>\$0\.00＋</td>')
        self.assertIn('gpt-6.2-sol</th><td>$0.00</td>', result["detail"])

    # Claude effort variants share their family's prices, including cached input.
    def test_antigravity_claude_prices(self):
        day = datetime.date(2026, 1, 2)
        for family, prices in (("opus", (4, 20, 0.2)), ("sonnet", (2, 10, 0.1))):
            model = f"claude-{family}-5-5"
            for effort in ("low", "medium", "high"):
                with self.subTest(family=family, effort=effort):
                    self.assertEqual(dash.gemini_canonical(f"{model}-{effort}", ""), model)
                    self.assertEqual(dash.gemini_canonical("unknown", f"Claude {family.title()} 5.5 ({effort.title()})"), model)
            for i, expected in enumerate(prices):
                tokens = [0, 0, 0]
                tokens[i] = 1_000_000
                with self.subTest(family=family, token_type=i):
                    self.assertEqual(dash.gemini_cost(model, day, *tokens), expected)
        self.assertNotIn("claude-opus-5-5", dash.CLAUDE_FALLBACK_PRICES)

    # No inferred price should be applied to GPT OSS usage in the Antigravity feed.
    def test_antigravity_gpt_oss_stays_unpriced(self):
        model = dash.gemini_canonical("gpt-oss-120b-medium", "")
        day = datetime.date(2026, 1, 2)
        self.assertIsNone(dash.gemini_cost(model, day, 1000, 500, 0))
        records = [(day, model, 1000, 500, 0)]
        with mock.patch.object(dash, "_ANTIGRAVITY_DB_CACHE", {}), \
                mock.patch.object(dash, "load_antigravity_cache", return_value={}), \
                mock.patch.object(dash, "save_antigravity_cache"), \
                mock.patch.object(dash.glob, "glob", return_value=["sample.db"]), \
                mock.patch.object(dash, "parse_antigravity_db", return_value=records):
            daily, count = dash.scan_antigravity_daily()
        data = {}
        dash.replace_analyzer_daily(data, "Antigravity CLI", daily, count)
        spend = dash.build_providers(data, day, {"Antigravity CLI": None})[0]["spend"]["today"]
        self.assertTrue(spend["models"][0]["unpriced"])
        self.assertEqual(spend["unpriced_tokens"], 1500)

    # Independent processes need distinct staging paths to avoid corrupting a shared cache.
    def test_cache_temp_path_is_process_specific(self):
        path = "splitrail-cache.json"
        with mock.patch.object(dash, "_antigravity_cache_path", return_value=path), \
                mock.patch.object(dash.os, "getpid", side_effect=[101, 202]), \
                mock.patch.object(dash, "open", mock.mock_open(), create=True) as opened, \
                mock.patch.object(dash.os, "replace") as replace:
            dash.save_antigravity_cache({})
            dash.save_antigravity_cache({})
        candidates = [call.args[0] for call in opened.call_args_list]
        self.assertEqual(len(set(candidates)), 2)
        for candidate, pid in zip(candidates, (101, 202)):
            self.assertTrue(candidate.startswith(path))
            self.assertIn(str(pid), candidate)
        self.assertEqual(replace.call_args_list, [mock.call(candidate, path) for candidate in candidates])
