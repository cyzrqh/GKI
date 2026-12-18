"""Resolve frozen combined sources without rebuilding an identical formal SHA."""
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import resolve_build_sources as sources
import resolve_manager_selection as selection
from approved_manager_builds import LATEST, STABLE
from manager_variants import COMBINED_GROUPS, COMBINED_SELECTION, MANAGERS, public_manager_selection, selected_managers
from sukisu_official_source import SukiSUUnavailable


def source(variant, tier='正式版', reference=None, branch=None):
    channel = selection.effective_tier(tier)
    reference = reference or hashlib.sha1((variant + ('' if channel == 'Stable(标准)' else '@' + channel)).encode()).hexdigest()
    return sources.source_result(reference, sources.REPOSITORIES[variant],
                                 branch or ('v1.0' if channel == 'Stable(标准)' else 'main'), channel)


def resolve(group=COMBINED_SELECTION, missing=(), tier='正式版'):
    def choose(root, variant, channel, custom_ref, susfs, *, live_channel=False):
        if variant in missing:
            raise sources.NoStableRelease('No published official stable release')
        return source(variant, channel)
    with patch.object(selection, 'resolve_sources', side_effect=choose):
        return selection.resolve_selection(group, tier, susfs=True)


def resolve_latest(group=COMBINED_SELECTION, same=(), unreleased=(), *, calls=None):
    """Latest and formal are distinct by default; same chooses a real equal SHA."""
    def choose(root, variant, tier, custom_ref, susfs, *, live_channel=False):
        channel = selection.effective_tier(tier)
        if calls is not None:
            calls.append((variant, channel))
        if channel == 'Stable(标准)' and variant in unreleased:
            raise sources.NoStableRelease('Official repository has no formal release')
        reference = source(variant, '正式版')['ksu_ref'] if variant in same else None
        return source(variant, tier, reference=reference)
    with patch.object(selection, 'resolve_sources', side_effect=choose):
        return selection.resolve_selection(group, '最新版', susfs=True)


class ManagerSelectionTests(unittest.TestCase):
    def test_joint_build_cli_outputs_only_requested_managers_and_freezes_each_once(self):
        expected = ['BakaSU', 'KernelSU', 'FinaSU']
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': ''}), patch.object(selection, '_outputs') as output, \
             patch.object(sources, 'official_selection', return_value=('c' * 40, 'main')) as lookup, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, selection.main(['--selection', 'SukiSU-Nova', '--manager-combo', ' 2＋4 + 6 ',
                                                '--tier', '最新版', '--susfs', 'true']))
        values = output.call_args.args[0]
        self.assertEqual(('2+4+6', 'true', '3'), (values['selection'], values['combined'], values['active_count']))
        self.assertEqual(expected, json.loads(values['active_managers']))
        self.assertEqual(tuple(expected), selection.active_managers('2+4+6', values['resolution']))
        self.assertEqual([(sources.REPOSITORIES[name], LATEST, '') for name in expected],
                         [call.args for call in lookup.call_args_list])
        with self.assertRaises(ValueError):
            selection.active_managers('1+4+6', values['resolution'])

    def test_numbered_joint_build_keeps_requested_latest_even_when_tagged(self):
        calls = []
        receipt = resolve_latest('5+4', same=('KowSU', 'KernelSU'), calls=calls)
        self.assertEqual(['KowSU', 'KernelSU'], receipt['active_managers'])
        self.assertEqual([('KowSU', LATEST), ('KernelSU', LATEST)], calls)
        legacy = resolve_latest(same=('BakaSU',))
        with self.assertRaises(ValueError):
            selection.validate_receipt({**legacy, 'selection': '1+2+3'})

    def test_numbered_nova_outage_does_not_change_joint_output_naming(self):
        with patch.object(selection, 'resolve_sources', side_effect=[
                SukiSUUnavailable('unavailable'), source('KernelSU-Next', '最新版')]), \
             patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': ''}), patch.object(selection, '_outputs') as output, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, selection.main(['--selection', 'BakaSU', '--manager-combo', '1+3', '--tier', '最新版']))
        values = output.call_args.args[0]
        self.assertEqual('true', values['combined'])
        self.assertEqual(('KernelSU-Next',), selection.active_managers('1+3', values['resolution']))

    def test_nova_outage_skips_only_nova_even_when_comparing_against_stable(self):
        group = public_manager_selection(COMBINED_SELECTION)
        for tier, failed in (('最新版', LATEST), ('最新版', STABLE), ('正式版', STABLE)):
            def choose(root, variant, channel, custom_ref, susfs, *, live_channel=False):
                self.assertTrue(live_channel)
                if variant == 'SukiSU' and selection.effective_tier(channel) == failed:
                    raise SukiSUUnavailable('private response')
                return source(variant, channel)

            with self.subTest(tier=tier, failed=failed), patch.object(selection, 'resolve_sources', side_effect=choose):
                receipt = selection.resolve_selection(group, tier, susfs=True)
                active = ('BakaSU', 'KernelSU-Next')
                self.assertEqual(active, selection.active_managers(group, json.dumps(receipt)))
                self.assertEqual({name: source(name, tier) for name in active}, receipt['sources'])
                self.assertEqual([{'variant': 'SukiSU', 'reason': selection.NOVA_UNAVAILABLE_REASON}],
                                 receipt['skipped_managers'])
                self.assertIn('跳过 SukiSU-Nova', selection.selection_summary(receipt))
                self.assertNotIn('private response', json.dumps(receipt))

    def test_nova_outage_cannot_skip_single_custom_dev_or_other_managers(self):
        with patch.object(selection, 'resolve_sources', side_effect=SukiSUUnavailable('offline')):
            for group, tier in (('SukiSU-Nova', '最新版'), ('SukiSU', '正式版'),
                                (COMBINED_SELECTION, 'Custom(自定义)'), (COMBINED_SELECTION, 'Dev(开发)'),
                                ('KowSU + KernelSU + FinaSU', '最新版')):
                with self.subTest(group=group, tier=tier), self.assertRaises(SukiSUUnavailable):
                    selection.resolve_selection(group, tier)

    def test_nova_outage_receipt_rejects_other_managers_or_partial_sources(self):
        for tier in ('最新版', '正式版'):
            for skipped in ('SukiSU', 'BakaSU'):
                row = resolve(missing=(skipped,)) if tier == '正式版' else resolve_latest(same=(skipped,))
                row['skipped_managers'] = [{'variant': skipped, 'reason': selection.NOVA_UNAVAILABLE_REASON}]
                if skipped == 'SukiSU':
                    row['skipped_managers'][0]['latest_source'] = source(skipped, LATEST)
                with self.subTest(tier=tier, skipped=skipped), self.assertRaises(ValueError):
                    selection.validate_receipt(row)

    def test_outage_with_no_other_builds_warns_without_claiming_all_versions_match(self):
        def choose(root, variant, channel, custom_ref, susfs, *, live_channel=False):
            if variant == 'SukiSU':
                raise SukiSUUnavailable('private response')
            return source(variant, channel, reference='a' * 40)

        with patch.object(selection, 'resolve_sources', side_effect=choose), \
                patch.object(selection, '_outputs') as outputs, contextlib.redirect_stderr(io.StringIO()) as errors, \
                contextlib.redirect_stdout(io.StringIO()) as summary:
            self.assertEqual(0, selection.main(['--selection', COMBINED_SELECTION, '--tier', '最新版']))
        self.assertEqual('0', outputs.call_args.args[0]['active_count'])
        self.assertIn('::warning::', errors.getvalue())
        self.assertNotIn('private response', errors.getvalue())
        self.assertIn('本次不编译、不发行', summary.getvalue())
        self.assertNotIn('均与正式版相同', summary.getvalue())

    def test_each_combination_can_skip_first_middle_or_last_without_changing_channel(self):
        for group, requested in COMBINED_GROUPS.items():
            for missing in requested:
                with self.subTest(group=group, missing=missing):
                    receipt = resolve(group, (missing,))
                    expected = tuple(name for name in requested if name != missing)
                    self.assertEqual(expected, selection.active_managers(group, receipt))
                    self.assertEqual([{'variant': missing, 'reason': selection.SKIP_REASON}],
                                     receipt['skipped_managers'])
                    self.assertEqual(set(expected), set(receipt['sources']))
                    self.assertTrue(all(row['effective_ksu_branch'] == 'Stable(标准)'
                                        for row in receipt['sources'].values()))

    def test_all_missing_is_a_successful_empty_plan_with_an_explicit_summary(self):
        for group, requested in COMBINED_GROUPS.items():
            receipt = resolve(group, requested)
            self.assertEqual((), selection.active_managers(group, receipt))
            self.assertEqual({}, receipt['sources'])
            self.assertIn('本次不编译、不发行', selection.selection_summary(receipt))

    def test_missing_single_formal_or_latest_source_is_not_silently_skipped(self):
        for group, tier, missing in (('BakaSU', '正式版', ('BakaSU',)),
                                     (COMBINED_SELECTION, '最新版', ('BakaSU',))):
            with self.subTest(group=group, tier=tier), self.assertRaises(sources.NoStableRelease):
                resolve(group, missing, tier)

    def test_lookup_errors_cannot_be_treated_as_missing_releases(self):
        with patch.object(selection, 'resolve_sources', side_effect=sources.SourceResolutionError('network failure')):
            with self.assertRaisesRegex(sources.SourceResolutionError, 'network failure'):
                selection.resolve_selection(COMBINED_SELECTION, '正式版')

    def test_formal_uses_only_current_official_release_and_skips_missing_tags(self):
        def lookup(repository, channel, custom_ref):
            self.assertEqual(STABLE, channel)
            if repository == sources.REPOSITORIES['BakaSU']:
                raise sources.NoStableRelease('No published official release')
            return 'e' * 40, 'v2.0'

        for susfs in (False, True):
            with self.subTest(susfs=susfs), patch('approved_manager_builds.read_approved') as approved, \
                    patch.object(sources, 'official_selection', side_effect=lookup):
                receipt = selection.resolve_selection(COMBINED_SELECTION, '正式版', susfs=susfs)
            approved.assert_not_called()
            self.assertEqual(['SukiSU', 'KernelSU-Next'], receipt['active_managers'])
            self.assertTrue(all(row['ksu_source_branch'] == 'v2.0' and row['ksu_ref'] == 'e' * 40
                                for row in receipt['sources'].values()))
            self.assertIn(selection.SKIP_REASON, selection.selection_summary(receipt))

    def test_older_missing_stable_receipts_still_validate(self):
        receipt = resolve(missing=('BakaSU',))
        receipt['skipped_managers'][0]['reason'] = selection.LEGACY_SKIP_REASON
        self.assertEqual(('SukiSU', 'KernelSU-Next'), selection.active_managers(COMBINED_SELECTION, receipt))

    def test_invalid_official_response_cannot_be_treated_as_missing_stable(self):
        with patch.object(sources, 'official_selection', side_effect=sources.SourceResolutionError('invalid release')):
            with self.assertRaisesRegex(sources.SourceResolutionError, 'invalid release') as caught:
                selection.resolve_selection(COMBINED_SELECTION, '正式版')
        self.assertNotIsInstance(caught.exception, sources.NoStableRelease)

    def test_latest_uses_same_official_source_as_prebuild_with_or_without_susfs(self):
        repository = sources.REPOSITORIES['KernelSU-Next']
        official = 'f' * 40
        for susfs in (False, True):
            with self.subTest(susfs=susfs), patch('approved_manager_builds.read_approved') as approved, \
                    patch.object(sources, 'official_selection', return_value=(official, 'dev')) as lookup:
                receipt = selection.resolve_selection('KernelSU-Next', '最新版', susfs=susfs)
            approved.assert_not_called()
            lookup.assert_called_once_with(repository, LATEST, '')
            self.assertEqual(receipt['sources']['KernelSU-Next'], source('KernelSU-Next', LATEST, official, 'dev'))

    def test_live_combined_latest_uses_the_current_official_stable_for_skipping(self):
        duplicate = 'e' * 40
        nova = sources.REPOSITORIES['SukiSU']
        baka = sources.REPOSITORIES['BakaSU']

        def select(repository, tier, custom_ref):
            if repository == nova:
                return duplicate, 'main' if tier == LATEST else 'v1.1'
            if repository == baka and tier == STABLE:
                raise sources.NoStableRelease('No published stable')
            return ('f' if tier == LATEST else 'c') * 40, 'dev' if tier == LATEST else 'v1.0'

        for susfs in (False, True):
            with self.subTest(susfs=susfs), patch('approved_manager_builds.read_approved') as approved, \
                    patch.object(sources, 'official_selection', side_effect=select):
                receipt = selection.resolve_selection(COMBINED_SELECTION, '最新版', susfs=susfs)
            approved.assert_not_called()
            self.assertEqual(receipt['active_managers'], ['BakaSU', 'KernelSU-Next'])
            self.assertEqual(receipt['skipped_managers'][0]['stable_source']['ksu_ref'], duplicate)

    def test_receipt_rejects_forged_subsets_sources_and_skip_reasons(self):
        original = resolve(missing=('BakaSU',))
        invalid = []
        for field, value in (('active_managers', ['KernelSU-Next', 'SukiSU']),
                             ('active_managers', ['SukiSU', 'SukiSU']),
                             ('active_managers', ['SukiSU', 'Unknown']),
                             ('skipped_managers', []), ('tier', '最新版')):
            row = copy.deepcopy(original)
            row[field] = value
            invalid.append(row)
        for mutation in ('reason', 'repository', 'commit', 'channel'):
            row = copy.deepcopy(original)
            if mutation == 'reason':
                row['skipped_managers'][0]['reason'] = 'build failed'
            else:
                field = {'repository': 'ksu_repo', 'commit': 'ksu_ref', 'channel': 'effective_ksu_branch'}[mutation]
                row['sources']['SukiSU'][field] = 'invalid'
            invalid.append(row)
        for row in invalid:
            with self.subTest(receipt=row), self.assertRaises(ValueError):
                selection.validate_receipt(row)
        with self.assertRaises(ValueError):
            selection.validate_receipt(original, selection='KowSU + KernelSU + FinaSU')
        with self.assertRaises(ValueError):
            selection.validate_receipt('{"schema_version":1,"schema_version":1}')

    def test_default_plan_keeps_all_requested_managers_and_latest_versions(self):
        for group in COMBINED_GROUPS:
            self.assertEqual(selected_managers(group), selection.active_managers(group))
            receipt = resolve(group, tier='最新版')
            self.assertEqual(list(selected_managers(group)), receipt['active_managers'])
            self.assertEqual([], receipt['skipped_managers'])

    def test_source_worker_uses_the_frozen_receipt_without_another_upstream_lookup(self):
        receipt = resolve(missing=('BakaSU',))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'outputs'
            values = {'MANAGER_RESOLUTION': json.dumps(receipt), 'GITHUB_OUTPUT': str(output)}
            with patch.dict(os.environ, values), patch.object(selection, 'resolve_sources', side_effect=AssertionError('Network re-resolution')):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(0, selection.main(['--source-for', 'SukiSU']))
                result = dict(line.split('=', 1) for line in output.read_text(encoding='utf-8').splitlines())
                self.assertEqual(receipt['sources']['SukiSU'], result)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(1, selection.main(['--source-for', 'BakaSU']))

    def test_all_missing_cli_writes_zero_active_count_and_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            output, summary = Path(directory) / 'output', Path(directory) / 'summary'
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)}):
                with patch.object(selection, 'resolve_sources', side_effect=sources.NoStableRelease('unavailable')):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(0, selection.main(['--selection', COMBINED_SELECTION, '--tier', '正式版']))
            values = dict(line.split('=', 1) for line in output.read_text(encoding='utf-8').splitlines())
            self.assertEqual('0', values['active_count'])
            self.assertEqual('[]', values['active_managers'])
            self.assertIn('本次不编译、不发行', summary.read_text(encoding='utf-8'))


class LatestManagerSelectionTests(unittest.TestCase):
    def test_both_groups_skip_each_identical_sha_position_and_freeze_both_proofs(self):
        for group, requested in COMBINED_GROUPS.items():
            for duplicate in requested:
                calls = []
                with self.subTest(group=group, duplicate=duplicate):
                    receipt = resolve_latest(group, same=(duplicate,), calls=calls)
                    active = [name for name in requested if name != duplicate]
                    self.assertEqual(tuple(active), selection.active_managers(group, receipt))
                    self.assertEqual(set(active), set(receipt['sources']))
                    self.assertEqual([{'variant': duplicate, 'reason': selection.LATEST_STABLE_REASON,
                        'latest_source': source(duplicate, '最新版', reference=source(duplicate)['ksu_ref']),
                        'stable_source': source(duplicate)}], receipt['skipped_managers'])
                    self.assertEqual([(name, tier) for name in requested
                                      for tier in ('Latest(最新)', 'Stable(标准)')], calls)
                    self.assertTrue(all(record['effective_ksu_branch'] == 'Latest(最新)'
                                        for record in receipt['sources'].values()))

    def test_every_identical_latest_is_a_successful_empty_plan_and_explains_why(self):
        for group, requested in COMBINED_GROUPS.items():
            with self.subTest(group=group):
                receipt = resolve_latest(group, same=requested)
                self.assertEqual((), selection.active_managers(group, receipt))
                self.assertEqual({}, receipt['sources'])
                self.assertEqual(list(requested), [row['variant'] for row in receipt['skipped_managers']])
                summary = selection.selection_summary(receipt)
                self.assertIn(selection.LATEST_STABLE_REASON, summary)
                self.assertIn('本次不编译、不发行', summary)
                self.assertNotIn('均未发布正式版', summary)

    def test_missing_formal_release_keeps_latest_for_each_position_in_both_groups(self):
        for group, requested in COMBINED_GROUPS.items():
            for missing in requested:
                with self.subTest(group=group, missing=missing):
                    receipt = resolve_latest(group, unreleased=(missing,))
                    self.assertEqual(list(requested), receipt['active_managers'])
                    self.assertEqual([], receipt['skipped_managers'])
                    self.assertEqual(source(missing, '最新版'), receipt['sources'][missing])

    def test_single_latest_never_performs_a_formal_lookup_even_when_sha_would_match(self):
        for group, requested in COMBINED_GROUPS.items():
            for variant in requested:
                calls = []
                with self.subTest(variant=variant):
                    receipt = resolve_latest(variant, same=(variant,), calls=calls)
                    self.assertEqual([(variant, 'Latest(最新)')], calls)
                    self.assertEqual([variant], receipt['active_managers'])
                    self.assertEqual([], receipt['skipped_managers'])

    def test_equal_version_labels_with_different_shas_do_not_skip(self):
        for group, requested in COMBINED_GROUPS.items():
            def choose(root, variant, tier, custom_ref, susfs, *, live_channel=False):
                return source(variant, tier, branch='v4.3.0')
            with self.subTest(group=group), patch.object(selection, 'resolve_sources', side_effect=choose):
                receipt = selection.resolve_selection(group, '最新版', susfs=True)
            self.assertEqual(list(requested), receipt['active_managers'])
            self.assertEqual([], receipt['skipped_managers'])

    def test_network_or_invalid_formal_lookup_errors_are_not_treated_as_missing(self):
        for group in COMBINED_GROUPS:
            for reason in ('official formal network failure', 'invalid formal response'):
                def choose(root, variant, tier, custom_ref, susfs, *, live_channel=False):
                    if selection.effective_tier(tier) == 'Stable(标准)':
                        raise sources.SourceResolutionError(reason)
                    return source(variant, tier)
                with self.subTest(group=group, reason=reason), patch.object(selection, 'resolve_sources', side_effect=choose):
                    with self.assertRaisesRegex(sources.SourceResolutionError, reason):
                        selection.resolve_selection(group, '最新版', susfs=True)

    def test_proof_schema_tampering_cannot_claim_a_latest_formal_duplicate(self):
        for group, requested in COMBINED_GROUPS.items():
            original = resolve_latest(group, same=(requested[1],))
            for mutation in ('missing_latest', 'missing_stable', 'extra_field', 'reason', 'sha', 'uppercase',
                             'latest_channel', 'stable_channel', 'repo', 'short', 'invalid_ref', 'tier', 'single'):
                row = copy.deepcopy(original)
                skipped = row['skipped_managers'][0]
                if mutation == 'missing_latest': skipped.pop('latest_source')
                elif mutation == 'missing_stable': skipped.pop('stable_source')
                elif mutation == 'extra_field': skipped['version'] = 'latest'
                elif mutation == 'reason': skipped['reason'] = selection.SKIP_REASON
                elif mutation == 'sha': skipped['stable_source'].update(ksu_ref='b' * 40, ksu_short='b' * 7)
                elif mutation == 'uppercase':
                    for name in ('latest_source', 'stable_source'):
                        skipped[name]['ksu_ref'] = skipped[name]['ksu_ref'].upper()
                        skipped[name]['ksu_short'] = skipped[name]['ksu_ref'][:7]
                elif mutation == 'latest_channel': skipped['latest_source']['effective_ksu_branch'] = 'Stable(标准)'
                elif mutation == 'stable_channel': skipped['stable_source']['effective_ksu_branch'] = 'Latest(最新)'
                elif mutation == 'repo': skipped['stable_source']['ksu_repo'] = sources.REPOSITORIES[requested[0]]
                elif mutation == 'short': skipped['stable_source']['ksu_short'] = 'bad'
                elif mutation == 'invalid_ref': skipped['stable_source']['ksu_source_branch'] = '../untrusted'
                elif mutation == 'tier': row['tier'] = '正式版'
                else:
                    row.update(selection=requested[1], active_managers=[], sources={})
                with self.subTest(group=group, mutation=mutation), self.assertRaises((ValueError, sources.SourceResolutionError)):
                    selection.validate_receipt(row)

    def test_source_worker_reuses_latest_receipt_without_second_source_or_formal_lookup(self):
        for group, requested in COMBINED_GROUPS.items():
            receipt = resolve_latest(group, same=(requested[0],))
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'outputs'
                with patch.dict(os.environ, {'MANAGER_RESOLUTION': json.dumps(receipt), 'GITHUB_OUTPUT': str(output)}), \
                        patch.object(selection, 'resolve_sources', side_effect=AssertionError('Second upstream lookup')):
                    for variant in requested[1:]:
                        output.write_text('', encoding='utf-8')
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(0, selection.main(['--source-for', variant]))
                        values = dict(line.split('=', 1) for line in output.read_text('utf-8').splitlines())
                        self.assertEqual(receipt['sources'][variant], values)
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(1, selection.main(['--source-for', requested[0]]))

    def test_all_identical_cli_emits_zero_active_count_and_keeps_skip_evidence(self):
        for group, requested in COMBINED_GROUPS.items():
            with tempfile.TemporaryDirectory() as directory:
                output, summary = Path(directory) / 'outputs', Path(directory) / 'summary'
                def choose(root, variant, tier, custom_ref, susfs, *, live_channel=False):
                    return source(variant, tier, reference=source(variant)['ksu_ref'])
                with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)}), \
                        patch.object(selection, 'resolve_sources', side_effect=choose), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(0, selection.main(['--selection', group, '--tier', '最新版', '--susfs', 'true']))
                values = dict(line.split('=', 1) for line in output.read_text('utf-8').splitlines())
                self.assertEqual('0', values['active_count'])
                self.assertEqual('[]', values['active_managers'])
                receipt = selection.validate_receipt(values['resolution'])
                self.assertEqual(3, len(receipt['skipped_managers']))
                self.assertIn('本次不编译、不发行', summary.read_text('utf-8'))


if __name__ == '__main__':
    unittest.main()
