"""Replay the Next build layout on the project's existing patch preimages."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import next_susfs_layout as layout

PATCH = ROOT / 'tools/patches/next-susfs23.patch'
BASE = PATCH.with_name('next-susfs23-base')


@unittest.skipUnless(shutil.which('git'), 'Git is required for an actual reverse application')
class NextLayoutTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.source), '-c', 'core.autocrlf=false', *args],
                                       text=True, encoding='utf-8').strip()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / 'source'
        self.source.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        inventory = json.loads((BASE / 'objects.json').read_text(encoding='utf-8'))['objects']
        reviewed = PATCH.read_text(encoding='utf-8')
        self.original = {}
        for name in layout.NATIVE_BLOBS:
            oid = reviewed.split(f'diff --git a/{name} b/{name}\nindex ')[1][:40]
            value = (BASE / (inventory[oid] + '.source')).read_text(encoding='utf-8')
            if name == layout.SETUID:
                value = value.replace('    ksu_install_fd();', '    /* native upstream statement */')
            elif name == layout.ALLOWLIST:
                start = 'bool ksu_uid_should_umount(uid_t uid)\n{\n'
                value = value.replace(start + '    struct app_profile *profile;\n    bool res;\n', start)
            elif name == layout.PROFILE:
                value = re.sub(r'    for_each_thread [^\n]+\n[^\n]+\n    }',
                               '    rcu_read_lock();\n    for_each_thread (p, t) {\n'
                               '        native_iteration(t);\n    }\n    rcu_read_unlock();', value)
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding='utf-8', newline='\n')
            self.original[name] = value
        self.git('add', 'kernel')
        self.git('commit', '-qm', 'Synthetic Next layout')
        self.objects = {name: self.git('rev-parse', 'HEAD:' + name) for name in layout.NATIVE_BLOBS}

    def test_exact_layout_uses_native_alternative_and_reverses_to_clean_tree(self):
        self.assertIsNone(layout.layout_patch(self.source, PATCH))
        with patch.dict(layout.NATIVE_BLOBS, self.objects):
            adjusted = layout.layout_patch(self.source, PATCH)
        self.git('apply', '--index', '--recount', str(adjusted))
        def read(name):
            return (self.source / name).read_text(encoding='utf-8')
        self.assertIn('/* native upstream statement */', read(layout.SETUID))
        self.assertIn('#ifndef CONFIG_KSU_SUSFS\n    rcu_read_lock();\n', read(layout.PROFILE))
        self.assertIn('native_iteration(t);\n    }\n    rcu_read_unlock();\n#endif', read(layout.PROFILE))
        self.assertIn('bool ksu_uid_should_umount(uid_t uid)\n{\n#ifndef CONFIG_KSU_SUSFS\n', read(layout.ALLOWLIST))
        for name in layout.UNLINKED:
            self.assertEqual(self.original[name], read(name))
        self.git('apply', '--reverse', '--index', '--recount', str(adjusted))
        self.assertEqual('', self.git('status', '--porcelain'))

    def test_edited_or_missing_native_blob_cannot_use_layout(self):
        for key in self.objects:
            with self.subTest(path=key), patch.dict(layout.NATIVE_BLOBS, {**self.objects, key: '0' * 40}):
                self.assertIsNone(layout.layout_patch(self.source, PATCH))
        self.assertFalse((self.source.parent / 'next-layout.patch').exists())

    def test_only_unlinked_objects_may_remain_native(self):
        path = self.source / 'kernel/Kbuild'
        block = ('ifneq ($(strip $(CONFIG_KSU_SUSFS)),y)\nifeq ($(strip $(CONFIG_KPROBES)),y)\n'
                 'kernelsu-objs += hook/syscall_event_bridge.o\n'
                 'kernelsu-objs += hook/syscall_hook_manager.o\nkernelsu-objs += hook/tp_marker.o\nendif\nendif\n')
        path.write_text(block, encoding='utf-8')
        layout.verify_layout(self.source)
        for invalid in (block.replace('ifneq', 'ifeq'), block + 'kernelsu-objs += hook/tp_marker.o\n'):
            path.write_text(invalid, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'build conditions'):
                layout.verify_layout(self.source)
