"""Exercise the BakaSU Android module split with the checked-in patch and bases."""
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import bakasu_layout as layout
import restore_bakasu_kpm as port
from configure_bakasu_kpm_ui import SCREEN, WRAPPER, configure
from manager_ui_defaults import apply_defaults


class BakaLayoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name)
        self.write(layout.SETTINGS, layout.SPLIT + '\n')
        self.write('manager/common/build.gradle.kts', '// common')
        self.write('manager/mobile/build.gradle.kts', '// mobile')

    def write(self, name, text):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8', newline='\n')
        return path

    def test_module_choice_rejects_ambiguous_paths(self):
        self.assertEqual('mobile', layout.phone_module(self.source))
        self.write('manager/app/build.gradle.kts', '// stale module')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            layout.phone_module(self.source)
        self.write(layout.SETTINGS, 'include(":app")\n')
        self.assertEqual('app', layout.phone_module(self.source))

    def test_split_changes_only_headers_and_keeps_all_28_locked_paths(self):
        manifest, original = port.load_port_manifest()
        mapped, patch = port.split_manager_port(manifest, original)
        names = {row['path'] for row in mapped['files']}
        self.assertEqual(28, len(names))
        self.assertEqual(8, sum(name.startswith('manager/common/') for name in names))
        self.assertEqual(3, sum(name.startswith('manager/mobile/') for name in names))
        self.assertFalse(any(name.startswith(('manager/app/', 'manager/wear/')) for name in names))
        self.assertIn(layout.split_path(SCREEN), names)
        headers = re.compile(rb'^(?:diff --git |--- |[+]{3} ).*$', re.M)
        self.assertEqual(headers.sub(b'', original), headers.sub(b'', patch))
        self.assertEqual(manifest['patch']['sha256'], port.digest(original))

    def test_new_common_import_and_native_build_object_survive_real_three_way_merge(self):
        manifest, raw = port.split_manager_port(*port.load_port_manifest())
        files = [item for item in manifest['files'] if item['path'] == 'kernel/Kbuild'
                 or item['path'].endswith('/di/AppModules.kt')]
        self.assertEqual(2, len(files))
        selected = {item['path'] for item in files}
        patch = b''.join(chunk for chunk in re.split(rb'(?=^diff --git )', raw, flags=re.M)
                         if chunk and chunk.split()[2][2:].decode() in selected)
        port.git(self.source, 'init', '-q')
        for item in files:
            base = ROOT / 'tools/patches/bakasu-kpm-base' / (item['before_sha256'] + '.source')
            before = base.read_text(encoding='utf-8')
            if item['path'] == 'kernel/Kbuild':
                anchor = 'kernelsu-objs += policy/feature.o\n'
                extra = 'kernelsu-objs += policy/uid_policy.o\n'
            else:
                anchor = 'import org.bakasu.bakasu.domain.usecase.TransliterateTextUseCase\n'
                extra = 'import org.bakasu.bakasu.domain.usecase.UpdateAppPreferencesUseCase\n'
            self.write(item['path'], before.replace(anchor, anchor + extra))
        port.git(self.source, 'add', '.')
        port.git(self.source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '-qm', 'Independent additions to the split layout')
        ref = port.git(self.source, 'rev-parse', 'HEAD').decode().strip()
        merged = port.merge_port(self.source, ref, {'files': files}, patch)
        self.assertEqual(1, merged['kernel/Kbuild'].count(b'policy/uid_policy.o'))
        self.assertEqual(1, merged['kernel/Kbuild'].count(b'kpm/kpm.o'))
        imports = merged[next(name for name in selected if name.endswith('.kt'))]
        self.assertLess(imports.index(b'usecase.UnloadKpmUseCase'), imports.index(b'usecase.UpdateAppPreferencesUseCase'))
        self.assertFalse(port.git(self.source, 'status', '--porcelain'))

    def test_common_preferences_and_mobile_screen_leave_wear_untouched(self):
        from additional_manager_kpm import template_files
        self.write('kernel/Kbuild', 'REPO_NAME := BakaSU\n')
        screen = self.write(layout.split_path(SCREEN), template_files()[SCREEN])
        java = 'manager/common/src/main/java/org/bakasu/bakasu/'
        migration = self.write(java + 'SettingsMigration.kt',
            'checkManagerUpdate = this["check_update"] as? Boolean ?: true,\n'
            'checkBetaUpdate = this["check_beta_update"] as? Boolean ?: true,\n')
        settings = self.write(java + 'AppPreferences.kt', 'val checkManagerUpdate: Boolean = true\n')
        modules = self.write(java + 'ModuleViewModel.kt', 'it.checkModuleUpdate ?: it.checkManagerUpdate\n')
        wearable = self.write('manager/wear/src/main/java/Options.kt', 'val checkManagerUpdate: Boolean = true\n')
        configure(self.source)
        self.assertEqual(WRAPPER, screen.read_text(encoding='utf-8'))
        apply_defaults(self.source, 'BakaSU')
        self.assertFalse(apply_defaults(self.source, 'BakaSU'))
        self.assertEqual(2, migration.read_text().count('?: false'))
        self.assertIn('= false', settings.read_text())
        self.assertIn('?: true', modules.read_text())
        self.assertIn('= true', wearable.read_text())
        self.assertFalse((self.source / 'manager/app').exists())
