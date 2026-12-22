#!/usr/bin/env python3
"""Apply the complete SUSFS 2.3 port to SukiSU's reviewed kernel and UAPI trees.

The patch is a three-way port of simonpunk/susfs4ksu's official
10_enable_susfs_for_ksu.patch at b57ed1998b82c4e3a2a81cdbf11172a560979c40
to SukiSU-Ultra 17ff94d9da24d589a9705227fdda39a1c9045698. New official
revisions can use this port when their complete kernel/UAPI pair is reviewed,
or checked-patch policy proves the complete port and native interfaces again.
It contains the
real preinit runner and SELinux implementations and preserves SukiSU's KPM,
extensions and manager support. See the patch header for upstream attribution.
Run after kernel/setup.sh, before other tools modify the KernelSU source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from validate_susfs_hooks import HOOKS, inspect_c_source, strip_comments_and_literals
from pin_build_dependencies import CompatibilityError, load_profile, reviewed_tree_pairs, source_policy
from manager_variants import SUKISU_NOVA_PACKAGE, manager_source_package


PROFILE_ROOT = Path(__file__).resolve().parents[1]
SUSFS_VERSION = "v2.3.0"
PATCH_PATH = Path(__file__).resolve().parent / "patches" / "sukisu-susfs23.patch"
PATCH_MEMORY_ARCHES = ("arm64", "x86_64", "riscv64")


def git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), "-c", "core.longpaths=true", *arguments],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def find_repository(kernel_root: Path) -> Path:
    root = kernel_root.resolve(strict=True)
    for candidate in (root / "KernelSU", root, root / "common/drivers/kernelsu", root / "drivers/kernelsu"):
        candidate = candidate.resolve()
        if not ((candidate / "kernel/Kbuild").is_file() or (candidate / "Kbuild").is_file()):
            continue
        result = git(candidate, "rev-parse", "--show-toplevel")
        if result.returncode == 0:
            repository = Path(result.stdout.strip()).resolve()
            if (repository / "kernel/Kbuild").is_file():
                return repository
    raise ValueError(f"SukiSU Git checkout not found below {root}; run kernel/setup.sh first")


def check_versions(repository: Path, susfs_dir: Path) -> None:
    try:
        profile = load_profile(PROFILE_ROOT)
        reviewed = reviewed_tree_pairs(profile)
        policy = source_policy(profile)
    except CompatibilityError as error:
        raise ValueError(str(error)) from error
    result = git(repository, "rev-parse", "HEAD")
    actual = result.stdout.strip().lower()
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", actual):
        raise ValueError("Cannot verify the SukiSU checkout commit")
    if reviewed or policy == "checked-patch":
        # Comparing complete Git trees covers additions, deletions, modes and
        # symlinks as well as file contents. The root UAPI tree is included via
        # kernel/include/uapi -> ../../uapi, and is part of the same ABI review.
        found = []
        for path in ("kernel", "uapi"):
            tree = git(repository, "rev-parse", "--verify", f"HEAD:{path}")
            value = tree.stdout.strip().lower()
            if tree.returncode or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise ValueError(f"Cannot verify the SukiSU {path} tree at {actual}")
            found.append(value)
        if tuple(found) not in reviewed and policy != "checked-patch":
            path = "kernel" if all(pair[0] != found[0] for pair in reviewed) else "uapi"
            raise ValueError(
                f"SUSFS 2.3 port requires the reviewed SukiSU {path} tree in its complete kernel/UAPI pair; "
                f"commit {actual} has kernel {found[0]} and UAPI {found[1]}. "
                "Review and adapt the port before building this upstream revision."
            )
        unchanged = git(repository, "diff", "--quiet", "HEAD", "--", "uapi")
        if unchanged.returncode:
            raise ValueError("SukiSU UAPI files differ from the reviewed source")
    elif actual not in {commit.lower() for commit in profile["ksu_commits"]}:
        raise ValueError("SUSFS 2.3 port requires SukiSU reviewed by build-compatibility.json; "
                         f"found {actual}")
    directory = susfs_dir.resolve(strict=True)
    header = next((path for path in (
        directory / "kernel_patches/include/linux/susfs.h",
        directory / "include/linux/susfs.h",
        directory / "susfs.h",
    ) if path.is_file()), None)
    if header is None:
        raise ValueError(f"SUSFS source header not found below {directory}")
    versions = re.findall(r'^\s*#define\s+SUSFS_VERSION\s+"([^"\r\n]+)"\s*$',
                          header.read_text(encoding="utf-8"), re.M)
    if versions != [SUSFS_VERSION]:
        raise ValueError(f"SUSFS 2.3 port requires {SUSFS_VERSION}; header reports {versions!r}")


def patch_files(patch: Path) -> tuple[str, ...]:
    content = patch.read_text(encoding="utf-8")
    paths = tuple(re.findall(r'^diff --git a/(kernel/\S+) b/\1$', content, re.M))
    if (not paths or len(paths) != len(re.findall(r'^diff --git ', content, re.M))
            or any(".." in Path(path).parts for path in paths)):
        raise ValueError("Reviewed SUSFS integration patch has an invalid file list")
    return paths


def verify_patch_memory_sources(repository: Path) -> None:
    """Keep mount_hide's real text patcher from the pinned source, never a shim."""
    paths = tuple(f"kernel/hook/{arch}/patch_memory.c" for arch in PATCH_MEMORY_ARCHES)
    unchanged = git(repository, "diff", "--quiet", "HEAD", "--", *paths)
    if unchanged.returncode:
        raise ValueError("SukiSU text patch providers differ from the pinned source")
    for relative in paths:
        code = strip_comments_and_literals((repository / relative).read_text(encoding="utf-8"))
        if not re.search(r"(?m)^int\s+ksu_patch_text\s*\([^;{}]+\)\s*\{", code):
            raise ValueError(f"Missing real global ksu_patch_text definition in {relative}")
        if not re.search(r"\bstop_machine(?:_cpuslocked)?\s*\(", code):
            raise ValueError(f"Incomplete SukiSU text patch implementation in {relative}")


def verify_patch_memory_build(kbuild: str, *, nova_selinux: bool = False) -> None:
    """The direct hook port still needs SukiSU mount hiding's arch provider."""
    rules = (
        "ifeq ($(CONFIG_ARM64),y)\nkernelsu-objs += hook/arm64/patch_memory.o",
        "else ifeq ($(CONFIG_X86_64),y)\nkernelsu-objs += hook/x86_64/patch_memory.o",
        "else ifeq ($(CONFIG_RISCV),y)\nkernelsu-objs += hook/riscv64/patch_memory.o\nendif",
    )
    if any(rule not in kbuild for rule in rules):
        raise ValueError("SukiSU mount_hide requires the architecture's real patch_memory object in Kbuild")
    lsm = re.findall(r'(?m)^kernelsu-objs\s*\+=\s*hook/lsm_hook\.o\s*$', kbuild)
    if len(lsm) != int(nova_selinux) or any(f"kernelsu-objs += {object_name}" in kbuild for object_name in (
        "hook/syscall_hook_manager.o", "hook/syscall_event_bridge.o",
        "hook/arm64/syscall_hook.o", "hook/x86_64/syscall_hook.o", "hook/riscv64/syscall_hook.o",
    )):
        raise ValueError("Legacy syscall hook registration must not replace SUSFS 2.3 direct hooks")


def verify_native_nova_selinux(repository: Path, core: str) -> bool:
    """Keep Nova's native inode label operation alongside the SUSFS direct hooks."""
    kbuild = git(repository, 'show', 'HEAD:kernel/Kbuild')
    names = re.findall(r'(?m)^REPO_NAME[ \t]*:=[ \t]*([A-Za-z0-9-]+)[ \t]*$', kbuild.stdout)
    if kbuild.returncode or names not in (['SukiSU-Nova'], ['SukiSU']):
        return False
    if manager_source_package('SukiSU', repository) != SUKISU_NOVA_PACKAGE:
        raise ValueError('Nova SELinux hooks require the native Nova application ID')
    relative = 'kernel/feature/selinux_hide.c'
    original = git(repository, 'show', 'HEAD:' + relative)
    if original.returncode or git(repository, 'diff', '--quiet', 'HEAD', '--',
                                  'kernel/hook/lsm_hook.c', 'kernel/hook/lsm_hook.h').returncode:
        raise ValueError('Nova must retain its native SELinux hook provider')
    current = (repository / relative).read_text(encoding='utf-8')
    includes = set(re.findall(r'(?m)^\s*#\s*include\s+"([^"\n]+)"', current))
    if not {'hook/lsm_hook.h', 'infra/symbol_resolver.h'} <= includes:
        raise ValueError('Nova SELinux inode label hooks need their native declarations')
    native_label_hook = re.compile(r'(?ms)^static int \(\*inode_doinit_with_dentry_fn\).*?'
                                   r'(?=^(?:static )?DEFINE_STATIC_KEY_FALSE\(fake_status_initialize_key\);)')
    before, after = native_label_hook.findall(original.stdout), native_label_hook.findall(current)
    if len(before) != 1 or after != before:
        raise ValueError('Nova must retain its native SELinux inode label authorization and audit path')
    for symbol in ('cap_capable', 'audit_log_n_untrustedstring', 'security_validate_transition'):
        lookup = f'{symbol}_fn = find_kernel_symbol_exact("{symbol}");'
        if lookup in original.stdout and current.count(lookup) != 1:
            raise ValueError('Nova SELinux inode label hooks lost native kallsyms resolution for ' + symbol)
    calls = re.findall(r'\bksu_lsm_(?:un)?hook\(\s*&([a-z_]+)\s*\)', strip_comments_and_literals(current))
    lifecycle = re.findall(r'\bksu_lsm_hook_(init|exit)\s*\(\s*\)', strip_comments_and_literals(core))
    if calls != ['selinux_inode_setxattr_hook'] * 3 or lifecycle != ['init', 'exit']:
        raise ValueError('Nova SELinux inode label hooks must keep their native lifecycle')
    return True


def verify_blacklist_lifecycle(core: str, runtime: str) -> None:
    """SukiSU configures static params, then merges the list in second-stage init."""
    core_code = strip_comments_and_literals(core)
    runtime_code = strip_comments_and_literals(runtime)
    if re.search(r"\bksu_module_blacklist_(?:init|apply)\s*\(", core_code):
        raise ValueError("SukiSU module blacklist must not use a foreign init hook or apply before second-stage init")
    if len(re.findall(r"\bksu_module_blacklist_exit\s*\(", core_code)) != 1:
        raise ValueError("SukiSU module blacklist teardown hook is missing")
    guard = re.search(r'if\s*\(check_argv\(\*argv,\s*1,\s*"second_stage",[^{};]+\)\)\s*\{', runtime)
    if guard is None:
        raise ValueError("SukiSU module blacklist second-stage init guard is missing")
    end = runtime.find("static_branch_disable(&is_init_second_stage_not_executed)", guard.end())
    body = strip_comments_and_literals(runtime[guard.end():end]) if end >= 0 else ""
    apply = body.find("ksu_module_blacklist_apply();")
    ready = body.find("ksu_feature_apply_forced();")
    if (len(re.findall(r"\bksu_module_blacklist_apply\s*\(", runtime_code)) != 1
            or ready < 0 or apply <= ready):
        raise ValueError("SukiSU module blacklist must apply exactly once after second-stage setup")


def verify_preinit_fd_cleanup(preinit: str, util: str) -> None:
    """Use SukiSU's real close syscall wrapper on every supported GKI series."""
    code = strip_comments_and_literals(preinit)
    if re.search(r"\bclose_fd\s*\(", code):
        raise ValueError("SukiSU preinit must use ksu_close_fd; close_fd is unavailable on GKI 5.10")
    for argument in (r"fd", r"\*\s*preinit_fd"):
        if not re.search(r"\bksu_close_fd\s*\(\s*" + argument + r"\s*\)\s*;", code):
            raise ValueError("SukiSU preinit must retain both real descriptor cleanup paths")
    if not re.search(r'(?m)^\s*#\s*include\s+"util\.h"', preinit):
        raise ValueError("SukiSU preinit must include its native descriptor cleanup helper")
    # util.h is also checked against HEAD below. Confirm that this helper invokes
    # the real close syscall rather than accepting a stub with the same name.
    util_code = re.sub(r"/\*.*?\*/|//[^\n]*", "", util, flags=re.S)
    if not re.search(r"(?m)^\s*#\s*define\s+ksu_close_fd\s*\(fd\)\s*"
                     r"\(\{\s*ksyscall\s*\(close,\s*fd\)\s*;\s*\}\)\s*$", util_code):
        raise ValueError("SukiSU ksu_close_fd must retain its native close syscall implementation")


def verify_avc_lifecycle(core: str, boot_event: str) -> None:
    """Keep the selected upstream's AVC feature connected to its native lifecycle."""
    for name, content in (("core init", core), ("boot event", boot_event)):
        includes = re.sub(r"/\*.*?\*/|//[^\n]*", "", content, flags=re.S)
        if not re.search(r'(?m)^\s*#\s*include\s+"feature/avc_spoof\.h"', includes):
            raise ValueError(f"SukiSU AVC {name} must include its native feature header")
    for symbol, content in (("ksu_avc_spoof_init", core), ("ksu_avc_spoof_exit", core),
                            ("ksu_avc_spoof_late_init", boot_event)):
        calls = re.findall(r"\b" + symbol + r"\s*\(\s*\)\s*;", strip_comments_and_literals(content))
        if len(calls) != 1:
            raise ValueError(f"SukiSU AVC lifecycle requires exactly one {symbol} call")


def verify_native_avc(repository: Path) -> None:
    if git(repository, "cat-file", "-e", "HEAD:kernel/feature/avc_spoof.c").returncode:
        return
    source = repository / "kernel"
    paths = ("kernel/feature/avc_spoof.c", "kernel/feature/avc_spoof.h")
    if (any(not (repository / path).is_file() for path in paths)
            or git(repository, "diff", "--quiet", "HEAD", "--", *paths).returncode):
        raise ValueError("SukiSU AVC provider must retain its selected, real implementation")
    kbuild = re.sub(r"#[^\n]*", "", (source / "Kbuild").read_text(encoding="utf-8"))
    if not re.search(r"(?m)^\s*kernelsu-objs\s*\+=\s*feature/avc_spoof\.o\s*$", kbuild):
        raise ValueError("SukiSU AVC provider must remain linked in Kbuild")
    verify_avc_lifecycle((source / "core/init.c").read_text(encoding="utf-8"),
                         (source / "runtime/boot_event.c").read_text(encoding="utf-8"))


def allowlist_umount_body(content: str) -> str:
    code = strip_comments_and_literals(content)
    signature = re.search(r"\bbool\s+ksu_uid_should_umount\s*\(\s*uid_t\s+uid\s*\)\s*\{", code)
    if signature is None:
        raise ValueError("Selected SukiSU allowlist umount function is missing")
    depth = 1
    for offset in range(signature.end(), len(code)):
        depth += (code[offset] == "{") - (code[offset] == "}")
        if depth == 0:
            return code[signature.end():offset]
    raise ValueError("Selected SukiSU allowlist umount function is incomplete")


def verify_native_rcu_allowlist(repository: Path) -> None:
    selected = git(repository, "show", "HEAD:kernel/policy/allowlist.c")
    if selected.returncode or "hash_for_each_possible_rcu" not in selected.stdout:
        return
    original = allowlist_umount_body(selected.stdout)
    if "hash_for_each_possible_rcu" not in original:
        return
    # The SUSFS direct-hook port removes the manager exemption; the selected
    # upstream's complete RCU lookup and decision logic must otherwise survive.
    guard = (r"if\s*\(\s*likely\s*\(\s*ksu_is_manager_appid_valid\s*\(\s*\)\s*\)\s*&&\s*"
             r"unlikely\s*\(\s*ksu_get_manager_appid\s*\(\s*\)\s*==\s*uid\s*%\s*PER_USER_RANGE\s*\)\s*\)"
             r"\s*\{\s*return\s+false\s*;\s*\}")
    expected, count = re.subn(guard, "", original)
    if count > 1:
        raise ValueError("Selected SukiSU allowlist has an ambiguous manager exemption")
    actual = allowlist_umount_body((repository / "kernel/policy/allowlist.c").read_text(encoding="utf-8"))
    if re.sub(r"\s+", "", expected) != re.sub(r"\s+", "", actual):
        raise ValueError("SukiSU native RCU allowlist lookup and decisions must retain the selected implementation")


def verify_native_selinux_inode(repository: Path) -> None:
    """Do not lose upstream inode initialization or its credential rollback."""
    selected = git(repository, 'show', 'HEAD:kernel/core/init.c')
    original = strip_comments_and_literals(selected.stdout)
    if selected.returncode or 'ksu_selinux_inode_init' not in original:
        return
    block = re.search(r'\b(\w+)\s*=\s*ksu_selinux_inode_init\s*\(\s*\)\s*;\s*'
                      r'if\s*\(\s*\1\s*\)\s*\{[^{}]+\}', original)
    if block is None:
        raise ValueError('Selected SukiSU SELinux inode initialization has an unreviewed error lifecycle')
    actual = strip_comments_and_literals((repository / 'kernel/core/init.c').read_text(encoding='utf-8'))
    compact = lambda value: re.sub(r'\s+', '', value)
    if (compact(block[0]) not in compact(actual)
            or len(re.findall(r'\bksu_selinux_inode_init\s*\(', actual)) != 1
            or actual.find('ksu_selinux_inode_init') > actual.find('susfs_init();')
            or not re.search(r'\bint\s+' + re.escape(block[1]) + r'\s*;', actual)):
        raise ValueError('SukiSU SELinux inode initialization and credential error cleanup must survive the SUSFS port')
    for path in ('kernel/selinux/inode.c', 'kernel/selinux/selinux.h'):
        current = strip_comments_and_literals((repository / path).read_text(encoding='utf-8'))
        if 'ksu_selinux_inode_init' not in current:
            raise ValueError('SukiSU native SELinux inode provider and declaration must remain present')
    if git(repository, 'diff', '--quiet', 'HEAD', '--', 'kernel/selinux/inode.c').returncode:
        raise ValueError('SukiSU native SELinux inode implementation must retain the selected source')
    if 'selinux/inode.o' not in (repository / 'kernel/Kbuild').read_text(encoding='utf-8'):
        raise ValueError('SukiSU native SELinux inode provider must remain linked')


def verify_integration(repository: Path) -> None:
    source = repository / "kernel"
    core = (source / "core/init.c").read_text(encoding="utf-8")
    verify_patch_memory_sources(repository)
    verify_patch_memory_build((source / "Kbuild").read_text(encoding="utf-8"),
                              nova_selinux=verify_native_nova_selinux(repository, core))
    verify_native_avc(repository)
    verify_native_rcu_allowlist(repository)
    verify_native_selinux_inode(repository)
    from additional_manager_integration import verify_native_policy_generation
    verify_native_policy_generation(repository)
    # An upstream logging cleanup must survive the SUSFS hook replacement.
    original_setuid = git(repository, 'show', 'HEAD:kernel/hook/setuid_hook.c')
    if original_setuid.returncode == 0:
        original = strip_comments_and_literals(original_setuid.stdout)
        current = strip_comments_and_literals((source / 'hook/setuid_hook.c').read_text(encoding='utf-8'))
        if len(re.findall(r'\bpr_info\s*\(', current)) > len(re.findall(r'\bpr_info\s*\(', original)):
            raise ValueError('SUSFS hook port must preserve upstream setuid logging cleanup')
    runtime = (source / "runtime/ksud_integration.c").read_text(encoding="utf-8")
    verify_blacklist_lifecycle(core, runtime)
    runtime_code = strip_comments_and_literals(runtime)
    if (re.search(r"\bksu_stop_input_hook_runtime\s*\(", runtime_code)
            and not re.search(r"\bvoid\s+ksu_stop_input_hook_runtime\s*\(", runtime_code)):
        raise ValueError("SukiSU direct-hook input handler cannot call unlinked ksu_stop_input_hook_runtime")
    original_blacklist = git(repository, "diff", "--quiet", "HEAD", "--",
                             "kernel/feature/module_blacklist.c", "kernel/feature/module_blacklist.h")
    if original_blacklist.returncode:
        raise ValueError("SukiSU module blacklist provider must retain its pinned, real implementation")
    original_util = git(repository, "diff", "--quiet", "HEAD", "--", "kernel/include/util.h")
    if original_util.returncode:
        raise ValueError("SukiSU descriptor cleanup helper differs from the pinned implementation")
    verify_preinit_fd_cleanup((source / "preinit/preinit.c").read_text(encoding="utf-8"),
                              (source / "include/util.h").read_text(encoding="utf-8"))
    definitions = []
    for relative in ("preinit/preinit.c", "feature/selinux_hide.c"):
        path = source / relative
        _, found = inspect_c_source(path, path.read_text(encoding="utf-8"))
        definitions.extend(found)
    for symbol in HOOKS:
        found = [item for item in definitions if item.symbol == symbol and not item.is_static]
        if len(found) != 1:
            raise ValueError(f"SUSFS 2.3 requires one real global implementation of {symbol}")
    required = {
        "Kconfig": ("config KSU_SUSFS\n", "config KSU_SUSFS_SUS_MAP\n", "config KPM\n"),
        "Kbuild": ("kernelsu-objs += preinit/preinit.o", "kernelsu-objs += preinit/blob.o",
                   "kernelsu-objs += feature/module_blacklist.o",
                   "kernelsu-objs += feature/selinux_hide.o", "kernelsu-objs += selinux/selinux.o",
                   "kernelsu-objs += extension/extension.o",
                   "kernelsu-objs += extension/kpm.o", "CONFIG_KPM", "preinit/runner.elf"),
        "core/init.c": ("susfs_init();", "ksu_preinit_init();", "ksu_extension_init();",
                        "ksu_extension_register_all();", "ksu_extension_apply_forced();"),
        "preinit/preinit.c": ("shmem_file_setup(", "kernel_write(", "fd_install(", "ksu_close_fd("),
        "runtime/ksud_integration.c": ("ksu_module_blacklist_apply();", "struct user_arg_ptr *argv"),
        "preinit/blob.S": ("KSU_PREINIT_RUNNER_BIN",),
        "preinit/runner/runner.c": ("int main(", "execve(INIT_PATH, argv, envp);"),
    }
    for relative, markers in required.items():
        content = (source / relative).read_text(encoding="utf-8")
        for marker in markers:
            if marker not in content:
                raise ValueError(f"Incomplete SUSFS 2.3 integration: {relative} lacks {marker!r}")


def seed_port_bases(repository: Path, candidates: list[Path]) -> None:
    """Keep reviewed merge preimages available after an upstream history rewrite."""
    root = PROFILE_ROOT / 'tools/patches/sukisu-susfs23-base'
    path = root / 'objects.json'
    if not path.is_file():
        return
    if path.is_symlink() or path.stat().st_size > 65536:
        raise ValueError('Invalid reviewed SUSFS merge-base inventory')
    document = json.loads(path.read_text('utf-8'))
    if (not isinstance(document, dict) or document.get('schema_version') != 1
            or not isinstance(document.get('objects'), dict) or not 1 <= len(document['objects']) <= 128):
        raise ValueError('Invalid reviewed SUSFS merge-base inventory')
    required = {value for candidate in candidates for value in re.findall(
        r'^index ([0-9a-f]{40})\.\.[0-9a-f]{40}', candidate.read_text('utf-8'), re.M)}
    for identity in required & document['objects'].keys():
        digest = document['objects'][identity]
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('Invalid reviewed SUSFS merge-base digest')
        source = root / (digest + '.source')
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 4 * 1024 * 1024:
            raise ValueError('Missing reviewed SUSFS merge-base source')
        raw = source.read_bytes()
        if (hashlib.sha256(raw).hexdigest() != digest
                or hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != identity):
            raise ValueError('Reviewed SUSFS merge base differs from its locked identity')
        stored = git(repository, 'hash-object', '-w', '--no-filters', '--', str(source))
        if stored.returncode or stored.stdout.strip() != identity:
            raise ValueError('Could not restore the reviewed SUSFS Git merge base')


def resolve_whitespace_additions(repository: Path, allowed_paths: tuple[str, ...]) -> bool:
    """Resolve only pure additions against an empty ancestor/whitespace edit.

    Substantive changes on both sides still require human review. All files
    must be eligible before any conflict is resolved, then the existing full
    native-integration and reverse-merge proofs remain mandatory.
    """
    paths = git(repository, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines()
    if not paths or len(paths) > len(allowed_paths) or any(path not in allowed_paths for path in paths):
        return False
    conflict = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                          r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)
    prepared = []
    for relative in paths:
        path = repository / relative
        if path.is_symlink() or not path.is_file():
            return False
        text = path.read_text(encoding='utf-8')
        matches = list(conflict.finditer(text))
        if not matches or len(matches) != len(re.findall(r'^<<<<<<< ', text, re.M)):
            return False
        for match in matches:
            ours, base, theirs = match.groups()
            if base.strip() or ours.strip() and theirs.strip():
                return False
        updated = conflict.sub(lambda match: match[1] if match[1].strip() else match[3], text)
        if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
            return False
        prepared.append((path, updated))
    for path, updated in prepared:
        path.write_text(updated, encoding='utf-8', newline='\n')
    return git(repository, 'add', '--', *paths).returncode == 0


NOVA_INIT_INCLUDES_BASE = '#include "hook/syscall_hook_manager.h"\n#include "hook/lsm_hook.h"\n'
NOVA_INIT_INCLUDES_OURS = '#include "hook/syscall_event_bridge.h"\n' + NOVA_INIT_INCLUDES_BASE
NOVA_INIT_LATE_BASE = '        ksu_syscall_hook_manager_init();\n'
NOVA_INIT_LATE_OURS = '        ksu_stop_ksud_execve_hook();\n' + NOVA_INIT_LATE_BASE
NOVA_INIT_LATE_THEIRS = ('    ksu_extension_init();\n'
                         '    ksu_extension_register_all();\n'
                         '    ksu_extension_apply_forced();\n')
NOVA_HIDE_DUMP_AV = '''    security_dump_masked_av_fn = find_kernel_symbol_exact("security_dump_masked_av");
    if (!security_dump_masked_av_fn) {
        pr_warn("security_dump_masked_av not found!\\n");
    }
    context_struct_compute_av_fn = find_kernel_symbol_exact("context_struct_compute_av");
    if (!context_struct_compute_av_fn) {
        pr_warn("context_struct_compute_av not found!\\n");
    }
'''
NOVA_HIDE_KALLSYMS = '''    cap_capable_fn = find_kernel_symbol_exact("cap_capable");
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
NOVA_HIDE_CONTEXT_WRITE = '''    context_write = &selinux_write_op[SEL_CONTEXT];
    pr_info("selinux_hide: context_write: 0x%lx [%pSb]\\n", (unsigned long)*context_write, *context_write);
    write_op_fn my = my_write_context;
    orig_context_write = *context_write;
    // Keep backup once hooks may run, including failed enable attempts
'''
NOVA_HIDE_DIRECT_COMMENT = (
    '    // The paired SUSFS kernel connects context, access, and procattr directly.\n'
    "    // Keep Nova's independent inode label operation and its native fallback.\n"
)
NOVA_SETUID_MANAGER_OURS = '''    if (unlikely(is_uid_manager(new_uid))) {
        spin_lock_irq(&current->sighand->siglock);
        ksu_seccomp_allow_cache(current->seccomp.filter, __NR_reboot);
        spin_unlock_irq(&current->sighand->siglock);
'''
NOVA_SETUID_MANAGER_BASE = '''    if (unlikely(is_uid_manager(new_uid))) {
        spin_lock_irq(&current->sighand->siglock);
        ksu_seccomp_allow_cache(current->seccomp.filter, __NR_reboot);
        ksu_set_task_tracepoint_flag(current);
        spin_unlock_irq(&current->sighand->siglock);
'''
NOVA_SETUID_MANAGER_THEIRS = '''static int handle_zygote_next_setresuid(uid_t ruid) {
    // Check if spawned process is isolated service first, and force to do umount if so
    if (is_isolated_process(ruid)) {
        susfs_set_current_proc_no_su();
        susfs_set_current_proc_umounted();
        susfs_set_current_proc_umounted_for_zygote_next();
        goto do_susfs_work;
    }
'''
NOVA_SETUID_MARK_OURS = '        ksu_mark_task(current, true);\n'
NOVA_SETUID_MARK_THEIRS = '''    // - Since ksu maanger app uid is excluded in allow_list_arr, so ksu_uid_should_umount(manager_uid)
    //   will always return true, that's why we need to explicitly check if new_uid belongs to
    //   ksu manager.
    // - Disable seccomp restriction for KSU manager since running with "su" will disable seccomp anyway
    if (likely(ksu_is_manager_appid_valid()) && unlikely(is_uid_manager(ruid))) {
        disable_seccomp();
'''
NOVA_SETUID_ALLOW_OURS = '''    if (ksu_is_allow_uid_for_current(new_uid)) {
        if (current->seccomp.mode == SECCOMP_MODE_FILTER && current->seccomp.filter) {
            spin_lock_irq(&current->sighand->siglock);
            ksu_seccomp_allow_cache(current->seccomp.filter, __NR_reboot);
            spin_unlock_irq(&current->sighand->siglock);
        }
        ksu_mark_task(current, true);
    } else {
        ksu_unmark_current();
'''
NOVA_SETUID_ALLOW_BASE = '''    if (ksu_is_allow_uid_for_current(new_uid)) {
        if (current->seccomp.mode == SECCOMP_MODE_FILTER && current->seccomp.filter) {
            spin_lock_irq(&current->sighand->siglock);
            ksu_seccomp_allow_cache(current->seccomp.filter, __NR_reboot);
            spin_unlock_irq(&current->sighand->siglock);
        }
        ksu_set_task_tracepoint_flag(current);
    } else {
        ksu_clear_task_tracepoint_flag_if_needed(current);
'''
NOVA_SETUID_ALLOW_THEIRS = '''    // - Check if spawned process is normal user app and needs to be umounted
    // - Now app_profile for webview_zygote is available in KernelSU manager
    if (likely(is_appuid(ruid) && ksu_uid_should_umount(ruid))) {
        susfs_set_current_proc_no_su();
        susfs_set_current_proc_umounted();
        susfs_set_current_proc_umounted_for_zygote_next();
        goto do_susfs_work;
    }

    // Disable seccomp restriction for root allowed apps since running with "su" will disable seccomp anyway
    if (ksu_is_allow_uid_for_current(ruid)) {
        disable_seccomp();
        return 0;
    }

    // Process not umounted but also root not allowed
    susfs_set_current_proc_no_su();
    return 0;

do_susfs_work:
    {
        // Do not umount here as we are in init namespace now

        // Handle extra susfs work
        ksu_handle_extra_susfs_work();
'''
NOVA_PROFILE_MARK_OURS = '''    rcu_read_lock();
    for_each_thread (p, t) {
        ksu_mark_task(t, true);
    }
    rcu_read_unlock();

'''
NOVA_PROFILE_MARK_BASE = '''    for_each_thread (p, t) {
        ksu_set_task_tracepoint_flag(t);
    }

'''
NOVA_VOLUMEUP_NATIVE = '''    if (*type == EV_KEY && *code == KEY_VOLUMEUP) {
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
NOVA_VOLUMEUP_DIRECT = '''    if (*type == EV_KEY && *code == KEY_VOLUMEUP) {
        int val = *value;
        if (val) {
            if (is_volumeup_enough(volumeup_pressed_count))
                return 0;
            // key pressed, count it
            volumeup_pressed_count += 1;
        }
    }
'''


def adapt_nova_volumeup_input_hook(repository: Path, *, reverse: bool = False) -> bool:
    """Keep direct-hook input handling free of removed kprobe teardown calls."""
    relative = 'kernel/runtime/ksud_integration.c'
    path = repository / relative
    if path.is_symlink() or not path.is_file():
        return False
    head = git(repository, 'show', 'HEAD:' + relative)
    if head.returncode or NOVA_VOLUMEUP_NATIVE not in head.stdout:
        return False
    current = path.read_text(encoding='utf-8')
    if reverse:
        if current.count(NOVA_VOLUMEUP_DIRECT) != 1:
            return False
        updated = current.replace(NOVA_VOLUMEUP_DIRECT, NOVA_VOLUMEUP_NATIVE, 1)
    else:
        if ('void ksu_stop_input_hook_runtime(' in current
                or current.count(NOVA_VOLUMEUP_NATIVE) != 1):
            return False
        updated = current.replace(NOVA_VOLUMEUP_NATIVE, NOVA_VOLUMEUP_DIRECT, 1)
    path.write_text(updated, encoding='utf-8', newline='\n')
    return git(repository, 'add', '--', relative).returncode == 0


def resolve_nova_port_conflicts(repository: Path, *, reverse: bool = False) -> bool:
    """Adapt Nova's reviewed SUSFS direct-hook port across upstream init, kallsyms, and task-mark updates."""
    conflict = re.compile(r'^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)'
                          r'^=======\n(.*?)^>>>>>>> [^\n]*\n', re.M | re.S)
    unmerged = git(repository, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines()
    changed = False

    if not reverse:
        if 'kernel/core/init.c' in unmerged:
            path = repository / 'kernel/core/init.c'
            text = path.read_text(encoding='utf-8')
            matches = list(conflict.finditer(text))
            if (len(matches) != 2 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 2
                    or matches[0].groups() != (NOVA_INIT_INCLUDES_OURS, NOVA_INIT_INCLUDES_BASE, '')
                    or matches[1].groups() != (NOVA_INIT_LATE_OURS, NOVA_INIT_LATE_BASE, NOVA_INIT_LATE_THEIRS)):
                return False
            updated = (text[:matches[0].start()] + text[matches[0].end():matches[1].start()]
                       + NOVA_INIT_LATE_THEIRS + text[matches[1].end():])
            if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
                return False
            path.write_text(updated, encoding='utf-8', newline='\n')
            if git(repository, 'add', '--', 'kernel/core/init.c').returncode:
                return False
            changed = True
        if 'kernel/feature/selinux_hide.c' in unmerged:
            path = repository / 'kernel/feature/selinux_hide.c'
            text = path.read_text(encoding='utf-8')
            matches = list(conflict.finditer(text))
            expected_ours = NOVA_HIDE_DUMP_AV + '\n' + NOVA_HIDE_KALLSYMS + '\n' + NOVA_HIDE_CONTEXT_WRITE
            expected_base = NOVA_HIDE_DUMP_AV + '\n' + NOVA_HIDE_CONTEXT_WRITE
            if (len(matches) != 2 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 2
                    or matches[0].groups() != ('#include "hook/lsm_hook.h"\n#include "util.h"\n',
                                               '#include "hook/lsm_hook.h"\n', '')
                    or matches[1].groups() != (expected_ours, expected_base, NOVA_HIDE_DIRECT_COMMENT)):
                return False
            updated = (text[:matches[0].start()] + '#include "util.h"\n'
                       + text[matches[0].end():matches[1].start()]
                       + NOVA_HIDE_KALLSYMS + '\n' + NOVA_HIDE_DIRECT_COMMENT
                       + text[matches[1].end():])
            if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
                return False
            path.write_text(updated, encoding='utf-8', newline='\n')
            if git(repository, 'add', '--', 'kernel/feature/selinux_hide.c').returncode:
                return False
            changed = True
        if 'kernel/hook/setuid_hook.c' in unmerged:
            path = repository / 'kernel/hook/setuid_hook.c'
            text = path.read_text(encoding='utf-8')
            matches = list(conflict.finditer(text))
            if (len(matches) != 3 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 3
                    or matches[0].groups() != (NOVA_SETUID_MANAGER_OURS, NOVA_SETUID_MANAGER_BASE, NOVA_SETUID_MANAGER_THEIRS)
                    or matches[1].groups() != (NOVA_SETUID_MARK_OURS, '', NOVA_SETUID_MARK_THEIRS)
                    or matches[2].groups() != (NOVA_SETUID_ALLOW_OURS, NOVA_SETUID_ALLOW_BASE, NOVA_SETUID_ALLOW_THEIRS)):
                return False
            updated = (text[:matches[0].start()] + NOVA_SETUID_MANAGER_THEIRS
                       + text[matches[0].end():matches[1].start()] + NOVA_SETUID_MARK_THEIRS
                       + text[matches[1].end():matches[2].start()] + NOVA_SETUID_ALLOW_THEIRS
                       + text[matches[2].end():])
            if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
                return False
            path.write_text(updated, encoding='utf-8', newline='\n')
            if git(repository, 'add', '--', 'kernel/hook/setuid_hook.c').returncode:
                return False
            changed = True
        if 'kernel/policy/app_profile.c' in unmerged:
            path = repository / 'kernel/policy/app_profile.c'
            text = path.read_text(encoding='utf-8')
            matches = list(conflict.finditer(text))
            if (len(matches) != 1 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 1
                    or matches[0].groups() != (NOVA_PROFILE_MARK_OURS, NOVA_PROFILE_MARK_BASE, '')):
                return False
            updated = text[:matches[0].start()] + text[matches[0].end():]
            if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
                return False
            path.write_text(updated, encoding='utf-8', newline='\n')
            if git(repository, 'add', '--', 'kernel/policy/app_profile.c').returncode:
                return False
            changed = True
        return changed

    head_init = git(repository, 'show', 'HEAD:kernel/core/init.c')
    if head_init.returncode == 0 and NOVA_INIT_INCLUDES_OURS in head_init.stdout and 'kernel/core/init.c' not in unmerged:
        path = repository / 'kernel/core/init.c'
        text = path.read_text(encoding='utf-8')
        late_anchor = '        ksu_dynamic_manager_load();\n\n' + NOVA_INIT_LATE_BASE
        late_restored = '        ksu_dynamic_manager_load();\n\n' + NOVA_INIT_LATE_OURS
        if text.count(NOVA_INIT_INCLUDES_BASE) == 1 and text.count(late_anchor) == 1:
            updated = text.replace(NOVA_INIT_INCLUDES_BASE, NOVA_INIT_INCLUDES_OURS, 1).replace(
                late_anchor, late_restored, 1)
            path.write_text(updated, encoding='utf-8', newline='\n')
            changed = True
    head_setuid = git(repository, 'show', 'HEAD:kernel/hook/setuid_hook.c')
    if (head_setuid.returncode == 0 and NOVA_SETUID_MANAGER_OURS in head_setuid.stdout
            and NOVA_SETUID_ALLOW_OURS in head_setuid.stdout and 'kernel/hook/setuid_hook.c' not in unmerged):
        path = repository / 'kernel/hook/setuid_hook.c'
        text = path.read_text(encoding='utf-8')
        manager_base = NOVA_SETUID_MANAGER_BASE + '\n        ksu_install_fd();\n'
        manager_ours = NOVA_SETUID_MANAGER_OURS + '\n' + NOVA_SETUID_MARK_OURS + '        ksu_install_fd();\n'
        if text.count(manager_base) == 1 and text.count(NOVA_SETUID_ALLOW_BASE) == 1:
            updated = text.replace(manager_base, manager_ours, 1).replace(
                NOVA_SETUID_ALLOW_BASE, NOVA_SETUID_ALLOW_OURS, 1)
            path.write_text(updated, encoding='utf-8', newline='\n')
            changed = True
    head_profile = git(repository, 'show', 'HEAD:kernel/policy/app_profile.c')
    if head_profile.returncode == 0 and NOVA_PROFILE_MARK_OURS in head_profile.stdout and 'kernel/policy/app_profile.c' not in unmerged:
        path = repository / 'kernel/policy/app_profile.c'
        text = path.read_text(encoding='utf-8')
        if text.count(NOVA_PROFILE_MARK_BASE) == 1:
            updated = text.replace(NOVA_PROFILE_MARK_BASE, NOVA_PROFILE_MARK_OURS, 1)
            path.write_text(updated, encoding='utf-8', newline='\n')
            changed = True
    if 'kernel/feature/selinux_hide.c' in unmerged:
        path = repository / 'kernel/feature/selinux_hide.c'
        text = path.read_text(encoding='utf-8')
        matches = list(conflict.finditer(text))
        expected_ours = NOVA_HIDE_KALLSYMS + '\n' + NOVA_HIDE_DIRECT_COMMENT
        expected_theirs = NOVA_HIDE_DUMP_AV + '\n' + NOVA_HIDE_CONTEXT_WRITE
        restored_enable = NOVA_HIDE_DUMP_AV + '\n' + NOVA_HIDE_KALLSYMS + '\n' + NOVA_HIDE_CONTEXT_WRITE
        if (len(matches) != 2 or len(re.findall(r'^<<<<<<< ', text, re.M)) != 2
                or matches[0].groups() != ('#include "util.h"\n', '', '#include "hook/lsm_hook.h"\n')
                or matches[1].groups() != (expected_ours, NOVA_HIDE_DIRECT_COMMENT, expected_theirs)):
            return False
        updated = (text[:matches[0].start()] + '#include "hook/lsm_hook.h"\n#include "util.h"\n'
                   + text[matches[0].end():matches[1].start()] + restored_enable + text[matches[1].end():])
        if re.search(r'^(?:<<<<<<<|\|\|\|\|\|\|\||=======|>>>>>>>)', updated, re.M):
            return False
        path.write_text(updated, encoding='utf-8', newline='\n')
        if git(repository, 'add', '--', 'kernel/feature/selinux_hide.c').returncode:
            return False
        changed = True
    return changed


def apply_three_way_port(repository: Path, candidates: list[Path]) -> bool | None:
    """Accept only an actual conflict-free, reversible merge in a separate clone."""
    from snapshot_ksu_source import temporary_directory
    from additional_manager_integration import resolve_policy_sid_addition
    def apply_candidate(checked: Path, candidate: Path, *, reverse: bool = False) -> bool:
        if reverse and candidate.name == 'sukisu-susfs23-nova.patch':
            adapt_nova_volumeup_input_hook(checked, reverse=True)
        args = ('--reverse',) if reverse else ()
        applied = git(checked, '-c', 'merge.conflictStyle=diff3', 'apply', *args, '--3way', str(candidate))
        unmerged = git(checked, 'ls-files', '--unmerged')
        if unmerged.returncode:
            return False
        if not unmerged.stdout.strip():
            if applied.returncode != 0:
                return False
            if candidate.name == 'sukisu-susfs23-nova.patch':
                if reverse:
                    resolve_nova_port_conflicts(checked, reverse=True)
                else:
                    adapt_nova_volumeup_input_hook(checked, reverse=False)
            return True
        # Both can occur together: an upstream inode-init addition beside a
        # whitespace hunk, and a new policy sequence beside the SUSFS SID hook.
        resolve_policy_sid_addition(checked, reverse=reverse)
        if candidate.name == 'sukisu-susfs23-nova.patch':
            resolve_nova_port_conflicts(checked, reverse=reverse)
        unmerged = git(checked, 'ls-files', '--unmerged')
        resolved = not unmerged.returncode and (not unmerged.stdout.strip()
            or resolve_whitespace_additions(checked, patch_files(candidate)))
        if resolved and not reverse and candidate.name == 'sukisu-susfs23-nova.patch':
            adapt_nova_volumeup_input_hook(checked, reverse=False)
        return resolved
    reference = git(repository, "rev-parse", "HEAD")
    if reference.returncode:
        return None
    with temporary_directory(repository.parent, ".gki-susfs-merge-") as temporary:
        checked = temporary / "source"
        # This clone is only a local proof workspace and lives no longer than
        # its source. Sharing read-only objects avoids repacking all history.
        cloned = git(temporary, "clone", "--quiet", "--shared", "--no-checkout",
                     "--config", "core.autocrlf=false", str(repository), str(checked))
        if cloned.returncode:
            return None
        seed_port_bases(checked, candidates)
        for candidate in candidates:
            if git(checked, "reset", "--hard", "--quiet", reference.stdout.strip()).returncode:
                return None
            if not apply_candidate(checked, candidate):
                continue
            if git(checked, "ls-files", "--unmerged").stdout.strip():
                continue
            if git(checked, "diff", "--quiet", "HEAD", "--", "uapi").returncode:
                continue
            try:
                verify_integration(checked)
            except (OSError, ValueError):
                continue
            materialized = git(checked, "diff", "--binary", "--full-index", "HEAD", "--", "kernel")
            if materialized.returncode or not materialized.stdout.strip():
                continue
            # --3way --check can return success while reporting conflicts.
            # Require a real reverse operation and a completely restored source.
            if (not apply_candidate(checked, candidate, reverse=True)
                    or git(checked, "ls-files", "--unmerged").stdout.strip()
                    or git(checked, "diff", "--quiet", "HEAD", "--", "kernel", "uapi").returncode):
                continue
            prepared = temporary / "verified-merge.patch"
            prepared.write_text(materialized.stdout, encoding="utf-8", newline="\n")
            # The materialized patch is based on this exact HEAD. Applying it
            # uses the ordinary clean-source, reverse and native checks again.
            return apply_reviewed_port(repository, prepared)
    return None


def apply_reviewed_port(repository: Path, patch: Path, *, allow_variants: bool = False) -> bool:
    """Prove and apply the real port, for prepare clones and kernel jobs alike.

    This checks source and patch consistency, not a kernel compile or device boot.
    A matching recorded source tree never bypasses any integration validation.
    """
    verify_patch_memory_sources(repository)
    patch = patch.resolve(strict=True)
    candidates = [patch]
    if allow_variants:
        for name in ("sukisu-susfs23-avc.patch", "sukisu-susfs23-avc-rcu.patch", "sukisu-susfs23-quiet.patch",
                     "sukisu-susfs23-nova.patch"):
            variant = patch.with_name(name)
            if variant.is_file() and variant.resolve() not in candidates:
                candidates.append(variant.resolve(strict=True))
    paths = tuple(dict.fromkeys(path for candidate in candidates for path in patch_files(candidate)))
    if git(repository, "diff", "--quiet", "HEAD", "--", "uapi").returncode:
        raise ValueError("SukiSU UAPI files differ from the selected source")
    # A complete reverse dry run confirms every hunk is present, not just a marker.
    for candidate in candidates:
        reverse = git(repository, "apply", "--reverse", "--check", str(candidate))
        if reverse.returncode == 0:
            verify_integration(repository)
            return False
    # Refuse partial application or other local edits, including staged changes.
    clean = git(repository, "diff", "--quiet", "HEAD", "--", *paths)
    selected = None
    if clean.returncode == 0:
        for candidate in candidates:
            checked = git(repository, "apply", "--check", str(candidate))
            if checked.returncode == 0:
                selected = candidate
                break
    if selected is None:
        if allow_variants:
            merged = apply_three_way_port(repository, candidates)
            if merged is not None:
                return merged
        if clean.returncode:
            raise ValueError("SukiSU integration files differ from the pinned source; refusing a partial or conflicting patch")
        raise ValueError("Complete SUSFS 2.3 patch does not apply; no source was changed. " + checked.stderr.strip())
    applied = git(repository, "apply", str(selected))
    if applied.returncode:
        raise ValueError("Git could not apply the complete SUSFS 2.3 patch: " + applied.stderr.strip())
    verified = git(repository, "apply", "--reverse", "--check", str(selected))
    if verified.returncode:
        raise ValueError("SUSFS 2.3 patch failed its complete reverse verification")
    if git(repository, "diff", "--quiet", "HEAD", "--", "uapi").returncode:
        raise ValueError("SUSFS 2.3 integration changed the selected SukiSU UAPI")
    verify_integration(repository)
    return True


def apply_integration(kernel_root: Path, susfs_dir: Path, patch: Path = PATCH_PATH) -> bool:
    repository = find_repository(kernel_root)
    check_versions(repository, susfs_dir)
    return apply_reviewed_port(repository, patch, allow_variants=patch.resolve() == PATCH_PATH.resolve())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-root", required=True, type=Path)
    parser.add_argument("--susfs-dir", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        changed = apply_integration(arguments.kernel_root, arguments.susfs_dir)
    except (OSError, ValueError) as error:
        print(f"::error::SukiSU / SUSFS 2.3 integration failed: {error}", file=sys.stderr)
        return 1
    print("SukiSU / SUSFS 2.3: complete integration " + ("applied." if changed else "already present and verified."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
