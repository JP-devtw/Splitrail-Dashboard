import datetime
import importlib.util
from pathlib import Path
import unittest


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


if __name__ == "__main__":
    unittest.main()
