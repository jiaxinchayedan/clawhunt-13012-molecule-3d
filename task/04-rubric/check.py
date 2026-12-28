#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""乙醇球棍模型 · 判定脚本。

用法（在 `task/` 目录下）：
    python 04-rubric/check.py                 # 全量判定
    python 04-rubric/check.py --shots DIR     # 同时把两个视口的四个状态截图存到 DIR
    python 04-rubric/check.py --only V1,F2    # 只跑指定判据（开发用）

在仓库根目录下执行时，路径前面加 `task/`：
    python task/04-rubric/check.py

脚本用 `Path(__file__).resolve()` 定位 `task/`，不依赖当前目录。

退出码：
    0  全部达标
    1  有条目未达标
    2  缺依赖或 WebGL 不可用（打印 SKIP，不算通过）

只依赖 Python 3 标准库与 Playwright。像素统计用标准库解码 PNG（zlib + struct），
不引入 numpy / Pillow。判据读真实对象：相机读 matrixWorld，网格读几何体与材质，
拾取在原子的屏幕投影位置真实点击。
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import http.server
import json
import math
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

TASK = Path(__file__).resolve().parents[1]
REPO = TASK.parent
REF = TASK / "03-reference"

# 合同文件清单（相对仓库根目录）
MANIFEST = [
    ".gitattributes",
    "task/01-brief/需求原文.md",
    "task/02-inputs/atoms.csv",
    "task/02-inputs/bonds.csv",
    "task/02-inputs/参考图-布局.svg",
    "task/03-reference/README.md",
    "task/03-reference/index.html",
    "task/03-reference/src/scene-data.js",
    "task/03-reference/src/scene.js",
    "task/03-reference/vendor/THREE-LICENSE.txt",
    "task/03-reference/vendor/three.min.js",
    "task/04-rubric/check.py",
    "task/04-rubric/rubric.md",
    "task/05-licenses/来源与授权.md",
    "task/tools/gen_data.py",
]
SKIP_DIRS = {".git", "__pycache__", ".vscode", ".idea", ".vs", ".history"}
VIEWPORTS = [(1280, 720), (1440, 900)]
DRAG_PX = 180
WHEEL_DELTA = 240
EDGE_PAD = 14.0
OVERLAP_MAX = 0.32
PIXEL_DIFF_THRESHOLD = 12
STD_MIN = 4.5
CHANGE_MIN = 0.05
BLUE_PURPLE_MAX = 0.12
NEUTRAL_SAT_MAX = 0.12
NEUTRAL_ALPHA_MIN = 0.02
TEXT_BOX_MIN = 20
CONTRAST_MIN = 4.5
# 原子球渲染主色相对 CPK 取值的线（需求原文「配色」一节）
TONE_LINES = {
    "H": {"v_min": 0.75, "s_max": 0.20},
    "C": {"v_min": 0.15, "v_max": 0.65, "s_max": 0.25},
    "O": {"hue_tol": 30.0, "s_min": 0.45, "v_min": 0.60},
}
# README 里要写的命令（两种写法）
README_COMMANDS = [
    "python -m http.server 4173 --directory 03-reference",
    "python -m http.server 4173 --directory task/03-reference",
    "python tools/gen_data.py",
    "python task/tools/gen_data.py",
    "python 04-rubric/check.py",
    "python task/04-rubric/check.py",
]

ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|(?<![A-Za-z0-9_.])/(?:Users|home|root|tmp|var|mnt)/")
SECRET_RES = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password)\b\s*[:=]\s*['\"][^'\"]{8,}['\"]"),
]


# ==========================================================================
# 小工具
# ==========================================================================
def wrap180(deg):
    return (deg + 180.0) % 360.0 - 180.0


def v_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def v_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def v_cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def v_norm(a):
    return math.sqrt(v_dot(a, a))


def v_unit(a):
    n = v_norm(a)
    return (a[0] / n, a[1] / n, a[2] / n)


def srgb_to_linear(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def linear_to_srgb(c):
    c = max(0.0, min(1.0, c))
    return 255.0 * (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055)


def parse_hex(text):
    t = text.strip().lstrip("#")
    if len(t) == 3:
        t = "".join(ch * 2 for ch in t)
    return (int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16), 1.0)


def parse_color(text):
    """'#RRGGBB' / 'rgb(r, g, b)' / 'rgba(r, g, b, a)' → (r, g, b, a)；不是颜色则返回 None。"""
    if text is None:
        return None
    t = text.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{3}|#[0-9a-f]{6}", t):
        return parse_hex(t)
    m = re.fullmatch(r"rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)", t)
    if m:
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        return (float(m.group(1)), float(m.group(2)), float(m.group(3)), a)
    return None


def same_color(a, b, tol=0.5):
    return a is not None and b is not None and all(abs(a[i] - b[i]) <= tol for i in range(3)) and abs(a[3] - b[3]) <= 0.006


def saturation(c):
    mx, mn = max(c[0], c[1], c[2]), min(c[0], c[1], c[2])
    return 0.0 if mx <= 0 else (mx - mn) / mx


def rects_overlap(a, b):
    ix = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    iy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return ix > 0.01 and iy > 0.01


def rect_inside(r, vw, vh, tol=0.5):
    return r[0] >= -tol and r[1] >= -tol and r[0] + r[2] <= vw + tol and r[1] + r[3] <= vh + tol


# ==========================================================================
# PNG 解码与像素统计（标准库）
# ==========================================================================
def decode_png(blob):
    """解码 8 位、非隔行的 PNG，返回 (宽, 高, 通道数, bytearray)。"""
    if blob[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG")
    pos = 8
    idat = bytearray()
    w = h = depth = ctype = None
    while pos < len(blob):
        ln, typ = struct.unpack(">I4s", blob[pos:pos + 8])
        body = blob[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype, _comp, _filt, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or interlace != 0 or ctype not in (0, 2, 4, 6):
                raise ValueError(f"不支持的 PNG 格式 depth={depth} ctype={ctype} interlace={interlace}")
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
    ch = {0: 1, 2: 3, 4: 2, 6: 4}[ctype]
    stride = w * ch
    raw = zlib.decompress(bytes(idat))
    out = bytearray(h * stride)
    prev = bytes(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        line = raw[p + 1:p + 1 + stride]
        p += 1 + stride
        if ft == 0:
            cur = line
        elif ft == 1:
            cur = bytearray(line)
            for i in range(ch, stride):
                cur[i] = (cur[i] + cur[i - ch]) & 255
        elif ft == 2:
            cur = bytes((a + b) & 255 for a, b in zip(line, prev))
        elif ft == 3:
            cur = bytearray(line)
            for i in range(stride):
                a = cur[i - ch] if i >= ch else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            cur = bytearray(line)
            for i in range(ch):
                cur[i] = (cur[i] + prev[i]) & 255
            for i in range(ch, stride):
                a = cur[i - ch]
                b = prev[i]
                c = prev[i - ch]
                pa = b - c if b > c else c - b
                pb = a - c if a > c else c - a
                pc = a + b - 2 * c
                if pc < 0:
                    pc = -pc
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                cur[i] = (cur[i] + pr) & 255
        else:
            raise ValueError(f"未知的 PNG 过滤器 {ft}")
        out[y * stride:(y + 1) * stride] = cur
        prev = cur
    return w, h, ch, out


def crop_image(img, box):
    w, h, ch, buf = img
    x, y, cw, chh = box
    if x < 0 or y < 0 or x + cw > w or y + chh > h:
        raise ValueError("裁切框超出图像")
    out = bytearray()
    for yy in range(y, y + chh):
        start = (yy * w + x) * ch
        out += buf[start:start + cw * ch]
    return cw, chh, ch, out


def luma_std(img):
    """整幅图的亮度标准差（ITU-R 601 亮度，0–255）。"""
    w, h, ch, buf = img
    total = 0
    total2 = 0
    for y in range(h):
        row = buf[y * w * ch:(y + 1) * w * ch]
        ys = [299 * r + 587 * g + 114 * b for r, g, b in zip(row[0::ch], row[1::ch], row[2::ch])]
        total += sum(ys)
        total2 += sum(v * v for v in ys)
    n = w * h
    mean = total / n / 1000.0
    var = total2 / n / 1e6 - mean * mean
    return math.sqrt(var if var > 0 else 0.0)


def blue_purple_share(img, target_w=320):
    """缩到约 320 宽后，色相 225°–300°、饱和度 ≥ 0.30、亮度 0.06–0.90 的像素占比。"""
    w, h, ch, buf = img
    fx = w / target_w
    fy = fx
    ow = int(round(w / fx))
    oh = int(round(h / fy))
    xs0 = [int(i * fx) for i in range(ow)]
    xs1 = [max(xs0[i] + 1, min(w, int((i + 1) * fx))) for i in range(ow)]
    hits = 0
    for j in range(oh):
        y0 = int(j * fy)
        y1 = max(y0 + 1, min(h, int((j + 1) * fy)))
        for i in range(ow):
            x0, x1 = xs0[i], xs1[i]
            sr = sg = sb = 0
            n = 0
            for yy in range(y0, y1):
                k = yy * w * ch
                seg = buf[k + x0 * ch:k + x1 * ch]
                sr += sum(seg[0::ch])
                sg += sum(seg[1::ch])
                sb += sum(seg[2::ch])
                n += x1 - x0
            r, g, b = sr / n, sg / n, sb / n
            mx, mn = max(r, g, b), min(r, g, b)
            if mx <= 0:
                continue
            sat = (mx - mn) / mx
            val = mx / 255.0
            if sat < 0.30 or val < 0.06 or val > 0.90:
                continue
            d = mx - mn
            if d == 0:
                continue
            if mx == r:
                hue = (60.0 * ((g - b) / d)) % 360.0
            elif mx == g:
                hue = 60.0 * ((b - r) / d) + 120.0
            else:
                hue = 60.0 * ((r - g) / d) + 240.0
            if 225.0 <= hue <= 300.0:
                hits += 1
    return hits / (ow * oh)


def diff_share(a, b, threshold=PIXEL_DIFF_THRESHOLD):
    """两幅同尺寸图里，任一通道差 > threshold 的像素占比。"""
    w, h, ch, ba = a
    _w, _h, _ch, bb = b
    if (w, h, ch) != (_w, _h, _ch):
        raise ValueError("两张图尺寸不同")
    changed = 0
    for y in range(h):
        ra = ba[y * w * ch:(y + 1) * w * ch]
        rb = bb[y * w * ch:(y + 1) * w * ch]
        changed += sum(
            1
            for i in range(0, w * ch, ch)
            if abs(ra[i] - rb[i]) > threshold or abs(ra[i + 1] - rb[i + 1]) > threshold or abs(ra[i + 2] - rb[i + 2]) > threshold
        )
    return changed / (w * h)


def exact_diff_pixels(a, b):
    w, h, ch, ba = a
    _w, _h, _ch, bb = b
    if (w, h, ch) != (_w, _h, _ch):
        raise ValueError("两张图尺寸不同")
    changed = 0
    for y in range(h):
        ra = ba[y * w * ch:(y + 1) * w * ch]
        rb = bb[y * w * ch:(y + 1) * w * ch]
        if ra == rb:
            continue
        changed += sum(1 for i in range(0, w * ch, ch) if ra[i:i + ch] != rb[i:i + ch])
    return changed


def ink_height(img, box):
    """文字框内墨迹的像素高度：与框内出现最多的颜色相差 > 40 的像素所占的行数。"""
    w, h, ch, buf = img
    x0 = max(0, int(math.floor(box[0])))
    x1 = min(w, int(math.ceil(box[2])))
    y0 = max(0, int(math.floor(box[1])))
    y1 = min(h, int(math.ceil(box[3])))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return 0
    counts = {}
    for y in range(y0, y1):
        row = buf[(y * w + x0) * ch:(y * w + x1) * ch]
        for i in range(0, len(row), ch):
            key = bytes(row[i:i + 3])
            counts[key] = counts.get(key, 0) + 1
    bg = max(counts, key=counts.get)
    rows = []
    for y in range(y0, y1):
        row = buf[(y * w + x0) * ch:(y * w + x1) * ch]
        for i in range(0, len(row), ch):
            if abs(row[i] - bg[0]) > 40 or abs(row[i + 1] - bg[1]) > 40 or abs(row[i + 2] - bg[2]) > 40:
                rows.append(y)
                break
    return (rows[-1] - rows[0] + 1) if rows else 0


def block_median(img, cx, cy, half=3):
    """以 (cx, cy) 为中心的 7×7 像素块，各通道取中位数。"""
    w, h, ch, buf = img
    rs, gs, bs = [], [], []
    for y in range(max(0, cy - half), min(h, cy + half + 1)):
        for x in range(max(0, cx - half), min(w, cx + half + 1)):
            k = (y * w + x) * ch
            rs.append(buf[k])
            gs.append(buf[k + 1])
            bs.append(buf[k + 2])
    mid = lambda v: sorted(v)[len(v) // 2]
    return (mid(rs), mid(gs), mid(bs))


def rgb_to_hsv(c):
    r, g, b = c[0] / 255.0, c[1] / 255.0, c[2] / 255.0
    mx, mn = max(r, g, b), min(r, g, b)
    d = mx - mn
    if d == 0:
        hue = 0.0
    elif mx == r:
        hue = (60.0 * ((g - b) / d)) % 360.0
    elif mx == g:
        hue = 60.0 * ((b - r) / d) + 120.0
    else:
        hue = 60.0 * ((r - g) / d) + 240.0
    return hue, (0.0 if mx == 0 else d / mx), mx


def relative_luminance(c):
    def ch(v):
        v = v / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(c[0]) + 0.7152 * ch(c[1]) + 0.0722 * ch(c[2])


def contrast_ratio(a, b):
    la, lb = relative_luminance(a), relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


# ==========================================================================
# 静态数据
# ==========================================================================
def read_text(path):
    """读 UTF-8 文本；文件不在或读不了时返回 None。"""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def load_inputs():
    """读判定要用的静态文件。任何一份读不了都记进 missing，由各条判据自己报 FAIL，不在这里抛异常。"""
    d = {"missing": []}

    def take(name, path, loader):
        try:
            d[name] = loader(path)
        except Exception as exc:
            d[name] = None
            d["missing"].append(f"{path.relative_to(TASK).as_posix()}（{exc.__class__.__name__}）")

    def atoms(path):
        with open(path, encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return [
            {"id": r["atom_id"], "element": r["element"], "x": float(r["x_nm"]), "y": float(r["y_nm"]), "z": float(r["z_nm"]), "text": (r["x_nm"], r["y_nm"], r["z_nm"])}
            for r in rows
        ]

    def bonds(path):
        with open(path, encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return [{"a": r["atom_a"], "b": r["atom_b"], "length": float(r["length_nm"]), "text": r["length_nm"]} for r in rows]

    def scene_data(path):
        js = path.read_text(encoding="utf-8")
        head = "window.SCENE_DATA = "
        return json.loads(js[js.index(head) + len(head):js.rindex(";")])

    take("atoms", TASK / "02-inputs" / "atoms.csv", atoms)
    take("bonds", TASK / "02-inputs" / "bonds.csv", bonds)
    take("scene_data", REF / "src" / "scene-data.js", scene_data)
    take("brief", TASK / "01-brief" / "需求原文.md", lambda p: p.read_text(encoding="utf-8"))
    take("rubric", TASK / "04-rubric" / "rubric.md", lambda p: p.read_text(encoding="utf-8"))
    take("licenses", TASK / "05-licenses" / "来源与授权.md", lambda p: p.read_text(encoding="utf-8"))
    take("readme", REF / "README.md", lambda p: p.read_text(encoding="utf-8"))
    take("svg_text", TASK / "02-inputs" / "参考图-布局.svg", lambda p: p.read_text(encoding="utf-8"))
    return d


def parse_spec(brief):
    """需求原文里两张规范表：| `键` | `取值` | → {键: 取值}。"""
    spec = {}
    for line in brief.splitlines():
        m = re.match(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*$", line.strip())
        if m:
            spec[m.group(1)] = m.group(2)
    return spec


def parse_u(value):
    """'56u' → 56.0（按 u 换算）；'3px' → 3.0（绝对像素）；'1.2' → 1.2。"""
    if value.endswith("u"):
        return float(value[:-1])
    if value.endswith("px"):
        return float(value[:-2])
    return float(value)


def hex_close(a, b, tol=1):
    """两个十六进制颜色是否一致（允许每通道 1 的取整误差）。"""
    if not a or not b:
        return False
    ca, cb = parse_hex(a), parse_hex(b)
    return all(abs(ca[i] - cb[i]) <= tol for i in range(3))


def parse_element_table(brief):
    table = {}
    for line in brief.splitlines():
        m = re.match(r"^\|\s*([A-Z])\s*\|\s*(\S+)\s*\|\s*`(#[0-9A-Fa-f]{6})`[^|]*\|\s*([\d.]+)\s*\|$", line.strip())
        if m:
            table[m.group(1)] = {"name": m.group(2), "color": m.group(3).upper(), "radius_nm": float(m.group(4))}
    return table


def parse_svg(text):
    root = ET.fromstring(text)
    ns_strip = lambda t: t.split("}")[-1]
    info = {"viewBox": root.get("viewBox"), "rects": {}, "atoms": [], "bonds": [], "labels": []}
    for el in root.iter():
        tag = ns_strip(el.tag)
        if tag == "rect" and el.get("id") in ("card", "stage", "legend"):
            info["rects"][el.get("id")] = tuple(float(el.get(k)) for k in ("x", "y", "width", "height"))
        elif tag == "g" and el.get("id") == "molecule":
            info["molecule"] = {k: el.get(k) for k in ("data-az", "data-el", "data-fov", "data-dist", "data-scale", "data-target", "data-bond-radius", "data-cx", "data-cy")}
        elif tag == "circle" and el.get("class") == "atom":
            info["atoms"].append({k: el.get(k) for k in ("data-atom", "data-element", "cx", "cy", "r", "fill")})
        elif tag == "g" and el.get("class") == "bond":
            halves = []
            for child in el:
                if ns_strip(child.tag) == "line":
                    halves.append({k: child.get(k) for k in ("data-half", "x1", "y1", "x2", "y2", "stroke")})
            info["bonds"].append({"bond": el.get("data-bond"), "halves": halves})
        elif tag == "text" and el.get("class") == "atom-label":
            info["labels"].append((el.get("data-atom"), (el.text or "").strip()))
    return info


def expected_rects(svg_rects, vw, vh):
    """由参考图（1280×720 基准）按版式规范换算出某个视口下三个矩形的期望值。"""
    vbw, vbh = 1280, 720
    u_ref = min(vbw, vbh) / 1080.0
    card, stage, legend = svg_rects["card"], svg_rects["stage"], svg_rects["legend"]
    pad_u = card[0] / u_ref
    gap_u = (stage[0] - card[0] - card[2]) / u_ref
    card_w_u = card[2] / u_ref
    legend_h_u = legend[3] / u_ref
    u = max(0.5, min(vw, vh) / 1080.0)
    pad, gap, card_w, legend_h = pad_u * u, gap_u * u, card_w_u * u, legend_h_u * u
    return {
        "card": (pad, pad, card_w, vh - 2 * pad),
        "stage": (pad + card_w + gap, pad, vw - 2 * pad - card_w - gap, vh - 2 * pad - gap - legend_h),
        "legend": (pad + card_w + gap, vh - pad - legend_h, vw - 2 * pad - card_w - gap, legend_h),
    }


def composition_target(atoms, radii, clearance, ratio):
    n = len(atoms)
    cx = sum(a["x"] for a in atoms) / n
    cy = sum(a["y"] for a in atoms) / n
    cz = sum(a["z"] for a in atoms) / n
    ground = min(a["y"] - radii[a["element"]] for a in atoms) - clearance
    return (cx, cy - (cy - ground) * ratio[0] / ratio[1], cz), ground


# ==========================================================================
# 页面里的读取脚本
# ==========================================================================
SNAPSHOT_JS = r"""() => {
  const M = window.__MOLECULE__;
  if (!M) return null;
  const T = M.THREE;
  const r = M.renderer, gl = r.getContext();
  const dbg = gl.getExtension('WEBGL_debug_renderer_info');
  const hex = (c) => (c ? '#' + c.getHexString() : null);
  const v3 = (v) => [v.x, v.y, v.z];
  const lights = [], meshes = [];
  M.scene.traverse((o) => {
    if (o.isLight) {
      const L = { type: o.type, color: hex(o.color), intensity: o.intensity, position: v3(o.position), castShadow: !!o.castShadow };
      if (o.isHemisphereLight) L.groundColor = hex(o.groundColor);
      if (o.isDirectionalLight) {
        L.target = v3(o.target.position);
        L.shadowMapSize = [o.shadow.mapSize.x, o.shadow.mapSize.y];
        L.shadowCamera = { left: o.shadow.camera.left, right: o.shadow.camera.right, top: o.shadow.camera.top, bottom: o.shadow.camera.bottom, near: o.shadow.camera.near, far: o.shadow.camera.far };
      }
      lights.push(L);
    }
    if (o.isMesh) {
      o.updateWorldMatrix(true, false);
      const g = o.geometry, m = o.material;
      const item = {
        name: o.name, geometry: g.type, params: g.parameters ? Object.assign({}, g.parameters) : null,
        position: v3(o.getWorldPosition(new T.Vector3())), scale: v3(o.scale),
        castShadow: !!o.castShadow, receiveShadow: !!o.receiveShadow, userData: Object.assign({}, o.userData),
        material: { type: m.type, color: hex(m.color), emissive: hex(m.emissive), emissiveIntensity: m.emissiveIntensity,
          roughness: m.roughness === undefined ? null : m.roughness, metalness: m.metalness === undefined ? null : m.metalness,
          clearcoat: m.clearcoat === undefined ? null : m.clearcoat, clearcoatRoughness: m.clearcoatRoughness === undefined ? null : m.clearcoatRoughness,
          envMapIntensity: m.envMapIntensity === undefined ? null : m.envMapIntensity, vertexColors: !!m.vertexColors, opacity: m.opacity }
      };
      if (g.type === 'CylinderGeometry') {
        const h = g.parameters.height;
        item.height = h;
        item.top = v3(o.localToWorld(new T.Vector3(0, h / 2, 0)));
        item.bottom = v3(o.localToWorld(new T.Vector3(0, -h / 2, 0)));
        const pos = g.attributes.position, col = g.attributes.color;
        item.hasColorAttribute = !!col;
        if (col) {
          const acc = { top: [0, 0, 0, 0], mid: [0, 0, 0, 0], bottom: [0, 0, 0, 0] };
          for (let i = 0; i < pos.count; i++) {
            const y = pos.getY(i);
            const k = y > h / 4 ? 'top' : (y < -h / 4 ? 'bottom' : 'mid');
            acc[k][0] += col.getX(i); acc[k][1] += col.getY(i); acc[k][2] += col.getZ(i); acc[k][3] += 1;
          }
          for (const k in acc) {
            const n = acc[k][3] || 1;
            item['ring_' + k] = [acc[k][0] / n, acc[k][1] / n, acc[k][2] / n, acc[k][3]];
          }
        }
      }
      meshes.push(item);
    }
  });
  const env = M.scene.environment;
  return {
    three: T.REVISION,
    camera: { matrixWorld: Array.from(M.camera.matrixWorld.elements), fov: M.camera.fov, aspect: M.camera.aspect, near: M.camera.near, far: M.camera.far },
    renderer: {
      toneMapping: r.toneMapping, exposure: r.toneMappingExposure, outputEncoding: r.outputEncoding,
      shadowMapEnabled: r.shadowMap.enabled, shadowMapType: r.shadowMap.type,
      pixelRatio: r.getPixelRatio(), canvasWidth: r.domElement.width, canvasHeight: r.domElement.height,
      physicallyCorrectLights: r.physicallyCorrectLights, legacyMode: T.ColorManagement.legacyMode,
      contextLost: gl.isContextLost(), glVersion: gl.getParameter(gl.VERSION),
      glRenderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : '',
      ACES: T.ACESFilmicToneMapping, SRGB: T.sRGBEncoding, PCFSoft: T.PCFSoftShadowMap, CubeUV: T.CubeUVReflectionMapping
    },
    environment: env ? { mapping: env.mapping, width: env.image ? env.image.width : null, height: env.image ? env.image.height : null } : null,
    lights, meshes, motion: M.motion
  };
}"""

TEXT_BOXES_JS = r"""() => {
  const ids = new Map(); let next = 1;
  const idOf = (el) => { if (!ids.has(el)) ids.set(el, next++); return ids.get(el); };
  const boxes = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const text = node.nodeValue.replace(/\s+/g, ' ').trim();
    if (!text) continue;
    const el = node.parentElement;
    if (!el) continue;
    let alpha = 1, ok = true, chain = [];
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.display === 'none' || cs.visibility !== 'visible') ok = false;
      alpha *= parseFloat(cs.opacity);
      if (e.getAttribute('aria-hidden') === 'true' || e.hasAttribute('data-bleed')) ok = false;
      chain.push(idOf(e));
    }
    if (!ok || alpha < 0.55) continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    for (const r of range.getClientRects()) {
      if (r.width <= 0 || r.height <= 0) continue;
      boxes.push({ x0: r.left, y0: r.top, x1: r.right, y1: r.bottom, text: text.slice(0, 32), alpha: alpha, el: chain[0], chain: chain });
    }
  }
  return boxes;
}"""

RECTS_JS = r"""() => {
  const q = (s) => { const el = document.querySelector(s); if (!el) return null; const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; };
  const de = document.documentElement;
  return { card: q('#card'), stage: q('#stage'), legend: q('#legend'), canvas: q('#scene'), button: q('#reset'), reticle: q('#reticle'),
    vw: window.innerWidth, vh: window.innerHeight, scrollWidth: de.scrollWidth, scrollHeight: de.scrollHeight, clientWidth: de.clientWidth, clientHeight: de.clientHeight, dpr: window.devicePixelRatio };
}"""

COLORS_JS = r"""() => {
  const root = document.documentElement;
  const declared = {};
  const collect = (style) => { for (let i = 0; i < style.length; i++) { const name = style[i]; if (name.startsWith('--')) { const v = style.getPropertyValue(name).trim(); if (/^(#|rgb|hsl)/i.test(v)) declared[name] = v; } } };
  for (const sheet of document.styleSheets) { for (const rule of sheet.cssRules) { if (rule.selectorText === ':root') collect(rule.style); } }
  collect(root.style);
  const elements = [];
  for (const el of document.body.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    let alpha = 1, shown = true;
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) { const s = getComputedStyle(e); if (s.display === 'none' || s.visibility !== 'visible') shown = false; alpha *= parseFloat(s.opacity); }
    const rect = el.getBoundingClientRect();
    elements.push({ tag: el.tagName.toLowerCase(), id: el.id, cls: typeof el.className === 'string' ? el.className : '', accent: el.hasAttribute('data-accent'),
      visible: shown && alpha > 0 && rect.width > 0 && rect.height > 0,
      color: cs.color, backgroundColor: cs.backgroundColor, backgroundImage: cs.backgroundImage,
      borderTopColor: cs.borderTopColor, borderRightColor: cs.borderRightColor, borderBottomColor: cs.borderBottomColor, borderLeftColor: cs.borderLeftColor,
      outlineColor: cs.outlineColor, boxShadow: cs.boxShadow });
  }
  const legend = [];
  for (const item of document.querySelectorAll('#legend-list .legend-item')) {
    const sw = item.querySelector('.swatch');
    legend.push({ element: item.getAttribute('data-element'), symbol: item.querySelector('.legend-symbol').textContent, name: item.querySelector('.legend-name').textContent,
      count: item.querySelector('.legend-count').textContent, swatch: getComputedStyle(sw).backgroundColor });
  }
  const reticle = document.getElementById('reticle');
  return { declared, elements, legend, styleText: document.querySelector('style').textContent,
    reticle: { opacity: reticle.style.opacity, width: reticle.style.width, transform: reticle.style.transform } };
}"""

TYPO_JS = r"""() => {
  const pick = (sel) => {
    const el = document.querySelector(sel); if (!el) return null;
    const cs = getComputedStyle(el);
    const range = document.createRange(); range.selectNodeContents(el);
    const rects = Array.from(range.getClientRects()).map((r) => [r.left, r.top, r.right, r.bottom]);
    let scaled = false;
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) {
      const s = getComputedStyle(e);
      const t = s.transform;
      if (t && t !== 'none') { const m = t.match(/matrix\(([^)]+)\)/); if (m) { const p = m[1].split(',').map(Number); if (Math.abs(p[0] - 1) > 1e-6 || Math.abs(p[3] - 1) > 1e-6 || Math.abs(p[1]) > 1e-6 || Math.abs(p[2]) > 1e-6) scaled = true; } else scaled = true; }
      if (s.zoom && Math.abs(parseFloat(s.zoom) - 1) > 1e-6) scaled = true;
    }
    const fs = parseFloat(cs.fontSize);
    const union = rects.length ? [Math.min.apply(null, rects.map((r) => r[0])), Math.min.apply(null, rects.map((r) => r[1])), Math.max.apply(null, rects.map((r) => r[2])), Math.max.apply(null, rects.map((r) => r[3]))] : null;
    return { fontSize: fs, lineHeight: parseFloat(cs.lineHeight) / fs, rects: rects, union: union, scaled: scaled };
  };
  const px = (sel, prop) => { const el = document.querySelector(sel); return el ? parseFloat(getComputedStyle(el)[prop]) : null; };
  const body = getComputedStyle(document.body);
  return {
    title: pick('.page-title'), panel: pick('#readout .panel-title'), body: pick('#ro-element'), aux: pick('.subtitle'),
    ring: px('#reticle', 'borderTopWidth'), divider: px('.readout', 'borderTopWidth'), swatchBorder: px('.swatch', 'borderTopWidth'),
    pagePad: ['paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft'].map((p) => parseFloat(body[p])),
    columnGap: parseFloat(body.columnGap), rowGap: parseFloat(body.rowGap),
    cardPad: ['paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft'].map((p) => px('#card', p)),
    blockGap: px('.readout', 'marginTop')
  };
}"""

TRANSITIONS_JS = r"""() => {
  const splitTop = (s) => (s.match(/(?:[^,(]|\([^)]*\))+/g) || []).map((x) => x.trim());
  const out = [];
  for (const el of document.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    const durs = splitTop(cs.transitionDuration), fns = splitTop(cs.transitionTimingFunction), props = splitTop(cs.transitionProperty);
    durs.forEach((d, i) => { const sec = parseFloat(d); if (sec > 0) out.push({ what: el.tagName.toLowerCase() + (el.id ? '#' + el.id : ''), prop: props[i] || props[0], duration: sec, easing: fns[i] || fns[0], kind: 'transition' }); });
    const ad = splitTop(cs.animationDuration), af = splitTop(cs.animationTimingFunction), an = splitTop(cs.animationName);
    ad.forEach((d, i) => { const sec = parseFloat(d); if (sec > 0 && an[0] !== 'none') out.push({ what: el.tagName.toLowerCase() + (el.id ? '#' + el.id : ''), prop: an[i] || an[0], duration: sec, easing: af[i] || af[0], kind: 'animation' }); });
  }
  return out;
}"""

PANEL_JS = r"""() => {
  const t = (id) => document.getElementById(id).textContent;
  return { element: t('ro-element'), id: t('ro-id'), x: t('ro-x'), y: t('ro-y'), z: t('ro-z'),
    bonds: Array.from(document.getElementById('ro-bonds').children).map((c) => c.textContent),
    atoms: t('count-atoms'), bondsCount: t('count-bonds') };
}"""


# ==========================================================================
# 浏览器侧的辅助
# ==========================================================================
class WebGLUnavailable(Exception):
    pass


class Watcher:
    def __init__(self, page, allowed_prefix):
        self.allowed = allowed_prefix
        self.console_errors = []
        self.page_errors = []
        self.failed = []
        self.external = []
        self.requests = []
        page.on("console", lambda m: self.console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.page_errors.append(str(e)))
        page.on("request", self._on_request)
        page.on("requestfailed", lambda r: self.failed.append(r.url))

    def _on_request(self, request):
        url = request.url
        self.requests.append(url)
        if url.startswith(self.allowed) or url.startswith("file://") or url.startswith(("data:", "blob:", "about:")):
            return
        self.external.append(url)


def launch_browser(p):
    for args in (["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"], []):
        try:
            return p.chromium.launch(headless=True, args=args)
        except Exception:
            continue
    return None


PROBE_JS = r"""() => {
  // 包住渲染器的 render：页面每渲染一次，就把画布读回来存着，并记一次数。
  // 判定脚本只读页面自己渲染出来的帧，不替页面渲染。
  const M = window.__MOLECULE__;
  const r = M.renderer;
  const original = r.render.bind(r);
  const probe = window.__probe = { renders: 0, w: 0, h: 0, buf: null };
  r.render = function (scene, camera) {
    original(scene, camera);
    probe.renders += 1;
    const gl = r.getContext();
    probe.w = gl.drawingBufferWidth;
    probe.h = gl.drawingBufferHeight;
    probe.buf = new Uint8Array(probe.w * probe.h * 4);
    gl.readPixels(0, 0, probe.w, probe.h, gl.RGBA, gl.UNSIGNED_BYTE, probe.buf);
  };
  window.dispatchEvent(new Event('resize'));
  return probe.renders;
}"""

PROBE_SAMPLES_JS = r"""() => {
  // 从最近一次渲染读回的画布里，取一批采样点：5×5 邻域都不透明（离半透明边缘至少 2 px），
  // 且邻域内颜色基本平坦（每通道极差 ≤ 12）。画布按 CSS 尺寸做亚像素重采样后，陡峭的边缘像素会差出十几级，
  // 平坦区域不会。网格取 96×54，保证拉远时也采得到足够的点。
  const p = window.__probe;
  if (!p || !p.buf) return null;
  const w = p.w, h = p.h, buf = p.buf;
  const pts = [];
  const gx = 96, gy = 54;
  for (let j = 0; j < gy; j++) {
    for (let i = 0; i < gx; i++) {
      const x = Math.floor((i + 0.5) / gx * w), y = Math.floor((j + 0.5) / gy * h);
      if (x < 2 || y < 2 || x >= w - 2 || y >= h - 2) continue;
      let ok = true, lo0 = 255, hi0 = 0, lo1 = 255, hi1 = 0, lo2 = 255, hi2 = 0;
      for (let dy = -2; dy <= 2 && ok; dy++) {
        for (let dx = -2; dx <= 2; dx++) {
          const k = ((y + dy) * w + (x + dx)) * 4;
          if (buf[k + 3] !== 255) { ok = false; break; }
          if (buf[k] < lo0) lo0 = buf[k];
          if (buf[k] > hi0) hi0 = buf[k];
          if (buf[k + 1] < lo1) lo1 = buf[k + 1];
          if (buf[k + 1] > hi1) hi1 = buf[k + 1];
          if (buf[k + 2] < lo2) lo2 = buf[k + 2];
          if (buf[k + 2] > hi2) hi2 = buf[k + 2];
        }
      }
      if (!ok || hi0 - lo0 > 12 || hi1 - lo1 > 12 || hi2 - lo2 > 12) continue;
      const k = (y * w + x) * 4;
      pts.push([x, h - 1 - y, buf[k], buf[k + 1], buf[k + 2]]);
    }
  }
  return { w: w, h: h, pts: pts, renders: p.renders };
}"""

PROBE_RENDERS_JS = "() => window.__probe.renders"

PROBE_BUF_JS = r"""() => {
  // 把最近一次渲染读回的画布缓冲（RGBA，自下而上）以 base64 交回判定脚本。
  // 画布像素的判据直接读这份缓冲，不经过合成器，所以不受「截图拿到上一帧」的影响。
  const p = window.__probe;
  if (!p || !p.buf) return null;
  const u8 = new Uint8Array(p.buf.buffer, p.buf.byteOffset, p.buf.byteLength);
  let s = '';
  const CH = 0x8000;
  for (let i = 0; i < u8.length; i += CH) s += String.fromCharCode.apply(null, u8.subarray(i, i + CH));
  return { w: p.w, h: p.h, renders: p.renders, data: btoa(s) };
}"""

RAF2_JS = "() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))"

OVERLAYS_JS = r"""() => {
  // 盖在画布上面的 DOM 元素（按钮、选中环）：采样点落在它们下面时，截图与读回值本来就不一样。
  const out = [];
  const add = (el) => { const r = el.getBoundingClientRect(); out.push([r.left - 3, r.top - 3, r.width + 6, r.height + 6]); };
  add(document.getElementById('reset'));
  const reticle = document.getElementById('reticle');
  if (reticle.style.opacity !== '0') add(reticle);
  return out;
}"""

CONTRAST_JS = r"""() => {
  // 每个可见文字节点：它的计算颜色，以及沿祖先链合成的实际背景色
  // （第一个不透明的 background-color；祖先是渐变时取渐变的第一个色标）。
  const bgOf = (el) => {
    for (let e = el; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      const c = cs.backgroundColor;
      if (c && c !== 'transparent' && !/^rgba\(0, 0, 0, 0\)$/.test(c)) return c;
      if (cs.backgroundImage && cs.backgroundImage !== 'none') { const m = cs.backgroundImage.match(/rgba?\([^)]*\)/); if (m) return m[0]; }
    }
    return 'rgb(255, 255, 255)';
  };
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const text = node.nodeValue.replace(/\s+/g, ' ').trim();
    if (!text) continue;
    const el = node.parentElement;
    if (!el) continue;
    let alpha = 1, shown = true;
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) { const s = getComputedStyle(e); if (s.display === 'none' || s.visibility !== 'visible') shown = false; alpha *= parseFloat(s.opacity); }
    const r = el.getBoundingClientRect();
    if (!shown || alpha <= 0 || r.width <= 0 || r.height <= 0) continue;
    out.push({ text: text.slice(0, 24), tag: el.tagName.toLowerCase() + (el.id ? '#' + el.id : ''), color: getComputedStyle(el).color, background: bgOf(el) });
  }
  return out;
}"""


def idle(page):
    page.evaluate("window.__MOLECULE__.whenIdle()")
    # 画布内容要到下一帧才交给合成器：再等两帧。
    page.evaluate(RAF2_JS)


def canvas_is_current(img, canvas_rect, sample, overlays=()):
    """截图里的画布区域是不是当前这一帧：比对采样点（3×3 邻域内取最接近的一个）。"""
    pts = sample["pts"]
    if len(pts) < 8:
        return False
    w, h, ch, buf = img
    bad = 0
    for x, y, r, g, b in pts:
        sx = int(canvas_rect[0] + (x + 0.5) / sample["w"] * canvas_rect[2])
        sy = int(canvas_rect[1] + (y + 0.5) / sample["h"] * canvas_rect[3])
        if any(o[0] <= sx <= o[0] + o[2] and o[1] <= sy <= o[1] + o[3] for o in overlays):
            continue
        best = 255
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                px, py = sx + dx, sy + dy
                if px < 0 or py < 0 or px >= w or py >= h:
                    continue
                k = (py * w + px) * ch
                d = max(abs(buf[k] - r), abs(buf[k + 1] - g), abs(buf[k + 2] - b))
                if d < best:
                    best = d
        if best > 10:
            bad += 1
    return bad == 0


def probe_buf(page):
    """页面最近一次渲染的画布缓冲：(宽, 高, 4, bytearray)，RGBA，自下而上。"""
    got = page.evaluate(PROBE_BUF_JS)
    if got is None:
        raise RuntimeError("页面还没有渲染过")
    return (got["w"], got["h"], 4, bytearray(base64.b64decode(got["data"])))


def shot_page(page, canvas_rect, clip=None, attempts=6):
    """截图，尽量确认画布区域是页面最近渲染的那一帧；确认不了也返回最后一张。

    画布像素的判据读的是页面渲染的缓冲，不依赖这张截图；截图只用于整页统计、墨迹高度与留档。
    """
    blob = img = None
    for _ in range(attempts):
        sample = page.evaluate(PROBE_SAMPLES_JS)
        if sample is None:
            raise RuntimeError("页面还没有渲染过")
        overlays = page.evaluate(OVERLAYS_JS)
        page.evaluate(RAF2_JS)
        blob = shot(page, clip=clip)
        img = decode_png(blob)
        # 带 clip 的截图本身就是画布区域；整页截图则按画布矩形定位。
        local = (0.0, 0.0, float(clip[2]), float(clip[3])) if clip is not None else canvas_rect
        shift = (0.0 - clip[0], 0.0 - clip[1]) if clip is not None else (0.0, 0.0)
        moved = [(o[0] + shift[0], o[1] + shift[1], o[2], o[3]) for o in overlays]
        if canvas_is_current(img, local, sample, moved):
            return blob, img
        page.wait_for_timeout(150)
    sys.stderr.write("注意：有一张截图没有通过帧校验（画布可能不是最近一帧）；画布像素的判据读的是页面渲染的缓冲，不受影响。\n")
    return blob, img


def open_page(page, url):
    page.goto(url, wait_until="load")
    page.wait_for_function("window.__MOLECULE__ !== undefined", timeout=30000)
    if not page.evaluate("!!window.__MOLECULE__"):
        raise WebGLUnavailable("页面无法创建 WebGL 上下文")
    page.evaluate(PROBE_JS)
    idle(page)


def snapshot(page):
    return page.evaluate(SNAPSHOT_JS)


def shot(page, clip=None):
    kwargs = {"animations": "disabled", "caret": "hide"}
    if clip is not None:
        kwargs["clip"] = {"x": clip[0], "y": clip[1], "width": clip[2], "height": clip[3]}
    return page.screenshot(**kwargs)


def int_rect(rect):
    return (int(round(rect[0])), int(round(rect[1])), int(round(rect[2])), int(round(rect[3])))


class Cam:
    """由相机 matrixWorld 独立做投影。"""

    def __init__(self, snap_camera, canvas_rect):
        m = snap_camera["matrixWorld"]
        self.pos = (m[12], m[13], m[14])
        self.right = (m[0], m[1], m[2])
        self.up = (m[4], m[5], m[6])
        self.fwd = (-m[8], -m[9], -m[10])
        self.fov = snap_camera["fov"]
        self.rect = canvas_rect
        self.tan = math.tan(math.radians(self.fov) / 2.0)

    def project(self, p):
        d = v_sub(p, self.pos)
        z = v_dot(d, self.fwd)
        if z <= 1e-9:
            return None
        x = v_dot(d, self.right) / (z * self.tan * (self.rect[2] / self.rect[3]))
        y = v_dot(d, self.up) / (z * self.tan)
        return (self.rect[0] + (x * 0.5 + 0.5) * self.rect[2], self.rect[1] + (-y * 0.5 + 0.5) * self.rect[3], z)

    def sphere_px(self, center, radius):
        pr = self.project(center)
        if pr is None:
            return None
        return (pr[0], pr[1], radius * (self.rect[3] / 2.0) / (self.tan * pr[2]))

    def first_hit(self, spheres, point):
        direction = v_unit(v_sub(point, self.pos))
        best = None
        for name, center, radius in spheres:
            oc = v_sub(center, self.pos)
            t = v_dot(oc, direction)
            d2 = v_dot(oc, oc) - t * t
            if d2 > radius * radius:
                continue
            th = math.sqrt(radius * radius - d2)
            t0 = t - th if t - th > 0 else 0.0
            if best is None or t0 < best[0]:
                best = (t0, name)
        return best

    def angles(self, target):
        d = v_sub(self.pos, target)
        dist = v_norm(d)
        return math.degrees(math.atan2(d[0], d[2])), math.degrees(math.asin(max(-1.0, min(1.0, d[1] / dist)))), dist


def choose_atom(cam, spheres, prefer=("O1", "H6", "H1", "C1", "C2", "H2", "H3", "H4", "H5")):
    order = list(prefer) + [n for n, _c, _r in spheres if n not in prefer]
    by_name = {n: (c, r) for n, c, r in spheres}
    x0, y0, w, h = cam.rect
    for name in order:
        center, radius = by_name[name]
        pr = cam.project(center)
        if pr is None:
            continue
        px, py, _z = pr
        if not (x0 + 10 <= px <= x0 + w - 10 and y0 + 10 <= py <= y0 + h - 10):
            continue
        hit = cam.first_hit(spheres, center)
        if hit is not None and hit[1] == name:
            return name, px, py
    return None


def choose_bond_point(cam, spheres, atoms_by_id, bonds, radii):
    for b in bonds:
        pa = atoms_by_id[b["a"]]
        pb = atoms_by_id[b["b"]]
        pa3 = (pa["x"], pa["y"], pa["z"])
        pb3 = (pb["x"], pb["y"], pb["z"])
        ra, rb = radii[pa["element"]], radii[pb["element"]]
        length = v_norm(v_sub(pb3, pa3))
        # 键柱可见段的中点：离 atom_a 球面与 atom_b 球面各一半
        k = (ra + (length - ra - rb) / 2.0) / length
        mid = tuple(pa3[i] + (pb3[i] - pa3[i]) * k for i in range(3))
        pr = cam.project(mid)
        if pr is None:
            continue
        px, py, _z = pr
        x0, y0, w, h = cam.rect
        if not (x0 + 10 <= px <= x0 + w - 10 and y0 + 10 <= py <= y0 + h - 10):
            continue
        if cam.first_hit(spheres, mid) is None:
            return b["a"] + "-" + b["b"], px, py
    return None


def choose_empty_point(cam, spheres, button_rect):
    x0, y0, w, h = cam.rect
    for fx, fy in ((0.06, 0.90), (0.06, 0.10), (0.50, 0.94), (0.94, 0.90), (0.30, 0.06)):
        px, py = x0 + fx * w, y0 + fy * h
        if button_rect and rects_overlap((px - 4, py - 4, 8, 8), button_rect):
            continue
        clear = True
        for _n, center, radius in spheres:
            sp = cam.sphere_px(center, radius)
            if sp is not None and math.hypot(sp[0] - px, sp[1] - py) < sp[2] + 30:
                clear = False
                break
        if clear:
            return px, py
    return None


def drag(page, x0, y0, x1, y1, steps=12):
    page.mouse.move(x0, y0)
    page.mouse.down()
    page.mouse.move(x1, y1, steps=steps)
    page.mouse.up()


# ==========================================================================
# 结果收集
# ==========================================================================
class Group:
    def __init__(self, cid, title):
        self.id = cid
        self.title = title
        self.fails = []
        self.notes = []

    def expect(self, ok, label, detail=""):
        if not ok:
            self.fails.append(f"{label}：{detail}")
        return bool(ok)

    def note(self, text):
        self.notes.append(text)

    @property
    def ok(self):
        return not self.fails


class Run:
    def __init__(self, inputs):
        self.inputs = inputs
        self.missing = inputs.get("missing", [])
        self.atoms = inputs.get("atoms") or []
        self.bonds = inputs.get("bonds") or []
        self.scene_data = inputs.get("scene_data") or {}
        self.brief = inputs.get("brief") or ""
        self.rubric = inputs.get("rubric") or ""
        self.licenses = inputs.get("licenses") or ""
        self.readme = inputs.get("readme") or ""
        self.svg_text = inputs.get("svg_text") or ""
        self.spec = parse_spec(self.brief)
        self.element_table = parse_element_table(self.brief)
        try:
            self.svg = parse_svg(self.svg_text)
        except Exception:
            self.svg = {"rects": {}, "atoms": [], "bonds": [], "labels": []}
        self.atoms_by_id = {a["id"]: a for a in self.atoms}
        self.radii = {sym: el["radius_nm"] for sym, el in self.scene_data.get("elements", {}).items()}
        try:
            cam = self.scene_data["camera"]
            self.target, self.ground_y = composition_target(self.atoms, self.radii, cam["ground_clearance_nm"], cam["target_to_ground"])
            self.spheres = [(a["id"], (a["x"], a["y"], a["z"]), self.radii[a["element"]]) for a in self.atoms]
        except Exception:
            self.target, self.ground_y, self.spheres = (0.0, 0.0, 0.0), 0.0, []
        self.groups = {}
        self.vp = {}
        self.file_boot = None
        self.main = {}
        self.errors = {}

    def group(self, cid, title):
        if cid not in self.groups:
            self.groups[cid] = Group(cid, title)
        return self.groups[cid]


# ==========================================================================
# 交付包检查 P1–P5
# ==========================================================================
def p1_four_parts(run):
    g = run.group("P1", "四部分齐全")
    dirs = ["01-brief", "02-inputs", "03-reference", "04-rubric"]
    missing = [d for d in dirs if not (TASK / d).is_dir()]
    g.expect(not missing, "四个目录", f"缺 {missing}")
    rs = re.findall(r"^### (R[1-7])\s+\S", run.brief, re.M)
    g.expect(sorted(set(rs)) == [f"R{i}" for i in range(1, 8)], "需求条目 R1–R7", f"实际 {sorted(set(rs))}")
    g.note(f"{'、'.join(dirs)} 四个目录都在；需求条目 {len(set(rs))} 条")


def walk_repo():
    files = []
    for path in REPO.rglob("*"):
        rel = path.relative_to(REPO)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.is_file():
            files.append(rel.as_posix())
    return sorted(files)


def p2_manifest(run):
    g = run.group("P2", "文件清单与仓库卫生")
    files = walk_repo()
    extra = sorted(set(files) - set(MANIFEST))
    missing = sorted(set(MANIFEST) - set(files))
    g.expect(not extra, "清单外文件", f"{extra}")
    g.expect(not missing, "清单内缺失", f"{missing}")
    attrs = read_text(REPO / ".gitattributes") or ""
    g.expect(any(line.strip() == "* text=auto eol=lf" for line in attrs.splitlines()), ".gitattributes 写了 * text=auto eol=lf", f"实际 {attrs.strip()[:60]!r}")
    abs_hits = []
    secret_hits = []
    crlf = []
    bom = []
    for rel in files:
        data = (REPO / rel).read_bytes()
        if data.startswith(b"\xef\xbb\xbf"):
            bom.append(rel)
        if b"\r" in data:
            crlf.append(rel)
        if rel.endswith("three.min.js"):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            g.fails.append(f"文件不是 UTF-8 文本：{rel}")
            continue
        for m in ABS_PATH_RE.finditer(text):
            abs_hits.append(f"{rel}: {m.group(0)}")
        for rx in SECRET_RES:
            for m in rx.finditer(text):
                secret_hits.append(f"{rel}: {m.group(0)[:12]}")
    g.expect(not crlf, "文本文件是 LF 换行", f"{crlf[:3]}")
    g.expect(not bom, "文本文件无 BOM", f"{bom[:3]}")
    g.expect(not abs_hits, "绝对路径", f"{abs_hits[:3]}")
    g.expect(not secret_hits, "密钥", f"{secret_hits[:3]}")
    g.note(f"文件 {len(files)} 个，清单外 {len(extra)} 个；LF {len(files) - len(crlf)}/{len(files)}，无 BOM {len(files) - len(bom)}/{len(files)}；绝对路径 {len(abs_hits)} 处；密钥 {len(secret_hits)} 处")


def p3_coverage(run):
    g = run.group("P3", "需求与判据双向覆盖")
    rubric = run.rubric
    ids = re.findall(r"^### ([VFQ]\d+)\s+\S", rubric, re.M)
    fns = re.findall(r"^- check\.py 断言：`([VFQ]\d+)` 组（`([a-z0-9_]+)`）。", rubric, re.M)
    registry = {cid: fn.__name__ for cid, _title, fn in CRITERIA}
    g.expect(sorted(ids) == sorted(registry), "判据编号与注册表一致", f"rubric {sorted(ids)} / check.py {sorted(registry)}")
    g.expect(len(fns) == len(ids) and all(registry.get(cid) == fn for cid, fn in fns), "判据的断言函数名", f"{fns}")
    covered = set()
    for cid, body in re.findall(r"^### ([VFQ]\d+) .*?\n(.*?)(?=^### |\Z)", rubric, re.M | re.S):
        m = re.search(r"^- 需求条目：(.+)$", body, re.M)
        rs = re.findall(r"R[1-7]", m.group(1)) if m else []
        g.expect(bool(rs), f"{cid} 对应需求条目", "没有写需求条目")
        covered.update(rs)
    want = {f"R{i}" for i in range(1, 8)}
    g.expect(covered == want, "R1–R7 都被覆盖", f"未覆盖 {sorted(want - covered)}")
    g.note(f"判据 {len(ids)} 条与注册表一致；R1–R7 覆盖 {len(covered)}/7")


def p4_licenses(run):
    g = run.group("P4", "来源与授权")
    doc = run.licenses
    listed = set(re.findall(r"`((?:02-inputs|03-reference)/[^`]+)`", doc))
    actual = sorted(p.relative_to(TASK).as_posix() for p in list((TASK / "02-inputs").rglob("*")) + list((TASK / "03-reference").rglob("*")) if p.is_file())
    missing = [f for f in actual if f not in listed]
    g.expect(not missing, "每个文件都列出", f"{missing}")
    vendor_line = [line for line in doc.splitlines() if "vendor/three.min.js" in line]
    g.expect(bool(vendor_line) and "0.149.0" in vendor_line[0] and "MIT" in vendor_line[0], "vendor 版本与许可证", "vendor/three.min.js 一行里要同时写版本与许可证名")
    lib = REF / "vendor" / "three.min.js"
    digest = "（文件缺失）"
    if lib.is_file():
        digest = hashlib.sha256(lib.read_bytes()).hexdigest()
        declared = re.findall(r"`([0-9a-fA-F]{64})`", doc)
        g.expect(bool(declared) and declared[0].lower() == digest, "vendor 文件哈希", f"实际 {digest[:12]}…")
    else:
        g.fails.append("vendor 文件哈希：three.min.js 不在")
    license_text = read_text(REF / "vendor" / "THREE-LICENSE.txt") or ""
    g.expect("MIT License" in license_text and "THE SOFTWARE IS PROVIDED" in license_text, "许可证全文", "THREE-LICENSE.txt 不是 MIT 全文或不在")
    for kw in ("训练", "评测", "改写"):
        g.expect(kw in doc, "授权口径", f"缺少「{kw}」")
    # 口径自洽：需求原文、README、来源与授权都要写明「环境贴图提供环境漫反射与镜面反射，不新增光源对象」
    for label, text in (("需求原文 R3", run.brief), ("03-reference/README.md", run.readme), ("来源与授权.md", doc)):
        g.expect("环境漫反射" in text and "不新增光源对象" in text, f"{label} 写明环境贴图口径", "缺少「环境漫反射」或「不新增光源对象」")
    g.expect("光源对象只有两盏" in run.brief and "灯为 2 盏" in run.brief, "需求原文写明光源对象只有两盏", "缺少「光源对象只有两盏」或「灯为 2 盏」")
    boot = run.file_boot
    if boot and "snap" in boot:
        g.expect(boot["snap"]["three"] == "149", "运行时版本", f"THREE.REVISION = {boot['snap']['three']}")
    else:
        g.fails.append("运行时版本：没有读到页面里的 THREE.REVISION")
    g.note(f"02-inputs 与 03-reference 共 {len(actual)} 个文件全部列出；three.js 0.149.0（MIT）哈希 {digest[:12]}…；三份文档的环境贴图口径一致")


def p5_topic(run):
    g = run.group("P5", "选题一致")
    brief = run.brief
    m = re.search(r"^## 选题\n(.*?)(?=^## |\Z)", brief, re.M | re.S)
    section = m.group(1) if m else ""
    title = run.file_boot["title"] if run.file_boot else ""
    for kw in ("分子结构", "Visual Coding 3D 场景", "中等"):
        g.expect(kw in section, "需求原文选题段", f"缺少「{kw}」")
        g.expect(kw in title, "页面标题", f"缺少「{kw}」（标题：{title}）")
    g.expect("自拟委托，不是真实委托脱敏" in brief, "自拟声明", "需求原文没有写明自拟委托")
    g.note("选题段与页面标题都含「分子结构 / Visual Coding 3D 场景 / 中等」")


# ==========================================================================
# 判据 V1–V3
# ==========================================================================
def text_geometry(boxes, vw, vh):
    min_edge = float("inf")
    for b in boxes:
        min_edge = min(min_edge, b["x0"], b["y0"], vw - b["x1"], vh - b["y1"])
    worst = 0.0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a, b = boxes[i], boxes[j]
            if a["el"] == b["el"] or a["el"] in b["chain"] or b["el"] in a["chain"]:
                continue
            ix = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
            iy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
            if ix <= 0 or iy <= 0:
                continue
            area_a = (a["x1"] - a["x0"]) * (a["y1"] - a["y0"])
            area_b = (b["x1"] - b["x0"]) * (b["y1"] - b["y0"])
            ratio = (ix * iy) / min(area_a, area_b)
            worst = max(worst, ratio)
    return min_edge, worst


def vp_results(run, g):
    """两个视口的读数；某个视口的流程出错时记一条 FAIL 并跳过它。"""
    out = []
    for vw, vh in VIEWPORTS:
        res = run.vp.get((vw, vh))
        if res is None:
            g.fails.append(f"{vw}×{vh}：没有视口读数（{run.errors.get('viewport', '流程没有跑')}）")
        elif "error" in res:
            g.fails.append(f"{vw}×{vh} 视口流程出错：{res['error']}")
        else:
            out.append(((vw, vh), res))
    return out


def c_v1_layout_and_text(run):
    g = run.group("V1", "版面与文字几何")
    svg_rects = run.svg["rects"]
    g.expect(len(svg_rects) == 3, "参考图三个矩形", f"{sorted(svg_rects)}")
    if len(svg_rects) == 3:
        ref = expected_rects(svg_rects, 1280, 720)
        for key in ("card", "stage", "legend"):
            dev = max(abs(ref[key][i] - svg_rects[key][i]) for i in range(4))
            g.expect(dev <= 0.01, "版式规范换算与参考图一致", f"{key} 偏差 {dev:.3f}px")
    notes = []
    for (vw, vh), res in vp_results(run, g):
        tag = f"{vw}×{vh}"
        r = res["rects"]
        g.expect(r["scrollWidth"] <= r["clientWidth"], f"{tag} 无横向滚动", f"scrollWidth {r['scrollWidth']} > {r['clientWidth']}")
        g.expect(r["scrollHeight"] <= r["clientHeight"], f"{tag} 无纵向滚动", f"scrollHeight {r['scrollHeight']} > {r['clientHeight']}")
        for key in ("card", "stage", "legend"):
            g.expect(rect_inside(r[key], vw, vh), f"{tag} {key} 在首屏内", f"{r[key]}")
        g.expect(not rects_overlap(r["canvas"], r["legend"]), f"{tag} 画布与图例不相交", f"{r['canvas']} / {r['legend']}")
        g.expect(not rects_overlap(r["canvas"], r["card"]), f"{tag} 画布与信息面板不相交", f"{r['canvas']} / {r['card']}")
        g.expect(not rects_overlap(r["legend"], r["card"]), f"{tag} 图例与信息面板不相交", f"{r['legend']} / {r['card']}")
        want = expected_rects(svg_rects, vw, vh)
        dev = 0.0
        for key in ("card", "stage", "legend"):
            dev = max(dev, max(abs(want[key][i] - r[key][i]) for i in range(4)))
        g.expect(dev <= 1.5, f"{tag} 矩形与参考图一致", f"最大偏差 {dev:.2f}px")
        g.expect(max(abs(r["canvas"][i] - r["stage"][i]) for i in range(4)) <= 0.5, f"{tag} 画布铺满舞台", f"{r['canvas']} / {r['stage']}")
        edge_d, over_d = text_geometry(res["texts_default"], vw, vh)
        edge_s, over_s = text_geometry(res["texts_selected"], vw, vh)
        min_edge = min(edge_d, edge_s)
        worst = max(over_d, over_s)
        g.expect(min_edge >= EDGE_PAD, f"{tag} 文字离边 ≥ {EDGE_PAD:.0f}px", f"最小 {min_edge:.1f}px")
        g.expect(worst <= OVERLAP_MAX, f"{tag} 文字重叠 ≤ {OVERLAP_MAX * 100:.0f}%", f"最大 {worst * 100:.1f}%")
        texts_d = [b["text"] for b in res["texts_default"]]
        texts_s = [b["text"] for b in res["texts_selected"]]
        g.expect(len(texts_d) >= TEXT_BOX_MIN and len(texts_s) >= TEXT_BOX_MIN, f"{tag} 可见文字框 ≥ {TEXT_BOX_MIN}", f"默认 {len(texts_d)} / 选中 {len(texts_s)}")
        for need in ("乙醇球棍模型", "选中原子", "元素图例"):
            g.expect(need in texts_d, f"{tag} 默认状态有「{need}」", "没有")
        sel_atom = res["select"]["atom"]
        g.expect("选中原子" in texts_s and sel_atom in texts_s, f"{tag} 选中状态有面板标题与被选原子编号", f"缺「选中原子」或「{sel_atom}」")
        notes.append(f"{tag} 文字框 {len(res['texts_default'])}/{len(res['texts_selected'])} 个、最小离边 {min_edge:.1f}px、最大重叠 {worst * 100:.1f}%、矩形偏差 {dev:.2f}px")
    g.note("；".join(notes))


def c_v2_frame_and_motion(run):
    g = run.group("V2", "画面非空且交互可见")
    notes = []
    for (vw, vh), res in vp_results(run, g):
        tag = f"{vw}×{vh}"
        g.expect(res["std_default"] >= STD_MIN and res["std_selected"] >= STD_MIN, f"{tag} 亮度标准差 ≥ {STD_MIN}", f"默认 {res['std_default']:.2f} / 选中 {res['std_selected']:.2f}")
        for key, label in (("diff_drag", "拖拽后"), ("diff_wheel", "滚轮后"), ("diff_select", "选中后")):
            g.expect(res[key] >= CHANGE_MIN, f"{tag} {label}画布变化 ≥ {CHANGE_MIN * 100:.0f}%", f"{res[key] * 100:.2f}%")
        for key, label in (("renders_drag", "拖拽"), ("renders_wheel", "滚轮"), ("renders_select", "点选")):
            g.expect(res[key] >= 1, f"{tag} {label}触发了页面渲染", f"渲染 {res[key]} 次")
        g.expect(res["idle_renders"] == 0, f"{tag} 默认状态没有空闲渲染", f"300 ms 内渲染了 {res['idle_renders']} 次")
        g.expect(res["determinism_px"] == 0, f"{tag} 默认状态画布缓冲两次读数逐像素相同", f"{res['determinism_px']} 个像素不同")
        notes.append(f"{tag} 亮度标准差 {res['std_default']:.1f}/{res['std_selected']:.1f}，画布变化 拖拽 {res['diff_drag'] * 100:.1f}% / 滚轮 {res['diff_wheel'] * 100:.1f}% / 选中 {res['diff_select'] * 100:.1f}%，触发渲染 拖拽 {res['renders_drag']} 次 / 滚轮 {res['renders_wheel']} 次 / 点选 {'是' if res['renders_select'] >= 1 else '否'}，空闲渲染 {res['idle_renders']} 次、缓冲复读差 {res['determinism_px']} px")
    g.note("；".join(notes))


def c_v3_palette_and_legend(run):
    g = run.group("V3", "配色纪律与图例")
    notes = []
    for (vw, vh), res in vp_results(run, g):
        tag = f"{vw}×{vh}"
        col = res["colors"]
        g.expect(res["blue_purple"] < BLUE_PURPLE_MAX, f"{tag} 蓝紫占比 < {BLUE_PURPLE_MAX * 100:.0f}%", f"{res['blue_purple'] * 100:.2f}%")
        declared = {name: parse_color(v) for name, v in col["declared"].items()}
        declared_vals = [v for v in declared.values() if v is not None]
        g.expect(len(declared_vals) >= 8, f"{tag} 声明的颜色变量", f"只有 {len(declared_vals)} 个")
        violations = []
        accent_users = set()
        visible_n = 0
        accent = declared.get("--accent")
        accent_soft = declared.get("--accent-soft")
        for el in col["elements"]:
            values = [("color", el["color"]), ("background-color", el["backgroundColor"]),
                      ("border-top-color", el["borderTopColor"]), ("border-right-color", el["borderRightColor"]),
                      ("border-bottom-color", el["borderBottomColor"]), ("border-left-color", el["borderLeftColor"]),
                      ("outline-color", el["outlineColor"])]
            for token in re.findall(r"rgba?\([^)]*\)", el["boxShadow"] or ""):
                values.append(("box-shadow", token))
            for token in re.findall(r"rgba?\([^)]*\)", el["backgroundImage"] or ""):
                values.append(("background-image", token))
            for prop, raw in values:
                c = parse_color(raw)
                if c is None or c[3] < NEUTRAL_ALPHA_MIN:
                    continue
                if same_color(c, accent) or same_color(c, accent_soft):
                    accent_users.add(el["id"] or el["tag"] + "." + el["cls"])
                if not el["visible"]:
                    continue
                if any(same_color(c, dv) for dv in declared_vals):
                    continue
                if saturation(c) <= NEUTRAL_SAT_MAX:
                    continue
                violations.append(f"{el['tag']}#{el['id']}.{el['cls']} 的 {prop} = {raw}")
            if el["visible"]:
                visible_n += 1
        g.expect(not violations, f"{tag} 颜色来自 CSS 变量或低饱和中性色", f"{violations[:3]}")
        marked = sorted(el["id"] for el in col["elements"] if el["accent"])
        g.expect(sorted(accent_users) == ["reset", "reticle"] and marked == ["reset", "reticle"], f"{tag} 强调色只用于选中环与主操作", f"用了强调色的元素 {sorted(accent_users)}，标记 data-accent 的 {marked}")
        style_text = col["styleText"]
        outside = re.sub(r":root\s*\{[^}]*\}", "", style_text)
        literals = re.findall(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(|(?<![\w-])(?:white|black|red|blue|green|gray|grey|yellow|orange|purple|pink|cyan|magenta|navy|teal|silver|gold)(?![\w-])", outside)
        g.expect(not literals, f"{tag} 样式表里颜色只写在 :root", f"{literals[:4]}")
        legend_ok = 0
        for item in col["legend"]:
            want = run.scene_data["elements"].get(item["element"])
            if want and same_color(parse_color(item["swatch"]), parse_hex(want["color"])):
                legend_ok += 1
        g.expect(legend_ok == 3, f"{tag} 图例色块等于 CPK 取值", f"{legend_ok}/3")
        # 文字对比度
        worst_ratio = None
        worst_text = ""
        for state, items in (("默认", res["contrast_default"]), ("选中", res["contrast_selected"])):
            for item in items:
                fg, bg = parse_color(item["color"]), parse_color(item["background"])
                if fg is None or bg is None:
                    continue
                ratio = contrast_ratio(fg, bg)
                if worst_ratio is None or ratio < worst_ratio:
                    worst_ratio, worst_text = ratio, f"{state}「{item['text']}」"
        g.expect(worst_ratio is not None and worst_ratio >= CONTRAST_MIN, f"{tag} 文字对比度 ≥ {CONTRAST_MIN}", f"最低 {worst_ratio:.2f}:1（{worst_text}）" if worst_ratio is not None else "没有读到文字")
        # 原子球渲染主色
        tones = res["atom_tones"]
        g.expect(len(tones) == len(run.atoms), f"{tag} 取到每个原子球的渲染主色", f"{len(tones)}/{len(run.atoms)}")
        tone_bad = []
        for a in run.atoms:
            rgb = tones.get(a["id"])
            if rgb is None:
                continue
            hue, sat, val = rgb_to_hsv(rgb)
            line = TONE_LINES[a["element"]]
            if "hue_tol" in line:
                cpk_hue = rgb_to_hsv(parse_hex(run.element_table[a["element"]]["color"]))[0]
                dh = abs((hue - cpk_hue + 180.0) % 360.0 - 180.0)
                if dh > line["hue_tol"] or sat < line["s_min"] or val < line["v_min"]:
                    tone_bad.append(f"{a['id']} {rgb} 色相差 {dh:.0f}° 饱和度 {sat:.2f} 明度 {val:.2f}")
            elif val < line["v_min"] or val > line.get("v_max", 1.0) or sat > line["s_max"]:
                tone_bad.append(f"{a['id']} {rgb} 饱和度 {sat:.2f} 明度 {val:.2f}")
        g.expect(not tone_bad, f"{tag} 原子球渲染主色在需求原文配色一节的线内", f"{tone_bad[:3]}")
        tone_note = "；".join(f"{a['id']} {tones[a['id']]}" for a in run.atoms[:3] if a["id"] in tones)
        notes.append(f"{tag} 蓝紫 {res['blue_purple'] * 100:.2f}%，可见元素 {visible_n} 个、颜色取值 {len(declared_vals)} 个变量内，色块 {legend_ok}/3，强调色元素 {sorted(accent_users)}，最低对比度 {worst_ratio:.2f}:1，原子主色 {tone_note}")
    g.note("；".join(notes))


# ==========================================================================
# 判据 F1–F5
# ==========================================================================
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fetch(port, path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
        return resp.status, len(resp.read())


def run_documented_commands():
    """按 README 的字面把三组命令各执行一遍（仓库根目录与 task/ 两种写法）。返回 [(标签, 是否通过, 实测)]。"""
    checks = []
    for label, cwd, directory in (("仓库根目录", REPO, "task/03-reference"), ("task/", TASK, "03-reference")):
        port = free_port()
        proc = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--directory", directory], cwd=str(cwd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            sizes = {}
            for _ in range(50):
                try:
                    sizes["/"] = fetch(port, "/")
                    break
                except Exception:
                    time.sleep(0.1)
            if "/" not in sizes:
                checks.append((f"README 的本地服务命令（{label}）返回 200", False, "服务没有起来"))
                continue
            for path in ("/index.html", "/src/scene.js", "/src/scene-data.js", "/vendor/three.min.js"):
                sizes[path] = fetch(port, path)
            ok = all(status == 200 and size > 0 for status, size in sizes.values())
            checks.append((f"README 的本地服务命令（{label}）返回 200", ok, "；".join(f"{p} {s}（{n} 字节）" for p, (s, n) in sizes.items())))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    for label, cwd, path in (("仓库根目录", REPO, "task/04-rubric/check.py"), ("task/", TASK, "04-rubric/check.py")):
        proc = subprocess.run([sys.executable, path, "--help"], cwd=str(cwd), capture_output=True)
        checks.append((f"README 的判定命令（{label}）能执行", proc.returncode == 0 and b"usage" in proc.stdout.lower(), f"退出码 {proc.returncode}"))
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "repo"
        shutil.copytree(REPO, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        targets = ["02-inputs/atoms.csv", "02-inputs/bonds.csv", "02-inputs/参考图-布局.svg", "03-reference/src/scene-data.js"]
        before = {t: (copy / "task" / t).read_bytes() for t in targets}
        for label, cwd, path in (("仓库根目录", copy, "task/tools/gen_data.py"), ("task/", copy / "task", "tools/gen_data.py")):
            proc = subprocess.run([sys.executable, path], cwd=str(cwd), capture_output=True)
            same = all((copy / "task" / t).read_bytes() == before[t] for t in targets)
            checks.append((f"README 的数据重新生成命令（{label}）能执行且不改文件", proc.returncode == 0 and same, f"退出码 {proc.returncode}，文件{'未变' if same else '变了'}"))
    return checks


def c_f1_boot_and_offline(run):
    g = run.group("F1", "启动、零外链与说明文档")
    for label, boot in (("file://", run.file_boot), ("本地服务", run.main.get("boot"))):
        if boot is None:
            g.fails.append(f"{label}：没有启动记录")
            continue
        snap = boot["snap"]
        r = snap["renderer"]
        g.expect(not r["contextLost"] and bool(r["glVersion"]), f"{label} WebGL 上下文可用", f"lost={r['contextLost']} version={r['glVersion']}")
        g.expect(not boot["console_errors"], f"{label} 无控制台 error", f"{boot['console_errors'][:2]}")
        g.expect(not boot["page_errors"], f"{label} 无 pageerror", f"{boot['page_errors'][:2]}")
        g.expect(not boot["failed"], f"{label} 无失败请求", f"{boot['failed'][:2]}")
        g.expect(not boot["external"], f"{label} 无外部网络请求", f"{boot['external'][:2]}")
        real = [u for u in boot["requests"] if not u.startswith(("data:", "blob:", "about:"))]
        g.expect(len(real) == 4, f"{label} 只请求页面与三个脚本", f"{len(real)} 个请求")
    readme = run.readme
    for kw in ("双击 `index.html`", "零构建", *README_COMMANDS):
        g.expect(kw in readme, f"README 写了「{kw}」", "缺少")
    # 按 README 的字面把命令各执行一遍
    cmd_ok = 0
    cmd_total = 0
    for label, ok, detail in run_documented_commands():
        cmd_total += 1
        cmd_ok += 1 if ok else 0
        g.expect(ok, label, detail)
    fb = run.file_boot["snap"]["renderer"] if run.file_boot and "snap" in run.file_boot else None
    soft = "是" if fb and "SwiftShader" in fb["glRenderer"] else "否"
    g.note(f"file:// 与本地服务各启动 1 次，WebGL 可用、软渲染 SwiftShader {soft}；控制台 error 0；外部请求 0；README 的命令按字面执行 {cmd_ok}/{cmd_total} 通过")


def mesh_kind(snap, kind):
    return [m for m in snap["meshes"] if m["geometry"] == kind]


def lit_atoms(snap):
    """自发光颜色是强调色 #E11D48 的原子球。"""
    return [m["name"] for m in snap["meshes"] if hex_close(m["material"]["emissive"], "#E11D48")]


def c_f2_ball_and_stick(run):
    g = run.group("F2", "球棍模型与数据一致")
    snap = run.main.get("snap0")
    if snap is None:
        g.fails.append("没有场景快照")
        return
    spheres = mesh_kind(snap, "SphereGeometry")
    cylinders = mesh_kind(snap, "CylinderGeometry")
    others = [m for m in snap["meshes"] if m["geometry"] not in ("SphereGeometry", "CylinderGeometry")]
    g.expect(len(spheres) == len(run.atoms) == 9, "原子球数", f"{len(spheres)} 个（CSV {len(run.atoms)} 行）")
    g.expect(len(cylinders) == len(run.bonds) == 8, "键柱数", f"{len(cylinders)} 个（CSV {len(run.bonds)} 行）")
    g.expect(len(others) == 1 and others[0]["material"]["type"] == "ShadowMaterial", "场景里只有原子、键与一块地面", f"{[(m['geometry'], m['material']['type']) for m in others]}")
    table = run.element_table
    g.expect(set(table) == {"C", "H", "O"}, "需求原文 R1 元素表", f"{sorted(table)}")
    by_name = {m["name"]: m for m in spheres}
    max_pos = 0.0
    color_bad = []
    radius_bad = []
    for a in run.atoms:
        m = by_name.get(a["id"])
        if m is None:
            g.fails.append(f"缺少原子 {a['id']}")
            continue
        max_pos = max(max_pos, max(abs(m["position"][i] - (a["x"], a["y"], a["z"])[i]) for i in range(3)))
        el = table[a["element"]]
        if not hex_close(m["material"]["color"], el["color"]):
            color_bad.append(f"{a['id']} {m['material']['color']} ≠ {el['color']}")
        r = m["params"]["radius"] * m["scale"][0]
        if abs(r - el["radius_nm"]) > 1e-9 or m["scale"] != [1.0, 1.0, 1.0]:
            radius_bad.append(f"{a['id']} {r}")
    g.expect(max_pos <= 1e-6, "原子坐标等于 CSV", f"最大偏差 {max_pos:.2e} nm")
    g.expect(not color_bad, "原子颜色等于 R1 元素表", f"{color_bad[:3]}")
    g.expect(not radius_bad, "原子半径等于 R1 元素表", f"{radius_bad[:3]}")
    # 键
    bond_by_pair = {frozenset((b["a"], b["b"])): b for b in run.bonds}
    seen = set()
    end_bad = []
    seg_bad = []
    color_ring_bad = []
    max_ring_diff = 0
    for m in cylinders:
        pair = frozenset((m["userData"].get("atomA"), m["userData"].get("atomB")))
        b = bond_by_pair.get(pair)
        if b is None:
            end_bad.append(f"{m['name']} 不在 bonds.csv 里")
            continue
        seen.add(pair)
        a3 = (run.atoms_by_id[b["a"]]["x"], run.atoms_by_id[b["a"]]["y"], run.atoms_by_id[b["a"]]["z"])
        b3 = (run.atoms_by_id[b["b"]]["x"], run.atoms_by_id[b["b"]]["y"], run.atoms_by_id[b["b"]]["z"])
        ra = table[run.atoms_by_id[b["a"]]["element"]]["radius_nm"]
        rb = table[run.atoms_by_id[b["b"]]["element"]]["radius_nm"]
        d_top = v_norm(v_sub(m["top"], a3))
        d_bottom = v_norm(v_sub(m["bottom"], b3))
        if not (d_top < ra and d_bottom < rb):
            end_bad.append(f"{m['name']} 柱顶距 {b['a']} {d_top:.4f} / 柱底距 {b['b']} {d_bottom:.4f}")
        mid = tuple((a3[i] + b3[i]) / 2 for i in range(3))
        if v_norm(v_sub(m["position"], mid)) > 1e-6:
            seg_bad.append(f"{m['name']} 中点不在两原子连线中点")
        axis = v_unit(v_sub(m["top"], m["bottom"]))
        if abs(abs(v_dot(axis, v_unit(v_sub(b3, a3)))) - 1.0) > 1e-6:
            seg_bad.append(f"{m['name']} 轴线不沿键方向")
        if m["params"].get("heightSegments") != 2:
            seg_bad.append(f"{m['name']} heightSegments = {m['params'].get('heightSegments')}")
        if not m["hasColorAttribute"] or not m["material"]["vertexColors"]:
            color_ring_bad.append(f"{m['name']} 没有顶点色")
            continue
        ca = [srgb_to_linear(v) for v in parse_hex(table[run.atoms_by_id[b["a"]]["element"]]["color"])[:3]]
        cb = [srgb_to_linear(v) for v in parse_hex(table[run.atoms_by_id[b["b"]]["element"]]["color"])[:3]]
        cm = [(ca[i] + cb[i]) / 2 for i in range(3)]
        for ring, want in (("top", ca), ("mid", cm), ("bottom", cb)):
            got = m["ring_" + ring][:3]
            for i in range(3):
                diff = abs(linear_to_srgb(got[i]) - linear_to_srgb(want[i]))
                max_ring_diff = max(max_ring_diff, diff)
                if diff > 1.5:
                    color_ring_bad.append(f"{m['name']} {ring} 圈颜色通道差 {diff:.1f}")
    g.expect(len(seen) == len(run.bonds), "键柱与 bonds.csv 一一对应", f"对应 {len(seen)}/{len(run.bonds)}")
    g.expect(not end_bad, "键柱两端落在对应原子球内", f"{end_bad[:3]}")
    g.expect(not seg_bad, "键柱几何", f"{seg_bad[:3]}")
    g.expect(not color_ring_bad, "顶点色从 atom_a 渐变到 atom_b", f"{color_ring_bad[:3]}")
    g.note(f"原子球 {len(spheres)}、键柱 {len(cylinders)}；坐标最大偏差 {max_pos:.1e} nm；键柱端点 {len(seen)}/8 落在对应原子球内；heightSegments 均为 2；柱顶/中/底三圈颜色与元素色最大通道差 {max_ring_diff:.1f}")


def c_f3_material_and_light(run):
    g = run.group("F3", "材质与灯光")
    snap = run.main.get("snap0")
    if snap is None:
        g.fails.append("没有场景快照")
        return
    spec = run.spec
    lights = snap["lights"]
    hemis = [l for l in lights if l["type"] == "HemisphereLight"]
    suns = [l for l in lights if l["type"] == "DirectionalLight"]
    g.expect(len(lights) == 2 and len(hemis) == 1 and len(suns) == 1, "只有一盏半球光和一盏平行光", f"{[l['type'] for l in lights]}")
    if hemis and suns:
        h, s = hemis[0], suns[0]
        g.expect(hex_close(h["color"], spec["light.hemi.sky"]) and hex_close(h["groundColor"], spec["light.hemi.ground"]), "半球光颜色", f"{h['color']} / {h['groundColor']}")
        g.expect(abs(h["intensity"] - float(spec["light.hemi.intensity"])) < 1e-9, "半球光强度", f"{h['intensity']}")
        g.expect(hex_close(s["color"], spec["light.sun.color"]), "主光颜色", f"{s['color']}")
        g.expect(abs(s["intensity"] - float(spec["light.sun.intensity"])) < 1e-9, "主光强度", f"{s['intensity']}")
        want = tuple(float(v) for v in spec["light.sun.position"].strip("()").split(","))
        g.expect(max(abs(s["position"][i] - want[i]) for i in range(3)) < 1e-9, "主光位置", f"{s['position']}")
        g.expect(s["castShadow"] and s["shadowMapSize"] == [int(spec["shadow.map-size"])] * 2, "阴影贴图", f"{s['shadowMapSize']}")
    r = snap["renderer"]
    g.expect(r["toneMapping"] == r["ACES"], "色调映射 ACESFilmic", f"{r['toneMapping']}")
    g.expect(abs(r["exposure"] - float(spec["renderer.exposure"])) < 1e-9, "曝光", f"{r['exposure']}")
    g.expect(r["outputEncoding"] == r["SRGB"] and r["legacyMode"] is False, "输出编码 sRGB（非 legacy 颜色管线）", f"encoding={r['outputEncoding']} legacy={r['legacyMode']}")
    g.expect(r["shadowMapEnabled"] and r["shadowMapType"] == r["PCFSoft"], "阴影 PCFSoft", f"{r['shadowMapType']}")
    g.expect(r["pixelRatio"] <= float(spec["renderer.pixel-ratio-max"]) + 1e-9, "像素比上限", f"{r['pixelRatio']}")
    env = snap["environment"]
    g.expect(env is not None and env["mapping"] == r["CubeUV"], "scene.environment 是 PMREM 贴图", f"{env}")
    for kind, key in (("SphereGeometry", "material.atom"), ("CylinderGeometry", "material.bond")):
        mats = [m["material"] for m in mesh_kind(snap, kind)]
        g.expect(all(m["type"] == "MeshPhysicalMaterial" for m in mats), f"{kind} 用 MeshPhysicalMaterial", f"{sorted(set(m['type'] for m in mats))}")
        cc = float(spec[key + ".clearcoat"])
        ro = float(spec[key + ".roughness"])
        g.expect(all(abs(m["clearcoat"] - cc) < 1e-9 for m in mats), f"{kind} clearcoat = {cc}", f"{sorted(set(m['clearcoat'] for m in mats))}")
        g.expect(all(abs(m["roughness"] - ro) < 1e-9 for m in mats), f"{kind} roughness = {ro}", f"{sorted(set(m['roughness'] for m in mats))}")
        g.expect(all(0.6 <= m["clearcoat"] <= 0.9 and 0.25 <= m["roughness"] <= 0.4 for m in mats), f"{kind} clearcoat 0.6–0.9、roughness 0.25–0.4", "超出范围")
    ground = [m for m in snap["meshes"] if m["material"]["type"] == "ShadowMaterial"]
    g.expect(len(ground) == 1 and ground[0]["receiveShadow"] and abs(ground[0]["material"]["opacity"] - float(spec["ground.opacity"])) < 1e-9, "地面是只接阴影的 ShadowMaterial", f"{ground}")
    shadow_size = suns[0]["shadowMapSize"][0] if suns else "?"
    env_text = f"environment 为 CubeUV 贴图 {env['width']}×{env['height']}" if env else "environment 缺失"
    g.note(
        f"灯 {len(lights)} 盏（半球光 {len(hemis)}、平行光 {len(suns)}）；"
        f"原子 clearcoat {float(spec['material.atom.clearcoat']):.2f} / roughness {float(spec['material.atom.roughness']):.2f}，"
        f"键 {float(spec['material.bond.clearcoat']):.2f} / {float(spec['material.bond.roughness']):.2f}；"
        f"ACESFilmic 曝光 {r['exposure']:.2f}；PCFSoft {shadow_size}；像素比 {r['pixelRatio']:g}；{env_text}"
    )


def c_f4_orbit_camera(run):
    g = run.group("F4", "轨道相机")
    m = run.main
    if not m or "snap0" not in m or "rects" not in m:
        g.fails.append(f"没有相机读数（{m.get('errors') if m else run.errors.get('main', '流程没有跑')}）")
        return
    mol = run.svg.get("molecule")
    if not mol:
        g.fails.append("参考图里没有机位声明")
        return
    svg_az, svg_el, svg_fov, svg_dist = float(mol["data-az"]), float(mol["data-el"]), float(mol["data-fov"]), float(mol["data-dist"])
    cam0 = Cam(m["snap0"]["camera"], m["rects"]["canvas"])
    az0, el0, d0 = cam0.angles(run.target)
    g.expect(abs(az0 - svg_az) <= 0.01 and abs(el0 - svg_el) <= 0.01, "默认方位角与俯仰角等于参考图", f"{az0:.3f}° / {el0:.3f}°，参考图 {svg_az}° / {svg_el}°")
    g.expect(abs(d0 - svg_dist) <= 1e-3 and abs(cam0.fov - svg_fov) <= 1e-6, "默认距离与视场角等于参考图", f"{d0:.4f} nm / {cam0.fov}°，参考图 {svg_dist} nm / {svg_fov}°")
    off = v_sub(run.target, cam0.pos)
    along = v_dot(off, cam0.fwd)
    miss = v_norm(v_sub(off, tuple(cam0.fwd[i] * along for i in range(3))))
    g.expect(miss <= 1e-6, "相机朝向指向目标点", f"视线偏离 {miss:.2e} nm")
    # 拖拽：从一个原子球心开始，向右拖 180 px
    if "drag" not in m or "wheel" not in m:
        g.fails.append(f"拖拽或滚轮步骤没有完成：{m.get('errors')}")
        return
    az1, el1, d1 = m["drag"]["angles"]
    d_az = wrap180(az1 - az0)
    want_az = -math.degrees(DRAG_PX * float(run.spec["orbit.rotate"]))
    g.expect(abs(d_az - want_az) <= 0.5, "拖拽后方位角按 0.008 rad/px 变化", f"变化 {d_az:.2f}°，期望 {want_az:.2f}°")
    g.expect(abs(el1 - el0) <= 0.01 and abs(d1 - d0) <= 1e-9, "水平拖拽不改变俯仰角与距离", f"俯仰 {el1:.3f}° 距离 {d1:.6f}")
    g.expect(m["drag"]["selected"] == "—", "拖拽不触发点选", f"面板显示 {m['drag']['selected']}")
    # 滚轮
    az2, el2, d2 = m["wheel"]["angles"]
    want_d = d1 * math.exp(WHEEL_DELTA * float(run.spec["orbit.zoom"]))
    g.expect(abs(d2 - want_d) / want_d <= 0.005, "滚轮后距离按 e^(0.0012 × delta) 变化", f"{d1:.4f} → {d2:.4f}，期望 {want_d:.4f}")
    g.expect(abs(az2 - az1) <= 0.01 and abs(el2 - el1) <= 0.01, "滚轮不改变方位角与俯仰角", f"方位 {az2:.3f}° 俯仰 {el2:.3f}°")
    cam2 = Cam(m["wheel"]["snap"]["camera"], m["rects"]["canvas"])
    off2 = v_sub(run.target, cam2.pos)
    along2 = v_dot(off2, cam2.fwd)
    miss2 = v_norm(v_sub(off2, tuple(cam2.fwd[i] * along2 for i in range(3))))
    g.expect(miss2 <= 1e-6, "滚轮后相机仍指向目标点", f"视线偏离 {miss2:.2e} nm")
    vp = run.vp.get((1280, 720))
    if vp and "error" not in vp and "diff_drag" in vp:
        g.expect(vp["diff_drag"] >= CHANGE_MIN and vp["diff_wheel"] >= CHANGE_MIN, "拖拽与滚轮后画布像素变化 ≥ 5%", f"拖拽 {vp['diff_drag'] * 100:.1f}% / 滚轮 {vp['diff_wheel'] * 100:.1f}%")
    else:
        g.fails.append(f"没有 1280×720 的像素差读数（{(vp or {}).get('error', run.errors.get('viewport', '流程没有跑'))}）")
    g.note(f"默认机位 方位 {az0:.2f}° / 俯仰 {el0:.2f}° / 距离 {d0:.4f} nm；拖拽 {DRAG_PX}px 后方位 {d_az:+.2f}°；滚轮 {WHEEL_DELTA:+d} 后距离 ×{d2 / d1:.4f}；视线偏离目标点 {max(miss, miss2):.1e} nm")


def c_f5_pick_and_panel(run):
    g = run.group("F5", "点选原子、面板与图例")
    m = run.main
    needed = ("select", "empty", "select2", "bond_click", "keys")
    if not m or any(k not in m for k in needed):
        g.fails.append(f"点选流程没有跑完：{m.get('errors') if m else run.errors.get('main', '流程没有跑')}")
        return
    sel = m["select"]
    atom = run.atoms_by_id.get(sel["atom"])
    if atom is None:
        g.fails.append("没有可点击的原子")
        return
    panel = sel["panel"]
    g.expect(panel["id"] == atom["id"], "面板编号等于 atoms.csv 对应行", f"面板 {panel['id']}，CSV {atom['id']}")
    g.expect(panel["element"].split(" · ")[0] == atom["element"], "面板元素等于 atoms.csv 对应行", f"面板 {panel['element']}，CSV {atom['element']}")
    g.expect((panel["x"], panel["y"], panel["z"]) == atom["text"], "面板坐标等于 atoms.csv 对应行", f"面板 {(panel['x'], panel['y'], panel['z'])}，CSV {atom['text']}")
    want_bonds = [b for b in run.bonds if b["a"] == atom["id"] or b["b"] == atom["id"]]
    got = [c for c in panel["bonds"] if c != "—"]
    g.expect(len(got) == len(want_bonds), "面板列出的键等于 bonds.csv 相关行", f"面板 {got}，CSV {[(b['a'], b['b']) for b in want_bonds]}")
    max_dev = 0.0
    for cell, b in zip(got, want_bonds):
        pair, _, length = cell.partition(" ")
        g.expect(pair.replace("–", "-") == f"{b['a']}-{b['b']}", "键的两端等于 bonds.csv", f"{cell} / {b['a']}-{b['b']}")
        a3 = run.atoms_by_id[b["a"]]
        b3 = run.atoms_by_id[b["b"]]
        recomputed = v_norm((a3["x"] - b3["x"], a3["y"] - b3["y"], a3["z"] - b3["z"]))
        dev = abs(float(length) - recomputed)
        max_dev = max(max_dev, dev)
        g.expect(dev < 0.001, "面板键长与 atoms.csv 重算距离偏差 < 0.001 nm", f"{cell} 偏差 {dev:.5f}")
        g.expect(abs(float(length) - b["length"]) < 1e-9, "面板键长等于 bonds.csv", f"{cell} / {b['text']}")
    lit = lit_atoms(sel["snap"])
    g.expect(lit == [atom["id"]], "恰好被点原子材质的自发光是强调色", f"{lit}")
    g.expect(sel["reticle"]["opacity"] == "1", "选中环可见", f"opacity = {sel['reticle']['opacity']}")
    g.expect(abs(sel["dist"] - sel["dist_before"] * float(run.spec["orbit.focus-zoom"])) <= 1e-6, "点选后镜头推近到 0.8 倍距离", f"{sel['dist_before']:.4f} → {sel['dist']:.4f}")
    g.expect(panel["atoms"] == str(len(run.atoms)) and panel["bondsCount"] == str(len(run.bonds)), "副标题的原子数、键数等于两份 CSV 的行数", f"页面 {panel['atoms']} / {panel['bondsCount']}，CSV {len(run.atoms)} / {len(run.bonds)}")
    empty = m["empty"]
    g.expect(all(empty["panel"][k] == "—" for k in ("element", "id", "x", "y", "z")) and all(c == "—" for c in empty["panel"]["bonds"]), "点空白后面板回到空态", f"{empty['panel']}")
    g.expect(not lit_atoms(empty["snap"]), "点空白后没有原子带强调色自发光", "仍有")
    g.expect(abs(empty["dist"] - sel["dist_before"]) <= 1e-6, "取消选中后镜头拉回", f"{empty['dist']:.4f} / {sel['dist_before']:.4f}")
    sel2 = m["select2"]
    atom2 = run.atoms_by_id.get(sel2["atom"])
    if atom2 is None or atom2["id"] == atom["id"]:
        g.fails.append("没有第二个可点击的原子")
    else:
        g.expect(sel2["panel"]["id"] == atom2["id"], "取消后再点另一个原子，面板切到新原子", f"面板 {sel2['panel']['id']}，CSV {atom2['id']}")
        g.expect(lit_atoms(sel2["snap"]) == [atom2["id"]], "再点后只有新原子带强调色自发光", f"{lit_atoms(sel2['snap'])}")
        g.expect(abs(sel2["dist"] - sel2["dist_before"] * float(run.spec["orbit.focus-zoom"])) <= 1e-6, "取消后再点，镜头再次推近到 0.8 倍距离", f"{sel2['dist_before']:.4f} → {sel2['dist']:.4f}")
    bond = m["bond_click"]
    if bond is None:
        g.fails.append("没有找到可点击的键柱位置")
    else:
        g.expect(bond["panel"]["id"] == "—" and not lit_atoms(bond["snap"]), "点键柱不选中原子", f"点了 {bond['name']}，面板 {bond['panel']['id']}")
    keys = m["keys"]
    order = [a["id"] for a in run.atoms]
    g.expect(keys["first"] == order[0] and keys["second"] == order[1], "→ 键依次切换原子", f"{keys['first']} → {keys['second']}")
    g.expect(keys["after_esc"] == "—", "Esc 取消选中", f"{keys['after_esc']}")
    g.expect(keys["left_from_none"] == order[-1], "没有选中时按 ← 到最后一个原子", f"{keys['left_from_none']}，应为 {order[-1]}")
    g.expect(keys["wrap_right"] == order[0], "最后一个原子按 → 回到第一个", f"{keys['wrap_right']}，应为 {order[0]}")
    g.expect(keys["wrap_left"] == order[-1], "第一个原子按 ← 回到最后一个", f"{keys['wrap_left']}，应为 {order[-1]}")
    g.expect(keys["after_esc2"] == "—", "再按 Esc 取消选中", f"{keys['after_esc2']}")
    col = m.get("legend", [])
    counts = {}
    for a in run.atoms:
        counts[a["element"]] = counts.get(a["element"], 0) + 1
    ok = len(col) == 3 and all(item["symbol"] == item["element"] and item["count"] == "×" + str(counts[item["element"]]) for item in col)
    g.expect(ok, "图例三项，符号与计数等于 CSV", f"{[(i['symbol'], i['count']) for i in col]}")
    second = sel2["atom"]
    g.note(f"点击 {atom['id']} → 面板 {panel['element']} / {panel['id']} / ({panel['x']}, {panel['y']}, {panel['z']})，键 {len(got)} 根、键长偏差最大 {max_dev:.5f} nm；副标题 {panel['atoms']} 原子 / {panel['bondsCount']} 键；取消后再点 {second} 再次推近到 {sel2['dist']:.4f} nm；点空白、点键柱{'（' + bond['name'] + '）' if bond else ''}均不选中；← → 回绕 {keys['left_from_none']} → {keys['wrap_right']} → {keys['wrap_left']}；图例 {[(i['symbol'], i['count']) for i in col]}")


# ==========================================================================
# 判据 Q1–Q3
# ==========================================================================
def c_q1_bond_length_and_data(run):
    g = run.group("Q1", "键长与数据可再生")
    max_dev = 0.0
    for b in run.bonds:
        a3 = run.atoms_by_id[b["a"]]
        b3 = run.atoms_by_id[b["b"]]
        d = v_norm((a3["x"] - b3["x"], a3["y"] - b3["y"], a3["z"] - b3["z"]))
        max_dev = max(max_dev, abs(d - b["length"]))
    g.expect(max_dev < 0.001, "键长偏差 < 0.001 nm", f"最大 {max_dev:.6f}")
    sd = run.scene_data
    g.expect(len(sd["atoms"]) == len(run.atoms) and all(abs(sd["atoms"][i]["x"] - a["x"]) < 1e-12 and abs(sd["atoms"][i]["y"] - a["y"]) < 1e-12 and abs(sd["atoms"][i]["z"] - a["z"]) < 1e-12 and sd["atoms"][i]["id"] == a["id"] and sd["atoms"][i]["element"] == a["element"] for i, a in enumerate(run.atoms)), "scene-data.js 原子等于 atoms.csv", "不一致")
    g.expect(len(sd["bonds"]) == len(run.bonds) and all(sd["bonds"][i]["a"] == b["a"] and sd["bonds"][i]["b"] == b["b"] and abs(sd["bonds"][i]["length_nm"] - b["length"]) < 1e-12 for i, b in enumerate(run.bonds)), "scene-data.js 键等于 bonds.csv", "不一致")
    table = run.element_table
    g.expect(all(sd["elements"].get(sym) and sd["elements"][sym]["color"].upper() == el["color"] and abs(sd["elements"][sym]["radius_nm"] - el["radius_nm"]) < 1e-12 and sd["elements"][sym]["name"] == el["name"] for sym, el in table.items()), "scene-data.js 元素表等于需求原文 R1", "不一致")
    # 重跑生成脚本，逐字节比对
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run([sys.executable, str(TASK / "tools" / "gen_data.py"), "--out", tmp], capture_output=True, text=True, encoding="utf-8", errors="replace")
        g.expect(proc.returncode == 0, "gen_data.py 可执行", f"退出码 {proc.returncode}：{proc.stderr.strip()[:120]}")
        same = 0
        for rel in ("02-inputs/atoms.csv", "02-inputs/bonds.csv", "02-inputs/参考图-布局.svg", "03-reference/src/scene-data.js"):
            a = (TASK / rel).read_bytes()
            b = (Path(tmp) / rel).read_bytes() if (Path(tmp) / rel).exists() else b""
            if a == b:
                same += 1
        g.expect(same == 4, "重跑输出与仓库逐字节相同", f"{same}/4")
    # 参考图里的分子投影
    svg = run.svg
    mol = svg.get("molecule")
    if not mol:
        g.fails.append("参考图里没有 molecule 组")
    else:
        az, el, fov, dist = float(mol["data-az"]), float(mol["data-el"]), float(mol["data-fov"]), float(mol["data-dist"])
        scale = float(mol["data-scale"])
        cx, cy = float(mol["data-cx"]), float(mol["data-cy"])
        tgt = tuple(float(v) for v in mol["data-target"].split(","))
        stage_h = svg["rects"]["stage"][3]
        want_scale = (stage_h / 2.0) / (math.tan(math.radians(fov / 2.0)) * dist)
        g.expect(abs(scale - want_scale) <= 0.01, "参考图比例尺", f"{scale} / {want_scale:.3f}")
        g.expect(max(abs(tgt[i] - run.target[i]) for i in range(3)) <= 1e-4, "参考图目标点等于数据算出的目标点", f"{tgt} / {run.target}")
        a_r, e_r = math.radians(az), math.radians(el)
        right = (math.cos(a_r), 0.0, -math.sin(a_r))
        up = (-math.sin(a_r) * math.sin(e_r), math.cos(e_r), -math.cos(a_r) * math.sin(e_r))
        centers = {}
        max_px = 0.0
        ok_atoms = len(svg["atoms"]) == len(run.atoms)
        for item in svg["atoms"]:
            a = run.atoms_by_id.get(item["data-atom"])
            if a is None or item["data-element"] != a["element"]:
                ok_atoms = False
                continue
            d = v_sub((a["x"], a["y"], a["z"]), tgt)
            px = cx + v_dot(d, right) * scale
            py = cy - v_dot(d, up) * scale
            centers[a["id"]] = (px, py)
            max_px = max(max_px, math.hypot(px - float(item["cx"]), py - float(item["cy"])))
            if abs(float(item["r"]) - run.radii[a["element"]] * scale) > 0.01:
                ok_atoms = False
            if item["fill"].upper() != run.element_table[a["element"]]["color"]:
                ok_atoms = False
        g.expect(ok_atoms, "参考图 9 个原子圆：编号、位置、半径、颜色", "不一致")
        g.expect(max_px <= 0.75, "参考图原子投影偏差 ≤ 0.75 px", f"{max_px:.3f} px")
        ok_bonds = len(svg["bonds"]) == len(run.bonds)
        for item in svg["bonds"]:
            a_id, b_id = item["bond"].split("-")
            if a_id not in centers or b_id not in centers or not any(b["a"] == a_id and b["b"] == b_id for b in run.bonds):
                ok_bonds = False
                continue
            if len(item["halves"]) != 2:
                ok_bonds = False
                continue
            mid = tuple((centers[a_id][i] + centers[b_id][i]) / 2 for i in range(2))
            for half in item["halves"]:
                first = half["data-half"] == "a"
                start = (float(half["x1"]), float(half["y1"]))
                stop = (float(half["x2"]), float(half["y2"]))
                start_want = centers[a_id] if first else mid
                stop_want = mid if first else centers[b_id]
                if math.hypot(start[0] - start_want[0], start[1] - start_want[1]) > 0.75 or math.hypot(stop[0] - stop_want[0], stop[1] - stop_want[1]) > 0.75:
                    ok_bonds = False
        g.expect(ok_bonds, "参考图 8 根键线：两端与原子圆心一致", "不一致")
        g.expect(sorted(l[0] for l in svg["labels"]) == sorted(a["id"] for a in run.atoms) and all(l[1] == l[0] for l in svg["labels"]), "参考图原子标注", f"{svg['labels']}")
        g.note(f"键长最大偏差 {max_dev:.5f} nm；scene-data.js 与 CSV 一致；重跑 gen_data.py 4/4 个文件逐字节相同；参考图 9 圆 8 键，投影最大偏差 {max_px:.3f} px")


def c_q2_typography(run):
    g = run.group("Q2", "版式规范")
    spec = run.spec
    want = {
        "title": ("font.page-title", "line-height.page-title"),
        "panel": ("font.panel-title", "line-height.panel-title"),
        "body": ("font.body", "line-height.body"),
        "aux": ("font.aux", "line-height.aux"),
    }
    ratio = float(spec["ink-height.min-ratio"])
    notes = []

    def length(key, u):
        """规范里的长度：带 u 的按 u 换算，带 px 的是绝对像素。"""
        v = spec[key]
        return parse_u(v) * (u if v.endswith("u") else 1.0)

    for (vw, vh), res in vp_results(run, g):
        tag = f"{vw}×{vh}"
        u = max(0.5, min(vw, vh) / 1080.0)
        typo = res["typo"]
        sizes = []
        inks = []
        floors = []
        for key, (fk, lk) in want.items():
            t = typo[key]
            if t is None:
                g.fails.append(f"{tag} 找不到 {key} 元素")
                continue
            fs = parse_u(spec[fk]) * u
            lh = float(spec[lk])
            g.expect(abs(t["fontSize"] - fs) <= 0.02, f"{tag} {key} 字号 = {spec[fk]}", f"{t['fontSize']:.3f}px，期望 {fs:.3f}px")
            g.expect(abs(t["lineHeight"] - lh) <= 0.002, f"{tag} {key} 行高 = {lh}", f"{t['lineHeight']:.4f}")
            g.expect(not t["scaled"], f"{tag} {key} 祖先链上没有缩放变换", "有 transform/zoom")
            ink = res["ink"][key]
            floor = fs * ratio
            g.expect(ink >= 0.98 * floor, f"{tag} {key} 墨迹高 ≥ 规范的 0.98 倍", f"实测 {ink}px，规范下限 {floor:.1f}px")
            sizes.append(f"{t['fontSize']:.2f}")
            inks.append(str(ink))
            floors.append(f"{floor:.1f}")
        g.expect(abs(typo["ring"] - length("line.ring", u)) <= 0.02, f"{tag} 选中环线宽 = {spec['line.ring']}", f"{typo['ring']:.3f}px")
        g.expect(abs(typo["divider"] - length("line.divider", u)) <= 0.02, f"{tag} 分隔线线宽 = {spec['line.divider']}", f"{typo['divider']:.3f}px")
        g.expect(abs(typo["swatchBorder"] - length("line.divider", u)) <= 0.02, f"{tag} 色块描边线宽 = {spec['line.divider']}", f"{typo['swatchBorder']:.3f}px")
        g.expect(all(abs(v - length("space.page-pad", u)) <= 0.02 for v in typo["pagePad"]), f"{tag} 页面外边距 = {spec['space.page-pad']}", f"{typo['pagePad']}")
        g.expect(abs(typo["columnGap"] - length("space.column-gap", u)) <= 0.02 and abs(typo["rowGap"] - length("space.column-gap", u)) <= 0.02, f"{tag} 栏间距 = {spec['space.column-gap']}", f"{typo['columnGap']:.3f} / {typo['rowGap']:.3f}px")
        g.expect(abs(res["rects"]["card"][2] - length("space.card-width", u)) <= 0.02, f"{tag} 信息卡宽 = {spec['space.card-width']}", f"{res['rects']['card'][2]:.3f}px")
        g.expect(all(abs(v - length("space.card-pad", u)) <= 0.02 for v in typo["cardPad"]), f"{tag} 卡片内边距 = {spec['space.card-pad']}", f"{typo['cardPad']}")
        g.expect(abs(typo["blockGap"] - length("space.block-gap", u)) <= 0.02, f"{tag} 块间距 = {spec['space.block-gap']}", f"{typo['blockGap']:.3f}px")
        notes.append(f"{tag} 字号 {'/'.join(sizes)} px，墨迹高 {'/'.join(inks)} px（下限 {'/'.join(floors)}）")
    lo, hi = (float(v.strip().replace("ms", "")) for v in spec["motion.duration"].split("–"))
    trans = run.main.get("transitions", [])
    g.expect(len(trans) >= 3, "页面有 UI 过渡", f"只有 {len(trans)} 条")
    bad_dur = [t for t in trans if not (lo / 1000.0 - 1e-9 <= t["duration"] <= hi / 1000.0 + 1e-9)]
    g.expect(not bad_dur, f"过渡时长在 {spec['motion.duration']}", f"{[(t['what'], t['duration']) for t in bad_dur][:3]}")
    bad_ease = [t for t in trans if "linear" in t["easing"]]
    g.expect(not bad_ease, "过渡缓动没有 linear", f"{[(t['what'], t['easing']) for t in bad_ease][:3]}")
    g.expect(all(t["easing"] == spec["motion.easing"] for t in trans), f"过渡缓动 = {spec['motion.easing']}", f"{sorted(set(t['easing'] for t in trans))}")
    vp720 = run.vp.get((1280, 720))
    style_text = vp720["colors"]["styleText"] if vp720 and "colors" in vp720 else ""
    g.expect(not re.search(r"(?:transition|animation)[^;{}]*\blinear\b", style_text), "样式表里没有 linear 过渡", "样式表里出现了 linear")
    # 镜头过渡：用假时钟逐帧推进，每帧读真实相机到目标点的距离
    tw = run.main.get("tween")
    if tw is None:
        g.fails.append("没有镜头过渡采样")
    else:
        focus_ms = float(spec["orbit.focus-ms"])
        g.expect(abs(tw["focus_ms"] - focus_ms) < 1e-9, f"镜头过渡时长参数 = {focus_ms:.0f} ms", f"{tw['focus_ms']}")
        frames = [(t, p) for t, p in tw["frames"] if t is not None]
        g.expect(len(frames) >= 17, "逐帧读到镜头过渡", f"只有 {len(frames)} 帧")
        if frames:
            errs = [abs(p - (1.0 - (1.0 - min(1.0, max(0.0, t / focus_ms))) ** 3)) for t, p in frames]
            max_err = max(errs)
            g.expect(max_err <= 1e-6, "镜头过渡是三次缓出（逐帧比对）", f"与三次缓出曲线最大偏差 {max_err:.2e}")
            pending = [t for t, p in frames if p < 1.0 - 1e-12]
            done = [t for t, p in frames if p >= 1.0 - 1e-12]
            g.expect(bool(pending) and bool(done) and max(pending) < focus_ms <= min(done), f"镜头过渡在 {focus_ms:.0f} ms 到位", f"最后未到位的帧 {max(pending) if pending else None} ms，首个到位的帧 {min(done) if done else None} ms")
            g.expect(abs(frames[-1][1] - 1.0) <= 1e-12, "过渡终点距离 = 0.8 倍", f"进度 {frames[-1][1]:.6f}")
            mid = min(frames, key=lambda f: abs(f[0] - focus_ms / 2))
            trans_note = f"过渡 {len(trans)} 条" + (f"（{min(t['duration'] for t in trans) * 1000:.0f}–{max(t['duration'] for t in trans) * 1000:.0f} ms，{spec['motion.easing']}）" if trans else "")
            done_note = f"{min(done):.0f} ms 到位" if done else "没有到位"
            notes.append(f"{trans_note}；镜头过渡 {focus_ms:.0f} ms：t={mid[0]:.0f} ms 进度 {mid[1] * 100:.2f}%，{done_note}，与三次缓出最大偏差 {max_err:.1e}")
    g.note("；".join(notes))


def c_q3_limits_and_viewports(run):
    g = run.group("Q3", "相机限位与视口量化")
    m = run.main
    if not m or "limits" not in m or "reset" not in m:
        g.fails.append(f"限位或复位步骤没有跑完：{m.get('errors') if m else run.errors.get('main', '流程没有跑')}")
        return
    lim = run.scene_data["camera"]
    el_min, el_max = lim["elevation_min_deg"], lim["elevation_max_deg"]
    d_min, d_max = lim["distance_min_nm"], lim["distance_max_nm"]
    L = m["limits"]
    g.expect(abs(L["el_top"] - el_max) <= 0.01 and L["el_top_stable"], "俯仰上限", f"{L['el_top']:.3f}°（上限 {el_max}°），到极限后继续拖拽{'不变' if L['el_top_stable'] else '仍在变'}")
    g.expect(abs(L["el_bottom"] - el_min) <= 0.01 and L["el_bottom_stable"], "俯仰下限", f"{L['el_bottom']:.3f}°（下限 {el_min}°），到极限后继续拖拽{'不变' if L['el_bottom_stable'] else '仍在变'}")
    g.expect(abs(L["dist_far"] - d_max) <= 1e-6 and L["dist_far_stable"], "距离上限", f"{L['dist_far']:.4f} nm（上限 {d_max}），到极限后继续滚动{'不变' if L['dist_far_stable'] else '仍在变'}")
    g.expect(abs(L["dist_near"] - d_min) <= 1e-6 and L["dist_near_stable"], "距离下限", f"{L['dist_near']:.4f} nm（下限 {d_min}），到极限后继续滚动{'不变' if L['dist_near_stable'] else '仍在变'}")
    g.expect(L["limit_diff_px"] == 0, "到极限后继续拖拽截图逐像素不变", f"{L['limit_diff_px']} 个像素不同")
    g.expect(L["near_outside"] >= 1, "距离到下限 0.65 nm 时分子超出舞台边界", f"{L['near_outside']} 个原子的投影中心在舞台外")
    rs = m["reset"]

    def is_default(r):
        return abs(r["az"] - lim["azimuth_deg"]) <= 0.01 and abs(r["el"] - lim["elevation_deg"]) <= 0.01 and abs(r["dist"] - lim["distance_nm"]) <= 1e-6

    def show(r):
        return f"方位 {r['az']:.3f}° 俯仰 {r['el']:.3f}° 距离 {r['dist']:.6f}"

    g.expect(not is_default(rs["button_before"]) and rs["button_before_panel"] != "—", "点「复位视角」前相机不在默认机位且有选中", f"{show(rs['button_before'])}，面板 {rs['button_before_panel']}")
    g.expect(is_default(rs["button"]) and rs["button_panel"] == "—", "点「复位视角」后相机回到默认机位且没有选中", f"{show(rs['button'])}，面板 {rs['button_panel']}")
    g.expect(not is_default(rs["dblclick_before"]), "双击前相机不在默认机位", f"{show(rs['dblclick_before'])}")
    g.expect(is_default(rs["dblclick"]) and rs["dblclick_panel"] == "—", "双击舞台后相机回到默认机位且没有选中", f"{show(rs['dblclick'])}，面板 {rs['dblclick_panel']}")
    for (vw, vh), res in vp_results(run, g):
        r = res["rects"]
        snap = res["snap0"]["renderer"]
        want_pr = min(r["dpr"], float(run.spec["renderer.pixel-ratio-max"]))
        g.expect(abs(snap["pixelRatio"] - want_pr) <= 1e-9, f"{vw}×{vh} 像素比 = min(DPR, 2)", f"{snap['pixelRatio']} / {want_pr}")
        g.expect(snap["canvasWidth"] == math.floor(r["canvas"][2] * snap["pixelRatio"] + 1e-6) and snap["canvasHeight"] == math.floor(r["canvas"][3] * snap["pixelRatio"] + 1e-6), f"{vw}×{vh} 画布后备缓冲 = CSS 尺寸 × 像素比", f"{snap['canvasWidth']}×{snap['canvasHeight']} / CSS {r['canvas'][2]:.2f}×{r['canvas'][3]:.2f}")
        g.expect(r["scrollWidth"] <= r["clientWidth"] and all(rect_inside(r[k], vw, vh) for k in ("card", "stage", "legend")), f"{vw}×{vh} 无横向滚动且三块都在首屏内", f"scrollWidth {r['scrollWidth']}")
    hi = m.get("dpr2")
    if hi is None:
        g.fails.append("没有 2 倍像素比的读数")
    else:
        g.expect(abs(hi["pixelRatio"] - 2.0) <= 1e-9, "DPR 2 时像素比 = 2", f"{hi['pixelRatio']}")
        g.expect(hi["canvasWidth"] == math.floor(hi["css"][2] * 2 + 1e-6) and hi["canvasHeight"] == math.floor(hi["css"][3] * 2 + 1e-6), "DPR 2 时画布后备缓冲翻倍", f"{hi['canvasWidth']}×{hi['canvasHeight']} / CSS {hi['css'][2]:.2f}×{hi['css'][3]:.2f}")
    big = m.get("vp1080")
    if big is None:
        g.fails.append("没有 1920×1080 的读数")
    else:
        want = expected_rects(run.svg["rects"], 1920, 1080)
        dev = max(max(abs(want[k][i] - big["rects"][k][i]) for i in range(4)) for k in ("card", "stage", "legend"))
        g.expect(big["rects"]["scrollWidth"] <= big["rects"]["clientWidth"] and dev <= 1.5, "1920×1080 无横向滚动且矩形符合版式规范", f"scrollWidth {big['rects']['scrollWidth']}，偏差 {dev:.2f}px")
    dpr_note = f"像素比 1（DPR 1）与 {hi['pixelRatio']:g}（DPR 2）" if hi else "没有 2 倍像素比的读数"
    g.note(f"俯仰停在 {L['el_top']:.2f}° / {L['el_bottom']:.2f}°，距离停在 {L['dist_far']:.4f} / {L['dist_near']:.4f} nm，到极限后相机与画布缓冲变化 {L['limit_diff_px']} px；最近距离处 {L['near_outside']} 个原子投影中心在舞台外；按钮与双击复位都回到默认机位；{dpr_note}")


CRITERIA = [
    ("V1", "版面与文字几何", c_v1_layout_and_text),
    ("V2", "画面非空且交互可见", c_v2_frame_and_motion),
    ("V3", "配色纪律与图例", c_v3_palette_and_legend),
    ("F1", "启动、零外链与说明文档", c_f1_boot_and_offline),
    ("F2", "球棍模型与数据一致", c_f2_ball_and_stick),
    ("F3", "材质与灯光", c_f3_material_and_light),
    ("F4", "轨道相机", c_f4_orbit_camera),
    ("F5", "点选原子、面板与图例", c_f5_pick_and_panel),
    ("Q1", "键长与数据可再生", c_q1_bond_length_and_data),
    ("Q2", "版式规范", c_q2_typography),
    ("Q3", "相机限位与视口量化", c_q3_limits_and_viewports),
]
PREFLIGHT = [
    ("P1", "四部分齐全", p1_four_parts),
    ("P2", "文件清单与仓库卫生", p2_manifest),
    ("P3", "需求与判据双向覆盖", p3_coverage),
    ("P4", "来源与授权", p4_licenses),
    ("P5", "选题一致", p5_topic),
]


# ==========================================================================
# 浏览器流程
# ==========================================================================
def run_viewport(browser, base_url, vw, vh, run, shots_dir):
    res = {"vw": vw, "vh": vh}
    ctx = browser.new_context(viewport={"width": vw, "height": vh}, device_scale_factor=1, reduced_motion="no-preference")
    page = ctx.new_page()
    try:
        open_page(page, base_url + "index.html")
        res["snap0"] = snapshot(page)
        res["rects"] = page.evaluate(RECTS_JS)
        res["texts_default"] = page.evaluate(TEXT_BOXES_JS)
        res["colors"] = page.evaluate(COLORS_JS)
        res["typo"] = page.evaluate(TYPO_JS)
        res["contrast_default"] = page.evaluate(CONTRAST_JS)
        rects = res["rects"]
        canvas_rect = rects["canvas"]
        full0, img0 = shot_page(page, canvas_rect)
        res["std_default"] = luma_std(img0)
        res["blue_purple"] = blue_purple_share(img0)
        typo = res["typo"]
        res["ink"] = {
            "title": ink_height(img0, typo["title"]["union"]),
            "panel": ink_height(img0, typo["panel"]["union"]),
            "aux": ink_height(img0, typo["aux"]["union"]),
        }
        # 画布像素的判据读页面最近一次渲染的缓冲（不经合成器）：默认状态隔 300 ms 读两次
        buf0 = probe_buf(page)
        n_idle = page.evaluate(PROBE_RENDERS_JS)
        page.wait_for_timeout(300)
        buf0b = probe_buf(page)
        res["idle_renders"] = page.evaluate(PROBE_RENDERS_JS) - n_idle
        res["determinism_px"] = exact_diff_pixels(buf0, buf0b)
        # 每个原子球投影中心的 7×7 像素中位数：渲染出来的原子主色（缓冲自下而上）
        cam0 = Cam(res["snap0"]["camera"], canvas_rect)
        tones = {}
        bw, bh = buf0[0], buf0[1]
        for name, center, _radius in run.spheres:
            sp = cam0.sphere_px(center, 1.0)
            if sp is not None:
                bx = int(round((sp[0] - canvas_rect[0]) / canvas_rect[2] * bw))
                by = bh - 1 - int(round((sp[1] - canvas_rect[1]) / canvas_rect[3] * bh))
                tones[name] = block_median(buf0, bx, by)
        res["atom_tones"] = tones
        if shots_dir:
            (shots_dir / f"{vw}x{vh}-1-default.png").write_bytes(full0)

        cx = rects["canvas"][0] + rects["canvas"][2] / 2.0
        cy = rects["canvas"][1] + rects["canvas"][3] / 2.0
        # 拖拽后
        n0 = page.evaluate(PROBE_RENDERS_JS)
        drag(page, cx, cy, cx + DRAG_PX, cy)
        res["renders_drag"] = page.evaluate(PROBE_RENDERS_JS) - n0
        idle(page)
        res["snap_drag"] = snapshot(page)
        buf1 = probe_buf(page)
        res["diff_drag"] = diff_share(buf0, buf1)
        full1, _img1 = shot_page(page, canvas_rect)
        if shots_dir:
            (shots_dir / f"{vw}x{vh}-2-drag.png").write_bytes(full1)
        # 滚轮后
        n1 = page.evaluate(PROBE_RENDERS_JS)
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, WHEEL_DELTA)
        res["renders_wheel"] = page.evaluate(PROBE_RENDERS_JS) - n1
        idle(page)
        res["snap_wheel"] = snapshot(page)
        buf2 = probe_buf(page)
        res["diff_wheel"] = diff_share(buf1, buf2)
        full2, _img2 = shot_page(page, canvas_rect)
        if shots_dir:
            (shots_dir / f"{vw}x{vh}-3-wheel.png").write_bytes(full2)
        # 选中原子后
        cam = Cam(res["snap_wheel"]["camera"], rects["canvas"])
        choice = choose_atom(cam, run.spheres)
        if choice is None:
            raise RuntimeError("没有找到可点击的原子")
        n2 = page.evaluate(PROBE_RENDERS_JS)
        page.mouse.click(choice[1], choice[2])
        idle(page)
        res["renders_select"] = page.evaluate(PROBE_RENDERS_JS) - n2
        res["select"] = {"atom": choice[0], "panel": page.evaluate(PANEL_JS)}
        buf3 = probe_buf(page)
        res["diff_select"] = diff_share(buf2, buf3)
        full3, img3 = shot_page(page, canvas_rect)
        res["std_selected"] = luma_std(img3)
        res["texts_selected"] = page.evaluate(TEXT_BOXES_JS)
        res["contrast_selected"] = page.evaluate(CONTRAST_JS)
        typo3 = page.evaluate(TYPO_JS)
        res["ink"]["body"] = ink_height(img3, typo3["body"]["union"])
        if shots_dir:
            (shots_dir / f"{vw}x{vh}-4-select.png").write_bytes(full3)
    except WebGLUnavailable:
        ctx.close()
        raise
    except Exception as exc:
        res["error"] = f"{exc.__class__.__name__}: {exc}"
    finally:
        ctx.close()
    return res


CAMERA_POS_JS = "() => { const e = window.__MOLECULE__.camera.matrixWorld.elements; return [e[12], e[13], e[14]]; }"

RAF_MANUAL_JS = r"""() => {
  // 把 requestAnimationFrame 换成手动推进：回调先存着，由判定脚本按 16 ms 一帧、带着精确的帧时间戳调用。
  window.__raf = [];
  window.requestAnimationFrame = (cb) => { window.__raf.push(cb); return window.__raf.length; };
  return true;
}"""

RAF_STEP_JS = "(ts) => { const cbs = window.__raf.splice(0); for (const cb of cbs) cb(ts); return cbs.length; }"


def run_tween_probe(browser, base_url, run):
    """逐帧推进镜头过渡：每帧给回调一个精确的帧时间戳（暂停的假时钟 + 16 ms），再读真实相机位置。"""
    ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=1)
    page = ctx.new_page()
    page.clock.install(time="2026-01-01T00:00:00Z")
    page.goto(base_url + "index.html", wait_until="load")
    page.wait_for_function("window.__MOLECULE__ !== undefined", timeout=30000, polling=100)
    if not page.evaluate("!!window.__MOLECULE__"):
        raise WebGLUnavailable("页面无法创建 WebGL 上下文")
    page.clock.pause_at("2026-01-01T00:01:00Z")
    rects = page.evaluate(RECTS_JS)
    snap = snapshot(page)
    cam = Cam(snap["camera"], rects["canvas"])
    choice = choose_atom(cam, run.spheres)
    if choice is None:
        raise RuntimeError("没有找到可点击的原子")
    d0 = cam.angles(run.target)[2]
    d_end = d0 * float(run.spec["orbit.focus-zoom"])
    page.evaluate(RAF_MANUAL_JS)
    page.mouse.click(choice[1], choice[2])
    t0 = page.evaluate("() => window.performance.now()")
    frames = []
    for i in range(1, 21):
        page.evaluate(RAF_STEP_JS, t0 + 16 * i)
        x, y, z = page.evaluate(CAMERA_POS_JS)
        dist = v_norm(v_sub((x, y, z), run.target))
        frames.append((16.0 * i, (d0 - dist) / (d0 - d_end)))
    ctx.close()
    return {"focus_ms": snap["motion"]["focusMs"], "frames": frames, "d0": d0, "d_end": d_end}


def run_main(browser, base_url, run):
    out = {"errors": []}

    def block(label, fn):
        """跑一个步骤；出错就记下来，后面的步骤与判据照常跑。"""
        try:
            return fn()
        except WebGLUnavailable:
            raise
        except Exception as exc:
            out["errors"].append(f"{label}：{exc.__class__.__name__}: {exc}")
            return None

    ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=1, reduced_motion="no-preference")
    page = ctx.new_page()
    watch = Watcher(page, base_url)
    open_page(page, base_url + "index.html")
    snap0 = snapshot(page)
    rects = page.evaluate(RECTS_JS)
    out["boot"] = {"snap": snap0, "console_errors": watch.console_errors, "page_errors": watch.page_errors, "failed": watch.failed, "external": watch.external, "requests": list(watch.requests)}
    out["snap0"] = snap0
    out["rects"] = rects
    out["legend"] = page.evaluate(COLORS_JS)["legend"]
    out["transitions"] = page.evaluate(TRANSITIONS_JS)
    canvas_rect = rects["canvas"]
    button = rects["button"]
    clip = int_rect(canvas_rect)
    cx = canvas_rect[0] + canvas_rect[2] / 2.0
    cy = canvas_rect[1] + canvas_rect[3] / 2.0

    def angles(snap):
        return Cam(snap["camera"], canvas_rect).angles(run.target)

    def camera():
        return Cam(snapshot(page)["camera"], canvas_rect)

    def click_button():
        page.mouse.click(button[0] + button[2] / 2.0, button[1] + button[3] / 2.0)
        idle(page)

    # F4：从一个原子球心开始向右拖 180 px，再滚轮
    def step_f4():
        choice = choose_atom(Cam(snap0["camera"], canvas_rect), run.spheres)
        if choice is None:
            raise RuntimeError("没有找到可点击的原子")
        drag(page, choice[1], choice[2], choice[1] + DRAG_PX, choice[2])
        idle(page)
        snap1 = snapshot(page)
        res = {"drag": {"angles": angles(snap1), "selected": page.evaluate(PANEL_JS)["id"]}}
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, WHEEL_DELTA)
        idle(page)
        snap2 = snapshot(page)
        res["wheel"] = {"angles": angles(snap2), "snap": snap2}
        return res

    got = block("拖拽与滚轮", step_f4)
    if got:
        out["drag"], out["wheel"] = got["drag"], got["wheel"]

    # Q3：限位
    def step_limits():
        limits = {}
        for _ in range(4):
            drag(page, cx, cy - 120, cx, cy + 120, steps=6)
        idle(page)
        a = angles(snapshot(page))
        buf_a = probe_buf(page)
        for _ in range(2):
            drag(page, cx, cy - 120, cx, cy + 120, steps=6)
        idle(page)
        b = angles(snapshot(page))
        buf_b = probe_buf(page)
        limits["el_top"] = b[1]
        limits["el_top_stable"] = abs(b[1] - a[1]) < 1e-9 and abs(b[2] - a[2]) < 1e-9
        limits["limit_diff_px"] = exact_diff_pixels(buf_a, buf_b)
        for _ in range(6):
            drag(page, cx, cy + 120, cx, cy - 120, steps=6)
        idle(page)
        c = angles(snapshot(page))
        for _ in range(2):
            drag(page, cx, cy + 120, cx, cy - 120, steps=6)
        idle(page)
        d = angles(snapshot(page))
        limits["el_bottom"] = d[1]
        limits["el_bottom_stable"] = abs(d[1] - c[1]) < 1e-9 and abs(d[2] - c[2]) < 1e-9
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, 3000)
        idle(page)
        e = angles(snapshot(page))
        page.mouse.wheel(0, 1000)
        idle(page)
        f = angles(snapshot(page))
        limits["dist_far"] = f[2]
        limits["dist_far_stable"] = abs(f[2] - e[2]) < 1e-12
        page.mouse.wheel(0, -5000)
        idle(page)
        h = angles(snapshot(page))
        page.mouse.wheel(0, -1500)
        idle(page)
        i = angles(snapshot(page))
        limits["dist_near"] = i[2]
        limits["dist_near_stable"] = abs(i[2] - h[2]) < 1e-12
        # 最近距离处有多少个原子的投影中心落在舞台外
        cam_near = camera()
        outside = 0
        for _n, center, _r in run.spheres:
            pr = cam_near.project(center)
            if pr is None or not (canvas_rect[0] <= pr[0] <= canvas_rect[0] + canvas_rect[2] and canvas_rect[1] <= pr[1] <= canvas_rect[1] + canvas_rect[3]):
                outside += 1
        limits["near_outside"] = outside
        return limits

    got = block("限位", step_limits)
    if got:
        out["limits"] = got

    # Q3：复位——点「复位视角」按钮，再双击舞台
    def step_reset():
        res = {}
        drag(page, cx, cy, cx + 120, cy + 40, steps=6)
        idle(page)
        choice = choose_atom(camera(), run.spheres)
        if choice is None:
            raise RuntimeError("没有找到可点击的原子")
        page.mouse.click(choice[1], choice[2])
        idle(page)
        res["button_before"] = dict(zip(("az", "el", "dist"), angles(snapshot(page))))
        res["button_before_panel"] = page.evaluate(PANEL_JS)["id"]
        click_button()
        res["button"] = dict(zip(("az", "el", "dist"), angles(snapshot(page))))
        res["button_panel"] = page.evaluate(PANEL_JS)["id"]
        drag(page, cx, cy, cx - 140, cy - 30, steps=6)
        idle(page)
        empty = choose_empty_point(camera(), run.spheres, button)
        if empty is None:
            raise RuntimeError("没有找到空白位置")
        res["dblclick_before"] = dict(zip(("az", "el", "dist"), angles(snapshot(page))))
        page.mouse.dblclick(empty[0], empty[1])
        idle(page)
        res["dblclick"] = dict(zip(("az", "el", "dist"), angles(snapshot(page))))
        res["dblclick_panel"] = page.evaluate(PANEL_JS)["id"]
        return res

    got = block("复位", step_reset)
    if got:
        out["reset"] = got

    # F5：点选、取消、再点另一个、点键柱、键盘
    def step_f5():
        res = {}
        want = run.scene_data["camera"]
        az, el, dist = camera().angles(run.target)
        if abs(az - want["azimuth_deg"]) > 0.01 or abs(el - want["elevation_deg"]) > 0.01 or abs(dist - want["distance_nm"]) > 1e-6:
            click_button()
        cam_r = camera()
        dist_before = cam_r.angles(run.target)[2]
        choice = choose_atom(cam_r, run.spheres)
        if choice is None:
            raise RuntimeError("没有找到可点击的原子")
        page.mouse.click(choice[1], choice[2])
        idle(page)
        snap_sel = snapshot(page)
        res["select"] = {"atom": choice[0], "panel": page.evaluate(PANEL_JS), "snap": snap_sel, "reticle": page.evaluate(COLORS_JS)["reticle"], "dist_before": dist_before, "dist": Cam(snap_sel["camera"], canvas_rect).angles(run.target)[2]}
        # 点空白取消
        empty2 = choose_empty_point(Cam(snap_sel["camera"], canvas_rect), run.spheres, button)
        if empty2 is None:
            raise RuntimeError("没有找到空白位置")
        page.mouse.click(empty2[0], empty2[1])
        idle(page)
        snap_e = snapshot(page)
        res["empty"] = {"panel": page.evaluate(PANEL_JS), "snap": snap_e, "dist": Cam(snap_e["camera"], canvas_rect).angles(run.target)[2]}
        # 再点另一个原子
        others = tuple(n for n in ("O1", "H6", "H1", "C1", "C2", "H2", "H3", "H4", "H5") if n != choice[0])
        choice2 = choose_atom(Cam(snap_e["camera"], canvas_rect), run.spheres, prefer=others)
        if choice2 is None or choice2[0] == choice[0]:
            raise RuntimeError("没有找到第二个可点击的原子")
        page.mouse.click(choice2[1], choice2[2])
        idle(page)
        snap_s2 = snapshot(page)
        res["select2"] = {"atom": choice2[0], "panel": page.evaluate(PANEL_JS), "snap": snap_s2, "dist_before": dist_before, "dist": Cam(snap_s2["camera"], canvas_rect).angles(run.target)[2]}
        empty3 = choose_empty_point(Cam(snap_s2["camera"], canvas_rect), run.spheres, button)
        if empty3 is None:
            raise RuntimeError("没有找到空白位置")
        page.mouse.click(empty3[0], empty3[1])
        idle(page)
        # 点键柱
        snap_e2 = snapshot(page)
        bond_pt = choose_bond_point(Cam(snap_e2["camera"], canvas_rect), run.spheres, run.atoms_by_id, run.bonds, run.radii)
        if bond_pt is not None:
            page.mouse.click(bond_pt[1], bond_pt[2])
            idle(page)
            res["bond_click"] = {"name": bond_pt[0], "panel": page.evaluate(PANEL_JS), "snap": snapshot(page)}
        else:
            res["bond_click"] = None
        # 键盘：→ → Esc，← → ← Esc（回绕）
        keys = {}
        for name, key in (("first", "ArrowRight"), ("second", "ArrowRight"), ("after_esc", "Escape"), ("left_from_none", "ArrowLeft"), ("wrap_right", "ArrowRight"), ("wrap_left", "ArrowLeft"), ("after_esc2", "Escape")):
            page.keyboard.press(key)
            idle(page)
            keys[name] = page.evaluate(PANEL_JS)["id"]
        res["keys"] = keys
        return res

    got = block("点选与键盘", step_f5)
    if got:
        out.update(got)
    ctx.close()

    # DPR 2
    ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=2, reduced_motion="no-preference")
    page = ctx.new_page()
    open_page(page, base_url + "index.html")
    r2 = page.evaluate(RECTS_JS)
    s2 = snapshot(page)
    out["dpr2"] = {"pixelRatio": s2["renderer"]["pixelRatio"], "canvasWidth": s2["renderer"]["canvasWidth"], "canvasHeight": s2["renderer"]["canvasHeight"], "css": r2["canvas"]}
    ctx.close()

    # 1920×1080
    ctx = browser.new_context(viewport={"width": 1920, "height": 1080}, device_scale_factor=1, reduced_motion="no-preference")
    page = ctx.new_page()
    open_page(page, base_url + "index.html")
    out["vp1080"] = {"rects": page.evaluate(RECTS_JS)}
    ctx.close()
    return out


# ==========================================================================
# 主流程
# ==========================================================================
def print_group(g):
    status = "PASS" if g.ok else "FAIL"
    line = f"{g.id} {status} {g.title}"
    if g.notes:
        line += " —— 实测：" + "；".join(g.notes)
    print(line)
    for f in g.fails:
        print(f"      ✗ {f}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="乙醇球棍模型 · 判定脚本")
    parser.add_argument("--shots", type=Path, default=None, help="把两个视口的四个状态截图存到这个目录")
    parser.add_argument("--only", default="", help="只跑这些判据编号（逗号分隔，开发用）")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except Exception:
        pass
    only = {s.strip().upper() for s in args.only.split(",") if s.strip()}
    want = lambda *ids: (not only) or any(i in only for i in ids)

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        print(f"SKIP: 缺少 Playwright（{exc.__class__.__name__}）。安装：pip install playwright && playwright install chromium")
        return 2

    inputs = load_inputs()
    run = Run(inputs)
    shots_dir = args.shots
    if shots_dir is not None:
        shots_dir.mkdir(parents=True, exist_ok=True)

    print("乙醇球棍模型 · 判定（python 04-rubric/check.py）")
    need_vp = want("V1", "V2", "V3", "Q2", "F4")
    need_main = want("F1", "F2", "F3", "F4", "F5", "Q2", "Q3")
    need_file = want("F1", "P4", "P5")

    with sync_playwright() as p:
        browser = launch_browser(p)
        if browser is None:
            print("SKIP: 无法启动无头 Chromium（先执行 playwright install chromium）")
            return 2
        class Server(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(REF), **kw)

            def log_message(self, *a):
                pass

        server = Server(("127.0.0.1", 0), Handler)
        base_url = f"http://127.0.0.1:{server.server_address[1]}/"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if need_file:
                try:
                    ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=1, reduced_motion="no-preference")
                    page = ctx.new_page()
                    watch = Watcher(page, "file://")
                    open_page(page, (REF / "index.html").as_uri())
                    run.file_boot = {"snap": snapshot(page), "title": page.title(), "console_errors": watch.console_errors, "page_errors": watch.page_errors, "failed": watch.failed, "external": watch.external, "requests": list(watch.requests)}
                    ctx.close()
                except WebGLUnavailable:
                    raise
                except Exception as exc:
                    run.errors["file_boot"] = f"{exc.__class__.__name__}: {exc}"
            if need_main:
                try:
                    run.main = run_main(browser, base_url, run)
                except WebGLUnavailable:
                    raise
                except Exception as exc:
                    run.errors["main"] = f"{exc.__class__.__name__}: {exc}"
                    run.main = {"errors": [run.errors["main"]]}
            if need_vp:
                for vw, vh in VIEWPORTS:
                    try:
                        run.vp[(vw, vh)] = run_viewport(browser, base_url, vw, vh, run, shots_dir)
                    except WebGLUnavailable:
                        raise
                    except Exception as exc:
                        run.errors["viewport"] = f"{exc.__class__.__name__}: {exc}"
                        run.vp[(vw, vh)] = {"error": run.errors["viewport"]}
            if want("Q2"):
                try:
                    run.main["tween"] = run_tween_probe(browser, base_url, run)
                except WebGLUnavailable:
                    raise
                except Exception as exc:
                    run.errors["tween"] = f"{exc.__class__.__name__}: {exc}"
        except WebGLUnavailable as exc:
            print(f"SKIP: {exc}（无头 Chromium 的 WebGL 不可用）")
            return 2
        finally:
            server.shutdown()
            browser.close()

    def evaluate(cid, title, fn):
        """跑一条判据；断言里出了异常就记成这条判据 FAIL，其余判据照常跑。"""
        g = run.group(cid, title)
        if run.missing and not cid.startswith("P"):
            g.fails.append(f"输入文件缺失或读不了：{run.missing}")
            return g
        try:
            fn(run)
        except Exception as exc:
            g.fails.append(f"断言执行出错：{exc.__class__.__name__}: {exc}")
        return g

    for cid, title, fn in PREFLIGHT:
        if want(cid):
            evaluate(cid, title, fn)
    for cid, title, fn in CRITERIA:
        if want(cid):
            evaluate(cid, title, fn)

    print("[交付包]")
    p_ok = 0
    for cid, _title, _fn in PREFLIGHT:
        if cid in run.groups:
            print_group(run.groups[cid])
            p_ok += 1 if run.groups[cid].ok else 0
    v_ok = v_n = 0
    for section, prefix in (("视觉", "V"), ("功能", "F"), ("定量", "Q")):
        print(f"[{section}]")
        for cid, _title, _fn in CRITERIA:
            if cid.startswith(prefix) and cid in run.groups:
                print_group(run.groups[cid])
                v_n += 1
                v_ok += 1 if run.groups[cid].ok else 0
    print(f"合计：判据 {v_ok}/{v_n} 条达标；交付包 {p_ok}/{len(run.groups) - v_n} 项通过")
    for key, message in run.errors.items():
        print(f"流程出错：{key}：{message}")
    ok = all(g.ok for g in run.groups.values())
    print("RESULT: PASS" if ok else "RESULT: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
