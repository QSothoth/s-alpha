import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib

from studies.opportunity_events import brief_card


def _brief(**over):
    base = {
        "slot_label": "午间快报",
        "generated_bjt": "2026-11-27 13:05",
        "is_test": False,
        "summary_line": "国常会午间罕见发稿，衍生品未见同步押注",
        "cards": [
            {
                "score": 3,
                "badge": "宏观",
                "title": "工业利润 <b>改善</b>",
                "source_time": "国家统计局 2026-11-27 09:30",
                "logic": "利润修复 -> 上游",
                "evidence": ["证据一", "证据二"],
                "counter_evidence": "基数效应",
                "derivatives_check": "待查",
                "verdict": "待查",
                "next_check": "看 11 月 PMI",
            },
            {
                "score": 5,
                "badge": "政策",
                "title": "国常会：加力发挥国家队稳市作用",
                "brief": "午间罕见发稿，首提国家队稳市",
                "verdict": "值得观察",
            },
        ],
        "skipped_summary": "略过 3 条常规快讯",
    }
    base.update(over)
    return base


def _fake_png(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


class TestBriefCardHtml(unittest.TestCase):
    def test_html_is_self_contained_inline_and_escaped(self) -> None:
        doc = brief_card.render_html(_brief())
        self.assertIn("<!DOCTYPE html>", doc)
        self.assertIn("Noto Sans CJK SC", doc)
        self.assertNotIn("<style", doc)
        self.assertNotIn("<link", doc)
        self.assertNotIn("http://", doc)
        self.assertNotIn("https://", doc)
        self.assertNotIn("<script", doc)
        self.assertIn("工业利润 &lt;b&gt;改善&lt;/b&gt;", doc)
        for label in ("简介", "研判"):
            self.assertIn(label, doc)
        for clutter in ("已过滤", "非交易许可", "trading-rules", "风险", "建议：", "5分 · 重大"):
            self.assertNotIn(clutter, doc)
        # cards sorted by score: the 5-point card renders first
        self.assertLess(doc.index("国常会：加力发挥"), doc.index("工业利润"))
        self.assertNotIn("样式测试", doc)

    def test_fragment_has_no_document_wrapper(self) -> None:
        frag = brief_card.render_fragment(_brief())
        self.assertTrue(frag.startswith("<div"))
        self.assertNotIn("<html", frag)
        self.assertNotIn("<body", frag)

    def test_empty_cards_renders_placeholder(self) -> None:
        frag = brief_card.render_fragment(_brief(cards=[]))
        self.assertIn("本时段无达到门槛的高价值线索", frag)

    def test_verdict_colors_follow_red_up_green_down(self) -> None:
        self.assertEqual(brief_card.verdict_color("值得观察")[0], brief_card.RED)
        self.assertEqual(brief_card.verdict_color("偏空风险")[0], brief_card.GREEN)
        self.assertEqual(brief_card.verdict_color("待查")[0], brief_card.AMBER)
        self.assertEqual(brief_card.verdict_color("放弃")[0], brief_card.SLATE)


class TestBriefCardSummaryAndSend(unittest.TestCase):
    def test_is_test_adds_style_test_prefix_once(self) -> None:
        s = brief_card.build_summary(_brief(is_test=True))
        self.assertTrue(s.startswith("【样式测试】"))
        self.assertEqual(s.count("【样式测试】"), 1)
        s2 = brief_card.build_summary(_brief(is_test=True, summary="【样式测试】自定义"))
        self.assertEqual(s2, "【样式测试】自定义")
        s3 = brief_card.build_summary(_brief(is_test=True, summary="自定义"))
        self.assertEqual(s3, "【样式测试】自定义")
        self.assertNotIn("样式测试", brief_card.build_summary(_brief()))
        self.assertIn("5分", brief_card.build_summary(_brief()))

    def test_is_test_marks_html_body(self) -> None:
        frag = brief_card.render_fragment(_brief(is_test=True))
        self.assertIn("样式测试", frag)
        doc = brief_card.render_html(_brief(is_test=True))
        self.assertIn("<title>【样式测试】午间快报</title>", doc)

    def test_send_uses_notify_script_html_stdin_without_network(self) -> None:
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"ok": true}', stderr=b"")

        root = Path("/repo")
        rc = brief_card.send_wxpusher(_brief(is_test=True), run=fake_run, repo_root=root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(cmd[0], "/repo/.venv/bin/python")
        self.assertEqual(cmd[1], "/repo/scripts/wxpusher_notify.py")
        self.assertEqual(cmd[2], "--summary")
        self.assertIsInstance(cmd[3], bytes)
        self.assertTrue(cmd[3].decode("utf-8").startswith("【样式测试】"))
        self.assertEqual(cmd[4:], ["--content-type", "html", "--stdin"])
        body = kwargs["input"].decode("utf-8")
        self.assertTrue(body.startswith("<div"))
        self.assertIn("样式测试", body)
        self.assertNotIn("spt", " ".join(str(c) for c in cmd).lower())


class TestBriefCardPng(unittest.TestCase):
    def test_commands_use_required_chromium_flags(self) -> None:
        cmd = brief_card.build_screenshot_cmd(
            "/usr/bin/chromium", "/tmp/p", "/tmp/a.html", "/tmp/a.png", width=440, height=1234, scale=2
        )
        for flag in ("--headless", "--no-sandbox", "--disable-gpu", "--force-device-scale-factor=2",
                     "--window-size=440,1234", "--hide-scrollbars", "--user-data-dir=/tmp/p",
                     "--screenshot=/tmp/a.png"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[-1], "file:///tmp/a.html")
        measure = brief_card.build_measure_cmd("/usr/bin/chromium", "/tmp/p", "/tmp/a.html", width=440, scale=2)
        self.assertIn("--dump-dom", measure)

    def test_render_png_two_pass_uses_measured_height(self) -> None:
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            self.assertIn("timeout", kwargs)
            if "--dump-dom" in cmd:
                html_path = cmd[-1][len("file://"):]
                self.assertIn("data-brief-height", Path(html_path).read_text(encoding="utf-8"))
                dom = '<html data-brief-height="1503" data-brief-width="500"><body></body></html>'
                return subprocess.CompletedProcess(cmd, 0, stdout=dom.encode(), stderr=b"")
            shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
            html_path = cmd[-1][len("file://"):]
            self.assertNotIn("<script", Path(html_path).read_text(encoding="utf-8"))
            Path(shot).write_bytes(_fake_png(1000, 3006))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "x.png")
            size = brief_card.render_png(_brief(), out, run=fake_run)
            self.assertEqual(size, (1000, 3006))
        self.assertEqual(len(calls), 2)
        self.assertIn("--window-size=500,1503", calls[1])

    def test_render_png_raises_on_size_mismatch(self) -> None:
        def fake_run(cmd, **kwargs):
            if "--dump-dom" in cmd:
                dom = '<html data-brief-height="1000" data-brief-width="500"></html>'
                return subprocess.CompletedProcess(cmd, 0, stdout=dom.encode(), stderr=b"")
            shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
            Path(shot).write_bytes(_fake_png(1000, 1600))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "x.png")
            Path(out).write_bytes(b"old good image")
            with self.assertRaises(RuntimeError):
                brief_card.render_png(_brief(), out, run=fake_run)
            # Atomic: the previous file is untouched and no temp file is left behind.
            self.assertEqual(Path(out).read_bytes(), b"old good image")
            self.assertEqual(os.listdir(tmp), ["x.png"])

    def test_render_png_raises_when_measure_fails(self) -> None:
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"boom")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                brief_card.render_png(_brief(), os.path.join(tmp, "x.png"), run=fake_run)

    @unittest.skipUnless(os.path.exists(brief_card.DEFAULT_CHROMIUM) and os.environ.get("BRIEF_CARD_REAL_CHROMIUM"),
                         "set BRIEF_CARD_REAL_CHROMIUM=1 to run a real headless 10-card paged render")
    def test_real_chromium_paged_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "full.png")
            pages = brief_card.render_png_pages(_brief(cards=_cards(10)), out)
            self.assertGreaterEqual(len(pages), 3)
            for path, (w, h) in pages:
                self.assertEqual(w, 1000)
                self.assertTrue(path.name.startswith("full_p"))

    @unittest.skipUnless(os.path.exists(brief_card.DEFAULT_CHROMIUM) and os.environ.get("BRIEF_CARD_REAL_CHROMIUM"),
                         "set BRIEF_CARD_REAL_CHROMIUM=1 to run a real headless render")
    def test_real_chromium_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "real.png")
            w, h = brief_card.render_png(_brief(), out)
            self.assertEqual(w, 1000)
            self.assertGreater(h, 400)


def _cards(n: int, *, text_len: int = 55) -> list:
    row = ("国常会首提国家队稳市" * 60)[:text_len]
    return [
        {
            "score": 5 - (i % 5),
            "source_tag": "国常会",
            "badge": "政策",
            "verdict": "值得观察",
            "title": f"第{i + 1}条：国常会午间罕见发稿加力发挥国家队稳市作用",
            "brief": row,
            "thesis": row,
            "advice": row,
        }
        for i in range(n)
    ]


def _paging_run(per_card_px: int, calls: list):
    """Fake Chromium: height = 120 + per_card_px * cards on the page; screenshot sized to match."""

    def fake_run(cmd, **kwargs):
        html_path = cmd[-1][len("file://"):]
        doc = Path(html_path).read_text(encoding="utf-8")
        if "--dump-dom" in cmd:
            h = 120 + per_card_px * doc.count('data-card="1"')
            calls.append(("measure", h))
            dom = f'<html data-brief-height="{h}" data-brief-width="500"></html>'
            return subprocess.CompletedProcess(cmd, 0, stdout=dom.encode(), stderr=b"")
        size = next(a for a in cmd if a.startswith("--window-size="))[len("--window-size="):]
        w, h = (int(v) for v in size.split(","))
        shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
        Path(shot).write_bytes(_fake_png(w * 2, h * 2))
        calls.append(("shot", doc))
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    return fake_run


class TestBriefContract(unittest.TestCase):
    def test_valid_brief_passes_and_sorts(self) -> None:
        cards = brief_card.validate_brief(_brief())
        self.assertEqual([c["score"] for c in cards], [5, 3])
        self.assertEqual(brief_card.validate_brief(_brief(cards=[])), [])
        self.assertEqual(len(brief_card.validate_brief(_brief(cards=_cards(10)))), 10)

    def test_rejects_contract_violations(self) -> None:
        bad_cards = [
            {"score": 99, "title": "x", "brief": "y"},
            {"score": True, "title": "x", "brief": "y"},
            {"score": "5", "title": "x", "brief": "y"},
            {"score": 0, "title": "x", "brief": "y"},
            {"score": 4, "title": "  ", "brief": "y"},
            {"score": 4, "title": "x", "advice": "only advice"},
        ]
        for card in bad_cards:
            with self.subTest(card=card), self.assertRaises(ValueError):
                brief_card.validate_brief(_brief(cards=[card]))
        with self.assertRaises(ValueError):
            brief_card.validate_brief(_brief(is_test="false"))
        with self.assertRaises(ValueError):
            brief_card.validate_brief(_brief(cards=_cards(11)))
        with self.assertRaises(ValueError):
            brief_card.validate_brief(_brief(cards={"score": 5}))
        with self.assertRaises(ValueError):
            brief_card.validate_brief([])

    def _write(self, tmp: str, brief: dict) -> str:
        import json

        path = os.path.join(tmp, "brief.json")
        Path(path).write_text(json.dumps(brief, ensure_ascii=False), encoding="utf-8")
        return path

    def test_cli_rejects_invalid_brief_before_any_output(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, _brief(cards=[{"score": 99, "title": "x", "brief": "y"}]))
            html_out = os.path.join(tmp, "b.html")
            rc = brief_card.main(["--input", path, "--html-out", html_out, "--send-wxpusher"],
                                 run=lambda *a, **k: calls.append(a))
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(html_out))
        self.assertEqual(calls, [])

    def test_zero_cards_silences_wxpusher(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, _brief(cards=[]))
            rc = brief_card.main(["--input", path, "--send-wxpusher"], run=lambda *a, **k: calls.append(a))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_png_failure_and_wxpusher_reported_independently(self) -> None:
        sends = []

        def fake_run(cmd, **kwargs):
            if str(cmd[0]).endswith("chromium"):
                return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"chromium crashed")
            sends.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"ok": true}', stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, _brief())
            rc = brief_card.main(
                ["--input", path, "--png-out", os.path.join(tmp, "x.png"), "--send-wxpusher"],
                run=fake_run, repo_root=Path("/repo"),
            )
        self.assertEqual(rc, 1)  # PNG failed ...
        self.assertEqual(len(sends), 1)  # ... but WxPusher still went out


class TestWxPusherHtmlGuards(unittest.TestCase):
    def test_narrow_screen_wrapping_on_title_and_body(self) -> None:
        frag = brief_card.render_fragment(_brief())
        self.assertIn("overflow-wrap:anywhere;word-break:break-word;", frag)
        title_div = frag[: frag.index("国常会：加力发挥")].rsplit("<div", 1)[1]
        self.assertIn("overflow-wrap:anywhere", title_div)
        body_span = frag[: frag.index("首提国家队稳市")].rsplit("<span", 1)[1]
        self.assertIn("overflow-wrap:anywhere", body_span)

    def test_full_ten_card_fragment_fits_budget(self) -> None:
        body = brief_card.render_fragment(_brief(cards=_cards(10))).encode("utf-8")
        self.assertLess(len(body), brief_card.HTML_BUDGET_BYTES)

    def test_over_budget_prints_warning_but_still_sends(self) -> None:
        import contextlib
        import io

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = brief_card.send_wxpusher(_brief(cards=_cards(10, text_len=400)), run=fake_run, repo_root=Path("/repo"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("budget", err.getvalue())


class TestPngPaging(unittest.TestCase):
    def test_plan_pages_caps_cards_and_height(self) -> None:
        cards = _cards(10)
        short = brief_card.plan_pages(cards, lambda page: 120 + 300 * len(page))
        self.assertEqual([len(p) for p in short], [4, 4, 2])
        tall = brief_card.plan_pages(cards[:5], lambda page: 120 + 500 * len(page))
        self.assertEqual([len(p) for p in tall], [2, 2, 1])
        self.assertEqual(brief_card.plan_pages([], lambda page: 1), [[]])
        # Order is preserved (already sorted by score upstream).
        flat = [c["title"] for page in short for c in page]
        self.assertEqual(flat, [c["title"] for c in cards])

    def test_up_to_four_short_cards_render_single_png(self) -> None:
        calls: list = []
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "brief.png")
            pages = brief_card.render_png_pages(_brief(cards=_cards(4)), out, run=_paging_run(300, calls))
            self.assertEqual([p.name for p, _ in pages], ["brief.png"])
            self.assertEqual(sorted(os.listdir(tmp)), ["brief.png"])
        shot_docs = [d for kind, d in calls if kind == "shot"]
        self.assertEqual(len(shot_docs), 1)
        self.assertIn("共 4 条", shot_docs[0])
        self.assertNotIn("第 1/", shot_docs[0])

    def test_five_and_ten_cards_auto_page_with_labels(self) -> None:
        for n, expected in ((5, 2), (10, 3)):
            calls: list = []
            with self.subTest(n=n), tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "brief.png")
                pages = brief_card.render_png_pages(_brief(cards=_cards(n)), out, run=_paging_run(300, calls))
                names = [p.name for p, _ in pages]
                self.assertEqual(names, [f"brief_p{i}.png" for i in range(1, expected + 1)])
                self.assertEqual(sorted(os.listdir(tmp)), sorted(names))
                shot_docs = [d for kind, d in calls if kind == "shot"]
                self.assertEqual(len(shot_docs), expected)
                for i, doc in enumerate(shot_docs, start=1):
                    self.assertIn(f"第 {i}/{expected} 页 · 共 {n} 条", doc)
                    self.assertLessEqual(doc.count('data-card="1"'), brief_card.PAGE_MAX_CARDS)
                # Summary line only on page 1; top-scored card first on page 1.
                self.assertIn("国常会午间罕见发稿，衍生品未见同步押注", shot_docs[0])
                self.assertNotIn("国常会午间罕见发稿，衍生品未见同步押注", shot_docs[1])
                self.assertIn("5分", shot_docs[0].split('data-card="1"')[1])
                for _, (w, h) in pages:
                    self.assertEqual(w, 1000)
                    self.assertLessEqual(h, brief_card.PAGE_MAX_CSS_HEIGHT * 2)

    def test_tall_cards_split_below_four_per_page(self) -> None:
        calls: list = []
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "brief.png")
            pages = brief_card.render_png_pages(_brief(cards=_cards(4)), out, run=_paging_run(500, calls))
            self.assertEqual([p.name for p, _ in pages], ["brief_p1.png", "brief_p2.png"])

    def test_stale_pages_removed_only_after_success(self) -> None:
        calls: list = []
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "brief.png")
            for stale in ("brief.png", "brief_p3.png", "brief_p4.png"):
                Path(tmp, stale).write_bytes(b"stale")
            Path(tmp, "other.png").write_bytes(b"keep")
            brief_card.render_png_pages(_brief(cards=_cards(5)), out, run=_paging_run(300, calls))
            self.assertEqual(sorted(os.listdir(tmp)), ["brief_p1.png", "brief_p2.png", "other.png"])

    def test_failed_page_leaves_previous_outputs_and_no_temp(self) -> None:
        good = _paging_run(300, [])
        shots = []

        def flaky(cmd, **kwargs):
            if "--dump-dom" not in cmd:
                shots.append(cmd)
                if len(shots) == 2:  # second page comes out the wrong size
                    shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
                    Path(shot).write_bytes(_fake_png(1000, 10))
                    return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            return good(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "brief.png")
            Path(out).write_bytes(b"previous")
            with self.assertRaises(RuntimeError):
                brief_card.render_png_pages(_brief(cards=_cards(5)), out, run=flaky)
            self.assertEqual(os.listdir(tmp), ["brief.png"])
            self.assertEqual(Path(out).read_bytes(), b"previous")


    def test_eixl_mechanical_enforcement(self) -> None:
        valid_5 = _brief(cards=[{
            "score": 5,
            "eixl": {"E": 3, "I": 3, "X": 3, "L": 3},
            "cap": None,
            "title": "真 5 分拐点",
            "brief": "核心事实",
            "thesis": "反散户研判",
            "advice": "操作建议",
        }])
        brief_card.validate_brief(valid_5)
        frag = brief_card.render_fragment(valid_5)
        self.assertIn("5分", frag)
        self.assertNotIn("E3·I3·X3·L3", frag)

        # Score inflation: I=1 cannot get score=4 or 5
        inflated = _brief(cards=[{
            "score": 5,
            "eixl": {"E": 3, "I": 1, "X": 3, "L": 2},
            "title": "59亿已被接盘小银行",
            "brief": "已被接盘",
        }])
        with self.assertRaises(ValueError):
            brief_card.validate_brief(inflated)

        # Cap enforcement: cap=3 cannot get score=4 even if E/I/X/L >= 2
        capped = _brief(cards=[{
            "score": 4,
            "eixl": {"E": 2, "I": 2, "X": 2, "L": 2},
            "cap": 3,
            "title": "缺当前可靠报价",
            "brief": "休市无法证明未定价",
        }])
        with self.assertRaises(ValueError):
            brief_card.validate_brief(capped)

    def test_build_qq_payload_formats_multi_page_images(self) -> None:
        brief = _brief()
        pages = [
            (Path("/tmp/a_p1.png"), (1000, 1200)),
            (Path("/tmp/a_p2.png"), (1000, 900)),
        ]
        payload = brief_card.build_qq_payload(brief, pages, guild_id="111", channel_id="222")
        self.assertEqual(payload["guild_id"], "111")
        self.assertEqual(payload["channel_id"], "222")
        self.assertEqual(payload["feed_type"], 2)
        self.assertIn("[(0,0)](@img)", payload["markdown_content"])
        self.assertIn("[(0,1)](@img)", payload["markdown_content"])
        self.assertEqual(len(payload["file_paths"]), 2)
        self.assertEqual(payload["file_paths"][0]["width"], 1000)
        self.assertEqual(payload["file_paths"][1]["height"], 900)

    def test_cli_send_qq_skips_when_zero_cards(self) -> None:
        called = []

        def fake_run(cmd, **kwargs):
            called.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "empty.json"
            inp.write_text(json.dumps(_brief(cards=[])), encoding="utf-8")
            rc = brief_card.main(["--input", str(inp), "--send-qq"], run=fake_run)
        self.assertEqual(rc, 0)
        self.assertEqual(called, [])

    def test_cli_send_qq_publishes_rendered_png(self) -> None:
        qq_calls = []

        def fake_run(cmd, **kwargs):
            if cmd[0] == brief_card.DEFAULT_QQ_CLI:
                qq_calls.append((cmd, json.loads(kwargs["input"].decode("utf-8"))))
                body = json.dumps({"success": True, "data": {"feed_id": "feed_123"}}).encode("utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr=b"")
            if "--dump-dom" in cmd:
                dom = f'<div data-brief-height="600" data-brief-width="{brief_card.DEFAULT_WIDTH}"></div>'
                return subprocess.CompletedProcess(cmd, 0, stdout=dom.encode("utf-8"), stderr=b"")
            for arg in cmd:
                if isinstance(arg, str) and arg.startswith("--screenshot="):
                    Path(arg.split("=", 1)[1]).write_bytes(
                        _fake_png(brief_card.DEFAULT_WIDTH * brief_card.DEFAULT_SCALE, 600 * brief_card.DEFAULT_SCALE)
                    )
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "brief.json"
            png = Path(tmp) / "brief.png"
            inp.write_text(json.dumps(_brief()), encoding="utf-8")
            rc = brief_card.main(
                ["--input", str(inp), "--png-out", str(png), "--send-qq"],
                run=fake_run,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(qq_calls), 1)
        cmd, payload = qq_calls[0]
        self.assertEqual(cmd, [brief_card.DEFAULT_QQ_CLI, "feed", "publish-feed", "--yes", "--json"])
        self.assertEqual(payload["guild_id"], brief_card.DEFAULT_QQ_GUILD_ID)
        self.assertEqual(payload["channel_id"], brief_card.DEFAULT_QQ_CHANNEL_ID)
        self.assertEqual(len(payload["file_paths"]), 1)
        self.assertIn("[(0,0)](@img)", payload["markdown_content"])


if __name__ == "__main__":
    unittest.main()
