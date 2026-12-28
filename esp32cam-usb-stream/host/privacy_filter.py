#!/usr/bin/env python3
"""
privacy_filter.py -- turns a normal camera frame into a privacy-preserving
pseudo-colour "thermal camera" image, optionally keeping the regions that
YOLO detected readable.

Why this order matters
----------------------
The heat-map transform is **destructive**: everything after it is a colour
ramp of a down-sampled luminance channel, so a detector could no longer find
anything in it.  The pipeline therefore always runs detection on the
*original* frame first and only then builds the heat map:

    raw BGR frame --> YOLO --> detections --> PrivacyFilter.apply(original)

Available modes
---------------
``heatmap``       whole frame becomes a heat map, nothing else
``heatmap_boxes`` heat map + the detected windows (blurred) + boxes/labels  *
``heatmap_clear`` heat map + the detected windows (sharp)  + boxes/labels
``thermal``       aggressive heat map (blocky, contrast stretched)
``pixelate``      mosaic only, no colour ramp
``blur``          gaussian blur only
``off``           pass the frame through untouched (boxes still optional)

``*`` = default: good privacy, and the bounding boxes prove detection works.

Everything is pure OpenCV + NumPy, no extra dependency.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from yolo_detector import Detection, class_color

#: friendly name -> cv2 colormap id (TURBO is nicer than JET when available)
COLORMAPS: Dict[str, int] = {
    "turbo": getattr(cv2, "COLORMAP_TURBO", cv2.COLORMAP_JET),
    "jet": cv2.COLORMAP_JET,
    "rainbow": cv2.COLORMAP_RAINBOW,
    "inferno": cv2.COLORMAP_INFERNO,
    "magma": cv2.COLORMAP_MAGMA,
    "hot": cv2.COLORMAP_HOT,
    "bone": cv2.COLORMAP_BONE,
    "viridis": cv2.COLORMAP_VIRIDIS,
    "parula": getattr(cv2, "COLORMAP_PARULA", cv2.COLORMAP_VIRIDIS),
}

MODES: Tuple[str, ...] = (
    "heatmap", "heatmap_boxes", "heatmap_clear", "thermal",
    "pixelate", "blur", "off",
)

#: how the detected window itself is rendered
BOX_RENDERS: Tuple[str, ...] = ("blur", "clear", "heat", "black")

_FONT = cv2.FONT_HERSHEY_SIMPLEX


def _odd(n: int) -> int:
    n = max(1, int(n))
    return n if n % 2 else n + 1


@dataclass
class PrivacyInfo:
    """Small summary attached to every processed frame (for /status)."""

    mode: str
    colormap: str
    detections: int
    block: int
    out_size: Tuple[int, int]


class PrivacyFilter:
    """Stateless-ish heat map / pixelation renderer."""

    def __init__(
        self,
        mode: str = "heatmap_boxes",
        colormap: str = "turbo",
        block: int = 6,
        blur_sigma: float = 1.6,
        glow_sigma: float = 4.0,
        equalize: bool = True,
        normalize: bool = True,
        draw_boxes: bool = True,
        draw_legend: bool = True,
        draw_banner: bool = True,
        box_render: str = "blur",
        box_blur: int = 21,
        box_pad: float = 0.02,
        thickness: int = 2,
    ) -> None:
        self.mode = self._check(mode, MODES, "mode")
        self.colormap = self._check(colormap, tuple(COLORMAPS), "colormap")
        self.block = max(1, int(block))
        self.blur_sigma = float(blur_sigma)
        self.glow_sigma = float(glow_sigma)
        self.equalize = bool(equalize)
        self.normalize = bool(normalize)
        # NOTE: the flags are show_* so they never shadow the draw_* methods.
        self.show_boxes = bool(draw_boxes)
        self.show_legend = bool(draw_legend)
        self.show_banner = bool(draw_banner)
        self.box_render = self._check(box_render, BOX_RENDERS, "box_render")
        self.box_blur = _odd(box_blur)
        self.box_pad = float(box_pad)
        self.thickness = max(1, int(thickness))
        self._clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))

    # ------------------------------------------------------------------ util
    @staticmethod
    def _check(value: str, allowed: Sequence[str], what: str) -> str:
        value = str(value).strip().lower()
        if value not in allowed:
            raise ValueError(f"unknown {what} {value!r}; pick one of {list(allowed)}")
        return value

    @property
    def cmap_id(self) -> int:
        return COLORMAPS[self.colormap]

    def describe(self) -> dict:
        return {
            "mode": self.mode,
            "colormap": self.colormap,
            "block": self.block,
            "box_render": self.box_render,
            "draw_boxes": self.show_boxes,
            "draw_legend": self.show_legend,
        }

    # ------------------------------------------------------------- transforms
    def _heat(self, bgr: np.ndarray, block: Optional[int] = None,
              colormap: Optional[str] = None) -> np.ndarray:
        """Luminance -> pixelate -> smooth -> stretch -> colour ramp."""
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        step = block if block is not None else self.block

        if step > 1:                       # mosaic: also a strong privacy step
            small = cv2.resize(gray, (max(1, gray.shape[1] // step),
                                      max(1, gray.shape[0] // step)),
                               interpolation=cv2.INTER_AREA)
            gray = cv2.resize(small, (gray.shape[1], gray.shape[0]),
                              interpolation=cv2.INTER_NEAREST)
        if self.blur_sigma > 0:
            gray = cv2.GaussianBlur(gray, (0, 0), self.blur_sigma)
        if self.glow_sigma > 0:            # smooth gradients read as "thermal"
            glow = cv2.GaussianBlur(gray, (0, 0), self.glow_sigma)
            gray = cv2.addWeighted(gray, 0.65, glow, 0.35, 0)
        if self.equalize and step > 1:
            gray = self._clahe.apply(gray)
        if self.normalize:
            gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        cmap = COLORMAPS[colormap or self.colormap]
        return cv2.applyColorMap(gray, cmap)

    def _paste_detected_windows(self, out: np.ndarray, src: np.ndarray,
                                dets: Sequence[Detection]) -> None:
        """Repaint just the detected rectangles in-place (privacy carve-out)."""
        h, w = out.shape[:2]
        for d in dets:
            pad_x = int(round(d.width * self.box_pad))
            pad_y = int(round(d.height * self.box_pad))
            x1 = max(0, d.x1 - pad_x)
            y1 = max(0, d.y1 - pad_y)
            x2 = min(w, d.x2 + pad_x)
            y2 = min(h, d.y2 + pad_y)
            if x2 - x1 < 2 or y2 - y1 < 2:
                continue
            roi_src = src[y1:y2, x1:x2]
            if self.box_render == "clear":
                patch = roi_src
            elif self.box_render == "black":
                patch = np.empty_like(roi_src)
                patch[:] = (18, 18, 46)              # near-black, slightly blue
            elif self.box_render == "heat":
                patch = self._heat(roi_src, block=max(2, self.block // 2),
                                   colormap="inferno")
            else:                                    # "blur"
                patch = cv2.GaussianBlur(roi_src,
                                         (self.box_blur, self.box_blur), 0)
            out[y1:y2, x1:x2] = patch

    # ----------------------------------------------------------- annotations
    def draw_detections(self, img: np.ndarray,
                        dets: Sequence[Detection]) -> np.ndarray:
        """Boxes + `label 0.87` chips.  Works on any BGR image."""
        if not dets:
            return img
        h, w = img.shape[:2]
        scale = max(0.34, min(0.62, w / 640.0))
        for d in dets:
            color = class_color(d.cls_id)
            cv2.rectangle(img, (d.x1, d.y1), (d.x2, d.y2), color, self.thickness)

            text = f"{d.label} {d.score:.2f}"
            (tw, th), base = cv2.getTextSize(text, _FONT, scale, 1)
            ty = d.y1 - 4 if d.y1 - th - base - 4 >= 0 else d.y2 + th + base + 4
            ty = max(th + 2, min(ty, h - 2))
            x0 = max(0, min(d.x1, w - tw - 8))
            cv2.rectangle(img, (x0, ty - th - base - 2), (x0 + tw + 8, ty + 2),
                          color, -1)
            cv2.putText(img, text, (x0 + 4, ty - base // 2), _FONT, scale,
                        (0, 0, 0), 1, cv2.LINE_AA)
        return img

    def draw_legend(self, img: np.ndarray) -> np.ndarray:
        """Vertical colour bar so the output is unmistakably a heat map."""
        h, w = img.shape[:2]
        bar_h = int(h * 0.46)
        bar_w = max(9, int(w * 0.030))
        x0 = w - bar_w - max(10, int(w * 0.05))
        y0 = int(h * 0.10)
        if bar_h < 20 or x0 < 4:
            return img

        ramp = np.linspace(255, 0, bar_h, dtype=np.uint8).reshape(-1, 1)
        bar = cv2.applyColorMap(np.repeat(ramp, bar_w, axis=1), self.cmap_id)
        panel_x0, panel_x1 = max(0, x0 - 6), min(w, x0 + bar_w + 6)
        overlay = img.copy()
        cv2.rectangle(overlay, (panel_x0, y0 - 8),
                      (panel_x1, y0 + bar_h + 8), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.45, img, 0.55, 0, img)
        img[y0:y0 + bar_h, x0:x0 + bar_w] = bar
        cv2.rectangle(img, (x0, y0), (x0 + bar_w - 1, y0 + bar_h - 1),
                      (230, 230, 230), 1)

        sc = max(0.30, min(0.50, w / 640.0))
        cv2.putText(img, "HIGH", (panel_x0 + 2, y0 - 11), _FONT, sc,
                    (255, 255, 255), 1, cv2.LINE_AA)
        cv2.putText(img, "LOW", (x0, y0 + bar_h + int(14 + 10 * sc)), _FONT, sc,
                    (255, 255, 255), 1, cv2.LINE_AA)
        return img

    def draw_banner(self, img: np.ndarray, n_dets: int,
                    note: str = "YOLOv8n") -> np.ndarray:
        """Top-left chip naming the active stage (useful for screenshots)."""
        h, w = img.shape[:2]
        sc = max(0.32, min(0.52, w / 640.0))
        text = f"PRIVACY HEATMAP [{self.mode}]"
        sub = f"{note} | detected: {n_dets}"
        (tw, th), base = cv2.getTextSize(text, _FONT, sc, 1)
        (sw, sh), _ = cv2.getTextSize(sub, _FONT, sc * 0.85, 1)
        bw, bh = max(tw, sw) + 12, th + sh + base + 12
        overlay = img.copy()
        cv2.rectangle(overlay, (0, 0), (bw, bh), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.5, img, 0.5, 0, img)
        cv2.putText(img, text, (6, th + 4), _FONT, sc, (255, 255, 255), 1,
                    cv2.LINE_AA)
        cv2.putText(img, sub, (6, th + sh + base + 4), _FONT, sc * 0.85,
                    (120, 255, 190), 1, cv2.LINE_AA)
        return img

    # ----------------------------------------------------------------- public
    def apply(self, bgr: np.ndarray,
              dets: Optional[Sequence[Detection]] = None) -> np.ndarray:
        """Render one frame.  Detection must already have run on ``bgr``."""
        dets = list(dets or [])
        if bgr is None or bgr.size == 0:
            return bgr

        if self.mode == "off":
            out = bgr.copy()
        elif self.mode == "blur":
            out = cv2.GaussianBlur(bgr, (self.box_blur, self.box_blur), 0)
        elif self.mode == "pixelate":
            out = cv2.cvtColor(self._heat(bgr, block=max(4, self.block * 2)),
                               cv2.COLOR_BGR2GRAY)
            out = cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
        elif self.mode == "thermal":
            out = self._heat(bgr, block=max(6, self.block * 2),
                             colormap="inferno")
        elif self.mode in ("heatmap_boxes", "heatmap_clear"):
            out = self._heat(bgr)
            self._paste_detected_windows(out, bgr, dets)
        else:                                            # "heatmap"
            out = self._heat(bgr)

        if self.show_boxes and dets:
            self.draw_detections(out, dets)
        if self.show_legend and self.mode in (
                "heatmap", "heatmap_boxes", "heatmap_clear", "thermal"):
            self.draw_legend(out)
        if self.show_banner:
            self.draw_banner(out, len(dets))
        return out

    def info(self, dets: Sequence[Detection],
             shape: Tuple[int, ...]) -> PrivacyInfo:
        return PrivacyInfo(self.mode, self.colormap, len(list(dets)),
                           self.block, (int(shape[1]), int(shape[0])))

    # ------------------------------------------------- single-shot snapshots
    def heat_only(self, bgr: np.ndarray) -> np.ndarray:
        """The heat map with no detection carve-outs (for /snapshot/heatmap)."""
        out = self._heat(bgr)
        if self.show_legend:
            self.draw_legend(out)
        if self.show_banner:
            self.draw_banner(out, 0)
        return out

    def detect_only(self, bgr: np.ndarray,
                    dets: Sequence[Detection]) -> np.ndarray:
        """The untouched frame plus the detection boxes (for /snapshot/detect)."""
        out = bgr.copy()
        if self.show_boxes:
            self.draw_detections(out, list(dets))
        return out


