"""不可逆热力图渲染（隐私边界）。

设计要点
--------
* 输入是**原始帧**，输出**只有 JPEG 字节**。本模块不保留、不返回任何原始像素，
  调用方拿不到可逆的图像数据。
* 处理链：灰度 → 马赛克降采样 → 高斯模糊/辉光 → 对比度拉伸 → 伪彩映射 → JPEG。
  其中马赛克 + 伪彩替换是强不可逆步骤：颜色只表达亮度分布，无法还原纹理、
  人脸或文字。这与 `esp32cam-usb-stream/host/privacy_filter.py` 的思路一致，
  但改用项目环境里已有的 Pillow + numpy（树莓派上无需 OpenCV）。
* 原始帧在 `render()` 返回前被显式释放；本模块没有任何把原图写盘/编码的代码路径。
"""

from __future__ import annotations

import io
from functools import lru_cache
from typing import Dict, Union

import numpy as np
from PIL import Image, ImageFilter, ImageOps

FrameLike = Union[np.ndarray, Image.Image, bytes]


# --------------------------------------------------------------------------- LUT
def _lerp_lut(stops, size: int = 256) -> np.ndarray:
    """把若干 (位置, R, G, B) 锚点插值成 size×3 的 uint8 调色板。"""
    pos = np.array([s[0] for s in stops], dtype=np.float32)
    rgb = np.array([[s[1], s[2], s[3]] for s in stops], dtype=np.float32)
    x = np.linspace(0.0, 1.0, size, dtype=np.float32)
    out = np.empty((size, 3), dtype=np.float32)
    for c in range(3):
        out[:, c] = np.interp(x, pos, rgb[:, c])
    return np.clip(out, 0, 255).astype(np.uint8)


def _turbo_lut(size: int = 256) -> np.ndarray:
    """Google Turbo 的 5 阶多项式近似，比 JET 更均匀、更适合热力图。"""
    v = np.linspace(0.0, 1.0, size, dtype=np.float64)
    r = (0.13572138 + 4.61539260 * v - 42.66032258 * v**2 + 132.13108234 * v**3
         - 152.94239396 * v**4 + 59.28637943 * v**5)
    g = (0.09140261 + 2.19418839 * v + 4.84296658 * v**2 - 14.18503333 * v**3
         + 4.27729857 * v**4 + 2.82956604 * v**5)
    b = (0.10667330 + 12.64194608 * v - 60.58204836 * v**2 + 110.36276771 * v**3
         - 89.90310912 * v**4 + 27.34824973 * v**5)
    return np.clip(np.stack([r, g, b], axis=1) * 255.0, 0, 255).astype(np.uint8)


_ANCHORS = {
    "inferno": [
        (0.00, 0, 0, 4), (0.14, 40, 11, 84), (0.29, 101, 21, 110),
        (0.43, 159, 42, 99), (0.57, 212, 72, 66), (0.71, 245, 125, 21),
        (0.86, 250, 193, 39), (1.00, 252, 255, 164),
    ],
    "jet": [
        (0.00, 0, 0, 128), (0.16, 0, 0, 255), (0.33, 0, 255, 255),
        (0.50, 0, 255, 0), (0.66, 255, 255, 0), (0.83, 255, 0, 0),
        (1.00, 128, 0, 0),
    ],
    "ice": [
        (0.00, 2, 10, 30), (0.14, 8, 48, 107), (0.29, 33, 113, 181),
        (0.43, 66, 146, 198), (0.57, 107, 174, 214), (0.71, 158, 202, 225),
        (0.86, 198, 219, 239), (1.00, 247, 251, 255),
    ],
}


@lru_cache(maxsize=None)
def colormap_lut(name: str) -> np.ndarray:
    name = name.lower()
    if name == "turbo":
        return _turbo_lut()
    if name in _ANCHORS:
        return _lerp_lut(_ANCHORS[name])
    raise ValueError(f"未知调色板 {name!r}，可选：turbo / inferno / jet / ice")


# ------------------------------------------------------------------------ renderer
class HeatmapRenderer:
    """原始帧 → 不可逆伪彩热力图（JPEG）。

    对外只暴露 `render()`，返回值是 JPEG bytes。没有 `render_raw()` 之类的出口。
    """

    def __init__(
        self,
        width: int = 320,
        height: int = 240,
        block: int = 8,
        blur_radius: float = 1.2,
        glow_radius: float = 4.0,
        quality: int = 55,
        colormap: str = "turbo",
    ) -> None:
        self.width = max(64, int(width))
        self.height = max(48, int(height))
        self.block = max(1, int(block))
        self.blur_radius = max(0.0, float(blur_radius))
        self.glow_radius = max(0.0, float(glow_radius))
        self.quality = min(95, max(20, int(quality)))
        self.colormap = colormap
        self.lut = colormap_lut(colormap)  # 预热，避免首帧抖动

    # -- input ---------------------------------------------------------------
    @staticmethod
    def _to_gray(frame: FrameLike) -> Image.Image:
        if isinstance(frame, Image.Image):
            return frame.convert("L")
        if isinstance(frame, (bytes, bytearray, memoryview)):
            with Image.open(io.BytesIO(bytes(frame))) as im:
                return im.convert("L")
        if isinstance(frame, np.ndarray):
            if frame.ndim == 2:
                return Image.fromarray(frame.astype(np.uint8), "L")
            if frame.ndim == 3 and frame.shape[2] == 3:
                # 约定：来源统一返回 RGB；OpenCV 来源在 sources.py 内已转换
                return Image.fromarray(frame.astype(np.uint8), "RGB").convert("L")
        raise TypeError(f"不支持的帧类型：{type(frame)!r}")

    # -- public --------------------------------------------------------------
    def render(self, frame: FrameLike) -> bytes:
        """执行不可逆变换，返回 JPEG bytes。原始帧不被保存。"""
        gray = self._to_gray(frame)

        # 1) 统一画幅（cover 裁切，避免变形）
        gray = ImageOps.fit(gray, (self.width, self.height), method=Image.BILINEAR)

        # 2) 马赛克：先缩到 1/block，再最近邻放大 —— 不可逆地丢掉细节
        if self.block > 1:
            small = gray.resize(
                (max(1, self.width // self.block), max(1, self.height // self.block)),
                Image.BILINEAR,
            )
            gray = small.resize((self.width, self.height), Image.NEAREST)

        # 3) 模糊 + 辉光：让亮度分布像热成像，而不是清晰照片
        if self.blur_radius > 0:
            sharp = gray.filter(ImageFilter.GaussianBlur(self.blur_radius))
            glow = gray.filter(ImageFilter.GaussianBlur(self.glow_radius))
            gray = Image.blend(sharp, glow, 0.35)

        # 4) 对比度拉伸（逐帧自适应，弱光下也能看清轮廓）
        gray = ImageOps.autocontrast(gray, cutoff=1)

        # 5) 灰度 → 伪彩：颜色只编码亮度，纹理已在前两步被抹掉
        lum = np.asarray(gray, dtype=np.uint8)
        rgb = self.lut[lum]
        img = Image.fromarray(rgb, "RGB")

        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.quality, optimize=False, subsampling=2)

        # 6) 尽快释放中间像素引用（Python 无法保证零化，但不保留任何引用）
        del lum, rgb, img, gray
        return buf.getvalue()

    def describe(self) -> Dict[str, object]:
        return {
            "format": "jpeg",
            "width": self.width,
            "height": self.height,
            "block": self.block,
            "quality": self.quality,
            "colormap": self.colormap,
            "privacy": "heatmap_only",
        }
