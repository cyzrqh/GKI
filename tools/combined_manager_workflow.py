"""One visible pipeline, with rows for only the selected managers."""
from __future__ import annotations
import copy
import json
import re
from manager_matrix_layout import KERNEL_BATCHES, MATRIX_LIMIT
from manager_variants import MANAGERS
from workflow_jobs import release_publish_steps, release_tag_concurrency


class SharedSteps(list):
    _gki_shared_steps = True


def expression(value):
    return '${{ ' + value + ' }}'


COMBINED = "needs.select-managers.outputs.combined == 'true'"
VARIANTS = {'variant': expression('fromJSON(needs.select-managers.outputs.active_managers)')}
SELECTION_READY = "needs.select-managers.result == 'success' && needs.select-managers.outputs.active_count != '0'"


def rewrite(value, replacements):
    if isinstance(value, str):
        for before, after in replacements:
            value = value.replace(before, after)
        return value
    if isinstance(value, list):
        return [rewrite(child, replacements) for child in value]
    if isinstance(value, dict):
        return {key: rewrite(child, replacements) for key, child in value.items()}
    return value


def scoped(value):
    if isinstance(value, str):
        value = value.replace('inputs.kernelsu_variant', 'matrix.variant')
        return re.sub(r'needs\.(prepare-matrix|build-sukisu-manager)\.outputs\.(\w+)',
            lambda m: 'needs.' + m[1] + ".outputs[format('{0}_" + m[2] + "', matrix.variant)]", value)
    if isinstance(value, list):
        return [scoped(child) for child in value]
    if isinstance(value, dict):
        return {key: scoped(child) for key, child in value.items()}
    return value


def outputs_by_manager(outputs):
    # Actions omits empty outputs. Unique names prevent matrix completion
    # order from replacing another manager's source or signing identity.
    return {variant + '_' + key: expression("matrix.variant == '" + variant + "' && ("
            + (value.removeprefix('${{ ').removesuffix(' }}') if value else "''") + ") || ''")
            for variant in MANAGERS for key, value in outputs.items()}


def selected_manager_job(original_prepare, *, oplus):
    """Resolve every selected source once, before scheduling expensive work."""
    original_sources = next(step for step in original_prepare['steps'] if step.get('id') == 'sources')
    environment = {key: value for key, value in original_sources['env'].items() if key != 'KSU_VARIANT'}
    environment['MANAGER_SELECTION'] = '${{ inputs.kernelsu_variant }}'
    environment['MANAGER_COMBO'] = '${{ inputs.manager_combo }}'
    if not oplus:
        # The FinaSU kernel requires SUSFS. APK-only builds have no kernel to check.
        environment['ENABLE_SUSFS'] = expression(
            "inputs.operation == '仅编译管理器安装包' || inputs.enable_susfs")
    checkout = next(step for step in original_prepare['steps']
                    if step.get('uses') == 'actions/checkout@v6' and 'repository' not in step.get('with', {}))
    return {
        'name': '选择可构建的管理器', 'if': original_prepare['if'],
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 10,
        'permissions': {'contents': 'read'},
        'outputs': {key: expression('steps.selection.outputs.' + key)
                    for key in ('selection', 'combined', 'active_managers', 'active_count', 'resolution')},
        'steps': [copy.deepcopy(checkout), {
            'name': '固定官方版本并筛选参与构建的管理器', 'id': 'selection',
            'env': environment,
            'run': 'python3 tools/resolve_manager_selection.py --selection "$MANAGER_SELECTION" --tier "$KSU_TIER" \\\n'
                   '  --manager-combo="$MANAGER_COMBO" --custom-ref "$CUSTOM_REF" --susfs "$ENABLE_SUSFS"',
        }],
    }


def require_selection(job):
    dependencies = job.get('needs', [])
    dependencies = [dependencies] if isinstance(dependencies, str) else list(dependencies)
    if 'select-managers' not in dependencies:
        dependencies.append('select-managers')
    job['needs'] = dependencies


def add_combined(workflow, *, oplus):
    from manager_apk_worker import NATIVE_LAYOUT, route_native_jobs, use_native_cache

    root = copy.deepcopy(workflow)
    root['run-name'] = root['run-name'].replace('inputs.kernelsu_variant',
                                                '(inputs.manager_combo || inputs.kernelsu_variant)')
    kernel_id = 'build-oplus-kernel' if oplus else 'build-kernel'
    publish_id = 'verify-oplus-assets' if oplus else 'publish-release'
    jobs = root['jobs']
    original_prepare = copy.deepcopy(jobs['prepare-matrix'])
    use_native_cache(jobs['build-sukisu-lkm'], jobs['build-sukisu-manager'])
    original_manager = copy.deepcopy(jobs['build-sukisu-manager'])
    # Keep a single lightweight discovery stage. Empty active selections are
    # successful no-op runs, so no empty manager matrix reaches a runner.
    jobs = {'select-managers': selected_manager_job(original_prepare, oplus=oplus), **jobs}
    root['jobs'] = jobs
    for name in ('prepare-matrix', 'build-sukisu-lkm', 'build-sukisu-manager', kernel_id):
        jobs[name] = scoped(jobs[name])
        jobs[name].setdefault('env', {})['KSU_VARIANT'] = expression('matrix.variant')
        jobs[name]['env']['GKI_COMBINED_WORKER'] = expression('needs.select-managers.outputs.combined')

    prepare = jobs['prepare-matrix']
    require_selection(prepare)
    prepare['if'] = SELECTION_READY + ' && (' + original_prepare['if'] + ')'
    prepare['name'] = expression(COMBINED + " && format('准备源码与构建目标 · {0}', matrix.variant) || '选择内核版本与补丁月份'")
    prepare['strategy'] = {'fail-fast': False, 'matrix': copy.deepcopy(VARIANTS)}
    prepare['outputs'] = outputs_by_manager(original_prepare['outputs'])
    prepare['outputs'].update({key: expression('steps.selected-layout.outputs.' + key)
        for key in (*KERNEL_BATCHES, 'ddk_build_matrix')})
    sources = next(step for step in prepare['steps'] if step.get('id') == 'sources')
    sources['env']['MANAGER_RESOLUTION'] = '${{ needs.select-managers.outputs.resolution }}'
    sources['run'] = 'python3 tools/resolve_manager_selection.py --source-for "$KSU_VARIANT"'
    prepare['steps'].append({'name': '只展开所选管理器的构建目标', 'id': 'selected-layout',
        'env': {'KERNEL_MATRIX': '${{ steps.matrix.outputs.matrix }}',
                'DDK_MATRIX': '${{ steps.lkm-matrix.outputs.matrix }}',
                'MANAGER_SELECTION': '${{ needs.select-managers.outputs.selection }}',
                'MANAGER_RESOLUTION': '${{ needs.select-managers.outputs.resolution }}'},
        'run': 'python3 tools/manager_matrix_layout.py'})
    ready = "always() && !cancelled() && needs.prepare-matrix.result == 'success'"
    lkm = jobs['build-sukisu-lkm']
    lkm['needs'] = ['select-managers', 'prepare-matrix']
    cold_managers = ' || '.join("(contains(fromJSON(needs.select-managers.outputs.active_managers), '" + variant
        + "') && needs.prepare-matrix.outputs['" + variant.lower() + "_manager_adoption'] == '')" for variant in MANAGERS)
    lkm['if'] = ready + ' && ' + SELECTION_READY + ' && (' + cold_managers + ')'
    lkm['strategy']['matrix'] = '${{ fromJSON(needs.prepare-matrix.outputs.ddk_build_matrix) }}'
    manager = jobs['build-sukisu-manager']
    require_selection(manager)
    manager['if'] = ready + ' && ' + SELECTION_READY + " && (needs.build-sukisu-lkm.result == 'success' || needs.build-sukisu-lkm.result == 'skipped')"
    manager['strategy'] = {'fail-fast': False, 'matrix': copy.deepcopy(VARIANTS)}
    manager['outputs'] = outputs_by_manager(scoped(original_manager['outputs']))
    jobs[NATIVE_LAYOUT] = route_native_jobs(
        lkm, manager, candidate_matrix='needs.prepare-matrix.outputs.ddk_build_matrix', routing='variant',
        adoption={variant: f"needs.prepare-matrix.outputs['{variant.lower()}_manager_adoption']"
                  for variant in MANAGERS})

    kernel = jobs[kernel_id]
    require_selection(kernel)
    kernel_gate = ready + " && needs.build-sukisu-manager.result == 'success'"
    if not oplus:
        kernel_gate += " && inputs.operation == '编译内核'"
    kernel['if'] = kernel_gate
    kernel['strategy']['matrix'] = '${{ fromJSON(needs.prepare-matrix.outputs.kernel_primary) }}'
    if not oplus:
        kernel['strategy']['max-parallel'] = "${{ fromJSON(format('{0}', inputs.max_parallel)) }}"
    if oplus:
        profile = next(s for s in kernel['steps'] if 'OPLUS_PROFILE' in s.get('env', {}))
        before = "profile = profile_identity(strict_json(os.environ['OPLUS_PROFILE'].encode()))"
        after = ("profile_fields = strict_json(os.environ['OPLUS_PROFILE'].encode())\n"
                 "profile_fields.pop('variant')\nprofile = profile_identity(profile_fields)")
        if profile['run'].count(before) != 1:
            raise ValueError('Review the OPlus profile validation before routing managers')
        profile['run'] = profile['run'].replace(before, after, 1)
    kernel['steps'] = SharedSteps(kernel['steps'])
    kernel_jobs = [kernel_id]
    kernel_success = "needs." + kernel_id + ".result == 'success'"
    for index, matrix_name in enumerate(KERNEL_BATCHES[1:], 1):
        suffix = matrix_name.removeprefix('kernel_')
        job_id = kernel_id + '-' + suffix
        count = suffix + '_count'
        prepare['outputs'][count] = expression('steps.selected-layout.outputs.' + count)
        output = 'needs.prepare-matrix.outputs.' + count
        batch = copy.deepcopy(kernel)
        batch['name'] = f'扩展内核批次 {index + 1}（超过 {MATRIX_LIMIT * index} 个目标时执行）'
        batch['if'] += f" && {output} != '0'"
        batch['strategy']['matrix'] = expression('fromJSON(needs.prepare-matrix.outputs.' + matrix_name + ')')
        batch['steps'] = kernel['steps']
        jobs[job_id] = batch
        kernel_jobs.append(job_id)
        kernel_success += (f" && (({output} == '0' && needs.{job_id}.result == 'skipped')"
                           f" || ({output} != '0' && needs.{job_id}.result == 'success'))")
    if not oplus:
        kernel_success = "inputs.operation == '仅编译管理器安装包' || (" + kernel_success + ')'
    release_environment = {
        'MANAGER_SELECTION': '${{ needs.select-managers.outputs.selection }}',
        'MANAGER_RESOLUTION': '${{ needs.select-managers.outputs.resolution }}',
        'RELEASE_PLATFORM': 'oplus' if oplus else 'gki',
        'OPERATION': '编译内核' if oplus else '${{ inputs.operation }}',
    }
    # Pass only the small per-manager identities, not the complete prepare
    # output object: a large full matrix can exceed Linux's per-variable limit.
    for variant in MANAGERS:
        prefix = 'MANAGER_' + re.sub(r'[^A-Za-z0-9]', '_', variant).upper() + '_'
        for field, output, job_name, fallback in (
                ('APK_FILENAME', 'apk_filename', 'build-sukisu-manager', None),
                ('METADATA', 'manager_metadata', 'build-sukisu-manager', None),
                ('EXPECTED_COUNT', 'count', 'prepare-matrix', "'0'"),
                ('FULL_CATALOG', 'full_catalog', 'prepare-matrix', "'false'")):
            value = 'needs.' + job_name + ".outputs['" + variant.lower() + '_' + output + "']"
            release_environment[prefix + field] = expression(value + (' || ' + fallback if fallback else ''))
    if oplus:
        normalized = {variant: variant.lower() for variant in MANAGERS}
        first = ("fromJSON('" + json.dumps(normalized, separators=(',', ':'))
                 + "')[fromJSON(needs.select-managers.outputs.active_managers)[0]]")
        release_environment['OPLUS_MATRIX'] = expression(
            "needs.prepare-matrix.outputs[format('{0}_matrix', " + first + ')]')
    jobs[publish_id] = {
        'name': '核验与发行',
        'needs': ['select-managers', 'prepare-matrix', 'build-sukisu-manager', *kernel_jobs],
        'if': ready + ' && ' + SELECTION_READY + " && needs.build-sukisu-manager.result == 'success' && (" + kernel_success + ')',
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 45,
        'permissions': {'contents': 'write', 'actions': 'write'},
        'concurrency': release_tag_concurrency(),
        'steps': [
            {'name': '检出发布工具', 'uses': 'actions/checkout@v6', 'with': {'persist-credentials': False}},
            {'name': '准备发行内容与签名验证依赖',
             'run': "python3 -c 'import yaml, cryptography' || python3 -m pip install --break-system-packages --disable-pip-version-check PyYAML cryptography"},
            {'name': '收集本次原文件 APK 与内核', 'uses': 'actions/download-artifact@v8',
             'with': {'pattern': '{*.apk,*-AnyKernel3.zip,*-boot*.img}', 'path': 'release-input',
                      'merge-multiple': False, 'skip-decompress': True}},
            {'name': '逐管理器核验并汇总发行文件', 'id': 'selected-release', 'env': release_environment,
             'run': 'python3 tools/prepare_selected_release.py --input release-input --output release-publish'},
            {'name': '上传原文件校验清单', 'uses': 'actions/upload-artifact@v7',
             'with': {'path': 'release-publish/assets/SHA256SUMS.txt', 'archive': False,
                      'if-no-files-found': 'error', 'overwrite': True}},
            *release_publish_steps("steps.selected-release.outputs.publish == 'true'"),
            {'name': '显示构建配置与发行结果', 'if': 'always() && !cancelled()',
             'env': {'PREPARED': '${{ steps.selected-release.outcome }}',
                     'PUBLISH': '${{ steps.selected-release.outputs.publish }}',
                     'RELEASE_RESULT': '${{ steps.release.outcome }}'},
             'run': '''if [ "$PREPARED" = success ]; then
  if [ "$RELEASE_RESULT" = success ]; then
    echo '所选管理器的完整内核目录全部成功，已统一发布 Release。' >> "$GITHUB_STEP_SUMMARY"
  elif [ "$PUBLISH" != true ]; then
    echo '本次构建范围不满足完整目录发行条件，原文件和校验清单在 Actions 下载。' >> "$GITHUB_STEP_SUMMARY"
  else
    echo '文件核验已完成，发行步骤未完成，请查看对应日志。' >> "$GITHUB_STEP_SUMMARY"
  fi
  printf '\\n' >> "$GITHUB_STEP_SUMMARY"
  cat release-publish/release.md >> "$GITHUB_STEP_SUMMARY"
else
  echo '构建产物核验未完成，请查看对应日志。' >> "$GITHUB_STEP_SUMMARY"
fi
'''},
        ],
    }
    return root, None
