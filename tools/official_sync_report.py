#!/usr/bin/env python3
"""Describe the exact local official-data delta before creating its update PR.

This helper is offline by default and read-only apart from its explicitly
requested report files. An opt-in official-source observation can read native
manager version codes. Candidate observations, verified build pins and built
APKs remain separate facts; none is presented as a successful kernel build.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from check_official_updates import TARGETS, head_state, validate_snapshot
from matrix import validate_catalog
from upstream_change_details import compare_url, source_url
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
FILES = ('data/upstream-candidates.json', 'data/kernels.json', 'build-compatibility.json')
EXTRA_FILES = {'susfs_receipt': 'data/susfs-upstream-candidates.json',
               'manager_pins': 'config/manager-susfs-pins.json',
               'oplus_receipt': 'data/oplus-upstream-candidates.json',
               'oplus_profiles': 'config/oplus-cctv-profiles.json'}
SHA = re.compile(r'[0-9a-f]{40}\Z')
MAX_FILE = 512 * 1024
CHECK_STATES = frozenset(('success', 'failure', 'skipped', 'cancelled', 'unknown'))
CHECK_LABELS = (('official', '管理器官方源'), ('catalog', 'Android GKI 目录'),
                ('susfs', 'SUSFS 官方源与构建引用'), ('oplus', '欧加真内核与平台配方'))
from manager_variants import MANAGERS as BUILD_MANAGERS
MANAGERS = tuple((name.lower(), name) for name in BUILD_MANAGERS)
MANAGER_CHANNELS = ('正式版', '测试版')
LEGACY_VERSION_OBSERVATION = {
    'status': 'not-observed',
    'reason': 'APK versionCode requires the selected frozen source and build metadata; release labels are recorded separately.',
}


class ReportError(ValueError):
    pass


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def parse_document(raw: bytes):
    if len(raw) > MAX_FILE:
        raise ReportError('Official report input exceeds its size bound')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ReportError('Duplicate JSON field in official report input')
            result[key] = value
        return result
    def reject(_):
        raise ReportError('Non-finite number in official report input')
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=reject)
    except (UnicodeError, ValueError):
        raise ReportError('Official report input is not bounded strict UTF-8 JSON') from None


def source_snapshot(document: dict | None) -> dict | None:
    if document is None:
        return None
    if not isinstance(document, dict) or type(document.get('schema_version')) is not int or document['schema_version'] != 1:
        raise ReportError('Unsupported official report candidate record')
    snapshot = validate_snapshot(document.get('sources'))
    if document.get('acknowledged_heads') != head_state(snapshot):
        raise ReportError('Official report candidate acknowledgement is inconsistent')
    return snapshot


def observed_sources(snapshot: dict | None) -> dict[tuple[str, str], dict]:
    if snapshot is None:
        return {}
    result = {}
    for key, name in MANAGERS:
        if key not in snapshot:
            continue
        item = snapshot[key]
        result[(name, '默认分支')] = {'ref': item['branch'], 'commit': item['head']}
        for channel, label in (('release', '正式版'), ('prerelease', '预发行版')):
            if channel not in item:
                continue
            release = item[channel]
            result[(name, label)] = ({'ref': release['tag'], 'commit': release['commit'],
                                     'version': release['tag']} if release else {'available': False})
        if 'development' in item:
            development = item['development']
            result[(name, '开发分支')] = ({'ref': development['branch'], 'commit': development['head']}
                                          if development else {'available': False})
    for target in TARGETS:
        result[('SUSFS', 'gki-' + target)] = {'ref': 'gki-' + target, 'commit': snapshot['susfs'][target]}
    return result


def source_delta(before, after) -> tuple[list[dict], dict]:
    old, new = observed_sources(source_snapshot(before)), observed_sources(source_snapshot(after))
    # A missing channel in an older schema is unobserved, not evidence that an
    # official release/branch was deleted. Its first observed absence is useful
    # state but is not itself an upstream source change.
    changes = [{'source': name, 'channel': channel, 'before': old.get((name, channel)),
                'after': new.get((name, channel)),
                'kind': 'first-observation' if (name, channel) not in old else
                        'not-observed' if (name, channel) not in new else 'changed'}
               for name, channel in sorted(old.keys() | new.keys())
               if old.get((name, channel)) != new.get((name, channel))
               and not ((name, channel) not in old and new.get((name, channel)) == {'available': False})]
    state = [{'source': name, 'channel': channel, **entry} for (name, channel), entry in sorted(new.items())]
    return changes, {'before': [{'source': name, 'channel': channel, **entry} for (name, channel), entry in sorted(old.items())],
                     'after': state}


def catalog_rows(document: dict) -> dict[tuple, dict]:
    validate_catalog(document)
    rows = {}
    for entry in document['entries']:
        if set(entry) - {'android_version', 'kernel_version', 'kernel', 'date', 'ref', 'revision'}:
            raise ReportError('Official catalog report contains unknown entry fields')
        key = tuple(entry[name] for name in ('android_version', 'kernel_version', 'kernel', 'date'))
        if key in rows:
            raise ReportError('Official catalog report contains duplicate target identities')
        rows[key] = entry
    return rows


def row_key(entry: dict) -> tuple:
    return (int(entry['android_version'][7:]), tuple(map(int, entry['kernel'].split('.'))), entry['date'])


def selected_rows(rows: dict) -> dict[tuple, dict]:
    selected = {}
    for row in rows.values():
        if row['date'] == 'lts':
            continue
        key = row['android_version'], row['kernel']
        if key not in selected or row['date'] > selected[key]['date']:
            selected[key] = row
    return selected


def catalog_delta(before: dict, after: dict) -> dict:
    old, new = catalog_rows(before), catalog_rows(after)
    selected_before, selected_after = selected_rows(old), selected_rows(new)
    return {'before_count': len(old), 'after_count': len(new),
            'selected_before_count': len(selected_before), 'selected_after_count': len(selected_after),
            'added': sorted((new[key] for key in new.keys() - old.keys()), key=row_key),
            'removed': sorted((old[key] for key in old.keys() - new.keys()), key=row_key),
            'updated': sorted(({'before': old[key], 'after': new[key]} for key in old.keys() & new.keys()
                               if old[key] != new[key]), key=lambda change: row_key(change['after'])),
            'selected_changes': sorted(({'before': selected_before.get(key), 'after': selected_after.get(key)}
                                        for key in selected_before.keys() | selected_after.keys()
                                        if selected_before.get(key) != selected_after.get(key)),
                                       key=lambda change: row_key(change['after'] or change['before']))}


def susfs_sync_delta(before, after, before_profile, after_profile, before_pins, after_pins, *, checked=True):
    """Bind observations to the real build configuration, not just a receipt claim."""
    if before is None and after is None:
        return None
    from update_susfs_sources import configured_pins, normalize_receipt, verify_receipt_pins
    old, new = (normalize_receipt(value) if value is not None else None for value in (before, after))
    if new is None:
        raise ReportError('The current SUSFS sync receipt cannot disappear')
    stale_before = False
    if old is not None:
        try:
            verify_receipt_pins(old, before_profile, before_pins)
        except ValueError:
            # A reviewed manual pin repair can precede the next observation.
            # Describe its real configuration rather than trusting the stale receipt.
            stale_before = True
    try:
        verify_receipt_pins(new, after_profile, after_pins)
    except ValueError:
        if checked:
            raise
        # An unsuccessful independent probe may preserve an already stale
        # receipt; it cannot claim any new change or activate another pin.
    old_refs, old_versions = configured_pins(before_profile, before_pins)
    new_refs, new_versions = configured_pins(after_profile, after_pins)
    candidates = [{'target': target, 'before': old['candidates'].get(target) if old else None,
                   'after': candidate} for target, candidate in sorted(new['candidates'].items())
                  if old is None or old['candidates'].get(target) != candidate]
    pins = []
    for name, targets in sorted(new['pins'].items()):
        for target, row in sorted(targets.items()):
            previous = old['pins'].get(name, {}).get(target) if old else None
            selected_before = old_refs.get(name, {}).get(target)
            selected_after = new_refs[name][target]
            version_before = old_versions.get(name, {}).get(target)
            version_after = new_versions[name][target]
            if previous != row or selected_before != selected_after or version_before != version_after:
                pins.append({'manager': name, 'target': target, 'before': previous, 'after': row,
                             'effective_before': selected_before, 'effective_after': selected_after,
                             'effective_version_before': version_before, 'effective_version_after': version_after,
                             'candidate_version': new['candidates'][target]['version']})
    pending = sum(row['status'] == 'pending_adaptation' for targets in new['pins'].values() for row in targets.values())
    return {'changed': old != new or old_refs != new_refs or old_versions != new_versions, 'first_observation': old is None,
            'previous_receipt_stale': stale_before, 'candidates': candidates, 'pins': pins, 'pending': pending}


def oplus_sync_delta(before, after, before_config, after_config):
    if before is None and after is None:
        return None
    from update_oplus_sources import normalize_receipt, normalize_manifest
    old, new = (normalize_receipt(value) if value is not None else None for value in (before, after))
    if new is None:
        raise ReportError('The current OPlus sync receipt cannot disappear')
    configurations = [normalize_manifest(value) for value in (before_config, after_config)]
    old_rows, new_rows = ({row['id']: row for row in document['profiles']} for document in configurations)
    if {row['id'] for row in new['profiles']} != set(new_rows):
        raise ReportError('OPlus source observations must cover the complete configured catalog')
    old_observations = {row['id']: row for row in old['profiles']} if old else {}
    profiles = []
    for row in new['profiles']:
        identity = row['id']
        if identity not in new_rows:
            raise ReportError('OPlus source observations must identify a configured build target')
        previous, active = old_rows.get(identity), new_rows[identity]
        observed_before = old_observations.get(identity)
        if (observed_before != row or previous != active):
            profiles.append({'before': previous, 'after': active,
                             'observed_before': observed_before, 'observed_after': row})
    def recipe_key(row):
        return row['repository'], row['path'], row['kernel'], row['family']
    previous_recipes = {recipe_key(row): row for row in old['new_recipes']} if old else {}
    recipes = [{'before': previous_recipes.get(recipe_key(row)), 'after': row}
               for row in new['new_recipes'] if previous_recipes.get(recipe_key(row)) != row]
    return {'changed': old != new or configurations[0] != configurations[1],
            'first_observation': old is None, 'before_count': len(old_rows), 'after_count': len(new_rows),
            'profiles': profiles, 'new_recipes': recipes}


def compatibility_state(document: dict) -> dict:
    profile = document.get('sukisu_susfs') if isinstance(document, dict) else None
    if (not isinstance(profile, dict) or not isinstance(profile.get('version'), str)
            or not re.fullmatch(r'v?[0-9]+\.[0-9]+\.[0-9]+', profile['version'])
            or not isinstance(profile.get('pins'), dict) or set(profile['pins']) != set(TARGETS)
            or any(not isinstance(value, str) or not SHA.fullmatch(value) for value in profile['pins'].values())):
        raise ReportError('Invalid verified compatibility metadata in official report')
    source = profile.get('source_ref')
    if source is None:
        refs = profile.get('ksu_commits')
        source = refs[0] if isinstance(refs, list) and refs else None
    if not isinstance(source, str) or not SHA.fullmatch(source):
        raise ReportError('Invalid verified manager source in official report')
    from pin_build_dependencies import target_version
    versions = {target_version(profile, profile['version'], target) for target in TARGETS}
    return {'sukisu_source_ref': source, 'susfs_version': ' / '.join(sorted(versions)), 'susfs_pins': profile['pins'],
            'profile_sha256': hashlib.sha256(canonical(document)).hexdigest()}


def manager_candidates(snapshot: dict | None) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Bind informational numeric versions to this report's exact source refs."""
    result = {}
    if snapshot is None:
        return result
    for key, name in MANAGERS:
        if key not in snapshot:
            continue
        item = snapshot[key]
        release = item.get('release')
        result[(name, '正式版')] = {(release['tag'], release['commit'])} if release else set()
        latest = {(item['branch'], item['head'])}
        if key == 'sukisu' and item.get('development'):
            development = item['development']
            latest.add((development['branch'], development['head']))
        result[(name, '测试版')] = latest
    return result


def unobserved_manager_versions(before: dict | None, after: dict | None) -> dict:
    result = {**LEGACY_VERSION_OBSERVATION, 'before': [], 'after': []}
    for side, snapshot in (('before', before), ('after', after)):
        for (name, channel), candidates in manager_candidates(snapshot).items():
            selected = next(iter(candidates)) if len(candidates) == 1 else (None, None)
            result[side].append({'source': name, 'channel': channel,
                                 'ref': selected[0], 'commit': selected[1], 'version_code': None,
                                 'status': 'unknown' if candidates else 'unavailable'})
    return result


def manager_versions(value: dict | None, before: dict | None, after: dict | None) -> dict:
    if value is None:
        return unobserved_manager_versions(before, after)
    if (not isinstance(value, dict) or set(value) != {'status', 'before', 'after'}
            or value['status'] not in ('observed', 'partial', 'not-observed')):
        raise ReportError('Invalid manager version observation')
    result = {'status': value['status']}
    states = []
    fields = {'source', 'channel', 'ref', 'commit', 'version_code', 'status'}
    for side, snapshot in (('before', before), ('after', after)):
        allowed = manager_candidates(snapshot)
        rows = value[side]
        if not isinstance(rows, list) or len(rows) != len(allowed):
            raise ReportError('Manager version observations do not cover the fixed source snapshot')
        seen, validated = set(), []
        for row in rows:
            if (not isinstance(row, dict) or set(row) != fields
                    or not isinstance(row['source'], str) or not isinstance(row['channel'], str)
                    or row['status'] not in ('observed', 'unavailable', 'unknown')):
                raise ReportError('Invalid manager version observation row')
            key = row['source'], row['channel']
            if key not in allowed or key in seen:
                raise ReportError('Manager version observation has an unknown or duplicate channel')
            seen.add(key)
            ref, commit, number, status = (row[field] for field in ('ref', 'commit', 'version_code', 'status'))
            if status == 'unavailable':
                if allowed[key] or any(item is not None for item in (ref, commit, number)):
                    raise ReportError('An available official manager cannot be described as unavailable')
            elif status == 'unknown' and ref is None and commit is None:
                if number is not None or not allowed[key]:
                    raise ReportError('An unresolved manager source cannot contain a version code')
            else:
                if (not isinstance(ref, str) or not isinstance(commit, str)
                        or (ref, commit) not in allowed[key]):
                    raise ReportError('Manager version observation differs from the fixed official source')
                if status == 'observed':
                    if type(number) is not int or not 1 <= number <= 2_100_000_000:
                        raise ReportError('Invalid native manager version code')
                elif number is not None:
                    raise ReportError('An unverified manager version code cannot be reported')
            states.append(status)
            validated.append(dict(row))
        result[side] = sorted(validated, key=lambda row: (row['source'], MANAGER_CHANNELS.index(row['channel'])))
    expected = ('partial' if 'observed' in states and 'unknown' in states else
                'not-observed' if 'unknown' in states else 'observed')
    if result['status'] != expected:
        raise ReportError('Manager version observation status is inconsistent')
    return result


def build_report(before_candidate, after_candidate, before_catalog, after_catalog,
                 before_profile, after_profile, *, base_ref: str, checks: dict | None = None,
                 manager_version_observations: dict | None = None,
                 before_susfs_receipt=None, after_susfs_receipt=None,
                 before_manager_pins=None, after_manager_pins=None,
                 before_oplus_receipt=None, after_oplus_receipt=None,
                 before_oplus_profiles=None, after_oplus_profiles=None) -> dict:
    if not isinstance(base_ref, str) or not SHA.fullmatch(base_ref):
        raise ReportError('Official report requires a fixed base commit')
    checks = checks or {'official': 'success', 'catalog': 'success'}
    if (not {'official', 'catalog'} <= set(checks) <= {name for name, _ in CHECK_LABELS}
            or any(value not in CHECK_STATES for value in checks.values())):
        raise ReportError('Invalid official report check outcomes')
    sources, observations = source_delta(before_candidate, after_candidate)
    catalog = catalog_delta(before_catalog, after_catalog)
    old_profile, new_profile = compatibility_state(before_profile), compatibility_state(after_profile)
    if (checks['official'] != 'success' and sources or checks['catalog'] != 'success'
            and any(catalog[key] for key in ('added', 'removed', 'updated'))):
        raise ReportError('Unchecked data cannot be described as synchronized updates')
    report = {'schema_version': 1, 'base_ref': base_ref, 'checks': checks,
              'source_changes': sources, 'source_observations': observations, 'catalog': catalog,
              'compatibility': {'changed': old_profile != new_profile, 'before': old_profile, 'after': new_profile},
              'manager_version_codes': manager_versions(manager_version_observations,
                                                       source_snapshot(before_candidate), source_snapshot(after_candidate)),
              'build_performed': False}
    for name, delta in (
            ('susfs', susfs_sync_delta(before_susfs_receipt, after_susfs_receipt,
                                      before_profile, after_profile, before_manager_pins, after_manager_pins,
                                      checked=checks.get('susfs') == 'success')),
            ('oplus', oplus_sync_delta(before_oplus_receipt, after_oplus_receipt,
                                      before_oplus_profiles, after_oplus_profiles))):
        if delta is not None:
            if checks.get(name, 'unknown') != 'success' and delta['changed']:
                raise ReportError('Unchecked data cannot be described as synchronized updates')
            report[name] = delta
        elif checks.get(name) == 'success':
            raise ReportError('A completed source check requires its verified receipt')
    report['has_changes'] = bool(sources or any(catalog[key] for key in ('added', 'removed', 'updated'))
                                 or report['compatibility']['changed']
                                 or any(report.get(name, {}).get('changed') for name in ('susfs', 'oplus')))
    # The repository base is audit context, not an official-source change.
    # Unrelated code commits must not create duplicate update notifications.
    semantic = {key: value for key, value in report.items() if key != 'base_ref'}
    # A transient failure reading a numeric code must not send another update
    # notice for the same official source delta. Preserve the existing digest
    # contract, including its constant legacy unobserved-version descriptor.
    semantic['manager_version_codes'] = LEGACY_VERSION_OBSERVATION
    report['digest'] = hashlib.sha256(canonical(semantic)).hexdigest()
    # Presentation context is deliberately outside the notification digest.
    previous_versions = {(row['android_version'], row['kernel']) for row in before_catalog['entries']}
    report['catalog_details'] = {
        'added_versions': [row for row in catalog['added'] if row['date'] != 'lts'
                           and (row['android_version'], row['kernel']) not in previous_versions],
        'added_months': [row for row in catalog['added'] if row['date'] != 'lts'
                         and (row['android_version'], row['kernel']) in previous_versions],
        'added_lts': [row for row in catalog['added'] if row['date'] == 'lts'],
    }
    report['source_commit_details'] = []
    report['version_summary'] = version_summary_items(report)
    report['version_headline'] = version_headline(report)
    report['summary_markdown'] = render_report(report)
    return report


def code(value: str) -> str:
    return '`' + html.escape(value, quote=False).replace('`', '&#96;').replace('|', '&#124;').replace('@', '&#64;') + '`'


def target_label(row: dict | None) -> str:
    return '无' if row is None else code(row['android_version'] + '-' + row['kernel'] + '-' + row['date'])


def kernel_source(row: dict) -> str:
    ref = row.get('ref')
    if not ref:
        return '未固定源码引用'
    return ('[' + code(ref) + '](https://android.googlesource.com/kernel/common/+/'
            + quote(ref, safe='') + ')')


def report_preview(markdown: str, budget: int = 45000) -> str:
    """Keep PRs/mail comments bounded while the Actions summary stays complete."""
    if len(markdown.encode('utf-8')) <= budget:
        return markdown
    footer = '\n\n明细较多，此处仅展示部分内容；完整逐项变化请查看本次 Actions 运行的 Summary（摘要）。\n'
    prefix = markdown.encode('utf-8')[:budget - len(footer.encode('utf-8'))].decode('utf-8', errors='ignore')
    if '\n' in prefix:
        prefix = prefix.rsplit('\n', 1)[0]
    return prefix + footer


def render_update_highlights(report: dict) -> list[str]:
    """Only concise topics for the actual selected version delta; no commit list."""
    observed = report.get('source_commit_details', [])
    old = {(row['source'], row['channel']): row for row in report['manager_version_codes']['before']}
    selected = {}
    for row in report['manager_version_codes']['after']:
        previous = old.get((row['source'], row['channel']))
        if previous and previous.get('commit') and row.get('commit') and previous['commit'] != row['commit']:
            selected.setdefault((row['source'], previous['commit'], row['commit']), []).append(row['channel'])
    lines = []
    for item in observed:
        key = item['source'], item['before'], item['after']
        if item['source'] != 'SUSFS' and key not in selected:
            continue
        channel = '、'.join(selected[key]) if key in selected else '、'.join(label.removeprefix('gki-') for label in item['channels'])
        topics = item.get('topics', []) if item['status'] == 'observed' else []
        text = '；'.join(topics) if topics else '更新内容未能归类，请查看官方对比'
        lines.append('- ' + ('SukiSU-Nova' if item['source'] == 'SukiSU' else item['source']) + ' ' + channel + '：' + text + '。'
                     ' [官方对比](' + compare_url(*key) + ')')
    return ['', '### 更新要点', '', *lines] if lines else []


def manager_display_name(name: str) -> str:
    return 'SukiSU-Nova' if name == 'SukiSU' else name


def _safe_plain(value: str) -> str:
    cleaned = ''.join(' ' if ord(char) < 32 or ord(char) == 127 else char for char in value)
    return ' '.join(cleaned.replace('@', '').split())


def manager_version_label(row: dict | None) -> str:
    if row is None:
        return '此前未记录／本次未观测'
    if row['status'] == 'unavailable':
        return '官方尚未提供正式版'
    if row['status'] == 'unknown':
        return '未能确认版本号'
    return code(str(row['version_code']))


def manager_ref_label(row: dict | None) -> str:
    if row is None:
        return '此前未记录／本次未观测'
    if row['status'] == 'unavailable':
        return '官方尚未提供正式版'
    ref, commit = row.get('ref'), row.get('commit')
    short = commit[:8] if isinstance(commit, str) and SHA.fullmatch(commit) else None
    if ref and short:
        return f'{code(ref)} ({code(short)})'
    if ref or short:
        return code(ref or short)
    return '未能确认引用'


def _manager_endpoint(channel: str, row: dict | None) -> tuple[str, str]:
    if row is None:
        return '未记录', '未记录'
    if row['status'] == 'unavailable':
        return '无正式版', '无正式版'
    ref, commit = row.get('ref'), row.get('commit')
    short = commit[:8] if isinstance(commit, str) and SHA.fullmatch(commit) else None
    version_code = str(row['version_code']) if row.get('status') == 'observed' and row.get('version_code') is not None else None
    if channel == '正式版':
        if ref and version_code:
            return f'{_safe_plain(ref)} ({version_code})', f'{code(ref)} ({code(version_code)})'
        if ref and short:
            return _safe_plain(ref), f'{code(ref)} ({code(short)})'
        if ref:
            return _safe_plain(ref), code(ref)
    if version_code and ref and short:
        return version_code, f'{code(version_code)} ({code(ref)} {code(short)})'
    if version_code:
        return version_code, code(version_code)
    if ref and short:
        return f'{_safe_plain(ref)} {short}', f'{code(ref)} ({code(short)})'
    if ref or short:
        token = ref or short
        return _safe_plain(token), code(token)
    return '未确认', '未确认'


def _changed_manager_rows(observations: dict) -> tuple[list[tuple[tuple[str, str], dict | None, dict | None]], bool]:
    old = {(row['source'], row['channel']): row for row in observations['before']}
    new = {(row['source'], row['channel']): row for row in observations['after']}
    changed, unresolved = [], False
    for key in sorted(old.keys() | new.keys(), key=lambda item: (item[0], MANAGER_CHANNELS.index(item[1]))):
        before, after = old.get(key), new.get(key)
        if before is None and after is not None and after['status'] == 'unavailable':
            # First learning that no formal release exists is not a release
            # update, matching the source-delta handling of older snapshots.
            continue
        previous, current = manager_selection(before), manager_selection(after)
        if previous is None or current is None:
            # A failed latest-source comparison cannot be advertised either as
            # a new test build or as proof that no manager update exists.
            unresolved = True
        elif previous != current:
            changed.append((key, before, after))
    return changed, unresolved


def _source_entry_label(entry: dict | None) -> tuple[str, str]:
    if entry is None:
        return '未记录', '未记录'
    if entry.get('available') is False:
        return '暂无', '暂无'
    version = entry.get('version')
    ref = entry.get('ref')
    commit = entry.get('commit')
    short = commit[:8] if isinstance(commit, str) and SHA.fullmatch(commit) else None
    if version and short:
        return _safe_plain(version), f'{code(version)} ({code(short)})'
    if version:
        return _safe_plain(version), code(version)
    if ref and short:
        return f'{_safe_plain(ref)} {short}', f'{code(ref)} ({code(short)})'
    if ref or short:
        token = ref or short
        return _safe_plain(token), code(token)
    return '未确认', '未确认'


def _version_updates(report: dict) -> list[tuple[str, str]]:
    """Return bounded (plain_headline_piece, markdown_bullet) pairs for actual updates."""
    if not report.get('has_changes'):
        return []
    items: list[tuple[str, str]] = []
    covered_manager_channels: set[tuple[str, str, str | None]] = set()
    observations = report.get('manager_version_codes')
    if isinstance(observations, dict) and isinstance(observations.get('before'), list) and isinstance(observations.get('after'), list):
        changed, _ = _changed_manager_rows(observations)
        for (source, channel), before, after in changed:
            display = manager_display_name(source)
            before_plain, before_md = _manager_endpoint(channel, before)
            after_plain, after_md = _manager_endpoint(channel, after)
            if after and after.get('ref') is not None:
                covered_manager_channels.add((source, after['ref'], after.get('commit')))
            if before is None:
                items.append((f'{display} {channel} {after_plain}', f'{display} {channel}：首次收录 {after_md}'))
            else:
                items.append((f'{display} {channel} {after_plain}', f'{display} {channel}：{before_md} → {after_md}'))
    for change in report.get('source_changes', []):
        source, channel = change['source'], change['channel']
        if source == 'SUSFS':
            continue
        after = change.get('after')
        if channel == '正式版':
            continue
        if after and (source, after.get('ref'), after.get('commit')) in covered_manager_channels:
            continue
        if change.get('kind') == 'not-observed':
            continue
        display = manager_display_name(source)
        before_plain, before_md = _source_entry_label(change.get('before'))
        after_plain, after_md = _source_entry_label(after)
        if change.get('kind') == 'first-observation':
            items.append((f'{display} {channel} {after_plain}', f'{display} {channel}：首次收录 {after_md}'))
        else:
            items.append((f'{display} {channel} {after_plain}', f'{display} {channel}：{before_md} → {after_md}'))
    susfs = report.get('susfs')
    if isinstance(susfs, dict) and susfs.get('changed'):
        candidates = susfs.get('candidates', [])
        if candidates:
            before_versions = sorted({row['before']['version'] for row in candidates if row.get('before')})
            after_versions = sorted({row['after']['version'] for row in candidates if row.get('after')})
            targets = [row['target'] for row in candidates]
            version_plain = ' / '.join(_safe_plain(v) for v in after_versions)
            version_md = ' / '.join(code(v) for v in after_versions)
            if before_versions and before_versions != after_versions:
                before_v_plain = ' / '.join(_safe_plain(v) for v in before_versions)
                before_v_md = ' / '.join(code(v) for v in before_versions)
                version_plain = f'{before_v_plain}→{version_plain}'
                version_md = f'{before_v_md} → {version_md}'
            pending_note = '，构建引用待适配' if susfs.get('pending') else ''
            targets_md = '、'.join(code(t) for t in targets)
            items.append((
                f'SUSFS {version_plain} ({len(targets)}个内核分支)',
                f'SUSFS：{version_md}（{len(targets)} 个内核分支：{targets_md}{pending_note}）',
            ))
        elif susfs.get('pins'):
            after_versions = sorted({row['effective_version_after'] for row in susfs['pins'] if row.get('effective_version_after')})
            version_plain = ' / '.join(_safe_plain(v) for v in after_versions) or '构建引用'
            version_md = ' / '.join(code(v) for v in after_versions) or '构建引用'
            items.append((f'SUSFS {version_plain}', f'SUSFS 构建引用更新：{version_md}'))
    else:
        susfs_changes = [item for item in report.get('source_changes', []) if item['source'] == 'SUSFS']
        if susfs_changes:
            targets = [item['channel'].removeprefix('gki-') for item in susfs_changes]
            compat_version = report.get('compatibility', {}).get('after', {}).get('susfs_version')
            ver_plain = (' ' + _safe_plain(compat_version)) if compat_version else ''
            ver_md = (code(compat_version) + '，') if compat_version else ''
            targets_md = '、'.join(code(t) for t in targets)
            items.append((
                f'SUSFS{ver_plain} ({len(targets)}个内核分支)',
                f'SUSFS：{ver_md}{len(targets)} 个内核分支更新（{targets_md}）',
            ))
    catalog = report.get('catalog') or {}
    details = report.get('catalog_details') or {}
    added_versions = details.get('added_versions', [])
    if added_versions:
        kernels = [row['kernel'] for row in added_versions]
        shown_plain = ' / '.join(_safe_plain(k) for k in kernels[:3]) + (f' 等{len(kernels)}个' if len(kernels) > 3 else '')
        shown_md = '、'.join(code(row['android_version'] + '-' + row['kernel'] + '-' + row['date']) for row in added_versions[:4])
        if len(added_versions) > 4:
            shown_md += f' 等共 {len(added_versions)} 个'
        items.append((f'GKI 新增 {shown_plain}', f'GKI 新增完整内核版本：{shown_md}'))
    added_months = details.get('added_months', [])
    if added_months:
        shown_md = '、'.join(code(row['android_version'] + '-' + row['kernel'] + '-' + row['date']) for row in added_months[:3])
        if len(added_months) > 3:
            shown_md += f' 等共 {len(added_months)} 项'
        items.append((f'GKI 补丁月份 +{len(added_months)}', f'GKI 既有内核新增补丁月份：{shown_md}'))
    added_lts = details.get('added_lts', [])
    if added_lts:
        shown_md = '、'.join(code(row['android_version'] + '-' + row['kernel'] + '-' + row['date']) for row in added_lts[:3])
        if len(added_lts) > 3:
            shown_md += f' 等共 {len(added_lts)} 项'
        items.append((f'GKI LTS +{len(added_lts)}', f'GKI 新增 LTS 记录：{shown_md}'))
    updated_catalog = catalog.get('updated', [])
    if updated_catalog:
        shown_md = '、'.join(
            code(row['after']['android_version'] + '-' + row['after']['kernel'] + '-' + row['after']['date'])
            for row in updated_catalog[:3]
        )
        if len(updated_catalog) > 3:
            shown_md += f' 等共 {len(updated_catalog)} 项'
        items.append((f'GKI 目录修订 {len(updated_catalog)} 项', f'GKI 既有目录变更：{shown_md}'))
    removed_catalog = catalog.get('removed', [])
    if removed_catalog:
        items.append((f'GKI 移除 {len(removed_catalog)} 条', f'GKI 移除目录记录：{len(removed_catalog)} 条'))
    oplus = report.get('oplus')
    if isinstance(oplus, dict) and oplus.get('changed'):
        from oplus_cctv import label as oplus_label
        updated_targets, pending_targets = [], []
        for row in oplus.get('profiles', []):
            before, after, candidate = row.get('before'), row['after'], row['observed_after']
            actual_changed = before is None or any(before[k] != after[k] for k in ('kernel_ref', 'recipe_ref', 'recipe_sha256'))
            pending_source = candidate['source_ref'] != after['kernel_ref']
            pending_recipe = candidate['recipe_status'] == 'pending-adaptation'
            if oplus.get('first_observation') and not (actual_changed or pending_source or pending_recipe):
                continue
            name = oplus_label(after)
            if actual_changed:
                updated_targets.append(name)
            elif pending_source or pending_recipe:
                ver = candidate.get('source_version') or after['kernel']
                pending_targets.append((name, ver))
        if updated_targets:
            shown_plain = ' / '.join(_safe_plain(t) for t in updated_targets[:2]) + (f' 等{len(updated_targets)}项' if len(updated_targets) > 2 else '')
            shown_md = '、'.join(code(t) for t in updated_targets[:3]) + (f' 等共 {len(updated_targets)} 项' if len(updated_targets) > 3 else '')
            items.append((f'欧加真 {shown_plain}', f'欧加真内核源码/配方更新：{shown_md}'))
        if pending_targets:
            shown_md = '、'.join(f'{code(name)}（候选 {code(ver)} 待适配）' for name, ver in pending_targets[:3])
            items.append((f'欧加真候选 {len(pending_targets)} 项待适配', f'欧加真候选更新：{shown_md}'))
        new_recipes = oplus.get('new_recipes', [])
        if new_recipes:
            shown_md = '、'.join(code(row['after']['family'] + ' · ' + row['after']['kernel']) for row in new_recipes[:3])
            items.append((f'欧加真新候选方案 {len(new_recipes)} 项', f'欧加真候选构建方案（未进入构建菜单）：{shown_md}'))
    compat = report.get('compatibility') or {}
    if compat.get('changed') and not (isinstance(susfs, dict) and susfs.get('changed')):
        before_c, after_c = compat['before'], compat['after']
        if before_c.get('susfs_version') != after_c.get('susfs_version'):
            items.append((
                f"构建基线 SUSFS {_safe_plain(after_c['susfs_version'])}",
                f"构建兼容性基线 SUSFS 版本：{code(before_c['susfs_version'])} → {code(after_c['susfs_version'])}",
            ))
        else:
            items.append(('构建兼容性基线变化', '构建兼容性基线引用发生变化'))
    return items


def version_summary_items(report: dict) -> list[str]:
    bounded = []
    for _, markdown in _version_updates(report):
        item = markdown if len(markdown) <= 450 else markdown[:449] + '…'
        bounded.append(item)
    if len(bounded) > 30:
        remaining = len(bounded) - 29
        bounded = bounded[:29] + [f'其余 {remaining} 项变化见下方明细']
    return bounded


def version_headline(report: dict, *, limit: int = 100) -> str:
    pieces = [plain for plain, _ in _version_updates(report) if plain]
    if not pieces:
        return ''
    chosen: list[str] = []
    for piece in pieces:
        candidate = '；'.join((*chosen, piece))
        if chosen and len(candidate) > limit:
            remaining = len(pieces) - len(chosen)
            suffix = f' 等 {remaining} 项'
            base = '；'.join(chosen)
            return base + suffix if len(base) + len(suffix) <= limit + 16 else base[:limit - 1] + '…'
        chosen.append(piece)
    text = '；'.join(chosen)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def pr_title(report: dict) -> str:
    default = 'Update official sources and GKI kernel catalog'
    headline = report.get('version_headline') if isinstance(report, dict) else ''
    if not isinstance(headline, str) or not headline.strip():
        headline = version_headline(report, limit=90) if isinstance(report, dict) else ''
    cleaned = _safe_plain(headline)
    if not cleaned:
        return default
    title = 'Track updates: ' + cleaned
    return title if len(title) <= 120 else title[:119] + '…'


def manager_selection(row: dict | None):
    if row is None:
        return ('not-observed',)
    if row['status'] == 'unavailable':
        return ('unavailable',)
    return (row['ref'], row['commit']) if row['ref'] is not None else None


def render_manager_versions(observations: dict) -> list[str]:
    changed, unresolved = _changed_manager_rows(observations)
    lines = []
    if changed:
        lines.extend(['', '### 本次变化的管理器版本', '',
                      '| 管理器 | 类型 | 版本变化 | 版本标签 / 提交引用 |', '| --- | --- | --- | --- |'])
        for (name, channel), before, after in changed:
            name = manager_display_name(name)
            lines.append(
                f'| {name} | {channel} | {manager_version_label(before)} → {manager_version_label(after)} '
                f'| {manager_ref_label(before)} → {manager_ref_label(after)} |'
            )
    elif not unresolved:
        lines.extend(['', '本次无管理器正式版或测试版的版本变化。'])
    if unresolved:
        lines.extend(['', '部分管理器测试版的实际源码选择未能确认，不能据此判断其版本是否变化。'])
    return lines


def source_ref_label(repository: str, reference: str | None, *, gitlab=False) -> str:
    if reference is None:
        return '此前未记录'
    if not isinstance(reference, str) or not SHA.fullmatch(reference):
        raise ReportError('Source references in the report must be fixed full commit SHAs')
    host = 'https://gitlab.com/' if gitlab else 'https://github.com/'
    middle = '/-/commit/' if gitlab else '/commit/'
    return '[' + code(reference[:12]) + '](' + host + repository + middle + reference + ')'


def render_susfs_sync(delta: dict | None, status: str = 'success') -> list[str]:
    if delta is None:
        return []
    lines = ['', '### SUSFS 官方源与实际构建引用', '',
             '官方候选更新与构建引用分别记录；需要适配的新代码不会被标成已启用。']
    if status != 'success':
        return lines + ['', '本次检查未完成；保留上次记录与实际构建引用，不能确认官方有无新更新。']
    if delta['previous_receipt_stale']:
        lines.append('此前观察记录未随人工适配变更刷新；以下以本次检查前的实际构建配置为准。')
    if delta.get('pending'):
        lines.append(f"仍有 {delta['pending']} 个管理器／内核组合等待适配验证，继续使用已配套的版本。")
    if not delta['changed']:
        return lines + ['', '官方候选和实际构建引用均无变化。']
    if delta['candidates']:
        lines.extend(['', '| 内核分支 | 之前官方候选 | 本次官方候选 |', '| --- | --- | --- |'])
        for row in delta['candidates']:
            def label(value):
                return ('此前未记录' if value is None else code(value['version']) + ' ' +
                        source_ref_label('simonpunk/susfs4ksu', value['ref'], gitlab=True))
            lines.append('| ' + code(row['target']) + ' | ' + label(row['before']) + ' | ' + label(row['after']) + ' |')
    if delta['pins']:
        lines.extend(['', '| 管理器 | 内核分支 | 实际构建版本与引用 | 处理结果 |', '| --- | --- | --- | --- |'])
        for row in delta['pins']:
            state = row['after']
            changed = row['effective_before'] != row['effective_after']
            result = ('实际构建引用已更新' if changed else '已采用该官方候选')
            if (changed and row['before'] is not None
                    and row['before']['selected_build_tree_sha256'] == state['selected_build_tree_sha256']):
                result += '（构建内容未变）'
            if state['status'] == 'pending_adaptation':
                result = ('官方版本 ' + code(row['candidate_version']) + ' 待适配；保留适配引用'
                          if state['reason'] == 'version-changed' else '构建代码变化，待适配；保留适配引用')
            before = ('无' if row['effective_version_before'] is None else code(row['effective_version_before']) + ' '
                      + source_ref_label('simonpunk/susfs4ksu', row['effective_before'], gitlab=True))
            after = code(row['effective_version_after']) + ' ' + source_ref_label('simonpunk/susfs4ksu', row['effective_after'], gitlab=True)
            lines.append('| ' + row['manager'] + ' | ' + code(row['target']) + ' | ' +
                         (before + ' → ' + after if changed else after) + ' | ' + result + ' |')
    return lines


def render_oplus_sync(delta: dict | None, status: str = 'success') -> list[str]:
    if delta is None:
        return []
    from oplus_cctv import label as oplus_label
    lines = ['', '### 欧加真内核与平台配方', '',
             f"实际构建目录：{delta['before_count']} → {delta['after_count']}；同一平台的完整内核保持唯一。"]
    if status != 'success':
        return lines + ['', '本次检查未完成；保留上次记录与构建目录，不能确认欧加真来源有无新更新。']
    if delta['first_observation']:
        lines.append('本次首次纳入检查；首次记录不代表新增支持了这些内核。')
    if not delta['changed']:
        return lines + ['', '欧加真来源记录与实际构建目录均无变化。']
    rows = []
    for row in delta['profiles']:
        before, after, candidate = row['before'], row['after'], row['observed_after']
        actual_changed = before is None or any(before[key] != after[key] for key in (
            'kernel_ref', 'recipe_ref', 'recipe_sha256'))
        pending_source = candidate['source_ref'] != after['kernel_ref']
        pending_recipe = candidate['recipe_status'] == 'pending-adaptation'
        # Do not fill a first-observation report with unchanged build entries.
        if delta['first_observation'] and not (actual_changed or pending_source or pending_recipe):
            continue
        source = source_ref_label(after['kernel_repo'], after['kernel_ref'])
        if before and before['kernel_ref'] != after['kernel_ref']:
            source = source_ref_label(before['kernel_repo'], before['kernel_ref']) + ' → ' + source
        elif before is None:
            source = '新增构建目标：' + source
        else:
            source = '构建引用未变：' + source
        if pending_source:
            source += '；候选 ' + code(candidate['source_version']) + ' ' + source_ref_label(
                after['kernel_repo'], candidate['source_ref']) + ' 待适配，未替换当前内核'
        recipe = source_ref_label(after['recipe_repository'], after['recipe_ref'])
        if pending_recipe:
            recipe = '保留原配方 ' + recipe + '；候选 ' + source_ref_label(
                after['recipe_repository'], candidate['recipe_ref']) + ' 待适配'
        elif before and before['recipe_ref'] != after['recipe_ref']:
            recipe = source_ref_label(before['recipe_repository'], before['recipe_ref']) + ' → ' + recipe
            recipe += '（执行配置未变化）'
        else:
            recipe = '配方未变：' + recipe
        rows.append('| ' + code(oplus_label(after)) + ' | ' + source + ' | ' + recipe + ' |')
    if rows:
        lines.extend(['', '| 平台 / 完整内核 | 内核源码 | 构建配方 |', '| --- | --- | --- |', *rows])
    else:
        lines.extend(['', '当前可构建内核的源码和配方均未变化。'])
    if delta['new_recipes']:
        lines.extend(['', '新增或变化的构建方案候选（尚未进入构建菜单，不能视为已支持）：', '',
                      '| 平台 / 完整内核 | 来源 |', '| --- | --- |'])
        for item in delta['new_recipes']:
            row = item['after']
            url = ('https://github.com/' + row['repository'] + '/blob/' + row['ref'] + '/'
                   + quote(row['path'], safe='/'))
            lines.append('| ' + code(row['family'] + ' · ' + row['kernel']) + ' | [构建方案](' + url + ') |')
    return lines


def render_report(report: dict) -> str:
    lines = ['## 本次同步的具体变化', '', '以下比较本次检查前的记录与准备提交的数据，不代表已编译或已通过真机验证。', '',
             '| 来源 | 检查结果 |', '| --- | --- |']
    for key, label in CHECK_LABELS:
        if key not in report['checks']:
            continue
        if key == 'official' and 'susfs' not in report['checks']:
            label = '管理器 / SUSFS 官方源'
        value = report['checks'][key]
        lines.append('| ' + label + ' | ' + ('完成' if value == 'success' else '未完成（' + value + '），不能确认有无更新') + ' |')
    summary_items = version_summary_items(report)
    if summary_items:
        lines.extend(['', '### 本次更新版本汇总', '', *('- ' + item for item in summary_items)])
    lines.extend(render_manager_versions(report['manager_version_codes']))
    lines.extend(render_update_highlights(report))
    if report['source_changes']:
        lines.extend(['', '### 发生变化的官方上游', ''])
        susfs_candidates = {row['target']: row['after']['version']
                            for row in report.get('susfs', {}).get('candidates', []) if row.get('after')}
        for name in sorted({item['source'] for item in report['source_changes']}):
            changes = [item for item in report['source_changes'] if item['source'] == name]
            note = '（此前未记录，本次首次收录）' if all(item['kind'] == 'first-observation' for item in changes) else ''
            if name == 'SUSFS':
                ver_tags = sorted({susfs_candidates[item['channel'].removeprefix('gki-')]
                                   for item in changes if item['channel'].removeprefix('gki-') in susfs_candidates})
                ver_prefix = (' ' + ' / '.join(code(v) for v in ver_tags)) if ver_tags else ''
                targets = '：' + (ver_prefix.strip() + '（' if ver_prefix else '') + '、'.join(
                    item['channel'].removeprefix('gki-') for item in changes
                ) + ('）' if ver_prefix else '')
            else:
                parts = []
                for item in changes:
                    _, before_md = _source_entry_label(item.get('before'))
                    _, after_md = _source_entry_label(item.get('after'))
                    if item['kind'] == 'first-observation':
                        parts.append(f"{item['channel']} {after_md}")
                    elif item['kind'] == 'not-observed':
                        parts.append(f"{item['channel']} 本次未观测")
                    else:
                        parts.append(f"{item['channel']} {before_md} → {after_md}")
                targets = ('：' + '；'.join(parts)) if parts else ''
            label = manager_display_name(name)
            lines.append('- [' + label + '](' + source_url(name) + ')' + note + targets)
    else:
        lines.extend(['', '官方源码观察记录无变化。' if report['checks']['official'] == 'success'
                      else '官方源码检查未完成；沿用原记录。'])
    catalog = report['catalog']
    lines.extend(['', '### GKI 内核目录', '',
                  '内核上游：[Android 官方 kernel/common](https://android.googlesource.com/kernel/common/)。',
                  f"目录记录：{catalog['before_count']} → {catalog['after_count']}；每个完整内核只取最新月份后的可构建目标：{catalog['selected_before_count']} → {catalog['selected_after_count']}。",
                  f"新增 {len(catalog['added'])} 条，移除 {len(catalog['removed'])} 条，既有记录变更 {len(catalog['updated'])} 条。"])
    details = report['catalog_details']
    for rows, label in ((details['added_versions'], '新增完整内核版本'),
                        (details['added_months'], '既有内核新增补丁月份'),
                        (details['added_lts'], '新增 LTS 记录'), (catalog['removed'], '移除目录记录')):
        if rows:
            lines.extend(['', label + '：', '', '| Android / 完整内核 / 补丁月份 | 官方源码 | 目录修订 |', '| --- | --- | --- |'])
            for row in rows:
                lines.append('| ' + target_label(row) + ' | ' + kernel_source(row) + ' | ' + code(row.get('revision', 'r1')) + ' |')
    if catalog['updated']:
        lines.extend(['', '既有目录记录的源码或修订变更：', '', '| 目标 | 之前源码 | 本次源码 | 修订 | 源码变化 |', '| --- | --- | --- | --- | --- |'])
        for item in catalog['updated']:
            before, after = item['before'], item['after']
            comparison = ('[官方提交对比](https://android.googlesource.com/kernel/common/+log/'
                          + quote(before['ref'], safe='') + '..' + quote(after['ref'], safe='') + ')'
                          if before.get('ref') and after.get('ref') and before['ref'] != after['ref']
                          else '源码引用未变' if before.get('ref') == after.get('ref') else '未取得完整对比引用')
            lines.append('| ' + target_label(after) + ' | ' + kernel_source(before) + ' | '
                         + kernel_source(after) + ' | ' + code(before.get('revision', 'r1')) + ' → '
                         + code(after.get('revision', 'r1')) + ' | ' + comparison + ' |')
    if catalog['selected_changes']:
        lines.extend(['', '实际构建目标变化（同一完整内核仅保留最新月份）：', '', '| 之前 | 本次 |', '| --- | --- |'])
        for item in catalog['selected_changes']:
            lines.append('| ' + target_label(item['before']) + ' | ' + target_label(item['after']) + ' |')
    if catalog['updated']:
        lines.append('\n目录修订号变化本身不代表新增功能；源码差异以相应官方引用为准。')
    lines.extend(render_susfs_sync(report.get('susfs'), report['checks'].get('susfs', 'unknown')))
    lines.extend(render_oplus_sync(report.get('oplus'), report['checks'].get('oplus', 'unknown')))
    for name, label in (('susfs', 'SUSFS 构建引用'), ('oplus', '欧加真内核与配方')):
        if name in report['checks'] and name not in report:
            lines.extend(['', label + '没有取得完整检查数据，不能确认有无更新；本次未修改该部分。'])
    compatibility = report['compatibility']
    lines.extend(['', '### 构建适配与管理器', ''])
    if compatibility['changed']:
        lines.append('**构建兼容性基线发生变化；本报告仅记录差异，不能视为已验证适配成功。**')
    else:
        lines.append('本次同步官方版本记录和内核目录；手动同步另行验证所选管理器与 SUSFS/KPM 的配套。适配参考基线与本次管理器实际提交分别记录。')
    before, after = compatibility['before'], compatibility['after']
    baseline_changes = []
    for key, label in (('sukisu_source_ref', 'SUSFS 适配参考提交（非本次管理器提交）'), ('susfs_version', 'SUSFS 版本')):
        if before[key] != after[key]:
            baseline_changes.append('| ' + label + ' | ' + code(before[key]) + ' | ' + code(after[key]) + ' |')
    for target in TARGETS:
        if before['susfs_pins'][target] != after['susfs_pins'][target]:
            baseline_changes.append('| SUSFS ' + target + ' | ' + code(before['susfs_pins'][target]) + ' | ' + code(after['susfs_pins'][target]) + ' |')
    if baseline_changes:
        lines.extend(['', '| 构建基线的实际变化 | 之前 | 本次 |', '| --- | --- | --- |', *baseline_changes])
    lines.extend(['', '版本号以该次实际 APK 元数据为准；本次检查没有编译 APK 或内核。', ''])
    return '\n'.join(lines)


def git(root: Path, *arguments: str) -> bytes:
    result = subprocess.run(['git', '-C', str(root), *arguments], capture_output=True, timeout=30)
    if result.returncode:
        raise ReportError('Cannot read the fixed local Git report baseline')
    return result.stdout


def read_git_document(root: Path, ref: str, path: str, *, missing: bool = False):
    entry = git(root, 'ls-tree', '-z', ref, '--', path)
    if not entry and missing:
        return None
    if not re.fullmatch(rb'100(?:644|755) blob [0-9a-f]{40}\t' + re.escape(path.encode()) + b'\x00', entry):
        raise ReportError('Official report baseline must contain bounded regular data files')
    return parse_document(git(root, 'show', ref + ':' + path))


def read_worktree_document(root: Path, path: str, *, missing: bool = False):
    target = root / path
    for component in (target, *target.parents):
        if component.is_symlink() or getattr(component, 'is_junction', lambda: False)():
            raise ReportError('Official report inputs cannot traverse filesystem links')
        if component == root:
            break
    if missing and not target.exists():
        return None
    if not target.is_file() or target.stat().st_size > MAX_FILE:
        raise ReportError('Official report input must be a bounded regular file')
    return parse_document(target.read_bytes())


def repository_report(root: Path, base_ref: str = 'HEAD', *, checks: dict | None = None,
                      manager_version_observations: dict | None = None,
                      observe_manager_versions: bool = False, manager_cache: Path | None = None,
                      observe_source_changes: bool = False) -> dict:
    root = root.resolve()
    if base_ref != 'HEAD' and not SHA.fullmatch(base_ref):
        raise ReportError('Report baseline must be HEAD or a fixed full commit SHA')
    resolved = git(root, 'rev-parse', '--verify', base_ref + '^{commit}').decode('ascii').strip()
    if not SHA.fullmatch(resolved):
        raise ReportError('Invalid fixed Git report baseline')
    before = [read_git_document(root, resolved, path, missing=path == FILES[0]) for path in FILES]
    after = [read_worktree_document(root, path, missing=path == FILES[0]) for path in FILES]
    previous_extra = {name: read_git_document(root, resolved, path, missing=True)
                      for name, path in EXTRA_FILES.items()}
    current_extra = {name: read_worktree_document(root, path, missing=True)
                     for name, path in EXTRA_FILES.items()}
    if observe_manager_versions:
        if manager_version_observations is not None or manager_cache is None:
            raise ReportError('An online manager observation requires only an explicit source cache')
        from official_manager_versions import observe_versions
        old_snapshot, new_snapshot = source_snapshot(before[0]), source_snapshot(after[0])
        try:
            manager_version_observations = observe_versions(old_snapshot, new_snapshot, manager_cache)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Source versions are supplementary. A lookup outage must neither
            # fabricate a numeric code nor prevent the verified data sync.
            print('::warning::Native manager version lookup did not complete; numeric versions remain unconfirmed')
    report = build_report(before[0], after[0], before[1], after[1], before[2], after[2], base_ref=resolved, checks=checks,
                          manager_version_observations=manager_version_observations,
                          **{'before_' + name: value for name, value in previous_extra.items()},
                          **{'after_' + name: value for name, value in current_extra.items()})
    if observe_source_changes:
        from upstream_change_details import observe_changes
        report['source_commit_details'] = observe_changes(report['source_changes'])
        report['summary_markdown'] = render_report(report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--base-ref', default='HEAD')
    parser.add_argument('--report-json', type=Path, required=True)
    parser.add_argument('--report-markdown', type=Path, required=True)
    parser.add_argument('--official-result', choices=sorted(CHECK_STATES), default='success')
    parser.add_argument('--catalog-result', choices=sorted(CHECK_STATES), default='success')
    parser.add_argument('--susfs-result', choices=sorted(CHECK_STATES))
    parser.add_argument('--oplus-result', choices=sorted(CHECK_STATES))
    parser.add_argument('--observe-manager-versions', action='store_true')
    parser.add_argument('--observe-source-changes', action='store_true')
    parser.add_argument('--manager-cache', type=Path)
    args = parser.parse_args(argv)
    if args.observe_manager_versions != (args.manager_cache is not None):
        parser.error('--observe-manager-versions and --manager-cache must be used together')
    try:
        checks = {'official': args.official_result, 'catalog': args.catalog_result}
        checks.update({name: value for name, value in (('susfs', args.susfs_result), ('oplus', args.oplus_result))
                       if value is not None})
        report = repository_report(args.root, args.base_ref, checks=checks,
                                   observe_manager_versions=args.observe_manager_versions, manager_cache=args.manager_cache,
                                   observe_source_changes=args.observe_source_changes)
        for path, content in ((args.report_json, json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n'),
                              (args.report_markdown, report['summary_markdown'])):
            if path.is_symlink() or path.exists() and not path.is_file():
                raise ReportError('Official report outputs must be regular files')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8', newline='\n')
        if os.environ.get('GITHUB_OUTPUT'):
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8', newline='\n') as stream:
                stream.write('report_json=' + str(args.report_json.resolve()) + '\nreport_markdown='
                             + str(args.report_markdown.resolve()) + '\nreport_digest=' + report['digest']
                             + '\nreport_has_changes=' + str(report['has_changes']).lower() + '\n')
        print(json.dumps({'has_changes': report['has_changes'], 'digest': report['digest'],
                          'source_changes': len(report['source_changes']),
                          'catalog_added': len(report['catalog']['added']), 'catalog_removed': len(report['catalog']['removed'])}))
        return 0
    except (OSError, UnicodeError, ValueError, RuntimeError, subprocess.SubprocessError):
        print('::error::Cannot generate a verified before/after official sync report', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
