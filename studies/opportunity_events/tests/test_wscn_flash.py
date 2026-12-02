from datetime import datetime
import unittest

from studies.opportunity_events import wscn_flash


def _ts_bjt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=wscn_flash.BJT).timestamp())


class TestWscnFlash(unittest.TestCase):
    def test_filters_only_score_ge_3_and_drops_digests_by_default(self) -> None:
        raw = [
            {
                "id": "101",
                "score": 1,
                "display_time": _ts_bjt(2026, 11, 27, 12, 20),
                "title": "离岸人民币日内波动",
                "content_text": "常规行情播报",
                "uri": "https://wallstreetcn.com/livenews/101",
            },
            {
                "id": "102",
                "score": 2,
                "display_time": _ts_bjt(2026, 11, 27, 12, 24),
                "title": "国常会议程",
                "content_text": "李强主持召开国务院常务会议",
                "uri": "https://wallstreetcn.com/livenews/102",
            },
            {
                "id": "103",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 27, 12, 25, 17),
                "title": "李强主持召开国务院常务会议 要求加力发挥“国家队”稳市作用",
                "content_text": "研究持续深化资本市场投融资综合改革工作",
                "uri": "https://wallstreetcn.com/livenews/103",
            },
            {
                "id": "104",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 27, 12, 35),
                "title": "早间要闻汇总",
                "content_text": "每日固定汇总",
                "uri": "https://wallstreetcn.com/livenews/104",
            },
            {
                "id": "105",
                "score": 4,
                "display_time": _ts_bjt(2026, 11, 27, 12, 26),
                "title": "极罕见最高级突发",
                "content_text": "验证 score > 3 也会保留",
                "uri": "https://wallstreetcn.com/livenews/105",
            },
            {
                "id": "103",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 27, 12, 25, 17),
                "title": "duplicate",
                "content_text": "duplicate",
                "uri": "https://wallstreetcn.com/livenews/103",
            },
        ]

        kept = wscn_flash.filter_flash_items(raw)
        self.assertEqual([x.item_id for x in kept], ["105", "103"])
        self.assertEqual(kept[0].score, 4)
        self.assertEqual(kept[1].source, "wscn")
        self.assertTrue(kept[1].intraday_policy_anomaly)
        self.assertEqual(kept[1].published_bjt, "2026-11-27 12:25:17")

        with_digests = wscn_flash.filter_flash_items(raw, include_digests=True)
        self.assertEqual([x.item_id for x in with_digests], ["104", "105", "103"])

    def test_csrc_scoring_filters_routine_futures_and_rumor_fines(self) -> None:
        raw = [
            {
                "manuscriptId": "c7673674",
                "publishedTimeStr": "2026-11-27 18:53:52",
                "title": "中国证监会传达学习贯彻国务院常务会议精神",
                "content": "抓紧研究出台增量政策",
                "url": "//www.csrc.gov.cn/csrc/c100028/c7673674/content.shtml",
            },
            {
                "manuscriptId": "c7673465",
                "publishedTimeStr": "2026-11-27 15:27:28",
                "title": "中国证监会同意瓦楞原纸期货和期权注册",
                "content": "同意上海期货交易所瓦楞原纸期货和期权注册",
                "url": "//www.csrc.gov.cn/csrc/c100028/c7673465/content.shtml",
            },
            {
                "manuscriptId": "c7673660",
                "publishedTimeStr": "2026-11-27 18:22:30",
                "title": "中国证监会严肃查处两起编造传播证券市场误导性信息案件",
                "content": "依法作出行政处罚",
                "url": "//www.csrc.gov.cn/csrc/c100028/c7673660/content.shtml",
            },
        ]
        cutoff = _ts_bjt(2026, 11, 27, 0, 0, 0)
        kept = wscn_flash.filter_csrc_items(raw, since_ts=cutoff, min_score=3)
        self.assertEqual([x.item_id for x in kept], ["c7673674"])
        self.assertEqual(kept[0].score, 3)
        self.assertEqual(kept[0].uri, "https://www.csrc.gov.cn/csrc/c100028/c7673674/content.shtml")

    def test_fed_and_overseas_scoring_drops_fluff_and_keeps_macro(self) -> None:
        fed_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Agencies announce dollar thresholds for applicability of rules</title>
            <link>https://www.federalreserve.gov/1</link>
            <pubDate>Fri, 27 Nov 2026 15:00:00 GMT</pubDate>
            <description>Annual threshold adjustment.</description>
          </item>
          <item>
            <title>Federal Reserve issues FOMC statement on monetary policy</title>
            <link>https://www.federalreserve.gov/2</link>
            <pubDate>Fri, 27 Nov 2026 19:00:00 GMT</pubDate>
            <description>The Committee decided to lower the federal funds interest rate.</description>
          </item>
        </channel></rss>"""
        fed_raw = wscn_flash.parse_rss_xml(fed_xml)
        fed_kept = wscn_flash.filter_rss_items(
            fed_raw,
            source="fed",
            scorer=lambda t, c, _r: wscn_flash.score_fed_item(t, c),
            min_score=3,
        )
        self.assertEqual([x.uri for x in fed_kept], ["https://www.federalreserve.gov/2"])
        self.assertEqual(fed_kept[0].score, 3)

        bbg_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Jailed Brazil Beach Soccer Star Drawn Into Spy Dispute</title>
            <link>https://bloomberg.com/1</link>
            <pubDate>Fri, 27 Nov 2026 22:00:00 GMT</pubDate>
            <description>Sports story.</description>
          </item>
          <item>
            <title>PODCAST: China boost lifts tech</title>
            <link>https://bloomberg.com/2</link>
            <pubDate>Fri, 27 Nov 2026 22:10:00 GMT</pubDate>
            <description>Podcast episode.</description>
          </item>
          <item>
            <title>Nvidia Blackwell Chips Turn Up at China Site Despite Export Controls</title>
            <link>https://bloomberg.com/3</link>
            <pubDate>Fri, 27 Nov 2026 22:20:00 GMT</pubDate>
            <description>US semiconductor export control probe.</description>
          </item>
        </channel></rss>"""
        bbg_raw = wscn_flash.parse_rss_xml(bbg_xml)
        bbg_kept = wscn_flash.filter_rss_items(
            bbg_raw,
            source="bloomberg",
            scorer=lambda t, c, r: wscn_flash.score_overseas_item(t, c, rank=r, max_rank=20),
            min_score=3,
        )
        self.assertEqual([x.uri for x in bbg_kept], ["https://bloomberg.com/3"])
        self.assertEqual(bbg_kept[0].score, 3)

    def test_intraday_policy_anomaly_only_during_weekday_trading_window(self) -> None:
        evening_raw = [
            {
                "id": "201",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 27, 19, 30),
                "title": "李强主持召开国务院常务会议",
                "content_text": "晚间常规播发",
            },
            {
                "id": "202",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 28, 12, 0),  # Saturday
                "title": "国务院常务会议解读",
                "content_text": "周末发布",
            },
        ]
        kept = wscn_flash.filter_flash_items(evening_raw)
        self.assertEqual(len(kept), 2)
        self.assertFalse(kept[0].intraday_policy_anomaly)
        self.assertFalse(kept[1].intraday_policy_anomaly)

    def test_fetch_stops_early_when_past_since_ts(self) -> None:
        calls: list[str] = []

        def fake_fetch(url: str, timeout: float) -> dict:
            calls.append(url)
            if "cursor=" not in url:
                return {
                    "data": {
                        "items": [{"id": "1", "score": 3, "display_time": 1000}],
                        "next_cursor": "p2",
                    }
                }
            return {
                "data": {
                    "items": [{"id": "2", "score": 3, "display_time": 500}],
                    "next_cursor": "p3",
                }
            }

        raw = wscn_flash.fetch_wscn_lives(pages=5, since_ts=900, fetch_json=fake_fetch)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(raw), 2)
        kept = wscn_flash.filter_flash_items(raw, since_ts=900)
        self.assertEqual([x.item_id for x in kept], ["1"])

    def test_format_markdown_renders_unified_scores(self) -> None:
        items = [
            wscn_flash.FlashItem(
                source="csrc",
                item_id="c7673674",
                display_time=_ts_bjt(2026, 11, 27, 18, 53, 52),
                published_bjt="2026-11-27 18:53:52",
                score=3,
                title="中国证监会传达学习贯彻国务院常务会议精神",
                content="抓紧研究出台增量政策",
                uri="https://www.csrc.gov.cn/csrc/c100028/c7673674/content.shtml",
                intraday_policy_anomaly=False,
            ),
            wscn_flash.FlashItem(
                source="wscn",
                item_id="103",
                display_time=_ts_bjt(2026, 11, 27, 12, 25, 17),
                published_bjt="2026-11-27 12:25:17",
                score=3,
                title="李强主持召开国务院常务会议",
                content="要求加力发挥“国家队”稳市作用",
                uri="https://wallstreetcn.com/livenews/103",
                intraday_policy_anomaly=True,
            ),
        ]
        text = wscn_flash.format_markdown(
            items,
            scanned_by_source={"wscn": 100, "csrc": 20},
            errors={},
            hours=24,
        )
        self.assertIn("[证监会官网 score=3]", text)
        self.assertIn("[华尔街见闻 score=3] [盘中政策异常]", text)
        self.assertIn("命中 2 条", text)

    def test_wscn_breakfast_digest_is_routine(self) -> None:
        self.assertTrue(wscn_flash.is_routine_digest("华尔街见闻早餐FM-Radio | 2026年11月27日", ""))
        raw = [
            {
                "id": "301",
                "score": 3,
                "display_time": _ts_bjt(2026, 11, 27, 7, 0),
                "title": "华尔街见闻早餐FM-Radio | 2026年11月27日",
                "content_text": "市场概述",
            }
        ]
        self.assertEqual(wscn_flash.filter_flash_items(raw), [])

    def test_overseas_url_paths_are_noise(self) -> None:
        for uri in (
            "https://www.bloomberg.com/news/videos/2026-11-27/china-stocks",
            "https://www.bloomberg.com/news/newsletters/2026-11-27/five-things",
            "https://www.bloomberg.com/news/podcasts/2026-11-27/x",
            "https://www.reuters.com/opinion/china-tariff",
            "https://www.bloomberg.com/opinion",
        ):
            self.assertTrue(wscn_flash.is_overseas_noise_url(uri), uri)
        self.assertFalse(
            wscn_flash.is_overseas_noise_url("https://www.bloomberg.com/news/articles/2026-11-27/china-tariff")
        )
        raw = [
            {
                "id": "v1",
                "title": "China Tariff Fight Escalates",
                "content": "tariff",
                "uri": "https://www.bloomberg.com/news/videos/2026-11-27/china-tariff",
                "pubDate": "Fri, 27 Nov 2026 22:00:00 GMT",
                "rank": "1",
            },
            {
                "id": "a1",
                "title": "China Tariff Fight Escalates Again",
                "content": "tariff",
                "uri": "https://www.bloomberg.com/news/articles/2026-11-27/china-tariff",
                "pubDate": "Fri, 27 Nov 2026 22:01:00 GMT",
                "rank": "2",
            },
        ]
        scorer = lambda t, c, r: wscn_flash.score_overseas_item(t, c, rank=r, max_rank=20)  # noqa: E731
        all_items = wscn_flash.filter_rss_items(raw, source="bloomberg", scorer=scorer, min_score=1)
        self.assertEqual({x.item_id: x.score for x in all_items}, {"v1": 1, "a1": 3})
        # Fed is not an overseas source: path rule does not apply
        fed = wscn_flash.normalize_rss_item(
            dict(raw[0], title="FOMC statement"), source="fed", scorer=lambda t, c, _r: 3
        )
        self.assertEqual(fed.score, 3)

    def test_csrc_ceremonial_items_score_1(self) -> None:
        self.assertEqual(wscn_flash.score_csrc_item("吴清会见美国证券交易委员会主席", "资本市场"), 1)
        self.assertEqual(wscn_flash.score_csrc_item("证监会主席出席金融街论坛并致辞", ""), 1)
        self.assertEqual(wscn_flash.score_csrc_item("证监会赴上海调研资本市场改革", ""), 1)
        self.assertEqual(wscn_flash.score_csrc_item("证监会发布并购重组新规", ""), 3)

    def test_fed_discount_rate_minutes_filtered_but_fomc_minutes_kept(self) -> None:
        self.assertEqual(
            wscn_flash.score_fed_item("Minutes of the Board's discount rate meetings on October 6", ""), 1
        )
        self.assertEqual(wscn_flash.score_fed_item("Minutes of the Federal Open Market Committee", ""), 3)
        self.assertEqual(wscn_flash.score_fed_item("Federal Reserve Board approves discount rate action", ""), 3)

    def test_ipv4_connect_timeout_capped_and_read_timeout_restored(self) -> None:
        from unittest import mock

        settimeouts: list[list] = []
        connects: list[tuple] = []

        class FakeSock:
            def __init__(self, *a):
                self.timeouts: list = []
                settimeouts.append(self.timeouts)

            def settimeout(self, t):
                self.timeouts.append(t)

            def connect(self, sa):
                connects.append(sa)
                if sa[0] == "1.1.1.1":
                    raise TimeoutError("timed out")

            def close(self):
                pass

        infos = [
            (wscn_flash.socket.AF_INET, wscn_flash.socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
            (wscn_flash.socket.AF_INET, wscn_flash.socket.SOCK_STREAM, 6, "", ("2.2.2.2", 443)),
        ]
        conn = wscn_flash._IPv4HTTPSConnection("example.gov.cn", 443, timeout=12.0)
        conn._context = mock.Mock()
        conn._context.wrap_socket.side_effect = lambda s, server_hostname: s
        with mock.patch.object(wscn_flash.socket, "getaddrinfo", return_value=infos), mock.patch.object(
            wscn_flash.socket, "socket", FakeSock
        ):
            conn.connect()
        self.assertEqual(connects, [("1.1.1.1", 443), ("2.2.2.2", 443)])
        self.assertEqual(settimeouts[0], [3.0])
        self.assertEqual(settimeouts[1], [3.0, 12.0])

        short = wscn_flash._IPv4HTTPSConnection("example.gov.cn", 443, timeout=1.5)
        self.assertEqual(short._connect_timeout(), 1.5)

    def test_for_agent_mode_keeps_raw_material_and_drops_junk(self) -> None:
        wscn_payload = {
            "data": {
                "items": [
                    {"id": "1", "score": 1, "display_time": _ts_bjt(2026, 11, 27, 12, 0), "title": "普通快讯"},
                    {"id": "2", "score": 2, "display_time": _ts_bjt(2026, 11, 27, 12, 1), "title": "重要快讯"},
                    {"id": "3", "score": 3, "display_time": _ts_bjt(2026, 11, 27, 12, 25),
                     "title": "李强主持召开国务院常务会议", "content_text": "国家队"},
                    {"id": "4", "score": 3, "display_time": _ts_bjt(2026, 11, 27, 7, 0),
                     "title": "华尔街见闻早餐FM-Radio"},
                ],
                "next_cursor": "",
            }
        }
        csrc_payload = {
            "data": {
                "results": [
                    {"manuscriptId": "c1", "publishedTimeStr": "2026-11-27 18:53:52",
                     "title": "证监会传达学习国务院常务会议精神", "content": "增量政策"},
                    {"manuscriptId": "c2", "publishedTimeStr": "2026-11-27 16:00:00",
                     "title": "证监会发布公告", "content": "一般事项"},
                    {"manuscriptId": "c3", "publishedTimeStr": "2026-11-27 15:00:00",
                     "title": "吴清会见外宾", "content": ""},
                ]
            }
        }

        def fake_json(url: str, timeout: float) -> dict:
            return csrc_payload if "csrc" in url else wscn_payload

        since = _ts_bjt(2026, 11, 27, 0, 0)
        items, scanned, errors = wscn_flash.collect_items(
            ("wscn", "csrc"), since_ts=since, for_agent=True, fetch_json=fake_json
        )
        self.assertEqual(errors, {})
        self.assertEqual(scanned, {"wscn": 4, "csrc": 3})
        self.assertEqual(sorted(x.item_id for x in items), ["2", "3", "c1", "c2"])

        default_items, _, _ = wscn_flash.collect_items(("wscn", "csrc"), since_ts=since, fetch_json=fake_json)
        self.assertEqual(sorted(x.item_id for x in default_items), ["3", "c1"])

        payload = wscn_flash.build_agent_payload(
            items, source_mode="all", hours=24, scanned_by_source=scanned, errors=errors,
            min_score=None, generated_ts=_ts_bjt(2026, 11, 27, 19, 0),
        )
        self.assertEqual(payload["mode"], "for-agent")
        self.assertEqual(payload["candidate_count"], 4)
        self.assertEqual(payload["generated_bjt"], "2026-11-27 19:00:00")
        self.assertIn("prefilter_score", payload["candidates"][0])
        self.assertNotIn("score", payload["candidates"][0])
        self.assertIn("1-5", payload["agent_instructions"])

    def test_for_agent_lifts_overseas_rank_cap(self) -> None:
        items = "".join(
            f"<item><title>China tariff story {i}</title><link>https://www.bloomberg.com/news/articles/{i}</link>"
            f"<pubDate>Fri, 27 Nov 2026 22:{i:02d}:00 GMT</pubDate></item>"
            for i in range(30)
        )
        xml = f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'.encode()
        since = _ts_bjt(2026, 11, 27, 0, 0)
        agent, _, _ = wscn_flash.collect_items(
            ("bloomberg",), since_ts=since, for_agent=True, fetch_bytes=lambda u, t: xml
        )
        default, _, _ = wscn_flash.collect_items(("bloomberg",), since_ts=since, fetch_bytes=lambda u, t: xml)
        self.assertEqual(len(default), 8)
        self.assertEqual(len(agent), wscn_flash.FOR_AGENT_MAX_OVERSEAS_ITEMS)

    def test_cli_default_min_score_stays_3(self) -> None:
        args = wscn_flash.build_parser().parse_args([])
        self.assertIsNone(args.min_score)
        self.assertFalse(args.for_agent)
        self.assertEqual(wscn_flash._source_min_score("wscn", None, False), 3)
        self.assertEqual(wscn_flash._source_min_score("wscn", 4, True), 4)


    def test_window_and_state_dedup_blocks_previous_slot_items(self) -> None:
        items = [
            wscn_flash.FlashItem(
                source="wscn",
                item_id="noon-1",
                # Inside the evening window, so only `seen` can drop it.
                display_time=_ts_bjt(2026, 11, 27, 13, 5),
                published_bjt="2026-11-27 13:05:00",
                score=3,
                title="午间国常会",
                content="",
                uri="",
                intraday_policy_anomaly=True,
            ),
            wscn_flash.FlashItem(
                source="csrc",
                item_id="eve-1",
                display_time=_ts_bjt(2026, 11, 27, 18, 53),
                published_bjt="2026-11-27 18:53:00",
                score=3,
                title="证监会传达学习",
                content="",
                uri="",
                intraday_policy_anomaly=False,
            ),
            wscn_flash.FlashItem(
                source="bloomberg",
                item_id="night-1",
                display_time=_ts_bjt(2026, 11, 28, 1, 6),
                published_bjt="2026-11-28 01:06:00",
                score=3,
                title="France Joins the Dutch",
                content="",
                uri="",
                intraday_policy_anomaly=False,
            ),
        ]
        since_ts = wscn_flash._parse_bjt_timestamp("2026-11-27 12:40")
        until_ts = wscn_flash._parse_bjt_timestamp("2026-11-27 20:00")
        eve_only = wscn_flash.apply_window_and_state(
            items,
            since_ts=since_ts,
            until_ts=until_ts,
            seen_keys={"wscn:noon-1"},
        )
        self.assertEqual([x.item_id for x in eve_only], ["eve-1"])
        # Without `seen` the same in-window item is kept: the drop above is the dedupe.
        no_seen = wscn_flash.apply_window_and_state(items, since_ts=since_ts, until_ts=until_ts)
        self.assertEqual([x.item_id for x in no_seen], ["noon-1", "eve-1"])
        # Half-open: an item exactly at until_ts is excluded, exactly at since_ts included.
        at_until = wscn_flash.apply_window_and_state(
            items, since_ts=items[0].display_time, until_ts=items[1].display_time
        )
        self.assertEqual([x.item_id for x in at_until], ["noon-1"])

    def test_polymarket_telegram_and_hn_filters(self) -> None:
        now_ts = _ts_bjt(2026, 11, 28, 12, 0)
        pm_raw = [
            {"id": "1", "slug": "lakers-vs-spurs", "question": "Lakers vs. Spurs", "volume24hr": 3_000_000, "oneDayPriceChange": -0.22},
            {"id": "2", "slug": "fed-dec-cut", "question": "Will the Fed decrease interest rates by 25 bps in December?", "volume24hr": 2_800_000, "oneDayPriceChange": 0.11, "outcomes": '["Yes","No"]', "outcomePrices": '["0.72","0.28"]'},
        ]
        pm_kept = wscn_flash.filter_polymarket_items(pm_raw, now_ts=now_ts, min_score=3)
        self.assertEqual([x.item_id for x in pm_kept], ["fed-dec-cut"])
        self.assertIn("Yes=72.0%", pm_kept[0].content)

        tg_html = (
            '<div data-post="FinancialJuice/999">'
            '<time datetime="2026-11-28T03:12:00+00:00"></time>'
            '<div class="tgme_widget_message_text">JUST IN: Fed official signals rate cut pause</div>'
            '</div>'
        )
        tg_parsed = wscn_flash.parse_telegram_channel_html(tg_html, channel="FinancialJuice")
        tg_kept = wscn_flash.filter_telegram_items(tg_parsed, min_score=3)
        self.assertEqual(len(tg_kept), 1)
        self.assertEqual(tg_kept[0].source, "telegram")
        self.assertEqual(tg_kept[0].score, 3)

        hn_hits = [
            {"objectID": "h1", "title": "Show HN: My hobby blog", "points": 160, "num_comments": 20, "created_at_i": now_ts - 600},
            {"objectID": "h2", "title": "Nvidia Blackwell architecture benchmark leak", "points": 220, "num_comments": 95, "created_at_i": now_ts - 300, "url": "https://example.com/nv"},
        ]
        hn_kept = wscn_flash.filter_hn_items(hn_hits, min_score=3)
        self.assertEqual([x.item_id for x in hn_kept], ["h2"])
        self.assertEqual(hn_kept[0].score, 3)


# ---------------------------------------------------------------- regression: state / window / sources

EMPTY_RSS = b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'
NOW = _ts_bjt(2026, 11, 28, 12, 0)
T0 = _ts_bjt(2026, 11, 28, 8, 0)


def _rss(*items: tuple[str, str, str]) -> bytes:
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link><pubDate>{pub}</pubDate></item>" for t, link, pub in items
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'.encode()


def _wscn_payload() -> dict:
    return {
        "data": {
            "items": [
                {"id": "w1", "score": 3, "display_time": _ts_bjt(2026, 11, 28, 10, 0),
                 "title": "李强主持召开国务院常务会议", "content_text": "国家队"},
            ],
            "next_cursor": "",
        }
    }


def _item(source: str, item_id: str, ts: int, *, score: int = 3, title: str = "", uri: str = "") -> "wscn_flash.FlashItem":
    return wscn_flash.FlashItem(
        source=source, item_id=item_id, display_time=ts, published_bjt="", score=score,
        title=title, content="", uri=uri, intraday_policy_anomaly=False,
    )


def _run_main(argv: list[str], **kw) -> tuple[int, str, str]:
    import contextlib
    import io

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = wscn_flash.main(argv, **kw)
    return rc, out.getvalue(), err.getvalue()


class TestStateAndCursors(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = f"{self._tmp.name}/state.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_state(self, data: dict) -> None:
        import json

        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    @staticmethod
    def _fetch_json(url: str, timeout: float):
        if "awtmt" in url:
            return _wscn_payload()
        if "csrc" in url:
            raise OSError("csrc down")
        if "polymarket" in url:
            return []
        return {"hits": []}

    @staticmethod
    def _fetch_bytes(url: str, timeout: float) -> bytes:
        if "/politics/" in url:
            raise OSError("politics feed down")
        if "t.me" in url:
            return b""
        return EMPTY_RSS

    def test_failed_source_or_channel_does_not_advance_cursor(self) -> None:
        import json

        self._write_state({"cursors": {"wscn": T0, "csrc": T0, "bloomberg": T0}, "seen": {}})
        rc, out, _ = _run_main(
            ["--state-file", self.state_path, "--json"],
            fetch_json=self._fetch_json, fetch_bytes=self._fetch_bytes, now_ts=NOW,
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertIn("csrc", payload["errors"])
        self.assertIn("bloomberg:politics", payload["errors"])
        self.assertEqual([x["item_id"] for x in payload["items"]], ["w1"])
        state = wscn_flash.load_state(self.state_path)
        self.assertEqual(state.cursors["wscn"], NOW)
        self.assertEqual(state.cursors["csrc"], T0)  # whole source failed
        self.assertEqual(state.cursors["bloomberg"], T0)  # one of six channels failed
        for src in ("fed", "reuters", "telegram", "polymarket"):
            self.assertEqual(state.cursors[src], NOW, src)
        self.assertEqual(state.seen, {"wscn:w1": NOW})

    def test_all_sources_failing_keeps_every_cursor(self) -> None:
        def boom(url: str, timeout: float):
            raise OSError("offline")

        self._write_state({"cursors": {"wscn": T0}, "seen": {"wscn:old": T0}})
        rc, _, _ = _run_main(
            ["--state-file", self.state_path, "--json"], fetch_json=boom, fetch_bytes=boom, now_ts=NOW
        )
        self.assertEqual(rc, 1)
        state = wscn_flash.load_state(self.state_path)
        self.assertEqual(state.cursors, {"wscn": T0})
        self.assertEqual(state.seen, {"wscn:old": T0})

    def test_until_bjt_replay_does_not_touch_state_file(self) -> None:
        import json

        self._write_state({"cursors": {"wscn": NOW}, "seen": {}})
        with open(self.state_path, "rb") as fh:
            before = fh.read()
        argv = ["--source", "wscn", "--since-bjt", "2026-11-28 08:00", "--until-bjt", "2026-11-28 11:00",
                "--state-file", self.state_path, "--json"]
        rc, out, err = _run_main(argv, fetch_json=self._fetch_json, now_ts=NOW)
        self.assertEqual(rc, 0)
        self.assertEqual([x["item_id"] for x in json.loads(out)["items"]], ["w1"])
        self.assertIn("neither read nor written", err)
        with open(self.state_path, "rb") as fh:
            self.assertEqual(fh.read(), before)

        # Half-open: an item exactly at --until-bjt is outside the window.
        rc, out, _ = _run_main(
            ["--source", "wscn", "--since-bjt", "2026-11-28 08:00", "--until-bjt", "2026-11-28 10:00", "--json"],
            fetch_json=self._fetch_json, now_ts=NOW,
        )
        self.assertEqual(json.loads(out)["items"], [])

        # --commit-state writes, but a past window never moves the cursor backwards.
        rc, _, _ = _run_main(argv + ["--commit-state"], fetch_json=self._fetch_json, now_ts=NOW)
        self.assertEqual(rc, 0)
        state = wscn_flash.load_state(self.state_path)
        self.assertEqual(state.cursors["wscn"], NOW)
        self.assertIn("wscn:w1", state.seen)

    def test_empty_window_errors_before_any_fetch(self) -> None:
        calls: list[str] = []

        def record(url: str, timeout: float):
            calls.append(url)
            return {}

        rc, _, err = _run_main(
            ["--since-bjt", "2026-11-28 11:00", "--until-bjt", "2026-11-28 11:00"],
            fetch_json=record, fetch_bytes=record, now_ts=NOW,
        )
        self.assertEqual(rc, 2)
        self.assertIn("empty window", err)
        self.assertEqual(calls, [])

    def test_legacy_state_is_migrated(self) -> None:
        self._write_state({"last_run_ts": T0, "seen_keys": ["wscn:1", "polymarket:fed-dec-cut"]})
        state = wscn_flash.load_state(self.state_path)
        self.assertEqual(state.cursors, {src: T0 for src in wscn_flash.ALL_SOURCES})
        self.assertEqual(state.seen, {"wscn:1": T0})

    def test_seen_eviction_is_by_last_seen_time_not_key_order(self) -> None:
        self.assertEqual(wscn_flash.trim_seen({"wscn:9": 100, "wscn:10": 200}, max_keys=1), {"wscn:10": 200})
        # "wscn:0" is newest but sorts first lexically; "wscn:2000" is oldest.
        state = wscn_flash.FlashState(seen={f"wscn:{i}": 3000 - i for i in range(2001)})
        wscn_flash.save_state(self.state_path, state)
        loaded = wscn_flash.load_state(self.state_path)
        self.assertEqual(len(loaded.seen), 2000)
        self.assertIn("wscn:0", loaded.seen)
        self.assertNotIn("wscn:2000", loaded.seen)


class TestWindowBeforeTruncate(unittest.TestCase):
    def test_rss_filters_window_and_seen_before_max_items(self) -> None:
        raw = wscn_flash.parse_rss_xml(_rss(
            ("future", "https://x.com/f1", "Sat, 28 Nov 2026 05:00:00 GMT"),  # 13:00 BJT >= until
            ("seen a1", "https://x.com/a1", "Sat, 28 Nov 2026 03:50:00 GMT"),
            ("seen a2", "https://x.com/a2", "Sat, 28 Nov 2026 03:40:00 GMT"),
            ("ok one", "https://x.com/ok1", "Sat, 28 Nov 2026 03:30:00 GMT"),
            ("ok two", "https://x.com/ok2", "Sat, 28 Nov 2026 03:20:00 GMT"),
            ("old", "https://x.com/old", "Fri, 27 Nov 2026 20:00:00 GMT"),  # 04:00 BJT < since
        ))
        kept = wscn_flash.filter_rss_items(
            raw,
            source="bloomberg",
            scorer=lambda t, c, r: 3,
            since_ts=T0,
            until_ts=NOW,
            seen_keys={"bloomberg:https://x.com/a1", "bloomberg:https://x.com/a2"},
            min_score=3,
            max_items=2,
        )
        self.assertEqual([x.uri for x in kept], ["https://x.com/ok1", "https://x.com/ok2"])

    def test_wscn_null_display_time_and_bad_payloads(self) -> None:
        def fake(url: str, timeout: float) -> dict:
            return {"data": {"items": [
                {"id": "1", "score": 3, "display_time": None},
                {"id": "2", "score": 3, "display_time": 1000},
            ], "next_cursor": ""}}

        raw = wscn_flash.fetch_wscn_lives(pages=2, since_ts=900, fetch_json=fake)
        self.assertEqual([x.item_id for x in wscn_flash.filter_flash_items(raw, since_ts=900)], ["2"])

        def bad(url: str, timeout: float):
            if "csrc" in url:
                return ["not", "an", "object"]
            return {"data": {"items": {"oops": 1}}}

        items, scanned, errors = wscn_flash.collect_items(("wscn", "csrc"), since_ts=None, fetch_json=bad)
        self.assertEqual(items, [])
        self.assertEqual(scanned, {})
        self.assertEqual(set(errors), {"wscn", "csrc"})

        def not_json(url: str, timeout: float):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

        _, _, errors = wscn_flash.collect_items(("hn",), since_ts=None, fetch_json=not_json)
        self.assertIn("hn", errors)

    def test_format_markdown_handles_empty_title_and_content(self) -> None:
        text = wscn_flash.format_markdown(
            [_item("wscn", "x", NOW)], scanned_by_source={"wscn": 1}, errors={}, hours=24
        )
        self.assertIn("（无标题）", text)

    def test_csrc_date_only_matches_by_day_not_midnight(self) -> None:
        raw = [{"manuscriptId": "d1", "publishedTimeStr": "2026-11-27",
                "title": "证监会发布并购重组新规", "content": ""}]
        evening = wscn_flash.filter_csrc_items(
            raw, since_ts=_ts_bjt(2026, 11, 27, 12, 40), until_ts=_ts_bjt(2026, 11, 27, 20, 0)
        )
        self.assertEqual([x.item_id for x in evening], ["d1"])
        self.assertTrue(evening[0].date_only)
        self.assertEqual(evening[0].published_bjt, "2026-11-27")
        next_day = wscn_flash.filter_csrc_items(raw, since_ts=_ts_bjt(2026, 11, 28, 0, 0))
        self.assertEqual(next_day, [])
        self.assertEqual(
            wscn_flash.filter_csrc_items(raw, since_ts=_ts_bjt(2026, 11, 27, 12, 40), seen_keys={"csrc:d1"}), []
        )
        self.assertIn("（仅日期）", wscn_flash.format_markdown(evening, scanned_by_source={}, errors={}, hours=24))

    def test_read_capped_limits_body(self) -> None:
        class Big:
            def read(self, n: int) -> bytes:
                return b"x" * n

        class Small:
            def read(self, n: int) -> bytes:
                return b"abc"

        with self.assertRaises(ValueError):
            wscn_flash.read_capped(Big(), limit=10)
        self.assertEqual(wscn_flash.read_capped(Small(), limit=10), b"abc")
        self.assertEqual(wscn_flash.MAX_RESPONSE_BYTES, 8 * 1024 * 1024)


class TestPolymarketSnapshots(unittest.TestCase):
    @staticmethod
    def _market(**over) -> dict:
        m = {
            "slug": "fed-dec-cut",
            "question": "Will the Fed cut rates in December?",
            "volume24hr": 500_000,
            "oneDayPriceChange": 0.09,
            "outcomes": '["No","Yes"]',
            "outcomePrices": '["0.30","0.70"]',
        }
        m.update(over)
        return m

    def test_yes_prob_matches_outcomes_and_validates(self) -> None:
        self.assertEqual(wscn_flash.polymarket_yes_prob(self._market()), 0.70)
        self.assertEqual(wscn_flash.polymarket_yes_prob(self._market(outcomes=["Yes", "No"], outcomePrices=["0.4", "0.6"])), 0.4)
        self.assertIsNone(wscn_flash.polymarket_yes_prob(self._market(outcomePrices='["0.3","1.5"]')))
        self.assertIsNone(wscn_flash.polymarket_yes_prob(self._market(outcomePrices='["0.3","NaN"]')))
        self.assertIsNone(wscn_flash.polymarket_yes_prob(self._market(outcomes=None)))
        self.assertIsNone(wscn_flash.polymarket_yes_prob(self._market(outcomes='["A","B","C"]')))

    def test_snapshot_diff_controls_retrigger(self) -> None:
        snaps: dict = {}
        first = wscn_flash.filter_polymarket_items([self._market()], now_ts=NOW, snapshots=snaps)
        self.assertEqual([x.item_id for x in first], ["fed-dec-cut"])
        self.assertIn("Yes=70.0%", first[0].content)
        self.assertEqual(snaps["fed-dec-cut"]["yes_prob"], 0.70)

        snaps = {"fed-dec-cut": {"yes_prob": 0.65, "ts": NOW - 3600}}
        quiet = wscn_flash.filter_polymarket_items([self._market(oneDayPriceChange=0.20)], now_ts=NOW, snapshots=snaps)
        self.assertEqual(quiet, [])  # only 5pp since the last snapshot, even with a big 1d change
        self.assertEqual(snaps["fed-dec-cut"]["yes_prob"], 0.65)
        quiet_agent = wscn_flash.filter_polymarket_items(
            [self._market(oneDayPriceChange=0.20, volume24hr=3_000_000)], now_ts=NOW, min_score=2, snapshots=snaps
        )
        self.assertEqual(quiet_agent, [])  # --for-agent threshold 2 must not re-emit sub-8pp moves

        snaps = {"fed-dec-cut": {"yes_prob": 0.62, "ts": NOW - 3600}}
        exact = wscn_flash.filter_polymarket_items([self._market(oneDayPriceChange=0.0)], now_ts=NOW, snapshots=snaps)
        self.assertEqual([x.item_id for x in exact], ["fed-dec-cut"])  # exactly 8pp triggers

        no_yes = wscn_flash.filter_polymarket_items(
            [self._market(slug="btc-up-down", outcomes='["Up","Down"]')], now_ts=NOW, min_score=1, snapshots={}
        )
        self.assertEqual(no_yes, [])

        snaps = {"fed-dec-cut": {"yes_prob": 0.60, "ts": NOW - 3600}}
        moved = wscn_flash.filter_polymarket_items([self._market(oneDayPriceChange=0.0)], now_ts=NOW, snapshots=snaps)
        self.assertEqual([x.item_id for x in moved], ["fed-dec-cut"])
        self.assertEqual(snaps["fed-dec-cut"], {"yes_prob": 0.70, "ts": NOW})

    def test_polymarket_never_blocked_by_seen_and_bad_payload_is_error(self) -> None:
        pm = _item("polymarket", "fed-dec-cut", NOW)
        self.assertEqual(wscn_flash.apply_window_and_state([pm], seen_keys={"polymarket:fed-dec-cut"}), [pm])
        _, scanned, errors = wscn_flash.collect_items(
            ("polymarket",), since_ts=None, fetch_json=lambda u, t: {"error": "rate limited"}
        )
        self.assertNotIn("polymarket", scanned)
        self.assertIn("polymarket", errors)


class TestChannelIsolationAndDedupe(unittest.TestCase):
    def test_one_channel_failure_keeps_other_channels(self) -> None:
        bbg_xml = _rss(("China tariff escalates", "https://www.bloomberg.com/news/articles/t1",
                        "Sat, 28 Nov 2026 02:00:00 GMT"))

        def fb(url: str, timeout: float) -> bytes:
            if "/politics/" in url or url.endswith("/WatcherGuru"):
                raise OSError("down")
            if "t.me" in url:
                ch = url.rsplit("/", 1)[-1]
                return (
                    f'<div data-post="{ch}/1"><time datetime="2026-11-28T03:12:00+00:00"></time>'
                    f'<div class="tgme_widget_message_text">JUST IN: Fed signals rate cut</div></div>'
                ).encode()
            return bbg_xml

        items, scanned, errors = wscn_flash.collect_items(
            ("bloomberg", "telegram"), since_ts=_ts_bjt(2026, 11, 28, 0, 0), fetch_bytes=fb
        )
        self.assertEqual(set(errors), {"bloomberg:politics", "telegram:WatcherGuru"})
        self.assertEqual(set(scanned), {"bloomberg", "telegram"})
        self.assertEqual(
            sorted(x.item_id for x in items),
            [
                "FinancialJuice/1",
                "Middle_East_Spectator/1",
                "https://www.bloomberg.com/news/articles/t1",
                "zaihuapd/1",
            ],
        )
        self.assertFalse(wscn_flash.source_succeeded("bloomberg", scanned, errors))
        self.assertFalse(wscn_flash.source_succeeded("telegram", scanned, errors))

    def test_mechanical_dedupe_by_url_and_title(self) -> None:
        items = [
            _item("reuters", "r1", 100, score=2, title="A", uri="https://bloomberg.com/news/articles/x/"),
            _item("bloomberg", "b1", 200, score=3, title="B", uri="https://www.bloomberg.com/news/articles/x?utm_source=tw"),
            _item("hn", "1", 300, title="Story one", uri="https://news.ycombinator.com/item?id=1"),
            _item("hn", "2", 300, title="Story two", uri="https://news.ycombinator.com/item?id=2"),
            _item("wscn", "e1", 50),
            _item("wscn", "e2", 60),
            _item("telegram", "t2", 90, title="fed cuts rates"),
            _item("fed", "f1", 80, title="Fed  Cuts Rates"),
        ]
        kept = {x.item_id for x in wscn_flash.dedupe_items(items)}
        self.assertEqual(kept, {"b1", "1", "2", "e1", "e2", "f1"})


    def test_kalshi_huggingface_and_finmind_filters(self) -> None:
        now_ts = _ts_bjt(2026, 11, 29, 12, 0)
        kal_raw = [
            {"ticker": "KXMVE-1", "title": "yes Mac Jones 200+", "mve_collection_ticker": "KXMVE", "volume_24h_fp": "100000", "last_price_dollars": "0.60", "previous_price_dollars": "0.40"},
            {"ticker": "KXFED-DEC", "title": "Will the Fed cut rates in December?", "volume_24h_fp": "120000", "last_price_dollars": "0.10", "previous_price_dollars": "0.22"},
        ]
        kal_kept = wscn_flash.filter_kalshi_items(kal_raw, now_ts=now_ts, min_score=3)
        self.assertEqual([x.item_id for x in kal_kept], ["KXFED-DEC"])

        hf_raw = [
            {"id": "org/new-ai-model", "likes": 450, "trendingScore": 300.0, "createdAt": "2026-11-29T02:00:00.000Z"},
            {"id": "org/tiny-model", "likes": 12, "trendingScore": 5.0, "createdAt": "2026-11-29T02:00:00.000Z"},
        ]
        hf_kept = wscn_flash.filter_huggingface_items(
            hf_raw, since_ts=_ts_bjt(2026, 11, 29, 0, 0), until_ts=now_ts, min_score=3
        )
        self.assertEqual([x.item_id for x in hf_kept], ["org/new-ai-model"])

        fm_raw = [
            {"stock_id": "6669", "_stock_name": "纬颖", "create_time": "2026-11-29", "revenue": 165131828000, "revenue_year": 2026, "revenue_month": 11},
            {"stock_id": "6669", "_stock_name": "纬颖", "create_time": "2026-11-06", "revenue": 150000000000, "revenue_year": 2026, "revenue_month": 10},
        ]
        fm_kept = wscn_flash.filter_finmind_items(
            fm_raw, since_ts=_ts_bjt(2026, 11, 29, 0, 0), until_ts=now_ts, min_score=3
        )
        self.assertEqual([x.item_id for x in fm_kept], ["6669_2026_11"])

    def test_semianalysis_source_runs_without_scorer_arity_error(self) -> None:
        rss = (
            b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            b"<item><title>AI Accelerator Supply Chain Deep Dive</title>"
            b"<link>https://newsletter.semianalysis.com/p/ai-supply-chain</link>"
            b"<description>CoWoS wafer allocation update.</description>"
            b"<pubDate>Sun, 29 Nov 2026 02:00:00 GMT</pubDate></item>"
            b"</channel></rss>"
        )
        items, scanned, errors = wscn_flash.collect_items(
            ("semianalysis",),
            since_ts=_ts_bjt(2026, 11, 29, 0, 0),
            until_ts=_ts_bjt(2026, 11, 29, 23, 59),
            fetch_bytes=lambda _url, _timeout: rss,
        )
        self.assertEqual(errors, {})
        self.assertEqual(scanned, {"semianalysis": 1})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "semianalysis")
        self.assertEqual(items[0].score, 3)


if __name__ == "__main__":
    unittest.main()
