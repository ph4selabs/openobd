"""Linux process confinement for the assistant and its evidence reader.

Requires Landlock ABI 4 (filesystem and TCP controls) and libseccomp. There is
no unsandboxed fallback. The collector itself does not depend on either.
"""

import ctypes as C
import errno
import fcntl
import json
import os
from pathlib import Path
import platform
import socket
import sys
import termios


class Ruleset(C.Structure):
    _fields_ = [("fs", C.c_uint64), ("net", C.c_uint64), ("scope", C.c_uint64)]


class PathRule(C.Structure):
    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("access", C.c_uint64), ("fd", C.c_int32)]


class PortRule(C.Structure):
    _fields_ = [("access", C.c_uint64), ("port", C.c_uint64)]


class ArgCompare(C.Structure):
    _fields_ = [("arg", C.c_uint), ("op", C.c_int), ("a", C.c_uint64), ("b", C.c_uint64)]


def install_landlock(read_paths, write_paths, internet):
    if platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("Assistant isolation is supported on x86-64 and ARM64 Linux")
    libc = C.CDLL(None, use_errno=True)
    libc.syscall.restype = C.c_long
    create, add, restrict = 444, 445, 446

    def signal_error(message):
        raise OSError(C.get_errno(), message)

    abi = libc.syscall(create, C.c_void_p(), C.c_size_t(0), 1)
    if abi < 4:
        raise RuntimeError("Assistant isolation needs Landlock ABI 4 (Linux 6.7+ with Landlock enabled)")
    # Include ioctl_dev when available. Device access is allowed only to the
    # CLI's own tty and a handful of pseudo-devices, never a serial adapter.
    fs = (1 << (16 if abi >= 5 else 15))-1
    attr = Ruleset(fs, 3, 3 if abi >= 6 else 0)
    size = C.sizeof(attr) if abi >= 6 else 16
    fd = libc.syscall(create, C.byref(attr), C.c_size_t(size), 0)
    if fd < 0:
        signal_error("Could not create Landlock rules")
    try:
        for path, access in (
                *((p, 0b1101) for p in read_paths), *((p, fs) for p in write_paths)):
            path = Path(path)
            if not path.exists():
                continue
            if not path.is_dir():
                access &= 0xC007
            item = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(access, item)
                if libc.syscall(add, fd, 1, C.byref(rule), 0) < 0:
                    signal_error(f"Could not confine assistant access to {path.name}")
            finally:
                os.close(item)
        if internet:
            rule = PortRule(2, 443)
            if libc.syscall(add, fd, 2, C.byref(rule), 0) < 0:
                signal_error("Could not restrict assistant network ports")
        if libc.prctl(38, 1, 0, 0, 0) < 0 or libc.syscall(restrict, fd, 0) < 0:
            signal_error("Could not enable assistant filesystem isolation")
    finally:
        os.close(fd)
    return abi


def install_seccomp(internet, abi):
    # Resolve before the filesystem restriction is applied by using the
    # platform's standard libseccomp soname.
    lib = C.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [C.c_uint32]
    lib.seccomp_init.restype = C.c_void_p
    lib.seccomp_release.argtypes = [C.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [C.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [C.c_void_p, C.c_uint32, C.c_int, C.c_uint, C.POINTER(ArgCompare)]
    lib.seccomp_load.argtypes = [C.c_void_p]
    denied = 0x00050000 | errno.EPERM
    ctx = lib.seccomp_init(0x7FFF0000)
    if not ctx:
        raise RuntimeError("Could not initialize assistant syscall filtering")

    def deny(call, *comparisons):
        number = lib.seccomp_syscall_resolve_name(call.encode("ascii"))
        checks = (ArgCompare * len(comparisons))(*comparisons)
        if number >= 0 and lib.seccomp_rule_add_array(ctx, denied, number, len(checks), checks) < 0:
            raise RuntimeError(f"Could not filter assistant syscall {call}")

    try:
        if internet:
            # A host system service (e.g. BlueZ) must not be reachable over a
            # local Unix socket either. Private socketpair() is still available.
            deny("socket", ArgCompare(0, 2, socket.AF_INET, 0))
            deny("socket", ArgCompare(0, 6, socket.AF_INET6, 0))
            for family in range(socket.AF_INET+1, socket.AF_INET6):
                deny("socket", ArgCompare(0, 4, family, 0))
            for kind in (socket.SOCK_RAW, 10):  # Linux SOCK_PACKET
                deny("socket", ArgCompare(1, 7, 15, kind))
        else:
            deny("socket")
        for call in ("io_uring_setup", "io_uring_enter", "io_uring_register", "ptrace",
                     "process_vm_readv", "process_vm_writev", "pidfd_getfd", "bpf", "perf_event_open"):
            deny(call)
        if not internet:
            deny("ioctl")
        if abi < 6:
            for call in ("kill", "tkill", "pidfd_send_signal", "rt_sigqueueinfo", "rt_tgsigqueueinfo"):
                deny(call)
        if lib.seccomp_load(ctx) < 0:
            raise RuntimeError("Could not enable assistant syscall filtering")
    finally:
        lib.seccomp_release(ctx)


SYSTEM_READ = ("/usr", "/bin", "/lib", "/lib64", "/etc/passwd", "/etc/group", "/etc/localtime",
               "/etc/os-release", "/etc/ld.so.cache", "/etc/nsswitch.conf", "/etc/resolv.conf",
               "/etc/hosts", "/etc/gai.conf", "/etc/host.conf", "/etc/ssl", "/etc/pki",
               "/dev/urandom", "/dev/random", "/proc/self", "/proc/cpuinfo", "/proc/meminfo", "/proc/version",
               "/proc/sys/kernel/osrelease")


def confine(read_paths, write_paths=(), internet=False):
    abi = install_landlock((*SYSTEM_READ, *read_paths), write_paths, internet)
    install_seccomp(internet, abi)


def launch():
    configuration = json.loads(sys.argv[1])
    if os.isatty(0):
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    confine(configuration["read"], configuration["write"], internet=True)
    argv = configuration["argv"]
    os.execv(argv[0], argv)


if __name__ == "__main__":
    try:
        launch()
    except (RuntimeError, OSError) as error:
        sys.exit(f"Claude Code unavailable: {error}")
