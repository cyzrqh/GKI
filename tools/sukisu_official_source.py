"""Read SukiSU's official Forgejo source, linked by sukisu.org.

GitHub is an outdated archive. Never substitute it after a failed lookup, and
never send GitHub credentials to the independently hosted public source API.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from http.client import HTTPException, IncompleteRead
import json
import re
from ssl import SSLCertVerificationError
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from resolve_build_sources import (NoRedirect, SourceResolutionError, SHA,
                                  SUKISU_OFFICIAL_ORIGIN, SUKISU_OFFICIAL_REPOSITORY)


API = SUKISU_OFFICIAL_ORIGIN + '/api/v1/repos/' + SUKISU_OFFICIAL_REPOSITORY
VERSION_API = SUKISU_OFFICIAL_ORIGIN + '/api/v1/version'
MAX_RESPONSE = 8 * 1024 * 1024
TRANSIENT_HTTP = frozenset((408, 429, 500, 502, 503, 504))


class SukiSUUnavailable(SourceResolutionError):
    """The official host could not be reached after bounded retries."""


def _read_endpoint(url: str, *, timeout: int, max_response: int) -> tuple[object, str | None] | None:
    """Return None only for the empty 404 seen when Forgejo's routes disappear."""
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'gki-source-resolver'})
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 200 or response.geturl() != url:
                raise SourceResolutionError('Official SukiSU source returned an unexpected URL or status')
            raw = response.read(max_response + 1)
            if len(raw) > max_response:
                raise SourceResolutionError('Official SukiSU source response is too large')
            return json.loads(raw), response.headers.get('X-Total-Count')
    except HTTPError as error:
        if error.code == 404:
            with error:
                if not error.read(1):
                    return None
        raise


def _request(resource: str, *, missing: bool = False, timeout: int = 60,
             max_response: int = MAX_RESPONSE) -> tuple[object, str | None] | None:
    if resource and (not resource.startswith('/') or any(c in resource for c in '\r\n#')):
        raise SourceResolutionError('Invalid official SukiSU source resource')
    url = API + resource
    for attempt in range(3):
        try:
            result = _read_endpoint(url, timeout=timeout, max_response=max_response)
            if result is not None:
                return result
            # A site-wide empty 404 must not look like a deleted release or
            # dev branch. Confirm it on a route independent of the repository.
            service = _read_endpoint(VERSION_API, timeout=min(timeout, 10), max_response=4096)
            if service is None:
                if attempt < 2:
                    time.sleep(attempt + 1)
                    continue
                raise SukiSUUnavailable('SukiSU-Nova Forgejo unavailable (site-wide HTTP 404)')
            info, _ = service
            if not isinstance(info, dict) or not isinstance(info.get('version'), str) or not info['version'].strip():
                raise SourceResolutionError('Invalid SukiSU-Nova Forgejo version response')
            if missing:
                return None
            raise SourceResolutionError('Official SukiSU source lookup failed (HTTP 404)')
        except HTTPError as error:
            code = error.code
            error.close()
            if missing and code == 404 and error.geturl() == url:
                return None
            if code in TRANSIENT_HTTP:
                if attempt < 2:
                    time.sleep(attempt + 1)
                    continue
                raise SukiSUUnavailable(f'SukiSU-Nova Forgejo unavailable (HTTP {code})') from None
            raise SourceResolutionError('Official SukiSU source lookup failed (HTTP ' + str(code) + ')') from None
        except ValueError as error:
            raise SourceResolutionError('Official SukiSU source lookup failed') from error
        except (URLError, IncompleteRead, OSError) as error:
            if isinstance(getattr(error, 'reason', error), SSLCertVerificationError):
                raise SourceResolutionError('SukiSU-Nova Forgejo certificate verification failed') from error
            if attempt < 2:
                time.sleep(attempt + 1)
                continue
            raise SukiSUUnavailable('SukiSU-Nova Forgejo connection failed after 3 attempts') from error
        except HTTPException as error:
            raise SourceResolutionError('Invalid SukiSU-Nova Forgejo HTTP response') from error


def _read(resource: str, *, missing: bool = False) -> dict | None:
    response = _request(resource, missing=missing)
    if response is None:
        return None
    document, _ = response
    if not isinstance(document, dict):
        raise SourceResolutionError('Official SukiSU source did not return an object')
    return document


def history_count(reference: str, *, timeout: int) -> int:
    """Read Forgejo's full ancestor count for the pinned commit."""
    if not isinstance(reference, str) or not SHA.fullmatch(reference):
        raise SourceResolutionError('Official SukiSU history requires a full commit SHA')
    document, count = _request('/commits?sha=' + reference + '&limit=1', timeout=timeout)
    if (not isinstance(document, list) or len(document) != 1 or not isinstance(document[0], dict)
            or document[0].get('sha') != reference or not isinstance(count, str)
            or not re.fullmatch(r'[1-9][0-9]{0,8}', count)):
        raise SourceResolutionError('Official SukiSU full history count or commit identity is invalid')
    return int(count)


def version_file(reference: str, path: str, *, timeout: int, max_bytes: int) -> str:
    if (not isinstance(reference, str) or not SHA.fullmatch(reference)
            or path not in ('kernel/Kbuild', 'manager/build.gradle.kts')):
        raise SourceResolutionError('Official SukiSU version source requires a full commit SHA and known file')
    resource = '/contents/' + path + '?ref=' + reference
    document, _ = _request(resource, timeout=timeout, max_response=2 * max_bytes + 8192)
    if (not isinstance(document, dict) or document.get('url') != API + resource
            or document.get('path') != path or document.get('type') != 'file'
            or document.get('encoding') != 'base64' or type(document.get('size')) is not int
            or not 0 < document['size'] <= max_bytes or not isinstance(document.get('content'), str)):
        raise SourceResolutionError('Official SukiSU version source metadata is invalid')
    try:
        raw = base64.b64decode(document['content'].replace('\n', ''), validate=True)
        blob = f'blob {len(raw)}\0'.encode() + raw
        if len(raw) != document['size'] or hashlib.sha1(blob).hexdigest() != document.get('sha'):
            raise SourceResolutionError('Official SukiSU version source content failed verification')
        return raw.decode('utf-8')
    except (binascii.Error, UnicodeError) as error:
        raise SourceResolutionError('Official SukiSU version source content is invalid') from error


def _compare(base: str, head: str) -> dict:
    # Forgejo exposes only the forward count. Query both fixed-SHA directions
    # so branch divergence follows exactly the existing full-history policy.
    counts = []
    for first, second in ((base, head), (head, base)):
        result = _read('/compare/' + first + '...' + second + '?limit=1&page=2')
        count = result.get('total_commits')
        if type(count) is not int or not 0 <= count <= 2147483647 or not isinstance(result.get('commits'), list):
            raise SourceResolutionError('Official SukiSU comparison history count is invalid')
        counts.append(count)
    ahead, behind = counts
    status = ('diverged' if ahead and behind else 'ahead' if ahead else 'behind' if behind else 'identical')
    return {'url': API + '/compare/' + base + '...' + head,
            'base_commit': {'sha': base}, 'ahead_by': ahead, 'behind_by': behind,
            'total_commits': ahead, 'status': status}


def official_json(resource: str = '', *, missing: bool = False) -> dict | None:
    """Adapt the bounded public Forgejo responses used by the shared resolver."""
    if not resource:
        result = _read('')
        if type(result.get('id')) is not int or result['id'] != 3 or result.get('full_name') != SUKISU_OFFICIAL_REPOSITORY:
            raise SourceResolutionError('Official SukiSU repository identity changed')
        return result
    if match := re.fullmatch(r'/commits/([A-Za-z0-9%._/-]+)', resource):
        result = _read('/git/commits/' + match[1], missing=missing)
        if result is not None and (not isinstance(result.get('sha'), str) or not SHA.fullmatch(result['sha'])):
            raise SourceResolutionError('Official SukiSU commit identity is invalid')
        return result
    if match := re.fullmatch(r'/branches/([A-Za-z0-9%._/-]+)', resource):
        result = _read(resource, missing=missing)
        if result is None:
            return None
        commit = result.get('commit')
        reference = commit.get('id') if isinstance(commit, dict) else None
        if not isinstance(reference, str) or not SHA.fullmatch(reference):
            raise SourceResolutionError('Official SukiSU branch identity is invalid')
        return {**result, 'commit': {**commit, 'sha': reference.lower()}}
    if match := re.fullmatch(r'/compare/([0-9a-f]{40})\.\.\.([0-9a-f]{40})(?:\?per_page=1&page=2)?', resource):
        return _compare(match[1], match[2])
    if resource == '/releases/latest':
        return _read(resource, missing=missing)
    raise SourceResolutionError('Unsupported SukiSU official source query; use an explicit branch, tag or commit')
