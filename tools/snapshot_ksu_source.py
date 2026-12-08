#!/usr/bin/env python3
"""Freeze one full-history official SukiSU checkout for every job in a run.

Only committed Git objects and public version metadata leave the prepare job.
Git configuration, remote authentication headers and worktree files are never
copied into the bundle. A moving or rewritten upstream cannot change this run.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid

from pin_build_dependencies import (CompatibilityError, TIERS, custom_configuration, load_profile,
                                    reviewed_tree_pairs, source_policy)
from manager_variants import MANAGERS, manager_profile


REPOSITORY = "SukiSU-Ultra/SukiSU-Ultra"
BUNDLE_NAME = "SukiSU.bundle"
MANIFEST_NAME = "source.json"
MAX_BUNDLE_SIZE = 1024 * 1024 * 1024
MAX_MANIFEST_SIZE = 16 * 1024
SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
ROOT = Path(__file__).resolve().parents[1]


class SnapshotError(ValueError):
    """A snapshot cannot be proven to match the selected upstream source."""


GIT_OPERATIONS = frozenset(('add', 'bundle', 'cat-file', 'checkout', 'clone', 'config',
                            'describe', 'diff', 'fetch', 'fsck', 'init', 'log', 'ls-remote', 'prune',
                            'remote', 'repack', 'rev-list', 'rev-parse', 'show', 'status', 'tag', 'update-ref'))
GIT_FAILURE_CATEGORIES = frozenset(('GitLab server load', 'HTTP error', 'DNS resolution',
    'connection failure', 'TLS failure', 'redirect refused', 'missing remote ref',
    'authentication failure', 'network timeout', 'unclassified Git failure',
    'process execution failure'))


class GitCommandError(SnapshotError):
    """Only fixed labels and numeric status may cross the Git diagnostic boundary."""

    def __init__(self, operation, *, category='unclassified Git failure', returncode=None,
                 http_status=None, timeout=None):
        operation = operation if operation in GIT_OPERATIONS else 'command'
        category = category if category in GIT_FAILURE_CATEGORIES else 'unclassified Git failure'
        self.transient = (timeout is not None or category in {
            'GitLab server load', 'DNS resolution', 'connection failure', 'network timeout'}
            or (category == 'HTTP error' and type(http_status) is int
                and (http_status in (408, 429) or 500 <= http_status <= 599)))
        if timeout is not None:
            limit = f' after {timeout}s' if type(timeout) is int and 0 < timeout <= 86400 else ''
            message = f'Source Git {operation} could not complete (timeout{limit})'
        else:
            status = f'exit {returncode}; ' if type(returncode) is int else ''
            http = f' {http_status}' if type(http_status) is int and 100 <= http_status <= 599 else ''
            message = f'Source Git {operation} failed ({status}{category}{http})'
        self.diagnostic = message
        super().__init__(message)


def git_failure_category(stderr):
    """Classify captured stderr without returning any remote-controlled text."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    text = stderr[:65536].casefold() if isinstance(stderr, str) else ''
    if 'gitlab is currently unable to handle this request due to load' in text:
        return 'GitLab server load', None
    http = re.search(r'(?:requested url returned error:\s*|http(?: code\s*=)?\s+)([1-5][0-9]{2})\b', text)
    if http:
        return 'HTTP error', int(http.group(1))
    categories = (
        ('DNS resolution', r'could not resolve (?:host|hostname|proxy)|name or service not known|temporary failure in name resolution'),
        ('redirect refused', r'redirect|redirection'),
        ('TLS failure', r'ssl certificate|tls|ssl_connect|ssl connection|certificate verif|schannel|gnutls'),
        ('missing remote ref', r"couldn.t find remote ref|not our ref|unadvertised object|no such remote ref|remote ref does not exist"),
        ('authentication failure', r'authentication failed|could not read (?:username|password)|access denied|repository not found'),
        ('network timeout', r'timed out|timeout'),
        ('connection failure', r'failed to connect|couldn.t connect|connection refused|connection reset|could not connect|network is unreachable|remote end hung up|early eof'),
    )
    for category, pattern in categories:
        if re.search(pattern, text):
            return category, None
    return 'unclassified Git failure', None


@contextmanager
def temporary_directory(parent: Path, prefix: str):
    # mkdir's normal inherited access also works with restricted Windows
    # runners; tempfile's explicit mode 0700 can exclude their execution user.
    parent = parent.resolve(strict=True)
    directory = parent / (prefix + uuid.uuid4().hex)
    directory.mkdir()
    try:
        yield directory
    finally:
        target = directory.resolve()
        if target.parent != parent or not target.name.startswith(prefix) or directory.is_symlink():
            raise SnapshotError("Refusing cleanup outside the temporary SukiSU directory")
        def remove_readonly(function, name, error):
            Path(name).chmod(stat.S_IWRITE | stat.S_IREAD)
            function(name)
        cleanup_target = str(target)
        if os.name == 'nt' and not cleanup_target.startswith('\\\\?\\'):
            cleanup_target = ('\\\\?\\UNC\\' + cleanup_target[2:] if cleanup_target.startswith('\\\\')
                              else '\\\\?\\' + cleanup_target)
        shutil.rmtree(cleanup_target, onexc=remove_readonly)


def git(directory: Path, *arguments: str, timeout: int = 180) -> str:
    # In particular, never emit Git stderr: checkout configuration may carry
    # authentication, and remote error messages can repeat credential URLs.
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("GIT_CONFIG_") and key not in {
                       "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                       "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE"}}
    environment.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    operation = next((argument for argument in arguments if argument in GIT_OPERATIONS), 'command')
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "-c", "core.hooksPath=", "-c", "core.autocrlf=false",
             "-c", "core.longpaths=true", *arguments],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=environment,
        )
    except subprocess.TimeoutExpired:
        raise GitCommandError(operation, timeout=timeout) from None
    except OSError:
        raise GitCommandError(operation, category='process execution failure') from None
    if result.returncode:
        category, http_status = git_failure_category(result.stderr)
        raise GitCommandError(operation, returncode=result.returncode,
                              category=category, http_status=http_status)
    return result.stdout.strip()


def expected_commit(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise SnapshotError("SukiSU snapshot requires a full 40-character commit SHA")
    return value.lower()


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _same_describe_modulo_abbrev(source_description: str, exported_description: str, reference: str) -> bool:
    if source_description == exported_description:
        return True
    for pattern in (r'^(.*-[0-9]+-g)([0-9a-f]{7,40})\Z', r'^()([0-9a-f]{7,40})\Z'):
        first = re.fullmatch(pattern, source_description)
        second = re.fullmatch(pattern, exported_description)
        if first and second:
            return (first[1] == second[1]
                    and reference.startswith(first[2])
                    and reference.startswith(second[2]))
    return False


def source_identity(source: Path, reference: str) -> dict:
    if git(source, "rev-parse", "--verify", "HEAD").lower() != reference:
        raise SnapshotError("SukiSU checkout HEAD does not match the selected commit")
    if git(source, "rev-parse", "--is-shallow-repository") != "false":
        raise SnapshotError("SukiSU source history is shallow; native APK version would be incorrect")
    count = git(source, "rev-list", "--count", "HEAD")
    description = git(source, "describe", "--tags", "--always")
    tree = git(source, "rev-parse", "--verify", "HEAD^{tree}").lower()
    if not count.isdigit() or int(count) < 1 or not SHA.fullmatch(tree):
        raise SnapshotError("SukiSU source returned invalid commit history metadata")
    if (not description or len(description) > 1024
            or any(ord(character) < 32 or ord(character) == 127 for character in description)):
        raise SnapshotError("SukiSU source returned an invalid version description")
    return {"git_count": int(count), "git_describe": description, "git_tree": tree}


def check_official_source(source: Path, variant: str = 'SukiSU') -> None:
    # actions/checkout uses an authentication extraheader in .git/config. That
    # header is intentionally left local. Also reject credential-bearing URLs.
    urls = git(source, "remote", "get-url", "--all", "origin").splitlines()
    repository = manager_profile(variant)['repository']
    from resolve_build_sources import github_transport_repository, source_repository_url
    allowed = {base + name + suffix for name in (repository, github_transport_repository(repository))
               for base in ('https://github.com/', 'git@github.com:') for suffix in ('', '.git')}
    current = source_repository_url(repository)
    allowed.update((current, current.removesuffix('.git')))
    if not urls or any(url not in allowed for url in urls):
        raise SnapshotError("SukiSU source origin must be the official public repository without URL credentials")
    if git(source, "status", "--porcelain", "--untracked-files=all"):
        raise SnapshotError("SukiSU source checkout must be clean before snapshotting")


def verify_susfs_compatibility(source: Path, root: Path, tier: str, susfs: bool, bundle: Path) -> None:
    if not susfs or tier not in TIERS or custom_configuration(root):
        return
    try:
        profile = load_profile(root)
        reviewed = reviewed_tree_pairs(profile)
        policy = source_policy(profile)
    except CompatibilityError as error:
        raise SnapshotError(str(error)) from error
    reference = git(source, "rev-parse", "HEAD").lower()
    if profile.get("version") != "v2.3.0":
        raise SnapshotError("SukiSU prepare validation requires the SUSFS v2.3.0 compatibility profile")
    if reviewed or policy == "checked-patch":
        found = tuple(git(source, "rev-parse", "--verify", f"HEAD:{path}").lower()
                      for path in ("kernel", "uapi"))
        if found not in reviewed and policy != "checked-patch":
            raise SnapshotError("SukiSU kernel tree changed or its UAPI pair is unreviewed; "
                                "adapt and review the SUSFS 2.3 port before building the matrix")
    elif reference not in {commit.lower() for commit in profile["ksu_commits"]}:
        raise SnapshotError("SukiSU commit has not been reviewed for the SUSFS 2.3 port")
    # Run the complete patch and native lifecycle checks on an isolated copy.
    # The manager and the exported source always retain the original tree.
    patch = (root / "tools/patches/sukisu-susfs23.patch").resolve(strict=True)
    from apply_susfs23 import apply_reviewed_port
    with temporary_directory(source.parent, ".gki-sukisu-port-") as temporary_root:
        checked = temporary_root / "source"
        git(temporary_root, "clone", "--quiet", "--config", "core.autocrlf=false", "--no-checkout", str(bundle), str(checked))
        git(checked, "checkout", "--quiet", "--detach", reference)
        apply_reviewed_port(checked, patch, allow_variants=True)


def normalize_source_tags(source: Path, reference: str, *, variant: str, root: Path, tier: str) -> None:
    if variant == 'SukiSU' and git(source, 'tag', '--list', 'manager-ci'):
        # This moving prerelease tag can shadow the actual version in Git
        # describe. Exclude it from the isolated checkout and source bundle.
        git(source, 'update-ref', '-d', 'refs/tags/manager-ci')
    if variant == 'SukiSU' and tier == 'Stable(标准)':
        from approved_manager_builds import APPROVED_PATH, STABLE, read_approved
        if (root / APPROVED_PATH).is_file():
            stable = read_approved(root)['SukiSU'].get(STABLE)
            if stable and stable[0] == reference:
                tag = stable[1]
                if not git(source, 'tag', '--list', tag):
                    # The source was already verified with this release tag.
                    # Preserve its version in the isolated checkout and bundle.
                    git(source, 'update-ref', 'refs/tags/' + tag, reference, '0' * 40)


def snapshot_source(source: Path, output: Path, reference: str, *, root: Path = ROOT,
                    susfs: bool = False, tier: str = "Custom(自定义)", variant: str = 'SukiSU',
                    susfs_sources: dict | None = None) -> dict:
    repository = manager_profile(variant)['repository']
    reference = expected_commit(reference)
    source = source.resolve(strict=True)
    root = root.resolve(strict=True)
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise SnapshotError("SukiSU snapshot output already exists; refusing to overwrite it")
    if not output.parent.is_dir():
        raise SnapshotError("SukiSU snapshot parent directory does not exist")
    check_official_source(source, variant)
    normalize_source_tags(source, reference, variant=variant, root=root, tier=tier)
    identity = source_identity(source, reference)
    dependency_refs = []
    if susfs_sources is not None:
        from shared_susfs_source import NAMESPACE, verify_local_sources
        susfs_sources = verify_local_sources(source, susfs_sources)
        dependency_refs = [NAMESPACE + target for target in susfs_sources]
    with temporary_directory(output.parent, ".gki-snapshot-") as temporary:
        prepared = temporary / "prepared"
        prepared.mkdir()
        bundle = prepared / BUNDLE_NAME
        # Tags preserve upstream git describe/versionName. HEAD includes all
        # ancestors, preserving rev-list/versionCode even after a force push.
        git(source, "bundle", "create", str(bundle), "HEAD", "--tags", *dependency_refs, timeout=300)
        size = bundle.stat().st_size
        if not 0 < size <= MAX_BUNDLE_SIZE:
            raise SnapshotError("SukiSU source bundle exceeds the allowed size")
        if dependency_refs:
            # Extra refs/gki-susfs/* objects in source can push Git's default
            # core.abbrev=auto across a power-of-two boundary compared to the
            # clean HEAD+--tags checkout every consumer restores from the bundle.
            exported = temporary / "describe"
            git(temporary, "clone", "--quiet", "--config", "core.autocrlf=false", "--no-checkout",
                str(bundle), str(exported), timeout=300)
            git(exported, "checkout", "--quiet", "--detach", reference)
            exported_identity = source_identity(exported, reference)
            if (exported_identity["git_count"] != identity["git_count"]
                    or exported_identity["git_tree"] != identity["git_tree"]
                    or not _same_describe_modulo_abbrev(identity["git_describe"],
                                                        exported_identity["git_describe"], reference)):
                raise SnapshotError("SukiSU snapshot history or version does not match the prepared source")
            identity = exported_identity
        # BakaSU has its own native SUSFS integration. Its original source
        # must never receive the separately reviewed SukiSU-only port here.
        if variant == 'SukiSU':
            verify_susfs_compatibility(source, root, tier, susfs, bundle)
        if susfs_sources is not None:
            from susfs24_manager_preflight import verify_manager
            targets = verify_manager(source, reference, variant, susfs_sources)
            if targets:
                print(f'{variant} SUSFS v2.4.0 manager integration verified for: ' + ', '.join(targets))
        manifest = {"schema_version": 1, "repository": repository, "ref": reference,
                    "bundle_filename": BUNDLE_NAME, "bundle_size": size,
                    "bundle_sha256": file_digest(bundle), **identity}
        if susfs_sources is not None:
            manifest['susfs_sources'] = susfs_sources
        (prepared / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8", newline="\n")
        # Perform the same real restoration every consumer will perform, so a
        # prepare success proves the exported history/version is self-contained.
        from checkout_ksu_snapshot import checkout_snapshot
        checkout_snapshot(prepared, temporary / "verified", reference, variant=variant)
        if output.exists() or output.is_symlink():
            raise SnapshotError("SukiSU snapshot output appeared while preparing; refusing to overwrite it")
        prepared.rename(output)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--expected-ref", required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--susfs", required=True, choices=("true", "false"))
    parser.add_argument("--tier", required=True)
    parser.add_argument('--variant', choices=MANAGERS, default=os.environ.get('KSU_VARIANT', 'SukiSU'))
    parser.add_argument('--susfs-sources', type=Path, help='Prepared shared SUSFS target identities')
    args = parser.parse_args(argv)
    try:
        dependencies = None
        if args.susfs_sources is not None:
            from shared_susfs_source import read_json, validate_sources
            if args.susfs_sources.is_symlink() or not args.susfs_sources.is_file() or args.susfs_sources.stat().st_size > MAX_MANIFEST_SIZE:
                raise SnapshotError('Prepared shared SUSFS metadata file is missing or invalid')
            dependencies = validate_sources(read_json(args.susfs_sources.read_text(encoding='utf-8')))
        manifest = snapshot_source(args.source, args.output, args.expected_ref, root=args.root,
                                   susfs=args.susfs == "true", tier=args.tier, variant=args.variant,
                                   susfs_sources=dependencies)
    except (OSError, ValueError, UnicodeError) as error:
        print(f"::error::SukiSU source snapshot failed: {error}", file=sys.stderr)
        return 1
    print(f"{args.variant} immutable source: {manifest['ref']} ({manifest['git_count']} commits)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
