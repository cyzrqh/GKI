#!/usr/bin/env python3
"""Apply and verify the audited BakaSU KPM port without changing Git identity."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import uuid

from snapshot_ksu_source import temporary_directory
from bakasu_layout import SETTINGS, split_path, split_settings

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = 'Baka-SU/BakaSU'
AUDITED_REF = 'd5e9e025b8b49155f8014684d64c91742b465f65'
RECEIPT = '.gki-bakasu-kpm-port.json'
API = {'feature_id': 7, 'ioctl': 0xc0204bc9, 'bridge_abi': 2, 'command_size': 32}
TREES = ('kernel', 'uapi', 'userspace', 'manager')
MAX_FILE = 4 * 1024 * 1024
MAX_PATCH = 16 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{64}\Z')
REF = re.compile(r'[0-9a-f]{40}\Z')
NATIVE_BUILD_INPUTS = {
    'kernel/Makefile': (
        '0f3e28f59311db0c8383600f0294cec5b8e4d6cc0fb229b5723b9ff539e08992',
        # 522c7c3b selects MO= by kernel release (6.13+) with the same build outputs.
        'cb1c1581a926fe510cf36a3e6879a18b15dda71200905c9f877e673a63dcf608',
    ),
    'kernel/tools/check_symbol.c': ('e1498452044010e383dd5a4d16993576337d28f91769b829ec416e76e22bfdc2',),
    'kernel/tools/code_generation/code_generation.mk': ('7216cdc24d5c6c5196ac53587ce79981d1ddc18f0d8d5c2e609b4cbd54b3871f',),
    'kernel/tools/code_generation/syscall_no/syscall_no.mk': ('5d65354bc6cc01fdb4c288ef69b5365e1b98cfe7619a8c942cbde99a3253b894',),
    'kernel/tools/code_generation/syscall_no/syscall_no.c': (
        '92b1ef09e02b6b0c069c7ab2ffe64ddc90943df39f2f5963b83a29fcc0365226',
        # 57b2db6 uses the upstream kernel compatibility wrapper.
        'ce310e160a901a86295107ef71245a0c51f929815e7870e9eb2a4858e12bb865',
    ),
    'kernel/tools/code_generation/preinit_runner/preinit_runner.mk': (
        '3461eaa72bd7ca96933fae3797b7f6e828c127ea042118dbc43d902361dd5c65',
        # 7b65bde uses make -f for headers_install; runner flags and outputs match.
        '39c3781b4ad2186ad2c11425e5c67a27f484808131f3a941f5572f49a78931eb',
        # 57b2db6 adds explicit ELF segment alignment flags.
        'bfce9084ef8bf76e5f92b1ef337f683f5e8dc0800d5f861f5d0c245daa1dec8c',
        # 8f80c067 inherits Clang target flags when legacy Kbuild omits CLANG_FLAGS.
        '98d509843b302bc0373522e9ca1b47bf0c1c4d4b15c0b5c376ecd1d7cf710ebc',
        # 7752a11d also falls back to a linker that accepts -z noseparate-code.
        '86be6735175758bafd98f176a483cde7c0e8952e7cd00b0f1e982c1770812ed6',
        # BakaSU v1.0.0 probes linker support for contiguous segments on ARM.
        '04807bdeacf2c7fb64a5fd6fd6f505f2c0aac8c9f91dd155ba569a3fdb464fef',
    ),
}
NATIVE_BUILD_OUTPUTS = frozenset((
    'kernel/check_symbol', 'kernel/compile_commands.json', 'kernel/compat/syscall_no.h',
    'kernel/tools/code_generation/syscall_no/syscall_no', 'kernel/preinit/runner.elf',
    'kernel/kernelsu.lds',
))
CFI_LINKER_PREFIX = ('SECTIONS {\n'
                     '\t__patchable_function_entries : { *(__patchable_function_entries) }\n'
                     '\t.text : {\n')
CFI_LINKER_SUFFIX = '\t}\n}\n'
SYSCALL_HEADER_PREFIX = ('/** Auto generated file. DO NOT EDIT **/\n\n#ifndef KSU_NR_COMPAT_H\n'
                         '#define KSU_NR_COMPAT_H\n\n#include <asm/unistd.h>\n\n')
SYSCALL_COMPAT_TAIL = ('#define ksu_get_syscall_no(name) (is_compat_task() ? __NR_compat32_##name : __NR_##name)\n'
                       '#define ksu_get_compat_syscall_no(name) __NR_compat32_##name\n\n#endif\n')
SYSCALL_WRAPPED_PREFIX = SYSCALL_HEADER_PREFIX.replace('#include <asm/unistd.h>',
    '#include "compat/kernel_compat.h"\n#include <asm/unistd.h>')
SYSCALL_WRAPPED_TAIL = SYSCALL_COMPAT_TAIL.replace('(is_compat_task()', '(ksu_is_compat_task()')


class KpmPortError(ValueError):
    """A locally constructed port-validation diagnostic."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, 'is_junction', lambda: False)())


def regular(path: Path, maximum: int) -> bytes:
    if is_link(path) or not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > maximum:
        raise KpmPortError('Expected a bounded regular BakaSU KPM input')
    with path.open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise KpmPortError('BakaSU KPM input exceeds its bounded size')
    return data


def strict_json(raw: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise KpmPortError('Duplicate BakaSU KPM metadata field')
            result[key] = value
        return result
    def reject(_value):
        raise KpmPortError('Non-finite BakaSU KPM metadata number')
    result = json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=reject)
    if not isinstance(result, dict):
        raise KpmPortError('BakaSU KPM metadata must be an object')
    return result


def path_name(value: str, *, patch: bool = True) -> str:
    if (not isinstance(value, str) or not value or '\\' in value
            or not re.fullmatch(r'[A-Za-z0-9_./+-]+', value)
            or any(part in ('', '.', '..') for part in value.split('/'))
            or PurePosixPath(value).is_absolute()):
        raise KpmPortError('Unsafe BakaSU KPM relative path')
    parts = value.split('/')
    if parts[0] not in TREES or any(part.casefold() in ('.git', 'agents.md')
            or part.casefold().startswith('readme') for part in parts):
        raise KpmPortError('BakaSU KPM path is outside its reviewed source trees')
    if patch and (len(parts) < 2 or PurePosixPath(value).suffix not in ('.c', '.h', '.rs', '.kt', '.xml')
                  and parts[-1] not in ('Kbuild', 'Kconfig', 'Makefile')):
        raise KpmPortError('BakaSU KPM patch may contain only reviewed code and resources')
    return value


def git(source: Path, *arguments: str, check: bool = True) -> bytes:
    try:
        result = subprocess.run(['git', '--no-replace-objects', '-c', 'core.autocrlf=false',
            '-c', 'core.longpaths=true',
            '-C', str(source), *arguments], capture_output=True, timeout=60,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1'})
    except (OSError, subprocess.TimeoutExpired):
        raise KpmPortError('Cannot verify the local frozen BakaSU Git source') from None
    if check and result.returncode:
        operation = arguments[0] if arguments and arguments[0] in {
            'add', 'apply', 'show', 'ls-tree', 'rev-parse', 'diff', 'status', 'ls-files',
            'clone', 'checkout', 'hash-object', 'init', 'remote'} else 'command'
        raise KpmPortError(f'Exact BakaSU KPM Git validation failed ({operation}, exit {result.returncode})')
    return result.stdout if check else bytes((result.returncode,))


def load_port_manifest() -> tuple[dict, bytes]:
    manifest = strict_json(regular(ROOT / 'config/bakasu-kpm-port.json', 131072))
    if (set(manifest) != {'schema_version', 'repository', 'audited_ref', 'patch', 'files', 'api'}
            or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1
            or manifest['repository'] != REPOSITORY or manifest['audited_ref'] != AUDITED_REF
            or manifest['api'] != API or any(type(value) is not int for value in manifest['api'].values())):
        raise KpmPortError('Invalid audited BakaSU KPM port identity or additive API')
    spec = manifest['patch']
    if (not isinstance(spec, dict) or set(spec) != {'filename', 'size', 'sha256'}
            or spec['filename'] != 'bakasu-kpm.patch' or type(spec['size']) is not int
            or not 0 < spec['size'] <= MAX_PATCH or not isinstance(spec['sha256'], str)
            or not SHA.fullmatch(spec['sha256'])):
        raise KpmPortError('Invalid fixed BakaSU KPM patch lock')
    files = manifest['files']
    if not isinstance(files, list) or not 1 <= len(files) <= 256:
        raise KpmPortError('Invalid BakaSU KPM file inventory')
    paths = set()
    for item in files:
        if (not isinstance(item, dict)
                or set(item) != {'path', 'kind', 'before_sha256', 'after_sha256', 'after_size'}):
            raise KpmPortError('Invalid BakaSU KPM file identity')
        name = path_name(item['path'])
        if (name in paths or item['kind'] not in ('new', 'update')
                or type(item['after_size']) is not int or not 0 < item['after_size'] <= MAX_FILE
                or not isinstance(item['after_sha256'], str) or not SHA.fullmatch(item['after_sha256'])
                or (item['kind'] == 'new' and item['before_sha256'] is not None)
                or (item['kind'] == 'update' and (not isinstance(item['before_sha256'], str)
                                                or not SHA.fullmatch(item['before_sha256'])))):
            raise KpmPortError('Invalid or duplicate BakaSU KPM file digest')
        paths.add(name)
    patch = regular(ROOT / 'tools/patches' / spec['filename'], MAX_PATCH)
    if len(patch) != spec['size'] or digest(patch) != spec['sha256']:
        raise KpmPortError('BakaSU KPM patch failed its fixed size/SHA256 verification')
    validate_patch(patch, files)
    return manifest, patch


def validate_patch(patch: bytes, files: list[dict]) -> None:
    if b'\0' in patch:
        raise KpmPortError('Binary BakaSU KPM patches are forbidden')
    text = patch.decode('utf-8')
    chunks = re.split(r'(?=^diff --git )', text, flags=re.M)
    if chunks[0] != '':
        raise KpmPortError('BakaSU KPM patch has unexpected leading metadata')
    expected = {item['path']: item for item in files}
    seen = set()
    for chunk in chunks[1:]:
        lines = chunk.splitlines()
        match = re.fullmatch(r'diff --git a/(\S+) b/(\S+)', lines[0])
        if match is None or match[1] != match[2]:
            raise KpmPortError('Renamed or quoted BakaSU KPM patch paths are forbidden')
        name = path_name(match[1])
        if name not in expected or name in seen:
            raise KpmPortError('BakaSU KPM patch paths differ from its fixed inventory')
        seen.add(name)
        hunk = next((index for index, line in enumerate(lines) if line.startswith('@@ ')), None)
        if hunk is None:
            raise KpmPortError('BakaSU KPM source patch needs real text hunks')
        header = lines[1:hunk]
        new = expected[name]['kind'] == 'new'
        allowed = {f'--- {"/dev/null" if new else "a/" + name}', f'+++ b/{name}'}
        if new:
            allowed.add('new file mode 100644')
        for line in header:
            if line in allowed or re.fullmatch(r'index [0-9a-f]{7,40}\.\.[0-9a-f]{7,40}(?: 100(?:644|755))?', line):
                continue
            raise KpmPortError('Binary, renamed, deleted or mode-changing BakaSU KPM patches are forbidden')
        if (header.count(f'--- {"/dev/null" if new else "a/" + name}') != 1
                or header.count(f'+++ b/{name}') != 1
                or header.count('new file mode 100644') != int(new)):
            raise KpmPortError('BakaSU KPM patch kind does not match its file inventory')
        if any(not line.startswith((' ', '+', '-', '@@ '))
               and line != '\\ No newline at end of file' for line in lines[hunk:]):
            raise KpmPortError('Unexpected BakaSU KPM text patch instruction')
    if seen != set(expected):
        raise KpmPortError('BakaSU KPM patch is incomplete')


def checked_source(source: Path, reference: str) -> tuple[Path, str]:
    source = Path(source).absolute()
    if (not isinstance(reference, str) or not REF.fullmatch(reference) or not source.is_dir()
            or any(is_link(path) for path in (source, *source.parents))):
        raise KpmPortError('BakaSU KPM requires a real frozen Git source directory')
    if Path(os.fsdecode(git(source, 'rev-parse', '--show-toplevel')).strip()).resolve() != source.resolve():
        raise KpmPortError('BakaSU KPM source is not its own canonical Git root')
    if os.fsdecode(git(source, 'rev-parse', '--verify', 'HEAD')).strip() != reference:
        raise KpmPortError('BakaSU KPM source HEAD differs from the frozen reference')
    origin = os.fsdecode(git(source, 'remote', 'get-url', 'origin')).strip()
    if origin not in (f'https://github.com/{REPOSITORY}', f'https://github.com/{REPOSITORY}.git'):
        raise KpmPortError('BakaSU KPM source origin must be the official BakaSU repository')
    tree = os.fsdecode(git(source, 'rev-parse', reference + '^{tree}')).strip()
    if not REF.fullmatch(tree):
        raise KpmPortError('Invalid frozen BakaSU source tree')
    return source, tree


def safe_path(source: Path, relative: str) -> Path:
    path = source / relative
    for item in (path, *path.parents):
        if item == source:
            break
        if is_link(item):
            raise KpmPortError('BakaSU KPM destination traverses a symlink or junction')
    return path


def head_file(source: Path, reference: str, relative: str) -> bytes | None:
    records = git(source, 'ls-tree', '-z', reference, '--', relative).split(b'\0')
    records = [record for record in records if record]
    if not records:
        return None
    if len(records) != 1:
        raise KpmPortError('Ambiguous frozen BakaSU KPM source file')
    metadata, name = records[0].split(b'\t', 1)
    # Git tracks executable text sources as 100755 as well as 100644. Keep
    # their original mode; neither is a symlink (120000) or submodule (160000).
    if name.decode('utf-8') != relative or not re.fullmatch(rb'100(?:644|755) blob [0-9a-f]{40}', metadata):
        raise KpmPortError('BakaSU KPM source input must be a regular text Git blob: ' + relative)
    data = git(source, 'show', reference + ':' + relative)
    if len(data) > MAX_FILE or b'\0' in data:
        raise KpmPortError('Invalid bounded frozen BakaSU KPM source file')
    data.decode('utf-8')
    return data


def scopes(scope) -> tuple[str, ...]:
    if scope is None:
        return TREES
    values = (scope,) if isinstance(scope, str) else tuple(scope)
    if not values:
        raise KpmPortError('BakaSU KPM verification scope cannot be empty')
    return tuple(sorted({path_name(value, patch=False) for value in values}))


def native_build_contract(source: Path) -> None:
    """Bind recognized outputs to the unchanged, reviewed official build inputs."""
    reference = os.fsdecode(git(source, 'rev-parse', '--verify', 'HEAD')).strip()
    for name, expected in NATIVE_BUILD_INPUTS.items():
        original = head_file(source, reference, name)
        if original is None or digest(original) not in expected or regular(safe_path(source, name), MAX_FILE) != original:
            raise KpmPortError('Review the changed official BakaSU native build generator: ' + name)


def native_syscall_header(data: bytes) -> None:
    """Accept only the ARM64 forms emitted by the verified native C generator."""
    text = data.decode('ascii').replace('\r\n', '\n')
    plain = ('#define ksu_get_syscall_no(name) __NR_##name\n'
             '#define ksu_get_compat_syscall_no(name) \\\n'
             '({ BUILD_BUG_ON_MSG(1, "ksu_get_compat_syscall_no() requires CONFIG_COMPAT"); 0; })\n\n#endif\n')
    compat = '#include <asm/syscall.h>\n'
    prefix, tail = ((SYSCALL_WRAPPED_PREFIX, SYSCALL_WRAPPED_TAIL) if text.startswith(SYSCALL_WRAPPED_PREFIX)
                    else (SYSCALL_HEADER_PREFIX, SYSCALL_COMPAT_TAIL))
    if text in (prefix + plain, prefix + compat + '#include <asm/unistd_compat_32.h>\n\n' + tail):
        return
    if not text.startswith(prefix + compat) or not text.endswith('\n' + tail):
        raise KpmPortError('Unknown native BakaSU generated syscall header layout')
    middle = text[len(prefix + compat):-len('\n' + tail)].splitlines()
    origin = re.fullmatch(r'/\*\* Generated from ([A-Za-z0-9_./+-]{1,2048}) \*\*/', middle[0]) if middle else None
    # srctree may be an absolute source directory or a relative path from
    # Kbuild's output directory. This is only the generator's comment: never
    # open or resolve it, and do not confuse the DDK source and output roots.
    if origin is None or not re.fullmatch(r'(?:[A-Za-z0-9_./+-]*/)?arch/arm64/include/asm/unistd32\.h', origin[1]):
        raise KpmPortError('Native BakaSU compat syscall table has an unreviewed source path')
    names = set()
    for line in middle[1:]:
        match = re.fullmatch(r'#define __NR_compat32_([A-Za-z_][A-Za-z0-9_]*) ([^\r\n]+)', line)
        if match is None or match[1] in names:
            raise KpmPortError('Native BakaSU compat syscall table requires unique constant macros')
        # The reviewed ARM64 tables for 5.10, 5.15, 6.1 and 6.6 contain
        # decimal numbers and an optional ugetrlimit explanatory comment.
        # Never accept arbitrary C, expressions or more includes.
        value = re.sub(r'/\*(?:(?!\*/)[^\r\n])*\*/[ \t]*$', '', match[2])
        if '/*' in value or '*/' in value:
            raise KpmPortError('Invalid comment in native BakaSU compat syscall table')
        if not re.fullmatch(r'[0-9]+', value.strip()):
            raise KpmPortError('Native BakaSU compat syscall table contains nonconstant source')
        names.add(match[1])
    if not 1 <= len(names) <= 1024:
        raise KpmPortError('Native BakaSU compat syscall table is empty or oversized')


def native_build_output(source: Path, name: str) -> None:
    data = regular(safe_path(source, name), MAX_FILE)
    if name == 'kernel/compat/syscall_no.h':
        native_syscall_header(data)
    elif name == 'kernel/kernelsu.lds':
        native_cfi_linker_script(data)
    elif name == 'kernel/compile_commands.json':
        database = json.loads(data)
        if (not isinstance(database, list) or not 1 <= len(database) <= 4096
                or any(not isinstance(entry, dict) or not {'directory', 'file'} <= entry.keys()
                       or not isinstance(entry.get('command'), str) or not entry['command']
                       or any(not isinstance(value, str) or len(value) > 65536 for value in entry.values())
                       for entry in database)):
            raise KpmPortError('Invalid bounded native BakaSU compilation database')
    else:
        machine = 183 if name == 'kernel/preinit/runner.elf' else 62
        if (len(data) < 64 or data[:7] != b'\x7fELF\x02\x01\x01'
                or struct.unpack_from('<HH', data, 16) not in ((2, machine), (3, machine))
                or struct.unpack_from('<H', data, 52)[0] != 64):
            raise KpmPortError('Native BakaSU build output is not its expected bounded ELF: ' + name)


def native_cfi_linker_script(data: bytes) -> None:
    """Recognize Android 5.10 generate_cfi_kallsyms.pl --module output only.

    Makefile.modfinal creates this file after linking an ARM64 CFI module.
    It preserves patchable entries and adds missing CFI jump-table aliases;
    it is not a general-purpose linker script or an additional source file.
    """
    # The native formatter returns without writing anything when all jump
    # aliases already exist. Shell redirection can still create an empty file.
    if data == b'':
        return
    if len(data) > 1024 * 1024:
        raise KpmPortError('Native BakaSU CFI linker output is oversized')
    text = data.decode('ascii').replace('\r\n', '\n')
    if not text.startswith(CFI_LINKER_PREFIX) or not text.endswith(CFI_LINKER_SUFFIX):
        raise KpmPortError('Unknown native BakaSU CFI linker script layout')
    lines = text[len(CFI_LINKER_PREFIX):-len(CFI_LINKER_SUFFIX)].splitlines()
    if not 1 <= len(lines) <= 16384 or any(not re.fullmatch(
            r'\t\t[A-Za-z_.$][A-Za-z0-9_.$]*\.cfi_jt = \. \+ 0x[0-9a-f]{1,16};', line) for line in lines):
        raise KpmPortError('Native BakaSU CFI linker script requires only constant jump-table aliases')


def changes(source: Path, scope: tuple[str, ...]) -> set[str]:
    tracked = git(source, 'diff', '--no-ext-diff', '--name-only', '--no-renames', 'HEAD', '-z', '--', *scope)
    # Ignored source files can still be included by Kbuild; do not let a
    # .gitignore rule hide an additional driver or manager trust asset.
    untracked = git(source, 'ls-files', '--others', '-z', '--', *scope)
    modified = {item.decode('utf-8') for item in tracked.split(b'\0') if item}
    native_checked = False
    for item in untracked.split(b'\0'):
        if not item:
            continue
        name = item.decode('utf-8')
        if name in NATIVE_BUILD_OUTPUTS:
            if not native_checked:
                native_build_contract(source)
                native_checked = True
            native_build_output(source, name)
            continue
        # Native DDK compilation writes these outputs beside kernel sources.
        # Never exempt tracked changes, arbitrary new C code, or symlinks.
        leaf = name.rsplit('/', 1)[-1]
        generated = (name == 'kernel/kernelsu.mod.c' or name in ('kernel/Module.symvers', 'kernel/modules.order')
                     or name.startswith('kernel/') and re.fullmatch(r'[A-Za-z0-9_.+-]+\.(?:o|ko|mod|cmd|d)', leaf))
        if generated:
            path = safe_path(source, name)
            if path.is_file() and not is_link(path):
                continue
        modified.add(name)
    return modified


def split_manager_port(manifest: dict, patch: bytes) -> tuple[dict, bytes]:
    """Relocate only the path headers of the already verified patch."""
    files = [{**item, 'path': split_path(item['path'])} for item in manifest['files']]
    if len({item['path'] for item in files}) != len(files):
        raise KpmPortError('Duplicate split BakaSU patch destination')
    headers = re.compile(rb'^(?:diff --git |--- |[+]{3} ).*$', re.M)
    paths = re.compile(rb'(?<=[ab]/)manager/app/src/main/\S+')
    def rewrite(line):
        return paths.sub(lambda match: split_path(match[0].decode()).encode(), line[0])
    mapped = headers.sub(rewrite, patch)
    validate_patch(mapped, files)
    return {**manifest, 'files': files}, mapped


APK_SIGN = 'kernel/manager/apk_sign.c'


def bind_manager_package(data: bytes) -> bytes:
    """Keep the paired package check when multi-manager mode skips the directory filter."""
    signature = b'bool is_manager_apk(char *path, u8 *signature_index)\n{\n'
    verify = b'    return check_v2_signature(path, signature_index);\n}'
    if (data.count(signature) != 1 or signature + verify not in data
            or data.count(b'int get_pkg_from_apk_path(char *pkg, const char *path)\n{') != 1):
        raise KpmPortError('Review the BakaSU manager package and signature checks')
    check = b'''    char pkg[KSU_MAX_PACKAGE_NAME];

    if (get_pkg_from_apk_path(pkg, path) < 0 || strcmp(pkg, KSU_MANAGER_PACKAGE) != 0)
        return false;

'''
    return data.replace(signature + verify, signature + check + verify, 1)


def expected_port(source: Path, reference: str, manifest: dict, patch: bytes) -> tuple[dict, dict]:
    if split_settings(head_file(source, reference, SETTINGS)):
        manifest, patch = split_manager_port(manifest, patch)
    before = {}
    with temporary_directory(source.parent, '.bakasu-kpm-proof-') as scratch:
        git(scratch, 'init', '-q')
        for item in manifest['files']:
            name = item['path']
            data = head_file(source, reference, name)
            if item['kind'] == 'new' and data is not None:
                raise KpmPortError('BakaSU KPM port overlaps an upstream feature: ' + name)
            if item['kind'] == 'update' and data is None:
                raise KpmPortError('Missing BakaSU source required by the KPM patch: ' + name)
            before[name] = data
            if data is not None:
                destination = scratch / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
        prepared = scratch / 'reviewed.patch'
        prepared.write_bytes(patch)
        if git(scratch, 'apply', '--check', str(prepared), check=False)[0]:
            rebased = merge_port(source, reference, manifest, patch)
            prepared.write_bytes(materialized_patch(before, rebased))
            git(scratch, 'apply', '--check', str(prepared))
        git(scratch, 'apply', '--whitespace=nowarn', str(prepared))
        git(scratch, 'apply', '--reverse', '--check', str(prepared))
        after = {}
        for item in manifest['files']:
            name = item['path']
            data = regular(safe_path(scratch, name), MAX_FILE)
            if b'\0' in data:
                raise KpmPortError('BakaSU KPM port generated a binary file')
            data.decode('utf-8')
            if (item['kind'] == 'new' or digest(before[name]) == item['before_sha256']):
                if digest(data) != item['after_sha256'] or len(data) != item['after_size']:
                    raise KpmPortError('BakaSU KPM patch output differs from its audited file lock')
            after[name] = data
    # BakaSU moved package filtering out of apk_sign.c. Its new directory
    # filter is compiled out in the multi-manager builds used for our cert.
    # Include this change in the same exact-source receipt and reverse check.
    signing = head_file(source, reference, APK_SIGN)
    if signing is not None and b'KSU_MANAGER_PACKAGE' not in signing:
        before[APK_SIGN] = signing
        after[APK_SIGN] = bind_manager_package(signing)
    return before, after


def materialized_patch(before: dict, after: dict) -> bytes:
    """Bind the reviewed additions to the exact selected source, preserving modes."""
    chunks = []
    for name in sorted(after):
        if before[name] == after[name]:
            continue
        old = before[name]
        chunks.append(f'diff --git a/{name} b/{name}\n')
        if old is None:
            chunks.append('new file mode 100644\n')
        for line in difflib.unified_diff((old or b'').decode('utf-8').splitlines(keepends=True),
                after[name].decode('utf-8').splitlines(keepends=True),
                fromfile='/dev/null' if old is None else 'a/' + name, tofile='b/' + name):
            chunks.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    return ''.join(chunks).encode('utf-8')


NAVIGATION_BAR = 'manager/app/src/main/java/org/bakasu/bakasu/ui/component/NavigationBar.kt'
OLD_TAB_WIDTH = 'minWidth = 76.dp'
NEW_TAB_WIDTH = 'minWidth = if (destinations.size > 4) 56.dp else 76.dp'


def resolve_superseded_navigation_bar(checkout: Path, navigation: str = NAVIGATION_BAR) -> bool:
    """Keep upstream's FloatingNavigationBar delegation when inline minWidth was removed."""
    unmerged = [item.decode('utf-8') for item in git(
        checkout, 'diff', '--name-only', '--diff-filter=U', '-z').split(b'\0') if item]
    if unmerged != [navigation]:
        return False
    official = os.fsdecode(git(checkout, 'show', 'HEAD:' + navigation))
    if 'FloatingNavigationBar(\n' not in official or 'FloatingBottomBarItem(' in official:
        return False
    target = safe_path(checkout, navigation)
    text = target.read_text(encoding='utf-8')
    conflict = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                          r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)
    matches = list(conflict.finditer(text))
    if len(matches) != 1 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 1:
        return False
    ours, base, theirs = matches[0].groups()
    if (OLD_TAB_WIDTH not in base
            or base.replace(OLD_TAB_WIDTH, NEW_TAB_WIDTH, 1) != theirs
            or text[:matches[0].start()] + ours + text[matches[0].end():] != official):
        return False
    target.write_bytes(official.encode('utf-8'))
    git(checkout, 'add', '--', navigation)
    return True


def resolve_parallel_additions(checkout: Path) -> None:
    """Join only the two reviewed insertions at empty upstream boundaries."""
    rules = {
        'kernel/Kbuild': ('kernelsu-objs += policy/uid_policy.o\n',
                          '0ab9aae1c18dd96bd9b5e2e7ce1a9a9e48c76cbcb1a980783cb825ce47c6922e'),
        'manager/common/src/main/java/org/bakasu/bakasu/di/AppModules.kt': (
            'import org.bakasu.bakasu.domain.usecase.UpdateAppPreferencesUseCase\n',
            '15114fb654f506380d24db8706170348cecf53123360ab9b760261de911d4dae'),
    }
    pending = git(checkout, 'diff', '--name-only', '--diff-filter=U', '-z').decode().split('\0')
    for name in pending:
        if name not in rules:
            continue
        target = safe_path(checkout, name)
        text = regular(target, MAX_FILE).decode()
        conflicts = list(re.finditer(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                                     r'^=======\n(.*?)^>>>>>>> [^\n]*\n', text, re.M | re.S))
        if len(conflicts) != 1:
            continue
        conflict = conflicts[0]
        ours, base, addition = conflict.groups()
        if base or (ours, digest(addition.encode())) != rules[name]:
            continue
        # Kotlin imports are sorted. Kbuild keeps the new policy object first.
        replacement = addition + ours if name.endswith('.kt') else ours + addition
        updated = text[:conflict.start()] + replacement + text[conflict.end():]
        if updated.count(ours) != 1 or updated.count(addition) != 1 or re.search(
                r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
            continue
        target.write_bytes(updated.encode())
        git(checkout, 'add', '--', name)


def merge_port(source: Path, reference: str, manifest: dict, patch: bytes) -> dict:
    """A real conflict-free three-way merge preserves independent upstream edits.

    All merges happen in an isolated checkout. Conflicts, changed file modes,
    extra paths and modified additive files remain hard failures.
    """
    with temporary_directory(source.parent, '.bakasu-kpm-merge-') as temporary:
        checkout = temporary / 'source'
        git(temporary, 'clone', '--quiet', '--shared', '--no-checkout', str(source), str(checkout))
        paths = ['/' + item['path'] for item in manifest['files']]
        git(checkout, 'sparse-checkout', 'set', '--no-cone', '--', *paths)
        git(checkout, 'checkout', '--quiet', '--detach', reference)
        prepared = temporary / 'reviewed.patch'
        prepared.write_bytes(patch)
        # A source bundle includes the selected history, not every remote
        # branch. Carry the reviewed preimages so a force-push or branch split
        # cannot remove the Git blobs required for an otherwise clean merge.
        for item in manifest['files']:
            if item['kind'] != 'update':
                continue
            base = ROOT / 'tools/patches/bakasu-kpm-base' / (item['before_sha256'] + '.source')
            if not base.exists():
                continue  # Historical objects may already be in this checkout.
            data = regular(base, MAX_FILE)
            if digest(data) != item['before_sha256']:
                raise KpmPortError('Reviewed BakaSU KPM merge base failed its locked digest')
            blob = hashlib.sha1(b'blob ' + str(len(data)).encode('ascii') + b'\0' + data).hexdigest()
            if os.fsdecode(git(checkout, 'hash-object', '-w', '--', str(base))).strip() != blob:
                raise KpmPortError('Reviewed BakaSU KPM base differs from its Git blob identity')
        applied = git(checkout, '-c', 'merge.conflictStyle=diff3', 'apply', '--3way',
                      '--whitespace=nowarn', str(prepared), check=False)[0]
        expected = {item['path'] for item in manifest['files']}
        navigation = split_path(NAVIGATION_BAR) if split_path(NAVIGATION_BAR) in expected else NAVIGATION_BAR
        conflicts = git(checkout, 'ls-files', '--unmerged').strip()
        if conflicts:
            resolve_parallel_additions(checkout)
        nav_superseded = bool(conflicts and resolve_superseded_navigation_bar(checkout, navigation))
        if (applied and not conflicts) or git(checkout, 'ls-files', '--unmerged').strip():
            raise KpmPortError('BakaSU KPM changes conflict with upstream source; no source was changed')
        paths = {item for item in os.fsdecode(git(checkout, 'diff', '--name-only', 'HEAD', '-z')).split('\0') if item}
        expected_changed = expected - ({navigation} if nav_superseded else set())
        if paths != expected_changed or git(checkout, 'diff', '--summary', 'HEAD', '--', *sorted(
                item['path'] for item in manifest['files'] if item['kind'] == 'update')).strip():
            raise KpmPortError('BakaSU KPM merge changed paths or modes outside its reviewed port')
        return {name: regular(safe_path(checkout, name), MAX_FILE) for name in expected}


def receipt_for(reference: str, tree: str, manifest: dict, before: dict, after: dict) -> dict:
    result = {'schema_version': 1, 'repository': REPOSITORY, 'source_ref': reference,
              'source_tree': tree, 'audited_ref': manifest['audited_ref'], 'patch': manifest['patch'],
              'api': API, 'files': {name: {'before_sha256': digest(before[name]) if before[name] is not None else None,
                  'after_sha256': digest(data), 'after_size': len(data)} for name, data in sorted(after.items())}}
    result['port_sha256'] = digest(json.dumps(result, sort_keys=True, separators=(',', ':')).encode())
    return result


def check_applied(source: Path, before: dict, after: dict, scope: tuple[str, ...]) -> None:
    for name, data in after.items():
        if not any(name == prefix or name.startswith(prefix + '/') for prefix in scope):
            continue
        if regular(safe_path(source, name), MAX_FILE) != data:
            raise KpmPortError('BakaSU KPM source differs from its exact audited port: ' + name)
    expected = {name for name in after if before[name] != after[name]
                and any(name == prefix or name.startswith(prefix + '/') for prefix in scope)}
    actual = changes(source, scope)
    if actual != expected:
        details = {'unexpected': sorted(actual - expected)[:8], 'missing': sorted(expected - actual)[:8]}
        raise KpmPortError('Additional source changes are outside the exact BakaSU KPM port: '
                           + json.dumps(details, ensure_ascii=True)[:1024])
    # Index edits are never part of this working-tree-only port.
    if git(source, 'diff', '--cached', '--name-only', 'HEAD', '-z', '--', *scope):
        raise KpmPortError('BakaSU KPM port must not alter or conceal staged source changes')
    if git(source, 'diff', '--no-ext-diff', '--no-renames', '--summary', 'HEAD', '--', *scope).strip():
        raise KpmPortError('BakaSU KPM port must preserve the original tracked source file modes')


def verify_bakasu_kpm_port(source: Path, reference: str, *, scope=None) -> dict:
    source, tree = checked_source(source, reference)
    manifest, patch = load_port_manifest()
    before, after = expected_port(source, reference, manifest, patch)
    receipt = strict_json(regular(safe_path(source, RECEIPT), 262144))
    expected = receipt_for(reference, tree, manifest, before, after)
    if json.dumps(receipt, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise KpmPortError('BakaSU KPM receipt differs from the actual frozen source and port')
    selected_scope = scopes(scope)
    check_applied(source, before, after, selected_scope)
    selected_after = {name: data for name, data in after.items()
                      if any(name == prefix or name.startswith(prefix + '/') for prefix in selected_scope)}
    selected_before = {name: before[name] for name in selected_after}
    reverse = materialized_patch(selected_before, selected_after)
    if reverse:
        with temporary_directory(source.parent, '.bakasu-kpm-reverse-') as scratch:
            prepared = scratch / 'reviewed.patch'
            prepared.write_bytes(reverse)
            git(source, 'apply', '--reverse', '--check', str(prepared))
    return expected


def restore_bakasu_kpm(source: Path, reference: str) -> dict:
    source, tree = checked_source(source, reference)
    if (source / RECEIPT).exists() or is_link(source / RECEIPT):
        return verify_bakasu_kpm_port(source, reference)
    manifest, patch = load_port_manifest()
    before, after = expected_port(source, reference, manifest, patch)
    if changes(source, TREES):
        raise KpmPortError('BakaSU KPM port requires clean, unmodified source trees')
    for name, data in before.items():
        path = safe_path(source, name)
        if (data is None and (path.exists() or is_link(path))) or (data is not None and regular(path, MAX_FILE) != data):
            raise KpmPortError('BakaSU KPM source changed before its atomic preflight')
    result = receipt_for(reference, tree, manifest, before, after)
    receipt = source / RECEIPT
    temporary = source / ('.gki-bakasu-kpm-port-' + uuid.uuid4().hex)
    published = False
    try:
        with temporary_directory(source.parent, '.bakasu-kpm-apply-') as scratch:
            prepared = scratch / 'reviewed.patch'
            prepared.write_bytes(materialized_patch(before, after))
            git(source, 'apply', '--check', str(prepared))
            git(source, 'apply', '--whitespace=nowarn', str(prepared))
            git(source, 'apply', '--reverse', '--check', str(prepared))
        check_applied(source, before, after, TREES)
        with temporary.open('xb') as stream:
            stream.write((json.dumps(result, sort_keys=True) + '\n').encode())
        os.link(temporary, receipt)
        published = True
    except (OSError, ValueError, UnicodeError):
        failed = False
        for name, original in before.items():
            try:
                path = safe_path(source, name)
                current = regular(path, MAX_FILE) if path.exists() else None
                if current not in (original, after[name]):
                    failed = True
                    continue
                if original is None:
                    if path.exists():
                        path.unlink()
                elif current != original:
                    path.write_bytes(original)
            except (OSError, ValueError):
                failed = True
        if published:
            receipt.unlink(missing_ok=True)
        if failed:
            raise KpmPortError('BakaSU KPM failed; independently changed files were preserved during rollback') from None
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--reference', required=True)
    parser.add_argument('--verify', action='store_true')
    parser.add_argument('--scope', action='append')
    args = parser.parse_args(argv)
    try:
        result = (verify_bakasu_kpm_port(args.source, args.reference, scope=args.scope) if args.verify
                  else restore_bakasu_kpm(args.source, args.reference))
    except (OSError, ValueError, UnicodeError):
        print('BakaSU KPM port verification failed; the frozen source is not safe to publish.')
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
