import unittest
from pathlib import Path
from unittest.mock import patch

from additional_manager_kpm import FEATURE_ID, template_files
from generate_workflow import create_workflow
from oplus_workflow import create_workflow as create_oplus
from manager_variants import ADDITIONAL_MANAGERS
from additional_manager_kpm_ui import manager_ui_plan

ROOT = Path(__file__).resolve().parents[1]


class AdditionalKpmTests(unittest.TestCase):
    def test_additive_interface_keeps_original_operation_and_permission_contract(self):
        source = template_files()
        self.assertGreater(FEATURE_ID, 10)  # FinaSU already owns IDs 5..10.
        self.assertIn('SUKISU_KPM_ABI_VERSION 2', source['kernel/kpm/bridge.h'])
        self.assertIn('result_code', source['uapi/kpm.h'])
        self.assertIn('copy_from_user', source['kernel/kpm/kpm.c'])
        self.assertNotIn('always_allow', source['kernel/kpm/kpm.c'])

    def test_both_matrices_build_modified_apks_and_do_not_silently_skip_kpm(self):
        single = create_workflow(ROOT)
        for workflow in (single, create_oplus(ROOT, single)):
            jobs = workflow['jobs']
            manager = jobs['build-sukisu-manager']
            names = [step.get('name', '') for step in manager['steps']]
            self.assertNotIn('获取并验证官方同版本管理器 APK', names)
            self.assertIn('编译管理器与同版本 ksud', names)
            build = next(step for step in manager['steps'] if step.get('id') == 'manager-build')
            self.assertIn('tools/build_additional_manager.sh', build['run'])
            self.assertIn('needs.build-sukisu-lkm.result', manager['if'])
            for variant in ADDITIONAL_MANAGERS:
                self.assertIn(variant, jobs['build-sukisu-lkm']['if'])
        kernel = single['jobs']['build-kernel']
        step = next(step for step in kernel['steps'] if step.get('name') == '应用 KPM 补丁 (全部管理器)')
        self.assertEqual('inputs.use_kpm', step['if'])

    def test_all_source_builders_apply_manager_only_update_defaults(self):
        for script in ('build_sukisu_manager.sh', 'build_bakasu_manager.sh', 'build_additional_manager.sh'):
            self.assertIn('manager_ui_defaults.py', (ROOT / 'tools' / script).read_text(encoding='utf-8'))

    def next_plan(self, navigation):
        ui = 'manager/app/src/main/java/example/manager/ui/'
        files = {
            ui + 'MainActivity.kt': 'package example.manager.ui\n',
            ui + 'theme/Theme.kt': 'MaterialTheme(content = content)\n',
            ui + 'util/KsuCli.kt': 'fun createRootShell() = nativeShell()\n',
            'manager/app/src/main/res/values/strings.xml': '<resources></resources>',
            **{ui + path: content for path, content in navigation.items()},
        }

        def git_output(args, **kwargs):
            if 'ls-tree' in args:
                return '\n'.join(files)
            return files[args[-1].split(':', 1)[1]].encode()

        with patch('additional_manager_kpm_ui.subprocess.check_output', side_effect=git_output):
            plan = manager_ui_plan(Path('official-next'), 'a' * 40, 'KernelSU-Next')
        return {name.removeprefix(ui): content.decode() for name, content in plan.items()}

    def test_next_uses_collected_output_and_closes_its_native_shell_on_errors(self):
        plan = self.next_plan({
            'screen/BottomBarDestination.kt':
                'import com.ramcosta.composedestinations.spec.DirectionDestinationSpec\n'
                'enum class BottomBarDestination {\n    SuperUser(original),\n}\n',
        })
        screen = plan['kpm/GkiKpmScreen.kt']
        self.assertIn('.to(ArrayList<String>(), ArrayList<String>()).exec()', screen)
        self.assertIn('val shell = kpmRootOrUnavailable { createRootShell() }\n        try {', screen)
        self.assertIn('} finally {\n            shell.close()', screen)
        self.assertIn('if (!shell.isRoot) throw KpmRootUnavailable()', screen)
        self.assertIn('check(result.isSuccess)', screen)
        self.assertIn('check(text.isNotEmpty())', screen)
        self.assertNotIn('JSONObject(command(', screen)
        self.assertIn('JSONObject(jsonCommand(', screen)
        self.assertIn('FloatingActionButton', screen)
        self.assertIn('ActivityResultContracts.GetContent()', screen)
        self.assertIn('if (embed) "install" else "load"', screen)
        self.assertIn('selectedKpmModuleName(target.readBytes())', screen)
        self.assertIn('text = { Text("KPM 安装") }', screen)
        self.assertIn('"installed", "--json"', screen)
        self.assertIn('"remove", name', screen)
        self.assertIn('module.file.delete()', screen)
        nav = plan['screen/BottomBarDestination.kt']
        self.assertIn('generated.destinations.GkiKpmScreenDestination', nav)
        self.assertIn('@Destination<RootGraph>', plan['screen/GkiKpmScreen.kt'])
        self.assertIn('Icons.Outlined.Memory, true)', nav)
        self.assertIn('import androidx.compose.material.icons.filled.Memory', nav)
        self.assertIn('import androidx.compose.material.icons.outlined.Memory', nav)

    next_navigation = {
        'screen/BottomBarDestination.kt':
            'import example.manager.ui.navigation.*\n'
            'enum class BottomBarDestination(\n    val direction: AppDestination,\n) {\n'
            '    Home(HomeScreenDestination, false),\n'
            '    SuperUser(SuperUserScreenDestination, true),\n}\n',
        'navigation/AppNavigation.kt':
            'sealed interface AppDestination : Parcelable\n'
            '@Parcelize data object SuperUserScreenDestination : AppDestination\n'
            '        private val topLevelDestinations = listOf(\n'
            '            HomeScreenDestination,\n'
            '            SuperUserScreenDestination,\n'
            '        )\n',
        'navigation/AppNavDisplay.kt':
            '                    when (val destination = entry.destination) {\n'
            '                        SuperUserScreenDestination -> SuperUserScreen(scopedNavigator)\n'
            '                    }\n'
            '                    LocalNavigationTabActive provides active,\n',
    }

    def test_next_navigation3_registers_one_root_only_tab_and_renders_only_when_active(self):
        plan = self.next_plan(self.next_navigation)
        self.assertNotIn('screen/GkiKpmScreen.kt', plan)
        self.assertNotIn('com.ramcosta.composedestinations', ''.join(plan.values()))
        bar = plan['screen/BottomBarDestination.kt']
        self.assertIn('Kpm(GkiKpmScreenDestination, R.string.gki_kpm_title, Icons.Filled.Memory, '
                      'Icons.Outlined.Memory, true),\n    SuperUser(', bar)
        nav = plan['navigation/AppNavigation.kt']
        self.assertIn('@Parcelize data object GkiKpmScreenDestination : AppDestination\n', nav)
        self.assertIn('HomeScreenDestination,\n            GkiKpmScreenDestination,\n'
                      '            SuperUserScreenDestination,', nav)
        display = plan['navigation/AppNavDisplay.kt']
        self.assertEqual(1, display.count('GkiKpmScreenDestination ->'))
        self.assertIn('if (LocalNavigationTabActive.current) {\n'
                      '                                example.manager.ui.kpm.GkiKpmScreen()', display)
        self.assertIn('SuperUserScreenDestination -> SuperUserScreen(scopedNavigator)', display)
        self.assertIn('example.manager.Natives.isManager && example.manager.Natives.isFullFeatured()',
                      plan['kpm/GkiKpmScreen.kt'])

    def test_next_navigation3_keeps_native_dispatch_indentation(self):
        name = 'navigation/AppNavDisplay.kt'
        display = self.next_navigation[name].replace(' ' * 24, ' ' * 12)
        plan = self.next_plan({**self.next_navigation, name: display})
        self.assertIn('\n            GkiKpmScreenDestination -> {\n'
                      '                if (LocalNavigationTabActive.current) {', plan[name])

    def test_next_activity_navigation_keeps_root_tab_order_and_active_page_guard(self):
        nav = 'navigation/AppNavigation.kt'
        display = 'navigation/AppNavDisplay.kt'
        plan = self.next_plan({
            **self.next_navigation,
            nav: 'sealed interface AppDestination : Parcelable\n'
                 '@Parcelize data object SuperUserScreenDestination : AppDestination\n'
                 'private val TOP_LEVEL_DESTINATIONS = listOf(\n'
                 '    HomeScreenDestination,\n'
                 '    SuperUserScreenDestination,\n'
                 '    ModuleScreenDestination,\n'
                 '    SettingScreenDestination,\n'
                 ')\n',
            display: '    when (val destination = entry.destination) {\n'
                     '        SuperUserScreenDestination -> SuperUserScreen(navigator, superUserViewModel)\n'
                     '    }\n'
                     '            LocalNavigationTabActive provides true,\n'
                     '                LocalNavigationTabActive provides active,\n',
        })
        self.assertIn('private val TOP_LEVEL_DESTINATIONS = listOf(\n'
                      '    HomeScreenDestination,\n    GkiKpmScreenDestination,\n'
                      '    SuperUserScreenDestination,\n', plan[nav])
        self.assertIn('Icons.Outlined.Memory, true),\n    SuperUser(', plan['screen/BottomBarDestination.kt'])
        self.assertIn('        GkiKpmScreenDestination -> {\n'
                      '            if (LocalNavigationTabActive.current) {\n'
                      '                example.manager.ui.kpm.GkiKpmScreen()\n'
                      '            }\n        }\n'
                      '        SuperUserScreenDestination -> SuperUserScreen(navigator, superUserViewModel)',
                      plan[display])

    def test_next_rejects_ambiguous_tab_lists_and_unrelated_superuser_entry(self):
        name = 'navigation/AppNavigation.kt'
        original = self.next_navigation[name]
        moved = original.replace('            SuperUserScreenDestination,\n', '')
        for nav in (
            original + 'private val TOP_LEVEL_DESTINATIONS = listOf(\n    HomeScreenDestination,\n)\n',
            moved + 'private val other = listOf(\n    SuperUserScreenDestination,\n)\n',
        ):
            with self.subTest(navigation=nav), self.assertRaisesRegex(ValueError, 'Review'):
                self.next_plan({**self.next_navigation, name: nav})

    def test_next_navigation3_rejects_incomplete_or_ambiguous_routes(self):
        for name, anchor in (
            ('navigation/AppNavigation.kt', '@Parcelize data object SuperUserScreenDestination : AppDestination\n'),
            ('navigation/AppNavigation.kt', '            SuperUserScreenDestination,\n'),
            ('navigation/AppNavDisplay.kt', '                        SuperUserScreenDestination -> SuperUserScreen(scopedNavigator)\n'),
        ):
            for count in (0, 2):
                with self.subTest(anchor=anchor, count=count), self.assertRaisesRegex(ValueError, 'Review'):
                    self.next_plan({**self.next_navigation,
                                    name: self.next_navigation[name].replace(anchor, anchor * count)})
        with self.assertRaisesRegex(ValueError, 'Review'):
            self.next_plan({k: v for k, v in self.next_navigation.items() if not k.endswith('AppNavDisplay.kt')})
        name = 'navigation/AppNavDisplay.kt'
        with self.assertRaisesRegex(ValueError, 'Review'):
            self.next_plan({**self.next_navigation, name: self.next_navigation[name].replace(
                'LocalNavigationTabActive provides active', 'LocalNavigationTabActive provides true')})

    def test_official_kow_and_fina_keep_other_destinations_beside_the_chip_icon(self):
        java = 'manager/app/src/main/java/example/manager'
        for variant in ('KernelSU', 'KowSU', 'FinaSU'):
            with self.subTest(variant=variant):
                indexed = variant != 'FinaSU'
                main = ('package example.manager.ui\n' +
                    ('    1 -> SuperUserPager()\n    2 -> ModulePager()\n    3 -> SettingPager()\n'
                     if indexed else
                     '    val destinations = remember(navVisibilityRevision) { NavBarVisibilityConfig.visibleDestinations() }\n'
                     '                        BottomBarDestination.SuperUser -> SuperUserPager()\n'))
                navigation = ('package example.manager.ui.component.bottombar\n'
                    'import androidx.compose.material.icons.Icons\n'
                    'enum class BottomBarDestination(\n) {\n'
                    '    Home(original),\n    SuperUser(original),\n    Module(original),\n    Setting(original),\n}\n')
                files = {java + '/ui/MainActivity.kt': main,
                    java + '/ui/theme/Theme.kt': 'MaterialTheme(content = content)\n',
                    java + '/ui/util/KsuCli.kt': 'fun getRootShell() = nativeShell()\n',
                    java + '/ui/component/bottombar/BottomBarMiuix.kt': navigation,
                    'manager/app/src/main/res/values/strings.xml': '<resources></resources>'}
                preview = java + '/ui/themepreview/ThemePreviewActivity.kt'
                if indexed:
                    files[java + '/ui/viewmodel/MainActivityViewModel.kt'] = 'const val PAGE_COUNT = 4\n'
                    for name in ('BottomBarMaterial.kt', 'NavigationRailMaterial.kt'):
                        files[java + '/ui/component/bottombar/' + name] = (
                            'package example.manager.ui.component.bottombar\n'
                            'import androidx.compose.material.icons.Icons\n'
                            '    val items = listOf(\n'
                            '        Triple(R.string.superuser, Icons.Filled.Shield, Icons.Outlined.Shield),\n'
                            '    )\n')
                else:
                    files[preview] = (
                        '    val destinations = remember { BottomBarDestination.entries }\n'
                        '                                when (destinations[page]) {\n'
                        '                                    BottomBarDestination.Home -> HomePager()\n'
                        '                                    BottomBarDestination.SuperUser -> SuperUserPager()\n'
                        '                                }\n')

                def git_output(args, **kwargs):
                    return '\n'.join(files) if 'ls-tree' in args else files[args[-1].split(':', 1)[1]].encode()

                with patch('additional_manager_kpm_ui.subprocess.check_output', side_effect=git_output):
                    plan = manager_ui_plan(Path('native-manager'), 'a' * 40, variant)
                nav = plan[java + '/ui/component/bottombar/BottomBarMiuix.kt'].decode()
                self.assertIn('Kpm(R.string.gki_kpm_title, Icons.' + ('Rounded.Memory' if indexed else 'Filled.Memory'), nav)
                self.assertIn('    SuperUser(original),', nav)
                self.assertNotIn('Kpm(R.string.gki_kpm_title, Icons.Rounded.Security', nav)
                if indexed:
                    for name in ('BottomBarMaterial.kt', 'NavigationRailMaterial.kt'):
                        text = plan[java + '/ui/component/bottombar/' + name].decode()
                        self.assertIn('Triple(R.string.gki_kpm_title, Icons.Filled.Memory, Icons.Outlined.Memory)', text)
                        self.assertIn('Triple(R.string.superuser, Icons.Filled.Shield, Icons.Outlined.Shield)', text)
                    activity = plan[java + '/ui/MainActivity.kt'].decode()
                    for index, page in ((2, 'SuperUserPager'), (3, 'ModulePager'), (4, 'SettingPager')):
                        self.assertIn(str(index) + ' -> ' + page + '()', activity)
                else:
                    preview_text = plan[preview].decode()
                    self.assertIn('BottomBarDestination.entries.filterNot { it == BottomBarDestination.Kpm }', preview_text)
                    self.assertIn('BottomBarDestination.Kpm -> Unit', preview_text)
                    self.assertIn('BottomBarDestination.Home -> HomePager()', preview_text)
                    self.assertIn('BottomBarDestination.SuperUser -> SuperUserPager()', preview_text)
                    self.assertNotIn('GkiKpmScreen()', preview_text)

    def test_miuix_symbol_bottom_bar_adds_missing_material_icons_import_in_order(self):
        java = 'manager/app/src/main/java/me/weishu/kernelsu'
        navigation = (
            'package me.weishu.kernelsu.ui.component.bottombar\n\n'
            'import androidx.compose.foundation.layout.widthIn\n'
            'import androidx.compose.runtime.Composable\n'
            'import top.yukonga.miuix.kmp.icon.MiuixIcons\n\n'
            'enum class BottomBarDestination(\n) {\n'
            '    Home(R.string.home, MiuixIcons.Symbol.HomeScreen.toImageVector()),\n'
            '    SuperUser(R.string.superuser, MiuixIcons.Symbol.PrivacySecurity.toImageVector()),\n'
            '    Module(R.string.module, MiuixIcons.Symbol.OuterScreenApps.toImageVector()),\n'
            '    Setting(R.string.settings, MiuixIcons.Symbol.AppSettings.toImageVector())\n'
            '}\n'
        )
        files = {
            java + '/ui/MainActivity.kt': (
                'package me.weishu.kernelsu.ui\n'
                '    1 -> SuperUserPager()\n'
                '    2 -> ModulePager()\n'
                '    3 -> SettingPager()\n'
            ),
            java + '/ui/theme/Theme.kt': 'MaterialTheme(content = content)\n',
            java + '/ui/util/KsuCli.kt': 'fun getRootShell() = nativeShell()\n',
            java + '/ui/component/bottombar/BottomBarMiuix.kt': navigation,
            java + '/ui/viewmodel/MainActivityViewModel.kt': 'const val PAGE_COUNT = 4\n',
            'manager/app/src/main/res/values/strings.xml': '<resources></resources>',
        }

        def git_output(args, **kwargs):
            return '\n'.join(files) if 'ls-tree' in args else files[args[-1].split(':', 1)[1]].encode()

        for variant in ('KernelSU', 'KowSU'):
            with self.subTest(variant=variant):
                with patch('additional_manager_kpm_ui.subprocess.check_output', side_effect=git_output):
                    plan = manager_ui_plan(Path('native-manager'), 'a' * 40, variant)
                nav = plan[java + '/ui/component/bottombar/BottomBarMiuix.kt'].decode()
                self.assertEqual(1, nav.count('import androidx.compose.material.icons.Icons\n'))
                self.assertEqual(1, nav.count('import androidx.compose.material.icons.rounded.Memory\n'))
                self.assertIn(
                    'import androidx.compose.foundation.layout.widthIn\n'
                    'import androidx.compose.material.icons.Icons\n'
                    'import androidx.compose.material.icons.rounded.Memory\n'
                    'import androidx.compose.runtime.Composable\n',
                    nav,
                )
                self.assertIn('    Kpm(R.string.gki_kpm_title, Icons.Rounded.Memory),\n', nav)


if __name__ == '__main__':
    unittest.main()
