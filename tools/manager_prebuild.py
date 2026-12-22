#!/usr/bin/env python3
"""Select immutable official manager sources to prebuild without changing source pins."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from approved_manager_builds import ChannelSources, LATEST, STABLE
from check_official_updates import UpdateError, github_lookup, write_outputs
from manager_lkm_jobs import load_ddk_matrix
from manager_variants import MANAGERS
from prebuilt_manager_history import named_artifacts, verified_artifact
from resolve_build_sources import (REPOSITORIES, SHA, NoStableRelease, SourceResolutionError,
                                   official_selection, validate_ref)
from reusable_manager_apk import recipe_hash
from sukisu_official_source import SukiSUUnavailable
from wait_manager_identity import GitHubReader, IdentityError, positive_integer


ROOT = Path(__file__).resolve().parents[1]
CHANNELS = {STABLE: '正式版', LATEST: '最新版'}
LEGACY_CHANNELS = frozenset(('SUSFS-paired-Stable(标准)', 'SUSFS-paired-Latest(最新)'))
MAX_STATE = 8192
STATE_VERSION = 3
STATE_ARTIFACT = 'gki-manager-apk-observations.json'


def slot_for(variant: str, tier: str) -> str:
    suffixes = {STABLE: '_stable', LATEST: '_latest'}
    return variant.lower() + suffixes[tier]


def source(reference: str, branch: str) -> tuple[str, str]:
    if not isinstance(reference, str) or not SHA.fullmatch(reference):
        raise ValueError('预编译 APK 需要完整的官方源码提交 SHA')
    return reference.lower(), validate_ref(branch)


def state_document(channels: ChannelSources) -> dict:
    document = {'schema_version': STATE_VERSION, 'recipe_sha256': recipe_hash(ROOT), 'channels': {
        variant: {tier: {'reference': ref, 'source_branch': branch} for tier, (ref, branch) in selected.items()
                  if tier not in LEGACY_CHANNELS}
        for variant, selected in channels.items()
    }}
    # Distinguish a cold Nova outage from a truncated six-manager record.
    if 'SukiSU' not in channels:
        document['deferred'] = ['SukiSU']
    return document


def validate_state(document: object) -> ChannelSources:
    fields = {'schema_version', 'recipe_sha256', 'channels'}
    expected = set(MANAGERS)
    if isinstance(document, dict) and document.get('deferred') == ['SukiSU']:
        fields.add('deferred')
        expected.remove('SukiSU')
    if (not isinstance(document, dict) or set(document) != fields
            or type(document['schema_version']) is not int or document['schema_version'] != STATE_VERSION
            or document['recipe_sha256'] != recipe_hash(ROOT)):
        raise ValueError('无效的管理器预编译记录')
    return validate_channels(document['channels'], expected)


def validate_channels(channels: object, expected: set[str]) -> ChannelSources:
    if not isinstance(channels, dict) or set(channels) != expected:
        raise ValueError('无效的管理器预编译记录')
    result = {}
    for variant, selected in channels.items():
        if (not isinstance(selected, dict) or LATEST not in selected
                or selected.keys() - CHANNELS.keys() - LEGACY_CHANNELS):
            raise ValueError('无效的管理器预编译版本记录')
        sources = {}
        for tier, identity in selected.items():
            # Records created by older workflows can contain fixed pairings.
            # Only their observed official channels carry over to new runs.
            if tier in LEGACY_CHANNELS:
                continue
            if not isinstance(identity, dict) or set(identity) != {'reference', 'source_branch'}:
                raise ValueError('无效的管理器预编译源码记录')
            sources[tier] = source(identity['reference'], identity['source_branch'])
        result[variant] = sources
    return result


def load_previous(path: Path) -> ChannelSources:
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_STATE:
            raise ValueError('预编译记录必须是小型普通文件')
        return validate_state(json.loads(path.read_bytes()))
    except (OSError, ValueError, SourceResolutionError):
        print('::warning::上次管理器预编译记录不可用，将重新核对当前安装包缓存', file=sys.stderr)
        return {}


def restore_previous(reader: GitHubReader, repository: str, branch: str, current_run: int) -> ChannelSources:
    try:
        for run, artifact in named_artifacts(reader, repository, branch, STATE_ARTIFACT, current_run=current_run):
            try:
                payload = verified_artifact(reader, run, artifact, limit=MAX_STATE)
                return validate_state(json.loads(payload))
            except (IdentityError, ValueError, SourceResolutionError):
                print('::warning::已归档的管理器版本记录未通过核验，将检查更早的成功记录', file=sys.stderr)
    except (IdentityError, OSError, ValueError, SourceResolutionError):
        print('::warning::无法读取归档的管理器版本记录，将重新核对当前安装包', file=sys.stderr)
    return {}


def plan(channels: ChannelSources, previous: ChannelSources, *,
         deferred: set[str] | None = None) -> tuple[dict, dict]:
    deferred = deferred or set()
    if deferred - {'SukiSU'} or set(channels) != set(MANAGERS) - deferred:
        raise ValueError('无效的管理器预编译来源或暂缓列表')
    # Retain a verified Nova pair if available. Otherwise leave it absent so
    # recovery schedules both channels without rechecking unchanged managers.
    recorded = {**channels, **{name: previous[name] for name in deferred if name in previous}}
    state = state_document(recorded)
    validate_state(state)
    rows = []
    for variant in MANAGERS:
        if variant in deferred:
            continue
        targets = {}
        for tier, label in CHANNELS.items():
            if tier not in channels[variant]:
                continue
            reference, branch = channels[variant][tier]
            # A new release tag on an already built commit can change the
            # Gradle version produced by the official Git describe logic.
            if (reference, branch) == previous.get(variant, {}).get(tier):
                continue
            row = targets.setdefault(reference, {'variant': variant, 'tier': tier,
                                                  'slot': slot_for(variant, tier), 'reference': reference,
                                                  'source_branch': branch, 'channels': []})
            row['channels'].append(label)
        for row in targets.values():
            row['channels'] = ' / '.join(row['channels'])
            rows.append(row)
    return {'include': rows}, state


def compact(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def discover_channels(*, deferred: set[str] | None = None) -> ChannelSources:
    channels = {}
    for variant in MANAGERS:
        channels[variant] = {}
        for tier, label in CHANNELS.items():
            try:
                channels[variant][tier] = github_lookup(variant + ' ' + label, official_selection,
                                                        REPOSITORIES[variant], tier, '')
            except NoStableRelease:
                if tier != STABLE:
                    raise
            except SukiSUUnavailable:
                if variant != 'SukiSU' or deferred is None:
                    raise
                # A half-read pair cannot establish a new channel or a removal.
                del channels[variant]
                deferred.add(variant)
                print('::warning::SukiSU-Nova 官方源重试后仍不可用，暂缓两个渠道的预编译，下次重新检查。', file=sys.stderr)
                break
    return channels


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='operation', required=True)
    discover = commands.add_parser('discover')
    discover.add_argument('--previous', type=Path)
    discover.add_argument('--artifact-history-branch')
    record = commands.add_parser('record')
    record.add_argument('--state-json', required=True)
    record.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.operation == 'record':
            if (len(args.state_json.encode()) > MAX_STATE or args.output.is_symlink()
                    or args.output.exists() or not args.output.parent.is_dir()):
                raise ValueError('无效的预编译记录路径或内容')
            channels = validate_state(json.loads(args.state_json))
            args.output.write_text(compact(state_document(channels)) + '\n',
                                   encoding='utf-8', newline='\n')
        else:
            deferred = set()
            selected = discover_channels(deferred=deferred)
            previous = load_previous(args.previous) if args.previous else {}
            if not previous and args.artifact_history_branch:
                repository = os.environ['GITHUB_REPOSITORY']
                run_id = positive_integer(os.environ['GITHUB_RUN_ID'], 'current run ID')
                previous = restore_previous(GitHubReader(repository), repository, args.artifact_history_branch, run_id)
            matrix, state = plan(selected, previous, deferred=deferred)
            ddk = load_ddk_matrix(ROOT)
            lkm_matrix = {'include': [{**row, **item} for row in matrix['include'] for item in ddk]}
            changed = any(previous.get(name) != tiers for name, tiers in selected.items())
            outputs = {'matrix': compact(matrix), 'state': compact(state),
                       'lkm_matrix': compact(lkm_matrix),
                       'state_changed': str(changed).lower(),
                       'pending': 'true' if matrix['include'] else 'false'}
            write_outputs(outputs)
            if not os.environ.get('GITHUB_OUTPUT'):
                print(compact(matrix))
            print(f"需预编译 {len(matrix['include'])} 组官方管理器 APK", file=sys.stderr)
    except (OSError, ValueError, SourceResolutionError, UpdateError, IdentityError) as error:
        print(f'::error::管理器 APK 预编译来源检查失败。{error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
