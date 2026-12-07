"""Rebase the reviewed Next port across its native inode-label lifecycle update."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile


PATH = 'kernel/feature/selinux_hide.c'
NATIVE_SHA256 = '30de2610ada01233cd9ab4521716416951be623e710863e8c9bdcbd9e6e69dfb'
KALLSYMS_NATIVE_SHA256 = '80cc400041b58f6aa70942b9be552e96545a0af152e09128f9c084daa35c84f1'
BASE_SHA256 = 'b7a6d74a64d49a11552a10595f284d2340d36d55defcf49f0ccdc9f5896c9ee2'
PORT_SHA256 = 'b8733090001948e211f9e45b92c9acb185bed998dc9c2f421ee19283f6cfc818'
HEADERS = '#include <linux/security.h>\n#include <linux/xattr.h>\n'
UTIL_HEADER = '#include "util.h"\n'
KEEP = 'static bool ksu_selinux_hide_keep_backup __read_mostly = false;\n'
KALLSYMS_FN_DECLARATIONS = '''static int (*cap_capable_fn)(const struct cred *cred, struct user_namespace *targ_ns, int cap,
                             unsigned int opts) = NULL;
static void (*audit_log_n_untrustedstring_fn)(struct audit_buffer *ab, const char *string, size_t len) = NULL;
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 6, 0)
static int (*security_validate_transition_fn)(u32 oldsid, u32 newsid, u32 tasksid, u16 tclass) = NULL;
#else
static int (*security_validate_transition_fn)(struct selinux_state *state, u32 oldsid, u32 newsid, u32 tasksid,
                                              u16 tclass) = NULL;
#endif
'''
OLD_COMPAT_MACROS = '''#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 6, 0)
#define ksu_avc_has_perm_compat(...) avc_has_perm(__VA_ARGS__)
#define ksu_security_bounded_transition_compat(...) security_bounded_transition(__VA_ARGS__)
#define ksu_security_validate_transition_compat(...) security_validate_transition(__VA_ARGS__)
#else
#define ksu_avc_has_perm_compat(...) avc_has_perm(&selinux_state, __VA_ARGS__)
#define ksu_security_bounded_transition_compat(...) security_bounded_transition(&selinux_state, __VA_ARGS__)
#define ksu_security_validate_transition_compat(...) security_validate_transition(&selinux_state, __VA_ARGS__)
#endif
'''
KALLSYMS_COMPAT_MACROS = '''#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 6, 0)
#define ksu_security_bounded_transition_compat(...) security_bounded_transition(__VA_ARGS__)
#define ksu_security_validate_transition_compat(...) security_validate_transition_fn(__VA_ARGS__)
#else
#define ksu_security_bounded_transition_compat(...) security_bounded_transition(&selinux_state, __VA_ARGS__)
#define ksu_security_validate_transition_compat(...) security_validate_transition_fn(&selinux_state, __VA_ARGS__)
#endif
'''
KALLSYMS_INIT = '''
    cap_capable_fn = find_kernel_symbol_exact("cap_capable");
    if (!cap_capable_fn) {
        pr_warn("cap_capable not found!\\n");
    }
    audit_log_n_untrustedstring_fn = find_kernel_symbol_exact("audit_log_n_untrustedstring");
    if (!audit_log_n_untrustedstring_fn) {
        pr_warn("audit_log_n_untrustedstring not found!\\n");
    }
    security_validate_transition_fn = find_kernel_symbol_exact("security_validate_transition");
    if (!security_validate_transition_fn) {
        pr_warn("security_validate_transition not found!\\n");
    }
'''
INITIALIZE = '''    ret = selinux_hide_init_setxattr();
    if (ret) {
        pr_err("selinux_hide: init: setxattr helpers err: %d\\n", ret);
        return ret;
    }
'''
RETAIN = '''    // Keep backup once hooks may run, including failed enable attempts
    ksu_selinux_hide_keep_backup = true;
'''
REGISTER = '''    ret = ksu_lsm_hook(&selinux_inode_setxattr_hook);
    if (ret) {
        pr_err("selinux_hide: init: selinux_inode_setxattr_hook err: %d\\n", ret);
        goto unhook;
    }

'''
UNREGISTER = '    ksu_lsm_unhook(&selinux_inode_setxattr_hook);\n'


def replace_once(text: str, before: str, after: str) -> str:
    if text.count(before) != 1:
        raise ValueError('Review changed native Next inode-label lifecycle')
    return text.replace(before, after, 1)


def native_update(official: str) -> tuple[str, str]:
    """Separate the exact upstream additions while retaining its parser fixes."""
    digest = hashlib.sha256(official.encode()).hexdigest()
    if digest not in (NATIVE_SHA256, KALLSYMS_NATIVE_SHA256):
        raise ValueError('Unreviewed native Next inode-label source')
    begin = official.index('static int (*inode_doinit_with_dentry_fn)')
    end = official.index('static DEFINE_STATIC_KEY_FALSE(fake_status_initialize_key);')
    helper = official[begin:end]
    normalized = official
    for addition in (HEADERS, KEEP, helper, INITIALIZE, RETAIN, REGISTER, UNREGISTER):
        normalized = replace_once(normalized, addition, '')
    if digest == KALLSYMS_NATIVE_SHA256:
        normalized = replace_once(normalized, '#include "hook/lsm_hook.h"\n' + UTIL_HEADER, '#include "hook/lsm_hook.h"\n')
        normalized = replace_once(normalized, KALLSYMS_FN_DECLARATIONS, '')
        normalized = replace_once(normalized, KALLSYMS_COMPAT_MACROS, OLD_COMPAT_MACROS)
        normalized = replace_once(normalized, KALLSYMS_INIT, '')
    return normalized, helper


def restore_update(ported: str, helper: str, *, kallsyms: bool = False) -> str:
    """Keep native permission/audit checks and their matched register/unregister."""
    ported = replace_once(ported, '#include <linux/mutex.h>\n', '#include <linux/mutex.h>\n' + HEADERS)
    running = 'bool ksu_selinux_hide_running __read_mostly = false;\n'
    ported = replace_once(ported, running, running + KEEP)
    # The existing SUSFS ABI exposes a six-argument service on 6.6+, while
    # this native fallback retains its original eight-argument dual parse.
    helper = replace_once(helper, 'backup_rc = security_context_to_sid_with_policy(',
                          'backup_rc = __security_context_to_sid_with_policy(')
    status = 'DEFINE_STATIC_KEY_FALSE(fake_status_initialize_key);\n'
    ported = replace_once(ported, status, helper + status)
    opening = 'static int ksu_selinux_hide_enable()\n{\n'
    ported = replace_once(ported, opening, opening + '    int ret;\n')
    ported = replace_once(ported, '#ifndef CONFIG_KSU_SUSFS\n    int ret;\n', '#ifndef CONFIG_KSU_SUSFS\n')
    boundary = '''        return -EAGAIN;
    }
    security_dump_masked_av_fn ='''
    ported = replace_once(ported, boundary, boundary.replace('    security_dump_masked_av_fn =',
                                                           INITIALIZE + '    security_dump_masked_av_fn ='))
    slot = '    orig_context_write = *context_write;\n'
    ported = replace_once(ported, slot, slot + RETAIN)
    status_hook = '#ifndef CONFIG_KSU_SUSFS\n    hook_selinux_status_open();\n#endif\n\n    return 0;\n'
    ported = replace_once(ported, status_hook, RETAIN + REGISTER + status_hook)
    # The new hook is active in either build mode, so its rollback must be
    # available in either mode and also run before a Samsung early return.
    unhook = 'static void ksu_selinux_hide_unhook()\n{\n'
    ported = replace_once(ported, unhook, unhook + UNREGISTER)
    rollback = '''#ifndef CONFIG_KSU_SUSFS
unhook:
    ksu_selinux_hide_unhook();
    return -ENOSYS;
#endif
'''
    ported = replace_once(ported, rollback, rollback.removeprefix('#ifndef CONFIG_KSU_SUSFS\n').removesuffix('#endif\n'))
    if kallsyms:
        ported = replace_once(ported, '#include "hook/lsm_hook.h"\n', '#include "hook/lsm_hook.h"\n' + UTIL_HEADER)
        fn_anchor = ('static void (*context_struct_compute_av_fn)(struct policydb *policydb, struct context *scontext,\n'
                     '                                            struct context *tcontext, u16 tclass, struct av_decision *avd,\n'
                     '                                            struct extended_perms *xperms) = NULL;\n')
        ported = replace_once(ported, fn_anchor, fn_anchor + KALLSYMS_FN_DECLARATIONS)
        ported = replace_once(ported, OLD_COMPAT_MACROS, KALLSYMS_COMPAT_MACROS)
        lookup_anchor = ('    context_struct_compute_av_fn = find_kernel_symbol_exact("context_struct_compute_av");\n'
                         '    if (!context_struct_compute_av_fn) {\n'
                         '        pr_warn("context_struct_compute_av not found!\\n");\n'
                         '    }\n')
        ported = replace_once(ported, lookup_anchor, lookup_anchor + KALLSYMS_INIT)
    return ported


def merge(directory: Path, ours: str, base: str, theirs: str) -> str:
    for name, value in (('ours', ours), ('base', base), ('theirs', theirs)):
        (directory / name).write_text(value, encoding='utf-8', newline='\n')
    process = subprocess.run(['git', 'merge-file', '-p', '--diff3', '-L', 'ours', '-L', 'base', '-L', 'theirs',
                              'ours', 'base', 'theirs'], cwd=directory, capture_output=True, timeout=30)
    if not 0 <= process.returncode <= 127:
        raise ValueError('Cannot review the native Next inode-label merge')
    return process.stdout.decode('utf-8')


def resolve_setxattr(source: Path, conflicted: str, official: str, *, reverse: bool) -> str | None:
    digest = hashlib.sha256(official.encode()).hexdigest()
    if digest not in (NATIVE_SHA256, KALLSYMS_NATIVE_SHA256):
        return None
    stages = [subprocess.check_output(['git', '-C', str(source), 'show', f':{index}:{PATH}'], timeout=30)
              .decode('utf-8') for index in (1, 2, 3)]
    base, ours, theirs = stages
    if reverse:
        base, theirs = theirs, base
    if (hashlib.sha256(base.encode()).hexdigest() != BASE_SHA256
            or hashlib.sha256(theirs.encode()).hexdigest() != PORT_SHA256):
        return None
    normalized, helper = native_update(official)
    from susfs_setprocattr_compat import resolved_text
    with tempfile.TemporaryDirectory(prefix='next-inode-label-') as temporary:
        directory = Path(temporary)
        merged = merge(directory, normalized, base, theirs)
        ported = resolved_text(merged, normalized, reverse=False)
        if ported is None:
            return None
        expected = restore_update(ported, helper, kallsyms=(digest == KALLSYMS_NATIVE_SHA256))
        if ours != (expected if reverse else official):
            return None
        original = merge(directory, stages[1], stages[0], stages[2])
        if conflicted != original:
            return None
    return official if reverse else expected
