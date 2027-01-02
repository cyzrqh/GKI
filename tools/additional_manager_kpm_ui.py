"""Generate an actual native KPM page and its existing navigation entry."""
from pathlib import Path
import re
import subprocess
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def render_kpm_templates(namespace: str, shell_api: str, theme_api: str = 'material3',
                         authorization_expr: str | None = None,
                         command_expr: str | None = None) -> dict[str, str]:
    from additional_manager_kpm import replace_one
    from kpm_authorization import render_kpm_authorization
    from kpm_theme import render_kpm_theme
    template = (ROOT / 'tools/templates/GkiKpmScreen.kt').read_text(encoding='utf-8')
    if shell_api == 'new':
        template = replace_one(template, 'ui.util.getRootShell', 'ui.util.createRootShell')
        anchor = '        val shell = kpmRootOrUnavailable { getRootShell() }\n'
        if template.count(anchor) != 1:
            raise ValueError('Review the bounded KPM command shell lifetime')
        start = template.index(anchor) + len(anchor)
        end = template.index('\n    }\n\n    suspend fun jsonCommand', start)
        template = (template[:start].replace(anchor, '        val shell = kpmRootOrUnavailable { createRootShell() }\n')
                    + '        try {\n' + textwrap.indent(template[start:end], '    ')
                    + '\n        } finally {\n            shell.close()\n        }' + template[end:])
    elif shell_api == 'bakasu':
        template = replace_one(template, 'ui.util.getRootShell', 'data.shell.KsuCliRepository')
        template = replace_one(template, '    val context = LocalContext.current\n',
            '    val context = LocalContext.current\n    val cli = org.koin.compose.koinInject<KsuCliRepository>()\n')
        template = replace_one(template, '        val shell = kpmRootOrUnavailable { getRootShell() }\n',
            '        val shell = kpmRootOrUnavailable { cli.getRootShell() }\n')
    elif shell_api != 'cached':
        raise ValueError('Unknown native manager shell ownership')
    template = render_kpm_authorization(template, namespace, authorization_expr, command_expr)
    documents = {'GkiKpmScreen.kt': template,
                 'GkiKpmTheme.kt': render_kpm_theme(theme_api),
                 'GkiKpmModule.kt': (ROOT / 'tools/templates/GkiKpmModule.kt').read_text(encoding='utf-8')}
    result = {}
    for name, text in documents.items():
        text = text.replace('__NAMESPACE__', namespace)
        # Placeholder expansion changes lexicographic import order.
        imports = re.findall(r'^import .*$', text, re.M)
        if imports:
            start, end = text.index(imports[0]), text.index(imports[-1]) + len(imports[-1])
            text = text[:start] + '\n'.join(sorted(imports)) + text[end:]
        result[name] = text
    return result


def _icon_imports(text: str, *styles: str) -> str:
    """Keep native import order while giving KPM its own chip icon."""
    lines = ['import androidx.compose.material.icons.Icons'] + [
        'import androidx.compose.material.icons.' + style + '.Memory' for style in styles
    ]
    for line in lines:
        imports = list(re.finditer(r'^import .*$', text, re.M))
        if any(match[0] == line for match in imports):
            continue
        if not imports:
            package = re.search(r'^package [^\n]+\n', text, re.M)
            if package is None:
                raise ValueError('Native KPM navigation has no package/import block')
            text = text[:package.end()] + '\n' + line + '\n' + text[package.end():]
            continue
        following = next((match for match in imports if match[0] > line), None)
        position = following.start() if following else imports[-1].end() + 1
        text = text[:position] + line + '\n' + text[position:]
    return text


def _fina_navigation(main: str, preview: str | None) -> tuple[str, str | None]:
    from additional_manager_kpm import replace_one
    # The theme preview provides a synthetic privileged capability state.
    # Since v2.1.0 the two callers share a pager, so require an explicit gate.
    if 'rememberConfiguredMainPagerState(' in main:
        if preview is None:
            raise ValueError('Review the FinaSU shared pager theme preview')
        signature = 'internal fun rememberConfiguredMainPagerState(\n    useNavigationRail: Boolean,\n'
        main = replace_one(main, signature, signature + '    kpmAuthorized: Boolean,\n')
        main = replace_one(main,
            'rememberConfiguredMainPagerState(useNavigationRail, initialPage, onPageChanged)',
            'rememberConfiguredMainPagerState(\n'
            '        useNavigationRail = useNavigationRail,\n'
            '        kpmAuthorized = LocalCapabilityState.current.privileged,\n'
            '        initialPage = initialPage,\n'
            '        onPageChanged = onPageChanged,\n'
            '    )')
        preview = replace_one(preview, 'rememberConfiguredMainPagerState(useNavigationRail)',
            'rememberConfiguredMainPagerState(useNavigationRail, kpmAuthorized = false)')
        gate = ''
        selector = 'destination'
    else:
        gate = '    val kpmAuthorized = LocalCapabilityState.current.privileged\n'
        selector = 'destinations[page]'
        if preview is not None:
            preview = replace_one(preview,
                '    val destinations = remember { BottomBarDestination.entries }',
                '    val destinations = remember {\n'
                '        BottomBarDestination.entries.filterNot { it == BottomBarDestination.Kpm }\n'
                '    }')
    main = replace_one(main,
        '    val destinations = remember(navVisibilityRevision) { NavBarVisibilityConfig.visibleDestinations() }',
        gate + '    val destinations = remember(navVisibilityRevision, kpmAuthorized) {\n'
        '        NavBarVisibilityConfig.visibleDestinations().filter {\n'
        '            it != BottomBarDestination.Kpm || kpmAuthorized\n'
        '        }\n'
        '    }')
    if preview is not None:
        dispatch = '                                when (' + selector + ') {\n'
        preview = replace_one(preview, dispatch, dispatch + '                                    BottomBarDestination.Kpm -> Unit\n')
    return main, preview


def _next_app_navigation(navigation: str, display: str, namespace: str) -> tuple[str, str]:
    """Keep Next's top-level tabs in the same order as the bottom bar."""
    def insert_before(text, marker, entry):
        match = re.search(r'(?m)^([ \t]*)' + re.escape(marker), text)
        if not match or text.count(marker) != 1:
            raise ValueError('Review changed KernelSU-Next navigation entry: ' + marker)
        return text[:match.start()] + textwrap.indent(entry, match[1]) + text[match.start():]

    # d5ec5efb moved Navigation 3's companion list to a file-level property
    # for the Activity navigator. Only accept the anchor inside that list.
    tabs = re.findall(
        r'(?m)^[ \t]*private val (?:topLevelDestinations|TOP_LEVEL_DESTINATIONS) = listOf\(\n'
        r'((?:[ \t]+\w+,\n)+)[ \t]*\)$', navigation)
    if (len(tabs) != 1 or 'SuperUserScreenDestination,\n' not in tabs[0]
            or 'LocalNavigationTabActive provides active' not in display
            or 'GkiKpmScreenDestination' in navigation or 'GkiKpmScreenDestination' in display):
        raise ValueError('Review the KernelSU-Next tab navigator before adding KPM')
    navigation = insert_before(navigation, '@Parcelize data object SuperUserScreenDestination : AppDestination\n',
        '@Parcelize data object GkiKpmScreenDestination : AppDestination\n')
    navigation = insert_before(navigation, 'SuperUserScreenDestination,\n', 'GkiKpmScreenDestination,\n')
    # The pager precomposes inactive tabs. Start the screen's initial refresh
    # only when the user actually selects KPM.
    display = insert_before(display, 'SuperUserScreenDestination -> SuperUserScreen(',
        'GkiKpmScreenDestination -> {\n'
        '    if (LocalNavigationTabActive.current) {\n'
        '        ' + namespace + '.ui.kpm.GkiKpmScreen()\n'
        '    }\n'
        '}\n')
    return navigation, display


def manager_ui_plan(source: Path, reference: str, variant: str) -> dict[str, bytes]:
    from additional_manager_kpm import replace_one
    files = subprocess.check_output(['git', '-C', str(source), 'ls-tree', '-r', '--name-only', reference],
                                    text=True).splitlines()
    planned = {}

    def read(name):
        return subprocess.check_output(['git', '-C', str(source), 'show', reference + ':' + name]).decode()

    def put(name, text):
        planned[name] = text.encode()

    main = next(p for p in files if p.endswith('/ui/MainActivity.kt'))
    namespace = re.search(r'^package (\S+)\.ui$', read(main), re.M)[1]
    java = 'manager/app/src/main/java/' + namespace.replace('.', '/')
    cli = read(java + '/ui/util/KsuCli.kt')
    shell_api = 'cached'
    if not re.search(r'\bfun\s+getRootShell\s*\(', cli):
        if not re.search(r'\bfun\s+createRootShell\s*\(', cli):
            raise ValueError('Review the native manager root-shell API before adding KPM')
        shell_api = 'new'
    from kpm_theme import detect_kpm_theme
    theme_api = detect_kpm_theme(namespace, read(java + '/ui/theme/Theme.kt'),
        read(java + '/ui/UiMode.kt') if java + '/ui/UiMode.kt' in files else '')
    authorization = ({
        'authorization_expr': namespace + '.ui.util.LocalCapabilityState.current.privileged',
        'command_expr': namespace + '.ui.util.CapabilityRepository.currentPrivileged()',
    } if variant == 'FinaSU' else {})
    for name, text in render_kpm_templates(namespace, shell_api, theme_api=theme_api, **authorization).items():
        put(java + '/ui/kpm/' + name, text)
    name = 'manager/app/src/main/res/values/strings.xml'
    put(name, replace_one(read(name), '</resources>', '    <string name="gki_kpm_title">KPM</string>\n</resources>'))

    if variant == 'KernelSU-Next':
        name = java + '/ui/screen/BottomBarDestination.kt'
        text = read(name)
        legacy = 'import com.ramcosta.composedestinations.spec.DirectionDestinationSpec'
        if 'val direction: AppDestination,' in text:
            nav = java + '/ui/navigation/AppNavigation.kt'
            display = java + '/ui/navigation/AppNavDisplay.kt'
            if (nav not in files or display not in files or legacy in text
                    or 'import ' + namespace + '.ui.navigation.*' not in text):
                raise ValueError('Review the KernelSU-Next AppDestination navigation layout')
            navigation, content = _next_app_navigation(read(nav), read(display), namespace)
            put(nav, navigation)
            put(display, content)
        else:
            # Older releases use Compose Destinations to generate the route.
            text = replace_one(text, legacy,
                'import com.ramcosta.composedestinations.generated.destinations.GkiKpmScreenDestination\n' + legacy)
            wrapper = ('package ' + namespace + '.ui.screen\n\n'
                'import androidx.compose.runtime.Composable\n'
                'import com.ramcosta.composedestinations.annotation.Destination\n'
                'import com.ramcosta.composedestinations.annotation.RootGraph\n\n'
                '@Destination<RootGraph>\n@Composable\nfun GkiKpmScreen() {\n'
                '    ' + namespace + '.ui.kpm.GkiKpmScreen()\n}\n')
            put(java + '/ui/screen/GkiKpmScreen.kt', wrapper)
        text = replace_one(text, '    SuperUser(',
            '    Kpm(GkiKpmScreenDestination, R.string.gki_kpm_title, Icons.Filled.Memory, Icons.Outlined.Memory, true),\n'
            '    SuperUser(')
        put(name, _icon_imports(text, 'filled', 'outlined'))
    else:
        candidates = [p for p in files if p.endswith(('/BottomBarMiuix.kt', '/BottomBar.kt'))
                      and 'enum class BottomBarDestination(' in read(p)]
        if len(candidates) != 1:
            raise ValueError('Review the native manager bottom-bar enum')
        name = candidates[0]
        text = read(name)
        if variant == 'FinaSU':
            entry = '    Kpm(R.string.gki_kpm_title, Icons.Filled.Memory, Icons.Outlined.Memory, "KPM"),\n'
        else:
            entry = '    Kpm(R.string.gki_kpm_title, Icons.Rounded.Memory),\n'
        styles = ('filled', 'outlined') if variant == 'FinaSU' else ('rounded',)
        put(name, _icon_imports(replace_one(text, '    SuperUser(', entry + '    SuperUser('), *styles))
        text = read(main)
        if variant == 'FinaSU':
            preview = java + '/ui/themepreview/ThemePreviewActivity.kt'
            text, preview_text = _fina_navigation(text, read(preview) if preview in files else None)
            if preview_text is not None:
                put(preview, preview_text)
        if 'BottomBarDestination.SuperUser ->' in text:
            indents = re.findall(r'^([ \t]+)BottomBarDestination\.SuperUser ->', text, re.M)
            if len(indents) != 1:
                raise ValueError('Review the native SuperUser pager dispatch before adding KPM')
            anchor = indents[0] + 'BottomBarDestination.SuperUser ->'
            text = replace_one(text, anchor,
                indents[0] + 'BottomBarDestination.Kpm -> ' + namespace + '.ui.kpm.GkiKpmScreen()\n' + anchor)
        else:
            # Native official/Kow pages are indexed. Shift all three old page
            # dispatch arms together, not the destinations' persisted IDs.
            pattern = re.compile(r'(?m)^([ \t]*)([123]) -> ((?:if .*?)?(?:SuperUserPager|ModulePager|SettingPager)\(.*)$')
            matches = list(pattern.finditer(text))
            if len(matches) != 3:
                raise ValueError('Review the native indexed pager content before adding KPM')
            text = pattern.sub(lambda m: m[1] + str(int(m[2]) + 1) + ' -> ' + m[3], text)
            match = re.search(r'(?m)^([ \t]*)2 -> (?:if .*?)?SuperUserPager', text)
            text = text[:match.start()] + match[1] + '1 -> ' + namespace + '.ui.kpm.GkiKpmScreen()\n' + text[match.start():]
            config = java + '/ui/viewmodel/MainActivityViewModel.kt'
            put(config, replace_one(read(config), 'const val PAGE_COUNT = 4', 'const val PAGE_COUNT = 5'))
            # Material bars/rails keep their own ordered icon triples, whereas
            # Miuix derives them from the enum. Keep both styles on the same
            # five destinations so SuperUser/Modules/Settings cannot point at
            # the wrong page after inserting KPM.
            anchor = '        Triple(R.string.superuser, Icons.Filled.Shield, Icons.Outlined.Shield),'
            for name in files:
                if not (name.startswith(java + '/ui/component/bottombar/') and name.endswith('.kt')):
                    continue
                native = read(name)
                if anchor in native:
                    put(name, _icon_imports(replace_one(native, anchor,
                        '        Triple(R.string.gki_kpm_title, Icons.Filled.Memory, Icons.Outlined.Memory),\n' + anchor),
                        'filled', 'outlined'))
        put(main, text)
    return planned
