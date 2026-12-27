# -*- coding: utf-8 -*-
"""囧次元每日签到 ADB 核心逻辑。

只通过 ADB 操作已经登录的囧次元 App，不读取、不保存账号密码。

广告处理规则（按用户要求）：
1. 画面出现奖励倒计时（例如“30秒后可领取奖励”）：继续观看。
2. Windmill SDK 的“右上角关闭”型奖励插屏：点 SDK 自带的“关闭”控件；
   若弹出应用下载半屏，只点半屏右上角 ×，回到广告后再次关闭，绝不下载或登录。
3. 倒计时停在原地不动，并要求“点击跳转拿奖励”的广告：视为错误广告，点“跳过”，
   对后续挽留弹窗只点“坚持退出/放弃奖励/拒绝”等拒绝选项，绝不点继续/拿奖励，然后重看。
4. 无倒计时的下载/安装/登录诱导类广告、其他没有倒计时的广告：立即退出广告重看。
5. 倒计时广告里的应用推广浮层如果遮住画面，点“返回看广告”继续观看，绝不点下载。
6. 退出广告只用 SDK 安全关闭、返回键；绝不 force-stop、清数据或退出 App。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from jcy_vision import (
    AdOcr,
    CountdownInfo,
    OcrHit,
    VisionUnavailable,
    countdown_from_hits,
    find_jump_reward_cta,
    find_retention_exit_choice,
    find_return_to_ad,
    find_skip_control,
    jump_offer_box,
    retention_box,
    return_box,
    reward_completion_from_hits,
    success_box,
    success_hint_from_hits,
    top_box,
)
from jcy_mumu import MuMuController, detect_adb as detect_mumu_adb, detect_manager


APP_PACKAGE = "com.dskiow.cjsq.p1"
MAIN_ACTIVITY = "com.yy.myuko.app.MainActivityTinker"
MAIN_COMPONENT = APP_PACKAGE + "/" + MAIN_ACTIVITY

DEFAULT_SERIAL = "127.0.0.1:16384"
REMOTE_UI = "/sdcard/jcy_assistant_ui.xml"

AD_DOWNLOAD_WORDS = (
    "下载",
    "安装",
    "立即登录",
    "输入手机号",
    "身份认证",
    "打开微信",
    "去微信",
    "加客服",
    "前往应用商店",
    "点击注册",
    "立即注册",
)
REWARD_OVERLAY_WORDS = ("翻倍成功", "奖励已翻倍", "奖励已到账", "翻倍奖励已到账")
WINDMILL_ACTIVITY_MARKER = "windmill.sdk.host.stub."
WINDMILL_INTERSTITIAL_SKIP_ID_SUFFIX = ":id/tobid_interstitial_skip_ll"
COUNTDOWN_STALL_SECONDS = 4.0
JUMP_ROUTE_WAIT_SECONDS = 12.0


class AssistantError(RuntimeError):
    """可以直接展示给用户的错误。"""


class Cancelled(AssistantError):
    """用户点击了停止。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _detect_adb() -> str:
    """自动定位 adb.exe，不依赖固定盘符或固定目录。找不到时返回空字符串。"""
    return detect_mumu_adb()


def _resolve_program_path(value) -> str:
    """配置里的相对路径一律相对程序所在目录解析；空值返回空字符串。"""
    text = str(value or "").strip().strip('"')
    if not text:
        return ""
    p = Path(os.path.expandvars(os.path.expanduser(text)))
    if not p.is_absolute():
        p = app_dir() / p
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _path_usable(value: str) -> bool:
    return bool(value) and (Path(value).is_file() or shutil.which(value) is not None)


@dataclasses.dataclass
class Config:
    adb_path: str = dataclasses.field(default_factory=_detect_adb)
    serial: str = DEFAULT_SERIAL
    max_attempts: int = 8
    ad_timeout_seconds: int = 150
    poll_seconds: float = 0.8
    mumu_manager: str = ""
    device_index: int = 0
    auto_shutdown: bool = True
    shutdown_delay_seconds: int = 3
    manage_mumu: bool = True

    def __post_init__(self):
        self.adb_path = _resolve_program_path(self.adb_path)
        self.mumu_manager = _resolve_program_path(self.mumu_manager)
        if not _path_usable(self.adb_path):
            self.adb_path = detect_mumu_adb()
        if not _path_usable(self.mumu_manager):
            self.mumu_manager = detect_manager(self.adb_path)

    def sanitize(self) -> "Config":
        self.adb_path = _resolve_program_path(self.adb_path)
        self.mumu_manager = _resolve_program_path(self.mumu_manager)
        self.serial = str(self.serial).strip()
        try:
            self.max_attempts = max(1, min(30, int(self.max_attempts)))
            self.ad_timeout_seconds = max(20, min(600, int(self.ad_timeout_seconds)))
            self.poll_seconds = max(0.3, min(3.0, float(self.poll_seconds)))
            self.device_index = max(0, int(self.device_index))
            self.shutdown_delay_seconds = max(0, min(30, int(self.shutdown_delay_seconds)))
            self.auto_shutdown = bool(self.auto_shutdown)
            self.manage_mumu = bool(self.manage_mumu)
        except (TypeError, ValueError):
            raise AssistantError("设置中的数字格式不正确。")
        # 配置里的路径失效时（例如从旧电脑整体拷贝过来、盘符变了），
        # 自动回退到本机重新探测，而不是继续沿用不存在的路径。
        if not _path_usable(self.adb_path):
            found = detect_mumu_adb()
            if found:
                self.adb_path = found
        if not _path_usable(self.mumu_manager):
            self.mumu_manager = detect_manager(self.adb_path)
        return self

    @classmethod
    def load(cls) -> "Config":
        path = app_dir() / "config.json"
        if not path.is_file():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cfg = cls()
            for key in (
                "adb_path", "serial", "max_attempts", "ad_timeout_seconds", "poll_seconds",
                "mumu_manager", "device_index", "auto_shutdown", "shutdown_delay_seconds", "manage_mumu",
            ):
                if key in data:
                    setattr(cfg, key, data[key])
            return cfg.sanitize()
        except Exception:
            return cls()

    def save(self) -> None:
        self.sanitize()
        path = app_dir() / "config.json"
        path.write_text(json.dumps(dataclasses.asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# ADB
# ---------------------------------------------------------------------------


def _no_window_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


class ADBClient:
    def __init__(self, adb_path: str, serial: str, timeout: float = 25.0):
        self.adb_path = adb_path
        self.serial = serial.strip()
        self.timeout = timeout
        self._lock = threading.Lock()

    def _raw(self, args: Sequence[str], timeout: float = 25.0, with_serial: bool = True):
        candidate = self.adb_path
        if not candidate or (not Path(candidate).is_file() and not shutil.which(candidate)):
            raise AssistantError("找不到 adb.exe，请在设置里选择 MuMu 自带的 adb.exe。")
        if not self.serial and with_serial:
            raise AssistantError("ADB 设备地址为空，请填写例如 127.0.0.1:16384。")
        cmd = [candidate]
        if with_serial:
            cmd += ["-s", self.serial]
        cmd += [str(a) for a in args]
        try:
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                **_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise AssistantError("ADB 命令超时：%s" % " ".join(map(str, args))) from exc
        except OSError as exc:
            raise AssistantError("无法启动 ADB：%s" % exc) from exc

    @staticmethod
    def _brief(cp) -> str:
        out = cp.stdout.decode("utf-8", "replace") + cp.stderr.decode("utf-8", "replace")
        return " ".join(out.split())[:400]

    def _connect_only(self) -> Tuple[bool, str]:
        if not self.serial:
            return False, "ADB 地址为空"
        # emulator-* 是 adb 自动发现的本地模拟器，无需 adb connect。
        if self.serial.startswith("emulator-"):
            cp = self._raw(["get-state"], timeout=6.0)
            return cp.stdout.strip() == b"device", self._brief(cp)
        cp = self._raw(["connect", self.serial], timeout=8.0, with_serial=False)
        text = self._brief(cp)
        return ("connected to" in text.lower() or "already connected" in text.lower()), text

    def connect(self, wait_seconds: float = 5.0) -> None:
        _candidate = self.adb_path
        if not _candidate or (not Path(_candidate).is_file() and not shutil.which(_candidate)):
            raise AssistantError("找不到 adb.exe，请在设置里检查路径。")
        ok, detail = self._connect_only()
        deadline = time.monotonic() + max(wait_seconds, 0.5)
        last = detail or "connect 未返回内容"
        while True:
            cp = self._raw(["get-state"], timeout=5.0)
            state = cp.stdout.decode("utf-8", "replace").strip()
            err = cp.stderr.decode("utf-8", "replace")
            last = (state + " " + err).strip() or detail
            if state == "device":
                return
            if "unauthorized" in (state + err).lower():
                raise AssistantError("ADB 设备未授权。请在模拟器里允许 USB 调试授权后重试。")
            if time.monotonic() >= deadline:
                break
            time.sleep(0.4)
            self._connect_only()
        raise AssistantError(
            "未连接到 MuMu 的 ADB（%s）。请确认模拟器已开机、囧次元已登录。ADB 返回：%s"
            % (self.serial, last[:180])
        )

    def run(self, args: Sequence[str], timeout: float = 25.0, with_serial: bool = True):
        """运行 ADB；若 ADB server 刚重启导致设备丢失，自动重连一次。"""
        with self._lock:
            cp = self._raw(args, timeout=timeout, with_serial=with_serial)
            err = cp.stderr.decode("utf-8", "replace")
            lost = bool(self.serial) and (
                ("device '%s' not found" % self.serial) in err
                or "no devices/emulators found" in err
                or "device offline" in err
            )
            if lost and with_serial:
                self._connect_only()
                cp = self._raw(args, timeout=timeout, with_serial=True)
            return cp

    def shell(self, command: str, timeout: float = 25.0) -> str:
        cp = self.run(["shell", command], timeout=timeout)
        return cp.stdout.decode("utf-8", "replace").strip()

    def get_focus(self) -> "Focus":
        cp = self.run(["shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"], timeout=12.0)
        return parse_focus(cp.stdout.decode("utf-8", "replace"))

    def dump_ui(self, retries: int = 2, timeout: float = 18.0) -> "UiSnapshot":
        """读取一份全新的界面树。

        每轮先删旧文件，只有 dump 明确成功才读取，避免 uiautomator 在动态广告
        或过场动画中超时后拿到上一次的旧 XML（旧 XML 会误导页面状态判断）。
        """
        last = ""
        for attempt in range(retries):
            self.run(["shell", "rm", "-f", REMOTE_UI], timeout=5.0)
            try:
                cp1 = self.run(["shell", "uiautomator", "dump", REMOTE_UI], timeout=timeout)
            except AssistantError as exc:
                last = str(exc)
                continue
            out1 = (cp1.stdout + cp1.stderr).decode("utf-8", "replace")
            ok_dump = "dumped to" in out1.lower() or "hierarchy dumped" in out1.lower()
            if not ok_dump:
                last = out1.strip().replace("\r", " ")[:200] or "uiautomator dump 未返回成功信息"
                time.sleep(0.35)
                continue
            cp2 = self.run(["exec-out", "cat", REMOTE_UI], timeout=10.0)
            raw = cp2.stdout.decode("utf-8", "replace").lstrip("\ufeff").strip()
            if raw.startswith("<?xml") or raw.startswith("<hierarchy"):
                try:
                    return UiSnapshot.parse(raw)
                except ET.ParseError as exc:
                    last = "XML 解析失败：%s" % exc
            else:
                last = cp2.stderr.decode("utf-8", "replace").strip()[:160] or "读取到的 UI XML 为空"
        raise AssistantError("读取界面结构失败：%s" % last)

    def tap(self, x: int, y: int) -> None:
        self.run(["shell", "input", "tap", str(int(x)), str(int(y))], timeout=12.0)

    def key_back(self) -> None:
        self.run(["shell", "input", "keyevent", "4"], timeout=12.0)

    def start_app(self) -> None:
        cp = self.run(["shell", "am", "start", "-n", MAIN_COMPONENT], timeout=18.0)
        out = (cp.stdout + cp.stderr).decode("utf-8", "replace")
        if "Error" in out and "Starting" not in out:
            raise AssistantError("无法启动囧次元：%s" % out.strip()[:200])

    def screencap_bytes(self) -> bytes:
        cp = self.run(["exec-out", "screencap", "-p"], timeout=20.0)
        data = cp.stdout
        if not data.startswith(b"\x89PNG"):
            raise AssistantError("ADB 截图失败：%s" % self._brief(cp)[:160])
        return data

    def screencap_image(self):
        from PIL import Image  # 在真正截图时才需要 Pillow

        try:
            return Image.open(io.BytesIO(self.screencap_bytes())).convert("RGB")
        except AssistantError:
            raise
        except Exception as exc:
            raise AssistantError("无法解析截图：%s" % exc) from exc

    def screencap(self, path: Path) -> Path:
        data = self.screencap_bytes()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(str(tmp), str(path))
        return path

    def screen_size(self, default: Tuple[int, int] = (1080, 1920)) -> Tuple[int, int]:
        try:
            out = self.shell("wm size", timeout=10.0)
            override = re.findall(r"Override size:\s*(\d+)x(\d+)", out)
            physical = re.findall(r"Physical size:\s*(\d+)x(\d+)", out)
            found = override or physical
            if found:
                return int(found[0][0]), int(found[0][1])
        except Exception:
            pass
        return default


# ---------------------------------------------------------------------------
# UI 树解析
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def parse(cls, value: str) -> "Rect":
        m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", value or "")
        return cls(*(int(v) for v in m.groups())) if m else cls(0, 0, 0, 0)

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> Tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    @property
    def area(self) -> int:
        return self.width * self.height


@dataclasses.dataclass
class UiNode:
    text: str
    desc: str
    clickable: bool
    enabled: bool
    bounds: Rect
    cls: str
    elem: object = dataclasses.field(repr=False, compare=False)
    parent: Optional["UiNode"] = dataclasses.field(default=None, repr=False, compare=False)
    resource_id: str = ""

    @property
    def label(self) -> str:
        return self.text or self.desc


class UiSnapshot:
    def __init__(self, raw: str, nodes: List[UiNode]):
        self.raw = raw
        self.nodes = nodes

    @classmethod
    def parse(cls, raw: str) -> "UiSnapshot":
        root = ET.fromstring(raw)
        elems = list(root.iter("node"))
        parent_of = {}
        for element in elems:
            for child in element:
                parent_of[child] = element
        nodes = {}
        for element in elems:
            a = element.attrib
            nodes[element] = UiNode(
                text=(a.get("text") or "").strip(),
                desc=(a.get("content-desc") or "").strip(),
                clickable=a.get("clickable") == "true",
                enabled=a.get("enabled", "true") == "true",
                bounds=Rect.parse(a.get("bounds", "")),
                cls=a.get("class", ""),
                elem=element,
                resource_id=a.get("resource-id", ""),
            )
        for element, node in nodes.items():
            p = parent_of.get(element)
            while p is not None and p.tag != "node":
                p = parent_of.get(p)
            node.parent = nodes.get(p) if p is not None else None
        return cls(raw, list(nodes.values()))

    @property
    def labels(self) -> List[str]:
        result: List[str] = []
        for node in self.nodes:
            if node.text:
                result.append(node.text)
            if node.desc and node.desc != node.text:
                result.append(node.desc)
        return result

    def has(self, fragment: str) -> bool:
        return any(fragment in x for x in self.labels)

    def find_text_node(self, predicate: Callable[[str], bool]) -> Optional[UiNode]:
        for node in self.nodes:
            if node.label and predicate(node.label):
                return node
        return None

    @staticmethod
    def clickable_ancestor(node: Optional[UiNode], min_area: int = 100) -> Optional[UiNode]:
        cur = node
        while cur is not None:
            if cur.clickable and cur.enabled and cur.bounds.area >= min_area:
                return cur
            cur = cur.parent
        return None

    def clickable_by_text(self, predicate: Callable[[str], bool]) -> Optional[UiNode]:
        """找文字位于可点击节点子树内的按钮（Compose 的文字节点通常不直接可点）。"""
        candidates: List[UiNode] = []
        seen = set()
        for node in self.nodes:
            if predicate(node.label):
                hit = self.clickable_ancestor(node)
                if hit is not None and id(hit) not in seen:
                    seen.add(id(hit))
                    candidates.append(hit)
        if not candidates:
            return None
        candidates.sort(key=lambda n: n.bounds.area)
        return candidates[0]

    def subtree_labels(self, node: UiNode) -> List[str]:
        values: List[str] = []
        for el in node.elem.iter("node"):
            t = (el.attrib.get("text") or "").strip()
            d = (el.attrib.get("content-desc") or "").strip()
            if t:
                values.append(t)
            if d:
                values.append(d)
        return values


@dataclasses.dataclass
class Focus:
    package: str = ""
    activity: str = ""
    raw: str = ""

    @property
    def is_main(self) -> bool:
        return self.package == APP_PACKAGE and (
            self.activity == MAIN_ACTIVITY or self.activity.endswith("." + MAIN_ACTIVITY.rsplit(".", 1)[-1])
        )

    @property
    def is_app(self) -> bool:
        return self.package == APP_PACKAGE

    @property
    def short(self) -> str:
        return "%s/%s" % (self.package, self.activity) if self.package else "未知界面"


def parse_focus(text: str) -> Focus:
    raw = text or ""
    for pattern in (
        r"mCurrentFocus=Window\{[^}]*\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)",
        r"mFocusedApp=ActivityRecord\{[^}]*\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)",
    ):
        m = re.search(pattern, raw)
        if m:
            return Focus(m.group(1), m.group(2), raw)
    return Focus("", "", raw)


# ---------------------------------------------------------------------------
# 页面语义
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TaskState:
    recognized: bool = False
    coin: Optional[int] = None
    signed_today: Optional[bool] = None
    double_pending: bool = False
    double_done: bool = False
    status: str = ""
    today_labels: List[str] = dataclasses.field(default_factory=list)
    today_clickable: bool = False

    def summary(self) -> str:
        if not self.recognized:
            return "未识别到任务中心页面"
        coin_text = str(self.coin) if self.coin is not None else "未知"
        if self.signed_today and self.double_done:
            phase = "今日普通签到和翻倍签到均已完成"
        elif self.signed_today and self.double_pending:
            phase = "今日已签到，待翻倍"
        elif self.signed_today is False:
            phase = "今日尚未签到"
        elif self.signed_today:
            phase = "今日已签到"
        else:
            phase = "今日状态未知"
        tail = "；" + self.status if self.status else ""
        return "金币 %s；%s%s" % (coin_text, phase, tail)


def is_task_page(ui: UiSnapshot) -> bool:
    return ui.has("任务中心") and ui.has("每日签到") and ui.has("我的金币")


def find_announcement_close(ui: UiSnapshot) -> Optional[UiNode]:
    """系统公告/活动公告等模态弹窗右上角的关闭按钮（不点“下一条”）。"""
    labels = ui.labels
    is_announcement = any("公告" in label for label in labels) or any(
        label.strip() == "下一条" for label in labels
    )
    if not is_announcement:
        return None
    return ui.clickable_by_text(
        lambda s: s.strip() in ("关闭", "关闭公告", "关闭弹窗", "关闭提示")
    )


def parse_task_state(ui: UiSnapshot, width: int = 1080, height: int = 1920) -> TaskState:
    if not is_task_page(ui):
        return TaskState(recognized=False)
    labels = ui.labels
    coin: Optional[int] = None
    for label in labels:
        m = re.search(r"我的金币\s*[:：]?\s*(\d[\d,]*)", label)
        if m:
            coin = int(m.group(1).replace(",", ""))
            break
    if coin is None:
        for node in ui.nodes:
            if node.text.isdigit() and node.bounds.top < height * 0.27 and node.bounds.center[0] < width * 0.45:
                coin = int(node.text)
                break

    status = ""
    for label in labels:
        if ("已连签" in label or "今日已签到" in label or "翻倍领取" in label or label == "连续签到"):
            if len(label) > len(status):
                status = label
    if not status:
        for label in labels:
            if "已连续签到" in label or "可观看" in label:
                status = label
                break

    today = ui.find_text_node(lambda s: s == "今天" or s == "今日")
    today_labels: List[str] = []
    today_clickable = False
    if today is not None:
        tx, _ = today.bounds.center
        x_tol = max(60, int(width * 0.09))
        y_max = today.bounds.bottom + int(height * 0.075)
        for node in ui.nodes:
            if not node.label:
                continue
            cx, cy = node.bounds.center
            if abs(cx - tx) <= x_tol and today.bounds.top - 8 <= cy <= y_max and node.bounds.width < width * 0.45:
                today_labels.append(node.label)
        today_clickable = ui.clickable_ancestor(today) is not None

    # “已连签 0 天”也含“已连签”，不能用来判断今日已签到。
    # 未签到：今天格“今天 / +100”；已签待翻倍：“今天 / 翻倍”；
    # 已全部完成：“今天 / 已签”；普通签到后浮层下标题：“今日已签到，可观看视频金币翻倍领取”。
    signed = any("已签" in x for x in today_labels)
    if not signed and any("今日已签到" in x or "可观看视频金币翻倍领取" in x for x in labels):
        signed = True
    pending = any("翻倍" in x for x in today_labels)
    if not pending and any("今日已签到，可观看视频金币翻倍领取" in x for x in labels):
        pending = True
    if not signed:
        pending = False
    done = bool(signed and not pending)
    return TaskState(True, coin, signed, pending, done, status, today_labels, today_clickable)


def is_normal_success_overlay(ui: UiSnapshot) -> bool:
    """普通签到成功弹层：恭喜获得金币 +100 + CTA“看视频再领100金币”。"""
    return ui.has("恭喜获得金币") or ui.has("关闭签到结果") or ui.has("明天继续签到，可获得更多奖励")


def is_double_dialog(ui: UiSnapshot) -> bool:
    """每日翻倍的确认弹窗（从今日“翻倍”格进入）。"""
    return ui.has("看视频，奖励翻倍") or ui.has("关闭签到翻倍") or (
        ui.has("看视频再领") and ui.has("奖励翻倍")
    )


def reward_overlay_hint(ui: UiSnapshot) -> str:
    for label in ui.labels:
        if any(word in label for word in REWARD_OVERLAY_WORDS):
            return label
    return ""


def find_reward_cta_button(ui: UiSnapshot) -> Optional[UiNode]:
    """“看视频再领 ... 金币”按钮。普通签到浮层和翻倍弹窗里都用这个找。"""
    node = ui.find_text_node(lambda s: "看视频再领" in s and "金币" in s)
    hit = ui.clickable_ancestor(node) if node is not None else None
    if hit is not None:
        return hit
    return ui.clickable_by_text(lambda s: "看视频再领" in s and "金币" in s)


# 兼容旧名称（仅用于可能的外部调用）。
find_double_watch_button = find_reward_cta_button


def find_today_button(ui: UiSnapshot) -> Optional[UiNode]:
    today = ui.find_text_node(lambda s: s in ("今天", "今日"))
    return ui.clickable_ancestor(today) if today is not None else None


def find_sign_button(ui: UiSnapshot) -> Optional[UiNode]:
    return ui.clickable_by_text(lambda s: s in ("立即签到", "签到", "立即领取") or "立即签到" in s)


def find_windmill_skip_button(ui: UiSnapshot, focus: Focus) -> Optional[UiNode]:
    """寻找 Windmill SDK 插屏自带的安全关闭控件（不是广告素材里的按钮）。"""
    if WINDMILL_ACTIVITY_MARKER not in focus.activity:
        return None
    for node in ui.nodes:
        if (node.clickable and node.enabled
                and node.resource_id.endswith(WINDMILL_INTERSTITIAL_SKIP_ID_SUFFIX)):
            return node
    # 极少数版本可能不暴露 resource-id：只在同 SDK 的 Activity 内，
    # 点击右上角小尺寸的“关闭”文字祖先作为回退。
    button = ui.clickable_by_text(lambda s: s.strip() == "关闭")
    if button is not None and button.bounds.width <= 200 and button.bounds.height <= 120:
        return button
    return None


def find_download_sheet_close(ui: UiSnapshot, width: int, height: int) -> Optional[UiNode]:
    """关闭“立即下载”半屏的右上角 ×。

    半屏的 × 是无文字 ImageView；只在出现“立即下载”的下载半屏里查找，避免误点广告素材。
    """
    if not (ui.has("立即下载") or ui.has("应用大小")):
        return None
    candidates = []
    for node in ui.nodes:
        if not node.cls.endswith("ImageView") or node.label:
            continue
        cx, cy = node.bounds.center
        if (cx >= width * 0.85 and height * 0.18 <= cy <= height * 0.35
                and 24 <= node.bounds.width <= 90 and 24 <= node.bounds.height <= 90):
            candidates.append(node)
    if not candidates:
        return None
    return min(candidates, key=lambda n: n.bounds.area)


def _normalize_ocr_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def detect_download_text(hits: Sequence[OcrHit]) -> str:
    """明确出现下载/安装/登录/填手机号等诱导词的 OCR 文本。"""
    for hit in hits:
        if hit.conf < 0.35:
            continue
        s = _normalize_ocr_text(hit.text)
        for word in AD_DOWNLOAD_WORDS:
            if word in s:
                return s[:90]
    return ""


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


class SignRunner:
    def __init__(self, config: Config, on_event: Optional[Callable[[str, dict], None]] = None,
                 cancel_event: Optional[threading.Event] = None):
        self.config = config
        self.on_event = on_event
        self.cancel_event = cancel_event or threading.Event()
        self.adb = ADBClient(config.adb_path, config.serial)
        self.width, self.height = 1080, 1920
        self._run_id = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_dir = app_dir() / "logs" / self._run_id
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._log_path = self.log_dir / "运行日志.txt"
        self._ocr = AdOcr()
        self._ocr_ready_logged = False
        self.emulator = MuMuController(config.mumu_manager, config.device_index, config.adb_path, config.serial)

    # ---- 事件 / 日志 ----
    def _emit(self, kind: str, **payload) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    def log(self, message: str, level: str = "info") -> None:
        ts = _dt.datetime.now().strftime("%H:%M:%S")
        line = "[%s] %s" % (ts, message)
        try:
            with self._log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        self._emit("log", level=level, text=line)

    def _status(self, text: str) -> None:
        self._emit("status", text=text)

    def _state_event(self, title: str, value: str) -> None:
        self._emit("state", title=title, value=value)

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled("已手动停止。")

    def sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check_cancel()
            time.sleep(min(0.12, max(0.0, end - time.monotonic())))

    def screenshot(self, tag: str = "preview", quiet: bool = False) -> Optional[Path]:
        self._check_cancel()
        try:
            path = self.adb.screencap(self.log_dir / (tag + ".png"))
            if not quiet:
                self.log("已保存截图：%s" % path.name, "debug")
            self._emit("screenshot", path=str(path))
            return path
        except Exception as exc:
            if not quiet:
                self.log("截图失败：%s" % exc, "warn")
            return None

    def _save_image(self, tag: str, image) -> Optional[Path]:
        try:
            path = self.log_dir / (tag + ".png")
            image.save(path, format="PNG")
            # 工作线程只传 PIL 图像；主线程负责 ImageTk 转换和刷新预览。
            self._emit("preview", image=image)
            self._emit("screenshot", path=str(path))
            return path
        except Exception as exc:
            self.log("保存判定截图失败：%s" % exc, "warn")
            return None

    def evidence(self, tag: str, ui: Optional[UiSnapshot] = None, image=None) -> None:
        try:
            if ui is not None:
                (self.log_dir / (tag + ".xml")).write_text(ui.raw, encoding="utf-8")
            if image is not None:
                self._save_image(tag, image)
            elif ui is not None:
                self.screenshot(tag, quiet=True)
        except Exception:
            pass

    # ---- 基础界面操作 ----
    def focus(self) -> Focus:
        return self.adb.get_focus()

    def _exit_windmill_ad(self, max_actions: int = 6) -> bool:
        """安全关闭 Windmill “关闭”型奖励插屏，只使用 SDK 自带的控件。

        第一次点“关闭”可能弹出应用下载半屏。此时只点半屏右上角 × 回到广告，
        再次点“关闭”；全程不点下载、安装、登录或跳转类按钮。
        """
        for _ in range(max_actions):
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                return True
            if not f.is_app or WINDMILL_ACTIVITY_MARKER not in f.activity:
                return False
            try:
                ui = self.adb.dump_ui(retries=1, timeout=10.0)
            except AssistantError as exc:
                self.log("读取 Windmill 广告控件失败，稍后重试：%s" % exc, "debug")
                self.sleep(0.7)
                continue
            btn = find_windmill_skip_button(ui, f)
            if btn is not None:
                self.log("关闭型广告：点击 SDK 右上角“关闭”（%d,%d）" % btn.bounds.center)
                self.adb.tap(*btn.bounds.center)
                self.sleep(1.4)
                continue
            sheet_x = find_download_sheet_close(ui, self.width, self.height)
            if sheet_x is not None:
                self.log("“关闭”后弹出了应用下载半屏：只点半屏右上角 × 返回广告，不下载。", "warn")
                self.screenshot("下载半屏_不下载", quiet=True)
                self.adb.tap(*sheet_x.bounds.center)
                self.sleep(1.4)
                continue
            self.log("Windmill 广告暂未识别到关闭控件，稍等后重试。", "debug")
            self.sleep(0.6)
        return self.focus().is_main

    def _dismiss_jump_required_ad(self, attempt: int, top_hits: Sequence[OcrHit]) -> bool:
        """跳过“卡住倒计时 + 要求跳转拿奖励”的错误广告并拒绝挽留。

        跳过广告后，SDK 往往会先弹出“确定退出吗？”挽留弹窗。只用 OCR 找明确的
        拒绝/放弃/坚持退出类选项，绝不点“继续观看”“点击拿奖励”。返回是否已回到主界面。
        """
        self._status("跳过跳转诱导错误广告")
        skip_hit = find_skip_control(top_hits)
        if skip_hit is None:
            try:
                fresh = self.adb.screencap_image()
                self._emit("preview", image=fresh)
                skip_hit = find_skip_control(self._ocr.read(fresh, top_box(*fresh.size)))
            except (AssistantError, VisionUnavailable) as exc:
                self.log("重新定位“跳过”按钮失败：%s" % exc, "debug")
        if skip_hit is None:
            self.log("已识别为跳转诱导错误广告，但当前帧没有定位到右上角“跳过”。", "warn")
            return False

        self.log(
            "错误广告处理：点击右上角“跳过”（%d,%d），不点跳转或领取类按钮。"
            % (skip_hit.x, skip_hit.y),
            "warn",
        )
        self.adb.tap(skip_hit.x, skip_hit.y)
        self.sleep(0.8)
        deadline = time.monotonic() + 9.0
        rejected = 0
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                self.log("已拒绝挽留并退出错误广告，回到囧次元，准备重新观看。", "warn")
                return True
            if not f.is_app:
                self.log("错误广告打开了外部界面（%s），发送返回键回到广告/囧次元。" % f.short, "warn")
                self.adb.key_back()
                self.sleep(0.7)
                continue
            try:
                image = self.adb.screencap_image()
                self._emit("preview", image=image)
                hits = self._ocr.read(image, retention_box(*image.size))
            except (AssistantError, VisionUnavailable) as exc:
                self.log("读取挽留弹窗失败，稍后重试：%s" % exc, "debug")
                self.sleep(0.5)
                continue
            choice = find_retention_exit_choice(hits)
            if choice is not None:
                rejected += 1
                self._save_image("拒绝挽留_%02d_%02d" % (attempt, rejected), image)
                self.log(
                    "出现挽留弹窗：只点击拒绝选项“%s”（%d,%d），不点继续观看/拿奖励。"
                    % (choice.text, choice.x, choice.y),
                    "warn",
                )
                self.adb.tap(choice.x, choice.y)
                self.sleep(0.8)
                continue
            self.sleep(0.45)
        if self.focus().is_main:
            self.log("已拒绝挽留并退出错误广告，回到囧次元，准备重新观看。", "warn")
            return True
        self.log("已点“跳过”，但限时内未识别到安全拒绝选项或仍未退出广告。", "warn")
        return False

    def _follow_jump_reward_route(self, attempt: int, jump_hit: OcrHit) -> Tuple[bool, str]:
        """“倒计时卡住 + 点击跳转拿奖励”类广告的标准观看流程（用户真机验证）。

        点击广告任务按钮（不是下载/领取）→ 无论跳到什么界面都等待 12 秒 → 按一次返回 →
        回到奖励页后读取“已完成任务/恭喜获得奖励”等完成提示 → 直接点右上角“跳过” →
        等 App 回到前台，交给 `_confirm_reward_credit` 核对实际到账。
        若出现挽留弹窗，只点拒绝/离开选项；整个过程不下载、不填写信息、不点领取/福利。
        """
        self._status("跟进跳转任务广告")
        self.log(
            "检测到卡秒数跳转广告，按用户实测的标准流程观看：点击广告按钮“%s”（%d,%d）"
            "去完成任务；不下载、不填写信息、不领取页面福利。"
            % (jump_hit.text, jump_hit.x, jump_hit.y),
            "warn",
        )
        try:
            self.adb.tap(jump_hit.x, jump_hit.y)
        except Exception as exc:
            return False, "点击跳转任务按钮失败：%s" % exc

        # 无论跳转后的界面是什么，都只等待 12 秒。不在等待期间点击或操作任何页面。
        wait_until = time.monotonic() + float(JUMP_ROUTE_WAIT_SECONDS)
        while time.monotonic() < wait_until:
            self._check_cancel()
            remaining = wait_until - time.monotonic()
            self.sleep(min(0.25, max(0.01, remaining)))

        self._check_cancel()
        f = self.focus()
        if f.is_main:
            self.log("跳转任务结束后已回到囧次元，不再发送返回键。")
            return True, "点击跳转并等待后已自动回到囧次元"
        self._status("等待12秒后返回广告")
        self.log(
            "跳转后已等待 %.0f 秒（当前界面：%s）。无论是什么界面，现在发送一次系统返回键。"
            % (JUMP_ROUTE_WAIT_SECONDS, f.short)
        )
        try:
            self.adb.key_back()
        except Exception as exc:
            return False, "从跳转任务页返回时按键失败：%s" % exc

        deadline = time.monotonic() + 18.0
        rejected = 0
        saved_reject = False
        saved_done = False
        last_reject_text = ""
        next_ocr_at = 0.0
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                self.log("跳转任务流程结束后已回到囧次元，准备确认翻倍奖励到账。")
                return True, "按标准流程点击跳转、等待12秒并返回后已回到囧次元"
            if not f.is_app:
                # 网页自己拉起外部商店时也只用返回键退出，不点下载/允许/安装。
                self.log("跳转任务期间出现其他界面（%s），发送返回键回广告。" % f.short, "warn")
                try:
                    self.adb.key_back()
                except Exception as exc:
                    return False, "从外部界面返回失败：%s" % exc
                self.sleep(0.8)
                continue
            if time.monotonic() < next_ocr_at:
                self.sleep(0.25)
                continue
            next_ocr_at = time.monotonic() + 0.55
            try:
                image = self.adb.screencap_image()
                self._emit("preview", image=image)
                hits = self._ocr.read(image)
            except (AssistantError, VisionUnavailable) as exc:
                self.log("读取跳转任务页/完成页失败，稍后重试：%s" % exc, "debug")
                self.sleep(0.45)
                continue

            # 网页按 BACK 后常出现自己的挽留弹窗。只选明确拒绝/离开的短标签。
            if rejected < 5:
                choice = find_retention_exit_choice(hits)
                if choice is not None:
                    rejected += 1
                    last_reject_text = choice.text
                    if not saved_reject:
                        self._save_image("跳转页拒绝挽留_%02d" % attempt, image)
                        saved_reject = True
                    self.log(
                        "跳转页挽留弹窗：只点击拒绝/离开选项“%s”（%d,%d），不点继续观看、领取或福利。"
                        % (choice.text, choice.x, choice.y),
                        "warn",
                    )
                    self.adb.tap(choice.x, choice.y)
                    self.sleep(0.8)
                    continue

            hint = reward_completion_from_hits(hits)
            if hint:
                skip_hit = find_skip_control(hits)
                if skip_hit is not None:
                    if not saved_done:
                        self._save_image("跳转任务完成_%02d" % attempt, image)
                        saved_done = True
                    self.log(
                        "返回奖励页后读到完成提示（%s）。按标准流程直接点击右上角“跳过”（%d,%d），"
                        "不点免费领取/点击继续体验。" % (hint, skip_hit.x, skip_hit.y)
                    )
                    self.adb.tap(skip_hit.x, skip_hit.y)
                    back_at_main = time.monotonic() + 4.0
                    while time.monotonic() < back_at_main:
                        self._check_cancel()
                        if self.focus().is_main:
                            self.log("已在奖励完成界面点击“跳过”并回到囧次元。")
                            return True, "按标准流程点击跳转、等待12秒、返回并读取完成提示；点跳过已回到囧次元"
                        self.sleep(0.2)
                    return False, "已点完成页“跳过”，但限时内未回到囧次元"
            self.sleep(0.2)

        detail = "返回后未在限时内读取到成功获得奖励等完成提示"
        if last_reject_text:
            detail += "（已点击拒绝选项“%s”）" % last_reject_text
        return False, detail

    def exit_ads(self, why: str = "", max_steps: int = 16) -> bool:
        """只退出 App 内的广告，不结束 App。

        仅对非 MainActivity 的焦点发 BACK；每次按键前都重新确认焦点。广告退出后
        若又弹普通插屏，也逐层用 BACK 关闭；一旦回到 MainActivity 立即停止。
        """
        if why:
            self.log("退出广告：%s" % why, "warn")
        for _ in range(max_steps):
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                return True
            if not f.is_app and not f.package:
                self.sleep(0.4)
                continue
            if f.is_app and WINDMILL_ACTIVITY_MARKER in f.activity:
                # 该 SDK 会拦截/忽略 BACK；只用它自己的“关闭”控件退出。
                if self._exit_windmill_ad():
                    return True
                self.log("Windmill 广告未能通过安全关闭控件退出，稍后重试。", "warn")
                continue
            if not f.is_app:
                # 例如广告意外打开了外部商店/权限页：返回一次，绝不安装或填写信息。
                self.log("广告打开了其他界面（%s），发送返回键回到广告/囧次元" % f.short, "warn")
            try:
                self.adb.key_back()
            except Exception as exc:
                self.log("返回键发送失败：%s" % exc, "warn")
            self.sleep(0.85)
            if self.focus().is_main:
                return True
        f = self.focus()
        if not f.is_main and f.is_app:
            self.log("广告暂未退出，最后焦点：%s" % f.short, "warn")
        return f.is_main

    def _settle_main(self, observe: float = 1.0) -> Focus:
        """回主界面后短暂观察延迟弹出的普通插屏并退出它们。"""
        start = time.monotonic()
        quiet_since: Optional[float] = None
        while time.monotonic() - start < 14.0:
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                if time.monotonic() - quiet_since >= observe:
                    return f
            elif f.is_app:
                quiet_since = None
                self.exit_ads("关闭奖励结束后的额外广告")
            else:
                quiet_since = None
                self.sleep(0.3)
            self.sleep(0.3)
        return self.focus()

    def _click_overlay_close(self, ui: UiSnapshot) -> bool:
        btn = ui.clickable_by_text(lambda s: s in ("关闭签到结果", "关闭签到翻倍") or s in ("关闭", "关闭弹窗"))
        if btn is None:
            return False
        self.adb.tap(*btn.bounds.center)
        return True

    def goto_task(self, timeout: float = 22.0) -> UiSnapshot:
        """进入底部“任务”的签到界面。若从首页进入会点击底部“任务”。"""
        self._status("打开任务中心")
        deadline = time.monotonic() + timeout
        last_ui: Optional[UiSnapshot] = None
        tapped_at: Optional[float] = None
        last_back_at = 0.0
        waiting_preview_sent = False
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if not f.is_main:
                if f.is_app:
                    self.exit_ads("进入任务中心前退出残留广告")
                else:
                    self.log("囧次元不在前台，正常启动 App…")
                    self.adb.start_app()
                    self.sleep(2.2)
                continue
            try:
                ui = self.adb.dump_ui()
            except AssistantError as exc:
                self.log("读取当前界面失败，稍后重试：%s" % exc, "debug")
                self.sleep(0.6)
                continue
            last_ui = ui
            if is_task_page(ui):
                self.log("已进入底部“任务”的签到界面")
                return ui
            if is_double_dialog(ui) or is_normal_success_overlay(ui):
                if self._click_overlay_close(ui):
                    self.log("已收起残留签到弹层，以读取任务页真实状态", "debug")
                    self.sleep(0.8)
                    continue
            close_btn = find_announcement_close(ui)
            if close_btn is not None:
                if not waiting_preview_sent:
                    # 先让实时预览显示当前公告画面（界面被遮挡也不影响 ADB 截图）。
                    self.screenshot("公告弹窗现场", quiet=True)
                    waiting_preview_sent = True
                self.log("检测到公告弹窗，点击右上角“关闭”（%d,%d）" % close_btn.bounds.center)
                self.adb.tap(*close_btn.bounds.center)
                self.sleep(0.9)
                continue
            if reward_overlay_hint(ui):
                # 翻倍成功浮层会自动收起，不点它。
                self.sleep(0.7)
                continue
            if not waiting_preview_sent:
                self.screenshot("任务中心等待页", quiet=True)
                waiting_preview_sent = True
            btn = ui.clickable_by_text(lambda s: s.strip() == "任务")
            now = time.monotonic()
            # 不在上一轮点击后立刻连点；Compose 切换页面时等待 1 秒以上。
            if tapped_at is not None and now - tapped_at < 1.0:
                self.sleep(0.3)
                continue
            if btn is not None:
                self.log("点击底部“任务”（%d,%d）" % btn.bounds.center)
                self.adb.tap(*btn.bounds.center)
            elif any(label.strip() in ("首页", "推荐", "新片", "我的") for label in ui.labels):
                self.log("界面树未暴露任务按钮，使用底部任务栏回退坐标点击", "warn")
                self.adb.tap(int(self.width * 0.625), int(self.height * 0.964))
            else:
                # 若 App 停留在历史记录等二级页面，底部任务栏不可用；返回上一级。
                # 只发返回键，不结束 App、不改账号数据。
                now_back = time.monotonic()
                if now_back - last_back_at >= 1.0:
                    self.log("当前不在首页或任务页，发送返回键回到上一级", "debug")
                    self.adb.key_back()
                    last_back_at = now_back
                self.sleep(0.8)
                continue
            tapped_at = time.monotonic()
            self.sleep(1.1)
        if last_ui is not None:
            self.evidence("未能进入任务页", last_ui)
        raise AssistantError("未进入囧次元任务中心，请确认 App 已登录且界面没有停留在广告/弹窗。")

    # ---- 普通签到 ----
    def perform_normal_sign(self, initial_ui: Optional[UiSnapshot] = None) -> Tuple[Optional[UiSnapshot], Optional[TaskState]]:
        """普通签到。返回（签到成功浮层, 直接读到的任务状态）。

        真实流程：点今日格 → 立即发放 +100 金币 → “恭喜获得金币”浮层，浮层内
        的“看视频再领 100 金币”CTA 会直接打开翻倍奖励广告。若浮层在，则把它
        交给 watch_for_double 继续，不关闭它。
        """
        self._status("检查普通签到")
        ui = initial_ui if initial_ui is not None else self.goto_task()
        st = parse_task_state(ui, self.width, self.height)
        if not st.recognized:
            raise AssistantError("未能识别任务页，无法执行普通签到。")
        if st.double_done:
            self.log("普通签到和翻倍均已完成，无需操作。")
            return None, st
        if st.signed_today:
            self.log("今天已经签到（可能由你手动完成），自动跳过普通签到。")
            return None, st

        self.evidence("ordinary_before", ui)
        self.log("今日尚未签到，打开签到入口…")
        btn = find_sign_button(ui)
        if btn is not None:
            self.log("点击“立即签到”")
            self.adb.tap(*btn.bounds.center)
        else:
            today_btn = find_today_button(ui)
            if today_btn is None:
                self.evidence("找不到签到按钮", ui)
                raise AssistantError("任务页没有找到可点击的“今天”格或“立即签到”按钮，签到界面可能已改版。")
            self.log("点击“今天”签到格（%d,%d）" % today_btn.bounds.center)
            self.adb.tap(*today_btn.bounds.center)

        deadline = time.monotonic() + 16.0
        last_ui: Optional[UiSnapshot] = None
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                try:
                    last_ui = self.adb.dump_ui()
                except AssistantError:
                    self.sleep(0.4)
                    continue
                if is_normal_success_overlay(last_ui):
                    self._status("普通签到成功")
                    self.log("普通签到成功：出现“恭喜获得金币”浮层。")
                    self.evidence("普通签到成功", last_ui)
                    return last_ui, None
                st2 = parse_task_state(last_ui, self.width, self.height)
                if st2.recognized and st2.signed_today:
                    self.log("普通签到已完成：" + st2.summary())
                    self.evidence("普通签到成功", last_ui)
                    return None, st2
                if is_double_dialog(last_ui):
                    self.log("已出现翻倍弹窗，说明普通签到成功。")
                    return last_ui, None
            self.sleep(0.55)
        if last_ui is not None:
            self.evidence("普通签到未确认", last_ui)
        raise AssistantError("点击普通签到后未能确认成功，已停止，没有反复点击。")

    # ---- 翻倍广告的入口 / 观看 / 到账确认 ----
    def _prepare_double_entry(self, timeout: float = 14.0) -> Tuple[Optional[UiSnapshot], str]:
        """回到主界面并显示可点击启动翻倍广告的浮层。

        返回 (ui, status)，status 可为 prompt / done / timeout。
        prompt 有两种：普通签到成功浮层（直接 CTA 打开广告），或
        “看视频，奖励翻倍”确认弹窗（点 CTA 打开广告）。
        """
        deadline = time.monotonic() + timeout
        tapped_today = False
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_app and not f.is_main:
                self.exit_ads("准备翻倍前退出残留广告")
                continue
            if not f.is_app and f.package:
                self.sleep(0.4)
                continue
            try:
                ui = self.adb.dump_ui()
            except AssistantError:
                self.sleep(0.5)
                continue
            if is_normal_success_overlay(ui) or is_double_dialog(ui):
                return ui, "prompt"
            st = parse_task_state(ui, self.width, self.height)
            if st.recognized:
                if st.double_done:
                    return ui, "done"
                if not st.signed_today:
                    return ui, "not_signed"
                if st.double_pending:
                    if not tapped_today:
                        today_btn = find_today_button(ui)
                        if today_btn is None:
                            return ui, "timeout"
                        self.log("点击“今天”的翻倍格，打开翻倍确认弹窗")
                        self.adb.tap(*today_btn.bounds.center)
                        tapped_today = True
                        self.sleep(1.0)
                        continue
            # 可能翻倍成功浮层仍在自动收起；稍后重读。
            self.sleep(0.55)
        return None, "timeout"

    def _ensure_ocr(self) -> None:
        if self._ocr_ready_logged:
            return
        self._status("加载本地广告识别模型…")
        self.log("首次进入广告判定：正在加载本地 OCR 模型（约需数秒）…")
        try:
            self._ocr._ensure_reader()
        except VisionUnavailable as exc:
            raise AssistantError(str(exc)) from exc
        self._ocr_ready_logged = True
        self.log("本地 OCR 已就绪（只在截图裁剪区域识别，不上传任何图片）。")
        self._status("广告追踪")

    def _await_ad_open(self, timeout: float = 11.0) -> Optional[Tuple[Focus, float]]:
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            self._check_cancel()
            f = self.focus()
            if f.is_app and not f.is_main:
                return f, time.monotonic()
            if f.is_app and not f.is_main:
                return f, time.monotonic()
            self.sleep(0.35)
        return None

    def _watch_reward_ad(self, ad_started: float, attempt: int) -> Tuple[str, str]:
        """在 App 的广告 Activity 中根据截图识别倒计时/返回看广告/不合规广告。

        返回 outcome:
          ended             倒计时结束，自动回到主界面
          windmill_close    Windmill SDK 关闭型奖励插屏：点右上角“关闭”，到账仍以 App 为准
          jump_completed    “卡秒数 + 点击跳转拿奖励”标准流程：
                            点跳转→等待12秒→返回→读到获得奖励提示→点跳过
          jump_failed       上述跳转流程未完成，退出后重新匹配
          bad_download      无倒计时的下载、安装、登录诱导广告，需退出重看
          bad_no_countdown  非下载类但无倒计时，也按用户规则退出重看
          left_app / timeout 异常，需要退出后重试
        """
        self._ensure_ocr()
        deadline = ad_started + float(self.config.ad_timeout_seconds)
        saw_countdown = False
        last_countdown_text = ""
        countdown_signature = None
        countdown_changed_at: Optional[float] = None
        last_logged_seconds: Optional[int] = -1
        last_return_click = 0.0
        saved_first = False
        saved_return = False
        next_ocr_at = time.monotonic()

        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_main:
                return "ended", "倒计时广告结束，已自动回到主界面"
            if not f.is_app:
                return "left_app", "当前焦点离开囧次元：%s" % f.short

            now = time.monotonic()
            if now >= next_ocr_at:
                try:
                    image = self.adb.screencap_image()
                except AssistantError:
                    self.sleep(0.5)
                    continue
                self._emit("preview", image=image)
                iw, ih = image.size
                try:
                    top_hits = self._ocr.read(image, top_box(iw, ih))
                except VisionUnavailable as exc:
                    raise AssistantError(str(exc)) from exc
                cd: CountdownInfo = countdown_from_hits(top_hits)
                if cd.active:
                    signature = (cd.seconds, "" if cd.seconds is not None else cd.text)
                    if not saw_countdown:
                        saw_countdown = True
                        countdown_signature = signature
                        countdown_changed_at = now
                        sec = ("%d 秒" % cd.seconds) if cd.seconds is not None else "（识别到倒计时文字）"
                        self.log("奖励广告判定：识别到倒计时读数 %s，继续观察是否正常递减。" % sec)
                    elif signature != countdown_signature:
                        countdown_signature = signature
                        countdown_changed_at = now
                        self.log("倒计时读数发生变化，继续观察（本轮判定以倒计时是否持续正常递减为准）。", "debug")
                    if cd.seconds != last_logged_seconds:
                        if cd.seconds is not None:
                            self.log("广告倒计时：%d 秒" % cd.seconds, "debug")
                        last_logged_seconds = cd.seconds
                    if cd.text != last_countdown_text:
                        last_countdown_text = cd.text
                        if not saved_first:
                            self._save_image("倒计时广告_%02d" % attempt, image)
                            saved_first = True

                    # 下载推广白卡会挡住视频并把倒计时停住；点广告的“返回看广告”继续观看。
                    try:
                        return_hits = self._ocr.read(image, return_box(iw, ih))
                    except VisionUnavailable as exc:
                        raise AssistantError(str(exc)) from exc
                    ret_hit = find_return_to_ad(return_hits)
                    if ret_hit is not None and now - last_return_click >= 1.5:
                        if not saved_return:
                            self._save_image("点击返回看广告_%02d" % attempt, image)
                            saved_return = True
                        self.log("倒计时广告里的推广浮层遮挡画面，点击“返回看广告”继续观看（不下载、不浏览）。")
                        self.adb.tap(ret_hit.x, ret_hit.y)
                        last_return_click = time.monotonic()
                        self.sleep(1.1)
                        next_ocr_at = time.monotonic() + 0.15
                        continue
                    if ret_hit is not None:
                        next_ocr_at = time.monotonic() + 0.45
                        self.sleep(0.3)
                        continue

                    # 假倒计时停在 10 秒等固定值不动，并诱导“点击跳转拿奖励”。
                    # 只在有数字的倒计时超过阈值仍未变化、且检测到跳转拿奖励 CTA 时触发；
                    # 真正递减的倒计时（即使中途有下载推广浮层）仍按合规广告继续观看。
                    # 按用户真机验证的标准流程处理此类广告，不再直接判死退出。
                    stalled = bool(
                        cd.seconds is not None
                        and countdown_changed_at is not None
                        and now - countdown_changed_at >= COUNTDOWN_STALL_SECONDS
                    )
                    if stalled:
                        try:
                            offer_hits = self._ocr.read(image, jump_offer_box(iw, ih))
                        except VisionUnavailable as exc:
                            raise AssistantError(str(exc)) from exc
                        jump_hit = find_jump_reward_cta(offer_hits)
                        if jump_hit is not None:
                            self._save_image("卡秒数跳转诱导_%02d" % attempt, image)
                            msg = "倒计时停在 %d 秒不再变化，且要求点击跳转拿奖励（%s）" % (
                                cd.seconds, jump_hit.text
                            )
                            self.log(
                                msg + "。按标准流程观看：点击跳转→等待12秒→返回→"
                                "读取成功获得奖励等提示→点击跳过。",
                                "warn",
                            )
                            ok, detail = self._follow_jump_reward_route(attempt, jump_hit)
                            if ok:
                                return "jump_completed", msg + "；跳转任务流程完成，" + detail
                            return "jump_failed", msg + "；跳转任务流程未完成：" + detail
                    next_ocr_at = time.monotonic() + 1.0
                else:
                    if not saw_countdown:
                        top_text = " / ".join(h.text for h in top_hits if h.conf >= 0.35)
                        dl = detect_download_text(top_hits)
                        elapsed = now - ad_started
                        if WINDMILL_ACTIVITY_MARKER in f.activity:
                            try:
                                ad_ui = self.adb.dump_ui(retries=1, timeout=8.0)
                            except AssistantError as exc:
                                ad_ui = None
                                self.log("关闭型广告控件探测暂失败：%s" % exc, "debug")
                            if ad_ui is not None and find_windmill_skip_button(ad_ui, f) is not None:
                                self.evidence("可关闭奖励插屏_%02d" % attempt, ui=ad_ui, image=image)
                                msg = "可关闭的奖励插屏：Windmill SDK 右上角“关闭”型（到账以 App 为准）"
                                self.log("广告判定结果：" + msg)
                                return "windmill_close", msg
                        if dl and elapsed >= 1.3:
                            self._save_image("退出不合规广告_%02d" % attempt, image)
                            msg = "无倒计时的下载/安装/登录诱导广告（%s）" % dl
                            self.log("跳过本次广告：" + msg + "。立即退出广告，重新观看。", "warn")
                            return "bad_download", msg
                        if elapsed >= 5.0:
                            self._save_image("退出不合规广告_%02d" % attempt, image)
                            msg = "广告已打开但没有倒计时（识别到：%s）" % (top_text[:80] or "无文字")
                            self.log("跳过本次广告：" + msg + "。按“只观看有倒计时广告”规则退出并重新匹配。", "warn")
                            return "bad_no_countdown", msg
                    next_ocr_at = time.monotonic() + 0.65
            self.sleep(0.35)
        return "timeout", "等待奖励广告结束超时"

    def _confirm_reward_credit(self, timeout: float = 30.0) -> Tuple[bool, str]:
        """倒计时结束后等待 App 给出“翻倍成功”并回到任务页确认已签。"""
        deadline = time.monotonic() + timeout
        last_ocr_at = 0.0
        saw_hint = ""
        last_ui: Optional[UiSnapshot] = None
        started = time.monotonic()
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_app and not f.is_main:
                self.log("奖励广告后弹出了额外广告（%s），退出广告，不退出应用。" % f.activity, "warn")
                self.exit_ads("退出奖励后的额外广告")
                self.sleep(0.5)
                continue
            if not f.is_main:
                self.sleep(0.4)
                continue
            try:
                last_ui = self.adb.dump_ui()
            except AssistantError:
                self.sleep(0.5)
                continue
            st = parse_task_state(last_ui, self.width, self.height)
            if st.recognized and st.double_done:
                self.log("任务页已确认：翻倍成功，今日“已签”，金币 %s。" % (st.coin if st.coin is not None else "未知"))
                self.evidence("翻倍到账", last_ui)
                return True, "翻倍成功，任务页今天已显示“已签”（金币 %s）" % (st.coin if st.coin is not None else "未知")

            now = time.monotonic()
            if now - last_ocr_at >= 1.2:
                last_ocr_at = now
                try:
                    image = self.adb.screencap_image()
                    self._emit("preview", image=image)
                    hits = self._ocr.read(image, success_box(*image.size))
                except AssistantError:
                    hits = []
                hint = success_hint_from_hits(hits)
                if hint and hint != saw_hint:
                    saw_hint = hint
                    self.log("画面提示：%s。等待任务页刷新…" % hint)
                    self._save_image("翻倍成功提示", image)

            elapsed = now - started
            if st.recognized and st.signed_today and st.double_pending and not saw_hint and elapsed >= 4.0:
                return False, "广告结束后任务页仍显示“待翻倍”，本次未确认到账"
            if not st.recognized and (is_normal_success_overlay(last_ui) or is_double_dialog(last_ui)) and not saw_hint and elapsed >= 2.5:
                return False, "已返回翻倍入口，但未出现奖励到账提示"
            self.sleep(0.55)
        return False, "等待翻倍奖励到账确认超时"

    def watch_for_double(self, first_start_ui: Optional[UiSnapshot] = None) -> Tuple[bool, str]:
        """按广告类型观看/处理奖励广告；不合规退出重看。返回 (是否已翻倍, 说明)。"""
        attempts = int(self.config.max_attempts)
        last_reason = ""
        pending_start = first_start_ui
        for attempt in range(1, attempts + 1):
            self._check_cancel()
            if pending_start is not None:
                ui = pending_start
                pending_start = None
                self.log("从普通签到成功浮层的“看视频再领”按钮继续翻倍")
            else:
                ui, prep = self._prepare_double_entry()
                if prep == "done":
                    return True, "翻倍已到账（任务页今天显示已签）"
                if ui is None or prep != "prompt":
                    last_reason = "未能打开翻倍奖励入口（%s）" % prep
                    self.log(last_reason + "，稍后重试", "warn")
                    self.sleep(0.8)
                    continue
            btn = find_reward_cta_button(ui)
            if btn is None:
                self.evidence("找不到看视频按钮_%02d" % attempt, ui)
                last_reason = "翻倍入口内没有找到“看视频再领金币”按钮"
                self.log(last_reason, "warn")
                self.sleep(0.8)
                continue
            self._status("观看翻倍广告（第 %d/%d 次）" % (attempt, attempts))
            self.log("第 %d/%d 次尝试：点击“看视频再领金币”（%d,%d）" % ((attempt, attempts) + btn.bounds.center))
            self.adb.tap(*btn.bounds.center)
            opened = self._await_ad_open(11.0)
            if opened is None:
                last_reason = "点击翻倍按钮后未打开广告（可能广告未就绪）"
                self.log(last_reason + "，不重复点击，稍后重新匹配", "warn")
                self._settle_main(0.8)
                self.sleep(0.8)
                continue
            f, ad_started = opened
            self.log("已进入广告界面：%s" % f.short)
            outcome, why = self._watch_reward_ad(ad_started, attempt)
            self.log("广告判定结果：%s" % why)
            if outcome == "windmill_close":
                self._status("关闭广告并确认翻倍奖励")
                if self._exit_windmill_ad():
                    self._status("确认翻倍奖励到账")
                    ok, detail = self._confirm_reward_credit()
                    if ok:
                        return True, detail
                    last_reason = detail
                    self.log("关闭广告后未确认到账：" + detail + "；退出残留广告后继续重试。", "warn")
                else:
                    last_reason = "关闭型奖励广告未能通过右上角“关闭”安全退出"
                    self.log(last_reason + "；退出残留广告后重试。", "warn")
            elif outcome == "ended":
                self._status("确认翻倍奖励到账")
                ok, detail = self._confirm_reward_credit()
                if ok:
                    return True, detail
                last_reason = detail
                self.log("本轮未确认到账：" + detail + "；退出残留广告后继续重试。", "warn")
            elif outcome == "jump_completed":
                self._status("确认翻倍奖励到账")
                ok, detail = self._confirm_reward_credit()
                if ok:
                    return True, detail
                last_reason = detail
                self.log("跳转任务完成后未确认到账：" + detail + "；退出残留广告后继续重试。", "warn")
            elif outcome == "jump_failed":
                last_reason = "跳转任务广告流程未完成：" + why
                self.log(last_reason + "；退出当前广告后继续重试。", "warn")
            elif outcome == "timeout":
                last_reason = "等待倒计时奖励广告结束超时"
                self.log(last_reason + "；退出当前广告后重试。", "warn")
            else:
                last_reason = "跳过不合规广告：" + why
                self.log("立即退出当前广告，稍后重新匹配奖励广告。", "warn")

            if not self.focus().is_main:
                if not self.exit_ads("退出当前广告，准备重看"):
                    return False, "未能退出广告回到囧次元（不退出应用）"
            self._settle_main(0.9)
            self.sleep(self.config.poll_seconds)

        return False, "已尝试 %d 次，仍未确认翻倍奖励到账。最后原因：%s" % (attempts, last_reason or "未知")

    # ---- MuMu 生命周期：启动 → 隐藏后台 → ADB → 完成关闭 ----
    def _prepare_emulator(self) -> None:
        """确保指定 MuMu 实例已启动、窗口隐藏、Android 与 ADB 就绪。"""
        if not self.config.manage_mumu:
            self._status("连接 MuMu ADB")
            self.adb.connect()
            return
        if not self.emulator.available:
            self.log("未找到 MuMuManager.exe，无法自动启动/隐藏/关闭 MuMu；尝试连接已运行的 ADB。", "warn")
            self._status("连接 MuMu ADB")
            self.adb.connect()
            return

        was_running = self.emulator.is_running()
        launch_error = ""
        if was_running:
            self.log("检测到 MuMu 实例 %d 正在运行。" % self.config.device_index)
        else:
            self._status("启动 MuMu 模拟器…")
            self.log("MuMu 实例 %d 未运行，正在自动启动（首次开机约需 1–2 分钟）…" % self.config.device_index)
            launched = False
            for attempt in range(1, 4):
                try:
                    self.emulator.launch()
                    launched = True
                    break
                except Exception as exc:
                    launch_error = str(exc)
                    self.log("MuMu 启动异常（第 %d/3 次）：%s" % (attempt, launch_error), "warn")
                    if self.emulator.is_running():
                        launched = True
                        break
                    # MuMu 偶发启动失败时会留下崩溃弹窗/启动器残留。先只清理
                    # MuMu 用户态残留，再重试官方启动；不动系统服务与模拟器数据。
                    cleaned, why = self.emulator._kill_remaining_processes()
                    if not cleaned:
                        raise AssistantError("MuMu 启动失败且无法清理残留进程：%s" % why) from exc
                    self.log("已清理启动失败残留的用户态进程，2 秒后自动重试…", "warn")
                    self.sleep(2.0)
            if not launched:
                raise AssistantError("MuMu 启动失败（已自动重试 3 次）：%s" % launch_error)
            self.sleep(0.9)
        if self.emulator.hide_window():
            self.log("MuMu 窗口已隐藏到后台；操作过程只在本程序的 ADB 预览窗口中查看。")
        else:
            self.log("隐藏 MuMu 窗口未成功：%s；仍继续通过 ADB 操作。" % self.emulator.last_error, "warn")

        self._status("等待 MuMu 启动并连接 ADB…")
        # 进程刚运行也可能仍在冷启动；统一给足首次开机预算，就绪后会立即返回。
        deadline = time.monotonic() + 200.0
        last = ""
        booted = False
        last_note = 0.0
        stopped_since = 0.0
        recoveries = 2
        while time.monotonic() < deadline:
            self._check_cancel()
            if not self.emulator.is_running():
                last = "MuMu 进程未运行"
                if not stopped_since:
                    stopped_since = time.monotonic()
                if recoveries > 0 and time.monotonic() - stopped_since >= 6.0:
                    # 启动命令已返回成功、但启动进程随后消失：清理残留后自动重试。
                    recoveries -= 1
                    self.log("MuMu 启动进程未运行，清理残留并自动恢复（剩余 %d 次）…" % recoveries, "warn")
                    cleaned, why = self.emulator._kill_remaining_processes()
                    if not cleaned:
                        last = "无法清理启动失败残留：%s" % why
                        self.sleep(2.0)
                        continue
                    try:
                        self.emulator.launch()
                        self._status("启动 MuMu 模拟器…")
                        stopped_since = time.monotonic()
                        last_note = 0.0
                    except Exception as exc:
                        last = "MuMu 重试启动失败：%s" % exc
                    self.sleep(2.0)
                    continue
                self.sleep(2.0)
                continue
            stopped_since = 0.0
            try:
                self.adb.connect(wait_seconds=2.5)
                if self.adb.shell("getprop sys.boot_completed", timeout=6.0).strip() == "1":
                    booted = True
                    break
                last = "Android 仍在开机"
            except AssistantError as exc:
                last = str(exc)
            if time.monotonic() - last_note >= 10.0:
                self._status("等待 MuMu 启动（首次开机约 1–2 分钟）…")
                last_note = time.monotonic()
            self.sleep(2.0)
        if not booted:
            raise AssistantError("等待 MuMu 启动或 ADB 就绪超时：%s" % last)
        # 开机过程中 MuMu 有可能重新显示窗口，就绪后再隐藏一次。
        self.emulator.hide_window()
        self.log("MuMu Android 已就绪，ADB 连接正常。")

    def _finish_after_complete(self, report: dict) -> None:
        """成功完成后先展示结果片刻，再关闭 MuMu 全部实例和进程并让程序退出。"""
        if not self.config.auto_shutdown or report.get("mode") != "full":
            report["will_exit"] = False
            return
        if not self.emulator.available:
            report["will_exit"] = False
            report["shutdown_message"] = "未找到 MuMuManager.exe，无法自动关闭 MuMu。"
            self.log(report["shutdown_message"], "warn")
            return
        self._status("签到完成，准备自动关闭")
        self.log(
            "任务完成：%d 秒后关闭 MuMu 全部实例、主程序及相关进程，并退出本程序…"
            % self.config.shutdown_delay_seconds
        )
        self.sleep(float(self.config.shutdown_delay_seconds))
        self._status("正在关闭 MuMu 模拟器…")
        closed, message = self.emulator.shutdown(wait_seconds=40.0)
        report["emulator_shutdown"] = closed
        report["shutdown_message"] = message
        report["will_exit"] = bool(closed)
        if closed:
            self.log(message + "；本程序即将自动退出。")
            self._status("已关闭 MuMu，程序退出")
        else:
            self.log(message, "error")
            self._status("自动关闭 MuMu 失败，程序暂不退出")

    # ---- 主流程 ----
    def run(self, mode: str = "full") -> dict:
        """mode: 'full' 一键签到；'check' 只读检测。返回可直接展示的结构化结果。"""
        report = {
            "ok": False,
            "mode": mode,
            "when": _dt.datetime.now().isoformat(timespec="seconds"),
            "coin_before": None,
            "coin_after": None,
            "normal_done": False,
            "double_done": False,
            "message": "",
            "log_dir": str(self.log_dir),
            "will_exit": False,
            "emulator_shutdown": None,
        }
        try:
            if mode not in ("full", "check"):
                raise AssistantError("未知运行模式：%s" % mode)
            self.log("===== 囧次元签到助手启动 =====")
            self.log("ADB：%s ｜ 设备：%s" % (self.config.adb_path, self.config.serial))
            self._prepare_emulator()
            self.width, self.height = self.adb.screen_size()
            self.log("ADB 已连接，屏幕 %d×%d" % (self.width, self.height))
            # 连上 ADB 即刷新程序自己的预览，不必等进入任务页。
            self.screenshot("ADB连接后预览", quiet=True)
            f = self.focus()
            self.log("当前焦点：%s" % f.short)
            if f.is_main:
                pass
            elif f.is_app:
                self.exit_ads("启动时发现残留广告")
            else:
                self.log("囧次元不在前台，正常启动 App…")
                self.adb.start_app()
                self.sleep(2.2)

            ui = self.goto_task()
            self.screenshot("当前任务页", quiet=True)
            st = parse_task_state(ui, self.width, self.height)
            self._apply_state(st)
            report["coin_before"] = st.coin
            self.log("初始状态：" + st.summary())
            if not st.recognized:
                raise AssistantError("未能识别任务页（可能界面改版或未登录）。")
            if mode == "check":
                report["normal_done"] = bool(st.signed_today)
                report["double_done"] = bool(st.double_done)
                report["coin_after"] = st.coin
                report["message"] = st.summary()
                report["ok"] = True
                self._status("检测完成")
                self.log("只读检测完成：" + st.summary())
                return report

            overlay_ui: Optional[UiSnapshot] = None
            # 1) 普通签到（今日已手动签到则跳过，不会重复签）
            if not st.signed_today:
                overlay_ui, st_after = self.perform_normal_sign(ui)
                if st_after is not None:
                    st = st_after
                else:
                    # 成功浮层里没有金币总数；先显示状态，最终验证时补回真实金币。
                    st = TaskState(True, None, True, True, False, "", [], False)
                self._apply_state(st)
                self.log("普通签到后：" + st.summary())
                if not st.signed_today:
                    raise AssistantError("普通签到没有成功：任务页仍显示今日未签到。")
            else:
                self.log("今日普通签到已完成，自动跳过。")

            # 2) 每日翻倍（仅今日尚未翻倍才执行）
            if st.double_pending and not st.double_done:
                self._status("进行每日翻倍签到")
                ok, why = self.watch_for_double(first_start_ui=overlay_ui)
                self.log("翻倍结果：" + why, "info" if ok else "warn")
                if not ok:
                    report["normal_done"] = bool(st.signed_today)
                    report["double_done"] = False
                    report["message"] = why
                    self._apply_state(st)
                    self._evidence_failure(why)
                    self._status("翻倍未确认")
                    return report
            elif st.double_done:
                self.log("今日已经完成过普通签到和翻倍签到，本次不重复操作。")

            # 3) 最终确认（必须读到稳定任务页的“今天/已签”）
            self._status("验证到账")
            final_ui = self._wait_final_task_ui(timeout=16.0)
            st_final = parse_task_state(final_ui, self.width, self.height)
            self._apply_state(st_final)
            report["coin_after"] = st_final.coin
            report["normal_done"] = bool(st_final.signed_today)
            report["double_done"] = bool(st_final.double_done)
            report["ok"] = bool(st_final.signed_today and st_final.double_done)
            report["message"] = st_final.summary() if st_final.recognized else "流程结束，但未能读取最终任务页状态。"
            if report["ok"]:
                self.log("最终状态：" + report["message"])
                self._status("今日签到完成")
            else:
                self.log("最终状态未确认：" + report["message"], "warn")
                self._status("需要检查结果")
            self.evidence("最终任务页", final_ui)
            if report["ok"] and mode == "full":
                self._finish_after_complete(report)
            return report
        except Cancelled as exc:
            report["message"] = str(exc)
            self._status("已停止")
            self.log(str(exc), "warn")
            return report
        except AssistantError as exc:
            report["message"] = str(exc)
            self._status("执行失败")
            self.log(str(exc), "error")
            return report
        except Exception as exc:  # 保留诊断信息，不让 GUI 线程静默崩溃。
            report["message"] = "未预期错误：%s: %s" % (type(exc).__name__, exc)
            self._status("出现异常")
            self.log(report["message"], "error")
            try:
                self.evidence("异常现场")
            except Exception:
                pass
            return report

    def _wait_final_task_ui(self, timeout: float = 16.0) -> UiSnapshot:
        deadline = time.monotonic() + timeout
        last_ui: Optional[UiSnapshot] = None
        while time.monotonic() < deadline:
            self._check_cancel()
            f = self.focus()
            if f.is_app and not f.is_main:
                self.exit_ads("最终验证前退出残留广告")
                continue
            if not f.is_main:
                self.sleep(0.4)
                continue
            try:
                ui = self.adb.dump_ui()
            except AssistantError:
                self.sleep(0.5)
                continue
            last_ui = ui
            st = parse_task_state(ui, self.width, self.height)
            if st.recognized:
                return ui
            # 翻倍成功浮层会自动消失，不点任何地方。
            self.sleep(0.7)
        if last_ui is not None:
            return last_ui
        raise AssistantError("未能读取最终任务页状态（可能仍停留在结算浮层）。")

    def _evidence_failure(self, why: str) -> None:
        try:
            ui = self.adb.dump_ui(retries=1)
            self.evidence("翻倍未确认", ui)
        except Exception:
            self.screenshot("翻倍未确认", quiet=True)

    def _apply_state(self, st: TaskState) -> None:
        coin = ("金币 " + str(st.coin)) if st.coin is not None else "金币未知"
        if st.signed_today is False:
            sign = "未签到"
        elif st.signed_today and st.double_done:
            sign = "今日已完成"
        elif st.signed_today and st.double_pending:
            sign = "已签到 / 待翻倍"
        elif st.signed_today:
            sign = "今日已签到"
        else:
            sign = "状态未知"
        self._state_event("金币", coin)
        self._state_event("今日", sign)
        if st.status:
            self._state_event("状态", st.status)
