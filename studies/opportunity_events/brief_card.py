"""Render an Agent-scored opportunity brief as mobile HTML / paged HiDPI PNG.

Input JSON (``--input`` or ``--stdin``)::

    {
      "slot_label": "午间快报",
      "window_label": "11-27 08:30–12:40 BJT",
      "generated_bjt": "2026-11-27 13:05",
      "is_test": false,
      "summary_line": "...",
      "cards": [
        {"score": 5, "source_tag": "国常会", "badge": "政策", "verdict": "值得观察",
         "title": "...", "brief": "...", "thesis": "...", "advice": "..."}
      ]
    }

Machine contract (``validate_brief``): ``cards`` is a list of 0..10 cards;
each ``score`` is a real ``int`` in 1..5; ``is_test`` (if present) is a real
``bool``; each card has a non-empty ``title`` and at least one of
``brief/fact/what`` or ``thesis/logic``.

All CSS is inline ``style=""`` so the same markup survives WxPusher HTML
(contentType=2); the fragment is kept under ``HTML_BUDGET_BYTES``. PNG output
uses the local headless Chromium: measure the content height, then screenshot
at exactly that height. More than ``PAGE_MAX_CARDS`` cards, or a page taller
than ``PAGE_MAX_CSS_HEIGHT``, is split into ``<stem>_p1.png``, ``_p2.png`` ...
Every PNG is written to a temp file in the target directory, size-checked,
and only then ``os.replace``-d into place.

Standard library only. Read-only research output; not a trading signal.
"""

from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CHROMIUM = "/usr/bin/chromium"
DEFAULT_QQ_CLI = "/usr/bin/tencent-channel-cli"
DEFAULT_QQ_GUILD_ID = "657716494083745765"
DEFAULT_QQ_CHANNEL_ID = "733238592"
QQ_TIMEOUT = 90.0
DEFAULT_WIDTH = 500
DEFAULT_SCALE = 2
TEST_PREFIX = "【样式测试】"
CHROMIUM_TIMEOUT = 60.0

MAX_CARDS = 10
PAGE_MAX_CARDS = 4
PAGE_MAX_CSS_HEIGHT = 1500
HTML_BUDGET_BYTES = 32 * 1024

FONT_STACK = (
    "'Noto Sans CJK SC','Noto Sans SC','Source Han Sans SC','PingFang SC',"
    "'Microsoft YaHei',sans-serif"
)
WRAP = "overflow-wrap:anywhere;word-break:break-word;"

# Palette: institutional navy/charcoal, A-share red-up / green-down.
NAVY = "#0F2341"
NAVY_SUB = "#9FB0C8"
PAGE_BG = "#EEF1F5"
CARD_BG = "#fff"
INK = "#1A1F2B"
INK_2 = "#4A5263"
INK_3 = "#8A93A3"
RULE = "#E3E7EE"
RED = "#C62828"
GREEN = "#1B7F3B"
AMBER = "#B26A00"
AMBER_BG = "#FFF6E5"
SLATE = "#5B6577"

SCORE_COLORS: dict[int, str] = {5: RED, 4: "#D9541E", 3: NAVY, 2: SLATE, 1: INK_3}

BRIEF_KEYS: tuple[str, ...] = ("brief", "fact", "what")
THESIS_KEYS: tuple[str, ...] = ("thesis", "logic")


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    return [text] if text else []


def _first_text(*values: Any) -> str:
    for v in values:
        items = _as_list(v)
        if items:
            return "；".join(items)
    return ""


def _validate_eixl(card: dict[str, Any], score: int, idx: int) -> None:
    """Mechanically enforce E/I/X/L min-gate and cap rules when provided."""
    raw_cap = card.get("cap")
    cap: int | None = None
    if raw_cap is not None:
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap not in (1, 2, 3):
            raise ValueError(
                f"cards[{idx}].cap must be null or int in 1..3, got {raw_cap!r}"
            )
        cap = raw_cap
        if score > cap:
            raise ValueError(
                f"cards[{idx}].score={score} exceeds cap={cap}; lower score to <= {cap}"
            )

    eixl = card.get("eixl")
    if eixl is None:
        return
    if not isinstance(eixl, dict):
        raise ValueError(f"cards[{idx}].eixl must be an object with E/I/X/L, got {type(eixl).__name__}")
    dims: list[int] = []
    for key in ("E", "I", "X", "L"):
        val = eixl.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 3):
            raise ValueError(
                f"cards[{idx}].eixl.{key} must be an int in 0..3, got {val!r}"
            )
        dims.append(val)
    min_dim = min(dims)
    if score == 5 and (min_dim < 3 or cap is not None):
        raise ValueError(
            f"cards[{idx}].score=5 requires E=I=X=L=3 and no cap (got {eixl}, cap={cap})"
        )
    if score == 4 and (min_dim < 2 or cap is not None):
        raise ValueError(
            f"cards[{idx}].score=4 requires min(E,I,X,L)>=2 and no cap (got {eixl}, cap={cap})"
        )


def _format_eixl_tag(card: dict[str, Any]) -> str:
    eixl = card.get("eixl")
    if not isinstance(eixl, dict):
        return ""
    if not all(k in eixl for k in ("E", "I", "X", "L")):
        return ""
    return f"E{eixl['E']}·I{eixl['I']}·X{eixl['X']}·L{eixl['L']}"


def _score(card: dict[str, Any]) -> int:
    try:
        return max(1, min(5, int(card.get("score") or 0)))
    except (TypeError, ValueError):
        return 1


# ---------------------------------------------------------------- contract


def validate_brief(brief: Any) -> list[dict[str, Any]]:
    """Enforce the machine contract; return the cards sorted by score (desc).

    Raises ``ValueError`` with a field path on the first violation.
    """
    if not isinstance(brief, dict):
        raise ValueError("brief JSON must be an object")
    if "is_test" in brief and not isinstance(brief["is_test"], bool):
        raise ValueError(f"is_test must be a JSON boolean, got {brief['is_test']!r}")
    cards = brief.get("cards")
    if not isinstance(cards, list):
        raise ValueError("cards must be a list")
    if len(cards) > MAX_CARDS:
        raise ValueError(f"cards has {len(cards)} entries; at most {MAX_CARDS} per slot")
    for i, card in enumerate(cards):
        where = f"cards[{i}]"
        if not isinstance(card, dict):
            raise ValueError(f"{where} must be an object")
        score = card.get("score")
        if isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 5:
            raise ValueError(f"{where}.score must be an int in 1..5, got {score!r}")
        _validate_eixl(card, score, i)
        title = card.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"{where}.title must be a non-empty string")
        if not _first_text(*(card.get(k) for k in BRIEF_KEYS + THESIS_KEYS)):
            raise ValueError(f"{where} needs at least one of brief/fact/what or thesis/logic")
    return sorted(cards, key=_score, reverse=True)


# ---------------------------------------------------------------- HTML


def verdict_color(verdict: str) -> tuple[str, str]:
    """Return (fg, bg) for a verdict chip."""
    v = verdict or ""
    if any(k in v for k in ("放弃", "否", "回避")):
        return SLATE, "#EEF0F3"
    if any(k in v for k in ("偏空", "看空", "风险")):
        return GREEN, "#E8F5EC"
    if any(k in v for k in ("待查", "待验证", "观望")):
        return AMBER, AMBER_BG
    if any(k in v for k in ("值得", "关注", "偏多", "观察")):
        return RED, "#FDECEC"
    return NAVY, "#E8EDF5"


def _chip(text: str, *, fg: str, bg: str, extra: str = "") -> str:
    return (
        f'<span style="{extra}background:{bg};color:{fg};font-size:11px;font-weight:700;'
        f'border-radius:3px;padding:2px 6px;">{_esc(text)}</span>'
    )


def _row(label: str, text: str, *, label_fg: str, label_bg: str, accent: str = "", box_bg: str = "") -> str:
    box = f"background:{box_bg};border-radius:5px;padding:7px 9px;border-left:3px solid {accent};" if accent else ""
    color, weight = (INK, "font-weight:600;") if accent else (INK_2, "")
    return (
        f'<div style="margin-top:7px;display:flex;align-items:flex-start;gap:8px;{box}">'
        + _chip(label, fg=label_fg, bg=label_bg, extra="flex:none;min-width:36px;text-align:center;margin-top:2px;")
        + f'<span style="flex:1;min-width:0;font-size:13.5px;line-height:1.55;color:{color};{weight}{WRAP}">'
        f"{_esc(text)}</span></div>"
    )


def render_card(card: dict[str, Any], index: int) -> str:
    score = _score(card)
    color = SCORE_COLORS.get(score, SLATE)
    source_tag = str(card.get("source_tag") or "").strip()
    verdict = str(card.get("verdict") or "").strip()

    brief_text = _first_text(*(card.get(k) for k in BRIEF_KEYS), card.get("evidence"))
    thesis = _first_text(*(card.get(k) for k in THESIS_KEYS))

    # Visual hierarchy by score tier (strictly 2 compact lines: 简介 + 研判):
    if score >= 5:
        head = '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">'
        head += _chip(f"{score}分", fg="#fff", bg=RED, extra="font-size:12px;padding:2px 7px;")
        if source_tag:
            head += f'<span style="font-size:11px;color:{INK_3};">{_esc(source_tag)}</span>'
        if verdict:
            v_fg, v_bg = verdict_color(verdict)
            head += _chip(verdict, fg=v_fg, bg=v_bg, extra="margin-left:auto;font-size:11.5px;")
        head += "</div>"

        parts = [
            head,
            f'<div style="margin-top:6px;font-size:17.5px;line-height:1.32;font-weight:800;color:{INK};{WRAP}">'
            f'{_esc(card.get("title"))}</div>',
        ]
        if brief_text:
            parts.append(
                f'<div style="margin-top:5px;font-size:12.5px;line-height:1.45;color:{INK_2};{WRAP}">'
                f'<b style="color:{SLATE};">简介：</b>{_esc(brief_text)}</div>'
            )
        if thesis:
            parts.append(
                f'<div style="margin-top:6px;background:#FDF2F2;border-left:3px solid {RED};'
                f'border-radius:4px;padding:6px 9px;font-size:13.5px;line-height:1.48;font-weight:700;color:{INK};{WRAP}">'
                f'<b style="color:{RED};">研判：</b>{_esc(thesis)}</div>'
            )
        return (
            f'<div data-card="1" style="background:#FFFDFD;border-radius:7px;border:1px solid #F3C6C6;'
            f'border-top:4px solid {RED};padding:10px 12px;margin:0 0 8px;">'
            + "".join(parts)
            + "</div>"
        )

    if score == 4:
        head = '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">'
        head += _chip(f"{score}分", fg="#fff", bg=color)
        if source_tag:
            head += f'<span style="font-size:11px;color:{INK_3};">{_esc(source_tag)}</span>'
        if verdict:
            v_fg, v_bg = verdict_color(verdict)
            head += _chip(verdict, fg=v_fg, bg=v_bg, extra="margin-left:auto;")
        head += "</div>"

        parts = [
            head,
            f'<div style="margin-top:5px;font-size:15px;line-height:1.34;font-weight:700;color:{INK};{WRAP}">'
            f'{_esc(card.get("title"))}</div>',
        ]
        if brief_text:
            parts.append(
                f'<div style="margin-top:4px;font-size:12px;line-height:1.44;color:{INK_2};{WRAP}">'
                f'<b style="color:{SLATE};">简介：</b>{_esc(brief_text)}</div>'
            )
        if thesis:
            parts.append(
                f'<div style="margin-top:4px;font-size:13px;line-height:1.46;font-weight:600;color:{INK};{WRAP}">'
                f'<b style="color:{NAVY};">研判：</b>{_esc(thesis)}</div>'
            )
        return (
            f'<div data-card="1" style="background:{CARD_BG};border-radius:6px;border-left:3px solid {color};'
            f'padding:9px 11px;margin:0 0 7px;">'
            + "".join(parts)
            + "</div>"
        )

    # Compact tier for <= 3
    head = '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">'
    head += _chip(f"{score}分", fg="#fff", bg=SLATE, extra="font-size:10.5px;padding:1px 5px;")
    if source_tag:
        head += f'<span style="font-size:10.5px;color:{INK_3};">{_esc(source_tag)}</span>'
    if verdict:
        head += f'<span style="margin-left:auto;font-size:10.5px;font-weight:600;color:{SLATE};">{_esc(verdict)}</span>'
    head += "</div>"

    parts = [
        head,
        f'<div style="margin-top:3px;font-size:13.5px;line-height:1.32;font-weight:700;color:{INK_2};{WRAP}">'
        f'{_esc(card.get("title"))}</div>',
    ]
    compact_body = " ".join(
        p for p in (
            f"简介：{brief_text}" if brief_text else "",
            f"研判：{thesis}" if thesis else "",
        ) if p
    )
    if compact_body:
        parts.append(
            f'<div style="margin-top:3px;font-size:12px;line-height:1.42;color:{INK_3};{WRAP}">'
            f"{_esc(compact_body)}</div>"
        )
    return (
        f'<div data-card="1" style="background:#F8F9FB;border-radius:5px;border-left:2px solid #CBD2DF;'
        f'padding:7px 10px;margin:0 0 6px;">'
        + "".join(parts)
        + "</div>"
    )


def render_fragment(brief: dict[str, Any]) -> str:
    """Render the brief as one self-contained, inline-styled ``<div>``.

    Paging keys set by ``render_png_pages`` (private, never in input JSON):
    ``_page_label`` ("第 1/2 页"), ``_total_cards``, ``_index_offset`` and
    ``_hide_summary``.
    """
    is_test = brief.get("is_test") is True
    slot = str(brief.get("slot_label") or "机会研究简报")
    window_label = str(brief.get("window_label") or "").strip()
    cards = [c for c in brief.get("cards") or [] if isinstance(c, dict)]
    cards.sort(key=_score, reverse=True)
    total = int(brief.get("_total_cards") or len(cards))
    page_label = str(brief.get("_page_label") or "")
    offset = int(brief.get("_index_offset") or 0)

    test_tag = ""
    if is_test:
        test_tag = _chip("样式测试", fg="#fff", bg=AMBER, extra="margin-left:8px;vertical-align:2px;")
    time_meta = window_label or f'{brief.get("generated_bjt") or ""} BJT'
    right = f"{page_label} · 共 {total} 条" if page_label else f"共 {total} 条"
    header = (
        f'<div style="background:{NAVY};padding:14px 16px 12px;">'
        f'<div style="font-size:18.5px;font-weight:700;color:#fff;line-height:1.3;{WRAP}">'
        f"{_esc(slot)}{test_tag}</div>"
        f'<div style="margin-top:5px;display:flex;gap:8px;font-size:12px;color:{NAVY_SUB};">'
        f'<span style="min-width:0;{WRAP}">{_esc(time_meta)}</span>'
        f'<span style="margin-left:auto;flex:none;">{_esc(right)}</span></div>'
        f"</div>"
    )
    summary = ""
    if brief.get("summary_line") and not brief.get("_hide_summary"):
        summary = (
            f'<div style="background:#fff;border-bottom:1px solid {RULE};'
            f'border-left:4px solid {RED};padding:11px 14px;'
            f'font-size:14.5px;line-height:1.55;color:{INK};font-weight:700;{WRAP}">'
            f'{_esc(brief.get("summary_line"))}</div>'
        )
    body = "".join(render_card(c, offset + i) for i, c in enumerate(cards, start=1))
    if not cards:
        body = (
            f'<div style="background:#fff;border-radius:8px;padding:18px;font-size:14px;'
            f'color:{INK_2};text-align:center;">本时段无达到门槛的高价值线索</div>'
        )
    return (
        f'<div style="font-family:{FONT_STACK};background:{PAGE_BG};color:{INK};{WRAP}'
        f'max-width:{DEFAULT_WIDTH}px;margin:0 auto;-webkit-text-size-adjust:100%;">'
        f"{header}{summary}"
        f'<div style="padding:11px 10px 4px;">{body}</div>'
        f"</div>"
    )


def render_html(brief: dict[str, Any], *, extra_script: str = "") -> str:
    """Full HTML document for file / Chromium output."""
    title = _esc(brief.get("slot_label") or "机会研究简报")
    if brief.get("is_test") is True:
        title = TEST_PREFIX + title
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN" style="margin:0;padding:0;background:' + PAGE_BG + ';">'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title></head>"
        '<body style="margin:0;padding:0;background:' + PAGE_BG + ';">'
        + render_fragment(brief)
        + extra_script
        + "</body></html>\n"
    )


def build_summary(brief: dict[str, Any], *, max_len: int = 60) -> str:
    """WeChat preview summary; ``is_test`` always gets the 【样式测试】 prefix."""
    base = str(brief.get("summary") or "").strip()
    if not base:
        slot = str(brief.get("slot_label") or "机会研究简报").strip()
        base = f"📊{slot}" if "简报" in slot else f"📊【机会简报】{slot}"
        cards = [c for c in brief.get("cards") or [] if isinstance(c, dict)]
        if cards:
            top = max(cards, key=_score)
            base += f" {_score(top)}分 {str(top.get('title') or '').strip()}"
    if brief.get("is_test") is True and TEST_PREFIX not in base:
        base = TEST_PREFIX + base
    if len(base) > max_len:
        base = base[: max_len - 1] + "…"
    return base


# ---------------------------------------------------------------- PNG

_MEASURE_SCRIPT = (
    "<script>(function(){function m(){var r=document.documentElement;"
    "var h=Math.ceil(r.getBoundingClientRect().height);"
    "r.setAttribute('data-brief-height',String(h));"
    "r.setAttribute('data-brief-width',String(window.innerWidth));}"
    "if(document.fonts&&document.fonts.ready){document.fonts.ready.then(m);}m();})();</script>"
)
_HEIGHT_RE = re.compile(r'data-brief-height="(\d+)"')
_WIDTH_RE = re.compile(r'data-brief-width="(\d+)"')


def chromium_base_args(chromium: str, user_data_dir: str, width: int, height: int, scale: int) -> list[str]:
    return [
        chromium,
        "--headless",
        "--no-sandbox",
        "--disable-gpu",
        f"--force-device-scale-factor={scale}",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--mute-audio",
        f"--user-data-dir={user_data_dir}",
        f"--window-size={width},{height}",
    ]


def build_measure_cmd(chromium: str, user_data_dir: str, html_path: str, *, width: int, scale: int) -> list[str]:
    return chromium_base_args(chromium, user_data_dir, width, 800, scale) + [
        "--virtual-time-budget=3000",
        "--dump-dom",
        Path(html_path).resolve().as_uri(),
    ]


def build_screenshot_cmd(
    chromium: str, user_data_dir: str, html_path: str, png_path: str, *, width: int, height: int, scale: int
) -> list[str]:
    return chromium_base_args(chromium, user_data_dir, width, height, scale) + [
        "--virtual-time-budget=3000",
        f"--screenshot={Path(png_path).resolve()}",
        Path(html_path).resolve().as_uri(),
    ]


def png_size(path: str | Path) -> tuple[int, int]:
    with open(path, "rb") as fh:
        head = fh.read(24)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"not a PNG file: {path}")
    return struct.unpack(">II", head[16:24])


Runner = Callable[..., subprocess.CompletedProcess]


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _measure_height(brief: dict[str, Any], workdir: str, *, chromium: str, width: int, scale: int, run: Runner) -> int:
    fd, measure_html = tempfile.mkstemp(dir=workdir, prefix="measure_", suffix=".html")
    os.close(fd)
    Path(measure_html).write_text(render_html(brief, extra_script=_MEASURE_SCRIPT), encoding="utf-8")
    measured = run(
        build_measure_cmd(chromium, os.path.join(workdir, "profile"), measure_html, width=width, scale=scale),
        capture_output=True,
        timeout=CHROMIUM_TIMEOUT,
        check=False,
    )
    dom = _text(measured.stdout)
    match = _HEIGHT_RE.search(dom)
    if measured.returncode != 0 or not match:
        raise RuntimeError(
            f"chromium height measurement failed (rc={measured.returncode}): {_text(measured.stderr)[-400:]}"
        )
    w_match = _WIDTH_RE.search(dom)
    if w_match and int(w_match.group(1)) != width:
        raise RuntimeError(
            f"chromium viewport width {w_match.group(1)}px != requested {width}px; layout would be wrong"
        )
    return max(1, int(match.group(1)))


def _shoot_to_temp(
    brief: dict[str, Any], final_path: Path, workdir: str, *, height: int, chromium: str, width: int, scale: int, run: Runner
) -> tuple[Path, tuple[int, int]]:
    """Screenshot into a temp file next to ``final_path``; return (temp, size) after size check.

    On any failure the temp file is removed and ``final_path`` is untouched.
    """
    final_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(final_path.parent), prefix=f".{final_path.stem}.", suffix=".tmp.png")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.unlink()  # Chromium must create it; an empty leftover must not pass as output.
        fd, shot_html = tempfile.mkstemp(dir=workdir, prefix="shot_", suffix=".html")
        os.close(fd)
        Path(shot_html).write_text(render_html(brief), encoding="utf-8")
        shot = run(
            build_screenshot_cmd(chromium, os.path.join(workdir, "profile"), shot_html, str(tmp),
                                 width=width, height=height, scale=scale),
            capture_output=True,
            timeout=CHROMIUM_TIMEOUT,
            check=False,
        )
        if shot.returncode != 0 or not tmp.is_file():
            raise RuntimeError(f"chromium screenshot failed (rc={shot.returncode}): {_text(shot.stderr)[-400:]}")
        size = png_size(tmp)
        expected = (width * scale, height * scale)
        if size != expected:
            raise RuntimeError(f"PNG size {size} != expected {expected} (blank or cropped bottom)")
        return tmp, size
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def render_png(
    brief: dict[str, Any],
    png_out: str | Path,
    *,
    chromium: str = DEFAULT_CHROMIUM,
    width: int = DEFAULT_WIDTH,
    scale: int = DEFAULT_SCALE,
    run: Runner = subprocess.run,
) -> tuple[int, int]:
    """Render ``brief`` as ONE PNG sized exactly to its content (no paging); atomic."""
    final = Path(png_out)
    with tempfile.TemporaryDirectory(prefix="brief_card_") as work:
        height = _measure_height(brief, work, chromium=chromium, width=width, scale=scale, run=run)
        tmp, size = _shoot_to_temp(brief, final, work, height=height, chromium=chromium, width=width, scale=scale, run=run)
    os.replace(tmp, final)
    return size


def plan_pages(
    cards: list[dict[str, Any]],
    measure: Callable[[list[dict[str, Any]]], int],
    *,
    max_cards: int = PAGE_MAX_CARDS,
    max_height: int = PAGE_MAX_CSS_HEIGHT,
) -> list[list[dict[str, Any]]]:
    """Split already-sorted ``cards`` into pages of <= ``max_cards`` and <= ``max_height`` CSS px.

    A page over height is halved until it fits; a single card taller than the
    limit stays on its own page (it cannot be split).
    """
    pages: list[list[dict[str, Any]]] = []

    def place(chunk: list[dict[str, Any]]) -> None:
        if len(chunk) > 1 and measure(chunk) > max_height:
            mid = (len(chunk) + 1) // 2
            place(chunk[:mid])
            place(chunk[mid:])
        else:
            pages.append(chunk)

    if not cards:
        return [[]]
    for start in range(0, len(cards), max_cards):
        place(cards[start : start + max_cards])
    return pages


def page_paths(png_out: str | Path, n_pages: int) -> list[Path]:
    base = Path(png_out)
    if n_pages <= 1:
        return [base]
    return [base.with_name(f"{base.stem}_p{i}{base.suffix or '.png'}") for i in range(1, n_pages + 1)]


def _page_brief(brief: dict[str, Any], cards: list[dict[str, Any]], *, page: int, n_pages: int,
                total: int, offset: int) -> dict[str, Any]:
    out = dict(brief, cards=list(cards), _total_cards=total, _index_offset=offset)
    if n_pages > 1:
        out["_page_label"] = f"第 {page}/{n_pages} 页"
        out["_hide_summary"] = page > 1
    return out


def _stale_pages(png_out: str | Path, keep: list[Path]) -> list[Path]:
    """Earlier outputs for the same ``png_out`` that this run did not produce."""
    base = Path(png_out)
    pat = re.compile(rf"^{re.escape(base.stem)}_p\d+{re.escape(base.suffix or '.png')}$")
    keep_set = {p.resolve() for p in keep}
    found = [base] if base.exists() else []
    if base.parent.is_dir():
        found += [p for p in base.parent.iterdir() if pat.match(p.name)]
    return sorted(p for p in found if p.resolve() not in keep_set)


def render_png_pages(
    brief: dict[str, Any],
    png_out: str | Path,
    *,
    chromium: str = DEFAULT_CHROMIUM,
    width: int = DEFAULT_WIDTH,
    scale: int = DEFAULT_SCALE,
    run: Runner = subprocess.run,
) -> list[tuple[Path, tuple[int, int]]]:
    """Render the brief as 1..N QQ-channel PNG pages; return ordered (path, size).

    1–4 cards that fit in ``PAGE_MAX_CSS_HEIGHT`` -> exactly ``png_out``.
    Otherwise ``<stem>_p1.png`` ... each with ``第 i/N 页`` in the header and
    the window label. All pages are rendered and size-checked into temp files
    first; only then are they moved into place, and stale pages from earlier
    runs of the same ``png_out`` are removed.
    """
    cards = sorted([c for c in brief.get("cards") or [] if isinstance(c, dict)], key=_score, reverse=True)
    total = len(cards)
    with tempfile.TemporaryDirectory(prefix="brief_card_") as work:
        def measure(page_cards: list[dict[str, Any]], page_brief: dict[str, Any] | None = None) -> int:
            if page_brief is None:
                page_brief = _page_brief(brief, page_cards, page=9, n_pages=9, total=total, offset=0)
            return _measure_height(page_brief, work, chromium=chromium, width=width, scale=scale, run=run)

        single = _page_brief(brief, cards, page=1, n_pages=1, total=total, offset=0)
        single_height = measure(cards, single) if total <= PAGE_MAX_CARDS else None
        if single_height is not None and (single_height <= PAGE_MAX_CSS_HEIGHT or total <= 1):
            plan: list[tuple[dict[str, Any], int | None]] = [(single, single_height)]
        else:
            groups = plan_pages(cards, measure)
            n = len(groups)
            plan = []
            offset = 0
            for i, group in enumerate(groups, start=1):
                plan.append((_page_brief(brief, group, page=i, n_pages=n, total=total, offset=offset), None))
                offset += len(group)

        targets = page_paths(png_out, len(plan))
        temps: list[tuple[Path, Path, tuple[int, int]]] = []
        try:
            for (page_brief, known_height), target in zip(plan, targets):
                height = known_height or measure(page_brief["cards"], page_brief)
                if height > PAGE_MAX_CSS_HEIGHT:
                    print(f"[brief_card] warning: {target.name} is {height}px tall (> {PAGE_MAX_CSS_HEIGHT}px; one card too long)",
                          file=sys.stderr)
                tmp, size = _shoot_to_temp(page_brief, target, work, height=height,
                                           chromium=chromium, width=width, scale=scale, run=run)
                temps.append((tmp, target, size))
        except BaseException:
            for tmp, _, _ in temps:
                tmp.unlink(missing_ok=True)
            raise
    stale = _stale_pages(png_out, targets)
    for tmp, target, _ in temps:
        os.replace(tmp, target)
    for path in stale:
        path.unlink(missing_ok=True)
        print(f"[brief_card] removed stale page {path}", file=sys.stderr)
    return [(target, size) for _, target, size in temps]


# ---------------------------------------------------------------- WxPusher


def build_send_cmd(summary: str, *, repo_root: Path = REPO_ROOT) -> list[Any]:
    """Command for scripts/wxpusher_notify.py; summary passed as UTF-8 bytes
    so a non-UTF-8 host locale cannot mangle it (the script recovers it)."""
    return [
        str(repo_root / ".venv" / "bin" / "python"),
        str(repo_root / "scripts" / "wxpusher_notify.py"),
        "--summary",
        summary.encode("utf-8"),
        "--content-type",
        "html",
        "--stdin",
    ]


def send_wxpusher(brief: dict[str, Any], *, run: Runner = subprocess.run, repo_root: Path = REPO_ROOT) -> int:
    summary = build_summary(brief)
    body = render_fragment(brief).encode("utf-8")
    if len(body) > HTML_BUDGET_BYTES:
        print(
            f"[brief_card] warning: WxPusher HTML is {len(body)} bytes > budget {HTML_BUDGET_BYTES}; "
            "shorten card text or send fewer cards",
            file=sys.stderr,
        )
    print(f"[brief_card] sending WxPusher HTML ({len(body)} bytes): {summary}", file=sys.stderr)
    proc = run(
        build_send_cmd(summary, repo_root=repo_root),
        input=body,
        capture_output=True,
        timeout=30,
        check=False,
    )
    out, err = _text(proc.stdout), _text(proc.stderr)
    if out.strip():
        print(out.strip())
    if err.strip():
        print(err.strip(), file=sys.stderr)
    return int(proc.returncode)


# ---------------------------------------------------------------- QQ Channel


def _truncate_utf16(text: str, limit: int) -> str:
    out: list[str] = []
    used = 0
    for ch in text:
        units = len(ch.encode("utf-16-le")) // 2
        if used + units > limit:
            break
        out.append(ch)
        used += units
    return "".join(out)


def build_qq_payload(
    brief: dict[str, Any],
    pages: Sequence[tuple[Path, tuple[int, int]]],
    *,
    guild_id: str = DEFAULT_QQ_GUILD_ID,
    channel_id: str = DEFAULT_QQ_CHANNEL_ID,
) -> dict[str, Any]:
    if not pages:
        raise ValueError("QQ channel post requires at least one PNG page")
    title = _truncate_utf16(build_summary(brief), 100)
    header = str(brief.get("window_label") or "").strip()
    img_tags = "\n\n".join(f"[(0,{i})](@img)" for i in range(len(pages)))
    markdown_content = f"{header}\n\n{img_tags}" if header else img_tags
    file_paths = [
        {"file_path": str(Path(path).resolve()), "width": int(w), "height": int(h)}
        for path, (w, h) in pages
    ]
    return {
        "guild_id": str(guild_id),
        "channel_id": str(channel_id),
        "title": title,
        "markdown_content": markdown_content,
        "feed_type": 2,
        "file_paths": file_paths,
    }


def send_qq_channel(
    brief: dict[str, Any],
    pages: Sequence[tuple[Path, tuple[int, int]]],
    *,
    guild_id: str = DEFAULT_QQ_GUILD_ID,
    channel_id: str = DEFAULT_QQ_CHANNEL_ID,
    qq_cli: str = DEFAULT_QQ_CLI,
    run: Runner = subprocess.run,
) -> str:
    payload = build_qq_payload(brief, pages, guild_id=guild_id, channel_id=channel_id)
    print(
        f"[brief_card] sending QQ Channel ({len(pages)} 页, channel={channel_id}): {payload['title']}",
        file=sys.stderr,
    )
    proc = run(
        [qq_cli, "feed", "publish-feed", "--yes", "--json"],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        timeout=QQ_TIMEOUT,
        check=False,
    )
    raw_out = _text(proc.stdout)
    raw_err = _text(proc.stderr)
    try:
        resp = json.loads(raw_out)
    except ValueError:
        raise RuntimeError(
            f"QQ publish invalid JSON (rc={proc.returncode}): {(raw_err or raw_out)[-300:]}"
        ) from None
    if (
        proc.returncode != 0
        or not isinstance(resp, dict)
        or resp.get("success") is not True
        or not isinstance(resp.get("data"), dict)
        or not resp["data"].get("feed_id")
    ):
        raise RuntimeError(
            f"QQ publish failed (rc={proc.returncode}): {json.dumps(resp, ensure_ascii=False)[:300]}"
        )
    return str(resp["data"]["feed_id"])


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Render an opportunity brief JSON as mobile HTML / paged PNG / WxPusher / QQ Channel.")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", help="Path to brief JSON.")
    src.add_argument("--stdin", action="store_true", help="Read brief JSON from stdin.")
    p.add_argument("--html-out", help="Write full HTML document here.")
    p.add_argument(
        "--png-out",
        help=(
            f"Render {DEFAULT_WIDTH}px @{DEFAULT_SCALE}x PNG via headless Chromium; "
            f">{PAGE_MAX_CARDS} cards or >{PAGE_MAX_CSS_HEIGHT}px auto-pages to <stem>_p1.png, _p2.png ..."
        ),
    )
    p.add_argument("--chromium", default=DEFAULT_CHROMIUM, help="Chromium binary (default: /usr/bin/chromium).")
    p.add_argument("--send-wxpusher", action="store_true", help="Send via scripts/wxpusher_notify.py as HTML (skipped when 0 cards).")
    p.add_argument("--send-qq", action="store_true", help="Publish PNG pages to QQ Channel via tencent-channel-cli (skipped when 0 cards).")
    p.add_argument("--qq-guild-id", default=os.environ.get("OPP_QQ_GUILD_ID", DEFAULT_QQ_GUILD_ID), help="QQ Channel guild ID.")
    p.add_argument("--qq-channel-id", default=os.environ.get("OPP_QQ_CHANNEL_ID", DEFAULT_QQ_CHANNEL_ID), help="QQ Channel channel ID.")
    p.add_argument("--qq-cli", default=DEFAULT_QQ_CLI, help="tencent-channel-cli binary path.")
    return p


def _read_brief(args: argparse.Namespace) -> Any:
    if args.stdin:
        buf = getattr(sys.stdin, "buffer", None)
        raw = buf.read().decode("utf-8") if buf is not None else sys.stdin.read()
    else:
        raw = Path(args.input).read_text(encoding="utf-8")
    return json.loads(raw)


def main(
    argv: Sequence[str] | None = None,
    *,
    run: Runner = subprocess.run,
    repo_root: Path = REPO_ROOT,
) -> int:
    args = build_parser().parse_args(argv)
    if not (args.html_out or args.png_out or args.send_wxpusher or args.send_qq):
        print("Error: pass at least one of --html-out / --png-out / --send-wxpusher / --send-qq.", file=sys.stderr)
        return 2
    try:
        brief = _read_brief(args)
        cards = validate_brief(brief)
    except (OSError, ValueError) as exc:
        print(f"[brief_card] invalid brief: {exc}", file=sys.stderr)
        return 2

    status: dict[str, str] = {}
    rc = 0
    rendered_pages: list[tuple[Path, tuple[int, int]]] | None = None
    png_failed = False
    if args.html_out:
        doc = render_html(brief)
        Path(args.html_out).write_text(doc, encoding="utf-8")
        status["HTML"] = "ok"
        print(f"[brief_card] HTML -> {args.html_out} ({len(doc.encode('utf-8'))} bytes)", file=sys.stderr)
    if args.png_out:
        try:
            rendered_pages = render_png_pages(brief, args.png_out, chromium=args.chromium, run=run)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            status["PNG"] = f"failed: {exc}"
            png_failed = True
            rc = 1
        else:
            status["PNG"] = f"ok ({len(rendered_pages)} 页)"
            for path, (w, h) in rendered_pages:
                print(f"[brief_card] PNG -> {path} ({w}x{h})", file=sys.stderr)
            # Ordered page list on stdout for the QQ-channel sender (prefixed: the
            # notify script's own output may share stdout).
            for path, _ in rendered_pages:
                print(f"PNG_PAGE {path}")
    if args.send_wxpusher:
        if not cards:
            status["WxPusher"] = "skipped (0 cards, silent slot)"
            print("[brief_card] 0 张卡：本时段静音，跳过微信推送。", file=sys.stderr)
        else:
            try:
                send_rc = send_wxpusher(brief, run=run, repo_root=repo_root)
            except (OSError, subprocess.SubprocessError) as exc:
                status["WxPusher"] = f"failed: {exc}"
                rc = 1
            else:
                status["WxPusher"] = "ok" if send_rc == 0 else f"failed: rc={send_rc}"
                if send_rc != 0:
                    rc = 1
    if args.send_qq:
        if not cards:
            status["QQ"] = "skipped (0 cards, silent slot)"
            print("[brief_card] 0 张卡：本时段静音，跳过 QQ 频道推送。", file=sys.stderr)
        elif png_failed:
            status["QQ"] = "skipped (PNG failed)"
            rc = 1
        else:
            try:
                if rendered_pages is not None:
                    feed_id = send_qq_channel(
                        brief,
                        rendered_pages,
                        guild_id=args.qq_guild_id,
                        channel_id=args.qq_channel_id,
                        qq_cli=args.qq_cli,
                        run=run,
                    )
                else:
                    with tempfile.TemporaryDirectory(prefix="brief_card_qq_") as tmpdir:
                        qq_pages = render_png_pages(
                            brief,
                            Path(tmpdir) / "brief.png",
                            chromium=args.chromium,
                            run=run,
                        )
                        feed_id = send_qq_channel(
                            brief,
                            qq_pages,
                            guild_id=args.qq_guild_id,
                            channel_id=args.qq_channel_id,
                            qq_cli=args.qq_cli,
                            run=run,
                        )
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
                status["QQ"] = f"failed: {exc}"
                rc = 1
            else:
                status["QQ"] = f"ok ({feed_id})"
                print(f"QQ_SENT {feed_id}")
    print("[brief_card] 汇总: " + " / ".join(f"{k}={v}" for k, v in status.items()), file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
