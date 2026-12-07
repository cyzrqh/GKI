"""Replay the native Next inode-label update through the real reviewed patch."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from additional_manager_integration import (GUARDED_VOLUMEUP_BLOCK, NATIVE_VOLUMEUP_BLOCK,
                                           adapt_volumeup_input_hook, resolve_late_load_execve_stop,
                                           verify_susfs_input_hook_guards)
from next_setxattr_compat import (BASE_SHA256, KALLSYMS_COMPAT_MACROS, KALLSYMS_FN_DECLARATIONS,
                                  KALLSYMS_INIT, KALLSYMS_NATIVE_SHA256, NATIVE_SHA256,
                                  OLD_COMPAT_MACROS, PATH, UTIL_HEADER, native_update, resolve_setxattr)
from oplus_compat import function_text
from susfs_setprocattr_compat import resolve_setprocattr


@unittest.skipUnless(shutil.which('git'), 'Git is required for the actual forward/reverse port')
class NativeInodeLabelPortTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='next-inode-port-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.file = self.source / PATH
        self.file.parent.mkdir(parents=True)
        fixture = ROOT / 'tests/fixtures/next-setxattr'
        raw = (fixture / 'selinux_hide.c').read_bytes()
        provenance = json.loads((fixture / 'provenance.json').read_text())
        self.assertEqual(NATIVE_SHA256, provenance['sha256'])
        self.assertEqual(NATIVE_SHA256, hashlib.sha256(raw).hexdigest())
        self.official = raw.decode()
        self.file.write_bytes(raw)
        self.git('init')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'merge.conflictStyle', 'diff3')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('add', '--', PATH)
        self.git('commit', '-m', 'Pinned official inode-label source')
        patches = ROOT / 'tools/patches'
        base = (patches / 'next-susfs23-base' / (BASE_SHA256 + '.source')).read_bytes()
        self.git('hash-object', '-w', '--stdin', input=base)
        original = (patches / 'next-susfs23.patch').read_text(encoding='utf-8')
        begin = original.index('diff --git a/' + PATH + ' b/' + PATH + '\n')
        end = original.index('\ndiff --git ', begin + 1)
        self.patch = self.root / 'reviewed.patch'
        self.patch.write_text(original[begin:end] + '\n', encoding='utf-8', newline='\n')

    def git(self, *arguments, input=None, success=True):
        result = subprocess.run(['git', '-C', str(self.source), *arguments], input=input,
                                capture_output=True, timeout=30)
        if success:
            self.assertEqual(0, result.returncode, result.stderr.decode(errors='replace'))
        return result

    def apply(self, *, reverse=False):
        arguments = ['apply', '--3way', str(self.patch)]
        if reverse:
            arguments.insert(1, '--reverse')
        result = self.git(*arguments, success=False)
        self.assertEqual(1, result.returncode)
        self.assertIn(b'<<<<<<<', self.file.read_bytes())

    def test_complete_native_checks_survive_forward_and_exact_reverse(self):
        self.apply()
        self.assertTrue(resolve_setprocattr(self.source))
        ported = self.file.read_text(encoding='utf-8')
        _, helper = native_update(self.official)
        self.assertIn(helper.replace('backup_rc = security_context_to_sid_with_policy(',
                                    'backup_rc = __security_context_to_sid_with_policy('), ported)
        for callback in ('security_context_to_sid_live', 'string_to_context_struct'):
            self.assertEqual(function_text(self.official, callback), function_text(ported, callback))
        enable = function_text(ported, 'ksu_selinux_hide_enable')
        self.assertIn('ret = selinux_hide_init_setxattr();', enable)
        self.assertIn('ret = ksu_lsm_hook(&selinux_inode_setxattr_hook);', enable)
        self.assertIn('unhook:\n    ksu_selinux_hide_unhook();', enable)
        self.assertLess(enable.index('ksu_selinux_hide_keep_backup = true;'),
                        enable.index('ret = ksu_lsm_hook(&selinux_inode_setxattr_hook);'))
        unhook = function_text(ported, 'ksu_selinux_hide_unhook')
        self.assertLess(unhook.index('ksu_lsm_unhook(&selinux_inode_setxattr_hook);'),
                        unhook.index('ksu_samsung_device_detected()'))
        self.assertIn('if (!ksu_selinux_hide_keep_backup && backup_sepolicy)', ported)
        self.apply(reverse=True)
        self.assertTrue(resolve_setprocattr(self.source, reverse=True))
        self.assertEqual(self.official, self.file.read_text(encoding='utf-8'))
        self.git('diff', '--quiet', 'HEAD', '--', PATH)

    def test_unreviewed_original_and_mutated_worktree_are_rejected(self):
        self.apply()
        conflict = self.file.read_text(encoding='utf-8')
        self.assertIsNone(resolve_setxattr(self.source, conflict, self.official + '\n', reverse=False))
        self.file.write_text(conflict + '/* unrelated edit */\n', encoding='utf-8', newline='\n')
        self.assertFalse(resolve_setprocattr(self.source))

    def test_reverse_rejects_changed_registered_hook_or_permission_checks(self):
        for before, after in (('CAP_MAC_ADMIN', 'CAP_SYS_ADMIN'),
                              ('ret = ksu_lsm_hook(&selinux_inode_setxattr_hook);', 'ret = 0;')):
            with self.subTest(before=before):
                self.git('reset', '--hard', 'HEAD')
                self.apply()
                self.assertTrue(resolve_setprocattr(self.source))
                ported = self.file.read_text(encoding='utf-8').replace(before, after, 1)
                self.file.write_text(ported, encoding='utf-8', newline='\n')
                self.git('add', '--', PATH)
                self.apply(reverse=True)
                self.assertFalse(resolve_setprocattr(self.source, reverse=True))

    def _kallsyms_official(self) -> str:
        updated = self.official.replace('#include "hook/lsm_hook.h"\n',
                                        '#include "hook/lsm_hook.h"\n' + UTIL_HEADER, 1)
        fn_anchor = ('static void (*context_struct_compute_av_fn)(struct policydb *policydb, struct context *scontext,\n'
                     '                                            struct context *tcontext, u16 tclass, struct av_decision *avd,\n'
                     '                                            struct extended_perms *xperms) = NULL;\n')
        updated = updated.replace(fn_anchor, fn_anchor + KALLSYMS_FN_DECLARATIONS, 1)
        updated = updated.replace(OLD_COMPAT_MACROS, KALLSYMS_COMPAT_MACROS, 1)
        updated = updated.replace(
            'if (!cap_capable(current_cred(), &init_user_ns, CAP_MAC_ADMIN, CAP_OPT_NOAUDIT))',
            'if (!cap_capable_fn || !cap_capable_fn(current_cred(), &init_user_ns, CAP_MAC_ADMIN, CAP_OPT_NOAUDIT))', 1)
        updated = updated.replace(
            '        // Strip only final NUL so embedded NUL bytes remain in audit log\n',
            '        if (!audit_log_n_untrustedstring_fn)\n            goto call_orig;\n\n'
            '        // Strip only final NUL so embedded NUL bytes remain in audit log\n', 1)
        updated = updated.replace('            audit_log_n_untrustedstring(ab, value, audit_size);\n',
                                  '            audit_log_n_untrustedstring_fn(ab, value, audit_size);\n', 1)
        updated = updated.replace(
            '    rc = ksu_security_validate_transition_compat(isec->sid, newsid, sid, isec->sclass);\n',
            '    if (!security_validate_transition_fn)\n        goto call_orig;\n'
            '    rc = ksu_security_validate_transition_compat(isec->sid, newsid, sid, isec->sclass);\n', 1)
        lookup_anchor = ('    context_struct_compute_av_fn = find_kernel_symbol_exact("context_struct_compute_av");\n'
                         '    if (!context_struct_compute_av_fn) {\n'
                         '        pr_warn("context_struct_compute_av not found!\\n");\n'
                         '    }\n')
        updated = updated.replace(lookup_anchor, lookup_anchor + KALLSYMS_INIT, 1)
        self.assertEqual(KALLSYMS_NATIVE_SHA256, hashlib.sha256(updated.encode()).hexdigest())
        return updated

    def test_kallsyms_selinux_hide_port_survives_forward_and_exact_reverse(self):
        kallsyms_official = self._kallsyms_official()
        self.file.write_text(kallsyms_official, encoding='utf-8', newline='\n')
        self.git('add', '--', PATH)
        self.git('commit', '-m', 'Kallsyms SELinux hide update')
        self.apply()
        self.assertTrue(resolve_setprocattr(self.source))
        ported = self.file.read_text(encoding='utf-8')
        self.assertIn('#include "util.h"\n', ported)
        self.assertNotIn('#define ksu_avc_has_perm_compat(', ported)
        enable = function_text(ported, 'ksu_selinux_hide_enable')
        for symbol in ('cap_capable', 'audit_log_n_untrustedstring', 'security_validate_transition'):
            lookup = f'{symbol}_fn = find_kernel_symbol_exact("{symbol}");'
            self.assertIn(lookup, enable)
            self.assertLess(enable.index(lookup), enable.index('#ifndef CONFIG_KSU_SUSFS'))
        self.apply(reverse=True)
        self.assertTrue(resolve_setprocattr(self.source, reverse=True))
        self.assertEqual(kallsyms_official, self.file.read_text(encoding='utf-8'))
        self.git('diff', '--quiet', 'HEAD', '--', PATH)

    def test_late_load_execve_stop_and_volumeup_guard_round_trip(self):
        init_path = self.source / 'kernel/core/init.c'
        init_path.parent.mkdir(parents=True, exist_ok=True)
        base_init = ('int kernelsu_init(void)\n{\n\tif (ksu_late_loaded) {\n'
                     '\t\tksu_allowlist_init();\n\t\tksu_load_allow_list();\n\n'
                     '\t\tksu_syscall_hook_manager_init();\n\t}\n\treturn 0;\n}\n')
        theirs_init = base_init.replace(
            '\t\tksu_syscall_hook_manager_init();\n',
            '#if !defined(CONFIG_KSU_SUSFS) && defined(CONFIG_KPROBES)\n'
            '\t\tksu_syscall_hook_manager_init();\n#endif\n')
        ours_init = base_init.replace(
            '\t\tksu_syscall_hook_manager_init();\n',
            '\t\tksu_stop_ksud_execve_hook();\n\t\tksu_syscall_hook_manager_init();\n')
        init_path.write_text(base_init, encoding='utf-8', newline='\n')
        self.git('add', '--', 'kernel/core/init.c')
        self.git('commit', '-m', 'Base init')
        base_commit = self.git('rev-parse', 'HEAD').stdout.decode().strip()
        init_path.write_text(theirs_init, encoding='utf-8', newline='\n')
        init_patch = self.root / 'init.patch'
        init_patch.write_bytes(self.git('diff', '--full-index', base_commit, '--', 'kernel/core/init.c').stdout)
        init_path.write_text(ours_init, encoding='utf-8', newline='\n')
        ksud_path = self.source / 'kernel/runtime/ksud_integration.c'
        ksud_path.parent.mkdir(parents=True, exist_ok=True)
        native_ksud = (
            'int ksu_handle_input_handle_event(unsigned int *type, unsigned int *code, int *value)\n{\n'
            '    if (*type == EV_KEY && *code == KEY_VOLUMEDOWN) {\n'
            '        if (*value) {\n'
            '#ifndef CONFIG_KSU_SUSFS\n'
            '            if (is_volumedown_enough(volumedown_pressed_count)) {\n'
            '                ksu_stop_input_hook_runtime();\n'
            '            }\n'
            '#endif\n'
            '        }\n'
            '    }\n\n'
            + NATIVE_VOLUMEUP_BLOCK
            + '    return 0;\n}\n'
            '#ifndef CONFIG_KSU_SUSFS\nvoid ksu_stop_input_hook_runtime(void) {}\n#endif\n'
        )
        ksud_path.write_text(native_ksud, encoding='utf-8', newline='\n')
        self.git('add', '--', 'kernel/core/init.c', 'kernel/runtime/ksud_integration.c')
        self.git('commit', '-m', 'Upstream late-load stop and volume-up rescue')

        with self.assertRaises(ValueError):
            verify_susfs_input_hook_guards(self.source)
        self.assertEqual(1, self.git('apply', '--3way', str(init_patch), success=False).returncode)
        self.assertTrue(resolve_late_load_execve_stop(self.source))
        adapt_volumeup_input_hook(self.source, reverse=False)
        verify_susfs_input_hook_guards(self.source)
        self.assertIn(GUARDED_VOLUMEUP_BLOCK, ksud_path.read_text(encoding='utf-8'))

        adapt_volumeup_input_hook(self.source, reverse=True)
        self.assertEqual(1, self.git('apply', '--reverse', '--3way', str(init_patch), success=False).returncode)
        self.assertTrue(resolve_late_load_execve_stop(self.source, reverse=True))
        self.assertEqual(ours_init, init_path.read_text(encoding='utf-8'))
        self.assertEqual(native_ksud, ksud_path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
