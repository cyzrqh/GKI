"""Run the shared publication sequence against an inert local gh function."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from workflow_jobs import release_publish_steps


def shell_path():
    if found := shutil.which('bash') or shutil.which('sh'):
        return found
    if found := shutil.which('git'):
        shell = Path(found).parent.parent / 'usr/bin/sh.exe'
        if shell.is_file():
            return str(shell)
    return None


class ReleasePublishStepsTests(unittest.TestCase):
    def test_shared_conditions_outputs_and_safe_relative_paths(self):
        steps = release_publish_steps('success()', 'verified/assets', 'report/summary.md', 'report/title.txt')
        self.assertEqual(['release-tag', 'release', None], [step.get('id') for step in steps])
        self.assertEqual(['success()', 'success()', "steps.release.outcome == 'success'"],
                         [step['if'] for step in steps])
        self.assertIn('allocate --notes report/summary.md', steps[0]['run'])
        self.assertIn('assets=(verified/assets/*)', steps[1]['run'])
        for path in ('/tmp/file', '../file', 'x/../file', 'x//file', '-option', 'x;touch-file', 'x space'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                release_publish_steps('success()', assets_directory=path)

    @unittest.skipUnless(shell_path(), 'A POSIX shell is required for inert publication sequencing')
    def test_native_assets_publish_draft_first_and_existing_draft_is_reused(self):
        directory = ROOT.parent / '.gki-upstream-cache' / ('release-publish-steps-' + uuid.uuid4().hex)
        directory.mkdir()
        self.addCleanup(shutil.rmtree, directory)
        for name, value in (('report/title.txt', 'SukiSU 41099 最新测试版'), ('report/summary.md', 'verified notes'),
                            ('verified/assets/SukiSU-release.apk', 'inert APK'),
                            ('verified/assets/kernel-AnyKernel3.zip', 'inert AK3'),
                            ('verified/assets/SHA256SUMS.txt', 'inert hashes')):
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding='utf-8')
        script = ('gh() { printf \'%s\\n\' "$*" >> gh-calls; }\n'
                  'GITHUB_OUTPUT=output; GITHUB_STEP_SUMMARY=summary;\n'
                  + release_publish_steps('success()', 'verified/assets', 'report/summary.md', 'report/title.txt')[1]['run'])
        shell = shell_path()
        for existing in ('false', 'true'):
            trace = directory / 'gh-calls'
            trace.unlink(missing_ok=True)
            environment = {**os.environ, 'RELEASE_EXISTS': existing, 'RELEASE_TAG': 'r1.3',
                           'GITHUB_REPOSITORY': 'cyzrqh/GKI', 'GITHUB_SHA': 'a' * 40,
                           'PATH': str(Path(shell).parent) + os.pathsep + os.environ.get('PATH', '')}
            result = subprocess.run([shell, '-c', script], cwd=directory, env=environment,
                                    capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            calls = trace.read_text(encoding='utf-8').splitlines()
            self.assertEqual(3 if existing == 'false' else 2, len(calls))
            if existing == 'false':
                self.assertTrue(calls[0].startswith('release create r1.3 '))
                self.assertIn('--draft --title SukiSU 41099 最新测试版', calls[0])
            self.assertTrue(calls[-2].startswith('release upload r1.3 '))
            self.assertTrue(calls[-1].startswith('release edit r1.3 --draft=false '))
            self.assertNotIn('title.txt', calls[-2])
            self.assertNotIn('summary.md', calls[-2])
            self.assertIn('SHA256SUMS.txt', calls[-2])

    @unittest.skipUnless(shell_path(), 'A POSIX shell is required for inert publication sequencing')
    def test_large_release_uploads_in_batches_and_retries_only_failed_batch(self):
        directory = ROOT.parent / '.gki-upstream-cache' / ('release-publish-batch-' + uuid.uuid4().hex)
        directory.mkdir()
        self.addCleanup(shutil.rmtree, directory)
        (directory / 'report').mkdir()
        (directory / 'verified/assets').mkdir(parents=True)
        (directory / 'report/title.txt').write_text('Android · Combined', encoding='utf-8')
        (directory / 'report/summary.md').write_text('verified notes\n', encoding='utf-8')
        expected_files = [f'verified/assets/kernel-{index:03d}-AnyKernel3.zip' for index in range(35)]
        for rel in expected_files:
            (directory / rel).write_text('inert', encoding='utf-8')
        # Fail twice on the 2nd upload batch (calls #2 and #3) and once on release edit.
        stub = '''
gh() {
  printf '%s\\n' "$*" >> gh-calls
  if [ "$1" = release ] && [ "$2" = upload ]; then
    count=$(cat upload-count 2>/dev/null || echo 0)
    count=$((count + 1))
    printf '%s' "$count" > upload-count
    if [ "$count" -eq 2 ] || [ "$count" -eq 3 ]; then
      return 1
    fi
  fi
  if [ "$1" = release ] && [ "$2" = edit ]; then
    edit_count=$(cat edit-count 2>/dev/null || echo 0)
    edit_count=$((edit_count + 1))
    printf '%s' "$edit_count" > edit-count
    if [ "$edit_count" -eq 1 ]; then
      return 1
    fi
  fi
  return 0
}
GITHUB_OUTPUT=output; GITHUB_STEP_SUMMARY=summary;
'''
        script = stub + release_publish_steps('success()', 'verified/assets', 'report/summary.md', 'report/title.txt')[1]['run']
        shell = shell_path()
        environment = {
            **os.environ,
            'RELEASE_EXISTS': 'false',
            'RELEASE_TAG': 'r2.20',
            'GITHUB_REPOSITORY': 'cyzrqh/GKI',
            'GITHUB_SHA': 'a' * 40,
            'GKI_RELEASE_UPLOAD_BATCH_SIZE': '15',
            'GKI_RELEASE_UPLOAD_PAUSE_SECONDS': '0',
            'GKI_RELEASE_RETRY_DELAY_SECONDS': '0',
            'PATH': str(Path(shell).parent) + os.pathsep + os.environ.get('PATH', ''),
        }
        result = subprocess.run([shell, '-c', script], cwd=directory, env=environment,
                                capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        calls = (directory / 'gh-calls').read_text(encoding='utf-8').splitlines()
        upload_calls = [line for line in calls if line.startswith('release upload r2.20 ')]
        edit_calls = [line for line in calls if line.startswith('release edit r2.20 --draft=false ')]
        # Batch 1 (1x), Batch 2 (2 fails + 1 success = 3x), Batch 3 (1x) => 5 upload calls total.
        self.assertEqual(5, len(upload_calls))
        self.assertEqual(2, len(edit_calls))
        # Retried batch 2 calls carry the exact same 15 files; batch 1 is never retried.
        self.assertEqual(upload_calls[1], upload_calls[2])
        self.assertEqual(upload_calls[2], upload_calls[3])
        self.assertNotEqual(upload_calls[0], upload_calls[1])
        succeeded_batches = [upload_calls[0], upload_calls[3], upload_calls[4]]
        uploaded = []
        for line in succeeded_batches:
            tokens = [token for token in line.split() if token.startswith('verified/assets/')]
            uploaded.extend(tokens)
        self.assertEqual(expected_files, uploaded)

    @unittest.skipUnless(shell_path(), 'A POSIX shell is required for inert publication sequencing')
    def test_release_create_recovers_when_draft_already_exists_after_transport_error(self):
        directory = ROOT.parent / '.gki-upstream-cache' / ('release-publish-create-' + uuid.uuid4().hex)
        directory.mkdir()
        self.addCleanup(shutil.rmtree, directory)
        (directory / 'report').mkdir()
        (directory / 'verified/assets').mkdir(parents=True)
        (directory / 'report/title.txt').write_text('Android · SukiSU', encoding='utf-8')
        (directory / 'report/summary.md').write_text('verified notes\n', encoding='utf-8')
        (directory / 'verified/assets/SHA256SUMS.txt').write_text('hash\n', encoding='utf-8')
        stub = '''
gh() {
  printf '%s\\n' "$*" >> gh-calls
  if [ "$1" = release ] && [ "$2" = create ]; then
    return 1
  fi
  return 0
}
GITHUB_OUTPUT=output; GITHUB_STEP_SUMMARY=summary;
'''
        script = stub + release_publish_steps('success()', 'verified/assets', 'report/summary.md', 'report/title.txt')[1]['run']
        shell = shell_path()
        environment = {
            **os.environ,
            'RELEASE_EXISTS': 'false',
            'RELEASE_TAG': 'r2.20',
            'GITHUB_REPOSITORY': 'cyzrqh/GKI',
            'GITHUB_SHA': 'a' * 40,
            'GKI_RELEASE_UPLOAD_PAUSE_SECONDS': '0',
            'GKI_RELEASE_RETRY_DELAY_SECONDS': '0',
            'PATH': str(Path(shell).parent) + os.pathsep + os.environ.get('PATH', ''),
        }
        result = subprocess.run([shell, '-c', script], cwd=directory, env=environment,
                                capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        calls = (directory / 'gh-calls').read_text(encoding='utf-8').splitlines()
        self.assertTrue(calls[0].startswith('release create r2.20 '))
        self.assertTrue(calls[1].startswith('release view r2.20 '))
        self.assertTrue(calls[2].startswith('release upload r2.20 '))
        self.assertTrue(calls[3].startswith('release edit r2.20 --draft=false '))


if __name__ == '__main__':
    unittest.main()
