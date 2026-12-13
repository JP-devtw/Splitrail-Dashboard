import unittest
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from test_p0 import load_dashboard_module, make_sample_data


NOW = datetime(2026, 12, 13, 4, tzinfo=timezone.utc)
URL = "http://dashboard.invalid/"
TOOLS = ("Claude Code", "Codex CLI", "Antigravity CLI")


def model(name, dollars, tokens=1_000_000, unpriced=False):
    return dict(name=name, raw_cost=dollars, tokens=tokens, unpriced=unpriced)


def spend(*models):
    tokens = sum(m["tokens"] for m in models)
    return {
        "tokens": tokens,
        "cost": sum(m["raw_cost"] for m in models),
        "unpriced_tokens": sum(m["tokens"] for m in models if m["unpriced"]),
        "models": models,
        "in": tokens // 2,
        "out": tokens // 4,
        "cached": tokens // 4,
    }


def usage_data():
    data = make_sample_data(NOW + timedelta(hours=8))
    claude, codex, agy = data["providers"]
    claude_models = (
        model("Alpha <b>文字</b>", 6), model("Beta", 5), model("Gamma", 4),
        model("Delta", 3), model("Epsilon", 2), model("Zeta", 1),
        model("未知 <b>一</b>", 0, 500_000, True), model("未知二", 0, 500_000, True),
    )
    unknown = model("未知 Codex", 0, 2_000_000, True)
    priced = model("已計價 Codex", 8, 2_000_000)
    gemini, gpt = model("Gemini", 9, 3_000_000), model("GPT", 2)
    claude["spend"] = dict(today=spend(*claude_models), yesterday=spend(), last30=spend(*claude_models))
    codex["spend"] = dict(today=spend(unknown), yesterday=spend(priced), last30=spend(priced, unknown))
    agy["spend"] = dict(today=spend(gemini), yesterday=spend(gpt), last30=spend(gemini, gpt))
    for provider, peak in zip(data["providers"], (7_000_000, 2_000_000, 3_000_000)):
        provider["trend"] = [
            dict(date=(NOW.date() - timedelta(days=29 - i)).isoformat(), tokens=peak if i == 29 else 0)
            for i in range(30)
        ]
    claude["quota"]["breakdown"] = [{"name": "Claude Code", "pct": 100}]
    claude["quota"]["grants"] = dict(count=0, items=[])
    codex["quota"]["grants"] = dict(count=2, items=[])
    del codex["quota"]["plan"]
    return data


def add_many_grants(data):
    labels = {1: "券 <b>一</b>", 2: "券二", 3: "券三", 4: "券四"}
    items = [
        dict(label=labels.get(day, f"券 {day}"), left={1: 2, 5: 3}.get(day, 1),
             ends_at=(NOW + timedelta(days=day)).isoformat() if day else None,
             usable_now=day in (1, 3))
        for day in (0, 7, 4, 2, 5, 3, 1, 6)
    ]
    data["providers"][0]["quota"]["grants"] = dict(count=11, items=items)


class TestUsageTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dash = load_dashboard_module()
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def open_overview(self, data):
        page = self.browser.new_page(
            viewport={"width": 1280, "height": 600}, reduced_motion="reduce", timezone_id="Asia/Taipei",
        )
        self.addCleanup(page.close)
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        self.addCleanup(lambda: self.assertEqual(errors, []))
        page.clock.set_fixed_time(NOW)
        html = self.dash.build_html(data["providers"], data["generated_at"])
        page.route("**/*", lambda route: route.fulfill(
            body=html, content_type="text/html; charset=utf-8",
        ) if route.request.url == URL else route.abort())
        page.goto(URL)
        page.locator("#more").click()
        return page

    def tool_row(self, page, tool):
        return page.locator(f'#usageTable tbody [data-tool="{tool}"]')

    def open_detail(self, page, tool):
        button = self.tool_row(page, tool).locator(".detail-btn")
        button.click()
        self.assertEqual(page.locator("#usageDetail").get_attribute("data-tool"), tool)
        self.assertTrue(page.locator(".back-btn").evaluate("el => el === document.activeElement"))
        return button

    def test_period_rows_and_priced_token_denominator(self):
        page = self.open_overview(usage_data())
        self.assertEqual(page.locator("#usageTable tbody tr").evaluate_all(
            "rows => rows.map(row => row.dataset.tool)"
        ), [*TOOLS, "total"])
        self.assertIn("兩池合計", self.tool_row(page, TOOLS[2]).inner_text())
        self.assertEqual(page.locator("#quota .pool").count(), 4)
        self.assertNotIn("每週用途", page.locator("#usageCard").inner_text())
        self.assertEqual(page.locator("#usageTable .grant-chip").all_text_contents(), ["重置券 2 張"])
        # 今天 $30 / 9M、昨天 $10 / 3M、近 30 天 $40 / 12M。
        cases = {
            "today": ([
                ("7.0M", "$21.00＋", "$3.50"), ("2.0M", "未計價", "未計價"),
                ("3.0M", "$9.00", "$3.00"), ("12.0M", "$30.00＋", "$3.33"),
            ], "＋ 表示另有 3,000,000 tokens 的模型沒有單價，未計入金額"),
            "yesterday": ([
                ("無資料", "無資料", "無資料"), ("2.0M", "$8.00", "$4.00"),
                ("1.0M", "$2.00", "$2.00"), ("3.0M", "$10.00", "$3.33"),
            ], None),
            "last30": ([
                ("7.0M", "$21.00＋", "$3.50"), ("4.0M", "$8.00＋", "$4.00"),
                ("4.0M", "$11.00", "$2.75"), ("15.0M", "$40.00＋", "$3.33"),
            ], "＋ 表示另有 3,000,000 tokens 的模型沒有單價，未計入金額"),
        }
        for period, (expected, note) in cases.items():
            with self.subTest(period=period):
                page.locator(f'#tabs [data-key="{period}"]').click()
                for tool, values in zip((*TOOLS, "total"), expected):
                    row = self.tool_row(page, tool)
                    self.assertEqual(tuple(row.locator(f".c-{cell}").inner_text().strip()
                                           for cell in ("tokens", "cost", "cpm")), values)
                if note:
                    self.assertEqual(page.locator(".usage-note").inner_text(), note)
                else:
                    self.assertEqual(page.locator(".usage-note").count(), 0)

    def test_detail_groups_models_and_keeps_period_and_focus(self):
        page = self.open_overview(usage_data())
        button = self.open_detail(page, TOOLS[0])
        self.assertEqual(page.locator("#usageHeading .plan").inner_text(), "Max")
        rows = page.locator(".model-table tbody tr")
        self.assertEqual(rows.evaluate_all("rows => rows.map(row => [...row.cells].map(c => c.textContent))"), [
            ["Alpha <b>文字</b>", "$6.00", "29%", "1.0M"],
            ["Beta", "$5.00", "24%", "1.0M"],
            ["Gamma", "$4.00", "19%", "1.0M"],
            ["Delta", "$3.00", "14%", "1.0M"],
            ["其他", "$3.00", "14%", "2.0M"],
            ["未計價（2 個模型）", "未計價", "—", "1.0M"],
        ])
        self.assertEqual(rows.last.locator("th").get_attribute("title"), "未知 <b>一</b>、未知二")
        self.assertEqual(rows.locator("b").count(), 0)
        page.locator('#tabs [data-key="yesterday"]').click()
        self.assertEqual(page.locator(".model-table").count(), 0)
        self.assertIn("本週已用額度中，Claude Code 占 100%", page.locator("#usageDetail").inner_text())
        page.reload()
        self.assertEqual(page.locator("#usageDetail").get_attribute("data-tool"), TOOLS[0])
        self.assertEqual(page.locator('#tabs [aria-pressed="true"]').get_attribute("data-key"), "yesterday")
        self.assertTrue(page.evaluate("document.activeElement === document.body"))
        page.keyboard.press("Escape")
        self.assertTrue(button.evaluate("el => el === document.activeElement"))
        self.assertEqual(self.tool_row(page, TOOLS[0]).locator(".c-cost").inner_text(), "無資料")
        self.open_detail(page, TOOLS[2])
        self.assertIn("兩池合計", page.locator("#usageHeading").inner_text())
        self.assertEqual(page.locator("#usageHeading .plan").inner_text(), "Pro")
        self.assertEqual(page.locator(".model-table tbody th").all_text_contents(), ["GPT"])

    def test_top_four_include_small_priced_models(self):
        data = usage_data()
        data["providers"][0]["spend"]["today"] = spend(
            model("沒有用量", 0, 0), model("Alpha", 95), model("Beta", 3),
            model("Gamma", 1.5), model("Delta", .3), model("Epsilon", .2),
        )
        page = self.open_overview(data)
        self.open_detail(page, TOOLS[0])
        self.assertEqual(page.locator(".model-table tbody tr").evaluate_all(
            "rows => rows.map(row => [...row.cells].map(cell => cell.textContent))"
        ), [
            ["Alpha", "$95.00", "95%", "1.0M"],
            ["Beta", "$3.00", "3%", "1.0M"],
            ["Gamma", "$1.50", "2%", "1.0M"],
            ["Delta", "$0.30", "<1%", "1.0M"],
            ["其他", "$0.20", "<1%", "1.0M"],
        ])

    def test_model_rows_stay_compact_in_tall_panel(self):
        page = self.open_overview(usage_data())
        page.set_viewport_size(dict(width=1920, height=1300))
        page.locator('#tabs [data-key="last30"]').click()
        self.open_detail(page, TOOLS[2])
        rows = page.locator(".model-table tbody tr")
        self.assertEqual(rows.count(), 2)
        for row in rows.all():
            self.assertLessEqual(row.bounding_box()["height"], 44)
        panel = page.locator("#usageDetail > .usage-panel").bounding_box()
        table = page.locator(".model-table").bounding_box()
        self.assertLessEqual(table["y"] - panel["y"], 64)
        self.assertGreaterEqual(panel["y"] + panel["height"] - table["y"] - table["height"], 100)

    def test_medium_overview_keeps_tool_names_and_labels_on_one_line(self):
        data = usage_data()
        add_many_grants(data)
        page = self.open_overview(data)
        for width in (700, 800, 1024):
            with self.subTest(width=width):
                page.set_viewport_size(dict(width=width, height=1024))
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                self.assertFalse(page.locator("#usageTable .c-trend").first.is_visible())
                names = page.locator("#usageTable .usage-tool > span:nth-child(2)")
                self.assertEqual(names.all_text_contents(), ["Claude Code", "Codex CLI", "Antigravity"])
                self.assertEqual(names.evaluate_all("""names => names.map(el => {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return range.getClientRects().length;
                })"""), [1, 1, 1])
                self.assertEqual(page.locator("#usageTable .usage-tool > span:not(.dot, .prov-warning)")
                                 .evaluate_all("""labels => labels.filter(el => {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return range.getClientRects().length !== 1;
                }).map(el => el.textContent)"""), [])
                self.assert_usage_card_fits(page)
        self.open_detail(page, TOOLS[2])
        self.assertTrue(page.locator("#usageDetail .usage-trend svg").is_visible())

    def test_grant_empty_unknown_and_count_only(self):
        page = self.open_overview(usage_data())
        for tool, message in zip(TOOLS, ("目前沒有", "有 2 張，期限未提供", "未提供")):
            with self.subTest(tool=tool):
                self.open_detail(page, tool)
                panel = page.locator(".usage-panel").filter(has=page.get_by_role("heading", name="額度重置券"))
                self.assertEqual(panel.locator("p").all_text_contents(), [message])
                self.assertEqual(panel.locator("code").count(), 0)
                if tool == TOOLS[1]:
                    self.assertEqual(page.locator("#usageHeading .plan").count(), 0)
                page.locator(".back-btn").click()

    def test_grants_show_earliest_four_and_count_remaining_coupons(self):
        data = usage_data()
        add_many_grants(data)
        page = self.open_overview(data)
        self.assertEqual(self.tool_row(page, TOOLS[0]).locator(".grant-chip").inner_text(), "重置券 11 張（3 張可用）")
        self.open_detail(page, TOOLS[0])
        panel = page.locator(".usage-panel").filter(has=page.get_by_role("heading", name="額度重置券"))
        self.assertEqual(panel.locator("li .usage-pair span:first-child").all_text_contents(),
                         ["券 <b>一</b> ×2", "券二", "券三", "券四"])
        self.assertEqual(panel.locator("li .usage-pair span:last-child").all_text_contents(),
                         ["現在可用", "現在不可用", "現在可用", "現在不可用"])
        self.assertEqual(panel.locator("b").count(), 0)
        self.assertIn("另有 6 張", panel.inner_text())
        code = panel.locator("code")
        self.assertEqual(code.inner_text(), "/rate-limit-options")
        self.assertTrue(code.evaluate("""el => getComputedStyle(el).whiteSpace === 'nowrap' &&
            getComputedStyle(el).fontFamily === getComputedStyle(el.parentElement).fontFamily"""))

    def test_overview_and_details_fit_desktop_viewports(self):
        data = usage_data()
        add_many_grants(data)
        # Different label lengths expose any chart width tied to its own peak text.
        data["providers"][1]["trend"][-1]["tokens"] = 900
        data["providers"][2]["trend"][-1]["tokens"] = 293_600_000
        page = self.open_overview(data)
        for width, height in ((1100, 700), (1280, 600), (1912, 819), (2560, 1300)):
            page.set_viewport_size(dict(width=width, height=height))
            with self.subTest(width=width, height=height, view="overview"):
                self.assert_fits(page, width, height)
                charts = page.locator("#usageTable .c-trend svg")
                self.assertEqual(charts.count(), 3)
                boxes = [chart.bounding_box() for chart in charts.all()]
                self.assertLessEqual(max(box["height"] for box in boxes), 48)
                self.assertEqual(page.locator("#usageTable .trend-peak").evaluate_all(
                    "labels => labels.map(label => getComputedStyle(label).textAlign)"
                ), ["left", "left", "left"])
                for box in boxes[1:]:
                    self.assertAlmostEqual(box["x"], boxes[0]["x"], delta=0.5)
                    self.assertAlmostEqual(box["width"], boxes[0]["width"], delta=0.5)
            for tool in TOOLS:
                with self.subTest(width=width, height=height, view=tool):
                    self.open_detail(page, tool)
                    try:
                        self.assert_fits(page, width, height)
                    finally:
                        page.locator(".back-btn").click()

    def test_grant_lines_stay_top_aligned_on_tall_desktop(self):
        data = usage_data()
        data["providers"][1]["quota"]["grants"] = dict(count=2, items=[
            dict(label="券一", left=1, ends_at=(NOW + timedelta(days=1)).isoformat(), usable_now=True),
            dict(label="券二", left=1, ends_at=(NOW + timedelta(days=2)).isoformat(), usable_now=False),
        ])
        page = self.open_overview(data)
        page.set_viewport_size(dict(width=2560, height=1300))
        self.open_detail(page, TOOLS[1])
        panel = page.locator(".usage-panel").filter(has=page.get_by_role("heading", name="額度重置券"))
        heading_box = panel.get_by_role("heading", name="額度重置券").bounding_box()
        items = panel.locator("ul.grant-lines > li")
        self.assertEqual(items.count(), 2)
        first_box = items.nth(0).bounding_box()
        second_box = items.nth(1).bounding_box()
        self.assertLessEqual(first_box["y"] - (heading_box["y"] + heading_box["height"]), 40)
        self.assertLessEqual(second_box["y"] - first_box["y"], 90)

    def assert_fits(self, page, width, height):
        self.assertEqual(page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]"),
                         [width, height])
        self.assert_usage_card_fits(page)

    def assert_usage_card_fits(self, page):
        clipped = page.locator("#usageCard").evaluate("""card => {
            const bounds = card.getBoundingClientRect();
            return [...card.querySelectorAll('th, td, .usage-panel, li, p, code')].filter(el => {
                if (!el.getClientRects().length) return false;
                const box = el.getBoundingClientRect();
                return box.bottom > bounds.bottom || box.right > bounds.right ||
                    el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0 ||
                    el.scrollHeight > el.clientHeight + 1 && el.clientHeight > 0;
            }).map(el => el.innerText);
        }""")
        self.assertEqual(clipped, [])


if __name__ == "__main__":
    unittest.main()
