#!/usr/bin/env python3
"""Fetch a fixed public manager commit with its complete native version history."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

from manager_variants import MANAGERS, manager_profile
from resolve_build_sources import SUKISU_CURRENT_NAME, source_repository_url
from snapshot_ksu_source import (GitCommandError, SnapshotError, check_official_source,
                                 expected_commit, git, git_failure_category,
                                 source_identity, temporary_directory)


SEED_MARKER = 'gki-official-source-seed.json'
SEED_NAMESPACE = 'refs/gki-seed/'
# Content-addressed historical Git objects only; never used for ref/tag lookup,
# checkout, or fallback when the official Forgejo origin is unavailable.
SUKISU_HISTORICAL_SEED_URL = 'https://github.com/' + SUKISU_CURRENT_NAME + '.git'
FETCH_TIMEOUT = 600


def _public_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith('GIT_') and key not in {
                       'GH_TOKEN', 'GITHUB_TOKEN', 'SSH_ASKPASS'}}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    return environment


def _seed_repository(seed_cache: Path, variant: str) -> Path | None:
    seed_cache = Path(seed_cache).absolute()
    if any(path.is_symlink() or getattr(path, 'is_junction', lambda: False)()
           for path in (seed_cache, *seed_cache.parents)):
        raise SnapshotError('Linked official manager source seed cache is not permitted')
    seed_cache.mkdir(parents=True, exist_ok=True)
    target = seed_cache / (variant + '.git')
    identity = {'schema_version': 1, 'repository': manager_profile(variant)['repository']}
    marker = target / SEED_MARKER
    if target.is_symlink() or getattr(target, 'is_junction', lambda: False)():
        raise SnapshotError('Official manager source seed cache cannot be a link')
    if target.exists():
        valid = False
        try:
            paths = list(target.rglob('*'))
            valid = (target.is_dir() and len(paths) <= 100000
                     and not any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)() for p in paths)
                     and marker.is_file() and marker.stat().st_size <= 1024
                     and json.loads(marker.read_text(encoding='utf-8')) == identity
                     and not any((target / name).exists() for name in (
                         'shallow', 'info/grafts', 'objects/info/alternates', 'objects/info/http-alternates'))
                     and git(target, 'rev-parse', '--is-bare-repository') == 'true')
        except (OSError, ValueError, SnapshotError):
            valid = False
        if not valid:
            shutil.rmtree(target, ignore_errors=True)
    if not target.exists():
        with temporary_directory(seed_cache, '.official-seed-') as temporary:
            staged = temporary / 'repo'
            staged.mkdir()
            git(staged, 'init', '--bare', '--quiet')
            (staged / SEED_MARKER).write_text(json.dumps(identity), encoding='utf-8', newline='\n')
            staged.rename(target)
    return target


def _fetch_archive_seed(source: Path) -> None:
    command = ['git', '-C', str(source), '-c', 'core.hooksPath=',
               '-c', 'credential.helper=', '-c', 'http.extraHeader=',
               '-c', 'http.https://github.com/.extraHeader=',
               '-c', 'http.followRedirects=false', '-c', 'fetch.writeCommitGraph=false',
               '-c', 'protocol.file.allow=never', '-c', 'protocol.ext.allow=never',
               'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
               SUKISU_HISTORICAL_SEED_URL, f'+refs/heads/*:{SEED_NAMESPACE}archive/*']
    try:
        subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=180, env=_public_environment())
    except (OSError, subprocess.SubprocessError):
        pass


def seed_historical_objects(source: Path, seed_repo: Path | None, *, variant: str = 'SukiSU') -> None:
    """Preload unreferenced historical objects so Forgejo sends only new deltas."""
    has_cached = False
    if seed_repo is not None:
        try:
            if git(seed_repo, 'for-each-ref', '--count=1', SEED_NAMESPACE):
                git(source, 'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
                    str(seed_repo), f'+{SEED_NAMESPACE}*:{SEED_NAMESPACE}cache/*', timeout=180)
                has_cached = True
        except SnapshotError:
            has_cached = False
    if not has_cached and variant == 'SukiSU':
        _fetch_archive_seed(source)


def _remove_path(path: Path) -> None:
    if path.is_symlink() or not path.exists():
        return
    if path.is_dir():
        for entry in path.rglob('*'):
            if not entry.is_symlink():
                os.chmod(entry, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if entry.is_dir() else 0))
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        shutil.rmtree(path)
    else:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink(missing_ok=True)


def clear_seed_objects(source: Path) -> None:
    refs = git(source, 'for-each-ref', '--format=%(refname)', SEED_NAMESPACE.rstrip('/')).splitlines()
    for ref in refs:
        if ref.startswith(SEED_NAMESPACE):
            git(source, 'update-ref', '-d', ref)


def update_seed_repository(source: Path, seed_repo: Path | None, reference: str) -> None:
    if seed_repo is None:
        return
    try:
        git(seed_repo, 'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
            str(source), f'+{reference}:{SEED_NAMESPACE}{reference}', timeout=180)
    except SnapshotError:
        pass


def fetch_history(source: Path, reference: str) -> None:
    """A public fetch never inherits GitHub credentials or global URL rewrites."""
    environment = _public_environment()
    command = ['git', '-C', str(source), '-c', 'core.hooksPath=',
               '-c', 'credential.helper=', '-c', 'http.extraHeader=',
               '-c', 'http.followRedirects=false', '-c', 'http.version=HTTP/1.1',
               '-c', 'http.lowSpeedLimit=1024', '-c', 'http.lowSpeedTime=45',
               '-c', 'protocol.file.allow=never', '-c', 'protocol.ext.allow=never',
               'fetch', '--quiet', '--tags', '--force', '--no-recurse-submodules', 'origin', reference]
    for attempt in range(3):
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                                    errors='replace', timeout=FETCH_TIMEOUT, env=environment)
        except subprocess.TimeoutExpired:
            error = GitCommandError('fetch', timeout=FETCH_TIMEOUT)
        except OSError:
            error = GitCommandError('fetch', category='process execution failure')
        else:
            if not result.returncode:
                return
            category, status = git_failure_category(result.stderr)
            error = GitCommandError('fetch', category=category, returncode=result.returncode,
                                    http_status=status)
        if not error.transient or attempt == 2:
            raise error from None
        time.sleep(attempt + 1)


def fetch_source(output: Path, reference: str, *, variant: str = 'SukiSU',
                 seed_cache: Path | None = None) -> dict:
    reference = expected_commit(reference)
    repository = manager_profile(variant)['repository']
    url = source_repository_url(repository)
    output = Path(output).absolute()
    if output.exists() or output.is_symlink() or getattr(output, 'is_junction', lambda: False)():
        raise SnapshotError('Official manager source output already exists')
    if not output.parent.is_dir():
        raise SnapshotError('Official manager source parent directory does not exist')
    for parent in (output.parent, *output.parent.parents):
        if parent.is_symlink() or getattr(parent, 'is_junction', lambda: False)():
            raise SnapshotError('Linked official manager source directory is not permitted')
    seed_repo = _seed_repository(seed_cache, variant) if seed_cache is not None else None
    with temporary_directory(output.parent, '.official-manager-source-') as temporary:
        source = temporary / 'source'
        source.mkdir()
        git(source, 'init', '--quiet')
        git(source, 'remote', 'add', 'origin', url)
        if seed_cache is not None:
            seed_historical_objects(source, seed_repo, variant=variant)
        fetch_history(source, reference)
        if seed_cache is not None:
            clear_seed_objects(source)
        git(source, 'checkout', '--quiet', '--detach', reference)
        if seed_cache is not None:
            # Repack without -k/-A so unreachable packed archive objects are
            # actually deleted and cannot inflate Git's auto-abbrev threshold.
            git(source, 'repack', '-a', '-d', '-q', timeout=300)
            git(source, 'prune', timeout=180)
            info = source / '.git/objects/info'
            _remove_path(info / 'commit-graph')
            _remove_path(info / 'commit-graphs')
            _remove_path(source / '.git/logs/refs/gki-seed')
        check_official_source(source, variant)
        identity = source_identity(source, reference)
        git(source, 'fsck', '--connectivity-only', '--no-dangling', timeout=300)
        if seed_cache is not None:
            update_seed_repository(source, seed_repo, reference)
        if output.exists() or output.is_symlink():
            raise SnapshotError('Official manager source output appeared while fetching')
        source.rename(output)
    return identity


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=MANAGERS, default='SukiSU')
    parser.add_argument('--ref', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--seed-cache', type=Path)
    args = parser.parse_args(argv)
    try:
        identity = fetch_source(args.output, args.ref, variant=args.variant, seed_cache=args.seed_cache)
    except (SnapshotError, OSError, ValueError) as error:
        print('Official manager source fetch stopped: ' + str(error), file=sys.stderr)
        return 1
    print('Verified full official manager history: ' + str(identity['git_count']) + ' commits')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
