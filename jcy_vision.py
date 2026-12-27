# -*- coding: utf-8 -*-
"""广告画面 OCR（只用于判断广告类型，不读取或上传任何账号信息）。

为什么需要截图 OCR：
奖励视频播放时，Android 的 uiautomator dump 可能因为画面持续播放而拿不到
新树，甚至只返回上一页的旧节点。倒计时和“返回看广告”都是屏幕上清楚可见的
文字，因此对截图顶部/弹层区域做本地 OCR 更可靠。识别在本机 EasyOCR 中完成。
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple


class VisionUnavailable(RuntimeError):
    """本地 OCR 或中文模型不可用。"""


@dataclass(frozen=True)
class OcrHit:
    text: str
    conf: float
    x: int
    y: int


@dataclass(frozen=True)
class CountdownInfo:
    active: bool = False
    seconds: Optional[int] = None
    text: str = ""


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


_COUNTDOWN_PATTERNS = (
    re.compile(r"(?P<num>\d{1,3})秒后(?:可|即可)?(?:领取|获得|解锁|结束|关闭|跳过|完成)"),
    re.compile(r"(?:还剩|剩余|倒计时|距结束|等待|停留)(?:时间)?[:：]?(?P<num>\d{1,3})(?:秒|s|S)"),
    re.compile(r"(?P<num>\d{1,3})(?:秒|s|S)(?:后|即|可|结束|关闭|跳过)"),
    re.compile(r"(?P<num>\d{1,3})秒后(?:可|即可)?"),
    re.compile(r"^(?P<num>\d{1,3})(?:秒|[sS])?$"),
)
_COUNTDOWN_HINT_TEXT = ("秒后可领取", "秒后领取", "秒后即可", "后可领取奖励", "倒计时")


def parse_countdown_text(text: str) -> CountdownInfo:
    """从一小段 OCR 文字里识别奖励倒计时。

    只匹配带“秒/倒计时”等明确语义的文字；版本号、广告介绍里的普通数字不会匹配。
    """
    s = normalize_text(text)
    if not s:
        return CountdownInfo()
    for rx in _COUNTDOWN_PATTERNS:
        m = rx.search(s)
        if m:
            return CountdownInfo(True, int(m.group("num")), s)
    if any(k in s for k in _COUNTDOWN_HINT_TEXT):
        return CountdownInfo(True, None, s)
    return CountdownInfo()


def countdown_from_hits(hits: Sequence[OcrHit]) -> CountdownInfo:
    ordered = sorted(hits, key=lambda h: (h.y, h.x))
    for hit in ordered:
        if hit.conf < 0.35:
            continue
        info = parse_countdown_text(hit.text)
        if info.active:
            return info
    # 某些 OCR 会把一行切成两段，再拼起来判断一次。
    joined = "".join(h.text for h in ordered if h.conf >= 0.35)
    return parse_countdown_text(joined)


def find_return_to_ad(hits: Sequence[OcrHit]) -> Optional[OcrHit]:
    """找到广告内“返回看广告”入口；不会匹配下载、浏览等营销按钮。"""
    best: Optional[OcrHit] = None
    for hit in hits:
        s = normalize_text(hit.text)
        if hit.conf < 0.45:
            continue
        if "返回" in s and "广告" in s and any(k in s for k in ("看", "观看", "继续")):
            if best is None or hit.conf > best.conf:
                best = hit
    return best


_JUMP_REWARD_TARGETS = (
    "拿奖励", "领奖励", "领取奖励", "拿福利", "领福利", "领取福利",
    "拿红包", "领红包", "领取红包", "拿权益", "领权益", "领取权益",
    "领话费", "拿话费", "领取话费",
)
_JUMP_REWARD_EXCLUDE = ("第三方", "详情页", "应用详情", "隐私", "权限")


def find_jump_reward_cta(hits: Sequence[OcrHit]) -> Optional[OcrHit]:
    """识别要求点击/扭动跳转才能拿奖励的诱导按钮；忽略详情页免责声明。"""
    best: Optional[OcrHit] = None
    for hit in hits:
        if hit.conf < 0.45:
            continue
        s = normalize_text(hit.text)
        if "跳转" not in s or not any(word in s for word in _JUMP_REWARD_TARGETS):
            continue
        if any(word in s for word in _JUMP_REWARD_EXCLUDE):
            continue
        if best is None or hit.conf > best.conf:
            best = hit
    return best


def find_skip_control(hits: Sequence[OcrHit]) -> Optional[OcrHit]:
    """定位广告自带右上角“跳过”文字入口（只匹配短标签）。"""
    best: Optional[OcrHit] = None
    for hit in hits:
        if hit.conf < 0.45:
            continue
        s = normalize_text(hit.text).strip("|｜丨,，。.·")
        if re.fullmatch(r"跳过(?:广告|视频)?", s):
            if best is None or hit.conf > best.conf:
                best = hit
    return best


_RETENTION_REJECT_KEYS = (
    "坚持退出", "坚持离开", "仍要退出", "仍然退出", "仍要离开",
    "残忍离开", "狠心离开", "绝情离开", "坚决离开", "直接离开",
    "确认退出", "确认离开", "确认放弃", "放弃奖励", "放弃领取",
    "放弃福利", "放弃红包", "放弃权益", "放弃本次", "放弃机会",
    "放弃领取奖励", "残忍拒绝", "狠心拒绝", "拒绝奖励", "拒绝领取",
    "拒绝福利", "拒绝红包", "退出观看", "不领了", "不要了", "不看了",
)
_RETENTION_CONTINUE_KEYS = (
    "继续观看", "继续看", "继续体验", "点击拿奖励", "点击领取",
    "立即领取", "立即拿奖励", "马上领取", "留下领取", "留下看看",
    "再想想", "再看看",
)


def find_retention_exit_choice(hits: Sequence[OcrHit]) -> Optional[OcrHit]:
    """从“确定退出吗？”挽留弹窗里选拒绝/放弃奖励的安全选项。

    只接受明确的退出/拒绝/放弃类短标签，绝不选“继续观看”“点击拿奖励”。
    疑问句标题（如“确定退出吗?”）和底部说明文字不会匹配。
    """
    best: Optional[OcrHit] = None
    for hit in hits:
        if hit.conf < 0.48:
            continue
        s = normalize_text(hit.text)
        if not s or any(ch in s for ch in "？?"):
            continue
        if any(word in s for word in _RETENTION_CONTINUE_KEYS):
            continue
        is_short_reject = s in ("拒绝", "放弃", "退出")
        is_strong_reject = any(word in s for word in _RETENTION_REJECT_KEYS)
        if not (is_short_reject or is_strong_reject):
            continue
        if len(s) > 12:
            continue
        if best is None or hit.conf > best.conf:
            best = hit
    return best


def success_hint_from_hits(hits: Sequence[OcrHit]) -> str:
    """识别奖励到账的结果提示（用于在任务页刷新之前确认成功浮层）。"""
    words = ("翻倍成功", "奖励已翻倍", "奖励已到账", "翻倍奖励已到账", "奖励到账")
    for hit in hits:
        if hit.conf < 0.45:
            continue
        s = normalize_text(hit.text)
        if any(w in s for w in words):
            return s
    return ""


def reward_completion_from_hits(hits: Sequence[OcrHit]) -> str:
    """识别返回奖励页后的“已完成任务/成功获得奖励”完成提示。

    实拍中 OCR 可能把“已”误读为“巳”，所以匹配稳定的“完成任务”片段。
    此时右上角通常有广告自身的“跳过”，可安全关闭并等待 App 到账。
    不匹配泛泛的“看10秒可直接拿奖励”“体验几秒就能获得奖励”等诱导语。
    """
    words = (
        "完成任务", "任务已完成", "任务完成", "恭喜获得奖励", "成功获得奖励",
        "已获得奖励", "奖励已到账", "奖励已发放", "奖励已领取", "领取成功",
        "返回看视频",
    )
    for hit in hits:
        if hit.conf < 0.45:
            continue
        s = normalize_text(hit.text)
        if any(word in s for word in words):
            return s
    return ""


def _model_dir() -> Optional[Path]:
    candidates = []
    # 标准 EasyOCR 缓存位置；项目旁 models/easyocr 便于离线拷贝模型。
    candidates.append(Path.home() / ".EasyOCR" / "model")
    candidates.append(Path(__file__).resolve().parent / "models" / "easyocr")
    for directory in candidates:
        try:
            if (directory / "craft_mlt_25k.pth").is_file() and (directory / "zh_sim_g2.pth").is_file():
                return directory
        except OSError:
            continue
    return None


class AdOcr:
    """懒加载 EasyOCR。模型只加载一次，约 6 秒；裁剪区域识别一次约 0.3 秒。"""

    def __init__(self) -> None:
        self._reader = None

    def _ensure_reader(self):
        if self._reader is not None:
            return self._reader
        try:
            import easyocr  # type: ignore
            import numpy  # type: ignore  # noqa: F401
        except Exception as exc:  # pragma: no cover - depends on user's Python
            raise VisionUnavailable(
                "缺少广告画面识别依赖（EasyOCR / numpy）。请在运行环境安装：python -m pip install easyocr pillow numpy"
            ) from exc
        directory = _model_dir()
        if directory is None:
            raise VisionUnavailable(
                "未找到 EasyOCR 中文模型（craft_mlt_25k.pth、zh_sim_g2.pth）。"
                "请把它们放在 用户目录\\.EasyOCR\\model，或本项目 models\\easyocr 后重试。"
            )
        try:
            cache = Path(tempfile.gettempdir()) / "jcy_sign_assistant_ocr"
            cache.mkdir(parents=True, exist_ok=True)
            self._reader = easyocr.Reader(
                ["ch_sim", "en"],
                gpu=False,
                download_enabled=False,
                verbose=False,
                model_storage_directory=str(directory),
                user_network_directory=str(cache),
            )
        except Exception as exc:
            raise VisionUnavailable("本地 OCR 模型加载失败：%s: %s" % (type(exc).__name__, exc)) from exc
        return self._reader

    def read(self, image, box: Optional[Tuple[int, int, int, int]] = None) -> List[OcrHit]:
        """image 支持 PIL.Image / 路径；box=(left,top,right,bottom)，返回屏幕绝对坐标。"""
        from PIL import Image  # type: ignore
        import numpy as np  # type: ignore

        if not isinstance(image, Image.Image):
            image = Image.open(image)
        rgb = image.convert("RGB")
        offset_x = offset_y = 0
        if box is not None:
            left, top, right, bottom = box
            left = max(0, left)
            top = max(0, top)
            right = min(rgb.width, right)
            bottom = min(rgb.height, bottom)
            offset_x, offset_y = left, top
            rgb = rgb.crop((left, top, right, bottom))
        arr = np.asarray(rgb)
        reader = self._ensure_reader()
        raw = reader.readtext(arr, detail=1, paragraph=False)
        hits: List[OcrHit] = []
        for pts, text, conf in raw:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            if not xs or not ys or not str(text).strip():
                continue
            hits.append(
                OcrHit(
                    text=str(text).strip(),
                    conf=float(conf),
                    x=offset_x + int(sum(xs) / len(xs)),
                    y=offset_y + int(sum(ys) / len(ys)),
                )
            )
        return hits


def top_box(width: int, height: int) -> Tuple[int, int, int, int]:
    return (int(width * 0.25), int(height * 0.035), width, int(height * 0.11))


def return_box(width: int, height: int) -> Tuple[int, int, int, int]:
    return (int(width * 0.18), int(height * 0.76), int(width * 0.88), int(height * 0.90))


def success_box(width: int, height: int) -> Tuple[int, int, int, int]:
    return (0, int(height * 0.44), width, int(height * 0.78))


def jump_offer_box(width: int, height: int) -> Tuple[int, int, int, int]:
    """卡秒数广告中间部位：用于找“点击跳转拿奖励”等诱导按钮。"""
    return (int(width * 0.10), int(height * 0.42), int(width * 0.90), int(height * 0.69))


def retention_box(width: int, height: int) -> Tuple[int, int, int, int]:
    """点“跳过”后出现的挽留弹窗区域，包含拒绝选项但避开广告顶部倒计时。"""
    return (0, int(height * 0.30), width, int(height * 0.72))
