import importlib.util
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
DASH_PATH = ROOT / "splitrail-dashboard.py"


def load_dashboard_module():
    spec = importlib.util.spec_from_file_location("splitrail_dashboard", DASH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_sample_data(now_dt):
    def iso(delta_sec):
        return (now_dt + timedelta(seconds=delta_sec)).isoformat()

    trend = [{"date": (now_dt - timedelta(days=i)).strftime("%Y-%m-%d"), "tokens": 1000 * (i + 1), "cost": 0.1} for i in range(5)]
    spend_entry = {"tokens": 5000, "cost": 0.5, "input": 3000, "output": 1500, "cached": 500, "models": [{"name": "model-a", "tokens": 5000, "cost": 0.5}]}
    spend_zero = {"tokens": 0, "cost": 0, "input": 0, "output": 0, "cached": 0, "models": []}
    return {
        "generated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "stamp": "test-stamp",
        "providers": [
            {
                "name": "Claude Code",
                "color": "#D97757",
                "trend": trend,
                "spend": {"today": spend_entry, "yesterday": spend_zero, "last30": spend_entry},
                "quota": {
                    "plan": "Max",
                    "windows": [
                        {"label": "5 小時", "secs": 18000, "pct": 20, "resets_at": iso(3600)},
                        {"label": "每週", "secs": 604800, "pct": 40, "resets_at": iso(86400 * 3)},
                    ],
                    "grants": {"count": 1, "items": [{"label": "5hr Reset", "left": 1, "ends_at": iso(3600 * 10), "usable_now": True}]},
                },
            },
            {
                "name": "Codex CLI",
                "color": "#10A37F",
                "trend": trend,
                "spend": {"today": spend_entry, "yesterday": spend_zero, "last30": spend_entry},
                "quota": {
                    "plan": "Plus",
                    "windows": [
                        {"label": "5 小時", "secs": 18000, "pct": 10, "resets_at": iso(3600 * 4)},
                        {"label": "每週", "secs": 604800, "pct": 30, "resets_at": iso(86400 * 2)},
                    ],
                    "grants": {"count": 1, "items": [{"label": "Full reset", "left": 1, "ends_at": iso(3600 * 2), "usable_now": True}]},
                },
            },
            {
                "name": "Antigravity CLI",
                "color": "#6E9EFF",
                "trend": trend,
                "spend": {"today": spend_entry, "yesterday": spend_zero, "last30": spend_entry},
                "quota": {
                    "plan": "Pro",
                    "windows": [
                        {"label": "Gemini 5 小時", "secs": 18000, "pct": 25, "resets_at": iso(1800)},
                        {"label": "Gemini 每週", "secs": 604800, "pct": 64, "resets_at": iso(3600 * 6 + 1920)},
                        {"label": "Claude/GPT 5 小時", "secs": 18000, "pct": 15, "resets_at": iso(3600 * 3)},
                        {"label": "Claude/GPT 每週", "secs": 604800, "pct": 50, "resets_at": iso(86400 * 4)},
                    ],
                },
            },
        ],
    }


def render_html_file(mod, data):
    html = mod.HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(data, ensure_ascii=False))
    fd, path = tempfile.mkstemp(suffix=".html")
    os.close(fd)
    Path(path).write_text(html, encoding="utf-8")
    return Path(path)


class TestP0CodexCredits(unittest.TestCase):
    def setUp(self):
        self.mod = load_dashboard_module()

    def test_parse_codex_reset_credits_normal(self):
        block = {
            "availableCount": 2,
            "credits": [
                {
                    "title": "Full reset (Weekly + 5 hr)",
                    "resetType": "codexRateLimits",
                    "status": "available",
                    "grantedAt": 1765500000,
                    "expiresAt": 1765600000,
                },
                {
                    "title": "Used one",
                    "status": "used",
                    "expiresAt": 1765600000,
                },
            ],
        }
        items = self.mod.parse_codex_reset_credits(block)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["label"], "Full reset (Weekly + 5 hr)")
        self.assertEqual(items[0]["left"], 1)
        self.assertTrue(items[0]["usable_now"])
        self.assertIsNotNone(items[0]["ends_at"])

    def test_parse_codex_reset_credits_missing_and_null_expires(self):
        self.assertEqual(self.mod.parse_codex_reset_credits(None), [])
        self.assertEqual(self.mod.parse_codex_reset_credits({}), [])
        block = {"credits": [{"status": "available", "expiresAt": None}]}
        items = self.mod.parse_codex_reset_credits(block)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["label"], "Full reset")
        self.assertIsNone(items[0]["ends_at"])

    def test_parse_codex_reset_credits_skips_invalid_expirations(self):
        invalid = [{"status": "available"}]
        invalid.extend({"status": "available", "expiresAt": value}
                       for value in ("invalid", "1765600000", True, [], 10**100, float("nan")))
        valid = {"status": "available", "expiresAt": None, "title": "No expiry"}
        items = self.mod.parse_codex_reset_credits({"credits": [*invalid, valid]})
        self.assertEqual([(item["label"], item["ends_at"]) for item in items], [("No expiry", None)])


class TestP0Playwright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_dashboard_module()
        cls.now_dt = datetime.now(timezone.utc).astimezone()
        cls.html_path = render_html_file(cls.mod, make_sample_data(cls.now_dt))
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        if cls.html_path.exists():
            cls.html_path.unlink()

    def new_page(self, width=1280, height=720):
        page = self.browser.new_page(viewport={"width": width, "height": height})
        page.goto(self.html_path.as_uri(), wait_until="domcontentloaded")
        return page

    def test_window_state_thresholds_and_order(self):
        page = self.new_page()
        try:
            res = page.evaluate("""() => {
                const now = Date.UTC(2026, 11, 13, 4, 0, 0);
                const iso = ms => new Date(now + ms).toISOString();
                const wExact = { secs: 604800, pct: 80, resets_at: iso(12 * 3600000) };
                const wOver1s = { secs: 604800, pct: 80, resets_at: iso(12 * 3600000 + 1000) };
                const w199 = { secs: 604800, pct: 80.1, resets_at: iso(6 * 3600000) };
                const w200 = { secs: 604800, pct: 80.0, resets_at: iso(6 * 3600000) };
                const sExact = { secs: 18000, pct: 50, resets_at: iso(30 * 60000) };
                const sOver1s = { secs: 18000, pct: 50, resets_at: iso(30 * 60000 + 1000) };
                return {
                    wExact: windowState(wExact, now).soon,
                    wOver1s: windowState(wOver1s, now).soon,
                    w199: windowState(w199, now).soon,
                    w200: windowState(w200, now).soon,
                    sExact: windowState(sExact, now).soon,
                    sOver1s: windowState(sOver1s, now).soon,
                };
            }""")
            self.assertTrue(res["wExact"])
            self.assertFalse(res["wOver1s"])
            self.assertFalse(res["w199"])
            self.assertTrue(res["w200"])
            self.assertTrue(res["sExact"])
            self.assertFalse(res["sOver1s"])
        finally:
            page.close()

    def test_pick_advice_priority_and_disqualification(self):
        page = self.new_page()
        try:
            res = page.evaluate("""() => {
                const now = Date.UTC(2026, 11, 13, 4, 0, 0);
                const iso = ms => new Date(now + ms).toISOString();
                const shortSoonPool = {
                    name: "PoolShort", color: "#fff",
                    windows: [
                        { label: "每週", w: { secs: 604800, pct: 20, resets_at: iso(86400000 * 3) } },
                        { label: "5 小時", w: { secs: 18000, pct: 30, resets_at: iso(5 * 60000) } },
                    ]
                };
                const weeklySoonPool = {
                    name: "PoolWeekly", color: "#fff",
                    windows: [
                        { label: "每週", w: { secs: 604800, pct: 64, resets_at: iso(6 * 3600000) } },
                        { label: "5 小時", w: { secs: 18000, pct: 10, resets_at: iso(4 * 3600000) } },
                    ]
                };
                const weeklySoonSwapped = {
                    name: "PoolWeekly", color: "#fff",
                    windows: [weeklySoonPool.windows[1], weeklySoonPool.windows[0]]
                };
                const a1 = pickAdvice([shortSoonPool, weeklySoonPool], now, false);
                const a2 = pickAdvice([shortSoonPool, weeklySoonSwapped], now, false);

                // 短窗 soon 但週窗 runout -> 不入選
                const runoutWeekly = {
                    name: "RunoutWeekly", color: "#fff",
                    windows: [
                        { label: "每週", w: { secs: 604800, pct: 95, resets_at: iso(86400000 * 4) } },
                        { label: "5 小時", w: { secs: 18000, pct: 20, resets_at: iso(10 * 60000) } },
                    ]
                };
                // 週窗 soon 但短窗 capped -> 不入選
                const cappedShort = {
                    name: "CappedShort", color: "#fff",
                    windows: [
                        { label: "每週", w: { secs: 604800, pct: 50, resets_at: iso(3 * 3600000) } },
                        { label: "5 小時", w: { secs: 18000, pct: 99.6, resets_at: iso(3600000) } },
                    ]
                };
                const aNone = pickAdvice([runoutWeekly, cappedShort], now, false);
                const aStale = pickAdvice([shortSoonPool, weeklySoonPool], now, true);

                return {
                    pick1: a1.pick && a1.pick.name,
                    pick2: a2.pick && a2.pick.name,
                    why1: a1.why,
                    why2: a2.why,
                    noneStatus: aNone.status,
                    staleStatus: aStale.status,
                    runoutState: poolState(runoutWeekly, now, false),
                    cappedState: poolState(cappedShort, now, false),
                };
            }""")
            self.assertEqual(res["pick1"], "PoolWeekly")
            self.assertEqual(res["pick2"], "PoolWeekly")
            self.assertEqual(res["why1"], res["why2"])
            self.assertEqual(res["noneStatus"], "none")
            self.assertEqual(res["staleStatus"], "stale")
            self.assertEqual(res["runoutState"], "runout")
            self.assertEqual(res["cappedState"], "capped")
        finally:
            page.close()

    def test_short_fast_priority_guards_and_display(self):
        page = self.new_page()
        try:
            results = page.evaluate("""() => {
                const now = snapshot.getTime();
                const windowAt = (secs, pct, hours) => ({
                    w: { secs, pct, resets_at: new Date(now + hours * 3600000).toISOString() },
                    label: secs === 18000 ? "5 小時" : "每週",
                });
                const pool = (name, shortPct, shortHours, weeklyHours = 7, weeklyPct = 62) => ({
                    name, color: "#fff", windows: [
                        windowAt(18000, shortPct, shortHours),
                        windowAt(604800, weeklyPct, weeklyHours),
                    ],
                });
                const fast = pool("fast", 60, 3);
                const healthy = pool("healthy", 10, 4, 8);
                const shortSoon = pool("shortSoon", 30, 0.25, 48);
                const exact = pool("exact", 50, 2.5);
                const boundary = pool("boundary", 90, 3);
                const cases = {
                    fast, exact, boundary,
                    below: pool("below", 90.1, 3),
                    belowLow: pool("belowLow", 90.1, 4.9),
                    weeklyRunout: pool("weeklyRunout", 60, 3, 48, 80),
                    weeklyLow: pool("weeklyLow", 50, 2.5, 7, 91),
                    capped: pool("capped", 99.6, 3),
                    shortStale: pool("shortStale", 60, -1),
                    weeklyStale: pool("weeklyStale", 60, 3, -1),
                    withoutWeeklySoon: pool("withoutWeeklySoon", 60, 3, 48),
                };
                const warningIcon = document.createElement("template");
                warningIcon.innerHTML = WARN_SVG;
                const display = (candidate, providers) => {
                    DATA.providers = providers.map(p => ({
                        name: p.name, color: p.color,
                        quota: { windows: p.windows.map(({ w, label }) => ({ ...w, label })) },
                    }));
                    renderQuota();
                    const card = [...document.querySelectorAll("#quota .pool")].find(
                        el => el.querySelector(".pool-name").childNodes[1].textContent === candidate.name
                    );
                    const warn = card.querySelector(".use-warn");
                    return {
                        badge: card.querySelector(".pool-badge").textContent,
                        warning: warn.textContent,
                        icon: warningIcon.content.firstElementChild.isEqualNode(warn.querySelector("svg")),
                        textColor: warn.style.color,
                        ringColor: card.querySelector(".ring-bar").getAttribute("stroke"),
                        original: pace(candidate.windows[0].w, now).note,
                    };
                };
                const rank = pools => {
                    const { pick, alt } = pickAdvice(pools, now, false);
                    return [pick?.name ?? null, alt?.name ?? null];
                };
                const originalNow = Date.now;
                const originalProviders = DATA.providers;
                Date.now = () => now;
                try {
                    return {
                        cases: Object.fromEntries(Object.entries(cases).map(([name, p]) =>
                            [name, [poolState(p, now, false), rank([p])[0]]])),
                        ranked: rank([fast, shortSoon, healthy]),
                        withoutHealthy: rank([shortSoon, fast]),
                        backup: display(fast, [fast, healthy]),
                        first: display(exact, [exact]),
                        blocked: display(cases.below, [cases.below]),
                    };
                } finally {
                    Date.now = originalNow;
                    DATA.providers = originalProviders;
                }
            }""")
            self.assertEqual(results["cases"], {
                "fast": ["soon", "fast"],
                "exact": ["soon", "exact"],
                "boundary": ["soon", "boundary"],
                "below": ["runout", None],
                "belowLow": ["low", None],
                "weeklyRunout": ["runout", None],
                "weeklyLow": ["low", None],
                "capped": ["capped", None],
                "shortStale": ["stale", None],
                "weeklyStale": ["stale", None],
                "withoutWeeklySoon": ["runout", None],
            })
            self.assertEqual(results["ranked"], ["healthy", "fast"])
            self.assertEqual(results["withoutHealthy"], ["fast", "shortSoon"])
            for case, badge, text_color, ring_color in (
                ("backup", "快重置", "rgb(224, 169, 63)", "#E0A93F"),
                ("first", "先用", "rgb(224, 169, 63)", "#E0A93F"),
                ("blocked", "省著用", "rgb(229, 98, 94)", "#E5625E"),
            ):
                with self.subTest(case=case):
                    display = results[case]
                    self.assertEqual(display["badge"], badge)
                    self.assertEqual(display["warning"], display["original"])
                    self.assertTrue(display["icon"])
                    self.assertEqual(display["textColor"], text_color)
                    self.assertEqual(display["ringColor"], ring_color)
            self.assertTrue(results["backup"]["warning"].endswith("後用完"))
            self.assertEqual(results["first"]["warning"], "預計剛好用完")
        finally:
            page.close()

    def test_started_window_with_unknown_reset_disqualifies_pool(self):
        page = self.new_page()
        try:
            results = page.evaluate("""() => {
                const now = Date.UTC(2026, 11, 13, 4, 0, 0);
                const weekly = { secs: 604800, pct: 40, resets_at: new Date(now + 10800000).toISOString() };
                return [{}, { resets_at: null }, { resets_at: "invalid" }].map(reset => {
                    const short = { secs: 18000, pct: 25, ...reset };
                    const pool = { name: "Pool", windows: [{ w: short }, { w: weekly }] };
                    return [poolState(pool, now, false), pickAdvice([pool], now, false).pick];
                });
            }""")
            self.assertEqual(results, [["stale", None]] * 3)
        finally:
            page.close()

    def test_runout_and_low_use_numeric_thresholds(self):
        page = self.new_page()
        try:
            results = page.evaluate("""() => {
                const now = Date.UTC(2026, 11, 13, 4, 0, 0);
                const cases = {
                    early: [90, 360], earlyLow: [90.1, 360],
                    beforeFivePercent: [90, 899], atFivePercent: [90, 900],
                    oneMinuteEarly: [50, 8970], lessThanOneMinuteEarly: [50, 8971],
                    exactlyAtReset: [50, 9000], ample: [40, 9000],
                };
                return Object.fromEntries(Object.entries(cases).map(([name, [pct, elapsed]]) => {
                    const w = { secs: 18000, pct, resets_at: new Date(now + (18000 - elapsed) * 1000).toISOString() };
                    const { runout, low } = windowState(w, now);
                    return [name, [runout, low]];
                }));
            }""")
            self.assertEqual(results, {
                "early": [False, False], "earlyLow": [False, True],
                "beforeFivePercent": [False, False], "atFivePercent": [True, False],
                "oneMinuteEarly": [True, False], "lessThanOneMinuteEarly": [False, True],
                "exactlyAtReset": [False, True], "ample": [False, False],
            })
        finally:
            page.close()

    def test_antigravity_error_still_renders_four_cards(self):
        page = self.new_page()
        try:
            count = page.evaluate("""() => {
                const pools = quotaPools([
                    { name: "Claude Code", color: "#D97757", quota: { windows: [{ label: "5 小時", secs: 18000, pct: 10, resets_at: new Date(Date.now() + 3600000).toISOString() }] } },
                    { name: "Codex CLI", color: "#10A37F", quota: { windows: [{ label: "5 小時", secs: 18000, pct: 10, resets_at: new Date(Date.now() + 3600000).toISOString() }] } },
                    { name: "Antigravity CLI", color: "#6E9EFF", quota: { error: "連線失敗" } },
                ]);
                return pools.map(p => p.name);
            }""")
            self.assertEqual(count, ["Claude Code", "Codex CLI", "Antigravity Gemini", "Antigravity Claude/GPT"])
        finally:
            page.close()

    def test_build_providers_and_html_antigravity_error_and_partial(self):
        now_dt = datetime.now(timezone.utc).astimezone()
        iso = lambda s: (now_dt + timedelta(seconds=s)).isoformat()
        today = now_dt.date()
        gen_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        empty_data = {"analyzer_stats": [
            {"analyzer_name": n, "daily_stats": {}}
            for n in ("Claude Code", "Codex CLI", "Antigravity CLI")
        ]}
        quotas_err = {
            "Claude Code": {"windows": [{"label": "5 小時", "secs": 18000, "pct": 10, "resets_at": iso(3600)}]},
            "Codex CLI": {"windows": [{"label": "5 小時", "secs": 18000, "pct": 10, "resets_at": iso(3600)}]},
            "Antigravity CLI": {"error": "agy 沒回應"},
        }
        providers_err = self.mod.build_providers(empty_data, today, quotas_err)
        html_err = self.mod.build_html(providers_err, gen_at)
        fd, p1 = tempfile.mkstemp(suffix=".html")
        os.close(fd)
        Path(p1).write_text(html_err, encoding="utf-8")

        quotas_partial = {
            "Claude Code": quotas_err["Claude Code"],
            "Codex CLI": quotas_err["Codex CLI"],
            "Antigravity CLI": {"windows": [{"label": "Gemini 5 小時", "secs": 18000, "pct": 20, "resets_at": iso(3600)}]},
        }
        providers_partial = self.mod.build_providers(empty_data, today, quotas_partial)
        html_partial = self.mod.build_html(providers_partial, gen_at)
        fd, p2 = tempfile.mkstemp(suffix=".html")
        os.close(fd)
        Path(p2).write_text(html_partial, encoding="utf-8")

        page = self.browser.new_page(viewport={"width": 1280, "height": 600})
        try:
            page.goto(Path(p1).as_uri(), wait_until="domcontentloaded")
            names_err = page.evaluate("""() => [...document.querySelectorAll("#quota .pool .pool-name")].map(el => el.childNodes[1].textContent.trim())""")
            self.assertEqual(names_err, ["Claude Code", "Codex CLI", "Antigravity Gemini", "Antigravity Claude/GPT"])

            page.goto(Path(p2).as_uri(), wait_until="domcontentloaded")
            cards_partial = page.evaluate("""() => [...document.querySelectorAll("#quota .pool")].map(el => ({
                name: el.querySelector(".pool-name").childNodes[1].textContent.trim(),
                err: el.querySelector(".pool-error") ? el.querySelector(".pool-error").textContent.trim() : ""
            }))""")
            self.assertEqual([c["name"] for c in cards_partial], ["Claude Code", "Codex CLI", "Antigravity Gemini", "Antigravity Claude/GPT"])
            self.assertEqual(cards_partial[3]["err"], "讀不到額度")
        finally:
            page.close()
            Path(p1).unlink(missing_ok=True)
            Path(p2).unlink(missing_ok=True)

    def test_grants_48h_boundary_and_expired(self):
        page = self.new_page()
        try:
            res = page.evaluate("""() => {
                const now = Date.UTC(2026, 11, 13, 4, 0, 0);
                const iso = ms => new Date(now + ms).toISOString();
                const mk = ends => [{ name: "Codex CLI", quota: { grants: { items: [{ left: 1, ends_at: ends }] } } }];
                return {
                    within: pickExpiringGrant(mk(iso(47 * 3600000 + 59 * 60000)), now),
                    over: pickExpiringGrant(mk(iso(48 * 3600000 + 60000)), now),
                    expired: pickExpiringGrant(mk(iso(-60000)), now),
                };
            }""")
            self.assertIn("Codex 重置券", res["within"])
            self.assertEqual(res["over"], "")
            self.assertEqual(res["expired"], "")
        finally:
            page.close()

    def test_viewports_no_scroll_and_no_truncation(self):
        sizes = [
            (1100, 700),
            (1280, 600),
            (1280, 720),
            (1536, 730),
            (1912, 819),
            (1920, 950),
            (2560, 1300),
        ]
        for w, h in sizes:
            page = self.new_page(w, h)
            try:
                for expanded in (False, True):
                    if expanded:
                        page.click("#more")
                    metrics = page.evaluate("""() => {
                        const doc = document.documentElement;
                        return {
                            scrollW: doc.scrollWidth,
                            clientW: doc.clientWidth,
                            scrollH: doc.scrollHeight,
                            clientH: doc.clientHeight,
                            adviceText: document.getElementById("advice").innerText,
                            poolCount: document.querySelectorAll("#quota .pool").length,
                        };
                    }""")
                    self.assertLessEqual(metrics["scrollW"], metrics["clientW"], f"Horizontal overflow at {w}x{h} expanded={expanded}")
                    self.assertLessEqual(metrics["scrollH"], metrics["clientH"], f"Vertical overflow at {w}x{h} expanded={expanded}")
                    self.assertEqual(metrics["poolCount"], 4)
                    self.assertTrue(len(metrics["adviceText"]) > 0)
            finally:
                page.close()


if __name__ == "__main__":
    unittest.main()
