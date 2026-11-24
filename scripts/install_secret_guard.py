#!/usr/bin/env python3
"""Install the pinned scanner and opt this checkout into repository hooks."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

if __package__:
    from .secret_guard import VERSION, ROOT
else:
    from secret_guard import VERSION, ROOT

ARCHIVES = {
    'x86_64': ('linux_x64', '551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb'),
    'aarch64': ('linux_arm64', 'e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080'),
}


def check_hook_path(root):
    git = ['git', '-C', str(root)]
    configured = subprocess.run([*git, 'config', '--get', 'core.hooksPath'], text=True,
                                capture_output=True).stdout.strip()
    if configured:
        common = Path(subprocess.check_output([*git, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                              text=True).strip())
        managed = {(root / '.githooks').resolve()}
        if common.name == '.git':
            managed.add((common.parent / '.githooks').resolve())
        if (root / configured).resolve() not in managed:
            raise ValueError('Existing core.hooksPath must be integrated manually; nothing overwritten.')
    else:
        hooks = subprocess.check_output([*git, 'rev-parse', '--git-path', 'hooks'], text=True).strip()
        if any(p.is_file() and not p.name.endswith('.sample') for p in (root / hooks).glob('*')):
            raise ValueError('Existing Git hooks must be integrated manually; nothing overwritten.')


def configure_hooks(root):
    root = Path(root)
    check_hook_path(root)
    for name in ('pre-commit', 'pre-push'):
        (root / '.githooks' / name).chmod(0o755)
    subprocess.run(['git', '-C', str(root), 'config', '--local', 'core.hooksPath', '.githooks'], check=True)


def install():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tools-only', action='store_true')
    args = parser.parse_args()
    if platform.system() != 'Linux' or platform.machine() not in ARCHIVES:
        parser.error('The pinned installer supports Linux x86_64 and aarch64.')
    if not args.tools_only:
        try:
            check_hook_path(ROOT)
        except ValueError as error:
            parser.error(str(error))
    flavor, expected = ARCHIVES[platform.machine()]
    url = 'https://github.com/gitleaks/gitleaks/releases/download/v%s/gitleaks_%s_%s.tar.gz' % (VERSION, VERSION, flavor)
    target = Path.home() / '.local/share/opend-us-options/gitleaks' / VERSION
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='gitleaks-install-') as tmp:
        archive = Path(tmp) / 'download.tar.gz'
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=60) as response, archive.open('wb') as output:
            while block := response.read(1024 * 1024):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != expected:
            parser.error('Gitleaks archive checksum mismatch; installation stopped.')
        with tarfile.open(archive) as tar:
            member = tar.getmember('gitleaks')
            if not member.isfile():
                parser.error('Gitleaks archive has no regular binary.')
            temporary = target / ('gitleaks.tmp-%s' % os.getpid())
            with tar.extractfile(member) as source, temporary.open('wb') as output:
                shutil.copyfileobj(source, output)
            temporary.chmod(0o755)
            temporary.replace(target / 'gitleaks')
    if not args.tools_only:
        configure_hooks(ROOT)
    print('Installed Gitleaks ' + VERSION + ('; hooks enabled.' if not args.tools_only else '; hooks unchanged.'))


if __name__ == '__main__':
    install()
