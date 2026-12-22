"""Exercise the official host migration across resolver, prebuild and notices."""
import base64
import hashlib
from http.client import BadStatusLine, IncompleteRead
import io
import json
import os
from pathlib import Path
from ssl import SSLCertVerificationError, SSLEOFError
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import resolve_build_sources as sources
import sukisu_official_source as official
from manager_prebuild import discover_channels

MAIN = 'a' * 40
DEV = 'b' * 40
STABLE = 'c' * 40
REPO = sources.REPOSITORIES['SukiSU']
VERSION_URL = sources.SUKISU_OFFICIAL_ORIGIN + '/api/v1/version'


def not_found(url, body=b''):
    return HTTPError(url, 404, 'Not Found', {}, io.BytesIO(body))


class OfficialSukiSourceTests(unittest.TestCase):
    def response(self, resource, body):
        result = MagicMock()
        result.__enter__.return_value = result
        result.status = 200
        result.geturl.return_value = official.API + resource
        result.read.return_value = json.dumps(body).encode()
        return result

    def test_forge_migration_keeps_source_links_and_health_probe_on_one_origin(self):
        origin = 'https://git.nya.shirkneko.top:20003'
        self.assertEqual(origin + '/shirkneko/SukiSU', sources.source_repository_web(REPO))
        self.assertEqual(origin + '/api/v1/repos/shirkneko/SukiSU', sources.github_repository_api(REPO))
        self.assertEqual(sources.github_repository_api(REPO), official.API)
        self.assertEqual(origin + '/api/v1/version', official.VERSION_API)

    def test_new_official_api_receives_no_github_credentials(self):
        response = self.response('/git/commits/main', {'sha': MAIN})
        opener = MagicMock()
        opener.open.return_value = response
        with patch.dict(os.environ, {'GH_TOKEN': 'private', 'GITHUB_TOKEN': 'also-private'}), \
                patch.object(official, 'build_opener', return_value=opener):
            self.assertEqual(MAIN, sources.github_commit(REPO, 'main'))
        request = opener.open.call_args.args[0]
        self.assertEqual(official.API + '/git/commits/main', request.full_url)
        self.assertIsNone(request.get_header('Authorization'))

    def test_history_count_checks_the_pinned_commit_and_total_header(self):
        resource = '/commits?sha=' + MAIN + '&limit=1'
        response = self.response(resource, [{'sha': MAIN}])
        response.headers = {'X-Total-Count': '4062'}
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(official, 'build_opener', return_value=opener):
            self.assertEqual(4062, official.history_count(MAIN, timeout=15))
            self.assertEqual(15, opener.open.call_args.kwargs['timeout'])
            response.headers = {}
            with self.assertRaises(sources.SourceResolutionError):
                official.history_count(MAIN, timeout=15)
            response.headers = {'X-Total-Count': '4062'}
            response.read.return_value = json.dumps([{'sha': DEV}]).encode()
            with self.assertRaises(sources.SourceResolutionError):
                official.history_count(MAIN, timeout=15)

    def test_version_file_checks_the_fixed_ref_and_git_blob_contents(self):
        path = 'kernel/Kbuild'
        resource = '/contents/' + path + '?ref=' + MAIN
        content = b'VERSION_BASE := 30000\n'
        blob = f'blob {len(content)}\0'.encode() + content
        document = {'url': official.API + resource, 'path': path, 'type': 'file',
                    'encoding': 'base64', 'size': len(content), 'sha': hashlib.sha1(blob).hexdigest(),
                    'content': base64.b64encode(content).decode()}
        with patch.object(official, '_request', return_value=(document, None)):
            self.assertEqual(content.decode(), official.version_file(MAIN, path, timeout=15, max_bytes=100))
            with self.assertRaises(sources.SourceResolutionError):
                official.version_file(DEV, path, timeout=15, max_bytes=100)
            document['sha'] = '0' * 40
            with self.assertRaises(sources.SourceResolutionError):
                official.version_file(MAIN, path, timeout=15, max_bytes=100)

    def test_incomplete_official_response_uses_the_source_lookup_error(self):
        response = self.response('/commits?sha=' + MAIN + '&limit=1', [])
        response.read.side_effect = IncompleteRead(b'[')
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(official, 'build_opener', return_value=opener), \
                patch.object(official.time, 'sleep'):
            with self.assertRaises(sources.SourceResolutionError):
                official.history_count(MAIN, timeout=15)
        self.assertEqual(3, opener.open.call_count)

    def test_transient_incomplete_read_recovers_on_retry(self):
        broken = self.response('/commits?sha=' + MAIN + '&limit=1', [])
        broken.read.side_effect = IncompleteRead(b'[')
        good = self.response('/commits?sha=' + MAIN + '&limit=1', [{'sha': MAIN}])
        good.headers = {'X-Total-Count': '4142'}
        opener = MagicMock()
        opener.open.side_effect = [broken, good]
        with patch.object(official, 'build_opener', return_value=opener), \
                patch.object(official.time, 'sleep'):
            self.assertEqual(4142, official.history_count(MAIN, timeout=15))
        self.assertEqual(2, opener.open.call_count)

    def test_main_dev_and_formal_channels_use_the_new_official_sources(self):
        def api(resource, **kwargs):
            values = {'': {'id': 3, 'full_name': 'shirkneko/SukiSU', 'default_branch': 'main'},
                      '/git/commits/main': {'sha': MAIN},
                      '/branches/dev': {'name': 'dev', 'commit': {'id': DEV}},
                      '/compare/' + MAIN + '...' + DEV + '?limit=1&page=2': {'total_commits': 1, 'commits': []},
                      '/compare/' + DEV + '...' + MAIN + '?limit=1&page=2': {'total_commits': 44, 'commits': []},
                      '/releases/latest': {'tag_name': 'v3.0.0-r1', 'draft': False, 'prerelease': False},
                      '/git/commits/v3.0.0-r1': {'sha': STABLE}}
            return values[resource]
        with patch.object(official, '_read', side_effect=api):
            self.assertEqual((MAIN, 'main'), sources.official_selection(REPO, 'Latest(最新)', ''))
            self.assertEqual((STABLE, 'v3.0.0-r1'), sources.official_selection(REPO, 'Stable(标准)', ''))
            with patch('manager_prebuild.MANAGERS', ('SukiSU',)):
                channels = discover_channels()
            self.assertEqual({'Stable(标准)': (STABLE, 'v3.0.0-r1'),
                              'Latest(最新)': (MAIN, 'main')}, channels['SukiSU'])

    def test_newer_dev_remains_selectable_after_divergence(self):
        with patch.object(official, '_read', side_effect=[{'total_commits': 45, 'commits': []},
                                                       {'total_commits': 2, 'commits': []}]):
            self.assertEqual((DEV, 'dev'), sources.compare_sukisu_channels(REPO, 'main', MAIN, DEV))

    def test_source_outage_fails_without_using_the_stale_github_archive(self):
        opener = MagicMock()
        opener.open.side_effect = HTTPError(official.API, 503, 'Unavailable', {}, None)
        with patch.object(official, 'build_opener', return_value=opener), patch.object(official.time, 'sleep'), \
                patch.object(sources, 'build_opener') as github:
            with self.assertRaises(official.SukiSUUnavailable):
                sources.official_selection(REPO, 'Latest(最新)', '')
        self.assertEqual(3, opener.open.call_count)
        github.assert_not_called()

    def test_site_wide_empty_404_defers_both_update_and_prebuild_lookups(self):
        from check_official_updates import fetch_snapshot

        def offline(request, *, timeout):
            self.assertIsNone(request.get_header('Authorization'))
            raise not_found(request.full_url)

        with patch.dict(os.environ, {'GH_TOKEN': 'private'}), \
                patch.object(official, 'build_opener') as opener, patch.object(official.time, 'sleep'), \
                patch.object(sources, 'build_opener') as github, patch('manager_prebuild.MANAGERS', ('SukiSU',)):
            request = opener.return_value.open
            request.side_effect = offline
            with self.assertRaises(official.SukiSUUnavailable):
                fetch_snapshot({})
            deferred = set()
            self.assertEqual({}, discover_channels(deferred=deferred))
            self.assertEqual({'SukiSU'}, deferred)
            self.assertEqual([official.API, VERSION_URL] * 3 + [official.API + '/releases/latest', VERSION_URL] * 3,
                             [call.args[0].full_url for call in request.call_args_list])
            github.assert_not_called()

    def test_resource_404_on_running_service_keeps_existing_missing_and_error_rules(self):
        version = self.response('', {'version': '1.0.0'})
        version.geturl.return_value = VERSION_URL
        with patch.object(official, 'build_opener') as opener, patch.object(official.time, 'sleep') as sleep:
            request = opener.return_value.open
            for path in ('/branches/dev', '/releases/latest', '', '/commits/main'):
                with self.subTest(path=path):
                    request.side_effect = [not_found(official.API + path), version]
                    if path in ('/branches/dev', '/releases/latest'):
                        self.assertIsNone(official.official_json(path, missing=True))
                    else:
                        with self.assertRaisesRegex(sources.SourceResolutionError, 'HTTP 404') as caught:
                            official.official_json(path)
                        self.assertNotIsInstance(caught.exception, official.SukiSUUnavailable)
            sleep.assert_not_called()

    def test_invalid_service_probe_cannot_confirm_a_missing_release(self):
        path = '/releases/latest'
        invalid = self.response('', {'version': None})
        invalid.geturl.return_value = VERSION_URL
        for probe in (invalid, not_found(VERSION_URL, b'not found'), URLError(SSLCertVerificationError('bad cert'))):
            with self.subTest(probe=probe), patch.object(official, 'build_opener') as opener:
                opener.return_value.open.side_effect = [not_found(official.API + path), probe]
                with self.assertRaises(sources.SourceResolutionError) as caught:
                    official.official_json(path, missing=True)
                self.assertNotIsInstance(caught.exception, official.SukiSUUnavailable)

    def test_normal_forgejo_not_found_response_does_not_probe_the_service(self):
        with patch.object(official, 'build_opener') as opener:
            request = opener.return_value.open
            request.side_effect = not_found(official.API, b'{"message":"not found"}')
            with self.assertRaisesRegex(sources.SourceResolutionError, 'HTTP 404') as caught:
                official.official_json()
            self.assertNotIsInstance(caught.exception, official.SukiSUUnavailable)
            self.assertEqual(1, request.call_count)

    def test_forgejo_recovers_after_site_wide_404(self):
        repo = {'id': 3, 'full_name': 'shirkneko/SukiSU', 'default_branch': 'main'}
        with patch.object(official, 'build_opener') as opener, patch.object(official.time, 'sleep') as sleep:
            opener.return_value.open.side_effect = [not_found(official.API), not_found(VERSION_URL),
                                                    self.response('', repo)]
            self.assertEqual(repo, official.official_json())
            sleep.assert_called_once_with(1)

    def test_tls_interruption_is_retryable_but_certificate_and_metadata_failures_are_not_deferred(self):
        with patch.object(official, 'build_opener') as opener, patch.object(official.time, 'sleep'):
            request = opener.return_value.open
            request.side_effect = URLError(SSLEOFError('TLS EOF'))
            with self.assertRaises(official.SukiSUUnavailable):
                official.official_json()
            self.assertEqual(3, request.call_count)
            for failure in (BadStatusLine('malformed'), URLError(SSLCertVerificationError('bad certificate')),
                            HTTPError(official.API, 403, 'Forbidden', {}, None)):
                request.side_effect = failure
                with self.assertRaises(sources.SourceResolutionError) as caught:
                    official.official_json()
                self.assertNotIsInstance(caught.exception, official.SukiSUUnavailable)
            request.side_effect = None
            request.return_value = self.response('', {'id': 4, 'full_name': 'shirkneko/SukiSU'})
            with self.assertRaises(sources.SourceResolutionError) as caught:
                official.official_json()
            self.assertNotIsInstance(caught.exception, official.SukiSUUnavailable)

    def test_redirects_bad_identity_and_invalid_comparison_are_rejected(self):
        response = self.response('', {'id': 3, 'full_name': 'other/SukiSU'})
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(official, 'build_opener', return_value=opener):
            with self.assertRaises(sources.SourceResolutionError):
                official.official_json()
            response.geturl.return_value = 'https://unexpected.example/api'
            with self.assertRaises(sources.SourceResolutionError):
                official.official_json()
        with patch.object(official, '_read', return_value={'total_commits': True, 'commits': []}):
            with self.assertRaises(sources.SourceResolutionError):
                official.official_json('/compare/' + MAIN + '...' + DEV)


if __name__ == '__main__':
    unittest.main()
