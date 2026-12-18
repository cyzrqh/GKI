"""Re-anchor the reviewed Next patch on the upstream task-marker/UID snapshot layout."""
from __future__ import annotations

from pathlib import Path
import re

from snapshot_ksu_source import git


# Match the actual files, so a later manager-only update doesn't invalidate
# the review, and an unrelated kernel conflict still fails the normal merge.
SETUID = 'kernel/hook/setuid_hook.c'
ALLOWLIST = 'kernel/policy/allowlist.c'
PROFILE = 'kernel/policy/app_profile.c'
UNLINKED = ('kernel/hook/syscall_hook_manager.c', 'kernel/hook/tp_marker.c')
NATIVE_BLOBS = {
    SETUID: '7a6605237d7c670de037369e707824c0a170475a',
    ALLOWLIST: '7ffafbb2b0567d6ce15ec0dc465a0e0a5544317f',
    PROFILE: '489475e66e1a43140ebe864a376b68f3500fd479',
    UNLINKED[0]: 'fa0fb363da41adc9227adbeb0733272e0a143eda',
    UNLINKED[1]: '96eb6bc58747974b9c76d8ca633e9eab799794c3',
}


def context(section: str, start: str, end: str, native: str) -> str:
    """Replace obsolete diff context, leaving the existing build guards intact."""
    if section.count(start) != 1 or section.count(end) != 1 or not native:
        raise ValueError('Unrecognized Next patch context')
    left, _, rest = section.partition(start)
    if end not in rest:
        raise ValueError('Unexpected Next patch hunk order')
    return left + start + ''.join(' ' + line + '\n' for line in native.splitlines()) + end + rest.partition(end)[2]


def layout_patch(source: Path, patch: Path) -> Path | None:
    """Prepare only the three active files in the isolated merge checkout."""
    entries = git(source, 'ls-tree', 'HEAD', '--', *NATIVE_BLOBS)
    if set(entries.splitlines()) != {f'100644 blob {oid}\t{name}' for name, oid in NATIVE_BLOBS.items()}:
        return None
    sections = re.split(r'(?m)(?=^diff --git )', patch.read_text(encoding='utf-8'))
    by_path = {part.split()[2][2:]: part for part in sections if part.startswith('diff --git ')}
    if not NATIVE_BLOBS.keys() <= by_path.keys():
        raise ValueError('Incomplete Next task marker patch inventory')
    # The old hunk also edited the non-SUSFS alternative. Keep that entire
    # upstream function, including its native locking and task marker API.
    text = git(source, 'show', 'HEAD:' + SETUID)
    native = text[text.index('int ksu_handle_setresuid('):text.index('\n\nvoid __init ksu_setuid_hook_init(')]
    branch = context(by_path[SETUID], '+#else\n', '+#endif\n \n void __init ksu_setuid_hook_init', native)
    # UID snapshots moved the local declarations into the #else below.
    allowlist = context(by_path[ALLOWLIST], 'bool ksu_uid_should_umount(uid_t uid)\n',
                        '+#ifndef CONFIG_KSU_SUSFS\n', '{\n')
    # The thread iteration and both halves of its new RCU scope belong to
    # one build branch. Do not move either lock across the conditional.
    text = git(source, 'show', 'HEAD:' + PROFILE)
    loop = re.findall(r'(?m)^    rcu_read_lock\(\);\n    for_each_thread [^\n]+\n[^\n]+\n    }\n    rcu_read_unlock\(\);$', text)
    if len(loop) != 1:
        raise ValueError('Review the native Next RCU iteration')
    profile = context(by_path[PROFILE], '+#ifndef CONFIG_KSU_SUSFS\n',
                      '+#endif\n \n     setup_mount_ns(', loop[0])
    output = source.parent / 'next-layout.patch'
    output.write_text(re.sub(r'(?m)^index [0-9a-f.]+ 100644\n', '', branch + allowlist + profile),
                      encoding='utf-8', newline='\n')
    return output


def verify_layout(source: Path) -> None:
    """The unmodified native objects must remain excluded from SUSFS builds."""
    kbuild = (source / 'kernel/Kbuild').read_text(encoding='utf-8')
    block = ('ifneq ($(strip $(CONFIG_KSU_SUSFS)),y)\nifeq ($(strip $(CONFIG_KPROBES)),y)\n'
             'kernelsu-objs += hook/syscall_event_bridge.o\n'
             'kernelsu-objs += hook/syscall_hook_manager.o\nkernelsu-objs += hook/tp_marker.o\n')
    objects = (name.removeprefix('kernel/').removesuffix('.c') + '.o' for name in UNLINKED)
    if kbuild.count(block) != 1 or any(kbuild.count(obj) != 1 for obj in objects):
        raise ValueError('Review the native Next task marker build conditions')
    git(source, 'diff', '--quiet', 'HEAD', '--', *UNLINKED)
