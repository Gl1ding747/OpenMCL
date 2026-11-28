"""OpenMCL 内存读取统一接入口。

把底层 `stealth_memory`（原生 syscall + ReadProcessMemory 回退）封装成一份
干净、可复用的 API，供启动器本体或外部脚本接入目标 Java 进程读取/写入内存。

设计要点
--------
- 无自定义启发式逻辑：只提供“打开进程 -> 枚举区域 -> 读写内存 -> 关闭”这类
  原子能力，坐标定位等业务逻辑由调用方基于这些原语自行实现。
- 用进程句柄池省去反复 OpenProcess 的开销，attach 一次、多次读写。
- 单例入口 `get_memory_access()` 提供“进程 ID -> 读取句柄”的集中管理，
  与主窗口的生命周期绑定：游戏启动时 attach、退出时 detach。

用法示例
--------
    api = get_memory_access()
    api.attach(pid)
    regions = api.regions()
    data = api.read_bytes(addr, 16)
    vals  = api.read_doubles(addr, 8)
    api.write_bytes(addr, payload)
    api.detach()
"""

import ctypes
import threading
from . import stealth_memory as _sm

_PAGE_READWRITE = 0x04
_PAGE_EXECUTE_READWRITE = 0x40
_PAGE_EXECUTE_READ = 0x20
_ERROR_PARTIAL_COPY = 299
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_FREE = 0x10000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
MEM_MAPPED = 0x40000
MEM_IMAGE = 0x1000000
_STATUS_INVALID_PAGE_PROTECTION = 0xC0000045
_FILL_BYTE = 0xFF
_VIRTUAL_PROTECT_FLAGS = {"R": 0x04, "W": 0x04, "X": 0x20,
                          "RW": 0x04, "RX": 0x20, "RWX": 0x40}


class ProcessNotOpenError(RuntimeError):
    """目标进程未通过 attach 打开就尝试读写。"""


class _ProtectError(OSError):
    """VirtualProtectEx 失败时携带错误码与地址，便于上层做降级判断。"""

    def __init__(self, winerr, address, want):
        self.winerr = winerr
        self.address = address
        self.want = want
        if winerr == 87:
            msg = ("WinError 87: cannot change protection at 0x{:X} to 0x{:X}. "
                   "The page is a system-reserved or file-mapped view whose "
                   "protection cannot be raised.").format(address, want)
        elif winerr == 998:
            msg = ("WinError 998: page at 0x{:X} is not accessible (guard, freed, "
                   "or read-only mapped view).").format(address)
        elif winerr == 5:
            msg = ("WinError 5: access denied at 0x{:X}. Run OpenMCL as "
                   "administrator.").format(address)
        else:
            msg = "VirtualProtectEx failed at 0x{:X} (want 0x{:X}, err {})".format(
                address, want, winerr)
        super().__init__(winerr, msg)
        self.winerror = winerr


class MappedWriteError(OSError):
    """无法写入 MAPPED 只读视图时的明确错误。"""


class SystemPageError(OSError):
    """目标是系统共享/受保护页（如 KUSER_SHARED_DATA）时的明确错误。"""


def _in_shared_user_data(address, size=0):
    """判断 [address, address+size) 是否落在 SharedUserData 系统只读区。"""
    start, end = 0x7FFE0000, 0x7FFF0000
    return address < end and address + size > start


def _split_page_writes(address, size):
    """把 [address, address+size) 按 4KB 页边界切成若干段。"""
    pos = int(address)
    end = pos + size
    while pos < end:
        chunk_end = min((pos // 0x1000 + 1) * 0x1000, end)
        yield pos, chunk_end - pos
        pos = chunk_end


_USER_ADDR_LIMIT = 0x7FFFFFFEFFFF if ctypes.sizeof(ctypes.c_void_p) == 8 else 0xFFFFFFFF
_MAX_REGION_END = 0x7FFFFFFF0000 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0x7FFF0000


def _check_user_address(address, size=0):
    """地址合法性前置校验，避免 WinError 87（参数错误）这类模糊报错。"""
    if address < 0x10000:
        raise ValueError(
            "address 0x{:X} is below 0x10000 (reserved/lookup area), cannot be accessed".format(address))
    if address > _USER_ADDR_LIMIT:
        raise ValueError(
            "address 0x{:X} exceeds user-space limit 0x{:X} for {}-bit process".format(
                address, _USER_ADDR_LIMIT, ctypes.sizeof(ctypes.c_void_p) * 8))
    if size and address + size > _MAX_REGION_END:
        raise ValueError(
            "range 0x{:X}-0x{:X} exceeds the user-space limit".format(
                address, address + size))


class MemoryApi:
    """基于一个目标进程的内存读写句柄，提供类型化读写。"""

    def __init__(self):
        self._pid = None
        self._handle = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @property
    def pid(self):
        return self._pid

    @property
    def is_open(self):
        return self._handle is not None

    def attach(self, pid, access_flags=None):
        """打开指定 PID 的进程，建立可复用句柄。

        支持静默 syscall 读取；若该 API 关闭了句柄池，也可退化为每次
        OpenProcess（）调用以便兼容只读权限场景。返回 self 便于链式调用。
        """
        self.detach()
        pid = int(pid)
        flags = access_flags or (
            _sm.PROCESS_VM_READ
            | _sm.PROCESS_VM_WRITE
            | _sm.PROCESS_VM_OPERATION
            | _sm.PROCESS_QUERY_INFORMATION
        )
        handle = _sm._k32.OpenProcess(flags, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._pid = pid
        self._handle = handle
        return self

    def detach(self):
        if self._handle:
            _sm._k32.CloseHandle(self._handle)
            self._handle = None
        self._pid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.detach()
        return False

    # ------------------------------------------------------------------
    # 区域枚举
    # ------------------------------------------------------------------
    def regions(self, alive_only=True):
        """返回该进程已提交、可读的内存区域列表。

        每项含 base, size, protect, mem_type, kind。kind 为
        CODE / IMAGE / MAPPED / HEAP / STACK / PRIVATE。
        """
        from ctypes import wintypes
        if not self._handle:
            raise ProcessNotOpenError("process not attached")
        regions = []
        addr = 0
        mbi = _sm.MEMORY_BASIC_INFORMATION()
        while True:
            ret = _sm._k32.VirtualQueryEx(
                wintypes.HANDLE(self._handle),
                ctypes.c_void_p(addr),
                ctypes.byref(mbi),
                ctypes.sizeof(mbi),
            )
            if not ret:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize or 0
            if size == 0:
                break
            kind = _sm._classify_region(mbi.State, mbi.Type, mbi.Protect, size)
            if kind and (not alive_only or mbi.State == _sm.MEM_COMMIT):
                regions.append({
                    "base": base,
                    "size": size,
                    "protect": mbi.Protect,
                    "mem_type": mbi.Type,
                    "kind": kind,
                })
            next_addr = base + size
            if next_addr <= addr:
                break
            addr = next_addr
        return regions

    def readable_regions(self):
        """已提交且可读的内存区域（供扫坐标/特征时过滤候选区）。"""
        return [r for r in self.regions() if r["protect"] & 0x40  # RWX
                or r["protect"] & 0x04  # RW
                or r["protect"] & 0x02]  # R

    # ------------------------------------------------------------------
    # 原始读写
    # ------------------------------------------------------------------
    def _require_handle(self):
        if not self._handle:
            raise ProcessNotOpenError("process not attached")

    def read_bytes(self, address, size):
        """读取 size 字节，返回 bytes。权限不足或地址越界抛异常。"""
        self._require_handle()
        if size == 0:
            return b""
        return self._read_raw(address, size)

    def _read_raw(self, address, size):
        buf = (ctypes.c_ubyte * size)()
        read = ctypes.c_size_t(0)
        ok = _sm._k32.ReadProcessMemory(
            ctypes.wintypes.HANDLE(self._handle),
            ctypes.wintypes.LPVOID(address),
            buf, size, ctypes.byref(read),
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_PARTIAL_COPY and read.value:
                return bytes(buf[:read.value])
            raise ctypes.WinError(err)
        return bytes(buf[:read.value])

    def write_bytes(self, address, data):
        """写入 data(bytes)，返回成功写出的字节数。"""
        written = self._write_raw(address, data)
        if written != len(data):
            raise IOError("short write: wanted {} bytes, got {}".format(
                len(data), written))
        return written

    def _write_raw(self, address, data):
        self._require_handle()
        if not data:
            return 0
        buf = (ctypes.c_ubyte * len(data))(*data)
        written = ctypes.c_size_t(0)
        ok = _sm._k32.WriteProcessMemory(
            ctypes.wintypes.HANDLE(self._handle),
            ctypes.wintypes.LPVOID(address),
            buf, len(data), ctypes.byref(written),
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_PARTIAL_COPY:
                return written.value
            raise ctypes.WinError(err)
        return written.value

    # ------------------------------------------------------------------
    # 强制写入（force 模式）
    # ------------------------------------------------------------------
    def page_info(self, address):
        """查询地址所在页的状态与保护属性，返回 {base, size, state, protect, type}。"""
        self._require_handle()
        from ctypes import wintypes
        mbi = _sm.MEMORY_BASIC_INFORMATION()
        ret = _sm._k32.VirtualQueryEx(
            wintypes.HANDLE(self._handle),
            ctypes.c_void_p(int(address)),
            ctypes.byref(mbi),
            ctypes.sizeof(mbi),
        )
        if not ret:
            raise ctypes.WinError(ctypes.get_last_error())
        base = mbi.BaseAddress or 0
        return {
            "base": base,
            "size": (base + (mbi.RegionSize or 0)) - int(address),
            "state": mbi.State,
            "protect": mbi.Protect,
            "type": mbi.Type,
        }

    def _protect(self, address, size, new_protect):
        """对整段地址改页保护（可跨页），返回各段的旧保护值列表。"""
        old = []
        for seg_addr, seg_size in _split_page_writes(address, size):
            old_prot = ctypes.c_uint32(0)
            ok = _sm._k32.VirtualProtectEx(
                ctypes.wintypes.HANDLE(self._handle),
                ctypes.wintypes.LPVOID(seg_addr),
                ctypes.c_size_t(seg_size),
                ctypes.c_uint32(new_protect),
                ctypes.byref(old_prot),
            )
            if not ok:
                err = ctypes.get_last_error()
                self._restore_protect(old)
                raise _ProtectError(err, seg_addr, new_protect)
            old.append((seg_addr, seg_size, old_prot.value))
        return old

    def _restore_protect(self, old):
        for seg_addr, seg_size, prot in old:
            try:
                prev = ctypes.c_uint32(0)
                _sm._k32.VirtualProtectEx(
                    ctypes.wintypes.HANDLE(self._handle),
                    ctypes.wintypes.LPVOID(seg_addr),
                    ctypes.c_size_t(seg_size),
                    ctypes.c_uint32(prot),
                    ctypes.byref(prev),
                )
            except Exception:
                pass

    def force_write_bytes(self, address, data):
        """强制写入：忽略现有页保护，必要时临时改为可写并还原。

        适用于只读页 / 代码页 / 不可写堆页等常规 write_bytes 会被拒绝的目标。
        流程：按 4KB 页拆分，逐页查询保护 -> 临时放宽为 RW / RWX -> 写入该页
        对应片段 -> 还原该页保护。

        MAPPED（文件映射视图）只读页无法通过 VirtualProtectEx 提权（内核返回
        STATUS_INVALID_PAGE_PROTECTION / WinError 87），此时依次降级：
          1) 直接写入（若该视图底层 section 本身可写，会成功）
          2) 失败则抛出 MappedWriteError，说明是映射视图限制
        返回实际写入的字节数。
        """
        self._require_handle()
        if not data:
            return 0
        address = int(address)
        _check_user_address(address, len(data))
        pos = 0
        while pos < len(data):
            cur = address + pos
            info = self.page_info(cur)
            if info["state"] != _sm.MEM_COMMIT:
                raise OSError("address {:X} is not committed memory".format(cur))
            end = address + len(data)
            region_end = info["base"] + (info["size"] if info["size"] else (end - cur))
            page_end = min(region_end, (cur // 0x1000 + 1) * 0x1000, end)
            seg_size = page_end - cur
            if seg_size <= 0:
                raise OSError("cannot determine segment size at {:X}".format(cur))
            chunk = data[pos:pos + seg_size]
            self._force_write_segment(cur, seg_size, chunk, info)
            pos += seg_size
        return len(data)

    def _force_write_segment(self, address, size, chunk, info):
        """写入单个页内片段，按页类型选择策略。"""
        protect = info["protect"]
        executable = bool(protect & 0xF0)
        want = _PAGE_EXECUTE_READWRITE if executable else _PAGE_READWRITE
        guarded = bool(protect & PAGE_GUARD)

        if protect & 0x04 and not guarded:
            self._write_or_short(address, chunk, size)
            return

        try:
            old = self._protect(address, size, want)
        except _ProtectError as exc:
            if exc.winerr in (87, 998):
                if _in_shared_user_data(address, size):
                    raise SystemPageError(
                        "0x{:X} is inside SharedUserData (0x7FFE0000-0x7FFF0000), a "
                        "system read-only page shared by all processes; it cannot be "
                        "written by any process.".format(address))
                if self._write_via_syscall(address, chunk, size, info, want):
                    return
                if self._is_mapped(info):
                    self._write_mapped(address, chunk, size, info)
                    return
            raise

        try:
            self._write_or_short(address, chunk, size)
        finally:
            self._restore_protect(old)

    def _is_mapped(self, info):
        return info.get("type") == MEM_MAPPED

    def _write_or_short(self, address, chunk, size):
        """写入 chunk；遇到 299 部分写时从断点继续写剩余字节，直到写完或零进度。"""
        total = len(chunk)
        done = 0
        while done < total:
            written = self._write_raw(address + done, chunk[done:])
            if written <= 0:
                raise IOError(
                    "short write at {:X}: wanted {}, got {} (remaining {} bytes "
                    "could not be written; the page may be uncommitted or guarded)".format(
                        address + done, size, done, total - done))
            done += written
        if done != size:
            raise IOError("short write at {:X}: wanted {}, got {}".format(
                address, size, done))
        return done

    def _write_mapped(self, address, chunk, size, info):
        """MAPPED 只读视图：先直写，再尝试原生 syscall 提权，最后给出明确错误。"""
        try:
            self._write_or_short(address, chunk, size)
            return
        except Exception:
            pass

        if self._native_protect(address, size):
            try:
                self._write_or_short(address, chunk, size)
                return
            finally:
                self._restore_mapped(address, size, info["protect"])

        raise MappedWriteError(
            "cannot write MAPPED (file-mapped) read-only view at 0x{:X} "
            "(size 0x{:X}, protect 0x{:X}). Windows does not allow raising write "
            "access on a mapped view after it was created; the underlying section "
            "was opened read-only. Pick a writable address instead.".format(
                address, size, info["protect"]))

    def _native_protect(self, address, size):
        """尝试用 NtProtectVirtualMemory 原生 syscall 改保护。"""
        try:
            nt = ctypes.WinDLL("ntdll")
            nt.NtProtectVirtualMemory.restype = ctypes.c_long
            nt.NtProtectVirtualMemory.argtypes = [
                ctypes.wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ]
            base = ctypes.c_void_p(address)
            span = ctypes.c_size_t(size)
            newp = ctypes.c_ulong(_PAGE_READWRITE)
            oldp = ctypes.c_ulong(0)
            status = nt.NtProtectVirtualMemory(
                ctypes.wintypes.HANDLE(self._handle),
                ctypes.byref(base), ctypes.byref(span),
                newp, ctypes.byref(oldp))
        except Exception:
            return False
        if status != 0:
            return False
        self._mapped_old = (address, size, oldp.value)
        return True

    def _write_via_syscall(self, address, chunk, size, info, want):
        """VirtualProtectEx 失败时的通用兜底：原生 NtProtectVirtualMemory 提权写。

        对 MAPPED 只读视图与部分受保护页，VirtualProtectEx 会返回 87；改用
        NtProtectVirtualMemory 往往能成功提权。成功写入则返回 True，失败返回 False
        由调用方继续走其它降级路径。
        """
        try:
            nt = ctypes.WinDLL("ntdll")
            nt.NtProtectVirtualMemory.restype = ctypes.c_long
            nt.NtProtectVirtualMemory.argtypes = [
                ctypes.wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ]
            nt.NtWriteVirtualMemory.restype = ctypes.c_long
            base = ctypes.c_void_p(address)
            span = ctypes.c_size_t(size)
            oldp = ctypes.c_ulong(0)
            status = nt.NtProtectVirtualMemory(
                ctypes.wintypes.HANDLE(self._handle),
                ctypes.byref(base), ctypes.byref(span),
                ctypes.c_ulong(want), ctypes.byref(oldp))
        except Exception:
            return False
        if status != 0:
            return False
        written_ok = False
        try:
            self._write_or_short(address, chunk, size)
            written_ok = True
        except Exception:
            written_ok = False
        finally:
            try:
                rb = ctypes.c_void_p(address)
                rs = ctypes.c_size_t(size)
                prev = ctypes.c_ulong(0)
                nt.NtProtectVirtualMemory(
                    ctypes.wintypes.HANDLE(self._handle),
                    ctypes.byref(rb), ctypes.byref(rs),
                    ctypes.c_ulong(oldp.value), ctypes.byref(prev))
            except Exception:
                pass
        return written_ok

    def _restore_mapped(self, address, size, protect):
        try:
            self._protect(address, size, protect)
        except Exception:
            pass

    def force_write_values(self, address, values, kind="double"):
        """按类型批量强制写入：kind 取 byte/int/uint/long/pointer/float/double。"""
        fmt = {
            "byte": ("c_ubyte", 1), "int": ("c_int32", 4), "uint": ("c_uint32", 4),
            "long": ("c_int64", 8), "pointer": ("c_void_p", 8),
            "float": ("c_float", 4), "double": ("c_double", 8),
        }
        if kind not in fmt:
            raise ValueError("unsupported kind: {}".format(kind))
        ctype_name, unit = fmt[kind]
        ctypes_arr = getattr(ctypes, ctype_name) * len(values)
        buf = ctypes_arr(*[int(v) if kind in ("byte", "int", "uint", "long", "pointer")
                           else float(v) for v in values])
        return self.force_write_bytes(address, memoryview(buf).tobytes())

    def is_writable(self, address):
        """判断该页是否本身就可写（用于 force 模式的前置说明）。"""
        try:
            return bool(self.page_info(address)["protect"] & 0x04)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 强制读取（force 模式）
    # ------------------------------------------------------------------
    def force_read_bytes(self, address, size, fill=_FILL_BYTE):
        """强制读取：[address, address+size) 内逐页处理，尽量读到每一字节。

        与 read_bytes 的区别：不会因为中途某页未提交 / 不可读而整体失败
        （即不会抛出 WinError 299）。逐页流程：
          - 未提交（reserve/free）的页：直接填 fill 字节
          - 已提交但 PAGE_NOACCESS / PAGE_GUARD：临时放宽保护后读取
          - 0 长度保护（仅 execute 页）：临时加读权限后读取
        任何仍失败或越界的片段都以 fill 填充，绝不抛异常。
        返回长度恒等于 size 的 bytes。
        """
        self._require_handle()
        if size <= 0:
            return b""
        address = int(address)
        end = address + size
        if address >= _MAX_REGION_END:
            return bytes([fill]) * size
        end = min(end, _MAX_REGION_END)
        out = bytearray()
        pos = address
        while pos < end:
            page_end = min((pos // 0x1000 + 1) * 0x1000, end)
            seg_size = page_end - pos
            out.extend(self._force_read_segment(pos, seg_size, fill))
            pos = page_end
        if len(out) < size:
            out.extend(bytes([fill]) * (size - len(out)))
        return bytes(out)

    def _force_read_segment(self, address, size, fill):
        """读取单个页内片段；失败时整段填充 fill。"""
        try:
            info = self.page_info(address)
        except Exception:
            return bytes([fill]) * size
        if info["state"] != MEM_COMMIT:
            return bytes([fill]) * size

        protect = info["protect"]
        if protect & PAGE_GUARD or protect == PAGE_NOACCESS:
            want = _PAGE_EXECUTE_READ if (protect & 0xF0) else _PAGE_READWRITE
            try:
                old = self._protect(address, size, want)
            except Exception:
                return bytes([fill]) * size
            try:
                return self._read_partial(address, size, fill)
            finally:
                self._restore_protect(old)

        readable = bool(protect & (_PAGE_READWRITE | _PAGE_EXECUTE_READWRITE
                                   | _PAGE_EXECUTE_READ | 0x02))
        if readable:
            return self._read_partial(address, size, fill)

        want = _PAGE_EXECUTE_READWRITE if (protect & 0xF0) else _PAGE_READWRITE
        try:
            old = self._protect(address, size, want)
        except Exception:
            return bytes([fill]) * size
        try:
            return self._read_partial(address, size, fill)
        finally:
            self._restore_protect(old)

    def _read_partial(self, address, size, fill):
        """分段读取，容忍 299 只读到一部分，剩余部分填充。"""
        got = bytearray()
        while len(got) < size:
            try:
                chunk = self._read_raw(address + len(got), size - len(got))
            except Exception:
                break
            if not chunk:
                break
            got.extend(chunk)
        if len(got) < size:
            got.extend(bytes([fill]) * (size - len(got)))
        return bytes(got)

    def force_read_values(self, address, count, kind="double", fill=_FILL_BYTE):
        """按类型批量强制读取，返回数值列表（kind 同 force_write_values）。"""
        fmt = {
            "byte": ("c_ubyte", 1), "int": ("c_int32", 4), "uint": ("c_uint32", 4),
            "long": ("c_int64", 8), "pointer": ("c_void_p", 8),
            "float": ("c_float", 4), "double": ("c_double", 8),
        }
        if kind not in fmt:
            raise ValueError("unsupported kind: {}".format(kind))
        ctype_name, unit = fmt[kind]
        raw = self.force_read_bytes(address, count * unit, fill=fill)
        arr = (getattr(ctypes, ctype_name) * count).from_buffer_copy(raw)
        if kind == "pointer":
            return [int(arr[i]) if arr[i] else 0 for i in range(count)]
        return [arr[i] for i in range(count)]

    def is_readable(self, address):
        """判断该页是否本身就可读。"""
        try:
            protect = self.page_info(address)["protect"]
            return bool(protect & (_PAGE_READWRITE | _PAGE_EXECUTE_READWRITE
                                   | _PAGE_EXECUTE_READ | 0x02))
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 类型化读取
    # ------------------------------------------------------------------
    def read_byte(self, address):
        return self.read_bytes(address, 1)[0]

    def read_int(self, address):
        return ctypes.c_int32.from_buffer_copy(self.read_bytes(address, 4)).value

    def read_uint(self, address):
        return ctypes.c_uint32.from_buffer_copy(self.read_bytes(address, 4)).value

    def read_long(self, address):
        return ctypes.c_int64.from_buffer_copy(self.read_bytes(address, 8)).value

    def read_pointer(self, address):
        return ctypes.c_void_p.from_buffer_copy(self.read_bytes(address, 8)).value

    def read_float(self, address):
        return ctypes.c_float.from_buffer_copy(self.read_bytes(address, 4)).value

    def read_double(self, address):
        return ctypes.c_double.from_buffer_copy(self.read_bytes(address, 8)).value

    def read_doubles(self, address, count):
        msg = "read_doubles expects count bytes "
        if count < 0:
            raise ValueError("negative count")
        raw = self.read_bytes(address, count * 8)
        if len(raw) != count * 8:
            raise IOError(
                "short read: wanted {} bytes, got {}".format(count * 8, len(raw)))
        arr = (ctypes.c_double * count).from_buffer_copy(raw)
        return [arr[i] for i in range(count)]

    def read_cstring(self, address, max_len=1024):
        """读取以 NUL 结尾的 UTF-8/ANSI 字符串（含与安全上限）。"""
        raw = self.read_bytes(address, max_len)
        if raw is None:
            return ""
        idx = raw.find(b"\x00")
        if idx >= 0:
            raw = raw[:idx]
        try:
            return raw.decode("utf-8", "replace")
        except Exception:
            return raw.decode("latin-1", "replace")


# ----------------------------------------------------------------------
# 全局接入口：集中管理“实例 -> 内存句柄”
# ----------------------------------------------------------------------
class MemoryAccess:
    """按 (pid) 缓存 MemoryApi 的统一入口。

    主窗口在游戏启动/停止时调用 attach / detach；外部脚本可通过
    instance 方法拿到与某实例绑定的 api，不必关心 PID 细节。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._by_pid = {}

    def _api_for_pid(self, pid):
        with self._lock:
            api = self._by_pid.get(pid)
            if api is None:
                api = MemoryApi()
                self._by_pid[pid] = api
            return api

    def attach(self, pid):
        api = self._api_for_pid(pid)
        if not api.is_open:
            api.attach(pid)
        return api

    def get(self, pid):
        """返回已打开的 api，未打开则返回 None（不自动拉起）。"""
        api = self._by_pid.get(pid)
        if api is not None and api.is_open:
            return api
        return None

    def detach(self, pid):
        with self._lock:
            api = self._by_pid.pop(pid, None)
        if api is not None:
            api.detach()

    def detach_all(self):
        with self._lock:
            apis = list(self._by_pid.values())
            self._by_pid.clear()
        for api in apis:
            api.detach()


_default_access = None
_default_lock = threading.Lock()


def get_memory_access():
    """返回进程级单例 MemoryAccess，作为全项目的统一内存接入口。"""
    global _default_access
    if _default_access is None:
        with _default_lock:
            if _default_access is None:
                _default_access = MemoryAccess()
    return _default_access