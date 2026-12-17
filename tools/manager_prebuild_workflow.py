"""Build official APKs after the repository's upstream checks."""
from __future__ import annotations

from manager_prebuild import STATE_ARTIFACT
from reusable_manager_apk import RECIPE_INPUTS, RECIPE_PATTERNS


OUTPUT = '.github/workflows/prebuild-manager-apks.yml'
NAME = '自动预编译管理器 APK'
STATE_FILE = '${{ runner.temp }}/' + STATE_ARTIFACT
STATE_PREFIX = 'gki-manager-apk-observations-v4-'
STATE_KEY = STATE_PREFIX + '${{ github.run_id }}-${{ github.run_attempt }}'
UPDATER_NAME = '检查并同步官方更新'
UPDATER_PATH = '.github/workflows/check-upstream-updates.yml'
TRUSTED_EVENT = ("(github.event_name == 'push' || github.event_name == 'workflow_dispatch' || "
                 "(github.event_name == 'workflow_run' && "
                 "github.event.workflow_run.head_repository.full_name == github.repository && "
                 f"github.event.workflow_run.path == '{UPDATER_PATH}' && "
                 "(github.event.workflow_run.event == 'schedule' || "
                 "github.event.workflow_run.event == 'workflow_dispatch')))")
DEFAULT = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
CHECK_OUTPUTS = 'needs.check-upstream.outputs.manager_prebuild_'
DISCOVERY_OUTPUTS = ('matrix', 'lkm_matrix', 'pending', 'state', 'state_changed')


def record_job() -> dict:
    # A removed channel needs no build, but saving its absence lets a restored
    # release be detected later. A failed worker can never advance the state.
    recorded = ("needs.prebuild-manager-apks.result == 'success' || "
                "(needs.prebuild-manager-apks.result == 'skipped' && "
                f"{CHECK_OUTPUTS}pending == 'false' && {CHECK_OUTPUTS}state_changed == 'true')")
    return {
        'name': '记录已验证的官方版本状态',
        'needs': ['check-upstream', 'prebuild-manager-apks'],
        'if': f"always() && !cancelled() && {CHECK_OUTPUTS}state != '' && ({recorded})",
        'runs-on': 'ubuntu-24.04',
        'timeout-minutes': 4,
        'permissions': {'contents': 'read', 'actions': 'write'},
        'steps': [
            {'name': '检出验证工具', 'uses': 'actions/checkout@v6',
             'with': {'persist-credentials': False}},
            {'name': '验证已完成的官方版本',
             'env': {'STATE_JSON': '${{ ' + CHECK_OUTPUTS + 'state }}'},
             'run': 'python3 tools/manager_prebuild.py record --state-json "$STATE_JSON" '
                    '--output "$RUNNER_TEMP/gki-manager-apk-observations.json"'},
            {'name': '保存成功版本记录', 'uses': 'actions/cache/save@v5',
             'continue-on-error': True,
             'with': {'path': STATE_FILE, 'key': STATE_KEY}},
        ],
    }


def prebuild_workflow(base: dict) -> dict:
    from manager_apk_worker import create_jobs

    discovery = {
        'name': '确定六种管理器的正式版与最新版',
        'if': TRUSTED_EVENT + ' && ' + DEFAULT,
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 10,
        'outputs': {'manager_prebuild_' + key: '${{ steps.manager-prebuild.outputs.' + key + ' }}'
                    for key in DISCOVERY_OUTPUTS},
        'steps': [
        {'name': '检出版本发现工具', 'uses': 'actions/checkout@v6',
         'with': {'persist-credentials': False}},
        {'name': '恢复已完成的官方 APK 版本记录',
         'uses': 'actions/cache/restore@v5', 'continue-on-error': True, 'timeout-minutes': 2,
         'with': {'path': STATE_FILE, 'key': STATE_KEY, 'restore-keys': STATE_PREFIX}},
        {'name': '选择需要预编译的官方 APK 更新', 'id': 'manager-prebuild',
         'env': {'GH_TOKEN': '${{ github.token }}', 'DEFAULT_BRANCH': '${{ github.event.repository.default_branch }}'},
         'run': 'python3 tools/manager_prebuild.py discover '
                '--previous "$RUNNER_TEMP/gki-manager-apk-observations.json" '
                '--artifact-history-branch "$DEFAULT_BRANCH"'},
        ],
    }
    return {'name': NAME, 'run-name': NAME,
            'on': {'workflow_dispatch': {},
                   'workflow_run': {'workflows': [UPDATER_NAME], 'types': ['completed'], 'branches': ['main']},
                   'push': {'branches': ['main'], 'paths': list(dict.fromkeys(
                       [OUTPUT, 'tools/resolve_build_sources.py', 'tools/sukisu_official_source.py',
                        *RECIPE_INPUTS, *RECIPE_PATTERNS]))}},
            'permissions': {'contents': 'read', 'actions': 'write'},
            'concurrency': {'group': 'gki-official-manager-apk-prebuild', 'cancel-in-progress': False},
            'jobs': {'check-upstream': discovery, **create_jobs(base), 'record-manager-prebuild': record_job()}}
