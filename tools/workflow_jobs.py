"""Build, update, release, and standalone history-cleanup workflow jobs."""
import re


HISTORY_CLEANUP_NAME = '清理历史记录（保留发行及管理器产物）'
MANUAL_SYNC = "github.event_name == 'workflow_dispatch' && inputs.operation == '同步官方更新'"
UPSTREAM_SYNC_PATHS = ('data/kernels.json\ndata/upstream-candidates.json\n'
                       'data/susfs-upstream-candidates.json\nbuild-compatibility.json\n'
                       'config/manager-susfs-pins.json\nconfig/validated-manager-builds.json\n'
                       'data/oplus-upstream-candidates.json\nconfig/oplus-cctv-profiles.json\n'
                       'third_party/cctv-oplus/recipes/*.yml\n')


def successful_cleanup_sweep_step():
    return {
        'name': '自动删除已成功的清理记录',
        'if': 'always() && !cancelled()',
        'continue-on-error': True, 'timeout-minutes': 2,
        'env': {'GH_TOKEN': '${{ github.token }}'},
        'run': 'python3 tools/remove_successful_cleanup_runs.py --repo "$GITHUB_REPOSITORY" --execute',
    }


def cleanup_history_job():
    return {
        'name': HISTORY_CLEANUP_NAME,
        'if': "github.event_name == 'workflow_dispatch' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)",
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 15,
        'permissions': {'contents': 'read', 'actions': 'write'},
        'concurrency': {'group': '${{ github.repository }}-history-cleanup', 'cancel-in-progress': False},
        'steps': [
            {'name': '检出默认分支', 'uses': 'actions/checkout@v6',
             'with': {'ref': '${{ github.event.repository.default_branch }}', 'persist-credentials': False}},
            {'name': '清理旧 Actions 记录及其产物（发行记录和发行版全部保留）',
             'env': {'GH_TOKEN': '${{ github.token }}'},
             'run': '''python3 tools/cleanup_workflow_runs.py \\
  --repo "$GITHUB_REPOSITORY" --workflow all \\
  --keep 0 --exclude-workflow cleanup-build-history.yml --protect-workflow prebuild-manager-apks.yml \\
  --execute --summary "$GITHUB_STEP_SUMMARY"
'''},
        ],
    }


def cleanup_history_workflow():
    return {
        'name': HISTORY_CLEANUP_NAME,
        'run-name': HISTORY_CLEANUP_NAME,
        'on': {'workflow_dispatch': {}},
        'permissions': {'contents': 'read'},
        'jobs': {'cleanup-history': cleanup_history_job()},
    }


def updater_job():
    return {
        'name': '检查上游并按选择手动同步',
        'if': "(github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)",
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 20,
        'permissions': {'contents': 'read', 'pull-requests': 'write', 'actions': 'write'},
        'concurrency': {'group': '${{ github.repository }}-official-sync', 'cancel-in-progress': False},
        'steps': [
            {'name': '检出默认分支', 'uses': 'actions/checkout@v6',
             'with': {'ref': '${{ github.event.repository.default_branch }}', 'fetch-depth': 0, 'persist-credentials': False}},
            {'name': '准备本次来源校验记录',
             'run': '''printf 'GKI_SUSFS_METADATA_CACHE=%s/gki-susfs-sync-%s-%s\\n' "$RUNNER_TEMP" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" >> "$GITHUB_ENV"
'''},
            {'name': '清理上一批已结束的更新检查记录', 'id': 'previous-checks',
             'if': "github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.operation == '仅检查并提醒')",
             'continue-on-error': True, 'timeout-minutes': 2,
             'env': {'GH_TOKEN': '${{ github.token }}'},
             'run': 'python3 tools/remove_previous_update_checks.py --repo "$GITHUB_REPOSITORY" --execute'},
            {'name': '恢复已验证的官方内核版本快照', 'uses': 'actions/cache/restore@v5',
             'with': {'path': '${{ runner.temp }}/gki-kernel-catalog',
                      'key': 'gki-official-catalog-v1-${{ github.run_id }}-${{ github.run_attempt }}',
                      'restore-keys': 'gki-official-catalog-v1-'}},
            {'name': '检查六种管理器与 SUSFS 官方更新', 'id': 'official',
             'continue-on-error': True,
             'env': {'GH_TOKEN': '${{ github.token }}'},
             'run': 'python3 tools/check_official_updates.py --check-only'},
            {'name': '检查 SUSFS 实际构建来源与适配状态', 'id': 'susfs',
             'continue-on-error': True,
             'env': {'OFFICIAL_RESULT': '${{ steps.official.outcome }}',
                     'OFFICIAL_CANDIDATES': '${{ steps.official.outputs.candidates_json }}'},
             'run': '''if [ "$OFFICIAL_RESULT" = success ]; then
  python3 tools/update_susfs_sources.py --check --candidates-json "$OFFICIAL_CANDIDATES" --github-output "$GITHUB_OUTPUT"
else
  python3 tools/update_susfs_sources.py --check --github-output "$GITHUB_OUTPUT"
fi
'''},
            {'name': '检查 Android 官方 GKI 版本', 'id': 'catalog',
             'continue-on-error': True,
             'run': 'python3 tools/update_kernel_catalog.py --check --snapshot-file "$RUNNER_TEMP/gki-kernel-catalog/refs.json" --github-output "$GITHUB_OUTPUT"'},
            {'name': '检查欧加真源码与平台构建目录', 'id': 'oplus',
             'continue-on-error': True,
             'env': {'GH_TOKEN': '${{ github.token }}'},
             'run': 'python3 tools/update_oplus_sources.py --check --github-output "$GITHUB_OUTPUT"'},
            {'name': '保存已验证的官方内核版本快照', 'uses': 'actions/cache/save@v5',
             'if': 'always() && !cancelled()', 'continue-on-error': True,
             'with': {'path': '${{ runner.temp }}/gki-kernel-catalog',
                      'key': 'gki-official-catalog-v1-${{ github.run_id }}-${{ github.run_attempt }}'}},
            {'name': '汇总官方更新', 'id': 'probe',
             'env': {'OFFICIAL_CHANGED': '${{ steps.official.outputs.has_updates }}',
                     'SUKISU_DEFERRED': '${{ steps.official.outputs.sukisu_deferred }}',
                     'CATALOG_CHANGED': '${{ steps.catalog.outputs.has_updates }}',
                     'SUSFS_CHANGED': '${{ steps.susfs.outputs.has_updates }}',
                     'OPLUS_CHANGED': '${{ steps.oplus.outputs.has_updates }}',
                     'OFFICIAL_CANDIDATES': '${{ steps.official.outputs.candidates_json }}',
                     'CATALOG_CANDIDATES': '${{ steps.catalog.outputs.candidates_json }}',
                     'SUSFS_CANDIDATES': '${{ steps.susfs.outputs.candidates_json }}',
                     'OPLUS_CANDIDATES': '${{ steps.oplus.outputs.candidates_json }}',
                     'OFFICIAL_RESULT': '${{ steps.official.outcome }}',
                     'CATALOG_RESULT': '${{ steps.catalog.outcome }}',
                     'SUSFS_RESULT': '${{ steps.susfs.outcome }}',
                     'OPLUS_RESULT': '${{ steps.oplus.outcome }}'},
             'run': '''python3 - <<'PY'
import hashlib,json,os
official_ok = os.environ['OFFICIAL_RESULT'] == 'success'
catalog_ok = os.environ['CATALOG_RESULT'] == 'success'
susfs_ok = os.environ['SUSFS_RESULT'] == 'success'
oplus_ok = os.environ['OPLUS_RESULT'] == 'success'
changed = ((official_ok and os.environ['OFFICIAL_CHANGED'] == 'true') or
           (catalog_ok and os.environ['CATALOG_CHANGED'] == 'true') or
           (susfs_ok and os.environ['SUSFS_CHANGED'] == 'true') or
           (oplus_ok and os.environ['OPLUS_CHANGED'] == 'true'))
snapshot = [json.loads(os.environ['OFFICIAL_CANDIDATES']) if official_ok else None,
            json.loads(os.environ['CATALOG_CANDIDATES']) if catalog_ok else [],
            json.loads(os.environ['SUSFS_CANDIDATES']) if susfs_ok else None,
            json.loads(os.environ['OPLUS_CANDIDATES']) if oplus_ok else None,
            {'official_ok': official_ok, 'catalog_ok': catalog_ok,
             'susfs_ok': susfs_ok, 'oplus_ok': oplus_ok}]
deferred = os.environ.get('SUKISU_DEFERRED') == 'true'
if deferred:
    snapshot[-1]['sukisu_deferred'] = True
digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
    output.write(f"has_updates={str(changed).lower()}\\nheads_marker=<!-- gki-official-heads:sha256={digest} -->\\n")
    output.write(f"partial_failure={str(not (official_ok and catalog_ok and susfs_ok and oplus_ok)).lower()}\\n")
PY
'''},
            {'name': '恢复管理器版本号的官方 Git 历史', 'uses': 'actions/cache/restore@v5',
             'if': "steps.probe.outputs.has_updates == 'true'", 'continue-on-error': True,
             'with': {'path': '${{ runner.temp }}/gki-manager-version-history',
                      'key': 'gki-manager-version-history-v1-${{ github.run_id }}-${{ github.run_attempt }}',
                      'restore-keys': 'gki-manager-version-history-v1-'}},
            {'name': '分别准备各来源，失败来源回滚', 'id': 'prepare-sources',
             'if': "steps.probe.outputs.has_updates == 'true'",
             'env': {'GH_TOKEN': '${{ github.token }}',
                     'OFFICIAL_RESULT': '${{ steps.official.outcome }}',
                     'CATALOG_RESULT': '${{ steps.catalog.outcome }}',
                     'SUSFS_RESULT': '${{ steps.susfs.outcome }}',
                     'OPLUS_RESULT': '${{ steps.oplus.outcome }}',
                     'OFFICIAL_CHANGED': '${{ steps.official.outputs.has_updates }}',
                     'CATALOG_CHANGED': '${{ steps.catalog.outputs.has_updates }}',
                     'SUSFS_CHANGED': '${{ steps.susfs.outputs.has_updates }}',
                     'OPLUS_CHANGED': '${{ steps.oplus.outputs.has_updates }}',
                     'OFFICIAL_CANDIDATES': '${{ steps.official.outputs.candidates_json }}',
                     'CATALOG_CANDIDATES': '${{ steps.catalog.outputs.candidates_json }}',
                     'SUSFS_CANDIDATES': '${{ steps.susfs.outputs.candidates_json }}',
                     'OPLUS_CANDIDATES': '${{ steps.oplus.outputs.candidates_json }}'},
             'run': ('python3 tools/prepare_source_updates.py --root . --report-dir "$RUNNER_TEMP" '
                     '--github-output "$GITHUB_OUTPUT"')},
            {'name': '恢复管理器配套验证的官方源码缓存', 'uses': 'actions/cache/restore@v5',
             'if': MANUAL_SYNC + " && steps.official.outcome == 'success'",
             'continue-on-error': True,
             'with': {'path': '${{ runner.temp }}/gki-manager-compatibility',
                      'key': 'gki-manager-compatibility-v1-${{ github.run_id }}-${{ github.run_attempt }}',
                      'restore-keys': 'gki-manager-compatibility-v1-'}},
            {'name': '分别验证管理器版本并保留已有可用版本', 'id': 'manager-approval',
             'if': MANUAL_SYNC + " && steps.official.outcome == 'success' && steps.prepare-sources.outputs.official_result != 'failure'",
             'env': {'GH_TOKEN': '${{ github.token }}',
                     'SUKISU_DEFERRED': '${{ steps.official.outputs.sukisu_deferred }}'},
             'run': '''python3 tools/verify_manager_update.py --root . --sources data/upstream-candidates.json \\
  --source-cache "$RUNNER_TEMP/gki-manager-compatibility" \\
  --compatibility-report "$RUNNER_TEMP/manager-compatibility.json"
'''},
            {'name': '汇总可用更新与待重试来源', 'id': 'update',
             'if': "steps.probe.outputs.has_updates == 'true' || steps.manager-approval.outputs.approved_changed == 'true'",
             'env': {'GH_TOKEN': '${{ github.token }}',
                     'PREPARED_PARTIAL': '${{ steps.prepare-sources.outputs.partial_failure }}',
                     'SUKISU_DEFERRED': '${{ steps.official.outputs.sukisu_deferred }}',
                     'SUSFS_CHANGED': '${{ steps.susfs.outputs.has_updates }}',
                     'OPLUS_CHANGED': '${{ steps.oplus.outputs.has_updates }}',
                     'OFFICIAL_CANDIDATES': '${{ steps.official.outputs.candidates_json }}',
                     'CATALOG_CANDIDATES': '${{ steps.catalog.outputs.candidates_json }}',
                     'SUSFS_CANDIDATES': '${{ steps.susfs.outputs.candidates_json }}',
                     'OPLUS_CANDIDATES': '${{ steps.oplus.outputs.candidates_json }}',
                     'HEADS_MARKER': '${{ steps.probe.outputs.heads_marker }}',
                     'SYNC_PATHS': UPSTREAM_SYNC_PATHS,
                     'OFFICIAL_RESULT': '${{ steps.prepare-sources.outputs.official_result || steps.official.outcome }}',
                     'CATALOG_RESULT': '${{ steps.prepare-sources.outputs.catalog_result || steps.catalog.outcome }}',
                     'SUSFS_RESULT': '${{ steps.prepare-sources.outputs.susfs_result || steps.susfs.outcome }}',
                     'OPLUS_RESULT': '${{ steps.prepare-sources.outputs.oplus_result || steps.oplus.outcome }}'},
             'run': '''set -euo pipefail
python3 tools/official_sync_report.py --root . --base-ref HEAD \\
  --report-json "$RUNNER_TEMP/official-sync-report.json" \\
  --report-markdown "$RUNNER_TEMP/official-sync-report.md" \\
  --observe-manager-versions --manager-cache "$RUNNER_TEMP/gki-manager-version-history" \\
  --observe-source-changes \\
  --official-result "$OFFICIAL_RESULT" --catalog-result "$CATALOG_RESULT" \\
  --susfs-result "$SUSFS_RESULT" --oplus-result "$OPLUS_RESULT"
python3 - <<'PY'
import hashlib,json,os,pathlib,subprocess,sys
sys.path.insert(0, 'tools')
from official_sync_report import report_preview
path = pathlib.Path(os.environ['RUNNER_TEMP']) / 'official-update.md'
official_ok = os.environ['OFFICIAL_RESULT'] == 'success'
catalog_ok = os.environ['CATALOG_RESULT'] == 'success'
susfs_ok = os.environ['SUSFS_RESULT'] == 'success'
oplus_ok = os.environ['OPLUS_RESULT'] == 'success'
official_status = '检查完成' if official_ok else '检查失败，未确认有无更新'
if os.environ.get('SUKISU_DEFERRED') == 'true' and official_ok:
    official_status = 'SukiSU-Nova 暂不可用，保留其原记录和配套版本。其余来源已检查，可单独同步'
status = ('管理器/SUSFS 官方源：' + official_status +
          '；Android GKI：' + ('检查完成' if catalog_ok else '检查失败，未确认有无更新') +
          '；SUSFS 构建来源：' + ('检查完成' if susfs_ok else '检查失败，未确认有无更新') +
          '；欧加真：' + ('检查完成' if oplus_ok else '检查失败，未确认有无更新'))
if not (official_ok and catalog_ok and susfs_ok and oplus_ok):
    status += '。本次仅提交成功检查部分的候选；失败部分须重试，不能视为全部官方源已检查。'
paths = os.environ['SYNC_PATHS'].splitlines()
diff = subprocess.check_output(['git', 'diff', '--binary', 'HEAD', '--', *paths])
added = subprocess.check_output(['git', 'ls-files', '--others', '--exclude-standard', '-z', '--', *paths])
marker_input = os.environ['HEADS_MARKER'].encode() + diff
for name in filter(None, added.decode('utf-8').split('\\0')):
    marker_input += name.encode() + hashlib.sha256(pathlib.Path(name).read_bytes()).digest()
if os.environ['PREPARED_PARTIAL'] == 'true':
    # A partial PR must not masquerade as an already-prepared complete snapshot.
    # A later successful retry then refreshes that PR with its missing sources.
    state = [os.environ[name + '_RESULT'] for name in ('OFFICIAL', 'CATALOG', 'SUSFS', 'OPLUS')]
    marker_input += json.dumps(state).encode()
marker = '<!-- gki-official-heads:sha256=' + hashlib.sha256(marker_input).hexdigest() + ' -->'
body = ('<!-- gki-upstream-sync:v1 -->\\n' + marker + '\\n\\n'
        '# 上游来源更新\\n\\n本 PR 跟踪六种管理器、SUSFS、Android GKI 和当前欧加真方案的对应来源。\\n\\n'
        + status + '\\n\\n'
        '本 PR 只准备待同步的数据，不会因检查而自动合并。请在 Actions 的“检查并同步官方更新”中选择“同步官方更新”，同步通过配套校验的管理器版本和其它来源数据。\\n\\n'
        + report_preview((path.parent / 'official-sync-report.md').read_text(encoding='utf-8')))
manager_report = path.parent / 'manager-compatibility.md'
if manager_report.is_file():
    body += '\\n\\n' + report_preview(manager_report.read_text(encoding='utf-8'))
path.write_text(body,encoding='utf-8')
with open(os.environ['GITHUB_OUTPUT'],'a') as output:
    changed = bool(diff or added)
    output.write(f'has_updates={str(changed).lower()}\\nbody_path={path}\\nheads_marker={marker}\\ntitle=Update official sources and GKI kernel catalog\\n')
PY
'''},
            {'name': '检查更新分支归属和已有 PR', 'id': 'guard',
             'if': "steps.update.outputs.has_updates == 'true'",
             'env': {'GH_TOKEN': '${{ github.token }}', 'HEADS_MARKER': '${{ steps.update.outputs.heads_marker }}',
                     'DEFAULT_BRANCH': '${{ github.event.repository.default_branch }}'},
             'run': 'python3 tools/upstream_pr_guard.py --heads-marker "$HEADS_MARKER" --base "$DEFAULT_BRANCH" --github-output "$GITHUB_OUTPUT"'},
            {'name': '缓存管理器版本号的官方 Git 历史', 'uses': 'actions/cache/save@v5',
             'if': "always() && !cancelled() && steps.update.outcome == 'success'", 'continue-on-error': True,
             'with': {'path': '${{ runner.temp }}/gki-manager-version-history',
                      'key': 'gki-manager-version-history-v1-${{ github.run_id }}-${{ github.run_attempt }}'}},
            {'name': '检查更新令牌', 'if': "steps.update.outputs.has_updates == 'true'",
             'env': {'SYNC_TOKEN': '${{ secrets.UPSTREAM_SYNC_TOKEN }}'},
             'run': 'test -n "$SYNC_TOKEN" || { echo "::error::请配置 UPSTREAM_SYNC_TOKEN 以自动同步官方更新"; exit 1; }'},
            {'name': '创建或更新官方源 PR', 'id': 'pr', 'if': "steps.update.outputs.has_updates == 'true' && steps.guard.outputs.already_pending != 'true'",
             'uses': 'peter-evans/create-pull-request@v8',
             'with': {'token': '${{ secrets.UPSTREAM_SYNC_TOKEN }}', 'branch': 'automation/upstream-sync',
                      'base': '${{ github.event.repository.default_branch }}',
                      'title': '${{ steps.update.outputs.title }}', 'body-path': '${{ steps.update.outputs.body_path }}',
                      'commit-message': 'Track official source updates and new GKI kernels',
                      'add-paths': UPSTREAM_SYNC_PATHS}},
            {'name': '复核候选提交并执行手动同步', 'id': 'sync',
             'if': MANUAL_SYNC + " && steps.update.outputs.has_updates == 'true' && steps.probe.outputs.partial_failure != 'true' && steps.prepare-sources.outputs.partial_failure != 'true' && (steps.pr.outputs.pull-request-number != '' || steps.guard.outputs.already_pending == 'true')",
             'env': {'GH_TOKEN': '${{ secrets.UPSTREAM_SYNC_TOKEN }}',
                     'SUKISU_DEFERRED': '${{ steps.official.outputs.sukisu_deferred }}',
                     'CREATED_PR_NUMBER': '${{ steps.pr.outputs.pull-request-number }}',
                     'EXISTING_PR_URL': '${{ steps.guard.outputs.pull_request_url }}',
                     'DEFAULT_BRANCH': '${{ github.event.repository.default_branch }}'},
             'run': '''set -euo pipefail
number="${CREATED_PR_NUMBER:-${EXISTING_PR_URL##*/}}"
python3 tools/auto_merge_official_update.py --pull-request "$number" --base "$DEFAULT_BRANCH" \\
  --source-cache "$RUNNER_TEMP/gki-manager-compatibility" \\
  --compatibility-report "$RUNNER_TEMP/manager-merge-compatibility.json"
'''},
            {'name': '保存管理器配套验证的官方源码缓存', 'uses': 'actions/cache/save@v5',
             'if': "always() && !cancelled() && steps.manager-approval.outcome != 'skipped'", 'continue-on-error': True,
             'with': {'path': '${{ runner.temp }}/gki-manager-compatibility',
                      'key': 'gki-manager-compatibility-v1-${{ github.run_id }}-${{ github.run_attempt }}'}},
            {'name': '仅发送待手动同步的更新提醒', 'id': 'notify',
             'if': "always() && !cancelled() && steps.update.outcome == 'success' && steps.sync.outputs.merged != 'true' && (steps.pr.outputs.pull-request-number != '' || steps.guard.outputs.already_pending == 'true')",
             'env': {'GH_TOKEN': '${{ github.token }}',
                     'PR_REFERENCE': '${{ steps.pr.outputs.pull-request-number || steps.guard.outputs.pull_request_url }}',
                     'PREVIOUS_PRS': '${{ steps.guard.outputs.previous_pr_numbers }}',
                     'NOTICE_STATE': 'pending',
                     'DEFAULT_BRANCH': '${{ github.event.repository.default_branch }}'},
             'run': '''python3 tools/notify_official_sync.py --report "$RUNNER_TEMP/official-sync-report.json" \\
  --pull-request "$PR_REFERENCE" --state "$NOTICE_STATE" --base "$DEFAULT_BRANCH" \\
  --previous-prs "$PREVIOUS_PRS" --summary-output "$RUNNER_TEMP/new-official-notices.md"
'''},
            {'name': '记录检查结果',
             'if': 'always() && !cancelled()',
             'env': {'PR_URL': '${{ steps.sync.outputs.pull_request_url || steps.pr.outputs.pull-request-url }}',
                     'SYNC_MERGED': '${{ steps.sync.outputs.merged }}',
                     'REQUESTED_OPERATION': '${{ inputs.operation }}',
                     'SYNC_COMMIT': '${{ steps.sync.outputs.merge_commit }}',
                     'HAS_UPDATES': '${{ steps.update.outputs.has_updates || steps.probe.outputs.has_updates }}',
                     'PENDING_MANAGERS': '${{ steps.manager-approval.outputs.pending_slots }}',
                     'EXISTING_PR': '${{ steps.guard.outputs.pull_request_url }}',
                     'SUKISU_DEFERRED': '${{ steps.official.outputs.sukisu_deferred }}',
                     'OFFICIAL_RESULT': '${{ steps.prepare-sources.outputs.official_result || steps.official.outcome }}',
                     'CATALOG_RESULT': '${{ steps.prepare-sources.outputs.catalog_result || steps.catalog.outcome }}',
                     'SUSFS_RESULT': '${{ steps.prepare-sources.outputs.susfs_result || steps.susfs.outcome }}',
                     'OPLUS_RESULT': '${{ steps.prepare-sources.outputs.oplus_result || steps.oplus.outcome }}'},
             'run': '''if [ "$SYNC_MERGED" = true ]; then
  printf '你手动触发的官方更新已同步：%s（提交 %s）。本次没有编译。\\n' "$PR_URL" "$SYNC_COMMIT" >> "$GITHUB_STEP_SUMMARY"
elif [ -n "$PR_URL" ]; then
  printf '已发现官方更新，等待你手动同步：%s\\n' "$PR_URL" >> "$GITHUB_STEP_SUMMARY"
elif [ -n "$EXISTING_PR" ]; then
  printf '官方更新仍待同步，请查看校验或合并步骤：%s\\n' "$EXISTING_PR" >> "$GITHUB_STEP_SUMMARY"
elif [ -n "$PENDING_MANAGERS" ] && [ "$PENDING_MANAGERS" != 0 ]; then
  printf '有 %s 个管理器版本仍待适配，继续使用已验证的版本。\\n' "$PENDING_MANAGERS" >> "$GITHUB_STEP_SUMMARY"
elif [ "$SUKISU_DEFERRED" != true ] && [ "$OFFICIAL_RESULT" = success ] && [ "$CATALOG_RESULT" = success ] && [ "$SUSFS_RESULT" = success ] && [ "$OPLUS_RESULT" = success ] && [ "$HAS_UPDATES" = false ]; then
  echo '未发现新的管理器、SUSFS、GKI 或欧加真来源更新。' >> "$GITHUB_STEP_SUMMARY"
elif [ "$HAS_UPDATES" = true ]; then
  echo '已发现官方更新；请查看待同步 PR，或检查分支归属、令牌及 PR 步骤。' >> "$GITHUB_STEP_SUMMARY"
fi
if [ "$SUKISU_DEFERRED" = true ]; then
  echo 'SukiSU-Nova 官方源暂不可用。本次保留其原记录、配套版本和 SUSFS 引用，其余来源独立处理。' >> "$GITHUB_STEP_SUMMARY"
fi
if [ -f "$RUNNER_TEMP/new-official-notices.md" ]; then
  cat "$RUNNER_TEMP/new-official-notices.md" >> "$GITHUB_STEP_SUMMARY"
elif [ -f "$RUNNER_TEMP/official-sync-report.md" ]; then
  printf '\\n' >> "$GITHUB_STEP_SUMMARY"
  cat "$RUNNER_TEMP/official-sync-report.md" >> "$GITHUB_STEP_SUMMARY"
fi
if [ -f "$RUNNER_TEMP/manager-compatibility.md" ]; then
  printf '\\n' >> "$GITHUB_STEP_SUMMARY"
  cat "$RUNNER_TEMP/manager-compatibility.md" >> "$GITHUB_STEP_SUMMARY"
fi
if [ -f "$RUNNER_TEMP/manager-merge-compatibility.md" ]; then
  printf '\\n' >> "$GITHUB_STEP_SUMMARY"
  cat "$RUNNER_TEMP/manager-merge-compatibility.md" >> "$GITHUB_STEP_SUMMARY"
fi
if [ -f "$RUNNER_TEMP/source-preparation.md" ]; then
  cat "$RUNNER_TEMP/source-preparation.md" >> "$GITHUB_STEP_SUMMARY"
fi
if [ "$OFFICIAL_RESULT" != success ] || [ "$CATALOG_RESULT" != success ] || [ "$SUSFS_RESULT" != success ] || [ "$OPLUS_RESULT" != success ]; then
  printf '\\n部分来源检查未完成：管理器/SUSFS=%s，Android GKI=%s，SUSFS构建来源=%s，欧加真=%s。失败部分须重试；不能确认全部来源是否更新。\\n' "$OFFICIAL_RESULT" "$CATALOG_RESULT" "$SUSFS_RESULT" "$OPLUS_RESULT" >> "$GITHUB_STEP_SUMMARY"
fi
if [ "$GITHUB_EVENT_NAME" = workflow_dispatch ] && [ "$REQUESTED_OPERATION" = '同步官方更新' ] && [ "$HAS_UPDATES" = true ] && [ "$SYNC_MERGED" != true ]; then
  echo '::error::已请求同步，但待更新的内容没有合并。请查看来源检查和合并步骤。'
  exit 1
fi
'''},
            successful_cleanup_sweep_step(),
            {'name': '提示未完成的官方检查',
             'if': "always() && !cancelled() && (steps.official.outcome == 'failure' || steps.catalog.outcome == 'failure' || steps.susfs.outcome == 'failure' || steps.oplus.outcome == 'failure' || steps.prepare-sources.outputs.partial_failure == 'true')",
             'run': '''echo '::error::部分官方源检查失败；请查看失败步骤并重试。仅成功检查部分可以准备待同步数据。'
exit 1
'''},
        ],
    }


def updater_workflow():
    job = updater_job()
    return {
        'name': '检查并同步官方更新',
        'run-name': "${{ inputs.operation || '检查上游并提醒' }}",
        # GitHub cron uses UTC: 04:00/16:00 are 12:00/00:00 in Asia/Shanghai.
        'on': {'schedule': [{'cron': '0 4,16 * * *'}], 'workflow_dispatch': {'inputs': {
            'operation': {'description': '检查只准备更新并提醒；同步才会合并',
                          'required': True, 'type': 'choice',
                          'options': ['仅检查并提醒', '同步官方更新'], 'default': '仅检查并提醒'}}}},
        'permissions': {'contents': 'read'},
        'jobs': {'check-upstream': job,
                 # release events use the tagged commit's workflow. Existing
                 # releases predate the new receiver, so reuse the established
                 # schedule as a fallback without another polling run record.
                 'reorder-old-release-tags': {
                     **reorder_release_workflow()['jobs']['reorder'],
                     'name': '补排旧发行版的遗留标签',
                     'if': "github.event_name == 'schedule'",
                 }},
    }


def release_publish_steps(condition: str, assets_directory='release-publish/assets',
                          notes_file='release-publish/release.md', title_file='release-publish/title.txt'):
    """Publish only caller-verified native assets under the shared run rules."""
    if not isinstance(condition, str) or not condition:
        raise ValueError('A release publish condition is required')
    for path in (assets_directory, notes_file, title_file):
        if (not isinstance(path, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_./-]*', path)
                or path.startswith('/') or any(part in ('', '.', '..') for part in path.split('/'))):
            raise ValueError('Release publishing requires safe relative workspace paths')
    publish = '''set -euo pipefail
title="$(cat release-publish/title.txt)"
retry_release() {
  local max_attempts="$1"
  shift
  local attempt=1
  local delay
  while true; do
    if "$@"; then
      return 0
    fi
    if [ "$attempt" -ge "$max_attempts" ]; then
      return 1
    fi
    if [ -n "${GKI_RELEASE_RETRY_DELAY_SECONDS:-}" ]; then
      delay="$GKI_RELEASE_RETRY_DELAY_SECONDS"
    else
      case "$attempt" in
        1) delay=15 ;;
        2) delay=30 ;;
        3) delay=60 ;;
        *) delay=90 ;;
      esac
    fi
    echo "::warning::Release command failed on attempt ${attempt}/${max_attempts}; retrying in ${delay}s: $1" >&2
    attempt=$((attempt + 1))
    if [ "$delay" -gt 0 ]; then
      sleep "$delay"
    fi
  done
}
if [ "$RELEASE_EXISTS" != true ]; then
  create_attempt=1
  while true; do
    if gh release create "$RELEASE_TAG" --repo "$GITHUB_REPOSITORY" --target "$GITHUB_SHA" \\
      --draft --title "$title" --notes-file release-publish/release.md; then
      break
    fi
    if [ "$create_attempt" -ge 4 ]; then
      exit 1
    fi
    if gh release view "$RELEASE_TAG" --repo "$GITHUB_REPOSITORY" >/dev/null 2>&1; then
      break
    fi
    delay="${GKI_RELEASE_RETRY_DELAY_SECONDS:-$((create_attempt * 15))}"
    echo "::warning::gh release create failed on attempt ${create_attempt}/4; retrying in ${delay}s" >&2
    create_attempt=$((create_attempt + 1))
    if [ "$delay" -gt 0 ]; then
      sleep "$delay"
    fi
  done
fi
assets=(release-publish/assets/*)
batch_size="${GKI_RELEASE_UPLOAD_BATCH_SIZE:-15}"
batch_pause="${GKI_RELEASE_UPLOAD_PAUSE_SECONDS:-6}"
total="${#assets[@]}"
offset=0
while [ "$offset" -lt "$total" ]; do
  batch=("${assets[@]:offset:batch_size}")
  retry_release 5 gh release upload "$RELEASE_TAG" "${batch[@]}" --clobber --repo "$GITHUB_REPOSITORY"
  offset=$((offset + batch_size))
  if [ "$offset" -lt "$total" ] && [ "$batch_pause" -gt 0 ]; then
    sleep "$batch_pause"
  fi
done
retry_release 4 gh release edit "$RELEASE_TAG" --draft=false --latest --title "$title" \\
  --notes-file release-publish/release.md --repo "$GITHUB_REPOSITORY"
url="https://github.com/$GITHUB_REPOSITORY/releases/tag/$RELEASE_TAG"
printf 'release_tag=%s\\n' "$RELEASE_TAG" >> "$GITHUB_OUTPUT"
printf 'release_url=%s\\n' "$url" >> "$GITHUB_OUTPUT"
printf '直接下载 APK、AK3 及详细构建配置：[打开 Release](%s)\\n' "$url" >> "$GITHUB_STEP_SUMMARY"
'''
    publish = (publish.replace('release-publish/assets', assets_directory)
               .replace('release-publish/release.md', notes_file)
               .replace('release-publish/title.txt', title_file))
    return [
        {'name': '分配递增发行标签并绑定本次构建', 'id': 'release-tag', 'if': condition,
         'env': {'GH_TOKEN': '${{ secrets.UPSTREAM_SYNC_TOKEN || github.token }}'},
         'run': 'python3 tools/release_tags.py allocate --notes ' + notes_file},
        {'name': '发布独立安装包和刷机包', 'id': 'release', 'if': condition,
         'env': {'GH_TOKEN': '${{ secrets.UPSTREAM_SYNC_TOKEN || github.token }}',
                 'RELEASE_TAG': '${{ steps.release-tag.outputs.release_tag }}',
                 'RELEASE_EXISTS': '${{ steps.release-tag.outputs.release_exists }}'}, 'run': publish},
        {'name': '核对原文件并清理发布中转包', 'if': "steps.release.outcome == 'success'",
         'env': {'GH_TOKEN': '${{ github.token }}', 'RELEASE_TAG': '${{ steps.release.outputs.release_tag }}'},
         'run': 'python3 tools/cleanup_build_artifacts.py --run-id "$GITHUB_RUN_ID" --release-tag "$RELEASE_TAG"'},
    ]


def release_tag_concurrency():
    return {'group': '${{ github.repository }}-published-release-tags',
            'cancel-in-progress': False, 'queue': 'max'}


def reorder_release_workflow():
    return {
        'name': '发行版标签自动重排',
        'on': {'release': {'types': ['deleted']}, 'workflow_dispatch': {}},
        'permissions': {'contents': 'read'},
        'jobs': {'reorder': {
            'name': '按发布时间重排标签（每到 20 进位）',
            'if': "github.event_name == 'workflow_dispatch' || (github.event_name == 'release' && startsWith(github.event.release.tag_name, 'r'))",
            'runs-on': 'ubuntu-24.04', 'timeout-minutes': 20,
            'permissions': {'contents': 'write', 'actions': 'read'},
            'concurrency': release_tag_concurrency(),
            'steps': [
                {'name': '检出默认分支的标签维护工具', 'uses': 'actions/checkout@v6',
                 'with': {'ref': '${{ github.event.repository.default_branch }}', 'persist-credentials': False}},
                {'name': '保留原提交与附件并连续重排标签',
                 'env': {'GH_TOKEN': '${{ secrets.UPSTREAM_SYNC_TOKEN || github.token }}'},
                 'run': '''set -euo pipefail
for attempt in $(seq 1 32); do
  status=0
  python3 tools/reorder_release_tags.py --execute --report "$RUNNER_TEMP/release-tag-reorder.json" || status=$?
  if [ "$status" = 0 ]; then exit 0; fi
  if [ "$status" != 75 ] || [ "$attempt" = 32 ]; then exit "$status"; fi
  echo '发行状态暂未稳定，等待后重新读取列表并规划标签。'
  sleep 30
done
'''},
            ],
        }},
    }


def release_job():
    condition = ("always() && !cancelled() && github.event_name == 'workflow_dispatch' && "
                 "needs.prepare-matrix.result == 'success' && "
                 "((inputs.operation == '编译内核' && needs.build-kernel.result == 'success' && "
                 "((inputs.kernelsu_variant != 'SukiSU' && inputs.kernelsu_variant != 'BakaSU') || needs.build-sukisu-manager.result == 'success')) || "
                 "(inputs.operation == '仅编译管理器安装包' && needs.build-sukisu-manager.result == 'success'))")
    return {
        'name': '整理产物与校验（全量成功才发行）', 'if': condition,
        'env': {'KSU_VARIANT': '${{ inputs.kernelsu_variant }}'},
        'needs': ['prepare-matrix', 'build-sukisu-manager', 'build-kernel'],
        'runs-on': 'ubuntu-24.04', 'timeout-minutes': 25,
        'permissions': {'contents': 'write', 'actions': 'write'},
        'concurrency': release_tag_concurrency(),
        'steps': [
            {'name': '检出发布工具', 'uses': 'actions/checkout@v6', 'with': {'persist-credentials': False}},
            {'name': '准备 APK 内容签名验证',
             'run': "python3 -c 'import cryptography' || python3 -m pip install --break-system-packages --disable-pip-version-check cryptography"},
            {'name': '收集本次构建产物', 'uses': 'actions/download-artifact@v8',
             'with': {'pattern': "{${{ needs.build-sukisu-manager.outputs.apk_filename || '__NO_MANAGER_APK__' }},*-AnyKernel3.zip,*-boot*.img}",
                      'path': 'release-input', 'merge-multiple': False, 'skip-decompress': True}},
            {'name': '整理直接下载文件与实际配置', 'id': 'assets',
             'env': {'EXPECTED_KERNEL_COUNT': "${{ inputs.operation == '仅编译管理器安装包' && '0' || needs.prepare-matrix.outputs.count }}",
                     'REPORT_KIND': "${{ inputs.operation == '编译内核' && needs.prepare-matrix.outputs.full_catalog == 'true' && 'release' || 'actions' }}"},
             'run': 'python3 tools/prepare_release.py --input release-input --output release-publish --expected-kernel-count "$EXPECTED_KERNEL_COUNT" --report-kind "$REPORT_KIND"'},
            {'name': '上传同名校验文件', 'uses': 'actions/upload-artifact@v7',
             'with': {'path': 'release-publish/assets/SHA256SUMS.txt', 'archive': False,
                      'if-no-files-found': 'error', 'overwrite': True}},
            *release_publish_steps("inputs.operation == '编译内核' && needs.prepare-matrix.outputs.full_catalog == 'true'"),
            {'name': '显示构建配置与发行结果', 'if': 'always() && !cancelled()',
             'env': {'ASSETS_RESULT': '${{ steps.assets.outcome }}',
                     'RELEASE_RESULT': '${{ steps.release.outcome }}',
                     'FULL_CATALOG': '${{ needs.prepare-matrix.outputs.full_catalog }}',
                     'OPERATION': '${{ inputs.operation }}'},
             'run': '''if [ "$ASSETS_RESULT" = success ]; then
  if [ "$RELEASE_RESULT" = success ]; then
    echo '完整内核目录全部构建成功，已发布 Release。' >> "$GITHUB_STEP_SUMMARY"
  elif [ "$OPERATION" = '仅编译管理器安装包' ]; then
    echo '本次仅构建 APK，安装包和校验文件在 Actions 下载。' >> "$GITHUB_STEP_SUMMARY"
  elif [ "$FULL_CATALOG" != true ]; then
    echo '本次为单版本或部分版本构建，文件和校验信息在 Actions 下载；完整目录全部成功才发布 Release。' >> "$GITHUB_STEP_SUMMARY"
  else
    echo '完整目录构建文件已核验，发行步骤未完成，请查看相应日志。' >> "$GITHUB_STEP_SUMMARY"
  fi
  printf '\\n' >> "$GITHUB_STEP_SUMMARY"
  cat release-publish/release.md >> "$GITHUB_STEP_SUMMARY"
else
  echo '构建产物核验未完成，请查看整理步骤的日志。' >> "$GITHUB_STEP_SUMMARY"
fi
'''},
        ],
    }
