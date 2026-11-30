"""Search what the user actually said in past Claude Code sessions.

Every run first merges new human messages from ~/.claude/projects/*/*.jsonl
into an append-only archive outside git (transcripts are pruned after a few
weeks; the archive keeps them), then searches the archive.

    .venv/bin/python scripts/user_said.py 偏好 区间            # all keywords, chronological
    .venv/bin/python scripts/user_said.py 排名 top --any -c    # any keyword, with the preceding assistant reply
    .venv/bin/python scripts/user_said.py --regex '后训练|post.?train' --since 2026-11-01
"""
import argparse
import glob
import hashlib
import json
import os
import re
import sys

PROJECTS = os.path.expanduser('~/.claude/projects')
ARCHIVE = os.environ.get('USER_SAID_ARCHIVE', '/root/claude-user-messages/messages.jsonl')

# Harness blocks wrapped around a real message; the remainder is still the user's text.
STRIP = re.compile(r'<(system-reminder|ide_opened_file|ide_selection|local-command-caveat|local-command-stdout|'
                   r'local-command-stderr|command-message)>.*?</\1>', re.S)
COMMAND = re.compile(r'<command-name>(.*?)</command-name>', re.S)
ARGS = re.compile(r'<command-args>(.*?)</command-args>', re.S)
NOT_HUMAN = ('This session is being continued', '[SYSTEM NOTIFICATION', '<task-notification>', '[Request interrupted',
             'Caveat: The messages below', '<agent-message', '<paseo-system', 'Reply only OK.')


def clean(text):
    command, args = COMMAND.search(text), ARGS.search(text)
    text = ARGS.sub('', COMMAND.sub('', STRIP.sub('', text))).strip()
    if command:
        text = ('%s %s' % (command.group(1).strip(), args.group(1).strip() if args else '')).strip() + \
               ('\n' + text if text else '')
    return '' if text.startswith(NOT_HUMAN) else text


def text_of(content):
    if isinstance(content, str):
        return content
    if any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in content):
        return ''
    return '\n'.join(x.get('text', '') for x in content if isinstance(x, dict) and x.get('type') == 'text')


def extract(path):
    """Human messages in one transcript, each with the assistant text just before it."""
    project = os.path.basename(os.path.dirname(path))
    rows, meta, prev = [], set(), ''
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            kind = d.get('type')
            if kind == 'assistant' and not d.get('isSidechain'):
                said = text_of(d.get('message', {}).get('content') or []).strip()
                prev = said or prev
                continue
            if kind == 'user':
                origin = (d.get('origin') or {}).get('kind')
                raw = text_of(d.get('message', {}).get('content') or '')
                if d.get('isMeta'):
                    meta.add(raw.strip())   # scheduled prompts and skill bodies
                    continue
                if d.get('isSidechain') or d.get('isCompactSummary') or (origin and origin != 'human'):
                    continue
                uid = d.get('uuid')
            elif kind == 'attachment' and (d.get('attachment') or {}).get('type') == 'queued_command':
                raw = text_of(d['attachment'].get('prompt') or '')
                uid = d['attachment'].get('source_uuid') or d.get('uuid')
            else:
                continue
            text = clean(raw)
            if text:
                rows.append(dict(ts=d.get('timestamp', ''), project=project, session=d.get('sessionId', ''),
                                 uuid=uid, text=text, raw=raw.strip(), prev=prev[-800:]))
    return [r for r in rows if r.pop('raw') not in meta]


def key(row):
    # Resumed sessions copy earlier messages; mid-turn messages appear more than once.
    return hashlib.sha1(('%s|%s' % (row['ts'][:16], row['text'])).encode()).hexdigest()


def refresh(archive=ARCHIVE, projects=PROJECTS):
    seen, rows = set(), []
    if os.path.exists(archive):
        with open(archive, encoding='utf-8') as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        seen = {r['key'] for r in rows}
    new = []
    for path in sorted(glob.glob(os.path.join(projects, '*', '*.jsonl'))):
        for row in extract(path):
            row['key'] = key(row)
            if row['key'] not in seen:
                seen.add(row['key'])
                new.append(row)
    if new:
        os.makedirs(os.path.dirname(archive), exist_ok=True)
        with open(archive, 'a', encoding='utf-8') as fh:
            for row in new:
                fh.write(json.dumps(row, ensure_ascii=False) + '\n')
    # Filters added later also apply to rows archived before them.
    return sorted((r for r in rows + new if not r['text'].startswith(NOT_HUMAN)), key=lambda r: r['ts'])


def match(row, args):
    text = row['text'].lower()
    words = [w.lower() for w in args.words]
    if words and not (any if args.any else all)(w in text for w in words):
        return False
    if args.regex and not re.search(args.regex, row['text'], re.I):
        return False
    day = row['ts'][:10]
    return (not args.since or day >= args.since) and (not args.until or day <= args.until) and \
        (not args.project or args.project in row['project'])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('words', nargs='*', help='keywords, all must appear (case-insensitive)')
    p.add_argument('--any', action='store_true', help='match any keyword instead of all')
    p.add_argument('--regex')
    p.add_argument('--since', help='YYYY-MM-DD')
    p.add_argument('--until', help='YYYY-MM-DD')
    p.add_argument('--project', help='substring of the transcript project directory')
    p.add_argument('-c', '--context', action='store_true', help='show the assistant text the user was replying to')
    p.add_argument('--limit', type=int, default=0, help='only the last N matches')
    args = p.parse_args(argv)
    rows = [r for r in refresh() if match(r, args)]
    if args.limit:
        rows = rows[-args.limit:]
    for r in rows:
        print('── %s  %s  %s' % (r['ts'][:16].replace('T', ' '), r['project'].replace('-opt-opend-us-options', '~'),
                                r['session'][:8]))
        if args.context and r['prev']:
            print('   [前文] ' + r['prev'][-400:].replace('\n', ' '))
        print(r['text'] + '\n')
    print('%d 条' % len(rows), file=sys.stderr)


if __name__ == '__main__':
    main()
