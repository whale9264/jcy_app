# -*- coding: utf-8 -*-
"""MuMu 模拟器生命周期管理。

启动时只启动指定实例；完成后关闭全部实例、主程序及 MuMu 相关用户态进程。
只管理进程，不涉及账号数据，不删除模拟器或 App 数据。
"""
from __future__ import annotations

import json
import os
import shutil
import string
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, Tuple


ENV_MUMU_DIR = "JCY_MUMU_DIR"
ENV_ADB_PATH = "JCY_ADB_PATH"
ENV_MANAGER_PATH = "JCY_MUMU_MANAGER"

# MuMu 不同版本的子目录布局：nx_main 出现在 MuMu 12 / 新版，
# shell 出现在 MuMu 6 / 旧版，nx_device\shell 出现在部分 v5 版本。
_TOOL_SUBDIRS = (
    "",
    "nx_main",
    "shell",
    os.path.join("nx_device", "shell"),
    os.path.join("nx_device", "adb"),
    os.path.join("nx_main", "adb"),
)


def program_dir() -> Path:
    """本程序所在目录：打包后为 exe 所在目录，源码运行为脚本目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _existing_file(path) -> str:
    if not path:
        return ""
    try:
        text = str(path).strip().strip('"')
        if not text:
            return ""
        p = Path(os.path.expandvars(os.path.expanduser(text)))
        return str(p) if p.is_file() else ""
    except (OSError, ValueError):
        return ""


def _tools_under(base: Path) -> Tuple[str, str]:
    """在给定目录（MuMu 根目录或 nx_main / shell 等子目录）里找 MuMuManager 与 adb。"""
    manager = ""
    adb = ""
    for sub in _TOOL_SUBDIRS:
        try:
            d = base / sub if sub else base
            if not d.is_dir():
                continue
            if not manager:
                manager = _existing_file(d / "MuMuManager.exe")
            if not adb:
                adb = _existing_file(d / "adb.exe")
        except OSError:
            continue
    return manager, adb


def _registry_mumu_dirs() -> list:
    """从 Windows 卸载信息里找出 MuMu 的安装目录（不依赖固定盘符）。"""
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore
    except ImportError:
        return []
    dirs = []
    roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )

    def _value(key, name):
        try:
            return str(winreg.QueryValueEx(key, name)[0] or "")
        except OSError:
            return ""

    for hive, sub in roots:
        try:
            with winreg.OpenKey(hive, sub) as root:
                index = 0
                while True:
                    try:
                        name = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(root, name) as item:
                            display = _value(item, "DisplayName")
                            publisher = _value(item, "Publisher")
                            location = _value(item, "InstallLocation").strip().strip('"')
                            icon = _value(item, "DisplayIcon").strip().strip('"')
                            uninstall = _value(item, "UninstallString").strip().strip('"')
                    except OSError:
                        continue
                    text = (display + " " + name + " " + location).lower()
                    is_mumu = "mumu" in text or ("netease" in publisher.lower() and "模拟器" in display)
                    if not is_mumu:
                        continue
                    for raw in (location, icon, uninstall):
                        if not raw:
                            continue
                        try:
                            p = Path(raw)
                            if p.is_file():
                                p = p.parent
                            if p.is_dir():
                                dirs.append(str(p))
                        except OSError:
                            continue
        except OSError:
            continue
    return dirs


def _running_mumu_dirs() -> list:
    """从当前运行的 MuMu 进程（如 MuMuNxMain.exe / MuMuPlayer.exe）反推安装目录。"""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        process_query_limited_information = 0x1000
        capacity = 4096
        pids = (wintypes.DWORD * capacity)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcesses(ctypes.byref(pids), ctypes.sizeof(pids), ctypes.byref(needed)):
            return []
        count = needed.value // ctypes.sizeof(wintypes.DWORD)
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        dirs = []
        for i in range(count):
            pid = pids[i]
            if not pid:
                continue
            handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
            if not handle:
                continue
            try:
                size.value = len(buf)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe = Path(buf.value)
                    if exe.name.lower().startswith("mumu"):
                        dirs.append(str(exe.parent))
            finally:
                kernel32.CloseHandle(handle)
        return dirs
    except Exception:
        return []


def _common_mumu_dirs() -> list:
    """各磁盘上常见的 MuMu 安装位置（不写死盘符与目录名）。"""
    roots = []
    if os.name == "nt":
        try:
            import ctypes

            mask = ctypes.windll.kernel32.GetLogicalDrives()
            for i, letter in enumerate(string.ascii_uppercase):
                if mask & (1 << i):
                    drive = letter + ":\\"
                    if ctypes.windll.kernel32.GetDriveTypeW(drive) in (2, 3):  # 可移动 / 本地硬盘
                        roots.append(Path(drive))
        except Exception:
            pass
    else:
        roots.append(Path("/"))
    patterns = (
        "MuMuPlayer*",
        "Netease/MuMuPlayer*",
        "Program Files/Netease/MuMuPlayer*",
        "Program Files (x86)/Netease/MuMuPlayer*",
        "Program Files/MuMuPlayer*",
        "Program Files (x86)/MuMuPlayer*",
    )
    dirs = []
    for root in roots:
        for pattern in patterns:
            try:
                dirs.extend(str(p) for p in root.glob(pattern) if p.is_dir())
            except OSError:
                continue
    for env_name in ("LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(env_name, "").strip()
        if not base:
            continue
        for pattern in ("Programs/MuMuPlayer*", "Netease/MuMuPlayer*"):
            try:
                dirs.extend(str(p) for p in Path(base).glob(pattern) if p.is_dir())
            except OSError:
                continue
    return dirs


def _candidate_base_dirs() -> list:
    """按优先级返回可能包含 MuMu 工具的目录（已去重，仅保留存在的目录）。"""
    raw = []
    env_dir = os.environ.get(ENV_MUMU_DIR, "").strip().strip('"')
    if env_dir:
        raw.append(env_dir)
    for env_name in (ENV_MANAGER_PATH, ENV_ADB_PATH):
        value = _existing_file(os.environ.get(env_name, ""))
        if value:
            raw.append(str(Path(value).parent))
            raw.append(str(Path(value).parent.parent))

    # 1) 相对程序自身：同目录、同级、上级与上两级里找 MuMuPlayer*，
    #    方便把程序和 MuMu 放在同一个文件夹/相邻目录随身携带。
    me = program_dir()
    ancestors = (me, me.parent, me.parent.parent)
    for ancestor in ancestors:
        try:
            if not ancestor.is_dir():
                continue
        except OSError:
            continue
        raw.append(str(ancestor))
        for pattern in (
            "MuMuPlayer*",
            "Netease/MuMuPlayer*",
            "Program Files/Netease/MuMuPlayer*",
            "Program Files (x86)/Netease/MuMuPlayer*",
        ):
            try:
                raw.extend(str(p) for p in ancestor.glob(pattern) if p.is_dir())
            except OSError:
                continue

    # 2) 注册表卸载信息  3) 正在运行的 MuMu 进程  4) 常见安装目录
    raw.extend(_registry_mumu_dirs())
    raw.extend(_running_mumu_dirs())
    raw.extend(_common_mumu_dirs())

    result = []
    seen = set()
    for item in raw:
        try:
            p = Path(item)
            if p.is_file():
                p = p.parent
            variants = [p]
            if p.name.lower() in ("nx_main", "shell", "nx_device"):
                variants.append(p.parent)
        except OSError:
            continue
        for v in variants:
            try:
                if not v.is_dir():
                    continue
                key = os.path.normcase(os.path.normpath(str(v)))
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            result.append(v)
    return result


def detect_mumu_tools(adb_path: str = "", manager_path: str = "") -> Tuple[str, str]:
    """自动定位 (MuMuManager.exe, adb.exe)，找不到时对应项为空字符串。

    优先级：显式传入的路径 / 环境变量 → 同目录互补 → 相对程序目录 →
    注册表 → 运行中的 MuMu 进程 → 各磁盘常见位置 → PATH。
    """
    manager = ""
    adb = ""

    explicit_adb = _existing_file(adb_path)
    explicit_manager = _existing_file(manager_path)
    env_adb = _existing_file(os.environ.get(ENV_ADB_PATH, ""))
    env_manager = _existing_file(os.environ.get(ENV_MANAGER_PATH, ""))

    if env_manager:
        manager = env_manager
    if env_adb:
        adb = env_adb
    if explicit_manager and not manager:
        manager = explicit_manager
    if explicit_adb and not adb:
        adb = explicit_adb

    # 同一目录里的另一件工具直接互补，省一次磁盘扫描。
    if adb and not manager:
        try:
            manager = _existing_file(Path(adb).parent / "MuMuManager.exe")
        except OSError:
            manager = ""
    if manager and not adb:
        try:
            adb = _existing_file(Path(manager).parent / "adb.exe")
        except OSError:
            adb = ""
    if manager and not adb:
        # adb 可能位于 nx_main 旁边的 nx_device\shell 等子目录。
        try:
            manager, sibling_adb = _tools_under(Path(manager).parent.parent)
            adb = adb or sibling_adb
        except OSError:
            pass

    if not (manager and adb):
        for base in _candidate_base_dirs():
            found_manager, found_adb = _tools_under(base)
            if not manager and found_manager:
                manager = found_manager
            if not adb and found_adb:
                adb = found_adb
            if manager and adb:
                break

    if not adb:
        for name in ("adb.exe", "adb"):
            found = shutil.which(name)
            if found and Path(found).is_file():
                adb = found
                break
    if not manager:
        found = shutil.which("MuMuManager.exe")
        if found and Path(found).is_file():
            manager = found
    return manager, adb


def detect_manager(adb_path: str = "") -> str:
    return detect_mumu_tools(adb_path=adb_path)[0]


def detect_adb(adb_path: str = "") -> str:
    return detect_mumu_tools(adb_path=adb_path)[1]


def _hidden_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _clean_child_env() -> dict:
    """不给外部程序传递 PyInstaller 的私有环境变量。"""
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper.startswith("_PYI_") or upper in ("_MEIPASS", "_MEIPASS2"):
            env.pop(key, None)
    return env


@contextmanager
def _external_child_environment():
    """在启动外部程序期间暂时去掉 PyInstaller 设置的 DLL 搜索目录。

    PyInstaller onedir 启动器会 SetDllDirectory 到自身 _internal，
    该设置会被子进程继承。直接由冻结程序拉起 MuMuManager 时，MuMu 的
    Qt 进程会多搜到一个包含不同版本 VC 运行库的目录，出现过
    MuMuNxMainCore.dll 启动崩溃弹窗。只在创建外部进程的短暂窗口内
    清除，返回后立即恢复，不影响本程序自己加载后面的扩展模块。
    """
    env = _clean_child_env()
    restore = None
    k32 = None
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            buf = ctypes.create_unicode_buffer(32768)
            n = k32.GetDllDirectoryW(len(buf), buf)
            if n and buf.value:
                restore = buf.value
                k32.SetDllDirectoryW(None)
        yield env
    finally:
        if restore is not None and k32 is not None:
            k32.SetDllDirectoryW(ctypes.c_wchar_p(restore))


def _powershell_exe() -> str:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("powershell.exe") or "powershell.exe"


def _trace(message: str) -> None:
    """可选的生命周期调试记录；仅当显式设置 JCY_MUMU_TRACE 时写入。"""
    path = os.environ.get("JCY_MUMU_TRACE", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s [pid=%s] %s\n" % (time.strftime("%H:%M:%S"), os.getpid(), message))
    except Exception:
        pass


class MuMuController:
    """用 MuMu 官方命令行启动/隐藏/关闭，并清理 MuMu 用户态进程。

    - hide_window 只隐藏模拟器窗口，不改变 App 状态；
    - launch 只启动指定实例；
    - shutdown 先用官方命令关闭全部实例，再退出 MuMu 主程序及其子进程；
    - 绝不使用 delete / 清数据 / am force-stop。
    """

    def __init__(self, manager_path: str, device_index: int = 0, adb_path: str = "", serial: str = ""):
        self.manager_path = str(manager_path or "").strip()
        self.device_index = int(device_index)
        self.adb_path = adb_path
        self.adb_serial = str(serial or "").strip()
        self.last_error = ""

    @property
    def available(self) -> bool:
        p = self.manager_path
        return bool(p) and (Path(p).is_file() or shutil.which(p) is not None)

    def _run(self, args, timeout: float = 25.0) -> Tuple[int, str, str]:
        if not self.available:
            raise RuntimeError("未找到 MuMuManager.exe，无法管理 MuMu 模拟器生命周期。")
        try:
            with _external_child_environment() as env:
                cp = subprocess.run(
                    [self.manager_path] + [str(a) for a in args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                    env=env,
                    **_hidden_kwargs(),
                )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("MuMuManager 命令超时：%s" % " ".join(map(str, args))) from exc
        except OSError as exc:
            raise RuntimeError("无法运行 MuMuManager：%s" % exc) from exc
        return cp.returncode, cp.stdout.decode("utf-8", "replace"), cp.stderr.decode("utf-8", "replace")

    @staticmethod
    def _json_from(text: str) -> Optional[dict]:
        text = text.strip()
        if not text:
            return None
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end < start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def info(self) -> Optional[dict]:
        rc, out, err = self._run(["info", "-v", str(self.device_index)], timeout=12.0)
        data = self._json_from(out)
        if data is None:
            self.last_error = (err or out).strip()[:300]
            return None
        # 个别版本会返回 {"0": {...}}，统一取出单个实例。
        if str(self.device_index) in data and isinstance(data[str(self.device_index)], dict):
            data = data[str(self.device_index)]
        return data

    def is_running(self) -> bool:
        try:
            data = self.info()
        except Exception as exc:
            self.last_error = str(exc)
            return False
        if not data:
            return False
        return bool(data.get("is_process_started")) and data.get("pid") not in (0, "0", None)

    def is_booted(self) -> bool:
        try:
            data = self.info()
        except Exception:
            return False
        return bool(data and data.get("is_android_started"))

    def name(self) -> str:
        try:
            data = self.info() or {}
            return str(data.get("name") or "")
        except Exception:
            return ""

    def launch(self) -> dict:
        rc, out, err = self._run(["control", "-v", str(self.device_index), "launch"], timeout=25.0)
        data = self._json_from(out)
        if data is None:
            # 新版可能只输出文本，rc=0 也视为已发出启动命令。
            data = {"errcode": 0 if rc == 0 else rc, "errmsg": (err or out).strip()[:200]}
        if data.get("errcode", 0) not in (0, "0", None):
            raise RuntimeError("MuMu 实例 %d 启动失败：%s" % (self.device_index, data.get("errmsg", data)))
        return data

    def hide_window(self) -> bool:
        try:
            rc, out, err = self._run(["control", "-v", str(self.device_index), "hide_window"], timeout=15.0)
            data = self._json_from(out) or {}
            ok = rc == 0 and data.get("errcode", 0) in (0, "0", None)
            if not ok:
                self.last_error = (data.get("errmsg") or err or out).strip()[:200]
            return ok
        except Exception as exc:
            self.last_error = str(exc)
            return False

    def show_window(self) -> bool:
        try:
            rc, out, err = self._run(["control", "-v", str(self.device_index), "show_window"], timeout=15.0)
            data = self._json_from(out) or {}
            return rc == 0 and data.get("errcode", 0) in (0, "0", None)
        except Exception:
            return False

    # ---- 全部实例 / 全部 MuMu 用户态进程 ----
    def _instances(self) -> Optional[dict]:
        """返回 manager `info -v all` 的全部实例；失败返回 None。"""
        try:
            rc, out, err = self._run(["info", "-v", "all"], timeout=15.0)
        except Exception as exc:
            self.last_error = str(exc)
            return None
        data = self._json_from(out)
        if data is None:
            self.last_error = (err or out).strip()[:300]
            return None
        if "is_process_started" in data:
            return {str(self.device_index): data}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}

    def running_instances(self) -> Optional[list]:
        """仍在运行的实例索引；查询失败返回 None（不能用空列表冒充已关闭）。"""
        data = self._instances()
        if data is None:
            return None
        return [
            key for key, value in data.items()
            if value.get("is_process_started") and value.get("pid") not in (0, "0", None)
        ]

    def list_processes(self) -> Optional[list]:
        """枚举本机进程，不依赖 psutil。

        沙箱/无权限环境可能读不到部分进程，因此查询失败返回 None，绝不当成“无进程”。
        """
        if os.name != "nt":
            return []
        script = (
            "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
            "$ErrorActionPreference = 'Stop'; "
            "$p = @(Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,ParentProcessId,SessionId,Name,ExecutablePath); "
            "ConvertTo-Json -InputObject @{items = @($p)} -Compress -Depth 4"
        )
        try:
            cp = subprocess.run(
                [_powershell_exe(), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20.0, check=False, **_hidden_kwargs()
            )
            text = cp.stdout.decode("utf-8-sig", "replace").strip()
            data = json.loads(text) if text else None
            if cp.returncode != 0 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
                self.last_error = (cp.stderr.decode("utf-8", "replace") or text)[:300]
                _trace("PS enumerate failed rc=%s stdout=%s stderr=%s" % (cp.returncode, text[:120], self.last_error[:200]))
                return None
            _trace("PS enumerate rc=%s rows=%d" % (cp.returncode, len(data["items"])))
            return data["items"]
        except Exception as exc:
            self.last_error = str(exc)
            _trace("PS enumerate exception %s" % exc)
            return None

    @staticmethod
    def _is_mumu_row(row: dict) -> bool:
        name = str(row.get("Name") or "").strip().casefold()
        path = str(row.get("ExecutablePath") or "").strip().casefold()
        # 主程序/实例名以 MuMu 开头；WebView、崩溃上报、vkms 等按安装目录归属。
        return name.startswith("mumu") or "mumu" in path

    @classmethod
    def _is_system_service_row(cls, row: dict) -> bool:
        name = str(row.get("Name") or "").strip().casefold()
        try:
            session = int(row.get("SessionId") or 0)
        except (TypeError, ValueError):
            session = 0
        return name == "mumuremoteservice.exe" and session == 0

    def list_mumu_user_processes(self) -> Optional[list]:
        """本次 MuMu 会话相关的用户态进程（不含 LocalSystem 自启服务）。"""
        rows = self.list_processes()
        if rows is None:
            return None
        own = os.getpid()
        result = []
        for row in rows:
            try:
                pid = int(row.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 4 or pid == own:
                continue
            if self._is_mumu_row(row) and not self._is_system_service_row(row):
                result.append(row)
        return result

    def _taskkill(self, pid: int) -> bool:
        try:
            cp = subprocess.run(
                ["taskkill.exe", "/F", "/T", "/PID", str(int(pid))],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15.0, check=False, **_hidden_kwargs()
            )
            return cp.returncode == 0
        except Exception as exc:
            self.last_error = str(exc)
            return False

    def _kill_remaining_processes(self) -> Tuple[bool, str]:
        """结束 MuMu 的所有用户态进程树；不触碰 MuMu 的 LocalSystem 自启服务。

        进程枚举/退出可能有一瞬间的读取空窗，因此“清空”必须连续两次
        独立采样都为空才算完成，避免只读到一次空快照就误报成功。
        """
        empty_streak = 0
        for _round in range(5):
            rows = self.list_mumu_user_processes()
            if rows is None:
                return False, "无法查询 MuMu 进程状态"
            if not rows:
                empty_streak += 1
                _trace("kill probe empty %d/2" % empty_streak)
                if empty_streak >= 2:
                    return True, ""
                time.sleep(0.8)
                continue
            empty_streak = 0
            pids = set()
            by_pid = {}
            for row in rows:
                try:
                    pid = int(row.get("ProcessId") or 0)
                except (TypeError, ValueError):
                    continue
                if pid > 4:
                    pids.add(pid)
                    by_pid[pid] = row
            # 从进程树根开始 /T 结束整棵；父进程不在 MuMu 集合内也应单独结束。
            roots = []
            for pid, row in by_pid.items():
                try:
                    parent = int(row.get("ParentProcessId") or 0)
                except (TypeError, ValueError):
                    parent = 0
                if parent not in pids:
                    roots.append(pid)
            _trace("kill round %d rows=%s roots=%s" % (_round + 1, sorted(pids), roots))
            # 根被结束后，再补杀可能重新挂到其它父进程的残留。
            for pid in roots or list(pids):
                ok = self._taskkill(pid)
                _trace("taskkill %d -> %s" % (pid, ok))
            time.sleep(1.0)
        for _ in range(2):
            rows = self.list_mumu_user_processes()
            if rows is None:
                return False, "无法查询 MuMu 进程状态"
            if not rows:
                empty_streak += 1
                if empty_streak >= 2:
                    return True, ""
                time.sleep(0.8)
                continue
            empty_streak = 0
            return False, "仍有 MuMu 进程未退出：%s" % "、".join(
                sorted({str(r.get("Name") or "?") for r in rows})
            )
        rows = self.list_mumu_user_processes()
        if rows is None:
            return False, "无法查询 MuMu 进程状态"
        if not rows:
            return True, ""
        names = sorted({str(r.get("Name") or "?") for r in rows})
        return False, "仍有 MuMu 进程未退出：%s" % "、".join(names)

    def shutdown(self, wait_seconds: float = 35.0) -> Tuple[bool, str]:
        """关闭全部实例，再退出 MuMu 主程序和所有用户态子进程。"""
        msg = ""
        _trace("shutdown begin wait=%s" % wait_seconds)
        try:
            # 用 all 而不是只关 device_index：界面层退出时不能留下其它实例或主程序。
            rc, out, err = self._run(["control", "-v", "all", "shutdown"], timeout=20.0)
            _trace("control shutdown rc=%s out=%s" % (rc, out.strip()[:160]))
            data = self._json_from(out)
            if data is not None and data.get("errcode", 0) not in (0, "0", None):
                msg = "MuMuManager：%s" % data.get("errmsg", data)
            elif rc != 0 and data is None:
                msg = (err or out).strip()[:200]
        except Exception as exc:
            msg = str(exc)

        deadline = time.monotonic() + wait_seconds
        all_stopped = False
        while time.monotonic() < deadline:
            time.sleep(0.7)
            running = self.running_instances()
            _trace("running poll -> %s" % running)
            if running == []:
                all_stopped = True
                break

        # 若官方命令没有关闭实例，尝试模拟器控制台的 emu kill（与手动关闭实例等效，不清数据）。
        if not all_stopped and self.adb_path and self.adb_serial:
            try:
                cp = subprocess.run(
                    [self.adb_path, "-s", self.adb_serial, "emu", "kill"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False, **_hidden_kwargs()
                )
            except Exception:
                pass
            deadline2 = time.monotonic() + 12.0
            while time.monotonic() < deadline2:
                time.sleep(0.7)
                if self.running_instances() == []:
                    all_stopped = True
                    break

        if not all_stopped:
            _trace("shutdown abort: instance still running msg=%s" % msg)
            return False, "仍有 MuMu 实例未关闭。%s" % msg

        # 先让官方 main close 优雅退出主程序、模拟器外壳和 MuMuNxSVC。
        # 实测 main close 返回时主窗口已退出，约 2 秒后设备/vkms 也自然退出；
        # 此时只剩 MuMuNxService 及其辅助进程，才适合精确清理。
        try:
            rc, out, err = self._run(["main", "close"], timeout=10.0)
            _trace("main close rc=%s" % rc)
        except Exception:
            pass
        main_closed = False
        grace_end = time.monotonic() + 12.0
        while time.monotonic() < grace_end:
            remaining_rows = self.list_mumu_user_processes()
            if remaining_rows is not None:
                names = {str(r.get("Name") or "").strip().casefold() for r in remaining_rows}
                _trace("grace rows=%s names=%s" % (len(remaining_rows), sorted(names)))
                # 这些进程会随官方退出自然消失；不在重启恢复期内抢杀它们。
                blockers = {"mumunxmain.exe", "mumunxsvc.exe", "mumunxdevice.exe", "vkms.exe"}
                if not (names & blockers):
                    # 再给一次确认，防止在进程退出/枚举的瞬间误判为空。
                    time.sleep(0.8)
                    confirm = self.list_mumu_user_processes()
                    if confirm is not None:
                        confirm_names = {str(r.get("Name") or "").strip().casefold() for r in confirm}
                        _trace("grace confirm rows=%s" % len(confirm))
                        if not (confirm_names & blockers):
                            main_closed = True
                            break
                        remaining_rows = confirm
                if remaining_rows:
                    continue
            time.sleep(0.5)
        if not main_closed:
            # 仅当官方 close 在宽限期内没有完成时才使用更强的官方命令。
            self.last_error = "官方 main close 在宽限期内未完成，改试 main kill"
            _trace("main close grace timeout -> main kill")
            try:
                self._run(["main", "kill"], timeout=10.0)
            except Exception:
                pass
            time.sleep(1.5)

        # 精确清理官方关闭后残留的 MuMuNxService 等辅助进程，避免把正在
        # 优雅退出的 MuMuNxSVC / 设备进程一起抢杀（实测会影响下一次冷启动）。
        cleaned, why = self._kill_remaining_processes()
        if not cleaned:
            _trace("cleanup failed %s" % why)
            return False, "所有实例已关闭，但 MuMu 主程序/后台进程未能全部退出：%s" % why

        # 再次确认官方管理器也看不到运行中的实例，防止只杀到壳进程。
        time.sleep(1.0)
        remaining = self.running_instances()
        if remaining:
            return False, "仍有 MuMu 实例仍在运行：%s" % "、".join(remaining)
        # 再独立观察一次进程表：只有两个独立探测都确认没有用户态进程才报成功。
        after_rows = self.list_mumu_user_processes()
        _trace("post cleanup rows=%s" % ("None" if after_rows is None else len(after_rows)))
        if after_rows is None:
            return False, "关闭后无法再次确认 MuMu 进程已经退出"
        if after_rows:
            names = sorted({str(r.get("Name") or "?") for r in after_rows})
            return False, "关闭后仍检测到 MuMu 进程：%s" % "、".join(names)
        self.last_error = ""
        # MuMuRemoteService 是开机自启的 LocalSystem 服务，普通权限无法停止；
        # 它不属于本次模拟器会话进程，保留系统服务，其余 MuMu 进程均已结束。
        raw_rows = self.list_processes()
        if raw_rows is None:
            return False, "无法最终确认 MuMu 用户态进程已经退出"
        leftover = [
            str(r.get("Name") or "?") for r in raw_rows
            if self._is_mumu_row(r) and not self._is_system_service_row(r)
        ]
        if leftover:
            return False, "关闭后仍检测到 MuMu 进程：%s" % "、".join(sorted(set(leftover)))
        system_service = bool(
            raw_rows and any(
                self._is_system_service_row(r) and self._is_mumu_row(r) for r in raw_rows
            )
        )
        if system_service:
            return True, "MuMu 模拟器、主程序及其子进程已全部退出（Windows 系统自启服务 MuMuRemoteService 保留）"
        return True, "MuMu 模拟器、主程序及其全部相关子进程已退出"
