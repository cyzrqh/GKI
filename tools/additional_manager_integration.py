"""Native trust and SUSFS integration for the four additional root managers.

Next/official integration follows the reviewed OPlus recipes; the generic GKI
and Kow/Fina paths follow WildKernels' native root setup and SUSFS layout.
The existing SukiSU/BakaSU adapters are deliberately left in their own paths.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from manager_variants import ADDITIONAL_MANAGERS, manager_profile
from prepare_manager_lkm import native_version_code
from set_manager_signature import PACKAGE, atomic_write, replace_package, replace_setting
from snapshot_ksu_source import git, source_identity


def effective_susfs(variant: str, requested: bool) -> bool:
    manager_profile(variant)
    if variant == 'FinaSU' and not requested:
        raise ValueError('FinaSU 官方内核依赖 SUSFS，请启用 SUSFS')
    return requested


def configure(root: Path, size: str, digest: str, package: str, code: str, *, variant: str) -> Path:
    if variant not in ADDITIONAL_MANAGERS or package != manager_profile(variant)['package']:
        raise ValueError('Additional manager trust requires the native official application ID')
    if (not PACKAGE.fullmatch(package) or not re.fullmatch(r'[0-9]+', size)
            or not 64 <= int(size) <= 4096 or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or not re.fullmatch(r'[1-9][0-9]*', code)):
        raise ValueError('Invalid verified official APK certificate/version')
    source = root / 'KernelSU'
    reference = git(source, 'rev-parse', 'HEAD')
    identity = source_identity(source, reference)
    expected = native_version_code(source, identity['git_count'], variant=variant)
    if int(code) != expected:
        raise ValueError('Official manager APK and native kernel source versions differ')
    path = source / 'kernel/Kbuild'
    original = path.read_text(encoding='utf-8')
    updated = original
    if variant == 'KernelSU-Next':
        for key, value in (('KSU_NEXT_MANAGER_SIZE', str(int(size))), ('KSU_NEXT_MANAGER_HASH', digest)):
            updated = replace_setting(updated, key, value)
        # Native Next uses the same optional package macro with a different log label.
        anchor = 'ifdef KSU_MANAGER_PACKAGE\n'
        if updated.count(anchor) != 1 or '-DKSU_MANAGER_PACKAGE=\\"$(KSU_MANAGER_PACKAGE)\\"' not in updated:
            raise ValueError('Review the native Next manager package block')
        updated = updated.replace(anchor, 'KSU_MANAGER_PACKAGE := ' + package + '\n' + anchor, 1)
    else:
        for key, value in (('KSU_EXPECTED_SIZE', str(int(size))), ('KSU_EXPECTED_HASH', digest)):
            updated = replace_setting(updated, key, value)
        updated = replace_package(updated, package)
    # Preserve the actual upstream count, independently proved above. Freeze it
    # so the parent kernel Git history cannot change the nested driver's version.
    formula = '$(eval KSU_VERSION=$(shell expr 30000 + $(KSU_GIT_VERSION)))'
    if updated.count(formula) != 1:
        raise ValueError('Review the native manager version formula')
    updated = updated.replace(formula, 'KSU_VERSION := ' + code, 1)
    if updated != original:
        atomic_write(path, updated.encode('utf-8'))
    return path


def integrate_susfs(root: Path, dependency: Path, variant: str) -> None:
    if variant not in ADDITIONAL_MANAGERS:
        return
    source = root / 'KernelSU'
    from additional_susfs24 import VERSION as SUSFS24, dependency_version, integrate as integrate_24
    if dependency_version(dependency) == SUSFS24:
        name = {'KowSU': 'kow-susfs23', 'KernelSU-Next': 'next-susfs23',
                'KernelSU': 'official-susfs23'}.get(variant)
        if name is not None and variant != 'KowSU' and not (source / 'kernel/preinit/preinit.c').is_file():
            name += '-stable'
        integrate_24(source, dependency, variant, lambda: apply_next_port(source, name=name))
        return
    if variant == 'KowSU':
        from additional_manager_kpm import with_susfs
        with_susfs(source, variant, lambda: apply_next_port(source, name='kow-susfs23'))
    if variant == 'KernelSU-Next':
        name = 'next-susfs23' if (source / 'kernel/preinit/preinit.c').is_file() else 'next-susfs23-stable'
        from additional_manager_kpm import with_susfs
        with_susfs(source, variant, lambda: apply_next_port(source, name=name))
    if variant == 'KernelSU':
        patch = dependency / 'kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch'
        if not patch.is_file():
            raise ValueError('Missing the official KernelSU SUSFS integration patch')
        for reverse in (False, True):
            command = ['git', '-C', str(source), 'apply', '--check', '--recount']
            if reverse:
                command.append('--reverse')
            check = subprocess.run([*command, str(patch.resolve())], capture_output=True, timeout=30)
            if check.returncode == 0:
                if not reverse:
                    from additional_manager_kpm import with_susfs
                    def apply_direct():
                        subprocess.run(['git', '-C', str(source), 'apply', '--recount', str(patch.resolve())],
                                       check=True, capture_output=True, timeout=30)
                        verify_native_preinit_cleanup(source)
                    with_susfs(source, variant, apply_direct)
                verify_native_preinit_cleanup(source)
                return
        name = 'official-susfs23' if (source / 'kernel/preinit/preinit.c').is_file() else 'official-susfs23-stable'
        from additional_manager_kpm import with_susfs
        with_susfs(source, variant, lambda: apply_next_port(source, name=name))
    files = list((source / 'kernel').rglob('*.c'))
    combined = '\n'.join(p.read_text(encoding='utf-8') for p in files)
    symbols = (('susfs', 'ksu_preinit_handle_post_execveat', 'ksu_setup_preinit_file')
               if (source / 'kernel/preinit/preinit.c').is_file() or variant == 'FinaSU'
               else ('susfs', 'ksu_handle_execveat', 'ksu_handle_input_handle_event'))
    if not all(symbol in combined for symbol in symbols):
        raise ValueError('Selected manager lacks the required native SUSFS implementation')
    if variant in ('KernelSU', 'KernelSU-Next', 'KowSU'):
        verify_native_preinit_cleanup(source)


def verify_native_preinit_cleanup(source: Path) -> None:
    """Retain the native close syscall on both reviewed preinit cleanup paths."""
    preinit = source / 'kernel/preinit/preinit.c'
    if not preinit.exists() and not preinit.is_symlink():
        return  # Older stable sources retain their own preinit lifecycle.
    util = source / 'kernel/include/util.h'
    for path in (preinit, util):
        if (path.is_symlink() or not path.is_file() or path.stat().st_size > 262144
                or not path.resolve().is_relative_to(source.resolve())):
            raise ValueError('Missing or unsupported native preinit cleanup source: ' + str(path))
    from apply_susfs23 import verify_preinit_fd_cleanup
    verify_preinit_fd_cleanup(preinit.read_text(encoding='utf-8'), util.read_text(encoding='utf-8'))


def verify_legacy_next_lifecycle(source: Path) -> None:
    """Preserve Next's real late-load state without a removed profile initializer."""
    core = (source / 'kernel/core/init.c').read_text(encoding='utf-8')
    header = (source / 'kernel/include/ksu.h').read_text(encoding='utf-8')
    if (len(re.findall(r'^bool ksu_late_loaded\s*;', core, re.M)) != 1
            or len(re.findall(r'^extern bool ksu_late_loaded\s*;', header, re.M)) != 1):
        raise ValueError('Next native late-load state definition/declaration is missing')
    from validate_susfs_hooks import inspect_c_source
    calls, _ = inspect_c_source(source / 'kernel/core/init.c', core, symbols=('ksu_app_profile_init',))
    if calls:
        profile = source / 'kernel/policy/app_profile.c'
        _, definitions = inspect_c_source(profile, profile.read_text(encoding='utf-8'), symbols=('ksu_app_profile_init',))
        if not any(item.symbol == 'ksu_app_profile_init' and not item.is_static for item in definitions):
            raise ValueError('Next lifecycle calls a profile initializer removed by its SUSFS integration')
    from validate_susfs_hooks import strip_comments_and_literals
    supercall = (source / 'kernel/supercall/supercall.c').read_text(encoding='utf-8')
    dispatch = (source / 'kernel/supercall/dispatch.c').read_text(encoding='utf-8')
    declaration = (source / 'kernel/supercall/supercall.h').read_text(encoding='utf-8')
    signature = r'int\s+ksu_handle_toolkit_reboot\(int magic2, unsigned int cmd, void __user \*arg\)'
    if (not re.search(signature + r'\s*\{', supercall)
            or not re.search(signature + r'\s*;', declaration)
            or dispatch.count('return ksu_handle_toolkit_reboot(magic2, cmd, *arg);') != 1):
        raise ValueError('Next native toolkit reboot parameters are not connected to the SUSFS dispatcher')
    fd_handler = supercall.split('int ksu_supercall_reboot_handler(void __user **arg)', 1)[-1]
    fd_handler = fd_handler.split('\nint ksu_handle_toolkit_reboot', 1)[0]
    if re.search(r'\b(magic2|cmd|arg4|reply)\b', strip_comments_and_literals(fd_handler)):
        raise ValueError('Next FD installer incorrectly contains the toolkit command dispatcher')
    kbuild = (source / 'kernel/Kbuild').read_text(encoding='utf-8')
    extras = source / 'kernel/extras.c'
    callback = 'ksu_avc_spoof_late_init'
    _, definitions = inspect_c_source(extras, extras.read_text(encoding='utf-8'), symbols=(callback,))
    if (not re.search(r'^kernelsu-objs\s*\+=\s*extras\.o\s*$', kbuild, re.M)
            or not any(item.symbol == callback and not item.is_static for item in definitions)
            or core.count('ksu_avc_spoof_init();') != 1 or core.count('ksu_avc_spoof_exit();') != 1):
        raise ValueError('Next native boot callback is missing its Kbuild object or feature lifecycle')


def verify_stable_policy_bridge(source: Path) -> None:
    """Fixed SUSFS 6.6/6.12 provide strong policy wrappers, not optional pointers."""
    from validate_susfs_hooks import strip_comments_and_literals
    path = source / 'kernel/feature/selinux_hide.c'
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 262144:
        raise ValueError('Stable SUSFS policy bridge requires its real SELinux implementation')
    code = strip_comments_and_literals(path.read_text(encoding='utf-8'))
    for symbol in ('security_dump_masked_av_fn', 'context_struct_compute_av_fn'):
        declarations = re.findall(r'\bextern\s+void\s+' + symbol + r'\s*\([^;{}]+\)\s*;', code)
        # Exactly one declaration and one unconditional invocation remain.
        # A nullable callback, a repeated condition, or an omitted call is not
        # the reviewed direct ABI implemented by the fixed kernel providers.
        if len(declarations) != 1 or len(re.findall(r'\b' + symbol + r'\b', code)) != 2:
            raise ValueError('Stable SUSFS policy bridge must use its required direct function without a NULL check: ' + symbol)
        remaining = code.replace(declarations[0], '', 1)
        calls = re.findall(r'(?m)^\s*' + symbol + r'\s*\([^;{}]+\)\s*;', remaining)
        if len(calls) != 1:
            raise ValueError('Stable SUSFS policy bridge lost its required direct invocation: ' + symbol)


def verify_native_policy_generation(source: Path) -> None:
    """Keep the selected upstream's real policy generation and notifications."""
    selected = git(source, 'show', 'HEAD:kernel/selinux/rules.c')
    marker = 'pol->latest_granting = old_pol->latest_granting + 1;'
    if marker not in selected:
        return
    actual = (source / 'kernel/selinux/rules.c').read_text(encoding='utf-8')
    from validate_susfs_hooks import strip_comments_and_literals
    original = strip_comments_and_literals(selected)
    current = strip_comments_and_literals(actual)
    helper = r'\bstatic\s+void\s+reset_avc_cache\s*\(\s*u32\s+seqno\s*\)\s*\{.*?^\}'
    expected = re.search(helper, original, re.M | re.S)
    observed = re.search(helper, current, re.M | re.S)
    compact = lambda value: re.sub(r'\s+', '', value)
    if expected is None or observed is None or compact(expected[0]) != compact(observed[0]):
        raise ValueError('Native SELinux policy generation and notifications must retain the selected source')
    assignment = r'pol->latest_granting\s*=\s*old_pol->latest_granting\s*\+\s*1\s*;'
    publication = (assignment + r'[\s\S]*?rcu_assign_pointer\(selinux_state.policy, pol\);\s*'
                   r'synchronize_rcu\(\);\s*ksu_destroy_sepolicy\(old_pol\);\s*'
                   r'reset_avc_cache\(pol->latest_granting\);')
    for pattern in (assignment, publication, r'\breset_avc_cache\(pol->latest_granting\);'):
        required = len(re.findall(pattern, original))
        if not required or len(re.findall(pattern, current)) != required:
            raise ValueError('Native SELinux policy publication and generation updates must survive the SUSFS port')


def resolve_policy_sid_addition(source: Path, *, reverse: bool = False) -> bool:
    """Resolve only the reviewed SID hook adjacent to upstream's seqno fix.

    The old patch adds a hook after reset_avc_cache(); the selected upstream
    independently passes the policy's real generation into that call. Keep
    both. All other overlapping edits remain conflicts requiring review.
    """
    relative = 'kernel/selinux/rules.c'
    paths = git(source, 'diff', '--name-only', '--diff-filter=U').splitlines()
    if relative not in paths:
        return False
    path = source / relative
    if path.is_symlink() or not path.is_file():
        return False
    text = path.read_text(encoding='utf-8')
    conflict = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                          r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)
    matches = list(conflict.finditer(text))
    if len(matches) != 1 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 1:
        return False
    ours, base, theirs = matches[0].groups()
    old_call = 'reset_avc_cache();'
    new_call = 'reset_avc_cache(pol->latest_granting);'
    hook = r'(?:#ifdef CONFIG_KSU_SUSFS\s+susfs_set_batch_sid\(\);\s+#endif|susfs_set_batch_sid\(\);)'
    def with_hook(value: str, call: str) -> bool:
        return re.fullmatch(r'\s*' + re.escape(call) + r'\s+' + hook + r'\s*', value) is not None
    if not reverse:
        if (base.strip() != old_call or ours.strip() != new_call
                or not with_hook(theirs, old_call)):
            return False
        replacement = theirs.replace(old_call, new_call, 1)
    else:
        if (theirs.strip() != old_call or not with_hook(base, old_call)
                or not with_hook(ours, new_call)):
            return False
        replacement = theirs.replace(old_call, new_call, 1)
    updated = text[:matches[0].start()] + replacement + text[matches[0].end():]
    if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
        return False
    path.write_text(updated, encoding='utf-8', newline='\n')
    git(source, 'add', '--', relative)
    return True


NATIVE_VOLUMEUP_BLOCK = '''    if (*type == EV_KEY && *code == KEY_VOLUMEUP) {
        int val = *value;
        if (val) {
            // key pressed, count it
            volumeup_pressed_count += 1;
            if (is_volumeup_enough(volumeup_pressed_count)) {
                ksu_stop_input_hook_runtime();
            }
        }
    }
'''
GUARDED_VOLUMEUP_BLOCK = '''    if (*type == EV_KEY && *code == KEY_VOLUMEUP) {
        int val = *value;
        if (val) {
#ifdef CONFIG_KSU_SUSFS
            if (is_volumeup_enough(volumeup_pressed_count))
                return 0;
#endif
            // key pressed, count it
            volumeup_pressed_count += 1;
#ifndef CONFIG_KSU_SUSFS
            if (is_volumeup_enough(volumeup_pressed_count)) {
                ksu_stop_input_hook_runtime();
            }
#endif
        }
    }
'''


def verify_susfs_input_hook_guards(source: Path) -> None:
    """Ensure kprobe-only input teardown is never called under CONFIG_KSU_SUSFS."""
    path = source / 'kernel/runtime/ksud_integration.c'
    if path.is_symlink() or not path.is_file():
        return
    from ensure_susfs_headers import without_comments
    code = without_comments(path.read_text(encoding='utf-8'))
    if 'void ksu_stop_input_hook_runtime(void)' not in code:
        return
    # Track (active_under_susfs, known_susfs_truth_value_or_None) per #if level.
    stack: list[tuple[bool, bool | None]] = [(True, None)]
    susfs_lines: list[str] = []
    for line in code.splitlines():
        directive = re.match(r'^\s*#\s*(ifdef|ifndef|if|elif|else|endif)\b(.*)$', line)
        if directive:
            kind, expr = directive[1], directive[2].strip()
            current = stack[-1][0]
            if kind == 'ifdef':
                stack.append((current, True if expr == 'CONFIG_KSU_SUSFS' else None))
            elif kind == 'ifndef':
                stack.append((False, False) if expr == 'CONFIG_KSU_SUSFS' else (current, None))
            elif kind == 'if':
                excluded = bool(re.search(r'!\s*defined\s*\(\s*CONFIG_KSU_SUSFS\s*\)', expr))
                stack.append((False, False) if excluded else (current, None))
            elif kind == 'else' and len(stack) > 1:
                parent_active = stack[-2][0]
                known = stack[-1][1]
                if known is None:
                    stack[-1] = (parent_active, None)
                else:
                    stack[-1] = (parent_active and not known, not known)
            elif kind == 'elif' and len(stack) > 1:
                parent_active = stack[-2][0]
                excluded = bool(re.search(r'!\s*defined\s*\(\s*CONFIG_KSU_SUSFS\s*\)', expr))
                stack[-1] = (False, False) if excluded else (parent_active, None)
            elif kind == 'endif' and len(stack) > 1:
                stack.pop()
            continue
        if stack[-1][0]:
            susfs_lines.append(line)
    if re.search(r'\bksu_stop_input_hook_runtime\s*\(', '\n'.join(susfs_lines)):
        raise ValueError('SUSFS input hook handler calls ksu_stop_input_hook_runtime without !CONFIG_KSU_SUSFS guard')


def adapt_volumeup_input_hook(source: Path, *, reverse: bool = False) -> None:
    relative = 'kernel/runtime/ksud_integration.c'
    path = source / relative
    if path.is_symlink() or not path.is_file():
        return
    official = git(source, 'show', 'HEAD:' + relative)
    if NATIVE_VOLUMEUP_BLOCK not in official:
        return
    current = path.read_text(encoding='utf-8')
    if reverse:
        if current.count(GUARDED_VOLUMEUP_BLOCK) == 1:
            path.write_text(current.replace(GUARDED_VOLUMEUP_BLOCK, NATIVE_VOLUMEUP_BLOCK, 1),
                            encoding='utf-8', newline='\n')
            git(source, 'add', '--', relative)
    else:
        volumedown_guard = '#ifndef CONFIG_KSU_SUSFS\n            if (is_volumedown_enough(volumedown_pressed_count)) {'
        if volumedown_guard in current and current.count(NATIVE_VOLUMEUP_BLOCK) == 1:
            path.write_text(current.replace(NATIVE_VOLUMEUP_BLOCK, GUARDED_VOLUMEUP_BLOCK, 1),
                            encoding='utf-8', newline='\n')
            git(source, 'add', '--', relative)


def resolve_late_load_execve_stop(source: Path, *, reverse: bool = False) -> bool:
    """Keep upstream's late-load execve stop inside the kprobe-only SUSFS guard."""
    relative = 'kernel/core/init.c'
    paths = git(source, 'diff', '--name-only', '--diff-filter=U').splitlines()
    if relative not in paths:
        return False
    path = source / relative
    if path.is_symlink() or not path.is_file():
        return False
    text = path.read_text(encoding='utf-8')
    conflict = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                          r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)
    matches = list(conflict.finditer(text))
    if len(matches) != 1 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 1:
        return False
    match = matches[0]
    ours, base, theirs = match.groups()
    guard_open = '#if !defined(CONFIG_KSU_SUSFS) && defined(CONFIG_KPROBES)\n'
    stop_call = '\t\tksu_stop_ksud_execve_hook();\n'
    init_call = '\t\tksu_syscall_hook_manager_init();\n'
    prefix = '\t\tksu_allowlist_init();\n\t\tksu_load_allow_list();\n\n'
    if not text[:match.start()].endswith(prefix):
        return False
    if not reverse:
        if ((ours, base, theirs) != (stop_call, '', guard_open)
                or not text[match.end():].startswith(init_call + '#endif\n')):
            return False
        replacement = guard_open + stop_call
    else:
        if ((ours, base, theirs) != (guard_open + stop_call, guard_open, '')
                or not text[match.end():].startswith(init_call)):
            return False
        replacement = stop_call
    updated = text[:match.start()] + replacement + text[match.end():]
    if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
        return False
    path.write_text(updated, encoding='utf-8', newline='\n')
    git(source, 'add', '--', relative)
    return True


def apply_next_port(source: Path, *, name: str = 'next-susfs23') -> None:
    if name not in ('next-susfs23', 'official-susfs23', 'next-susfs23-stable', 'official-susfs23-stable', 'kow-susfs23'):
        raise ValueError('Unsupported reviewed SUSFS compatibility port')
    directory = Path(__file__).resolve().parent / 'patches'
    patch = directory / (name + '.patch')
    inventory = json.loads((directory / (name + '-base') / 'objects.json').read_text(encoding='utf-8'))
    if hashlib.sha256(patch.read_bytes()).hexdigest() != inventory['patch_sha256']:
        raise ValueError('Next SUSFS port differs from its reviewed digest')
    def verify():
        verify_native_preinit_cleanup(source)
        if name in ('next-susfs23-stable', 'official-susfs23-stable'):
            verify_stable_policy_bridge(source)
        if name == 'next-susfs23-stable':
            verify_legacy_next_lifecycle(source)
        elif name == 'kow-susfs23':
            from verify_kow_susfs import verify_kow_port
            verify_kow_port(source)
        if name in ('official-susfs23', 'official-susfs23-stable', 'kow-susfs23'):
            from ensure_official_init_compat import ensure_official_init_compat
            ensure_official_init_compat(source)
        verify_native_policy_generation(source)
        verify_susfs_input_hook_guards(source)

    if name == 'kow-susfs23':
        from kow_susfs_compat import apply_reviewed_kow_port
        if apply_reviewed_kow_port(source):
            verify()
            return

    def call(repo, *args):
        return subprocess.run(['git', '-C', str(repo), '-c', 'core.autocrlf=false',
                               '-c', 'merge.conflictStyle=diff3', *args],
                              capture_output=True, timeout=120)

    def apply_three_way(checked, layout, *, reverse=False):
        if reverse and name == 'next-susfs23':
            adapt_volumeup_input_hook(checked, reverse=True)
        args = ('--reverse',) if reverse else ()
        exclusions = ()
        if layout is not None:
            from next_susfs_layout import NATIVE_BLOBS
            exclusions = tuple('--exclude=' + path for path in NATIVE_BLOBS)
            if call(checked, 'apply', *args, '--index', '--recount', str(layout)).returncode:
                raise ValueError('Reviewed Next task marker layout could not be applied reversibly')
        applied = call(checked, 'apply', *args, '--3way', *exclusions, str(patch))
        unmerged = call(checked, 'ls-files', '--unmerged')
        if unmerged.returncode:
            raise ValueError('Could not inspect the SUSFS merge index')
        direction = 'reverse' if reverse else 'forward'
        if not unmerged.stdout.strip():
            if applied.returncode:
                raise ValueError(f'Reviewed SUSFS {direction} patch application failed')
            if not reverse and name == 'next-susfs23':
                adapt_volumeup_input_hook(checked, reverse=False)
            return
        # Run every applicable rule even when another file has already been
        # resolved. The index, not Git's exit status, decides what remains.
        resolve_policy_sid_addition(checked, reverse=reverse)
        if name == 'next-susfs23':
            resolve_late_load_execve_stop(checked, reverse=reverse)
            from susfs_setprocattr_compat import resolve_setprocattr
            resolve_setprocattr(checked, reverse=reverse)
        remaining = call(checked, 'diff', '--name-only', '--diff-filter=U')
        if remaining.returncode:
            raise ValueError('Could not inspect the remaining SUSFS conflicts')
        paths = remaining.stdout.decode('utf-8', errors='replace').splitlines()
        if paths:
            raise ValueError(f'Reviewed SUSFS {direction} merge needs adaptation: ' + ', '.join(paths))
        if not reverse and name == 'next-susfs23':
            adapt_volumeup_input_hook(checked, reverse=False)

    if call(source, 'apply', '--reverse', '--check', str(patch)).returncode == 0:
        verify()
        return
    if call(source, 'apply', '--check', str(patch)).returncode == 0:
        result = call(source, 'apply', str(patch))
        if result.returncode:
            raise ValueError('The reviewed Next SUSFS port could not be applied')
        verify()
        return
    # Rebase the complete reviewed port in a disposable checkout. Never accept
    # --3way --check alone: it may report success while leaving conflicted hunks.
    with tempfile.TemporaryDirectory(prefix='gki-next-port-') as temporary:
        checked = Path(temporary) / 'source'
        result = subprocess.run(['git', 'clone', '--shared', '--no-checkout', '--config', 'core.autocrlf=false',
                                 str(source.resolve()), str(checked)], capture_output=True, timeout=120)
        if result.returncode:
            raise ValueError('Could not prepare the independent Next port validation checkout')
        reference = git(source, 'rev-parse', 'HEAD')
        if call(checked, 'checkout', '--detach', reference).returncode:
            raise ValueError('Next port validation checkout does not contain the selected official source')
        for identity, digest in inventory['objects'].items():
            raw = (directory / (name + '-base') / (digest + '.source')).read_bytes()
            if (hashlib.sha256(raw).hexdigest() != digest
                    or hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != identity):
                raise ValueError('Next SUSFS merge preimage differs from its reviewed digest')
            seeded = subprocess.run(['git', '-C', str(checked), 'hash-object', '-w', '--stdin'],
                                    input=raw, capture_output=True, timeout=20)
            if seeded.returncode or seeded.stdout.strip().decode() != identity:
                raise ValueError('Cannot seed the reviewed Next SUSFS merge preimage')
        layout = None
        if name == 'next-susfs23':
            from next_susfs_layout import layout_patch, verify_layout
            layout = layout_patch(checked, patch)
        apply_three_way(checked, layout)
        if layout is not None:
            verify_layout(checked)
        verify_native_preinit_cleanup(checked)
        verify_native_policy_generation(checked)
        prepared = Path(temporary) / 'rebased.patch'
        prepared.write_bytes(call(checked, 'diff', '--binary', '--full-index', 'HEAD', '--', 'kernel').stdout)
        apply_three_way(checked, layout, reverse=True)
        if call(checked, 'diff', '--quiet', 'HEAD', '--', 'kernel', 'uapi').returncode:
            raise ValueError('SUSFS port could not reverse back to the exact selected official source')
        if prepared.stat().st_size and call(source, 'apply', '--reverse', '--check', str(prepared)).returncode == 0:
            # The complete port may already use the selected upstream's
            # reviewed policy-generation call instead of the old patch context.
            verify()
            return
        if (not prepared.stat().st_size or call(source, 'apply', '--check', str(prepared)).returncode
                or call(source, 'apply', str(prepared)).returncode):
            raise ValueError('Rebased Next SUSFS port could not pass the real source dry run')
        verify()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel-root', type=Path, required=True)
    parser.add_argument('--variant', choices=ADDITIONAL_MANAGERS, default=os.environ.get('KSU_VARIANT'))
    parser.add_argument('--susfs-dir', type=Path)
    args = parser.parse_args()
    if args.susfs_dir:
        integrate_susfs(args.kernel_root, args.susfs_dir, args.variant)
    else:
        configure(args.kernel_root, os.environ['MANAGER_CERT_SIZE'], os.environ['MANAGER_CERT_SHA256'],
                  os.environ['MANAGER_PACKAGE'], os.environ['MANAGER_VERSION_CODE'], variant=args.variant)


if __name__ == '__main__':
    main()
