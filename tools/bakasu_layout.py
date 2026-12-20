"""Map BakaSU's original Android sources to the phone and shared modules."""
from pathlib import Path


SETTINGS = 'manager/settings.gradle.kts'
SPLIT = 'include(":common", ":mobile", ":wear")'
APP = 'manager/app/src/main/'
JAVA = 'java/org/bakasu/bakasu/'


def split_settings(settings: bytes | None) -> bool:
    return settings is not None and SPLIT in settings.decode('utf-8').splitlines()


def phone_module(source: Path) -> str:
    settings = source / SETTINGS
    if not settings.exists():
        return 'app'
    if settings.is_symlink() or not settings.is_file() or settings.stat().st_size > 256 * 1024:
        raise ValueError('Unsafe manager Gradle settings')
    if not split_settings(settings.read_bytes()):
        return 'app'
    for module in ('common', 'mobile'):
        directory = source / 'manager' / module
        build = directory / 'build.gradle.kts'
        if directory.is_symlink() or build.is_symlink() or not build.is_file():
            raise ValueError('Incomplete BakaSU phone manager layout')
    if (source / 'manager/app/build.gradle.kts').exists():
        raise ValueError('Ambiguous BakaSU application modules')
    return 'mobile'


def split_path(name: str) -> str:
    if not name.startswith(APP):
        return name
    relative = name.removeprefix(APP)
    # Shared view models must stay with the DI module. Only the Compose
    # screens and navigation components depend on the mobile application.
    mobile = relative.startswith((JAVA + 'ui/screen/', JAVA + 'ui/component/', JAVA + 'ui/kpm/'))
    module = 'mobile' if mobile else 'common'
    return f'manager/{module}/src/main/' + relative


if __name__ == '__main__':
    import sys
    print(phone_module(Path(sys.argv[1])))
