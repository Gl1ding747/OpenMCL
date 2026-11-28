"""DLL 注入器（B 方案的适配层基础）。

提供三件事，作为后续 hook 的地基：
  1. 位数检测：判断目标进程是 32 位还是 64 位，用于选择匹配位数的注入 DLL
  2. 远程加载：OpenProcess -> VirtualAllocEx -> WriteProcessMemory ->
     CreateRemoteThread(LoadLibraryW) -> 等待 -> 取返回值（HMODULE）
  3. 模块枚举：注入后列出目标进程已加载的原生模块（jvm.dll / lwjgl*.dll 等），
     用于运行时定位，而不是猜路径

所有实现都基于 ctypes + WinAPI，和项目其它 core 模块一致，无额外依赖。
"""

import ctypes
import os
import sys
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_VM_OPERATION = 0x0008
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_CREATE_THREAD = 0x0002

MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04

WAIT_TIMEOUT = 0x102

_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.CloseHandle.restype = wintypes.BOOL
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.VirtualAllocEx.restype = wintypes.LPVOID
_k32.VirtualAllocEx.argtypes = [
    wintypes.HANDLE, wintypes.LPVOID, ctypes.c_size_t,
    wintypes.DWORD, wintypes.DWORD]
_k32.VirtualFreeEx.restype = wintypes.BOOL
_k32.VirtualFreeEx.argtypes = [
    wintypes.HANDLE, wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD]
_k32.WriteProcessMemory.restype = wintypes.BOOL
_k32.WriteProcessMemory.argtypes = [
    wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCVOID,
    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_k32.ReadProcessMemory.restype = wintypes.BOOL
_k32.ReadProcessMemory.argtypes = [
    wintypes.HANDLE, wintypes.LPCVOID, wintypes.LPVOID,
    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_k32.CreateRemoteThread.restype = wintypes.HANDLE
_k32.CreateRemoteThread.argtypes = [
    wintypes.HANDLE, wintypes.LPVOID, ctypes.c_size_t,
    wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.GetExitCodeThread.restype = wintypes.BOOL
_k32.GetExitCodeThread.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_k32.GetModuleHandleW.restype = wintypes.HMODULE
_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetProcAddress.restype = wintypes.LPVOID
_k32.GetProcAddress.argtypes = [wintypes.HMODULE, wintypes.LPCSTR]
_k32.IsWow64Process.restype = wintypes.BOOL
_k32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]


class InjectError(RuntimeError):
    """注入过程中的失败，附带阶段信息便于定位。"""

    def __init__(self, stage, message, winerr=None):
        self.stage = stage
        self.winerr = winerr
        super().__init__("[{}] {}".format(stage, message))


def _open(pid, access):
    h = _k32.OpenProcess(access, False, pid)
    if not h:
        raise InjectError(
            "OpenProcess",
            "cannot open pid {} (err {}); run OpenMCL as administrator".format(
                pid, ctypes.get_last_error()),
            ctypes.get_last_error())
    return h


def get_process_bitness(pid):
    """返回目标进程位数：32 / 64。用于选择同位数注入 DLL。"""
    h = _open(pid, PROCESS_QUERY_INFORMATION)
    try:
        is_wow64 = wintypes.BOOL(False)
        ok = _k32.IsWow64Process(h, ctypes.byref(is_wow64))
        if not ok:
            raise InjectError(
                "get_process_bitness",
                "IsWow64Process failed (err {})".format(ctypes.get_last_error()),
                ctypes.get_last_error())
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            return 32 if is_wow64.value else 64
        return 32
    finally:
        _k32.CloseHandle(h)


def get_own_bitness():
    """当前 OpenMCL（Python 解释器）自身位数。注入器 DLL 必须与目标一致。"""
    return 64 if ctypes.sizeof(ctypes.c_void_p) == 8 else 32


def inject_dll(pid, dll_path, timeout_ms=10000):
    """把 dll_path 注入到 pid 进程（标准 LoadLibraryW 远程线程法）。

    返回 (hmdule_value, thread_id)。hmdule_value 为目标进程里 DLL 的基址，
    0 通常表示 LoadLibrary 在目标里失败（路径错误/依赖缺失/位数不匹配）。
    """
    dll_path = os.path.abspath(dll_path)
    if not os.path.isfile(dll_path):
        raise InjectError("inject_dll", "DLL not found: {}".format(dll_path))

    target_bits = get_process_bitness(pid)
    own_bits = get_own_bitness()

    access = (PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_VM_READ
              | PROCESS_QUERY_INFORMATION | PROCESS_CREATE_THREAD)
    h = _open(pid, access)
    alloc = None
    try:
        path_bytes = dll_path.encode("mbcs")
        path_size = len(path_bytes) + 1

        alloc = _k32.VirtualAllocEx(
            h, None, path_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        if not alloc:
            raise InjectError(
                "VirtualAllocEx",
                "cannot allocate remote memory (err {})".format(
                    ctypes.get_last_error()),
                ctypes.get_last_error())

        written = ctypes.c_size_t(0)
        buf = ctypes.create_string_buffer(path_bytes, path_size)
        ok = _k32.WriteProcessMemory(
            h, alloc, buf, path_size, ctypes.byref(written))
        if not ok:
            raise InjectError(
                "WriteProcessMemory",
                "cannot write DLL path to target (err {})".format(
                    ctypes.get_last_error()),
                ctypes.get_last_error())

        kernel32 = _k32.GetModuleHandleW("kernel32.dll")
        load_library = _k32.GetProcAddress(kernel32, b"LoadLibraryA")
        if not load_library:
            raise InjectError("GetProcAddress", "LoadLibraryA not found in kernel32")

        thread = _k32.CreateRemoteThread(
            h, None, 0, load_library, alloc, 0, None)
        if not thread:
            err = ctypes.get_last_error()
            raise InjectError(
                "CreateRemoteThread",
                "cannot create remote thread (err {}); bitness target={} launcher={}"
                .format(err, target_bits, own_bits),
                err)

        try:
            wait = _k32.WaitForSingleObject(thread, timeout_ms)
            if wait == WAIT_TIMEOUT:
                raise InjectError(
                    "inject_timeout",
                    "LoadLibraryA did not return within {}ms".format(timeout_ms))
            exit_code = wintypes.DWORD(0)
            _k32.GetExitCodeThread(thread, ctypes.byref(exit_code))
            return exit_code.value, None
        finally:
            _k32.CloseHandle(thread)
    finally:
        if alloc:
            _k32.VirtualFreeEx(h, alloc, 0, MEM_RELEASE)
        _k32.CloseHandle(h)


_psapi = None


def _load_psapi():
    global _psapi
    if _psapi is None:
        _psapi = ctypes.WinDLL("psapi", use_last_error=True)
        _psapi.EnumProcessModules.restype = wintypes.BOOL
        _psapi.EnumProcessModules.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE),
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        _psapi.GetModuleBaseNameW.restype = wintypes.DWORD
        _psapi.GetModuleBaseNameW.argtypes = [
            wintypes.HANDLE, wintypes.HMODULE,
            wintypes.LPWSTR, wintypes.DWORD]
    return _psapi


def enum_modules(pid):
    """枚举目标进程已加载的原生模块，返回 [{'name','base','size'}]。

    运行时用它找 jvm.dll / lwjgl*.dll，避免按 Java 版本猜路径。
    """
    psapi = _load_psapi()
    h = _open(pid, PROCESS_QUERY_INFORMATION | PROCESS_VM_READ)
    try:
        modules = (wintypes.HMODULE * 1024)()
        needed = wintypes.DWORD(0)
        ok = psapi.EnumProcessModules(
            h, modules, ctypes.sizeof(modules), ctypes.byref(needed))
        if not ok:
            raise InjectError(
                "enum_modules",
                "EnumProcessModules failed (err {})".format(ctypes.get_last_error()),
                ctypes.get_last_error())
        count = needed.value // ctypes.sizeof(wintypes.HMODULE)
        result = []
        for i in range(count):
            hm = modules[i]
            name_buf = ctypes.create_unicode_buffer(512)
            ok_name = psapi.GetModuleBaseNameW(h, hm, name_buf, 512)
            if not ok_name:
                continue
            result.append({
                "name": name_buf.value,
                "base": ctypes.cast(hm, ctypes.c_void_p).value or 0,
                "size": 0,
            })
        return result
    finally:
        _k32.CloseHandle(h)


def find_module(pid, name_lower):
    """在目标进程里按名字（小写、子串）查找模块，返回匹配列表。"""
    name_lower = name_lower.lower()
    return [m for m in enum_modules(pid) if name_lower in m["name"].lower()]


def auto_pick_dll(pid, hook_dir=None):
    """按目标进程位数自动选择 hooks DLL（x64 / x86）。

    hook_dir 默认指向仓库内 tools/omcl_hook。返回 dll 绝对路径，
    找不到匹配位数的 DLL 时抛出 InjectError。
    """
    if hook_dir is None:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        bundled = os.path.join(getattr(sys, "_MEIPASS", root), "tools", "omcl_hook")
        hook_dir = bundled if os.path.isdir(bundled) else os.path.join(root, "tools", "omcl_hook")
    bitness = get_process_bitness(pid)
    suffix = "_x64.dll" if bitness == 64 else "_x86.dll"
    candidate = None
    if os.path.isdir(hook_dir):
        for name in os.listdir(hook_dir):
            if name.lower().endswith(suffix):
                candidate = os.path.join(hook_dir, name)
                break
    if not candidate or not os.path.isfile(candidate):
        raise InjectError(
            "auto_pick_dll",
            "no {} DLL found in {} (run tools/omcl_hook/build.bat)".format(
                suffix, hook_dir))
    return candidate


OMCL_OP_READ = 1
OMCL_OP_WRITE = 2


class OmclRequest64(ctypes.Structure):
    """Matches OmclRequest layout in tools/omcl_hook/omcl_hook.c (x64).

    C layout: int op; int force; void* address; void* buffer;
              unsigned size; unsigned long written; long status;
    自然对齐后为 40 字节（written 位于 offset 28，不是 32）。
    """
    _fields_ = [
        ("op", ctypes.c_int),
        ("force", ctypes.c_int),
        ("address", ctypes.c_uint64),
        ("buffer", ctypes.c_uint64),
        ("size", ctypes.c_uint32),
        ("written", ctypes.c_uint32),
        ("status", ctypes.c_long),
    ]


class OmclRequest32(ctypes.Structure):
    """Matches OmclRequest layout in tools/omcl_hook/omcl_hook.c (x86)."""
    _fields_ = [
        ("op", ctypes.c_int),
        ("force", ctypes.c_int),
        ("address", ctypes.c_uint32),
        ("buffer", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("written", ctypes.c_uint32),
        ("status", ctypes.c_long),
    ]


def _request_struct(bitness):
    return OmclRequest64 if bitness == 64 else OmclRequest32


_k32.GetProcAddress.restype = wintypes.LPVOID
_k32.GetProcAddress.argtypes = [wintypes.HMODULE, wintypes.LPCSTR]

_inject_cache = {}
_inject_lock = __import__("threading").RLock()
_session_cache = {}


class InProcessAccess:
    """在目标进程内执行读写的会话对象。

    首次使用时注入 hooks DLL（按位数自动选型），并通过远程 GetProcAddress
    解析 OmclReadMemory / OmclWriteMemory 在目标进程里的地址，之后每次读写
    都走 CreateRemoteThread 在进程内完成，复用同一 DLL，避免重复注入。
    """

    def __init__(self, pid, dll_path=None):
        self.pid = pid
        self.dll_path = dll_path or auto_pick_dll(pid)
        self.bitness = get_process_bitness(pid)
        self.req_struct = _request_struct(self.bitness)
        self._hm = 0
        self._read_addr = 0
        self._write_addr = 0
        self._ensure_loaded()

    def _open_full(self):
        access = (PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_VM_READ
                  | PROCESS_QUERY_INFORMATION | PROCESS_CREATE_THREAD)
        return _open(self.pid, access)

    def _remote_get_proc_address(self, h, hm, func_name):
        """在目标模块的 PE 导出表中查函数地址。

        不使用远程 GetProcAddress：CreateRemoteThread 的入口只保证首个参数，
        GetProcAddress 需要两个参数，第二个参数（函数名指针）无法可靠传递，
        在目标进程里会返回 0。改为直接读取目标模块的导出目录 RVA，
        解析出的基址+RVA 就是可用的函数入口地址。
        """
        func_addr = self._resolve_export(h, hm, func_name)
        if not func_addr:
            raise InjectError("resolve_export",
                              "export {} not found in module at {:#x}".format(
                                  func_name, hm))
        return func_addr

    def _read_remote(self, h, address, size):
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not _k32.ReadProcessMemory(
                h, ctypes.c_void_p(address), buf, size, ctypes.byref(got)):
            raise InjectError("ReadProcessMemory",
                              "cannot read target image at {:#x} (err {})".format(
                                  address, ctypes.get_last_error()))
        return bytes(buf)

    def _resolve_export(self, h, base, func_name):
        import struct
        e_lfanew = struct.unpack_from(
            "<I", self._read_remote(h, base + 0x3C, 4), 0)[0]
        nt = self._read_remote(h, base + e_lfanew + 4 + 20, 120)
        magic = struct.unpack_from("<H", nt, 0)[0]
        dd_off = 112 if magic == 0x20B else 96
        exp_rva = struct.unpack_from("<I", nt, dd_off)[0]
        if not exp_rva:
            return 0
        exp = self._read_remote(h, base + exp_rva, 40)
        n_names = struct.unpack_from("<I", exp, 24)[0]
        addr_funcs = struct.unpack_from("<I", exp, 28)[0]
        addr_names = struct.unpack_from("<I", exp, 32)[0]
        addr_ords = struct.unpack_from("<I", exp, 36)[0]
        target = func_name.encode("mbcs")
        for i in range(n_names):
            name_rva = struct.unpack_from(
                "<I", self._read_remote(h, base + addr_names + i * 4, 4), 0)[0]
            raw = self._read_remote(h, base + name_rva, len(target) + 1)
            if raw.split(b"\x00", 1)[0] != target:
                continue
            ordinal = struct.unpack_from(
                "<H", self._read_remote(h, base + addr_ords + i * 2, 2), 0)[0]
            func_rva = struct.unpack_from(
                "<I", self._read_remote(h, base + addr_funcs + ordinal * 4, 4), 0)[0]
            return base + func_rva
        return 0

    def _ensure_loaded(self):
        if self._read_addr and self._write_addr:
            return
        with _inject_lock:
            cached = _inject_cache.get(self.pid)
            if cached:
                self._hm, self._read_addr, self._write_addr = cached
                return
            inject_dll(self.pid, self.dll_path)
            hm = self._resolve_loaded_base()
            if not hm:
                raise InjectError("inject_dll",
                                  "{} not loaded in pid {} after injection"
                                  .format(os.path.basename(self.dll_path), self.pid))
            h = self._open_full()
            try:
                read_addr = self._remote_get_proc_address(h, hm, "OmclReadMemory")
                write_addr = self._remote_get_proc_address(h, hm, "OmclWriteMemory")
            finally:
                _k32.CloseHandle(h)
            if not read_addr or not write_addr:
                raise InjectError("resolve_export",
                                  "OmclReadMemory/OmclWriteMemory not found")
            self._hm, self._read_addr, self._write_addr = hm, read_addr, write_addr
            _inject_cache[self.pid] = (hm, read_addr, write_addr)

    def _resolve_loaded_base(self):
        """用 EnumProcessModules 查回 DLL 的真实加载基址。

        LoadLibraryA 的远程线程返回值会带上系统的 ASLR 重定位偏移，并非
        模块在目标地址空间的真实基址，不能直接用于 GetProcAddress。
        """
        want = os.path.basename(self.dll_path).lower()
        for m in enum_modules(self.pid):
            if (m.get("name") or "").lower() == want:
                return m["base"]
        return 0

    def _run_request(self, op, address, data, size, force):
        h = self._open_full()
        req_ptr = None
        buf_ptr = None
        try:
            struct = self.req_struct
            req_size = ctypes.sizeof(struct)
            req_ptr = _k32.VirtualAllocEx(
                h, None, req_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
            buf_ptr = _k32.VirtualAllocEx(
                h, None, max(size, 1), MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
            if not req_ptr or not buf_ptr:
                raise InjectError("VirtualAllocEx",
                                  "cannot allocate remote request (err {})"
                                  .format(ctypes.get_last_error()))

            if op == OMCL_OP_WRITE and data:
                written = ctypes.c_size_t(0)
                src = ctypes.create_string_buffer(bytes(data), size)
                if not _k32.WriteProcessMemory(h, buf_ptr, src, size,
                                               ctypes.byref(written)):
                    raise InjectError("WriteProcessMemory",
                                      "cannot stage write buffer (err {})"
                                      .format(ctypes.get_last_error()))

            req = struct()
            req.op = op
            req.force = 1 if force else 0
            req.address = int(address)
            req.buffer = int(buf_ptr)
            req.size = int(size)
            req.written = 0
            req.status = 0

            req_stage = ctypes.create_string_buffer(ctypes.sizeof(req))
            ctypes.memmove(req_stage, ctypes.byref(req), ctypes.sizeof(req))
            written = ctypes.c_size_t(0)
            if not _k32.WriteProcessMemory(h, req_ptr, req_stage, ctypes.sizeof(req),
                                           ctypes.byref(written)):
                raise InjectError("WriteProcessMemory",
                                  "cannot write request struct (err {})"
                                  .format(ctypes.get_last_error()))

            func_addr = self._read_addr if op == OMCL_OP_READ else self._write_addr
            thread = _k32.CreateRemoteThread(
                h, None, 0, ctypes.c_void_p(func_addr),
                ctypes.c_void_p(req_ptr), 0, None)
            if not thread:
                raise InjectError("CreateRemoteThread",
                                  "cannot run in-process op (err {})"
                                  .format(ctypes.get_last_error()))
            try:
                wait = _k32.WaitForSingleObject(thread, 5000)
                _k32.CloseHandle(thread)
            except Exception:
                _k32.CloseHandle(thread)
                raise
            if wait == WAIT_TIMEOUT:
                raise InjectError(
                    "inprocess_op_timedout",
                    "in-process {} did not finish in 5s".format(
                        "read" if op == OMCL_OP_READ else "write"))

            result = struct()
            if not _k32.ReadProcessMemory(h, req_ptr, ctypes.byref(result),
                                          ctypes.sizeof(result), ctypes.byref(written)):
                raise InjectError("ReadProcessMemory",
                                  "cannot read request result (err {})"
                                  .format(ctypes.get_last_error()))

            if result.status != 0:
                raise InjectError("inprocess_op",
                                  "in-process {} failed status={}".format(
                                      "read" if op == OMCL_OP_READ else "write",
                                      result.status),
                                  result.status)

            processed = int(result.written)
            if op == OMCL_OP_READ:
                out = (ctypes.c_ubyte * processed)()
                if processed:
                    if not _k32.ReadProcessMemory(h, buf_ptr, out, processed,
                                                  ctypes.byref(written)):
                        raise InjectError("ReadProcessMemory",
                                          "cannot copy read bytes back (err {})"
                                          .format(ctypes.get_last_error()))
                return bytes(out)
            return processed
        finally:
            if req_ptr:
                _k32.VirtualFreeEx(h, req_ptr, 0, MEM_RELEASE)
            if buf_ptr:
                _k32.VirtualFreeEx(h, buf_ptr, 0, MEM_RELEASE)
            _k32.CloseHandle(h)

    def read_bytes(self, address, size):
        return self._run_request(OMCL_OP_READ, address, None, size, force=False)

    def force_read_bytes(self, address, size):
        return self._run_request(OMCL_OP_READ, address, None, size, force=True)

    def write_bytes(self, address, data):
        return self._run_request(OMCL_OP_WRITE, address, data, len(data), force=False)

    def force_write_bytes(self, address, data):
        return self._run_request(OMCL_OP_WRITE, address, data, len(data), force=True)


def get_inprocess_access(pid, dll_path=None):
    """返回目标进程的 InProcessAccess 会话（每个 pid 复用一个实例）。"""
    with _inject_lock:
        existing = _session_cache.get(pid)
        if existing is not None:
            return existing
        session = InProcessAccess(pid, dll_path=dll_path)
        _session_cache[pid] = session
        return session




def drop_inprocess_access(pid):
    with _inject_lock:
        _session_cache.pop(pid, None)
        _inject_cache.pop(pid, None)


def drop_all_inprocess_access():
    with _inject_lock:
        _session_cache.clear()
        _inject_cache.clear()