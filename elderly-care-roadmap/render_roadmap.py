#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
技术路线图渲染脚本（单源出双格式）

输出：
  roadmap.svg   矢量图 —— 可插入 Word / Visio / PPT，任意缩放不虚
  roadmap.png   位图   —— 2 倍超采样，可直接贴入申报书正文或微信发送
  preview.png   预览图 —— 缩小版，便于快速查看

运行： python3 render_roadmap.py
依赖： Pillow
"""
import os
from PIL import Image, ImageDraw, ImageFont

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
W, H = 1680, 1730
SCALE = 2
FONT_CJK = "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"
FONT_LAT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
HAVE_LAT = os.path.exists(FONT_LAT)
# Droid Sans Fallback 不含 ASCII 字形，故英文/数字/符号改用 DejaVu Sans 混排。
# SVG 侧依赖 CSS 的逐字形回退，把拉丁字体放在栈首即可。
FONT_STACK = ("Helvetica Neue, Arial, DejaVu Sans, Noto Sans CJK SC, "
              "Source Han Sans SC, Microsoft YaHei, PingFang SC, "
              "Droid Sans Fallback, sans-serif")

# ---------------------------------------------------------------- palette
PAL = {
    "L1": dict(main="#2563EB", tint="#EAF1FE", border="#C3D6F9", num="#A9C4F7"),
    "L2": dict(main="#0D9488", tint="#E6F6F4", border="#A9DED8", num="#9FD9D2"),
    "L3": dict(main="#E07A0C", tint="#FEF3E4", border="#F6D3A6", num="#FADCB6"),
    "L4": dict(main="#7C3AED", tint="#F3EDFE", border="#D5C4F8", num="#D6C6FA"),
}
K = dict(
    title="#0F172A", body="#334155", muted="#64748B", line="#E2E8F0", white="#FFFFFF",
    rose="#E11D48", rose_t="#FDE8ED", rose_b="#F6B9C7",
    amber="#EA9A0B", amber_t="#FEF5E0", amber_b="#F3D69A",
    green="#16A34A", green_t="#E7F7EC", green_b="#A9DFBB",
    slate="#475569", slate_t="#F1F5F9", slate_b="#CBD5E1",
    blue="#0369A1", blue_t="#E4F2FB", blue_b="#A9D3EB",
    flow="#64748B",
)

_fc = {}


def pfont(size, which=0):
    """which=0 → 拉丁/符号（DejaVu），which=1 → CJK（Droid）"""
    key = (which, int(round(size * SCALE)))
    if key not in _fc:
        path = FONT_LAT if (which == 0 and HAVE_LAT) else FONT_CJK
        _fc[key] = ImageFont.truetype(path, key[1])
    return _fc[key]


def fontidx(ch):
    return 0 if ord(ch) < 0x2E80 else 1


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Canvas:
    """逻辑坐标绘制，同时落 SVG 与 PNG。"""

    def __init__(self):
        self.img = Image.new("RGB", (int(W * SCALE), int(H * SCALE)), K["white"])
        self.draw = ImageDraw.Draw(self.img)
        self.svg = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
            f'viewBox="0 0 {W} {H}">',
            f'<rect width="{W}" height="{H}" fill="{K["white"]}"/>',
        ]
        self.warnings = []
        self.texts = []

    # ---- primitives -------------------------------------------------
    def rr(self, x, y, w, h, r=12, fill=None, stroke=None, sw=1.2):
        box = [x * SCALE, y * SCALE, (x + w) * SCALE, (y + h) * SCALE]
        if fill:
            self.draw.rounded_rectangle(box, radius=r * SCALE, fill=fill)
        if stroke:
            self.draw.rounded_rectangle(box, radius=r * SCALE, outline=stroke,
                                        width=max(1, int(round(sw * SCALE))))
        s = (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" ry="{r}" '
             f'fill="{fill or "none"}"')
        if stroke:
            s += f' stroke="{stroke}" stroke-width="{sw}"'
        self.svg.append(s + "/>")

    def rect(self, x, y, w, h, fill):
        self.draw.rectangle([x * SCALE, y * SCALE, (x + w) * SCALE, (y + h) * SCALE],
                            fill=fill)
        self.svg.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}"/>')

    def circle(self, cx, cy, r, fill):
        self.draw.ellipse([(cx - r) * SCALE, (cy - r) * SCALE,
                           (cx + r) * SCALE, (cy + r) * SCALE], fill=fill)
        self.svg.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{fill}"/>')

    def tri(self, pts, fill):
        self.draw.polygon([(p[0] * SCALE, p[1] * SCALE) for p in pts], fill=fill)
        p = " ".join(f"{a},{b}" for a, b in pts)
        self.svg.append(f'<polygon points="{p}" fill="{fill}"/>')

    def polyline(self, pts, color, w=2.0, dash=None):
        lw = max(1, int(round(w * SCALE)))
        if not dash:
            self.draw.line([(p[0] * SCALE, p[1] * SCALE) for p in pts], fill=color,
                           width=lw, joint="curve")
        else:
            dl, gl = dash
            for i in range(len(pts) - 1):
                (x1, y1), (x2, y2) = pts[i], pts[i + 1]
                ln = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
                if ln == 0:
                    continue
                ux, uy = (x2 - x1) / ln, (y2 - y1) / ln
                t = 0.0
                while t < ln:
                    e = min(t + dl, ln)
                    self.draw.line([(x1 + ux * t) * SCALE, (y1 + uy * t) * SCALE,
                                    (x1 + ux * e) * SCALE, (y1 + uy * e) * SCALE],
                                   fill=color, width=lw)
                    t = e + gl
        p = " ".join(f"{a},{b}" for a, b in pts)
        da = f' stroke-dasharray="{dash[0]} {dash[1]}"' if dash else ""
        self.svg.append(f'<polyline points="{p}" fill="none" stroke="{color}" '
                        f'stroke-width="{w}"{da} stroke-linecap="round" '
                        f'stroke-linejoin="round"/>')

    def _runs(self, s):
        runs = []
        for ch in s:
            i = fontidx(ch)
            if runs and runs[-1][1] == i:
                runs[-1][0] += ch
            else:
                runs.append([ch, i])
        return runs

    def measure(self, s, size):
        return sum(pfont(size, i).getlength(t) for t, i in self._runs(s)) / SCALE

    def text(self, x, y, s, size, color, anchor="start", bold=False, maxw=None):
        self.texts.append((s, size))
        wd = self.measure(s, size)
        if maxw is not None and wd > maxw:
            self.warnings.append(f"溢出 {wd:.0f}>{maxw}: {s}")
        x0 = x
        if anchor == "middle":
            x -= wd / 2
        elif anchor == "end":
            x -= wd
        sw = max(1, int(round(size * SCALE * 0.017))) if bold else 0
        for t, i in self._runs(s):
            f = pfont(size, i)
            self.draw.text((x * SCALE, y * SCALE), t, font=f, fill=color,
                           anchor="ls", stroke_width=sw, stroke_fill=color)
            x += f.getlength(t) / SCALE
        ta = {"start": "start", "middle": "middle", "end": "end"}[anchor]
        extra = f' stroke="{color}" stroke-width="0.7"' if bold else ""
        self.svg.append(
            f'<text x="{x0}" y="{y}" font-family="{FONT_STACK}" font-size="{size}" '
            f'fill="{color}" text-anchor="{ta}"{extra}>{esc(s)}</text>')

    def check_glyphs(self):
        """逐字检查是否缺字形（缺字形会渲染成方框）。用位图字节比对，避免 bbox 误报。"""
        nd, bad = {}, set()
        for s, size in self.texts:
            for ch in s:
                if ch in " \u3000":
                    continue
                i = fontidx(ch)
                f = pfont(size, i)
                key = (i, int(round(size * SCALE)))
                if key not in nd:
                    nd[key] = bytes(f.getmask("\uE000"))
                if bytes(f.getmask(ch)) == nd[key]:
                    bad.add(ch)
        return sorted(bad)

    # ---- output -----------------------------------------------------
    def save(self):
        self.svg.append("</svg>")
        sp = os.path.join(OUT_DIR, "roadmap.svg")
        with open(sp, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n' + "\n".join(self.svg))
        pp = os.path.join(OUT_DIR, "roadmap.png")
        self.img.save(pp, "PNG", optimize=True)
        self.img.resize((W, H), Image.LANCZOS).save(
            os.path.join(OUT_DIR, "preview.png"), "PNG", optimize=True)
        return sp, pp


# ---------------------------------------------------------------- helpers
def layer_label(c, x, y, w, h, idx, title, en, desc, pal):
    """左侧层级标签块（实色）"""
    c.rr(x, y, w, h, r=14, fill=pal["main"])
    cx, cy = x + w / 2, y + h / 2
    c.text(cx, cy - 58, idx, 30, pal["num"], anchor="middle", bold=True)
    c.text(cx, cy - 6, title, 27, K["white"], anchor="middle", bold=True, maxw=w - 18)
    c.text(cx, cy + 24, en, 10.5, pal["num"], anchor="middle", maxw=w - 12)
    c.text(cx, cy + 50, desc, 12.5, K["white"], anchor="middle", maxw=w - 18)


def card(c, x, y, w, h, pal, accent=None):
    """白底圆角卡 + 左侧色条"""
    c.rr(x, y, w, h, r=10, fill=K["white"], stroke=pal["border"], sw=1.2)
    c.rr(x + 8, y + 10, 4, h - 20, r=2, fill=accent or pal["main"])


def hw_chip(c, x, y, w, h, pal, title, tag, lines):
    """感知层硬件单元卡"""
    card(c, x, y, w, h, pal)
    c.text(x + 22, y + 27, title, 16, K["title"], bold=True, maxw=w - 44)
    tw = c.measure(title, 16)
    if tag:
        c.text(x + 22 + tw + 12, y + 26, tag, 12, pal["main"], bold=True,
               maxw=w - 34 - tw)
    yy = y + 52
    for ln in lines:
        c.text(x + 22, yy, ln, 12.3, K["body"], maxw=w - 40)
        yy += 19


def bus_chip(c, x, y, w, h, pal, title, l1, l2):
    """传输层总线卡（居中排版）"""
    card(c, x, y, w, h, pal)
    cx = x + w / 2 + 4
    c.text(cx, y + 30, title, 15, pal["main"], anchor="middle", bold=True, maxw=w - 26)
    c.text(cx, y + 52, l1, 11.3, K["body"], anchor="middle", maxw=w - 22)
    c.text(cx, y + 70, l2, 11.3, K["muted"], anchor="middle", maxw=w - 22)


def step_chips(c, x, y, w, labels, pal, h=32, gap=11):
    """序号步骤条（含左侧时间线），返回结束 y"""
    n = len(labels)
    c.polyline([(x + 18, y + h / 2), (x + 18, y + (n - 1) * (h + gap) + h / 2)],
               pal["border"], w=2)
    for i, lb in enumerate(labels):
        yy = y + i * (h + gap)
        c.rr(x, yy, w, h, r=8, fill=K["white"], stroke=pal["border"], sw=1.0)
        c.circle(x + 18, yy + h / 2, 9, pal["main"])
        c.text(x + 18, yy + h / 2 + 3.7, str(i + 1), 11, K["white"],
               anchor="middle", bold=True)
        c.text(x + 33, yy + h / 2 + 4.5, lb, 12.6, K["body"], maxw=w - 44)
    return y + (n - 1) * (h + gap) + h


def rcard(c, x, y, w, h, main, tint, border, badge, title, lines, lh=19, size=11.9):
    """右侧数据分级卡"""
    c.rr(x, y, w, h, r=12, fill=tint, stroke=border, sw=1.3)
    bw = 12.5 * len(badge) + 20
    c.rr(x + 16, y + 14, bw, 24, r=12, fill=main)
    c.text(x + 16 + bw / 2, y + 31, badge, 12.5, K["white"], anchor="middle", bold=True)
    c.text(x + 16 + bw + 10, y + 31.5, title, 14.5, K["title"], bold=True,
           maxw=w - 34 - bw - 10)
    yy = y + 58
    for ln in lines:
        c.text(x + 18, yy, ln, size, K["body"], maxw=w - 36)
        yy += lh


def flow_arrow(c, x, y0, y1, label, both=False):
    """层间数据流箭头"""
    col = K["flow"]
    c.polyline([(x, y0), (x, y1 - 9)], col, w=2.2)
    c.tri([(x - 6.5, y1 - 10), (x + 6.5, y1 - 10), (x, y1)], col)
    if both:
        c.tri([(x - 6.5, y0 + 10), (x + 6.5, y0 + 10), (x, y0)], col)
    c.text(x + 17, (y0 + y1) / 2 + 4.2, label, 12, K["body"])


# ---------------------------------------------------------------- 布局常量
LX, LW = 48, 252          # 左侧层级标签
CX, CW = 324, 872         # 中部内容
RX, RW = 1220, 412        # 右侧数据分级面板
B1, B2, B3, B4 = 140, 522, 826, 1320
H1, H2, H3, H4 = 330, 252, 442, 222


def draw_head(c):
    c.text(48, 66, "基于端侧多模态大模型的隐私保护型主动看护系统", 33, K["title"],
           bold=True, maxw=1180)
    c.text(48, 104, "技术路线图：感知采集 → 总线传输 → 边缘推理 → 交互应用 ｜ 四层全本地闭环",
           15.5, K["body"], maxw=1180)
    c.text(1632, 62, "树莓派 4B ｜ 100% 本地化部署 ｜ 断网仍可用", 14.5, PAL["L1"]["main"],
           anchor="end", bold=True, maxw=420)
    c.text(1632, 90, "边缘计算 · 多模态融合 · 端云数据分级", 12.5, K["muted"],
           anchor="end", maxw=420)
    c.polyline([(48, 124), (1632, 124)], K["line"], w=1.4)


def draw_l1(c):
    p = PAL["L1"]
    layer_label(c, LX, B1, LW, H1, "01", "感知层", "PERCEPTION LAYER",
                "硬件采集与数据整形", p)
    c.rr(CX, B1, CW, H1, r=14, fill=p["tint"], stroke=p["border"], sw=1.4)
    hw_chip(c, 340, 158, 414, 92, p, "视觉感知", "ESP32-CAM", [
        "USB 直连 · 内核识别为 V4L2 视频节点",
        "640×480 @15fps 原始帧 · 仅驻留内存",
    ])
    hw_chip(c, 766, 158, 414, 92, p, "音频交互", "USB 二合一", [
        "免驱麦克风 + 扬声器 · 零 GPIO 占用",
        "硬件级 NS 降噪 + AEC 回声消除",
    ])
    hw_chip(c, 340, 262, 414, 92, p, "睡眠雷达", "MR60BHA1", [
        "USB 转串口 · 正对胸廓安装",
        "心率 / 呼吸 / 在床 · 标称精度 ≥95%",
    ])
    hw_chip(c, 766, 262, 414, 92, p, "跌倒雷达", "DFRobot C1001", [
        "原生 UART 直连 · 顶装俯视",
        "姿态突变 / 跌倒判定 · 独立通道",
    ])
    hw_chip(c, 340, 366, 840, 92, p, "环境感知", "全数字接口", [
        "A02YYUW 防水超声波 · 水位（3cm 极小盲区 · 滑动滤波）　　SHT40 温湿度（I2C · ±0.2°C / ±1.8%RH）",
        "Gravity CO 一氧化碳（电化学 · 出厂校准 · I2C/ADC）　　→ 全面替代廉价模拟器件，杜绝漂移型误报",
    ])


def draw_l2(c):
    p = PAL["L2"]
    layer_label(c, LX, B2, LW, H2, "02", "传输层", "TRANSPORT LAYER",
                "总线规划与分级网关", p)
    c.rr(CX, B2, CW, H2, r=14, fill=p["tint"], stroke=p["border"], sw=1.4)
    bus_chip(c, 340, 540, 204, 86, p, "USB 2.0", "视觉 · 音频 · 双雷达转接",
             "带宽预留 ≥8MB/s")
    bus_chip(c, 552, 540, 204, 86, p, "原生 UART", "C1001 跌倒雷达独占",
             "独占 PL011 串口")
    bus_chip(c, 764, 540, 204, 86, p, "I2C-1", "SHT40 · Gravity CO",
             "100kHz · 地址不冲突")
    bus_chip(c, 976, 540, 204, 86, p, "DSI", "7 寸官方触控屏",
             "免驱 · 不占 USB 带宽")
    hw_chip(c, 340, 640, 410, 120, p, "udev 设备名固化", "", [
        "按厂商 / 产品 ID + 物理端口路径绑定软链接",
        "/dev/ttyRadarSleep、/dev/ttyWaterLevel",
        "杜绝重启后 ttyUSB0/1 互换导致的串口错配",
    ])
    c.rr(766, 640, 414, 120, r=10, fill=K["slate_t"], stroke=K["slate_b"], sw=1.2)
    c.rr(774, 650, 4, 100, r=2, fill=K["slate"])
    c.text(788, 667, "唯一出域网关", 16, K["title"], bold=True)
    c.text(912, 666, "字段级白名单", 12, K["slate"], bold=True)
    for i, ln in enumerate([
        "全部出域流量经同一收敛点转发，不存在旁路",
        "L0 类字段在序列化层即被拒绝 → 架构级不可外发",
        "审计友好：抓包即可证明“原始数据零外发”",
    ]):
        c.text(788, 692 + i * 19, ln, 12.3, K["body"], maxw=376)


def pipe_card(c, x, w, y, h, pal, title, sub):
    c.rr(x, y, w, h, r=12, fill=K["white"], stroke=pal["border"], sw=1.3)
    c.rr(x + 16, y + 15, 34, 3, r=1.5, fill=pal["main"])
    c.text(x + 16, y + 33, title, 15.5, pal["main"], bold=True, maxw=w - 32)
    c.text(x + 16, y + 51, sub, 11, K["muted"], maxw=w - 32)


def draw_l3(c):
    p = PAL["L3"]
    layer_label(c, LX, B3, LW, H3, "03", "边缘计算层", "EDGE COMPUTING",
                "流水线解耦与多模态融合", p)
    c.rr(CX, B3, CW, H3, r=14, fill=p["tint"], stroke=p["border"], sw=1.4)

    # 卡 1：隐私视觉
    x, w = 340, 269
    pipe_card(c, x, w, 838, 318, p, "隐私视觉流水线", "多进程解耦 · 原图阅后即焚")
    e = step_chips(c, x + 14, 900, w - 28,
                   ["V4L2 视频采集（15fps）", "共享内存环（丢旧保新）",
                    "YOLO 检测（仅出包围框）", "热力图渲染（不可逆）",
                    "硬件 H.264 编码（VideoCore）"], p)
    c.text(x + 14, e + 26, "原图仅在本地内存推理，引用计数归零即覆写", 11.2,
           K["muted"], maxw=w - 28)
    c.text(x + 14, e + 44, "外发仅脱敏热力图，不可逆还原为原图", 11.2, K["muted"],
           maxw=w - 28)

    # 卡 2：雷达防误报
    x, w = 625, 269
    pipe_card(c, x, w, 838, 318, p, "雷达防误报流水线", "四级串联 · 逐层否决")
    e = step_chips(c, x + 14, 900, w - 28,
                   ["1.5s 窗口去抖", "60s 冷却期", "距离门动态校准", "语音二次确认"], p)
    c.text(x + 14, e + 26, "睡眠支路并行输出心率 / 呼吸稳健估计", 11.2, K["muted"],
           maxw=w - 28)
    c.text(x + 14, e + 44, "雷达底层判定不作为告警直出条件", 11.2, K["muted"],
           maxw=w - 28)
    c.text(x + 14, e + 62, "真跌倒升级路径不被否决链路阻断", 11.2, K["muted"],
           maxw=w - 28)

    # 卡 3：语音交互
    x, w = 910, 270
    pipe_card(c, x, w, 838, 318, p, "语音交互流水线", "全本地闭环 · 可打断")
    e = step_chips(c, x + 14, 900, w - 28,
                   ["唤醒词「小康」", "Vosk 本地流式识别",
                    "Qwen 端侧推理 · 多轮记忆", "Piper TTS 本地合成"], p)
    c.text(x + 14, e + 26, "抢占打断：播报中持续拾音，随时可插话", 11.2, K["muted"],
           maxw=w - 28)
    c.text(x + 14, e + 44, "二次确认结果回写事件状态机", 11.2, K["muted"], maxw=w - 28)

    # 融合条
    c.rr(340, 1166, 840, 84, r=10, fill=K["white"], stroke=p["border"], sw=1.3)
    c.text(356, 1190, "多模态融合与事件分级状态机", 15, p["main"], bold=True)
    c.text(1164, 1189, "证据加权 · 时间对齐 · 空间语义约束", 11.5, K["muted"],
           anchor="end", maxw=380)
    states = [("正常", K["green"], K["green_t"]), ("关注", K["amber"], K["amber_t"]),
              ("疑似", K["rose"], K["rose_t"]), ("告警", "#B91C1C", "#FDE8ED"),
              ("已处置", K["slate"], K["slate_t"])]
    xs = 356
    for i, (nm, fg, bg) in enumerate(states):
        wd = c.measure(nm, 12.6) + 26
        c.rr(xs, 1206, wd, 28, r=14, fill=bg, stroke=fg, sw=1.0)
        c.text(xs + wd / 2, 1225, nm, 12.6, fg, anchor="middle", bold=True)
        if i < len(states) - 1:
            c.text(xs + wd + 13, 1225, "→", 13, K["muted"], anchor="middle")
        xs += wd + 26
    c.text(xs + 4, 1225, "每一跳均有进入条件、超时与回退路径", 11.5, K["muted"])


def draw_l4(c):
    p = PAL["L4"]
    layer_label(c, LX, B4, LW, H4, "04", "应用交互层", "APPLICATION LAYER",
                "看板交互与断网高可用", p)
    c.rr(CX, B4, CW, H4, r=14, fill=p["tint"], stroke=p["border"], sw=1.4)
    hw_chip(c, 340, 1338, 269, 86, p, "本地触控屏", "7 寸 DSI", [
        "免驱 · 供电稳定 · 常驻主界面", "断网时唯一可信界面"])
    hw_chip(c, 625, 1338, 269, 86, p, "Web 看板", "L1 数据", [
        "脱敏热力图 + 事件时间线 + 曲线", "加密鉴权 · 仅局域网可达"])
    hw_chip(c, 910, 1338, 270, 86, p, "自然语音对话", "「小康」", [
        "主动关怀播报 · 状态查询", "抢占打断 · 双向确认"])

    c.rr(340, 1440, 840, 84, r=10, fill=K["blue_t"], stroke=K["blue_b"], sw=1.3)
    c.text(356, 1462, "断网降级 ≠ 系统失效", 15, K["blue"], bold=True)
    c.text(356, 1486, "感知 → 推理 → 融合 → 告警 → 语音对话：全部链路不经过公网，断网时功能不降级",
           12, K["body"], maxw=806)
    c.text(356, 1506, "断网动作：关闭云端同步 · 推送失败写入本地队列 · 联网续传；云侧仅承载 L2 旁路",
           12, K["body"], maxw=806)


def draw_links(c):
    for y, pal in ((B1 + H1 / 2, PAL["L1"]), (B2 + H2 / 2, PAL["L2"]),
                   (B3 + H3 / 2, PAL["L3"]), (B4 + H4 / 2, PAL["L4"])):
        c.polyline([(CX + CW + 3, y), (RX - 9, y)], pal["main"], w=1.8, dash=(4, 3))
        c.tri([(RX - 9, y - 4.5), (RX - 1, y), (RX - 9, y + 4.5)], pal["main"])


def draw_right(c):
    c.rr(RX, B1, RW, 1402, r=14, fill="#FCFDFF", stroke=K["slate_b"], sw=1.4)
    c.text(RX + 20, 176, "端云数据分级", 21, K["title"], bold=True)
    c.text(RX + 20, 200, "贯穿全链路的隐私约束 · Privacy by Design", 11.5,
           K["muted"], maxw=RW - 40)
    c.polyline([(RX + 20, 216), (RX + RW - 20, 216)], K["line"], w=1.2)
    x, w = RX + 20, RW - 40

    rcard(c, x, 230, w, 152, K["rose"], K["rose_t"], K["rose_b"], "L0", "原始数据", [
        "原始图像帧 · 麦克风原始波形",
        "雷达原始波形 · 传感器原始读数",
        "驻留：仅进程内存，阅后即焚",
        "策略：架构级禁止外发 · 不落盘不缓存",
    ])
    rcard(c, x, 394, w, 128, K["amber"], K["amber_t"], K["amber_b"], "L1", "脱敏特征", [
        "人体热力图 · 包围框 · 姿态骨架",
        "心率 / 呼吸率数值 · 环境读数",
        "策略：仅局域网内加密传输",
    ])
    rcard(c, x, 534, w, 112, K["green"], K["green_t"], K["green_b"], "L2", "事件摘要", [
        "告警类型 · 时间戳 · 置信度与处置状态",
        "策略：最小必要 · 可推送云端（可选）",
    ])
    rcard(c, x, 658, w, 104, K["slate"], K["slate_t"], K["slate_b"], "网关", "唯一出域网关", [
        "字段级白名单 · L0 于序列化层即被拒绝",
        "可审计：抓包即可证“原始数据零外发”",
    ])
    rcard(c, x, 774, w, 120, K["blue"], K["blue_t"], K["blue_b"], "断网", "高可用降级", [
        "L2 旁路故障不回溯影响实时链路",
        "本地队列缓存 → 联网后按序续传",
        "实时功能可用性目标 100%（待实测）",
    ])

    # 图例
    c.rr(x, 906, w, 250, r=12, fill=K["white"], stroke=K["line"], sw=1.3)
    c.text(x + 18, 934, "图例", 14.5, K["title"], bold=True)
    c.text(x + 58, 934, "Legend", 11, K["muted"])
    yy = 962
    for nm, pal in (("感知层", PAL["L1"]), ("传输层", PAL["L2"]),
                    ("边缘计算层", PAL["L3"]), ("应用交互层", PAL["L4"])):
        c.rr(x + 18, yy - 10, 26, 14, r=4, fill=pal["main"])
        c.text(x + 54, yy + 1, nm, 12, K["body"])
        yy += 28
    yy += 4
    c.polyline([(x + 18, yy - 4), (x + 58, yy - 4)], K["flow"], w=2.2)
    c.tri([(x + 48, yy - 9), (x + 60, yy - 4), (x + 48, yy + 1)], K["flow"])
    c.text(x + 70, yy + 1, "数据流（自上而下单向贯通）", 11.5, K["body"])
    yy += 28
    c.polyline([(x + 18, yy - 4), (x + 58, yy - 4)], K["flow"], w=2.2, dash=(4, 3))
    c.tri([(x - 2 + 18, yy + 1), (x - 2 + 18, yy - 9), (x + 20, yy - 4)], K["flow"])
    c.tri([(x + 58, yy - 9), (x + 60, yy - 4), (x + 58, yy + 1)], K["flow"])
    c.text(x + 70, yy + 1, "反馈（语音抢占 / 二次确认）", 11.5, K["body"])
    yy += 26
    c.text(x + 18, yy + 1, "虚线同时表示：各层数据汇入分级网关校验", 11, K["muted"], maxw=w - 36)

    # 指标锚点
    c.rr(x, 1168, w, 354, r=12, fill="#F8FAFC", stroke=K["line"], sw=1.3)
    c.text(x + 18, 1196, "关键指标锚点", 14.5, K["title"], bold=True)
    c.text(x + 18, 1216, "用于验收与评审对照，仅列已确定项", 11, K["muted"])
    yy = 1246
    for ln in ("· 原始帧外发数量：0（架构级约束）",
               "· 跌倒判定去抖 1.5s / 冷却 60s",
               "· 睡眠雷达标称生命体征精度 ≥95%",
               "· 水位检测盲区 3cm",
               "· 推流 ≥15fps 与推理帧率解耦",
               "· 唤醒率 / 误报率 / 时延：待补充",
               "· 断网功能可用性：待实测核查"):
        c.text(x + 18, yy, ln, 11.8, K["body"], maxw=w - 36)
        yy += 26
    c.polyline([(x + 18, yy + 6), (x + w - 18, yy + 6)], K["line"], w=1.2)
    c.text(x + 18, yy + 30, "注：标“待补充 / 待实测”者为样机阶段", 11, K["muted"])
    c.text(x + 18, yy + 48, "取证项，申报书中不作预设结论。", 11, K["muted"])


def draw_foot(c):
    c.rr(48, 1564, 1584, 126, r=12, fill="#F8FAFC", stroke=K["line"], sw=1.2)
    c.text(68, 1590, "图注与阅读说明", 13.5, K["title"], bold=True)
    for i, ln in enumerate([
        "① 数据流自上而下单向贯通：感知层输出标准化数据块（source_id / ts / seq / payload / quality_flag），传输层保证通道互不抢占，边缘层完成推理与融合，应用层负责交互与告警送达。",
        "② 虚线为反馈通道：语音二次确认与抢占的结果回写事件状态机，可将“疑似”撤销为“正常”，或升级为“告警”。",
        "③ 实时链路零公网依赖；网络仅作为 L2 事件摘要的可选旁路，断网属功能降级而非系统失效。",
    ]):
        c.text(68, 1616 + i * 26, ln, 11, K["body"], maxw=1544)
    c.text(840, 1712, "图 1　系统技术路线图：四层全本地闭环（感知采集 → 总线传输 → 边缘推理 → 交互应用）",
           13, K["muted"], anchor="middle")


def main():
    c = Canvas()
    draw_head(c)
    draw_l1(c)
    draw_l2(c)
    draw_l3(c)
    draw_l4(c)
    flow_arrow(c, 762, B1 + H1 + 2, B2 - 2,
               "标准化数据块：id · ts · seq · payload · quality")
    flow_arrow(c, 762, B2 + H2 + 2, B3 - 2,
               "共享内存零拷贝 · 串口 / 总线句柄直读")
    flow_arrow(c, 762, B3 + H3 + 2, B4 - 2,
               "L1 热力图 + L2 事件摘要 ｜ 语音抢占 / 二次确认回写", both=True)
    draw_links(c)
    draw_right(c)
    draw_foot(c)
    sp, pp = c.save()
    print("SVG ->", sp)
    print("PNG ->", pp)
    bad = c.check_glyphs()
    print("字形检查：", "全部可渲染" if not bad else ("缺字形 → " + " ".join(bad)))
    if c.warnings:
        print("!! 文本溢出告警：")
        for w_ in c.warnings:
            print("   ", w_)
    else:
        print("排版检查：无文本溢出")


if __name__ == "__main__":
    main()
