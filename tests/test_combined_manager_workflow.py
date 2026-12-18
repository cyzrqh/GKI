"""Keep selected managers behind one complete verification/publication gate."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from combined_manager_workflow import add_combined
from generate_workflow import create_workflow
from manager_variants import COMBINED_GROUPS, MANAGERS, selected_managers
from oplus_workflow import create_workflow as create_oplus_workflow


def gate_allows(condition, *, results, overflow_count='0', extra_count='0', operation='编译内核',
                cancelled=False, active_count='3'):
    """Evaluate only the status/input expressions used by the publication job."""
    condition = re.sub(r'needs\.([A-Za-z0-9-]+)\.result',
                       lambda match: repr(results[match[1]]), condition)
    for before, after in (
            ('needs.select-managers.outputs.active_count', repr(active_count)),
            ('needs.prepare-matrix.outputs.overflow_count', repr(overflow_count)),
            ('needs.prepare-matrix.outputs.extra_count', repr(extra_count)),
            ('inputs.operation', repr(operation)),
            ('github.event_name', repr('workflow_dispatch')),
            ('always()', 'True'), ('cancelled()', repr(cancelled))):
        condition = condition.replace(before, after)
    condition = condition.replace('&&', ' and ').replace('||', ' or ')
    condition = re.sub(r'!(?!=)', 'not ', condition)
    return bool(eval(condition, {'__builtins__': {}}, {}))


def strings_in(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from strings_in(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings_in(child)


def selection_value(expression, selection, active=None):
    expression = expression.removeprefix('${{').removesuffix('}}').strip()
    expression = expression.replace('inputs.kernelsu_variant', repr(selection))
    requested = selected_managers(selection)
    active = list(requested) if active is None else active
    expression = expression.replace('needs.select-managers.outputs.combined', repr(str(len(requested) > 1).lower()))
    expression = expression.replace('needs.select-managers.outputs.active_managers', repr(json.dumps(active)))
    expression = expression.replace('&&', ' and ').replace('||', ' or ')
    return eval(expression, {'__builtins__': {}, 'fromJSON': json.loads,
        'format': lambda template, *values: template.format(*values)}, {})


class CombinedReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gki = create_workflow(ROOT)
        cls.release_concurrency = gki['jobs']['publish-release']['concurrency']
        cls.workflows = [(False, add_combined(gki, oplus=False)[0]),
                         (True, add_combined(create_oplus_workflow(ROOT, gki), oplus=True)[0])]

    def publishers(self):
        for oplus, workflow in self.workflows:
            publisher_id = 'verify-oplus-assets' if oplus else 'publish-release'
            yield oplus, workflow, workflow['jobs'][publisher_id]

    def test_gki_filename_package_uses_the_prepared_manager_of_each_matrix_row(self):
        workflow = next(workflow for oplus, workflow in self.workflows if not oplus)
        expected = "${{ needs.prepare-matrix.outputs[format('{0}_manager_package', matrix.variant)] }}"
        for job_id in ('build-kernel', 'build-kernel-overflow', 'build-kernel-extra'):
            with self.subTest(job=job_id):
                self.assertEqual(expected, workflow['jobs'][job_id]['env']['KSU_PACKAGE_NAME'])

    def test_native_matrix_is_selected_after_direct_apk_adoption(self):
        for oplus, workflow in self.workflows:
            with self.subTest(oplus=oplus):
                jobs = workflow['jobs']
                route = jobs['select-native-builds']
                self.assertIn('prepare-matrix', route['needs'])
                layout = next(step for step in route['steps'] if step.get('id') == 'layout')
                self.assertTrue(layout['run'].endswith('--native-only variant'))
                for variant in MANAGERS:
                    adopted = f"needs.prepare-matrix.outputs['{variant.lower()}_manager_adoption']"
                    self.assertIn(f"{adopted} != '' && '{variant}'", layout['env']['ADOPTED'])
                native = jobs['build-sukisu-lkm']
                self.assertEqual('${{ fromJSON(needs.select-native-builds.outputs.native_matrix) }}',
                                 native['strategy']['matrix'])
                self.assertIn("needs.select-native-builds.outputs.native_count != '0'", native['if'])
                upload = next(step for step in jobs['prepare-matrix']['steps']
                              if step['name'] == '上传原始配套 APK')
                self.assertIn("steps.adopt-apk.outputs.manager_apk_reused == 'true'", upload['if'])
                restore = next(step for step in jobs['prepare-matrix']['steps'] if step.get('id') == 'apk-cache')
                version, legacy = restore['with']['restore-keys'].splitlines()
                self.assertIn('apk_version_cache_key', version)
                self.assertIn('apk_cache_key', legacy)

    def test_combined_gki_archives_and_boot_images_follow_the_actual_manager_package(self):
        shell = shutil.which('bash') or shutil.which('sh')
        if not shell and (git := shutil.which('git')):
            candidate = Path(git).parent.parent / 'usr/bin/sh.exe'
            shell = str(candidate) if candidate.is_file() else None
        if not shell:
            self.skipTest('Bash is required to execute the combined filename steps')
        workflow = next(workflow for oplus, workflow in self.workflows if not oplus)
        steps = workflow['jobs']['build-kernel']['steps']
        setup = next(step['run'] for step in steps if step.get('name') == '设置组合构建文件名')
        capture = next(step['run'] for step in steps if step.get('name') == '记录内核实际配置')
        rename = capture.partition('\nfi\n')[0] + '\nfi\n'
        for variant, package, suffix in (
                ('SukiSU', 'com.sukisu.nova', 'SukiSU-Nova'),
                ('SukiSU', 'com.sukisu.ultra', 'SukiSU'),
                ('BakaSU', 'com.bakasu.baka', 'BakaSU'),
                ('KernelSU-Next', 'com.rifsxd.ksunext', 'KernelSU-Next')):
            with self.subTest(variant=variant, package=package), tempfile.TemporaryDirectory(
                    prefix='.manager-suffix-', dir=ROOT / 'tests') as temporary:
                directory = Path(temporary)
                for name in ('kernel-boot.img', 'kernel-boot-gz.img'):
                    (directory / name).write_bytes(b'original image')
                script = ('set -eu\n' + setup + '\n. ./manager.env\n' + rename
                          + 'printf "%s\\n" "$META_FILE"\n')
                result = subprocess.run([shell, '-c', script], cwd=directory,
                    capture_output=True, text=True, encoding='utf-8', timeout=15,
                    env={**os.environ, 'PATH': str(Path(shell).parent) + os.pathsep + os.environ.get('PATH', ''),
                         'BASH_ENV': '', 'KSU_VARIANT': variant,
                         'KSU_PACKAGE_NAME': package, 'GITHUB_ENV': 'manager.env',
                         'GKI_COMBINED_WORKER': 'true', 'META_FILE': 'kernel-AnyKernel3.zip'})
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual('kernel-' + suffix + '-AnyKernel3.zip', result.stdout.strip())
                for ending in ('-boot.img', '-boot-gz.img'):
                    self.assertEqual(b'original image', (directory / ('kernel-' + suffix + ending)).read_bytes())
                    self.assertFalse((directory / ('kernel' + ending)).exists())

    def test_every_needed_kernel_batch_must_succeed_before_any_artifact_verification(self):
        for oplus, _, publisher in self.publishers():
            kernel = 'build-oplus-kernel' if oplus else 'build-kernel'
            overflow = kernel + '-overflow'
            extra = kernel + '-extra'
            self.assertEqual({'select-managers', 'prepare-matrix', 'build-sukisu-manager', kernel, overflow, extra},
                             set(publisher['needs']))
            for second, third in [('0', '0'), ('1', '0'), ('256', '118')]:
                counts = {'overflow_count': second, 'extra_count': third}
                ready = {name: 'success' for name in publisher['needs']}
                if second == '0':
                    ready[overflow] = 'skipped'
                if third == '0':
                    ready[extra] = 'skipped'
                self.assertTrue(gate_allows(publisher['if'], results=ready, **counts))
                for name, expected in ready.items():
                    for result in {'success', 'failure', 'cancelled', 'skipped'} - {expected}:
                        with self.subTest(oplus=oplus, job=name, result=result, **counts):
                            self.assertFalse(gate_allows(publisher['if'], results={**ready, name: result}, **counts))
                self.assertFalse(gate_allows(publisher['if'], results=ready, cancelled=True, **counts))
                self.assertFalse(gate_allows(publisher['if'], results=ready, active_count='0', **counts))

    def test_gki_apk_only_verifies_selected_managers_without_requiring_kernel_jobs(self):
        _, _, publisher = next(self.publishers())
        results = {'select-managers': 'success', 'prepare-matrix': 'success', 'build-sukisu-manager': 'success',
                   'build-kernel': 'skipped', 'build-kernel-overflow': 'skipped', 'build-kernel-extra': 'skipped'}
        self.assertTrue(gate_allows(publisher['if'], results=results, operation='仅编译管理器安装包'))
        for dependency in ('select-managers', 'prepare-matrix', 'build-sukisu-manager'):
            self.assertFalse(gate_allows(publisher['if'], results={**results, dependency: 'failure'},
                                        operation='仅编译管理器安装包'))

    def test_prepare_and_manager_matrices_schedule_exactly_the_selected_group(self):
        for oplus, workflow, _ in self.publishers():
            fields = workflow['on']['workflow_dispatch']['inputs']
            self.assertEqual(list(fields).index('kernelsu_variant') + 1, list(fields).index('manager_combo'))
            self.assertEqual(6, len(fields['kernelsu_variant']['options']))
            self.assertIn('管理器联合编译', fields['manager_combo']['description'])
            self.assertEqual('', fields['manager_combo']['default'])
            self.assertIn('inputs.manager_combo || inputs.kernelsu_variant', workflow['run-name'])
            for selection in (*MANAGERS, '2+4+6', '6+1', '4', '1+2+3+4+5+6'):
                expected = list(selected_managers(selection))
                for name in ('prepare-matrix', 'build-sukisu-manager'):
                    with self.subTest(oplus=oplus, selection=selection, job=name):
                        job = workflow['jobs'][name]
                        self.assertEqual(expected,
                            selection_value(job['strategy']['matrix']['variant'], selection))
                        self.assertEqual('true' if len(expected) > 1 else 'false',
                            selection_value(job['env']['GKI_COMBINED_WORKER'], selection))

    def test_unreleased_members_never_enter_prepare_or_apk_matrices(self):
        for oplus, workflow, _ in self.publishers():
            for selection, requested in COMBINED_GROUPS.items():
                for active in (list(requested[1:]), [requested[-1]], []):
                    for name in ('prepare-matrix', 'build-sukisu-manager'):
                        with self.subTest(oplus=oplus, selection=selection, active=active, job=name):
                            job = workflow['jobs'][name]
                            self.assertIn('select-managers', job['needs'])
                            self.assertEqual(active, selection_value(job['strategy']['matrix']['variant'], selection, active))
                            self.assertIn("needs.select-managers.outputs.active_count != '0'", job['if'])

    def test_latest_duplicates_reuse_the_active_manager_gate_for_every_workflow(self):
        from test_manager_matrix_layout import receipt
        from resolve_manager_selection import active_managers
        for oplus, workflow, publisher in self.publishers():
            for selection, requested in COMBINED_GROUPS.items():
                for active in ([name for name in requested if name != requested[1]], []):
                    resolution = receipt(selection, active, '最新版')
                    selected = list(active_managers(selection, resolution))
                    for name in ('prepare-matrix', 'build-sukisu-manager'):
                        with self.subTest(oplus=oplus, selection=selection, active=active, job=name):
                            job = workflow['jobs'][name]
                            self.assertEqual(selected, selection_value(job['strategy']['matrix']['variant'], selection, selected))
                            self.assertIn("needs.select-managers.outputs.active_count != '0'", job['if'])
                    results = {name: 'success' for name in publisher['needs']}
                    self.assertEqual(bool(selected), gate_allows(publisher['if'], results=results,
                        overflow_count='256', extra_count='1', active_count=str(len(selected))))

    def test_selection_freezes_once_and_prepare_reuses_its_immutable_sources(self):
        for oplus, workflow, _ in self.publishers():
            selector = workflow['jobs']['select-managers']
            self.assertEqual({'contents': 'read'}, selector['permissions'])
            self.assertNotIn('strategy', selector)
            step = next(step for step in selector['steps'] if step.get('id') == 'selection')
            self.assertIn('tools/resolve_manager_selection.py --selection', step['run'])
            self.assertEqual('${{ inputs.kernelsu_variant }}', step['env']['MANAGER_SELECTION'])
            self.assertEqual('${{ inputs.manager_combo }}', step['env']['MANAGER_COMBO'])
            self.assertIn('--manager-combo="$MANAGER_COMBO"', step['run'])
            self.assertEqual('' if oplus else '${{ vars.KSU_CUSTOM_REF }}', step['env']['CUSTOM_REF'])
            self.assertEqual('${{ inputs.enable_susfs }}' if oplus else
                             "${{ inputs.operation == '仅编译管理器安装包' || inputs.enable_susfs }}",
                             step['env']['ENABLE_SUSFS'])
            prepare = workflow['jobs']['prepare-matrix']
            source = next(step for step in prepare['steps'] if step.get('id') == 'sources')
            self.assertEqual('python3 tools/resolve_manager_selection.py --source-for "$KSU_VARIANT"', source['run'])
            self.assertEqual('${{ needs.select-managers.outputs.resolution }}', source['env']['MANAGER_RESOLUTION'])
            layout = next(step for step in prepare['steps'] if step.get('id') == 'selected-layout')
            self.assertEqual(source['env']['MANAGER_RESOLUTION'], layout['env']['MANAGER_RESOLUTION'])
            self.assertEqual('${{ needs.select-managers.outputs.selection }}', layout['env']['MANAGER_SELECTION'])
            self.assertNotIn('tools/resolve_build_sources.py', source['run'])

    def test_one_raw_download_and_one_validation_receive_every_selected_producer_identity(self):
        for oplus, _, publisher in self.publishers():
            with self.subTest(oplus=oplus):
                self.assertNotIn('strategy', tuple(publisher))
                self.assertEqual(self.release_concurrency, publisher['concurrency'])
                self.assertIs(publisher['concurrency']['cancel-in-progress'], False)
                self.assertEqual({'contents': 'write', 'actions': 'write'}, publisher['permissions'])
                self.assertFalse('matrix.variant' in json.dumps(publisher),
                                 'The shared publisher must not depend on a manager matrix')
                downloads = [step for step in publisher['steps']
                             if step.get('uses') == 'actions/download-artifact@v8']
                self.assertEqual(1, len(downloads))
                self.assertEqual('{*.apk,*-AnyKernel3.zip,*-boot*.img}', downloads[0]['with']['pattern'])
                self.assertEqual('release-input', downloads[0]['with']['path'])
                self.assertIs(downloads[0]['with']['skip-decompress'], True)
                verifiers = [step for step in publisher['steps']
                             if 'tools/prepare_selected_release.py' in step.get('run', '')]
                self.assertEqual(1, len(verifiers))
                verifier = verifiers[0]
                self.assertTrue(verifier.get('id'))
                self.assertIn('python3 tools/prepare_selected_release.py --input release-input '
                              '--output release-publish', verifier['run'])
                self.assertNotIn('continue-on-error', verifier)
                environment = {**publisher.get('env', {}), **verifier.get('env', {})}
                # Passing the menu selection unchanged keeps single-manager builds compatible.
                self.assertEqual('${{ needs.select-managers.outputs.selection }}', environment['MANAGER_SELECTION'])
                self.assertEqual('${{ needs.select-managers.outputs.resolution }}', environment['MANAGER_RESOLUTION'])
                self.assertEqual('oplus' if oplus else 'gki', environment['RELEASE_PLATFORM'])
                self.assertEqual('编译内核' if oplus else '${{ inputs.operation }}', environment['OPERATION'])
                for variant in MANAGERS:
                    prefix = 'MANAGER_' + variant.upper().replace('-', '_') + '_'
                    for suffix, job, output in (
                            ('APK_FILENAME', 'build-sukisu-manager', 'apk_filename'),
                            ('METADATA', 'build-sukisu-manager', 'manager_metadata'),
                            ('EXPECTED_COUNT', 'prepare-matrix', 'count'),
                            ('FULL_CATALOG', 'prepare-matrix', 'full_catalog')):
                        value = environment[prefix + suffix]
                        self.assertIn('needs.' + job + '.outputs', value)
                        self.assertIn(variant.lower() + '_' + output, value)
                if oplus:
                    self.assertIn('needs.prepare-matrix.outputs', environment['OPLUS_MATRIX'])
                    self.assertNotIn('matrix.variant', environment['OPLUS_MATRIX'])
                else:
                    self.assertNotIn('OPLUS_MATRIX', environment)

    def test_publisher_static_output_references_match_declared_dependencies(self):
        reference = re.compile(r'needs\.([A-Za-z0-9_-]+)\.outputs(?:\.([A-Za-z0-9_-]+)'
                               r'|\[(?P<quote>[\'"])([A-Za-z0-9_-]+)(?P=quote)\])')
        for oplus, workflow, publisher in self.publishers():
            matches = [match for value in strings_in(publisher) for match in reference.finditer(value)]
            self.assertGreaterEqual(len(matches), 4 * len(MANAGERS))
            for match in matches:
                dependency, output = match[1], match[2] or match[4]
                with self.subTest(oplus=oplus, dependency=dependency, output=output):
                    self.assertIn(dependency, publisher['needs'])
                    # Actions' output object uses normalized property names;
                    # bracketed string keys must match that lowercase spelling.
                    self.assertEqual(output.lower(), output)
                    declared = {key.lower() for key in workflow['jobs'][dependency].get('outputs', {})}
                    self.assertTrue(output in declared, 'Missing dependency output: ' + dependency + '.' + output)

    def test_oplus_matrix_selection_uses_the_selected_declared_lowercase_output(self):
        _, workflow, publisher = next(item for item in self.publishers() if item[0])
        verifier = next(step for step in publisher['steps']
                        if 'tools/prepare_selected_release.py' in step.get('run', ''))
        value = verifier['env']['OPLUS_MATRIX']
        match = re.fullmatch(r'\$\{\{\s*needs\.prepare-matrix\.outputs\[format\('
                             r'(?P<quote>[\'"])(?P<template>.*?)(?P=quote),\s*(?P<selector>.*)\)\]\s*\}\}', value)
        self.assertIsNotNone(match, 'OPlus must select one prepared manager matrix output')
        self.assertEqual('{0}_matrix', match['template'])
        declared = {key.lower() for key in workflow['jobs']['prepare-matrix']['outputs']}
        for selection in (*MANAGERS, '2+4+6', '6+1', '4'):
            requested = list(selected_managers(selection))
            for active in (requested, requested[-1:]):
                with self.subTest(selection=selection, active=active):
                    variant = selection_value(match['selector'], selection, active)
                    output = match['template'].format(variant)
                    self.assertEqual(active[0].lower() + '_matrix', output)
                    self.assertTrue(output in declared, 'Missing prepared OPlus matrix: ' + output)

    def test_unified_checksums_upload_before_the_only_tag_release_and_cleanup(self):
        for oplus, workflow, publisher in self.publishers():
            with self.subTest(oplus=oplus):
                self.assertNotIn('build-checksums', tuple(workflow['jobs']))
                steps = publisher['steps']
                assets_index = next(index for index, step in enumerate(steps)
                    if 'tools/prepare_selected_release.py' in step.get('run', ''))
                verifier_id = steps[assets_index]['id']
                uploads = [(index, step) for index, step in enumerate(steps)
                           if step.get('uses') == 'actions/upload-artifact@v7']
                self.assertEqual(1, len(uploads))
                upload_index, upload = uploads[0]
                self.assertEqual('release-publish/assets/SHA256SUMS.txt', upload['with']['path'])
                self.assertIs(upload['with']['archive'], False)
                self.assertEqual('error', upload['with']['if-no-files-found'])
                self.assertNotIn('continue-on-error', upload)
                self.assertLess(assets_index, upload_index)
                for step_id in ('release-tag', 'release'):
                    matches = [(index, step) for index, step in enumerate(steps)
                               if step.get('id') == step_id]
                    self.assertEqual(1, len(matches))
                    index, step = matches[0]
                    self.assertLess(upload_index, index)
                    self.assertIn("steps." + verifier_id + ".outputs.publish == 'true'", step['if'])
                    # With no failure-status function, Actions also requires the
                    # preceding checksum upload to succeed before publication.
                    self.assertNotRegex(step['if'], r'\b(always|failure|cancelled)\(')
                cleanups = [(index, step) for index, step in enumerate(steps)
                            if 'tools/cleanup_build_artifacts.py' in step.get('run', '')]
                self.assertEqual(1, len(cleanups))
                cleanup_index, cleanup = cleanups[0]
                release_index = next(index for index, step in enumerate(steps)
                                     if step.get('id') == 'release')
                self.assertLess(release_index, cleanup_index)
                self.assertEqual("steps.release.outcome == 'success'", cleanup['if'])
                self.assertEqual(1, sum(step.get('id') == 'release'
                    for job in workflow['jobs'].values() for step in job.get('steps', [])))
                release = steps[release_index]['run']
                self.assertIn('assets=(release-publish/assets/*)', release)
                self.assertIn('release-publish/title.txt', release)
                self.assertIn('release-publish/release.md', release)
                self.assertNotIn('oplus-report/', release)


if __name__ == '__main__':
    unittest.main()
