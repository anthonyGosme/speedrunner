"""speedrunner daemon: keeps one CLI tool preloaded and serves each invocation
from a forked child.

Started by the client, with the tool's own interpreter and shebang flags:

    <python> [flags] speedrunner_daemon.py --tool NAME (--script PATH | --module NAME)
        --socket PATH [--lock-fd N] [--tty MASK[:ROWSxCOLS]]

--module: the tool is `python -m NAME`, as a launcher execs it (az).

--lock-fd: the client already holds the startup lock on fd N for us.
--tty: which of fds 0-2 were terminals for the client that started us (bit
       n for fd n), and its terminal size. Imports run with a pty on those.

Standard library only. Linux and macOS: what differs is in the platform
section below.

Protocol, little-endian, over the Unix socket:

    client -> child   b"HS1" + kind(1) + u32 body length + body, with the
                      client's fds 0, 1, 2, cwd and, when it has one, its
                      controlling terminal attached (SCM_RIGHTS)
                      kind R = run, P = ping, S = stop
    child  -> client  N(reason): run natively | R(pid): ready, waiting for go
                      | P(text): ping reply
    client -> child   b"G": go. From here on the client only falls back on an
                      N: the child failed before starting the tool.
    child  -> client  X(code): exit code, sent from the last atexit once
                      teardown has nothing visible left to do. The client
                      returns on it; the child tears down unseen.
                      | T(code): instead of X, when teardown has code of the
                      tool's to run: the client waits for the W, and exits
                      with this code if the daemon is gone by then
    parent -> client  W(kind, value): wait status, for when no X came

Between the parent and each child, over a socketpair:

    child  -> parent  A, with the client fd attached: accepted, fork the next spare
                      L(json): modules imported and data files loaded, after X
    parent -> child   Q: retire, sent to a spare that has not accepted yet
"""
import ast
import atexit
import builtins
import ctypes
import fcntl
import gc
import hashlib
import importlib
import importlib.machinery
import importlib.util
import io
import itertools
import json
import os
import posix
import re
import runpy
import select
import signal
import socket
import stat
import struct
import sys
import termios
import threading
import time
import types

MAGIC = b"HS1"
N_FDS = 5  # stdin, stdout, stderr, cwd, and the client's /dev/tty if any
TTY = "/dev/tty"
HANDSHAKE_TIMEOUT_S = 5.0
LOCK_WAIT_S = 10.0
IDLE_TIMEOUT_S = float(os.environ.get("SPEEDRUNNER_IDLE_TIMEOUT", 4 * 3600))
# A tool that depends on the cwd it loaded in: how long its directory must have
# gone unused before the daemon follows a client elsewhere.
FOLLOW_AFTER_S = float(os.environ.get("SPEEDRUNNER_FOLLOW_AFTER", 30))
# A load that failed may work next time (a package being reinstalled has a file
# missing for a moment): how long before this daemon leaves for a fresh one.
PRELOAD_RETRY_S = float(os.environ.get("SPEEDRUNNER_PRELOAD_RETRY", 60))
# Env vars read once at interpreter startup: a child cannot honour a client
# whose values differ from the daemon's, so such requests run natively.
STARTUP_ENV_PREFIX = ("PYTHON", "LC_")
STARTUP_ENV_KEYS = ("LANG",)
# Comma-separated preload levels (brief §3): 1 script imports, 2 learned
# imports, 3 pre-parsed botocore data files.
PRELOAD_ENV = "SPEEDRUNNER_PRELOAD"
DEFAULT_LEVELS = "1,2,3"
PROBE_TIMEOUT_S = 30.0
PROBE_STEP_S = 0.25  # a probe hands back what is left after this long
# Level 3 budget, in bytes of source JSON; parsed, it takes several times that.
MEMO_BUDGET = int(float(os.environ.get("SPEEDRUNNER_MEMO_MB", 16)) * 2**20)

PARENT_PID = os.getpid()
LOG_FD = os.dup(2)
MACOS = sys.platform == "darwin"
# Set by the client on macOS, where a launcher stub may change the env
# between its exec and ours: digests of the env it started us with.
LAUNCH_ENV = os.environ.pop("SPEEDRUNNER_LAUNCH_ENV", None) if MACOS else None


def log(msg):
    try:
        os.write(LOG_FD, f"speedrunner[{os.getpid()}] {msg}\n".encode(errors="replace"))
    except OSError:
        pass  # a full disk, a file size limit: not worth losing the daemon


# --- platform ----------------------------------------------------------------
# Linux: /proc, inotify, SO_PEERCRED, memfd. macOS: sysctl, libproc,
# LOCAL_PEERCRED, a file in the runtime directory, and CoreFoundation.

MSG_CLOEXEC = getattr(socket, "MSG_CMSG_CLOEXEC", 0)
RUNTIME_DIR_FD = None  # set by serve()
_LIBC = []


def libc():
    if not _LIBC:
        _LIBC.append(ctypes.CDLL(None, use_errno=True))
    return _LIBC[0]


def received_fds(fds):
    """Close-on-exec for fds received over a socket, as MSG_CMSG_CLOEXEC
    makes them on Linux. macOS has no such flag; we have no other thread
    that could fork meanwhile. By fcntl: os.set_inheritable's ioctl fails
    on the cwd, opened O_SEARCH."""
    if not MSG_CLOEXEC:
        for fd in fds:
            fcntl.fcntl(fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
    return fds


def peer_creds(conn):
    """(uid, gid, groups) of the process at the other end of a Unix socket;
    groups None on Linux, where the request's are compared with ours."""
    if MACOS:
        # struct xucred: u_int version; uid_t uid; short ngroups; gid_t groups[16],
        # groups[0] the effective gid. Level SOL_LOCAL is 0.
        data = conn.getsockopt(0, socket.LOCAL_PEERCRED, 76)
        (uid,) = struct.unpack_from("<I", data, 4)
        (ngroups,) = struct.unpack_from("<h", data, 8)
        groups = struct.unpack_from(f"<{max(0, min(ngroups, 16))}I", data, 12)
        return uid, groups[0] if groups else -1, groups
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, gid = struct.unpack("3i", creds)
    return uid, gid, None


_OWN_GROUPS = []


def own_groups():
    """Our supplementary groups as the kernel has them. On macOS,
    os.getgroups() gives the user's (resolved anew, more than 16), which a
    peer's credentials do not: ours are read the way a peer's are, over a
    socketpair."""
    if not MACOS:
        return os.getgroups()
    if not _OWN_GROUPS:
        a, b = socket.socketpair()
        with a, b:
            _OWN_GROUPS.append(peer_creds(a)[2])
    return _OWN_GROUPS[0]


def native_thread_count():
    if MACOS:
        info = ctypes.create_string_buffer(96)  # struct proc_taskinfo
        # PROC_PIDTASKINFO; unknown counts as threads: no fork.
        if libc().proc_pidinfo(os.getpid(), 4, ctypes.c_uint64(0), info, 96) != 96:
            return -1
        return struct.unpack_from("<i", info, 84)[0]  # pti_threadnum
    return len(os.listdir("/proc/self/task"))


def anon_file(name):
    """A file only we can reach, for output of any size."""
    if hasattr(os, "memfd_create"):  # not macOS, nor the Python a bundle was built with
        return os.memfd_create(name)
    path = f".{name}-{os.getpid()}"
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600, dir_fd=RUNTIME_DIR_FD)
    except FileExistsError:  # left by a process of the same pid
        os.unlink(path, dir_fd=RUNTIME_DIR_FD)
        fd = os.open(path, flags, 0o600, dir_fd=RUNTIME_DIR_FD)
    os.unlink(path, dir_fd=RUNTIME_DIR_FD)
    return fd


def dir_path(fd):
    """A path that names the directory open as fd."""
    if MACOS:
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    return f"/proc/self/fd/{fd}"


def dir_deleted(fd):
    if MACOS:
        try:
            st, now = os.fstat(fd), os.stat(dir_path(fd))
        except OSError:
            return True
        return (st.st_ino, st.st_dev) != (now.st_ino, now.st_dev)
    return os.readlink(f"/proc/self/fd/{fd}").endswith(" (deleted)")


def exec_environ():
    """The env we were exec'd with, as setenv() since leaves it, or None.
    Linux: /proc/self/environ. macOS: sysctl KERN_PROCARGS2, which gives
    argc, the executable path and padding, argv, then env up to an empty
    string."""
    if not MACOS:
        try:
            with open("/proc/self/environ", "rb") as f:
                entries = f.read().split(b"\0")
        except OSError:
            return None
    else:
        size = ctypes.c_size_t(0)
        mib = (ctypes.c_int * 3)(1, 49, os.getpid())  # CTL_KERN, KERN_PROCARGS2
        if libc().sysctl(mib, 3, None, ctypes.byref(size), None, ctypes.c_size_t(0)):
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc().sysctl(mib, 3, buf, ctypes.byref(size), None, ctypes.c_size_t(0)):
            return None
        data = buf.raw[:size.value]
        (argc,) = struct.unpack_from("<i", data)
        _path, _, rest = data[4:].partition(b"\0")
        entries = rest.lstrip(b"\0").split(b"\0")[argc:]
        entries = entries[:entries.index(b"")] if b"" in entries else entries
    env = {}
    for entry in entries:
        key, sep, value = entry.partition(b"=")
        if sep:
            env[os.fsdecode(key)] = os.fsdecode(value)
    return env


def env_digest(key, value):
    """FNV-1a 64 of KEY=VALUE, as the client computes it."""
    h = 0xcbf29ce484222325
    for b in os.fsencode(key) + b"=" + os.fsencode(value):
        h = ((h ^ b) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return h


def launch_environ():
    """(start, added): the env the client started us with, and what the
    interpreter added or changed since, as it does natively for the tool.
    CPython: LC_CTYPE=C.UTF-8 in a C locale (PEP 538). On macOS a launcher
    stub may too, before its own exec: python.org's sets
    __CF_USER_TEXT_ENCODING, /usr/bin/python3 SDKROOT and more. What the
    client gave, only it knows: digests of each entry, in LAUNCH_ENV."""
    start = exec_environ()
    if start is None:
        start = dict(os.environ)
    elif LAUNCH_ENV is not None:
        given = {}
        for entry in LAUNCH_ENV.split("="):
            if len(entry) > 16:
                given[entry[16:]] = int(entry[:16], 16)
        changed = given.keys() - start.keys()
        start = {k: v for k, v in start.items() if given.get(k) == env_digest(k, v)}
        changed |= given.keys() - start.keys()
        # What the client had for a key the stub changed is unknown: no
        # request matches it (startup keys only are compared).
        start.update(dict.fromkeys(changed))
    added = {k: v for k, v in os.environ.items() if start.get(k) != v}
    return start, added


def cf_unsafe():
    """macOS: whether a forked child of ours would be killed for using
    CoreFoundation, because this process used it first (urllib's proxy
    lookup, a run loop; bench/macos/cfcases.py). A throwaway child tries,
    through _scproxy, the one call found to trip CoreFoundation's fork
    check on both Intel and Apple Silicon. A fork and a call to configd,
    a few milliseconds: only when the preloaded state changed."""
    if not MACOS:
        return False
    pid = os.fork()  # no flush: that child leaves by _exit, and natively nothing flushes here
    if pid == 0:
        try:
            signal.set_wakeup_fd(-1)
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)  # "The process has forked and you cannot use..."
            # Out by _exit, not by the crash: a crash report would pop up a
            # "Python quit unexpectedly" dialog on the user's screen.
            libc().signal.restype = ctypes.c_void_p
            libc().signal.argtypes = (ctypes.c_int, ctypes.c_void_p)
            for sig in (signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGTRAP, signal.SIGABRT):
                libc().signal(sig, ctypes.cast(libc()._exit, ctypes.c_void_p))
            import _scproxy
            _scproxy._get_proxy_settings()
        finally:
            os._exit(0)
    _, status = os.waitpid(pid, 0)
    return status != 0


# --- wire format -----------------------------------------------------------

def send_msg(sock, kind, payload=b""):
    sock.sendall(kind + struct.pack("<I", len(payload)) + payload)


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("client closed the connection")
        buf += chunk
    return bytes(buf)


def recv_request(sock):
    """Return (kind, body, fds)."""
    header_len = len(MAGIC) + 1 + 4
    data, ancdata, _flags, _addr = sock.recvmsg(
        header_len, socket.CMSG_SPACE(N_FDS * 4), MSG_CLOEXEC)
    fds = []
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
            usable = len(cdata) - len(cdata) % 4
            fds += received_fds(list(struct.unpack(f"<{usable // 4}i", cdata[:usable])))
    if not data:
        raise EOFError("client closed the connection")
    data += recv_exact(sock, header_len - len(data))
    if data[:3] != MAGIC:
        raise ValueError("bad magic")
    kind = data[3:4]
    (length,) = struct.unpack("<I", data[4:8])
    return kind, recv_exact(sock, length), fds


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def u32(self):
        (v,) = struct.unpack_from("<I", self.data, self.pos)
        self.pos += 4
        return v

    def u64(self):
        (v,) = struct.unpack_from("<Q", self.data, self.pos)
        self.pos += 8
        return v

    def blob(self):
        n = self.u32()
        v = self.data[self.pos:self.pos + n]
        if len(v) != n:
            raise ValueError("truncated request")
        self.pos += n
        return v

    def blobs(self):
        return [self.blob() for _ in range(self.u32())]


class Request:
    """Body of a run request, in the order the client writes it."""

    def __init__(self, body):
        r = Reader(body)
        self.argv = r.blobs()
        self.env = {}
        for entry in r.blobs():
            key, sep, value = entry.partition(b"=")
            if sep:
                self.env[os.fsdecode(key)] = os.fsdecode(value)
        self.umask = r.u32()
        self.ignored_signals = r.u64()
        self.groups = [r.u32() for _ in range(r.u32())]


# --- daemon state ----------------------------------------------------------

class State:
    def __init__(self, tool, script, sock_path, lock_fd=None, module=None):
        self.lock_fd = lock_fd
        self.origin = "hand"  # which client command started us, for the log
        self.bound_ino = None
        self.tool = tool
        self.script = script  # with --module, the file `python -m` runs, once found
        self.module = module
        self.cwd_first = False  # `python -m` puts the client's cwd first on sys.path
        self.top_names = frozenset()  # top-level modules a file in that cwd could shadow
        self.sock_path = sock_path
        self.disabled = None  # reason string when the fast path is off
        self.load_failed_at = None
        # As the client that started us had it: compared with each client's.
        # What the interpreter set at startup, as natively for the tool.
        self.start_env, self.interpreter_env = launch_environ()
        self.pre_import_env = {}
        self.import_env_changed = {}
        self.import_env_deleted = set()
        self.import_output = LoadOutput()
        self.tool_signals = {}  # handlers modules set as they loaded, for the children
        self.daemon_signals = {}  # the daemon's own, once it serves
        self.fingerprint_paths = []
        self.fingerprint_set = set()
        self.watch = None  # FileWatch over the module files
        self.fingerprint = ()
        self.preload_s = 0.0
        self.levels = preload_levels(os.environ.get(PRELOAD_ENV, DEFAULT_LEVELS))
        self.import_env_read = set()  # keys module-level code read: frozen in the daemon
        self.tty = None  # TtyStandIn: the starting client's terminals, during imports
        self.import_tty_read = {}  # fd -> whether a terminal, as module-level code found it
        self.start_cwd = None
        self.start_cwd_fd = None  # the starting client's cwd: module-level code runs there
        self.start_cwd_id = None
        self.import_cwd_read = False  # module-level code asked for the cwd
        self.import_cwd_files = {}  # relative path it read -> as it was, there
        self.import_dirs = set()  # paths it only found to be directories
        self.learned = []    # level 2: modules imported because children did
        self.learned_paths = []  # sys.path entries the tool added itself, to import them with
        self.pending_origins = {}  # module -> the file a child imported it from
        self.blacklist = {}  # module -> why it is never preloaded
        self.skip = {}  # level 1: module -> why a fresh daemon must not import it
        self.learning_left = 0  # modules apply_learned has still to vet
        self.pending = {}    # ordered set: learned from children, not yet vetted
        self.pending_files = {}  # level 3: data files children loaded
        self.memo = None     # level 3: BotocoreMemo, once botocore is imported
        self.gen = 0         # bumped whenever the preloaded state changes
        self.cache_path = None
        self.restart = None  # reason to exit before serving


# A PyInstaller bundle (aws v2), started by speedrunner_pyi: the tool's script, from its archive.
BUNDLE = getattr(sys, "_speedrunner_pyi", None)  # (name, code object)


def preload_levels(text):
    return {int(x) for x in text.split(",") if x.strip() in ("1", "2", "3")}


def startup_env(env):
    return {k: v for k, v in env.items()
            if k.startswith(STARTUP_ENV_PREFIX) or k in STARTUP_ENV_KEYS}


def script_imports(script):
    """Module names imported at the top level of the tool's script."""
    if BUNDLE:
        import dis
        return [i.argval for i in dis.get_instructions(BUNDLE[1]) if i.opname == "IMPORT_NAME"]
    with open(script, "rb") as f:
        tree = ast.parse(f.read(), script)
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return names


def module_main(name):
    """The file `python -m name` runs. Found as runpy does natively, which
    imports its parent packages, and the package itself to run its __main__."""
    spec = importlib.util.find_spec(name)
    if spec is not None and spec.submodule_search_locations is not None:
        importlib.import_module(name)
        spec = importlib.util.find_spec(f"{name}.__main__")
    if spec is None or not spec.has_location or not spec.origin:
        raise ImportError(f"No runnable module named {name}")
    return spec.origin


def module_top_names():
    return frozenset(name for name, module in list(sys.modules.items())
                     if "." not in name and isinstance(getattr(module, "__file__", None), str))


IMPORT_SUFFIXES = tuple(importlib.machinery.all_suffixes())


def shadowed(state, cwd_fd):
    """A preloaded module that `python -m`, with the cwd first on sys.path,
    would import from a file in the cwd instead: its name, or None."""
    try:
        cwd = dir_path(cwd_fd)
        entries = os.listdir(cwd)
    except OSError:
        return None  # natively unreadable too: nothing found there
    for entry in entries:
        stem, dot, rest = entry.partition(".")
        if stem not in state.top_names:
            continue
        if dot:
            if "." + rest in IMPORT_SUFFIXES:
                return stem
        elif any(os.path.isfile(os.path.join(cwd, entry, "__init__" + s)) for s in IMPORT_SUFFIXES):
            return stem
    return None


PTY_MARK = re.compile(rb"\0speedrunner: end of load \d+\.\d+\0")
PTY_MARK_WAIT_S = float(os.environ.get("SPEEDRUNNER_PTY_WAIT", 2.0))
PTY_MARKS = itertools.count()


def new_pty_mark():
    """Each its own: one left in the pty must not end a later read."""
    return b"\0speedrunner: end of load %d.%d\0" % (os.getpid(), next(PTY_MARKS))


class OutputLost(Exception):
    """What a load printed could not be read to its end. It is printed on every
    run, so without it nothing can be served."""


class NotedWrites(io.FileIO):
    """Under sys.stdout and sys.stderr while a load is captured: notes what
    reaches each fd, in order. Each fd has a sink of its own, which says
    nothing of the order between the two."""
    current = None

    def write(self, data):
        n = super().write(data)
        if n and NotedWrites.current is not None:
            NotedWrites.current.append((self.fileno(), bytes(memoryview(data).cast("B")[:n])))
        return n


class LoadOutput:
    """What a load printed: parts, (fd, bytes) in the order they were written,
    and, per fd, what was still in the stream's buffer as the load ended,
    which natively comes out later, with what the run prints."""

    def __init__(self, whole=None, writes=(), pending=None, stdout_tty=False):
        self.whole = whole or {1: b"", 2: b""}
        self.pending = pending or {1: b"", 2: b""}
        self.stdout_tty = stdout_tty
        # What did not go through the streams (os.write, a subprocess, C) was
        # not noted: it comes before the noted write that follows it on its fd.
        # Each fd's bytes are the sink's, whatever was noted.
        runs, at = [], {1: 0, 2: 0}  # (fd, its chunks in a row)
        end = {fd: len(self.whole[fd]) - len(self.pending[fd]) for fd in (1, 2)}

        def add(fd, upto):
            if upto > at[fd]:
                if not runs or runs[-1][0] != fd:
                    runs.append((fd, []))
                runs[-1][1].append(self.whole[fd][at[fd]:upto])
                at[fd] = upto

        for fd, data in writes:
            found = self.whole[fd].find(data, at[fd], end[fd])
            if found >= 0:
                add(fd, found + len(data))
        for fd in (1, 2):
            add(fd, end[fd])
        self.parts = [(fd, b"".join(chunks)) for fd, chunks in runs]

    def __bool__(self):
        return any(self.whole.values())

    def unknown_for(self, stdout, stderr):
        """Why replay() cannot tell what a client with these two natively gets,
        or None. stdout is line-buffered on a terminal only (not with python
        -u, or PYTHONUNBUFFERED): on one file with stderr, what it prints
        falls elsewhere among stderr's; replaced by a stream of the tool's
        own, it keeps in its buffer, or not, what came before."""
        replaced = sys.stdout is not STD_STREAMS[1]
        if _os_isatty(stdout) != self.stdout_tty and self.whole[1] and not STD_STREAMS[1].sr_unbuffered:
            if replaced:
                return "import-time terminal state differs: fd 1, and the load printed on it, then replaced it"
            if self.whole[2] and os.path.sameopenfile(stdout, stderr):
                return "import-time terminal state differs: fd 1, and the load printed on both streams"
        if replaced and self.pending[1] and not isinstance(getattr(sys.stdout, "buffer", None), io.BufferedWriter):
            return "the load left output in a stream of its own"
        return None

    def replay(self):
        # With stdout set by the load itself, the terminal changes nothing:
        # reconfigure() flushed what came before.
        stdout_tty = self.stdout_tty if stdout_set_by_load() else _os_isatty(1)
        for fd, data in self.parts:
            # Line by line on the terminal of the load: natively still in the
            # buffer of a client that has none.
            if fd == 1 and self.stdout_tty and not stdout_tty:
                self.leave_in_buffer(fd, data)
            else:
                write_all(fd, data)
        for fd, data in self.pending.items():
            if fd == 1 and stdout_tty and not self.stdout_tty:
                write_all(fd, data)
            else:
                self.leave_in_buffer(fd, data)

    @staticmethod
    def leave_in_buffer(fd, data):
        buffer = getattr(sys.stdout if fd == 1 else sys.stderr, "buffer", None)
        if data and isinstance(buffer, io.BufferedWriter):
            buffer.write(data)
        else:  # unbuffered, or a stream of the tool's own
            write_all(fd, data)


def capture_fds_during(fn, tty=None):
    """Run fn() with fds 1 and 2 captured; return their LoadOutput.

    Done at fd level so that stream objects created during imports (e.g.
    logging handlers bound to sys.stderr) stay the real ones. On the fds a
    TtyStandIn covers, a pty stands in, so that code checking for a
    terminal finds what the client that started us has.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    for fd in (1, 2):
        if tty is not None and tty.covers(fd):
            settle_pty(tty.master[fd], tty.slave[fd])
    saved = [os.dup(0), os.dup(1), os.dup(2)]
    memfds = []
    sinks = {}
    try:
        for fd in (1, 2):
            if tty is not None and tty.covers(fd):
                sinks[fd] = tty.master[fd]
                os.dup2(tty.slave[fd], fd)
            else:
                sinks[fd] = anon_file("hs-out" if fd == 1 else "hs-err")
                memfds.append(sinks[fd])
                os.dup2(sinks[fd], fd)
        if tty is not None and tty.covers(0):
            os.dup2(tty.slave[0], 0)
        rebind_std_streams(noted=True)
        NotedWrites.current = writes = []
        before_flush = None
        drained = {fd: [] for fd in (1, 2)}
        marks = {fd: new_pty_mark() for fd in (1, 2)}
        ptys = [(fd, sinks[fd]) for fd in (1, 2) if sinks[fd] not in memfds]
        try:
            with DrainingPtys(ptys, drained):
                try:
                    fn()
                finally:  # what is buffered may fill a pty too
                    before_flush = len(writes)
                    sys.stdout.flush()
                    sys.stderr.flush()
                    for fd, _ in ptys:
                        os.write(tty.slave[fd], marks[fd])
        finally:
            NotedWrites.current = None
            for fd in (0, 1, 2):
                os.dup2(saved[fd], fd)
            rebind_std_streams()
        captured = []
        for fd in (1, 2):
            sink = sinks[fd]
            if sink in memfds:
                os.lseek(sink, 0, os.SEEK_SET)
            if sink not in memfds:
                captured.append(read_to_mark(sink, drained[fd], marks[fd]))
                continue
            chunks = []
            for chunk in iter(lambda: os.read(sink, 65536), b""):
                chunks.append(chunk)
            captured.append(b"".join(chunks))
        pending = {fd: b"".join(d for to, d in writes[before_flush:] if to == fd) for fd in (1, 2)}
        whole = dict(zip((1, 2), captured))
        for fd in (1, 2):  # only if it is what came last
            if not whole[fd].endswith(pending[fd]):
                pending[fd] = b""
        return LoadOutput(whole, writes[:before_flush], pending, tty is not None and tty.covers(1))
    finally:
        for fd in saved + memfds:
            os.close(fd)


def settle_pty(master, slave):
    """Nothing left over in a pty stand-in: what a probe wrote and left there, as
    it stopped at a refused module or was killed, is not the next module's."""
    try:
        while os.read(master, 65536):
            pass
    except OSError:  # nothing there for now
        pass
    mark = new_pty_mark()
    os.write(slave, mark)
    try:
        read_to_mark(master, [], mark)
    except OutputLost as exc:  # the next read has a mark of its own
        log(f"settling a pty: {exc}")


def read_to_mark(master, chunks, mark):
    """All that went through a pty stand-in. Its master gets what was written a
    little later (the kernel's flip buffer), later still on a busy machine: what
    comes before our own mark, written last, is all of it. Without that mark we
    cannot know, and a part would be missing from what each run prints."""
    data = b"".join(chunks)
    deadline = time.monotonic() + PTY_MARK_WAIT_S
    while mark not in data:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([master], [], [], left)[0]:
            raise OutputLost(f"what a load printed was not read in {PTY_MARK_WAIT_S} s")
        try:
            chunk = os.read(master, 65536)
        except BlockingIOError:
            continue
        except OSError as exc:
            raise OutputLost(f"what a load printed could not be read: {exc!r}") from None
        if not chunk:
            raise OutputLost("what a load printed could not be read: end of file")
        data += chunk
    return PTY_MARK.sub(b"", data)


class DrainingPtys:
    """A module that prints as it loads writes to a pty stand-in, which blocks
    once full (2 KiB on macOS), with nobody reading: read its master on a timer
    meanwhile, which interrupts the write. No thread: the daemon must fork."""
    INTERVAL_S = 0.01

    def __init__(self, ptys, drained):
        self.ptys, self.drained = ptys, drained
        self.armed = False

    def drain(self, *_):
        for fd, master in self.ptys:
            try:
                while True:
                    self.drained[fd].append(os.read(master, 65536))
            except OSError:  # nothing there for now
                pass

    def __enter__(self):
        # Not over a tool's own use of the timer.
        if (self.ptys and signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
                and signal.getitimer(signal.ITIMER_REAL)[0] == 0):
            self.handler = self.drain
            signal.signal(signal.SIGALRM, self.handler)
            signal.setitimer(signal.ITIMER_REAL, self.INTERVAL_S, self.INTERVAL_S)
            self.armed = True
        return self

    def __exit__(self, *exc):
        if self.armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if signal.getsignal(signal.SIGALRM) == self.handler:
                signal.signal(signal.SIGALRM, signal.SIG_DFL)


class TtyStandIn:
    """One pty per fd of the mask, raw (output bytes unchanged), with the
    client's terminal size. The slave stays blocking, as a terminal is
    (ansible refuses to start otherwise): see DrainingPtys."""

    def __init__(self, mask, rows, cols):
        self.mask = mask
        self.master, self.slave = {}, {}
        for fd in (0, 1, 2):
            if mask & (1 << fd):
                master, slave = os.openpty()
                attrs = termios.tcgetattr(slave)
                attrs[1] &= ~termios.OPOST  # oflag: no \n -> \r\n
                attrs[3] &= ~(termios.ECHO | termios.ICANON)
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                if rows and cols:
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                os.set_blocking(master, False)  # drained after each import
                self.master[fd], self.slave[fd] = master, slave

    def covers(self, fd):
        return fd in self.slave

    def close(self):
        for fd in list(self.master.values()) + list(self.slave.values()):
            os.close(fd)
        self.master, self.slave = {}, {}


class TtyReads:
    """Records whether fds 0-2 were found to be terminals while active, e.g.
    by module-level code (httpie's Environment, ansible's display), which
    keeps the answer for every later run."""

    current = None

    def __init__(self):
        self.seen = {}

    def __enter__(self):
        TtyReads.current = self
        return self

    def __exit__(self, *exc):
        TtyReads.current = None

    @staticmethod
    def note(fd, result):
        if TtyReads.current is not None and fd in (0, 1, 2):
            TtyReads.current.seen.setdefault(fd, result)
        return result


_os_isatty = os.isatty


def _isatty(fd):
    return TtyReads.note(fd, _os_isatty(fd))


PLAIN_LINE_BUFFERING = io.TextIOWrapper.line_buffering.__get__  # noted by no TtyReads


class TrackedStream(io.TextIOWrapper):
    """sys.stdin, stdout and stderr: the streams CPython makes, whose
    isatty() TtyReads sees. A subclass, made before any import, so that
    every reference to them and isinstance() checks stay as natively.

    What the tool sets with reconfigure() as it loads is kept: the streams
    are made again for each call. (Encoding, errors and write_through can be
    read back from the stream; these two cannot, or not who set them.)"""
    sr_line = None  # line_buffering, if the tool set it
    sr_newline = "\n"
    sr_unbuffered = False  # python -u, or PYTHONUNBUFFERED

    def isatty(self):
        return TtyReads.note(self.sr_fd, super().isatty())

    @property
    def line_buffering(self):
        # On stdin and stdout it says whether they are terminals.
        if self.sr_fd != 2 and self.sr_line is None and not self.sr_unbuffered:
            TtyReads.note(self.sr_fd, _os_isatty(self.sr_fd))
        return super().line_buffering

    def reconfigure(self, **settings):
        super().reconfigure(**settings)
        if settings.get("line_buffering") is not None:
            self.sr_line = super().line_buffering
        if "newline" in settings:
            self.sr_newline = settings["newline"]

    def line_for_fd(self):
        """The line_buffering a native start gives stdin and stdout, for what
        their fd is now, unless the tool set its own."""
        if self.sr_line is not None:
            return self.sr_line
        return not self.sr_unbuffered and _os_isatty(self.sr_fd)

    def follow_fd(self):
        try:
            line = self.line_for_fd()
            if PLAIN_LINE_BUFFERING(self) != line:
                super().reconfigure(line_buffering=line)
        except ValueError:  # the tool closed or detached it
            pass

    def __reduce_ex__(self, protocol):
        # As dill treats CPython's (pylint -j): the stream of the same name
        # where it is unpickled, where this class does not exist.
        return eval, (f"__import__('sys').{('stdin', 'stdout', 'stderr')[self.sr_fd]}",)


STD_STREAMS = {}  # fd -> its TrackedStream, whatever the tool puts in sys


def stdout_set_by_load():
    """Whether the tool's load chose how stdout is buffered."""
    return sys.stdout is not STD_STREAMS[1] or STD_STREAMS[1].sr_line is not None


def std_stream_settings():
    """To tell whether an import changed the standard streams."""
    return [(id(getattr(sys, name)), id(getattr(sys, f"__{name}__"))) for name in ("stdin", "stdout", "stderr")] + [
        (s.sr_line, s.sr_newline, s.write_through, s.encoding, s.errors) for s in STD_STREAMS.values()]


def note_opened_streams(tty, seen):
    """open(1, "w") line-buffers its stream on a terminal, and does not say
    whether that is why, or buffering=1: as if the load had asked."""
    for name, fd in (("stdout", 1), ("stderr", 2)):
        stream = getattr(sys, name)
        if isinstance(stream, io.TextIOWrapper) and not isinstance(stream, TrackedStream) and "mode" in vars(stream):
            was = tty is not None and tty.covers(fd)
            if stream.line_buffering == was:
                seen.setdefault(fd, was)


def rebind_std_streams(noted=False):
    """After fds 0-2 changed what they point to: give the standard streams
    fresh buffers, made as CPython makes them, for what the fds are now. A
    TextIOWrapper learns at creation whether its fd is seekable, and
    reconfigure() relies on it (ansible's fails on a terminal otherwise).
    The stream objects themselves stay, as anything may hold them.

    noted, for a load: through NotedWrites, and stdout line-buffered if it is
    a terminal, as natively, not as the daemon's own."""
    for name, fd in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        stream = getattr(sys, name)
        if not isinstance(stream, TrackedStream):
            continue
        if fd:
            stream.flush()
        unbuffered = isinstance(stream.buffer, io.RawIOBase)  # python -u, or PYTHONUNBUFFERED
        line = PLAIN_LINE_BUFFERING(stream)
        if noted and fd:
            raw = NotedWrites(fd, "wb", closefd=False)
            size = getattr(raw, "_blksize", 0)
            buffer = raw if unbuffered else io.BufferedWriter(raw, size if size > 1 else io.DEFAULT_BUFFER_SIZE)
            if fd == 1:
                line = stream.line_for_fd()
        else:
            buffer = io.open(fd, "rb" if fd == 0 else "wb", buffering=0 if unbuffered else -1, closefd=False)
        (buffer if unbuffered else buffer.raw).name = f"<{name}>"  # as CPython names them
        stream.__init__(buffer, encoding=stream.encoding, errors=stream.errors, newline=stream.sr_newline,
                        line_buffering=line, write_through=stream.write_through)


def track_std_streams():
    os.isatty = _isatty
    for name, fd in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        old = getattr(sys, name)
        if type(old) is not io.TextIOWrapper:
            continue
        mode, line, through = getattr(old, "mode", None), old.line_buffering, old.write_through
        encoding, errors = old.encoding, old.errors
        new = TrackedStream(old.detach(), encoding=encoding, errors=errors, newline="\n",
                            line_buffering=line, write_through=through)
        new.sr_fd = fd
        new.sr_unbuffered = through
        STD_STREAMS[fd] = new
        if mode is not None:
            new.mode = mode
        setattr(sys, name, new)
        if getattr(sys, f"__{name}__") is old:
            setattr(sys, f"__{name}__", new)


def fingerprint_paths(script):
    paths = [p for p in (script, sys.executable) if p]
    for entry in sys.path:
        if entry and os.path.isdir(entry):
            paths.append(entry)
            try:
                names = os.listdir(entry)
            except OSError:
                continue
            for name in sorted(names):
                if name.endswith(".dist-info"):
                    paths.append(os.path.join(entry, name, "RECORD"))
    return paths


def module_files():
    """Source or extension file of every loaded module: an in-place edit or
    upgrade of any of them makes the preloaded state stale."""
    files = []
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        # In a bundle most are in the executable, which the fingerprint covers: no such file.
        if isinstance(path, str) and not (BUNDLE and not os.path.exists(path)):
            files.append(path)
    return files


class FileWatch:
    """inotify on the module files the preloaded state was built from.

    Checking hundreds of stats per request would cost over a millisecond
    (601 files for aws: 1.4 ms). The kernel queues the event during the
    write itself, and nobody ever reads the queue: a pending event, seen
    by a single select(), means stale, for every child and the parent.
    """
    MASK = 0x2 | 0x4 | 0x400 | 0x800  # MODIFY, ATTRIB, DELETE_SELF, MOVE_SELF

    def __init__(self):
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)

    def add(self, path):
        """False when the file cannot be watched (e.g. out of watches)."""
        return self.fd >= 0 and self.libc.inotify_add_watch(
            self.fd, os.fsencode(path), self.MASK) >= 0

    def fired(self):
        return self.fd >= 0 and bool(select.select([self.fd], [], [], 0)[0])


class KqueueWatch:
    """macOS: kqueue on the module files, as inotify on Linux, but a fd per
    file (O_EVTONLY), and in the parent only: a forked child does not
    inherit the queue. The parent answers each child's accept (A) with its
    verdict, F(resh) or S(tale), after reading the queue; the kernel queues
    the event during the write itself. A child that gets no verdict in time
    (the parent busy learning, or gone) stats the files instead.

    The parent raises its open-file limit for these; each spare closes them
    and puts the limit back before accepting: the tool sees ours as natively."""
    # Not NOTE_ATTRIB: an extension module gets one each time another
    # process loads it, unchanged. A write, a replaced file still show.
    FLAGS = ("KQ_NOTE_DELETE", "KQ_NOTE_WRITE", "KQ_NOTE_EXTEND", "KQ_NOTE_RENAME",
             "KQ_NOTE_REVOKE")  # names: Linux's select has none
    VERDICT_WAIT_S = 0.02

    def __init__(self):
        import resource  # here: Linux's daemon keeps the modules it had
        self.kq = select.kqueue()
        self.fd = self.kq.fileno()
        self.flags = 0
        for name in self.FLAGS:
            self.flags |= getattr(select, name)
        self.fds, self.paths, self.keys = [], [], []
        self.seen = False
        self.limit = resource.getrlimit(resource.RLIMIT_NOFILE)
        soft, hard = self.limit
        want = min(hard if hard != resource.RLIM_INFINITY else 10240, 10240)
        if soft != resource.RLIM_INFINITY and soft < want:
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            except (OSError, ValueError):
                pass

    def add(self, path):
        """False when the file cannot be watched (e.g. out of fds)."""
        try:
            fd = os.open(path, getattr(os, "O_EVTONLY", 0x8000) | os.O_CLOEXEC)
        except OSError:
            return False
        try:
            self.kq.control([select.kevent(fd, select.KQ_FILTER_VNODE,
                                           select.KQ_EV_ADD | select.KQ_EV_CLEAR, self.flags)], 0, 0)
        except OSError:
            os.close(fd)
            return False
        self.fds.append(fd)
        self.paths.append(path)
        self.keys += compute_fingerprint([path])  # after the watch: no change unseen
        return True

    def fired(self):
        if os.getpid() == PARENT_PID:
            if not self.seen:
                self.seen = bool(self.kq.control(None, 64, 0))
            return self.seen
        verdict = CHILD.get("verdict")
        if verdict is None:
            verdict = CHILD["verdict"] = read_verdict(CHILD["ctl"], self.VERDICT_WAIT_S)
        if verdict is None:
            return compute_fingerprint(self.paths) != tuple(self.keys)
        return verdict == b"S"

    def drop(self):
        """In a spare: the files' fds and the limit are the parent's business."""
        import resource
        for fd in self.fds:
            os.close(fd)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, self.limit)
        except (OSError, ValueError):
            pass


def read_verdict(ctl, timeout):
    """The parent's F or S, skipping a Q sent to us as a spare just before
    we accepted; None if none comes in time."""
    if ctl is None:
        return None
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([ctl], [], [], left)[0]:
                return None
            byte = ctl.recv(1)
            if byte in (b"F", b"S"):
                return byte
            if not byte:
                return None
    except OSError:
        return None


def extend_fingerprint(state, paths, watch=False):
    """Cover files not covered yet, as they are now (just imported): by
    inotify (kqueue on macOS) when watch is set and that works, by stat otherwise."""
    new = [p for p in dict.fromkeys(paths) if p not in state.fingerprint_set]
    state.fingerprint_set.update(new)
    if watch:
        if state.watch is None:
            state.watch = KqueueWatch() if MACOS else FileWatch()
        new = [p for p in new if not state.watch.add(p)]
    state.fingerprint_paths += new
    state.fingerprint += compute_fingerprint(new)


def is_stale(state):
    return ((state.watch is not None and state.watch.fired())
            or compute_fingerprint(state.fingerprint_paths) != state.fingerprint
            or not all(os.path.isdir(p) for p in state.import_dirs))


def compute_fingerprint(paths):
    out = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev))
        except OSError:
            out.append(None)
    return tuple(out)


def sizes_environ(frame):
    """Whether os.environ is read, from `frame` up, by pre-commit's xargs
    measuring the environment's size as it loads: each child measures it
    again (apply_request), so no value read there is kept."""
    for _ in range(3):
        if frame is None:
            return False
        if frame.f_code.co_name == "_environ_size" and frame.f_globals.get("__name__") == "pre_commit.xargs":
            return True
        frame = frame.f_back
    return False


class EnvReads:
    """Records the os.environ keys read while active, e.g. by module-level code."""

    def __init__(self):
        self.keys = set()

    def __enter__(self):
        original = self.original = os._Environ.__getitem__
        keys = self.keys

        def getitem(env, key):
            # A key of the wrong type raises TypeError natively: not a read.
            if sizes_environ(sys._getframe(1)):
                pass
            elif env is os.environ and isinstance(key, str):
                keys.add(key)
            elif env is getattr(os, "environb", None) and isinstance(key, bytes):
                keys.add(os.fsdecode(key))
            return original(env, key)

        os._Environ.__getitem__ = getitem
        return self

    def __exit__(self, *exc):
        os._Environ.__getitem__ = self.original


LOCK_AT_LOAD = "takes a file lock at load"
SET_LOCK = {getattr(fcntl, name) for name in ("F_SETLK", "F_SETLKW", "F_OFD_SETLK", "F_OFD_SETLKW")
            if hasattr(fcntl, name)}


class FileReads:
    """Records what module-level code reads of the filesystem while active:
    it keeps what it found, in the daemon, for every client.

    Opens and listings by the audit hook, which sees them however they are
    called; what the os.path functions ask by wrapping os.stat, which has no
    audit event. Importing itself goes through neither: the import system
    keeps its own posix.stat, and its files are the modules', already covered.
    """
    active = None
    daemon_exiting = False  # past serve(): see audit
    loading = False  # module-level code runs, here or in a probe
    lock_seen = False  # also when the module swallowed what the hook raised
    # Made as modules loaded, see keep_load_state. path -> (kind, mode), in that order.
    load_state = {}
    guards = {}  # what keep_load_state replaced -> what it replaced it with
    LOCKS = {"fcntl.flock": lambda args: not args[1] & fcntl.LOCK_UN,
             "fcntl.lockf": lambda args: not args[1] & fcntl.LOCK_UN,
             "fcntl.fcntl": lambda args: args[1] in SET_LOCK}
    NOT_INPUTS = ("/proc/", "/sys/", "/dev/")
    COMPILED = (".pyc", ".so", ".pyd", ".dylib")
    TEMP_ROOTS = {"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp",
                  os.environ.get("TMPDIR", "/tmp").rstrip("/")}
    # Adapters. multiprocessing and rich keep it, and each child sets it again
    # (apply_request). tempfile only falls back on it, when no temporary
    # directory is usable. ansible looks for its config under it: that is
    # compared in each client's cwd, and without a config nothing it keeps
    # depends on it.
    CWD_NOT_KEPT = ("multiprocessing.process", "rich", "pip._vendor.rich", "tempfile",
                    "ansible.config.manager", "ansible.utils.path")
    # And of these, which give it to nobody: another module reading under the cwd
    # did not get the path from them, so it did not read through the cwd. Not ansible's,
    # whose unfrackpath returns paths built on it, which other modules then read.
    CWD_KEPT_TO_ITSELF = ("multiprocessing.process", "rich", "pip._vendor.rich", "tempfile")

    def __init__(self, state):
        self.state = state
        self.files = set()    # absolute: must stay as they are, for everyone
        self.listed = set()   # absolute directories whose entries were read
        self.probed = set()   # absolute paths only stat-ed: a directory's mtime is no read
        self.relative = set()  # as given: resolved in each client's cwd
        self.cwd_read = False
        self.cwd_asked = False  # by one that may pass it on: what is then read under it is relative

    @staticmethod
    def audit(event, args):
        if FileReads.daemon_exiting and event == "open" and args[2] is not None and args[2] & WRITING:
            # The atexit handlers of the tool's modules, as the daemon exits, are
            # for what they made as they loaded, which they remove. One that saves
            # what it loaded would overwrite what the runs saved.
            raise PermissionError(f"the daemon writes nothing as it exits: {args[0]}")
        if FileReads.loading and event in FileReads.LOCKS and FileReads.LOCKS[event](args):
            # Raising stops the call: the daemon never holds it, which would
            # refuse every other run, and every child would share it.
            FileReads.lock_seen = True
            raise Refused(LOCK_AT_LOAD)
        if FileReads.loading and event in LOAD_STATE_EVENTS:
            note_load_state(event, args)
        reads = FileReads.active
        if reads is None:
            return
        if event == "open":
            if args[2] is None or not args[2] & (os.O_WRONLY | os.O_TRUNC | os.O_EXCL):
                reads.note(args[0], reads.files)
        elif event in ("os.listdir", "os.scandir"):
            reads.note(args[0] if args[0] is not None else ".", reads.listed)

    def note(self, path, into):
        try:
            path = os.fsdecode(path)  # a fd has no path to go back to: TypeError
        except TypeError:
            return
        if path.endswith(self.COMPILED) or "/__pycache__/" in path:
            return
        # Its entries change all the time, and no tool's output depends on them.
        if into is self.listed and path.rstrip("/") in self.TEMP_ROOTS:
            return
        if not os.path.isabs(path):
            self.relative.add(path)
        elif not path.startswith(self.NOT_INPUTS):
            into.add(path)

    def stat_wrapper(self, original):
        # May stay bound in a module that took `from os import stat`.
        def stat(path, *args, **kwargs):
            if FileReads.active is self and kwargs.get("dir_fd") is None:
                self.note(path, self.probed)
            return original(path, *args, **kwargs)
        return stat

    def getcwd_wrapper(self, original):
        def getcwd():
            if FileReads.active is self:
                asker = sys._getframe(1).f_globals.get("__name__")
                if asker not in self.CWD_KEPT_TO_ITSELF:
                    self.cwd_asked = True
                if asker not in self.CWD_NOT_KEPT:
                    self.cwd_read = True
            return original()
        return getcwd

    def __enter__(self):
        self.modules_before = len(sys.modules)
        self.state_before = set(FileReads.load_state)
        self.saved = {name: getattr(os, name) for name in ("stat", "lstat", "access", "getcwd", "getcwdb")}
        for name in ("stat", "lstat", "access"):
            setattr(os, name, self.stat_wrapper(self.saved[name]))
        for name in ("getcwd", "getcwdb"):
            setattr(os, name, self.getcwd_wrapper(self.saved[name]))
        self.atexit_register = atexit.register
        atexit.register = register_for_the_daemon
        FileReads.loading = True
        # Natively module-level code runs in the client's directory.
        if self.state.start_cwd_fd is not None:
            os.fchdir(self.state.start_cwd_fd)
        FileReads.active = self
        return self

    def __exit__(self, *exc):
        FileReads.active = None
        FileReads.loading = False
        atexit.register = self.atexit_register
        if self.state.start_cwd_fd is not None:
            os.fchdir(RUNTIME_DIR_FD)
        ours = {id(getattr(os, name)): original for name, original in self.saved.items()}
        for name, original in self.saved.items():
            setattr(os, name, original)
        # `from os import stat` took the wrapper: no frame of ours in a traceback.
        new_modules = list(sys.modules.values())[self.modules_before:]
        for module in new_modules:
            namespace = getattr(module, "__dict__", None)
            for key, value in list(namespace.items()) if isinstance(namespace, dict) else ():
                if id(value) in ours:
                    namespace[key] = ours[id(value)]
        # Gone again before this load ended. Not what an earlier load made, which
        # a command may have removed by now, and the next call makes again.
        for path in set(FileReads.load_state) - self.state_before:
            if not os.path.lexists(path):
                del FileReads.load_state[path]
        guard_removals(new_modules)


# What such state may be, and the audit events that make it.
TEMP_DIR, TEMP_FILE, OWN_DIR = "temp dir", "temp file", "own dir"
LOAD_STATE_EVENTS = ("tempfile.mkdtemp", "tempfile.mkstemp", "os.mkdir")


def note_load_state(event, args):
    path = args[0]
    if event == "os.mkdir":
        # Before the call: only one that is not there is made here.
        if args[2] != -1 or not isinstance(path, (str, bytes, os.PathLike)):
            return
        try:
            posix.lstat(path)
            return
        except OSError:
            pass
    path = os.fsdecode(path)
    if not os.path.isabs(path):
        return  # where each run would make it
    if event == "tempfile.mkdtemp":
        FileReads.load_state[path] = (TEMP_DIR, 0o700)
    elif event == "tempfile.mkstemp":
        FileReads.load_state[path] = (TEMP_FILE, 0o600)
    else:
        FileReads.load_state[path] = (OWN_DIR, args[1])


def spared(path):
    """In a child, whether this removal is the daemon's to do: a directory
    tempfile made, always, since others may be using it; once atexit reached what
    was registered as modules loaded, all that was made then and what is in it. A
    command may remove the rest (`tool cache clear`)."""
    if CHILD["conn"] is None or not isinstance(path, (str, os.PathLike)):
        return False
    path = os.path.abspath(os.fspath(path))
    state = FileReads.load_state
    if state.get(path, (None,))[0] == TEMP_DIR:
        return True
    return CHILD.get("load_exit", False) and (path in state or any(path.startswith(f"{p}/") for p in state))


WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def only_in_the_daemon(func, *args, **kwargs):
    if CHILD["conn"] is None:
        func(*args, **kwargs)


ATEXIT_REGISTER = atexit.register


def register_for_the_daemon(func, *args, **kwargs):
    """atexit.register while modules load: `atexit.register(shutil.rmtree, path)`
    holds the function, out of reach of guard_removals."""
    if (args and isinstance(args[0], (str, os.PathLike))
            and os.path.abspath(os.fspath(args[0])) in FileReads.load_state):
        ATEXIT_REGISTER(only_in_the_daemon, func, *args, **kwargs)
    else:
        ATEXIT_REGISTER(func, *args, **kwargs)
    return func


def keep_load_state():
    """In a child: a temporary directory or file, or a directory of the tool's
    own, made as modules loaded is the daemon's, whose atexit handlers remove it as
    it exits. Natively each process has its own; here its path is kept in the
    tool's state, so all children share it, and the first to leave would take it
    away from the others. (ansible's DEFAULT_LOCAL_TMP.) Made again if gone: a
    temp cleaner, or a command."""
    if not FileReads.load_state:
        return
    for path, (kind, mode) in FileReads.load_state.items():
        try:
            if kind == TEMP_FILE:
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_CLOEXEC, mode))
            else:
                os.makedirs(path, mode=mode, exist_ok=True)
        except OSError:
            pass
    # Runs after the handlers registered from now on, before those registered
    # as modules loaded (LIFO).
    ATEXIT_REGISTER(CHILD.__setitem__, "load_exit", True)


def guard_removals(new_modules):
    """Once a module has made such state: shutil.rmtree, os.unlink, os.remove and
    os.rmdir leave it alone in a child, under every name they go by (tempfile's own
    `_rmtree` up to 3.11, a tool's `from shutil import rmtree`)."""
    if not FileReads.load_state:
        return
    if not FileReads.guards:
        import shutil

        def guarded(real):
            def guard(path, *args, **kwargs):
                if kwargs.get("dir_fd") is not None or not spared(path):
                    return real(path, *args, **kwargs)
            guard.__name__ = real.__name__
            guard.avoids_symlink_attacks = getattr(real, "avoids_symlink_attacks", False)
            return guard

        for owner, name in ((shutil, "rmtree"), (os, "unlink"), (os, "remove"), (os, "rmdir")):
            real = getattr(owner, name)
            FileReads.guards[real] = guarded(real)
            if real in os.supports_dir_fd:
                os.supports_dir_fd.add(FileReads.guards[real])
        new_modules = list(sys.modules.values())
    for module in new_modules:
        namespace = getattr(module, "__dict__", None)
        for key, value in list(namespace.items()) if isinstance(namespace, dict) else ():
            # Not everything in a namespace can be hashed.
            if isinstance(value, (types.FunctionType, types.BuiltinFunctionType)) and value in FileReads.guards:
                namespace[key] = FileReads.guards[value]


def remove_load_state():
    """In a probe, which leaves without running atexit handlers. A name of the
    tool's own may be in use by now: only if nothing was put in it."""
    for path, (kind, _) in reversed(list(FileReads.load_state.items())):
        try:
            if kind == TEMP_DIR:
                sys.modules["shutil"].rmtree(path, ignore_errors=True)
            elif kind == TEMP_FILE:
                os.unlink(path)
            else:
                os.rmdir(path)
        except OSError:
            pass


def keep_file_reads(state, reads):
    """Cover what `reads` saw, as it is now. The cache's name does not depend
    on them: a config file that changed keeps what the daemon has learned."""
    # Runs write in a temporary directory: nothing to compare. One of the tool's
    # own may hold its config, and only its being there is the tool's doing.
    temp = {p for p, (kind, _) in FileReads.load_state.items() if kind == TEMP_DIR}
    if temp:
        for found in (reads.files, reads.probed, reads.listed):
            found -= {p for p in found if p in temp or any(p.startswith(d + "/") for d in temp)}
    reads.probed -= FileReads.load_state.keys()
    state.import_cwd_read |= reads.cwd_read
    if reads.cwd_asked and state.start_cwd not in (None, "/"):
        prefix = state.start_cwd + "/"
        # The tool's own files stay where they are, from any directory: it may be
        # installed under this one, in a venv under the home directory.
        roots = learn_roots(sys.path, state.start_cwd)
        for found in (reads.files, reads.probed, reads.listed):
            under = {p for p in found if p.startswith(prefix) and not in_roots(p, roots)}
            found -= under
            reads.relative |= {p[len(prefix):] for p in under}
    if state.start_cwd_fd is not None:
        for path in reads.relative:
            state.import_cwd_files.setdefault(path, cwd_file_key(path, state.start_cwd_fd))
    dirs = {p for p in reads.files | reads.probed if os.path.isdir(p)}
    extend_fingerprint(state, sorted(reads.listed))  # by stat: a watch would miss new entries
    extend_fingerprint(state, sorted((reads.files | reads.probed) - dirs), watch=True)
    state.import_dirs |= dirs & reads.probed
    extend_fingerprint(state, sorted(dirs - reads.probed))


def cwd_file_key(path, cwd_fd):
    try:
        st = os.stat(path, dir_fd=cwd_fd)
    except OSError:
        return None
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)


def why_cwd_differs(state, cwd_fd):
    """Whether what module-level code read through the cwd would read otherwise
    in this client's. A change where the daemon started is a stale daemon. A
    client elsewhere runs natively; if that directory has gone unused for a
    while, the daemon restarts, and so follows it. The socket's mtime says when
    it was last used: a call in a loop across directories moves nothing."""
    if not (state.import_cwd_read or state.import_cwd_files):
        return None
    st = os.fstat(cwd_fd)
    same = state.start_cwd_id == (st.st_dev, st.st_ino)
    name = os.path.basename(state.sock_path)  # our cwd is its directory
    why = None
    if state.import_cwd_read and not same:
        why = "import-time cwd differs"
    else:
        for path, key in state.import_cwd_files.items():
            if cwd_file_key(path, cwd_fd) != key:
                if same:
                    return f"stale: {path}, read at import, changed"
                why = f"import-time file differs: {path}"
                break
    try:
        if why is None:
            if same:
                os.utime(name)
            return None
        if time.time() - os.stat(name).st_mtime >= FOLLOW_AFTER_S:
            return f"stale: its directory unused, and {why}"
    except OSError:
        pass
    return why


class ArgvProbe(list):
    """sys.argv in the daemon: notes reads of the arguments while active.

    A module that reads them at import would keep the daemon's (none), so it
    is never preloaded. argv[0] is the script, as natively, and is not a read.
    The child updates the list in place, so a reference bound at import (a
    default `args=sys.argv`) sees the client's arguments.
    """
    active = False
    read = False

    def __reduce_ex__(self, protocol):
        # multiprocessing sends sys.argv to a spawned process, where this class
        # does not exist: a list, as natively.
        return list, (list(list.__iter__(self)),)

    def _note(self):
        if self.active:
            self.read = True

    def __getitem__(self, i):
        if self.active:
            # Judged against any client's arguments, not the daemon's none.
            if isinstance(i, slice):
                if any(j != 0 for j in range(*i.indices(1 << 30))):
                    self.read = True
            elif i != 0:
                self.read = True
        return super().__getitem__(i)


def _argv_reader(name):
    method = getattr(list, name)

    def read(self, *args, **kwargs):
        self._note()
        return method(self, *args, **kwargs)
    read.__name__ = name
    return read


for _name in ("__iter__", "__len__", "__contains__", "__reversed__", "__eq__", "__ne__",
              "__add__", "__mul__", "__rmul__", "__repr__", "copy", "index", "count", "pop"):
    setattr(ArgvProbe, _name, _argv_reader(_name))


def reads_argv(fn):
    """Run fn(); return its result and whether it read the arguments."""
    probe = sys.argv if isinstance(sys.argv, ArgvProbe) else None
    if probe is None:
        return fn(), False
    probe.active, probe.read = True, False
    try:
        result = fn()
    finally:
        probe.active = False
    return result, probe.read


# Children would each run it, on what they share: a temporary file made at
# import would be gone for the next call. Imported in the child, it is its own.
FINALIZER_AT_IMPORT = "leaves an object with a finalizer at import"


def threads_running():
    return threading.active_count() != 1 or native_thread_count() != 1


def hold_crt_logging():
    """awscli.logger starts the CRT's logging thread as it loads (init_logging), and a
    daemon with a second thread must not fork. Each child makes the call itself."""
    try:
        import awscrt.io
    except Exception:
        return
    real, held = awscrt.io.init_logging, []

    def init_logging(*args, **kwargs):
        if CHILD["conn"] is None:
            held.append((args, kwargs))
            return None
        return real(*args, **kwargs)

    def release():
        for args, kwargs in held:
            real(*args, **kwargs)
        held.clear()

    awscrt.io.init_logging = init_logging
    CHILD["crt_release"] = release


def preload(state):
    """Level 1: import what the script imports at top level. Level 2: what
    earlier runs imported lazily, from the cache."""
    first = not (BUNDLE or getattr(sys.flags, "safe_path", False) or sys.flags.isolated)
    if BUNDLE:
        hold_crt_logging()
    if state.module:
        if first:
            # Natively the client's cwd, which differs per run: put in each child.
            del sys.path[0]
            state.cwd_first = True
        sys.argv = ArgvProbe(["-m"])  # natively, while the module is found
    else:
        if first:
            # Natively sys.path[0] is the script's directory, not ours.
            sys.path[0] = os.path.dirname(os.path.realpath(state.script))
        sys.argv = ArgvProbe([state.script])

    skip = state.skip = load_skip(state)
    state.pre_import_env = dict(os.environ)

    def do_imports():
        if state.module:
            # Natively done before the module runs: whatever it reads, it
            # reads with any command line, so it cannot be skipped.
            if reads_argv(lambda: setattr(state, "script", module_main(state.module)))[1]:
                raise ImportError(f"{state.module}'s packages read the command line at import")
            if cf_unsafe():
                raise ImportError(f"{state.module}'s packages use CoreFoundation at import")
        names = script_imports(state.script) if 1 in state.levels else []
        freeze_heap()  # what the daemon made itself is not any module's
        for name in [n for n in names if n not in skip]:
            try:
                why = ("reads the command line at import" if reads_argv(lambda: importlib.import_module(name))[1]
                       else LOCK_AT_LOAD if FileReads.lock_seen
                       else "starts a thread at import" if threads_running()
                       else "uses CoreFoundation at import" if cf_unsafe()
                       else FINALIZER_AT_IMPORT if freeze_heap() else None)
            except Refused as exc:
                why = str(exc)
            if why:
                # Already run with the daemon's command line, or a thread
                # or CoreFoundation that forbid forking, or an object each
                # child would finalize, which cannot be undone: skip it from
                # now on, in a fresh daemon. Level 2 still learns what it
                # imports, short of what starts the thread.
                skip[name] = why
                save_skip(state, skip)
                state.restart = f"{name} {why}"
                return

    t0 = time.perf_counter()
    files = None
    try:
        with EnvReads() as reads, TtyReads() as ttys, FileReads(state) as files:
            state.import_output = capture_fds_during(do_imports, state.tty)
        state.import_env_read = reads.keys
        note_opened_streams(state.tty, ttys.seen)
        state.import_tty_read = ttys.seen
    except OutputLost as exc:
        state.restart = str(exc)  # a fresh daemon may read it: natively meanwhile
    except BaseException as exc:  # keep serving for a while, so clients stop respawning us
        state.disabled = f"preload failed: {exc!r}"
        state.load_failed_at = time.monotonic()
        log(state.disabled)
    after = dict(os.environ)
    state.import_env_changed = {k: v for k, v in after.items()
                                if state.pre_import_env.get(k) != v}
    state.import_env_deleted = set(state.pre_import_env) - set(after)

    if threads_running():
        state.disabled = "threads running after preload"
    if state.restart:
        return
    extend_fingerprint(state, fingerprint_paths(state.script))
    extend_fingerprint(state, module_files(), watch=True)
    state.cache_path = cache_file(state)
    if files is not None:
        keep_file_reads(state, files)

    if 2 in state.levels and not state.disabled:
        cached = load_cache(state)
        state.blacklist = {k: v for k, v in (cached.get("blacklist") or {}).items()
                           if isinstance(k, str)}
        learned = [n for n in cached.get("modules") or []
                   if isinstance(n, str) and n not in state.blacklist]
        state.learned_paths = [p for p in cached.get("paths") or []
                               if isinstance(p, str) and os.path.isabs(p)]
        extend_fingerprint(state, [p for p in state.learned_paths if os.path.isdir(p)])
        # Vetted when they were learned: imported directly, but checked again.
        why = import_in_daemon(state, learned)
        if why or len(state.learned) != len(learned):
            save_cache(state)
        state.restart = why
        extend_fingerprint(state, module_files(), watch=True)
    install_memo(state)
    if state.memo is not None:
        state.memo.refresh([p for p in load_cache(state).get("files") or [] if isinstance(p, str)])
    state.top_names = module_top_names()
    state.preload_s = time.perf_counter() - t0


class ExtraPath:
    """sys.path with the entries the tool adds itself in front, for the
    duration of an import: our own sys.path is left as it was."""

    def __init__(self, paths):
        self.paths = paths

    def __enter__(self):
        self.saved = sys.path[:]
        sys.path[:0] = [p for p in self.paths if p not in sys.path]

    def __exit__(self, *exc):
        sys.path[:] = self.saved


def import_in_daemon(state, names):
    """Import vetted modules in the daemon, in order. A module that fails is
    blacklisted. Returns why the daemon must restart, or None."""
    imported = []
    for name in names:
        if name not in sys.modules:
            imported.append(name)
            before, streams = dict(os.environ), std_stream_settings()
            try:
                with (EnvReads() as reads, TtyReads() as ttys, ExtraPath(state.learned_paths),
                      FileReads(state) as files):
                    output, argv_read = reads_argv(
                        lambda: capture_fds_during(lambda: importlib.import_module(name), state.tty))
            except OutputLost as exc:  # cannot be undone, but says nothing of the module
                return f"{name}: {exc}"
            except Refused as exc:
                state.blacklist[name] = str(exc)
                return f"{name} {exc}"
            except Exception as exc:
                state.blacklist[name] = f"import failed in the daemon: {exc!r}"
                continue
            keep_tool_signals(state)
            keep_file_reads(state, files)
            why = (LOCK_AT_LOAD if FileReads.lock_seen
                   else "printed in the daemon" if output
                   else "read the command line in the daemon" if argv_read
                   else "changed the env in the daemon" if dict(os.environ) != before
                   else "changed the standard streams in the daemon" if std_stream_settings() != streams
                   else "started a thread in the daemon" if threads_running()
                   else FINALIZER_AT_IMPORT if freeze_heap()
                   else None)
            if why:  # cannot be undone
                state.blacklist[name] = why
                return f"{name} {why}"
            state.import_env_read |= reads.keys
            for fd, was in ttys.seen.items():
                state.import_tty_read.setdefault(fd, was)
        if name not in state.learned:
            state.learned.append(name)
    if imported and cf_unsafe():
        # Vetted one by one, yet together they did: none of them again.
        for name in imported:
            state.blacklist[name] = "used CoreFoundation in the daemon, with others"
        return f"{len(imported)} modules used CoreFoundation in the daemon"
    return None


class Refused(BaseException):
    """Raised by RefuseImports: a BaseException, so that an optional import
    (`except ImportError`) cannot hide it."""


class RefuseImports:
    """In a probe: importing a module already refused fails at once. The
    module that imports it is refused too, without running the refused one
    again, which would cost as much each time (oci: 470 modules import one
    that reads the command line)."""

    def __init__(self, names):
        self.names = names

    def find_spec(self, name, path=None, target=None):
        if name in self.names:
            raise Refused(f"imports {name}, refused")
        return None


def probe_imports(names, tty=None, paths=(), origins=None, refused=(), each=False):
    """Import names one by one in a throwaway child, with paths in front of
    sys.path; sort them into ok, bad (with the reason) and retry. A module
    found elsewhere than in the child that imported it (origins), or that
    imports one of refused, is bad.

    On macOS, once they are imported, whether CoreFoundation was used
    (cf_unsafe: a fork and a call, too dear for each module): if so, by
    them or by the bad one that ended the probe, or if that one left
    threads, the verdict is cf, all to retry with each, which checks after
    each module."""
    origins = origins or {}
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            signal.set_wakeup_fd(-1)
            os.close(r)
            sys.path[:0] = [p for p in paths if p not in sys.path]
            sys.meta_path.insert(0, RefuseImports(set(refused)))
            FileReads.load_state = {}  # what was made so far is the daemon's
            FileReads.loading = True
            verdict = {"ok": [], "bad": {}, "retry": []}
            freeze_heap()
            step_end = time.monotonic() + PROBE_STEP_S
            for i, name in enumerate(names):
                if verdict["ok"] and time.monotonic() > step_end:
                    verdict["retry"] = names[i:]  # the parent replaces the spare in between
                    break
                if name in sys.modules:
                    verdict["ok"].append(name)  # came with an earlier, clean import
                    continue
                env_before, streams = dict(os.environ), std_stream_settings()
                try:
                    output, argv_read = reads_argv(
                        lambda: capture_fds_during(lambda: importlib.import_module(name), tty))
                    why = (LOCK_AT_LOAD if FileReads.lock_seen
                           else "prints at import" if output  # natively mid-run
                           else "reads the command line at import" if argv_read
                           else "changes the env at import" if dict(os.environ) != env_before
                           else "changes the standard streams at import" if std_stream_settings() != streams
                           else "starts a thread at import" if threads_running()
                           else "found in another file than at run time"
                           if origins.get(name, file_of(name)) != file_of(name)
                           else "uses CoreFoundation at import" if each and cf_unsafe()
                           else FINALIZER_AT_IMPORT if freeze_heap()
                           else None)
                except OutputLost:
                    break  # says nothing of this module: later children bring it back
                except Refused as exc:
                    why = str(exc)
                except BaseException as exc:
                    why = f"import failed: {type(exc).__name__}: {exc}"
                if why:
                    # Whatever it left behind would taint later verdicts: judge
                    # the rest in a fresh probe.
                    verdict["bad"][name] = why
                    verdict["retry"] = names[i + 1:]
                    break
                verdict["ok"].append(name)
            # With threads (a bad one's), the canary itself is unreliable.
            if MACOS and not each and verdict["ok"] and (threads_running() or cf_unsafe()):
                verdict = {"ok": [], "bad": {}, "retry": names, "cf": True}
            write_all(w, json.dumps(verdict).encode())
        finally:
            remove_load_state()
            os._exit(0)
    os.close(w)
    chunks = []
    deadline = time.monotonic() + PROBE_TIMEOUT_S
    while True:
        if not select.select([r], [], [], max(0.0, deadline - time.monotonic()))[0]:
            os.kill(pid, signal.SIGKILL)
            chunks = []
            break
        chunk = os.read(r, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(r)
    os.waitpid(pid, 0)
    try:
        return json.loads(b"".join(chunks))
    except ValueError:
        return {"ok": [], "bad": dict.fromkeys(names, "probe crashed or hung"), "retry": []}


def file_of(name):
    module = sys.modules.get(name)
    path = getattr(module, "__file__", None)
    return path if isinstance(path, str) else None


def stat_key(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)


class BotocoreMemo:
    """Level 3: botocore data files parsed in the daemon, by resolved path.

    Wraps JSONFileLoader._load_file (aws v2's botocore: load_file, which adds
    the .json itself), so AWS_DATA_PATH and the search order stay botocore's. A child takes each entry at most once and only while
    the file's stat matches; otherwise it reads the file as natively. Every
    object it gets is still its own: the parent's copy is never handed out.
    """

    def __init__(self, loaders):
        self.loaders = loaders
        self.plain = not hasattr(loaders.JSONFileLoader, "_load_file")
        self.original = loaders.JSONFileLoader.load_file if self.plain else loaders.JSONFileLoader._load_file
        self.entries = {}  # path -> (stat key, data), least recently used first
        self.size = 0
        self.loaded = []   # in a child: paths botocore loaded during the run
        memo = self

        def _load_file(loader, full_path, open_method):
            return memo.load(full_path, lambda: memo.original(loader, full_path, open_method))

        def load_file(loader, file_path):
            return memo.load(file_path + ".json", lambda: memo.original(loader, file_path))

        if self.plain:
            loaders.JSONFileLoader.load_file = load_file
        else:
            loaders.JSONFileLoader._load_file = _load_file

    def load(self, full_path, read):
        entry = self.entries.pop(full_path, None)
        if entry is not None and stat_key(full_path) == entry[0]:
            self.loaders.logger.debug("Loading JSON file: %s", full_path)  # as natively
            data = entry[1]
        else:
            data = read()
        if data is not None:
            self.loaded.append(full_path)
        return data

    def open_method(self, path):
        for ext, method in sorted(self.loaders._JSON_OPEN_METHODS.items(),
                                  key=lambda kv: -len(kv[0])):
            if path.endswith(ext):
                return method
        return None

    def refresh(self, paths):
        """In the daemon: parse what children loaded, keep the most recent within budget."""
        for path in paths:
            key, entry = stat_key(path), self.entries.pop(path, None)
            if entry is not None and entry[0] == key:
                self.entries[path] = entry  # most recently used
                continue
            if entry is not None:
                self.size -= entry[0][1]
            method = None if self.plain else self.open_method(path)
            if key is None or (method is None and not self.plain) or key[1] > MEMO_BUDGET:
                continue
            try:
                loader = self.loaders.JSONFileLoader()
                data = (self.original(loader, path[:-len(".json")]) if self.plain
                        else self.original(loader, path, method))
            except Exception as exc:
                log(f"level 3: cannot parse {path}: {exc!r}")
                continue
            if data is not None and stat_key(path) == key:
                self.entries[path] = (key, data)
                self.size += key[1]
        while self.size > MEMO_BUDGET:
            path = next(iter(self.entries))
            self.size -= self.entries.pop(path)[0][1]


def install_memo(state):
    if 3 in state.levels and state.memo is None and "botocore.loaders" in sys.modules:
        # awscli aliases its vendored botocore as top-level `botocore`, which
        # the CLI uses; awscli.botocore.* are separate module objects.
        loaders = sys.modules["botocore.loaders"]
        # An adapter that does not recognise what it wraps goes without: a daemon
        # must not die of it.
        kind = getattr(loaders, "JSONFileLoader", None)
        code = getattr(getattr(kind, "load_file", None), "__code__", None)
        if hasattr(kind, "_load_file") or (code and code.co_varnames[:2] == ("self", "file_path")):
            state.memo = BotocoreMemo(loaders)
        else:
            log("level 3: not a botocore this adapter knows")


def cache_file(state):
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    # 2: from 0.4.3, nothing of a project; an earlier cache may hold some.
    key = repr((2, state.script, sys.executable, sys.version, state.fingerprint))
    return os.path.join(base, "speedrunner",
                        f"{state.tool}-{hashlib.sha256(key.encode()).hexdigest()[:16]}.json")


def load_cache(state):
    try:
        with open(state.cache_path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(state):
    data = {"modules": state.learned, "paths": state.learned_paths, "blacklist": state.blacklist,
            "files": list(state.memo.entries) if state.memo is not None else []}
    tmp = f"{state.cache_path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(state.cache_path), mode=0o700, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, state.cache_path)
    except OSError as exc:
        log(f"cannot write {state.cache_path}: {exc!r}")


def skip_file(state):
    """Level-1 imports never to preload. Keyed by the script alone: they are
    known before the import that computes the fingerprint."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    script = state.script or state.module  # a module's file is found by importing
    key = repr((script, stat_key(script), sys.executable, sys.version))
    return os.path.join(base, "speedrunner",
                        f"{state.tool}.skip-{hashlib.sha256(key.encode()).hexdigest()[:16]}.json")


def load_skip(state):
    try:
        with open(skip_file(state)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str)} if isinstance(data, dict) else {}


def save_skip(state, skip):
    path = skip_file(state)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(skip, f, indent=1)
        os.replace(tmp, path)
    except OSError as exc:
        log(f"cannot write {path}: {exc!r}")


# --- child: one invocation -------------------------------------------------

def names_script(state, argv0, cwd_fd):
    """argv[0] names the preloaded script: its path, or, as `./manage.py`
    gives it, a path relative to the client's cwd."""
    if argv0 == state.script:
        return True
    if os.path.isabs(argv0):
        return False
    try:
        return os.path.samefile(os.path.join(dir_path(cwd_fd), argv0), state.script)
    except OSError:
        return False


def names_entry(state, argv, cwd_fd):
    """The request runs what we preloaded: [script, args...], or for a
    module [-m, name, args...], or [-mname, name, args...] as it was typed."""
    if state.module:
        return (len(argv) >= 2 and argv[0] in (b"-m", b"-m" + argv[1])
                and os.fsdecode(argv[1]) == state.module)
    return bool(argv) and names_script(state, os.fsdecode(argv[0]), cwd_fd)


def why_not_fast(state, req, peer_gid, fds, peer_groups=None):
    if state.disabled:
        return state.disabled
    if not names_entry(state, req.argv, fds[3]):
        return "script path mismatch"
    if is_stale(state):
        return "stale: installed files changed"
    why = why_cwd_differs(state, fds[3])
    if why:
        return why
    groups = req.groups if peer_groups is None else peer_groups
    if peer_gid != os.getgid() or sorted(set(groups)) != sorted(set(own_groups())):
        return "credentials differ from the daemon's"
    client, daemon = startup_env(req.env), startup_env(state.start_env)
    for key in sorted(set(client) | set(daemon)):
        if client.get(key) != daemon.get(key):
            return f"startup env differs: {key}"
    frozen = set(state.import_env_changed) | state.import_env_deleted | state.import_env_read
    env = {**req.env, **state.interpreter_env}  # the tool's at import time, natively
    for key in sorted(frozen):
        if without_links(state, key, env.get(key)) != without_links(state, key, state.pre_import_env.get(key)):
            return f"import-time env differs: {key}"
    for fd, was in sorted(state.import_tty_read.items()):
        if _os_isatty(fds[fd]) != was:
            return f"import-time terminal state differs: fd {fd}"
    unknown = state.import_output.unknown_for(fds[1], fds[2])
    if unknown:
        return unknown
    if state.cwd_first:
        # The child puts os.getcwd() first on sys.path, after go.
        if dir_deleted(fds[3]):
            return "the cwd is deleted"
        name = shadowed(state, fds[3])
        if name:
            return f"the cwd has its own {name}"
    return None


def bridge_tty(fd):
    """Opens of /dev/tty reach the client's terminal. The child has no
    controlling terminal of its own: getpass would otherwise fall back to
    stdin, and read a password from a pipe. fd is the client's open
    /dev/tty: reopening it by path would look up our own terminal, so each
    open gets a duplicate instead."""
    os_open, builtin_open = os.open, builtins.open

    def is_tty(path):
        return isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path) == TTY

    def open_(path, flags, mode=0o777, *, dir_fd=None):
        if is_tty(path):
            return os.dup(fd)
        return os_open(path, flags, mode, dir_fd=dir_fd)

    def open_file(file, *args, **kwargs):
        if is_tty(file):
            file = os.dup(fd)
        return builtin_open(file, *args, **kwargs)

    os.open = open_
    builtins.open = io.open = open_file


def bundle_env():
    """What a bundle's bootloader leaves in the env of the tool, and so of what it runs."""
    home = sys._MEIPASS
    orig = os.environ.get("LD_LIBRARY_PATH")
    if orig is not None:
        os.environ["LD_LIBRARY_PATH_ORIG"] = orig
    os.environ["LD_LIBRARY_PATH"] = home if orig is None else f"{home}:{orig}"
    os.environ["_PYI_ARCHIVE_FILE"] = sys.executable
    os.environ["_PYI_LINUX_PROCESS_NAME"] = os.path.basename(sys.executable)
    os.environ["_PYI_PARENT_PROCESS_LEVEL"] = "1"


def apply_request(state, req, fds):
    stdin, stdout, stderr, cwd = fds[:4]
    if state.tty is not None:
        state.tty.close()
    sys.stdout.flush()
    sys.stderr.flush()
    for target, fd in ((0, stdin), (1, stdout), (2, stderr)):
        os.dup2(fd, target)
    rebind_std_streams()
    os.fchdir(cwd)
    for fd in fds[:4]:
        os.close(fd)
    if len(fds) > 4:
        bridge_tty(fds[4])  # kept open, close-on-exec, for the whole run
    os.umask(req.umask)
    keep_load_state()

    # In place: botocore and others keep references to os.environ, and
    # clear()/update() also call unsetenv()/putenv() for C code and children.
    os.environ.clear()
    os.environ.update(req.env)
    # Same startup env as ours (why_not_fast): CPython would set the same.
    os.environ.update(state.interpreter_env)
    # Adapters: modules that keep the cwd they loaded in.
    for name, attr in (("multiprocessing.process", "ORIGINAL_DIR"), ("rich", "_IMPORT_CWD"),
                       ("pip._vendor.rich", "_IMPORT_CWD")):
        if hasattr(sys.modules.get(name), attr):
            setattr(sys.modules[name], attr, os.path.abspath(os.getcwd()))
    # Adapter: pre-commit's xargs bounds a command line by ARG_MAX less the
    # environment's size, measured as it loads (before pre-commit's main
    # drops keys at import), into a default argument: measured for this run.
    xargs = sys.modules.get("pre_commit.xargs")
    defaults = getattr(getattr(xargs, "xargs", None), "__kwdefaults__", None)
    if defaults and "_max_length" in defaults and hasattr(xargs, "_get_platform_max_length"):
        defaults["_max_length"] = xargs._get_platform_max_length()
    for key in state.import_env_deleted:
        os.environ.pop(key, None)
    os.environ.update(state.import_env_changed)
    if BUNDLE:
        bundle_env()
    if hasattr(time, "tzset"):
        time.tzset()  # the C library read TZ once, as the daemon started

    # Dispositions a native interpreter would start with: inherited ones,
    # plus CPython's own (SIGINT -> KeyboardInterrupt, SIGPIPE/SIGXFSZ ignored).
    for sig in (signal.SIGCHLD, signal.SIGTERM, signal.SIGUSR1):
        signal.signal(sig, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for sig in range(1, 64):
        if req.ignored_signals & (1 << sig) and sig not in (signal.SIGKILL, signal.SIGSTOP):
            try:
                signal.signal(sig, signal.SIG_IGN)
            except (OSError, ValueError):
                pass  # reserved by libc
    # What the tool's modules set as they loaded, after what it inherits, as natively.
    for sig, handler in state.tool_signals.items():
        signal.signal(sig, handler)
    signal.pthread_sigmask(signal.SIG_SETMASK, [])

    # The streams were created for the daemon's fds: CPython line-buffers
    # stdin/stdout only on a tty (stderr always), unless unbuffered. What the
    # load set stays, and so does a stream of the tool's own.
    for fd in (0, 1):
        STD_STREAMS[fd].follow_fd()

    # sys.argv[0] as natively: the script as the client ran it, or for a
    # module "-m" while it is found (runpy then sets it to its file).
    args = [os.fsdecode(a) for a in req.argv]
    # sys.orig_argv keeps -mname joined, as typed.
    entry = (["-m", args[1]] if args[0] == "-m" else args[:1]) if state.module else args[:1]
    if state.module:
        args = ["-m"] + args[2:]
        if state.cwd_first:
            sys.path.insert(0, os.getcwd())
    CHILD["argv0"] = args[0]
    CHILD["base_path"] = list(sys.path)
    CHILD["roots"] = learn_roots(sys.path, os.getcwd() if state.cwd_first else None)
    if isinstance(sys.argv, list):
        sys.argv[:] = args  # in place: see ArgvProbe
    else:
        sys.argv = args
    if hasattr(sys, "orig_argv"):
        sys.orig_argv = ORIG_ARGV0 + INTERP_FLAGS + entry + args[1:]


def interpreter_options():
    """How we were started, up to our own script: the interpreter as named,
    and its options, which are the tool's."""
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable])
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in ("-X", "-W") else 1
    return argv[:1], argv[1:i]


ORIG_ARGV0, INTERP_FLAGS = interpreter_options()
EXIT = {"code": None, "signal": None}
CHILD = {"conn": None, "ctl": None, "base_modules": None, "base_finders": (), "import_order": [],
         "memo": None, "base_path": None, "roots": []}
# Loaders a fresh interpreter has: a module another one loaded (a finder the
# run installed, as pytest's assertion rewriting) must not be preloaded.
STANDARD_LOADER_MODULES = {"pyimod02_importers", "importlib._bootstrap", "importlib._bootstrap_external",
                           "_frozen_importlib", "_frozen_importlib_external", "zipimport"}
# Types are told apart by id here: a metaclass that defines __eq__ makes its
# classes unhashable, and comparing them would run the tool's code.
# Buffered writers that interpreter teardown would flush when it frees them.
FILE_TYPES = {id(k) for k in (io.TextIOWrapper, io.BufferedWriter, io.BufferedRandom)}
# Once flushed, what teardown does to these is what any process exit does.
PLAIN_TYPES = FILE_TYPES | {id(k) for k in (io.FileIO, io.BufferedReader, io.BytesIO, io.StringIO, TrackedStream)}
SUSPENDABLE_TYPES = {id(types.GeneratorType): "gi_frame", id(types.CoroutineType): "cr_frame",
                     id(types.AsyncGeneratorType): "ag_frame"}
# Open writers in the frozen heap, which report_exit's walk does not see.
FROZEN_WRITERS = []


def has_finalizer(kind):
    """Whether teardown would run code for an instance of this type."""
    if id(kind) in PLAIN_TYPES or id(kind) in SUSPENDABLE_TYPES:
        return False
    if kind.__name__ == "Forward" and str(kind.__module__).endswith("pyparsing.core"):
        return False  # only warns, if asked to: the grammars of packaging, vendored by pip
    if kind.__name__ == "ResourceTracker" and kind.__module__ == "multiprocessing.resource_tracker":
        return False  # 3.14: a no-op until it starts its process, and each child starts its own
    for base in kind.__mro__:  # not getattr: a metaclass's __getattr__ is the tool's code
        finalizer = vars(base).get("__del__")
        if finalizer is not None:
            return finalizer is not socket.socket.__del__  # it only closes the fd
    return False


def of_kinds(objects, kinds):
    """The objects whose type's id is in kinds. In C all the way: this walks the
    whole heap at each exit, 35,000 objects for aws v2, and Python here cost 100 ms."""
    return itertools.compress(objects, map(kinds.__contains__, map(id, map(type, objects))))


def any_finalizer(objects):
    kinds = list(map(type, objects))  # by id: a metaclass may make a type unhashable
    return any(map(has_finalizer, dict(zip(map(id, kinds), kinds)).values()))


def freeze_heap():
    """gc.freeze(), noting what it hides from report_exit. Returns whether what
    it froze has a finalizer: only what came since the last call, so calling
    it after each import walks the heap once in all."""
    objects = gc.get_objects()
    FROZEN_WRITERS.extend(of_kinds(objects, FILE_TYPES))
    gc.freeze()
    return any_finalizer(objects)


def flush_open_files(objects):
    std = {id(s) for s in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)}
    for obj in itertools.chain(of_kinds(objects, FILE_TYPES), FROZEN_WRITERS):
        if id(obj) not in std:
            try:
                if not obj.closed:
                    obj.flush()
            except Exception:
                pass  # teardown will retry and report it


def flush_replaced_streams():
    """What is left in the stdout and stderr the tool put others in place of:
    natively written once its modules are gone."""
    for name in ("stdout", "stderr"):
        own, first = getattr(sys, name, None), getattr(sys, f"__{name}__", None)
        if first is own or first is None:
            continue
        try:
            shared = isinstance(own, io.TextIOWrapper) and own.buffer is first.buffer
            if first.closed or shared:  # freed first, own closes the buffer they share
                continue
        except ValueError:  # detached
            continue
        first.flush()


def finalizers_pending(objects):
    """Whether teardown has code to run: a __del__, or the finally of a
    suspended generator. `objects` leaves out the frozen heap, which has no
    finalizer: a module that leaves one at import is refused. A generator
    suspended since import does not count: the only ones met (certifi's, in
    poetry and httpie) have nothing to run."""
    if any_finalizer(objects):
        return True
    return any(getattr(obj, SUSPENDABLE_TYPES[id(type(obj))]) is not None
               for obj in of_kinds(objects, SUSPENDABLE_TYPES))


def tell_parent(kind):
    """R: the tool runs, its client may only leave by dying. E: it may leave."""
    try:
        send_msg(CHILD["ctl"], kind)
    except OSError:
        pass  # the daemon is gone: the child goes on alone


def report_exit():
    """atexit callback registered before anything else, so it runs last."""
    conn = CHILD["conn"]
    if conn is None:
        return  # the daemon itself
    if os.getpid() != CHILD["pid"]:
        return  # a process the tool forked, which ends on its own
    objects = gc.get_objects()
    finalizers = finalizers_pending(objects)
    if finalizers:
        # Perhaps only garbage's (regex leaves a parser node in a cycle): they
        # run here, over the run's own heap, and need no full teardown.
        del objects
        gc.collect()
        objects = gc.get_objects()
        finalizers = finalizers_pending(objects)
    flush_open_files(objects)
    if finalizers:
        # Frozen, a module's globals would stay alive once the module is gone:
        # natively the collection at exit finds them unreachable.
        gc.unfreeze()
    del objects
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        flush_replaced_streams()
    except Exception:
        # Natively teardown reports it and exits with 120: let the wait status tell.
        return
    if EXIT["signal"] is not None:
        # CPython re-raises an unhandled KeyboardInterrupt as SIGINT.
        signal.signal(EXIT["signal"], signal.SIG_DFL)
        os.kill(os.getpid(), EXIT["signal"])
    if EXIT["code"] is None:
        return
    if finalizers:
        # No X: what they do is visible, as natively, before the client returns.
        try:
            send_msg(conn, b"T", struct.pack("<i", EXIT["code"]))
        except OSError:
            pass
        send_learned()
        return
    tell_parent(b"E")  # before the client can leave
    try:
        send_msg(conn, b"X", struct.pack("<i", EXIT["code"]))
    except OSError:
        return
    # The client is gone from here on; pipes it shares must see EOF now.
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    os.close(null)
    send_learned()


def standard_loader(module):
    loader = getattr(getattr(module, "__spec__", None), "loader", None)
    if loader is None:
        return True
    kind = loader if isinstance(loader, type) else type(loader)  # BuiltinImporter is a class
    if kind.__module__ in STANDARD_LOADER_MODULES:
        return True
    return any(loader is f or kind is type(f) for f in CHILD["base_finders"])


def learn_roots(path, cwd):
    """Where the tool's own modules live: the sys.path it was preloaded with
    (its script's directory, the interpreter's, its site-packages). Never
    the client's cwd, which `python -m` puts first, nor / or the home
    directory, which would take in every project."""
    skip = {os.sep, os.path.realpath(os.path.expanduser("~"))}
    if cwd:
        skip.add(os.path.realpath(cwd))
    roots = []
    for p in path:
        if isinstance(p, str) and os.path.isabs(p) and os.path.isdir(p):
            root = os.path.realpath(p)
            if root not in skip:
                roots.append(root)
    return roots


def in_roots(path, roots):
    real = os.path.realpath(path)
    return any(real == root or real.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


def tool_module(module, roots):
    """A module of the tool's own installation, not of the project it runs
    on: pytest puts each project's directory on sys.path and imports its
    modules by name, and a preloaded `app` from one project would be every
    project's."""
    path = getattr(module, "__file__", None)
    if isinstance(path, str):
        return in_roots(path, roots)
    locations = getattr(module, "__path__", None)  # a namespace package
    if locations is not None:
        return all(isinstance(p, str) and in_roots(p, roots) for p in list(locations))
    return True  # built in


def send_learned():
    """Tell the parent what this run imported or loaded beyond the preloaded state."""
    base, seen, modules = CHILD["base_modules"] or (), set(), []
    # In the order imports started: sys.modules has them in the order they
    # finished, and replaying that breaks circular imports.
    for name in CHILD["import_order"]:
        if name not in base and name not in seen and name in sys.modules:
            seen.add(name)
            if standard_loader(sys.modules[name]) and tool_module(sys.modules[name], CHILD["roots"]):
                modules.append(name)
    files = CHILD["memo"].loaded if CHILD["memo"] is not None else []
    # Entries the tool put on sys.path itself (gcloud): its modules are found there.
    base = CHILD["base_path"] or []
    paths = [p for p in sys.path if isinstance(p, str) and os.path.isabs(p) and p not in base
             and in_roots(p, CHILD["roots"])]
    origins = {name: file_of(name) for name in modules if file_of(name)}
    if modules or files:
        data = {"modules": modules, "files": files, "paths": paths, "origins": origins}
        try:
            send_msg(CHILD["ctl"], b"L", json.dumps(data).encode())
        except OSError:
            pass


def script_traceback(tb, state):
    """Drop our frames so the traceback starts in the script, or for a
    module in runpy's _run_module_as_main, as natively."""
    def first(code):
        if BUNDLE:
            return code is BUNDLE[1]
        if state.module:
            return code is runpy._run_module_as_main.__code__
        return code.co_filename == state.script
    t = tb
    while t is not None and not first(t.tb_frame.f_code):
        t = t.tb_next
    t = t if t is not None else tb
    # And that of a guard (guard_removals) on the way.
    guards = {g.__code__ for g in FileReads.guards.values()}
    at = t
    while guards and at is not None and at.tb_next is not None:
        if at.tb_next.tb_frame.f_code in guards:
            at.tb_next = at.tb_next.tb_next
        else:
            at = at.tb_next
    return t


def system_exit_code(exc):
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    # CPython prints any other value to stderr and exits with status 1.
    print(code, file=sys.stderr)
    return 1


def write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def keep_argv0(argv0, script):
    """run_path sets sys.argv[0] to the script's path; natively it is the
    path as typed, `./manage.py`. Only for our call: once used, runpy is
    restored for the tool's own run_path calls."""
    orig = getattr(runpy, "_ModifiedArgv0", None)
    if argv0 == script or orig is None:
        return

    class KeepArgv0(orig):
        def __init__(self, value):
            runpy._ModifiedArgv0 = orig
            super().__init__(argv0)

    runpy._ModifiedArgv0 = KeepArgv0


def run_tool(state, conn):
    # Natively printed by the imports on every run.
    state.import_output.replay()
    STD_STREAMS.clear()  # teardown flushes what it frees: held here, they would not be
    CHILD["conn"] = conn
    CHILD["pid"] = os.getpid()
    try:
        if state.module:
            # As `python -m`: run in a __main__ module of its own, through the
            # same runpy function, so that a traceback shows the same frames.
            main = types.ModuleType("__main__")
            main.__builtins__ = builtins
            CHILD["daemon_main"] = sys.modules["__main__"]  # our functions' globals
            sys.modules["__main__"] = main
            runpy._run_module_as_main(state.module)
        elif BUNDLE:
            # As the bootloader: the script's code, in __main__, under the name it gives it.
            if "crt_release" in CHILD:
                CHILD["crt_release"]()
            main = types.ModuleType("__main__")
            main.__builtins__ = builtins
            main.__file__ = os.path.join(sys._MEIPASS, BUNDLE[0] + ".py")
            CHILD["daemon_main"] = sys.modules["__main__"]  # our functions' globals
            sys.modules["__main__"] = main
            exec(BUNDLE[1], main.__dict__)
        else:
            keep_argv0(CHILD.get("argv0", state.script), state.script)
            runpy.run_path(state.script, run_name="__main__")
        code = 0
    except SystemExit as exc:
        code = system_exit_code(exc)
    except BaseException as exc:
        # The display uses exc.__traceback__, not the tb argument (3.11+).
        tb = script_traceback(exc.__traceback__, state)
        sys.excepthook(type(exc), exc.with_traceback(tb), tb)
        if isinstance(exc, KeyboardInterrupt):
            EXIT["signal"] = signal.SIGINT
        code = 1
    EXIT["code"] = code
    return code


def run_spare(state, lsock, ctl, inherited):
    """Runs in a forked spare: wait for one client, then serve it.

    Returns the tool's exit code, or never returns.
    """
    try:
        signal.set_wakeup_fd(-1)  # before closing the pipe it points to
        for sig in (signal.SIGCHLD, signal.SIGTERM, signal.SIGUSR1):
            signal.signal(sig, signal.SIG_DFL)
        for fd in inherited:
            os.close(fd)  # other clients must see EOF when their own child exits
        if isinstance(state.watch, KqueueWatch):
            state.watch.drop()
        if state.start_cwd_fd is not None:
            os.close(state.start_cwd_fd)
            state.start_cwd_fd = None
        os.setpgid(0, 0)
        while True:
            readable, _, _ = select.select([lsock, ctl], [], [])
            if ctl in readable:
                os._exit(0)  # retired, or the daemon is gone
            try:
                conn, _ = lsock.accept()
            except (BlockingIOError, ConnectionAbortedError):
                continue  # another spare took it, or its client left
            break
        lsock.close()
        conn.setblocking(True)
    except BaseException as exc:
        # Out of fds or memory, say. Nothing has run: the call waits in the
        # listening queue for the spare the parent forks next, and three
        # failures in a row disable the daemon. Out by _exit: an exception
        # would leave by the daemon's atexit handlers, the tool's among them,
        # and only_in_the_daemon cannot tell a spare without a client from
        # the daemon.
        log(f"spare failed before its client: {exc!r}")
        os._exit(0)
    CHILD["ctl"] = ctl
    CHILD["memo"] = state.memo
    if 2 in state.levels:
        CHILD["base_modules"] = set(sys.modules)
        CHILD["base_finders"] = tuple(sys.meta_path)
        order = CHILD["import_order"]
        sys.addaudithook(lambda event, args: order.append(args[0]) if event == "import" else None)
    # The parent keeps a copy, to send the wait status and replace us.
    try:
        ctl.sendmsg([b"A" + struct.pack("<I", 0)],
                    [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", conn.fileno()))])
    except OSError as exc:
        log(f"spare failed before its client: {exc!r}")
        os._exit(0)  # the client sees the connection close before our hello: native
    return serve_child(state, conn)


def serve_child(state, conn):
    """Serve one accepted connection. Returns the tool's exit code, or never returns."""
    try:
        conn.settimeout(HANDSHAKE_TIMEOUT_S)
        uid, gid, groups = peer_creds(conn)
        if uid != os.getuid():
            os._exit(0)
        try:
            send_msg(conn, b"H")  # now that someone is here to read: see the client
            kind, body, fds = recv_request(conn)
        except (EOFError, BrokenPipeError):
            os._exit(0)  # a client that only checked we are up, or gave up on us
        if kind == b"P":
            if is_stale(state):
                mark_exiting(state)  # before the client starts a fresh daemon
                unlink_socket(state)
                os.kill(PARENT_PID, signal.SIGUSR1)
                send_msg(conn, b"P", b"stale: installed files changed")
            else:
                send_msg(conn, b"P", status_text(state).encode())
            os._exit(0)
        if kind == b"S":
            send_msg(conn, b"P", b"stopping")
            os.kill(PARENT_PID, signal.SIGTERM)
            os._exit(0)
        req = Request(body)
        if len(fds) not in (N_FDS - 1, N_FDS):
            send_msg(conn, b"N", b"missing file descriptors")
            os._exit(0)
        reason = why_not_fast(state, req, gid, fds, groups)
        if reason:
            if reason.startswith("stale"):
                mark_exiting(state)  # before the client starts a fresh daemon
                unlink_socket(state)
                os.kill(PARENT_PID, signal.SIGUSR1)
            send_msg(conn, b"N", reason.encode())
            os._exit(0)
        send_msg(conn, b"R", struct.pack("<i", os.getpid()))
        if recv_exact(conn, 1) != b"G":
            raise ValueError("no go from the client")
        tell_parent(b"R")
        conn.settimeout(None)
        apply_request(state, req, fds)
    except KeyboardInterrupt:
        # Relayed by a client that has our pid: natively, the tool would die of it.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
        os._exit(1)
    except BaseException as exc:
        # Nothing has run. Our exit would not do: past G, the client takes our
        # wait status for the tool's, and a run that never started for a success.
        try:
            log(f"child setup failed: {exc!r}")
            send_msg(conn, b"N", f"child setup failed: {type(exc).__name__}".encode())
        finally:
            os._exit(0)
    os.close(LOG_FD)
    return run_tool(state, conn)


def status_text(state):
    if state.disabled:
        return f"disabled: {state.disabled}"
    levels = ",".join(map(str, sorted(state.levels))) or "none"
    return (f"ready pid={PARENT_PID} preload_ms={state.preload_s * 1000:.0f} "
            f"modules={len(sys.modules)} levels={levels} learned={len(state.learned)} "
            f"blacklisted={len(state.blacklist)} "
            f"memo={len(state.memo.entries) if state.memo is not None else 0} gen={state.gen} "
            f"tty_read={','.join(map(str, sorted(state.import_tty_read))) or '-'}"
            + (f" learning={state.learning_left}" if state.learning_left else ""))


# --- parent: accept loop ---------------------------------------------------

def open_runtime_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    st = os.fstat(fd)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        os.close(fd)
        raise RuntimeError(f"{path} must be owned by uid {os.getuid()} with mode 0700")
    return fd


def acquire_lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(fd)
                return None
            time.sleep(0.05)


def wait_status_payload(status):
    if os.WIFSIGNALED(status):
        return struct.pack("<Bi", 1, os.WTERMSIG(status))
    return struct.pack("<Bi", 0, os.WEXITSTATUS(status))


def handle_inline(state, conn):
    """Disabled daemon: answer without forking."""
    try:
        conn.settimeout(0.5)
        send_msg(conn, b"H")
        kind, _body, fds = recv_request(conn)
        for fd in fds:
            os.close(fd)
        if kind == b"P":
            send_msg(conn, b"P", status_text(state).encode())
        elif kind == b"S":
            send_msg(conn, b"P", b"stopping")
            return False
        else:
            send_msg(conn, b"N", state.disabled.encode())
    except (OSError, EOFError, ValueError):
        pass
    finally:
        conn.close()
    return True


class Learning:
    """What apply_learned still has to vet, across its steps."""

    def __init__(self, names, files, before, origins, t0):
        self.names, self.files, self.before, self.origins, self.t0 = names, files, before, origins, t0
        self.each = False  # probe_imports' each


class Child:
    """A forked child as the parent sees it: a spare until it accepts a client."""

    def __init__(self, pid, ctl):
        self.pid = pid
        self.ctl = ctl    # parent end of the control socket; None at EOF
        self.conn = None  # the client connection, once accepted
        self.running = False  # the tool runs and owes its client an exit
        self.retired = False

    def close(self):
        for sock in (self.ctl, self.conn):
            if sock is not None:
                sock.close()
        self.ctl = self.conn = None


def read_ctl(sock):
    """One message from a child's control socket: (kind, payload, fds), kind None at EOF."""
    data, ancdata, _flags, _addr = sock.recvmsg(5, socket.CMSG_SPACE(4), MSG_CLOEXEC)
    fds = []
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
            fds += received_fds(list(struct.unpack(f"<{len(cdata) // 4}i", cdata[:len(cdata) // 4 * 4])))
    if not data:
        return None, b"", fds
    data += recv_exact(sock, 5 - len(data))
    (length,) = struct.unpack("<I", data[1:5])
    return data[:1], recv_exact(sock, length), fds


class Parent:
    """The accept side: keeps one spare forked and waiting, reaps children."""

    def __init__(self, state, lsock, parent_fds):
        self.state = state
        self.lsock = lsock
        self.parent_fds = parent_fds
        self.children = {}  # pid -> Child
        self.spare = None
        self.spare_failures = 0
        self.last_activity = time.monotonic()
        self.learning = None  # Learning, while apply_learned has steps left
        self.next_spare = 0.0  # no spare before then: the last fork failed

    def fork_spare(self):
        """Returns the child's pid in the parent, 0 in the spare."""
        if threading.active_count() != 1 or native_thread_count() != 1:
            self.state.disabled = "threads appeared in the daemon"
            return -1
        freeze_heap()  # the children's GC must not walk, and so copy, the inherited heap
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            ctl, ctl_child = socket.socketpair()
        except OSError as exc:
            return self.no_spare(exc)
        try:
            pid = os.fork()
        except OSError as exc:
            ctl.close()
            ctl_child.close()
            return self.no_spare(exc)
        if pid == 0:
            ctl.close()
            self.ctl_child = ctl_child
            return 0
        ctl_child.close()
        self.spare = self.children[pid] = Child(pid, ctl)
        return pid

    def no_spare(self, exc):
        """Out of processes or fds for now: clients run natively meanwhile."""
        log(f"no spare: {exc!r}")
        self.next_spare = time.monotonic() + 1.0
        return -1

    def inherited_fds(self):
        fds = [fd for fd in self.parent_fds if fd != self.lsock.fileno()]
        for child in self.children.values():
            fds += [s.detach() for s in (child.ctl, child.conn) if s is not None]
        return fds

    def retire_spare(self):
        if self.spare is not None:
            self.spare.retired = True
            try:
                self.spare.ctl.sendall(b"Q")
            except OSError:
                pass
            self.spare = None

    def on_ctl(self, child):
        try:
            kind, payload, fds = read_ctl(child.ctl)
        except (OSError, EOFError):
            kind, payload, fds = None, b"", []
        if kind == b"L":
            self.learn(payload)
        if kind in (b"R", b"E"):
            child.running = kind == b"R"
        if kind == b"A" and fds:
            child.conn = socket.socket(fileno=fds.pop(0))
            if isinstance(self.state.watch, KqueueWatch):
                try:
                    child.ctl.sendall(b"S" if self.state.watch.fired() else b"F")
                except OSError:
                    pass
            self.last_activity = time.monotonic()
            if child is self.spare:
                self.spare = None
                self.spare_failures = 0
        for fd in fds:
            os.close(fd)
        if kind is None:
            child.ctl.close()
            child.ctl = None

    def on_client_gone(self, child):
        """The client sends nothing after its go: readable should mean it left.
        Killed (kill -9): the tool dies with it, as natively. An E already sent
        means the client left normally. A read says too little to kill on: a
        tool came back as -9 from this code, rarely, on macOS. So it takes a
        write that fails. Whatever else this was, the tool goes on, the log says
        so, and its client is watched no more: what is there stays readable."""
        while child.ctl is not None and select.select([child.ctl], [], [], 0)[0]:
            self.on_ctl(child)
        if child.running:
            try:
                data = child.conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                seen = "data" if data else "end of file"
            except BlockingIOError:
                log(f"child {child.pid}: its client's connection looked readable; nothing there")
                return
            except OSError as exc:
                seen = repr(exc)
            child.running = False
            try:
                send_msg(child.conn, b"C")
            except OSError as exc:
                log(f"child {child.pid}: {seen}, then {exc!r}: client gone, SIGKILL")
                try:
                    os.kill(child.pid, signal.SIGKILL)
                except OSError:
                    pass
                return
            log(f"child {child.pid}: {seen} from its client, which is still there; left running")

    def learn(self, payload):
        try:
            data = json.loads(payload)
        except ValueError:
            return
        state = self.state
        for name in data.get("modules") or []:
            if isinstance(name, str) and name not in sys.modules and name not in state.blacklist:
                state.pending[name] = None
        for path in data.get("paths") or []:
            if isinstance(path, str) and os.path.isabs(path) and path not in state.learned_paths:
                state.learned_paths.append(path)
                extend_fingerprint(state, [path] if os.path.isdir(path) else [])
        origins = data.get("origins")
        if isinstance(origins, dict):
            state.pending_origins.update((k, v) for k, v in origins.items()
                                         if isinstance(k, str) and isinstance(v, str))
        if 3 in state.levels:
            for path in data.get("files") or []:
                if isinstance(path, str):
                    state.pending_files[path] = None

    def apply_learned(self):
        """Vet and import what children learned, parse the data files they
        loaded, then replace the spare. One probe per call: between calls
        the main loop keeps a spare ready. Returns a reason to restart, or
        None."""
        state, job = self.state, self.learning
        if job is None:
            job = self.learning = Learning(
                names=[n for n in state.pending if n not in sys.modules and n not in state.blacklist],
                files=list(state.pending_files), before=self.snapshot(),
                origins=dict(state.pending_origins), t0=time.perf_counter())
            state.pending.clear()
            state.pending_files.clear()
            state.pending_origins.clear()
            if job.names:
                # A spare forked from now on says so in its status.
                state.learning_left = len(job.names)
                self.retire_spare()
                return None
        if job.names:
            verdict = probe_imports(job.names, state.tty, state.learned_paths, job.origins,
                                    set(state.blacklist) | set(state.skip), job.each)
            # From then on, for this job: which one did, and any other.
            job.each = job.each or bool(verdict.get("cf"))
            state.blacklist.update(verdict["bad"])
            why = import_in_daemon(state, verdict["ok"])
            if why:
                self.learning = None
                save_cache(state)
                return why
            extend_fingerprint(state, module_files(), watch=True)
            job.names = [n for n in verdict["retry"] if n not in sys.modules]
            state.learning_left = len(job.names)
            if job.names:
                return None
            self.retire_spare()  # it said it was learning
        self.learning = None
        files, before, t0 = job.files, job.before, job.t0
        install_memo(state)
        if state.memo is not None:
            state.memo.refresh(files)
        if self.snapshot() == before:
            return None  # nothing new: keep the spare
        state.top_names = module_top_names()
        state.gen += 1
        save_cache(state)
        log(f"learned in {(time.perf_counter() - t0) * 1000:.0f} ms; {status_text(state)}")
        self.retire_spare()
        return None

    def snapshot(self):
        state, memo = self.state, self.state.memo
        return (len(state.learned), len(state.blacklist),
                None if memo is None else {p: e[0] for p, e in memo.entries.items()})

    def reap(self):
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return
            child = self.children.pop(pid, None)
            if child is None:
                continue
            if os.WIFSIGNALED(status):
                log(f"child {pid}: died of signal {os.WTERMSIG(status)}")
            # What it sent before dying. Without waiting: a process it forked
            # may still hold its end.
            while child.ctl is not None and select.select([child.ctl], [], [], 0)[0]:
                self.on_ctl(child)
            if child is self.spare:
                self.spare = None
                self.spare_failures += 1
                if self.spare_failures >= 3:
                    self.state.disabled = "spare children keep dying"
                    log(self.state.disabled)
            if child.conn is not None:
                try:
                    send_msg(child.conn, b"W", wait_status_payload(status))
                except OSError:
                    pass  # client gone
            child.close()

    def active(self):
        return any(c.conn is not None for c in self.children.values())


def without_links(state, key, value):
    """PATH without our own link directories (`speedrunner exec`, `activate`):
    they lead to the very tools the rest of PATH names, so a tool that read
    PATH as it loaded behaves the same with or without them."""
    if key != "PATH" or value is None:
        return value
    links = os.path.dirname(state.sock_path)
    return os.pathsep.join(d for d in value.split(os.pathsep)
                           if not (os.path.dirname(d.rstrip("/")) == links
                                   and os.path.basename(d.rstrip("/")).startswith("bin-")))


# The signals the daemon has a use for: a handler a module sets for one of these
# is not the daemon's to run.
OWN_SIGNALS = (signal.SIGCHLD, signal.SIGTERM, signal.SIGUSR1, signal.SIGINT)


def keep_tool_signals(state):
    """Handlers modules set as they loaded, for the children to have, and the
    daemon's own back in place."""
    for sig in OWN_SIGNALS:
        handler = signal.getsignal(sig)
        ours = state.daemon_signals.get(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
        if handler is not ours and handler is not None:  # None: not set from Python
            state.tool_signals[sig] = handler
            signal.signal(sig, ours)


def mark_exiting(state):
    """Say so in the lock file before letting go of the socket and the lock:
    a would-be daemon then waits for the lock instead of giving up."""
    try:
        fd = os.open(os.path.basename(state.sock_path) + ".lock", os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"exiting {PARENT_PID}\n".encode(), 0)
        finally:
            os.close(fd)
    except OSError:
        pass


def unlink_socket(state):
    """Remove our socket, not one a newer daemon bound since. Relative to the
    runtime directory, which is the cwd until a child applies a request."""
    name = os.path.basename(state.sock_path)
    try:
        if os.stat(name).st_ino == state.bound_ino:
            os.unlink(name)
    except OSError:
        pass


def serve(state):
    dir_fd = open_runtime_dir(os.path.dirname(state.sock_path))
    if state.lock_fd is not None:
        lock_fd = state.lock_fd
        os.set_inheritable(lock_fd, False)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # ours already: a no-op
    else:
        lock_fd = acquire_lock(state.sock_path + ".lock")
    if lock_fd is None:
        log("another daemon holds the lock; exiting")
        return 0
    try:
        state.start_cwd = os.getcwd()
        state.start_cwd_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        st = os.fstat(state.start_cwd_fd)
        state.start_cwd_id = (st.st_dev, st.st_ino)
    except OSError:  # no longer there, or not ours to read: imports stay in ours
        pass
    # Relative to the verified directory from here on.
    os.fchdir(dir_fd)
    global RUNTIME_DIR_FD
    RUNTIME_DIR_FD = dir_fd
    name = os.path.basename(state.sock_path)
    try:
        os.unlink(name)
    except FileNotFoundError:
        pass

    # Bound before preloading: a client that comes meanwhile (the shell
    # warmed us up while the user typed) waits for the first spare instead
    # of running natively. It never runs before its own go.
    umask = os.umask(0o077)
    lsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    lsock.bind(name)
    os.chmod(name, 0o600)
    os.umask(umask)  # imports may write files: keep the user's umask for them
    state.bound_ino = os.stat(name).st_ino
    lsock.listen(128)
    # Shared with the spares, which select before accepting.
    lsock.setblocking(False)

    preload(state)
    if state.restart:
        log(f"exiting: {state.restart}; the next client starts a fresh daemon")
        mark_exiting(state)
        unlink_socket(state)
        return 0
    log(f"preloaded {state.tool} in {state.preload_s * 1000:.0f} ms, started by "
        f"{state.origin}; printed {len(state.import_output.whole[1])}+{len(state.import_output.whole[2])} bytes; "
        f"{status_text(state)}")

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    stop = {"why": None}
    keep_tool_signals(state)
    state.daemon_signals = {signal.SIGCHLD: lambda *_: None,
                            signal.SIGTERM: lambda *_: stop.update(why="SIGTERM"),
                            signal.SIGUSR1: lambda *_: stop.update(why="stale fingerprint")}
    for sig, handler in state.daemon_signals.items():
        signal.signal(sig, handler)
    parent = Parent(state, lsock, [lsock.fileno(), wake_r, wake_w, lock_fd, dir_fd])
    try:
        while stop["why"] is None:
            if parent.spare is None and not state.disabled and time.monotonic() >= parent.next_spare:
                if parent.fork_spare() == 0:
                    return run_spare(state, lsock, parent.ctl_child, parent.inherited_fds())
            if state.disabled:
                parent.retire_spare()
            watch = [wake_r] + [c.ctl for c in parent.children.values() if c.ctl is not None]
            watch += [c.conn for c in parent.children.values() if c.running and c.conn is not None]
            if state.disabled:
                watch.append(lsock)
            if state.watch is not None and state.watch.fd >= 0:
                watch.append(state.watch.fd)  # never read: children must see it too
            timeout = max(1.0, parent.last_activity + IDLE_TIMEOUT_S - time.monotonic())
            if parent.next_spare > time.monotonic():
                timeout = 1.0
            if parent.learning is not None and not parent.active():
                timeout = 0  # its next step, once the spare is replaced
            if state.load_failed_at is not None:
                timeout = min(timeout, max(0.05, state.load_failed_at + PRELOAD_RETRY_S - time.monotonic()))
            readable, _, _ = select.select(watch, [], [], timeout)
            if state.watch is not None and state.watch.fd in readable:
                stop["why"] = "stale: a preloaded module file changed"
                break
            for child in list(parent.children.values()):
                if child.ctl is not None and child.ctl in readable:
                    parent.on_ctl(child)
                if child.running and child.conn in readable:
                    parent.on_client_gone(child)
            if wake_r in readable:
                try:
                    while os.read(wake_r, 512):
                        pass
                except BlockingIOError:
                    pass
                parent.reap()
            if lsock in readable:
                try:
                    conn, _ = lsock.accept()
                except BlockingIOError:
                    continue
                parent.last_activity = time.monotonic()
                conn.setblocking(True)
                if not handle_inline(state, conn):
                    stop["why"] = "stop request"
            if ((state.pending or state.pending_files or parent.learning is not None)
                    and not state.disabled and not parent.active()):
                why = parent.apply_learned()
                if why:
                    stop["why"] = f"learned imports misbehaved: {why}"
            if (not parent.active()
                    and time.monotonic() >= parent.last_activity + IDLE_TIMEOUT_S):
                stop["why"] = "idle timeout"
            if (state.load_failed_at is not None and not parent.active()
                    and time.monotonic() >= state.load_failed_at + PRELOAD_RETRY_S):
                stop["why"] = "its load failed: the next client starts a fresh daemon"
        log(f"exiting: {stop['why']}")
        # Out of the way first, so that new clients start a fresh daemon;
        # then the runs in progress, some of which report their end only
        # through our wait status (killed by a signal).
        mark_exiting(state)
        unlink_socket(state)
        lsock.close()  # clients queued on it fall back at once
        parent.retire_spare()
        # The lock only says who serves the socket: a new daemon may start
        # now, however long the runs we wait for last.
        os.close(lock_fd)
        lock_fd = None
        while parent.children:
            ctls = [c.ctl for c in parent.children.values() if c.ctl is not None]
            readable, _, _ = select.select([wake_r] + ctls, [], [], 0.05)
            for child in list(parent.children.values()):
                if child.ctl is not None and child.ctl in readable:
                    parent.on_ctl(child)
            try:
                while os.read(wake_r, 512):
                    pass
            except BlockingIOError:
                pass
            parent.reap()
        return 0
    finally:
        if os.getpid() == PARENT_PID and lock_fd is not None:
            mark_exiting(state)
            unlink_socket(state)
            os.close(lock_fd)


def parse_args(argv):
    opts = {}
    it = iter(argv)
    for flag in it:
        if flag not in ("--tool", "--script", "--module", "--socket", "--lock-fd", "--origin",
                        "--tty"):
            raise SystemExit(f"speedrunner_daemon: unknown argument {flag!r}")
        opts[flag[2:]] = next(it)
    if ("script" in opts) == ("module" in opts):
        raise SystemExit("speedrunner_daemon: one of --script and --module")
    missing = {"tool", "socket"} - set(opts)
    if missing:
        raise SystemExit(f"speedrunner_daemon: missing {', '.join(sorted(missing))}")
    return opts


def tty_stand_in(spec):
    """--tty MASK[:ROWSxCOLS] -> TtyStandIn, or None."""
    mask, _, size = spec.partition(":")
    rows, _, cols = size.partition("x")
    try:
        mask, rows, cols = int(mask) & 7, int(rows or 0), int(cols or 0)
        return TtyStandIn(mask, rows, cols) if mask else None
    except (ValueError, OSError) as exc:
        log(f"no terminal stand-in ({exc!r}): imports see none")
        return None


def main():
    track_std_streams()  # before anything holds a reference to them
    opts = parse_args(sys.argv[1:])
    atexit.register(report_exit)  # before any import can register its own
    sys.addaudithook(FileReads.audit)
    lock_fd = int(opts["lock-fd"]) if "lock-fd" in opts else None
    state = State(opts["tool"], opts.get("script"), opts["socket"], lock_fd, opts.get("module"))
    state.origin = opts.get("origin", state.origin)
    state.tty = tty_stand_in(opts.get("tty", "0"))
    try:
        return serve(state)
    finally:
        if os.getpid() == PARENT_PID:
            FileReads.daemon_exiting = True


if __name__ == "__main__":
    sys.exit(main())
