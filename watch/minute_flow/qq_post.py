"""Render minute-flow alerts as PNG cards and publish them to the QQ channel (one post per alert).

Rendering reuses the opportunity-brief Chromium screenshot path and palette so the channel stays visually consistent.
"""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
from typing import Any, Callable, Mapping

from studies.opportunity_events.brief_card import (
    AMBER, AMBER_BG, CHROMIUM_TIMEOUT, DEFAULT_CHROMIUM, DEFAULT_QQ_CHANNEL_ID, DEFAULT_QQ_CLI, DEFAULT_QQ_GUILD_ID,
    FONT_STACK, GREEN, INK, INK_2, INK_3, NAVY, PAGE_BG, QQ_TIMEOUT, RED, RULE, WRAP,
    build_measure_cmd, build_screenshot_cmd, png_size,
)

WIDTH = 500
SCALE = 2
_HEIGHT_RE = re.compile(r'data-card-height="(\d+)"')
_MEASURE = ("<script>(function(){function m(){var r=document.documentElement;"
            "r.setAttribute('data-card-height',String(Math.ceil(r.getBoundingClientRect().height)));}"
            "if(document.fonts&&document.fonts.ready){document.fonts.ready.then(m);}m();})();</script>")


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _short(symbol: str) -> str:
    return symbol.split(".", 1)[-1]


def _page(accent: str, tag: str, time_s: str, name: str, symbol: str, side_label: str, side_color: str,
          headline: str, subline: str, rows: list[tuple[str, str]], footer: str, extra_tag: str = "") -> str:
    row_html = "".join(
        f'<div style="display:flex;gap:12px;padding:9px 0;border-top:1px solid {RULE};">'
        f'<div style="flex:0 0 52px;color:{INK_3};font-size:14px;">{_e(k)}</div>'
        f'<div style="flex:1;color:{INK};font-size:15px;line-height:1.5;{WRAP}">{_e(v)}</div></div>'
        for k, v in rows)
    extra = (f'<span style="margin-left:6px;padding:2px 8px;border-radius:10px;background:{AMBER_BG};color:{AMBER};'
             f'font-size:12px;font-weight:700;">{_e(extra_tag)}</span>') if extra_tag else ""
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><style>
html,body{{margin:0;padding:0;background:{PAGE_BG};width:{WIDTH}px;font-family:{FONT_STACK};}}
</style></head><body><div style="padding:14px;">
<div style="background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 1px 3px rgba(15,35,65,.08);">
<div style="height:6px;background:{accent};"></div>
<div style="padding:14px 18px 6px;">
<div style="display:flex;align-items:center;justify-content:space-between;">
<div><span style="padding:3px 10px;border-radius:10px;background:{accent};color:#fff;font-size:13px;font-weight:700;">{_e(tag)}</span>{extra}</div>
<div style="color:{INK_3};font-size:13px;">{_e(time_s)}</div></div>
<div style="display:flex;align-items:flex-end;justify-content:space-between;margin-top:12px;gap:10px;">
<div style="min-width:0;"><div style="color:{INK};font-size:24px;font-weight:800;{WRAP}">{_e(name or _short(symbol))}</div>
<div style="color:{INK_3};font-size:13px;margin-top:2px;">{_e(symbol)}</div></div>
<div style="flex:0 0 auto;padding:6px 14px;border-radius:10px;border:2px solid {side_color};color:{side_color};font-size:18px;font-weight:800;">{_e(side_label)}</div></div>
<div style="margin-top:12px;color:{INK};font-size:20px;font-weight:700;{WRAP}">{_e(headline)}</div>
<div style="margin-top:2px;color:{INK_2};font-size:14px;{WRAP}">{_e(subline)}</div>
<div style="margin-top:10px;">{row_html}</div></div>
<div style="padding:8px 18px 12px;color:{INK_3};font-size:12px;border-top:1px solid {RULE};">{_e(footer)}</div>
</div></div></body></html>"""


def stock_card(t: Mapping[str, Any]) -> tuple[str, str]:
    long_ = int(t.get("direction", 0)) > 0
    color = RED if long_ else GREEN
    name = t.get("name_cn") or ""
    side = "做多" if long_ else "做空"
    rows = [("信号", t.get("signal_name_cn") or t.get("name") or t["signal_id"])]
    if t.get("expected_net_bp") is not None and t.get("hist_win_rate") is not None:
        rows.append(("历史", f"每笔约 {float(t['expected_net_bp']) / 100:+.2f}%，胜率 {float(t['hist_win_rate']):.0%}"))
    note = (t.get("horizon") or {}).get("note")
    if note:
        rows.append(("持有", note))
    title = f"{'🔴' if long_ else '🟢'} 港股{side}信号 · {name or _short(t['symbol'])} {t.get('trigger_px')}"
    page = _page(color, "港股盘中信号", str(t.get("time", ""))[5:16], name, t["symbol"], side, color,
                 f"触发价 {t.get('trigger_px')}", f"{str(t.get('time', ''))[11:16]} 触发", rows, "minute-flow · 港股盘中")
    return title, page


def option_card(ev: Mapping[str, Any], name_cn: str = "") -> tuple[str, str]:
    opt_type = str(ev.get("option_type") or "")
    sent = str(ev.get("sentiment") or "")
    side_label, side_color = {"BULLISH": ("看多", RED), "BEARISH": ("看空", GREEN)}.get(sent, ("方向不明", INK_3))
    side_cn = {"BUY": "主动买", "SELL": "主动卖"}.get(str(ev.get("side") or ""), "买卖不明")
    expiry = str(ev.get("strike_time") or "")[:10]
    if expiry[:4] == str(ev.get("time", ""))[:4]:
        expiry = expiry[5:]
    amount = f"{ev['volume']:,} 张"
    if ev.get("turnover_hkd"):
        amount += f" · {float(ev['turnover_hkd']) / 1e4:,.0f} 万港元"
    rows = [
        ("方向", f"{side_cn} {'认购' if opt_type.startswith('C') else '认沽'}"),
        ("价格", f"均价 {ev.get('price')} · IV {float(ev.get('iv') or 0):.0f}% · 正股 {ev.get('spot_px')}"),
    ]
    if ev.get("vo_ratio") is not None:
        rows.append(("量仓比", f"{ev['vo_ratio']}（距到期 {ev.get('dte')} 天）"))
    name = name_cn or _short(ev["symbol"])
    title = f"🟡 期权异动·观察 · {name} {opt_type} +{ev['volume']}张 {side_label}"
    page = _page(AMBER, "期权异动·观察", str(ev.get("time", ""))[5:16], name_cn, ev["symbol"], side_label, side_color,
                 amount, f"{opt_type} {float(ev.get('strike_price') or 0):g} · {expiry} 到期 · 虚值 {float(ev.get('otm_pct') or 0):.1f}%",
                 rows, f"来源：{ev.get('source_label_cn') or ev.get('source')}",
                 "⚡成对大宗" if ev.get("paired") else "")
    return title, page


def render_png(page: str, png_out: Path, *, chromium: str = DEFAULT_CHROMIUM,
               run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> tuple[int, int]:
    png_out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mf_card_") as work:
        profile = os.path.join(work, "profile")
        measure = Path(work, "measure.html")
        measure.write_text(page.replace("</body>", _MEASURE + "</body>"), encoding="utf-8")
        out = run(build_measure_cmd(chromium, profile, str(measure), width=WIDTH, scale=SCALE),
                  capture_output=True, timeout=CHROMIUM_TIMEOUT, check=False)
        match = _HEIGHT_RE.search(out.stdout.decode("utf-8", "replace") if isinstance(out.stdout, bytes) else str(out.stdout))
        if out.returncode != 0 or not match:
            raise RuntimeError(f"card height measurement failed (rc={out.returncode})")
        height = int(match.group(1))
        shot = Path(work, "shot.html")
        shot.write_text(page, encoding="utf-8")
        tmp = Path(work, "card.png")
        res = run(build_screenshot_cmd(chromium, profile, str(shot), str(tmp), width=WIDTH, height=height, scale=SCALE),
                  capture_output=True, timeout=CHROMIUM_TIMEOUT, check=False)
        if res.returncode != 0 or not tmp.is_file() or png_size(tmp) != (WIDTH * SCALE, height * SCALE):
            raise RuntimeError(f"card screenshot failed (rc={res.returncode})")
        os.replace(tmp, png_out)
    return WIDTH * SCALE, height * SCALE


def publish(title: str, png: Path, size: tuple[int, int], cfg: Mapping[str, Any],
            run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    payload = {
        "guild_id": str(cfg.get("guild_id") or DEFAULT_QQ_GUILD_ID),
        "channel_id": str(cfg.get("channel_id") or DEFAULT_QQ_CHANNEL_ID),
        "title": title[:60],
        "markdown_content": "[(0,0)](@img)",
        "feed_type": 2,
        "file_paths": [{"file_path": str(png.resolve()), "width": size[0], "height": size[1]}],
    }
    proc = run([str(cfg.get("cli") or DEFAULT_QQ_CLI), "feed", "publish-feed", "--yes", "--json"],
               input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
               capture_output=True, timeout=QQ_TIMEOUT, check=False)
    try:
        resp = json.loads(proc.stdout)
    except ValueError:
        resp = None
    if proc.returncode != 0 or not isinstance(resp, dict) or resp.get("success") is not True \
            or not (resp.get("data") or {}).get("feed_id"):
        raise RuntimeError(f"QQ publish failed (rc={proc.returncode})")
    return str(resp["data"]["feed_id"])


class QQPoster:
    """Single background worker: Chromium renders and QQ uploads never block the minute scan."""

    def __init__(self, cfg: Mapping[str, Any], card_dir: Path, log: Callable[[str], None]):
        self.cfg = cfg
        self.card_dir = card_dir
        self.log = log
        self.jobs: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None

    def submit(self, key: str, title: str, page: str) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self._work, name="qq-poster", daemon=True)
            self.thread.start()
        self.jobs.put((key, title, page))

    def _work(self) -> None:
        while True:
            key, title, page = self.jobs.get()
            try:
                png = self.card_dir / (re.sub(r"[^0-9A-Za-z._-]+", "_", key) + ".png")
                feed_id = publish(title, png, render_png(page, png), self.cfg)
                self.log(f"QQ_POSTED {title} feed={feed_id}")
            except Exception as exc:  # never crash the daemon on a QQ error
                self.log(f"QQ post failed: {type(exc).__name__}: {exc}")
            finally:
                self.jobs.task_done()
