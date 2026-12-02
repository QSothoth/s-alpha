#!/usr/bin/env python3
"""Send notifications via WxPusher Simple Push (SPT) using only the stdlib.

Credentials are read from the ``CUSTODY_WXPUSHER_SPT`` environment variable or
an untracked env file outside the repository (default:
``~/.config/opend-us-options/wxpusher.env``). The SPT is never accepted as a
command-line argument and never printed in diagnostics.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SIMPLE_PUSH_URL = 'https://wxpusher.zjiecode.com/api/send/message/simple-push'
DEFAULT_ENV_FILE = Path.home() / '.config' / 'opend-us-options' / 'wxpusher.env'
CONTENT_TYPES = {'text': 1, 'html': 2, 'markdown': 3}


def _parse_env_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    for raw_line in path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].strip()
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key.strip() != 'CUSTODY_WXPUSHER_SPT':
            continue
        cleaned = value.strip().strip('"').strip("'").strip()
        if cleaned:
            return cleaned
    return None


def load_spt(env_file: Path | str | None = None) -> str | None:
    """Resolve CUSTODY_WXPUSHER_SPT from environment or private env file."""
    env_val = (os.environ.get('CUSTODY_WXPUSHER_SPT') or '').strip()
    if env_val:
        return env_val
    candidates: list[Path] = []
    if env_file is not None:
        candidates.append(Path(env_file).expanduser())
    else:
        override = (os.environ.get('WXPUSHER_ENV_FILE') or '').strip()
        if override:
            candidates.append(Path(override).expanduser())
        candidates.append(DEFAULT_ENV_FILE)
    for path in candidates:
        found = _parse_env_file(path)
        if found:
            return found
    return None


def _redact(text: str, spt: str) -> str:
    if spt and spt in text:
        return text.replace(spt, '[REDACTED_SPT]')
    return text


def send_wxpusher(
    summary: str,
    content: str,
    *,
    content_type: int | str = 3,
    spt: str | None = None,
    timeout: float = 10.0,
) -> dict:
    """Send a WxPusher simple-push message and return the parsed JSON response."""
    token = (spt if spt is not None else load_spt()) or ''
    token = token.strip()
    if not token:
        raise RuntimeError(
            'CUSTODY_WXPUSHER_SPT is not set (set env var or place it in '
            f'{DEFAULT_ENV_FILE} with chmod 600).'
        )

    if isinstance(content_type, str):
        key = content_type.strip().lower()
        if key not in CONTENT_TYPES:
            raise ValueError(f'Unsupported content_type: {content_type!r}')
        ct_code = CONTENT_TYPES[key]
    else:
        ct_code = int(content_type)
        if ct_code not in (1, 2, 3):
            raise ValueError(f'Unsupported content_type: {content_type!r}')

    payload = {
        'content': content,
        'summary': summary,
        'contentType': ct_code,
        'spt': token,
    }
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        SIMPLE_PUSH_URL,
        data=data,
        headers={'Content-Type': 'application/json; charset=utf-8'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        detail = _redact(exc.read().decode('utf-8', errors='replace'), token)
        raise RuntimeError(f'WxPusher HTTP {exc.code}: {detail}') from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f'WxPusher network error: {_redact(str(exc.reason), token)}') from None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f'WxPusher returned non-JSON response: {_redact(raw[:200], token)}') from None

    if parsed.get('code') != 1000:
        msg = _redact(str(parsed.get('msg') or parsed), token)
        raise RuntimeError(f'WxPusher rejected message (code={parsed.get("code")}): {msg}')
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Send a WxPusher notification using CUSTODY_WXPUSHER_SPT.',
    )
    parser.add_argument(
        '--summary',
        required=True,
        help='Short notification summary / title shown on WeChat preview card.',
    )
    parser.add_argument(
        '--content',
        default=None,
        help='Message body. Omit and pass --stdin to read from standard input.',
    )
    parser.add_argument(
        '--stdin',
        action='store_true',
        help='Read message body from stdin.',
    )
    parser.add_argument(
        '--content-type',
        choices=tuple(CONTENT_TYPES.keys()),
        default='markdown',
        help='Body format (default: markdown).',
    )
    parser.add_argument(
        '--timeout',
        type=float,
        default=10.0,
        help='HTTP timeout in seconds (default: 10).',
    )
    return parser


def _decode_cli_text(text: str) -> str:
    """Recover UTF-8 CLI args when the host locale is non-UTF-8 (e.g. LANG=en_US / iso8859-1)."""
    fs_enc = (sys.getfilesystemencoding() or 'utf-8').lower().replace('-', '').replace('_', '')
    if fs_enc == 'utf8':
        return text
    try:
        return os.fsencode(text).decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _read_stdin_utf8() -> str:
    """Read stdin as UTF-8 bytes regardless of host locale encoding."""
    buf = getattr(sys.stdin, 'buffer', None)
    if buf is not None:
        raw = buf.read()
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError:
            return raw.decode(sys.stdin.encoding or 'utf-8', errors='replace')
    return sys.stdin.read()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    summary = _decode_cli_text(args.summary)
    if args.stdin:
        body = _read_stdin_utf8().strip()
    elif args.content is not None:
        body = _decode_cli_text(args.content)
    else:
        body = summary
    if not body:
        print('Error: message content is empty.', file=sys.stderr)
        return 2
    try:
        result = send_wxpusher(
            summary,
            body,
            content_type=args.content_type,
            timeout=args.timeout,
        )
    except Exception as exc:  # noqa: BLE001
        print(f'Error: {exc}', file=sys.stderr)
        return 1
    print(json.dumps({'ok': True, 'code': result.get('code'), 'msg': result.get('msg')}, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
