#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""乙醇（C2H5OH）球棍模型的数据生成脚本。

用法（在 `task/` 目录下执行）：

    python tools/gen_data.py              # 写入 task/02-inputs 与 task/03-reference/src/scene-data.js

在仓库根目录下执行时，路径前面加 `task/`：

    python task/tools/gen_data.py

两种写法写出的文件相同。`--out DIR` 写到 DIR 下的同名相对路径（check.py 用它做逐字节比对）。

输出四个文件：

    02-inputs/atoms.csv              9 行：atom_id,element,x_nm,y_nm,z_nm
    02-inputs/bonds.csv              8 行：atom_a,atom_b,length_nm
    02-inputs/参考图-布局.svg         1280×720 基准的布局参考图（含分子正投影）
    03-reference/src/scene-data.js    页面直接加载的数据（window.SCENE_DATA）

坐标由内坐标（键长、键角、二面角）换算，参数取教科书上的理想化值：
四面体角取 109.47°，C–O–H 取 108.5°，取代基取交叉式（60°/180°）。
这些是理想化参数，不是任何实验测定结构，也不是第三方结构库的数据。

脚本是确定性的：同一份参数每次写出的四个文件逐字节相同。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

# --------------------------------------------------------------------------
# 内坐标参数（单位 nm / 度）
# --------------------------------------------------------------------------
R_CC = 0.153  # C–C 键长
R_CO = 0.143  # C–O 键长
R_CH = 0.109  # C–H 键长
R_OH = 0.096  # O–H 键长
TETRA = 109.47  # 四面体角
ANGLE_COH = 108.5  # C–O–H 键角

# 原子表：(atom_id, element, 键连原子, 键长, 键角参考, 键角, 二面角参考, 二面角)
# 前三个原子按 Z 矩阵惯例摆放：C1 在原点，C2 沿 +x，O1 在 xy 平面内。
Z_MATRIX = [
    ("C1", "C", None, None, None, None, None, None),
    ("C2", "C", "C1", R_CC, None, None, None, None),
    ("O1", "O", "C2", R_CO, "C1", TETRA, None, None),
    ("H1", "H", "C1", R_CH, "C2", TETRA, "O1", 180.0),
    ("H2", "H", "C1", R_CH, "C2", TETRA, "O1", 60.0),
    ("H3", "H", "C1", R_CH, "C2", TETRA, "O1", -60.0),
    ("H4", "H", "C2", R_CH, "C1", TETRA, "H3", 180.0),
    ("H5", "H", "C2", R_CH, "C1", TETRA, "H3", 60.0),
    ("H6", "H", "O1", R_OH, "C2", ANGLE_COH, "C1", 180.0),
]

# 键表：(atom_a, atom_b)
BONDS = [
    ("C1", "C2"),
    ("C2", "O1"),
    ("C1", "H1"),
    ("C1", "H2"),
    ("C1", "H3"),
    ("C2", "H4"),
    ("C2", "H5"),
    ("O1", "H6"),
]

# 元素显示表：CPK 惯例的颜色与球棍模型的显示半径（图例顺序即此顺序）
ELEMENTS = [
    ("C", "碳", "#2B2D33", 0.036),
    ("H", "氢", "#FFFFFF", 0.024),
    ("O", "氧", "#E1251B", 0.034),
]

# 默认机位与限位（场景单位即 nm）。默认机位取方位 36°、俯角 26°：
# 这个方向下九个原子在屏幕上的投影两两不重叠（任两球心距 ≥ 1.41 × 半径之和）。
CAMERA = {
    "fov_deg": 20,
    "azimuth_deg": 36,
    "elevation_deg": 26,
    "distance_nm": 1.37,
    "elevation_min_deg": -30,
    "elevation_max_deg": 75,
    "distance_min_nm": 0.65,
    "distance_max_nm": 2.80,
}

# 地面与构图：地面在最低原子球底之下 GROUND_CLEARANCE_NM；
# 相机目标点在质心与「质心正下方的地面点」之间、距质心 TARGET_TO_GROUND_RATIO 处，
# 这样分子与它的地面投影整体居中。
GROUND_CLEARANCE_NM = 0.03
TARGET_TO_GROUND = (1, 3)
CAMERA["ground_clearance_nm"] = GROUND_CLEARANCE_NM
CAMERA["target_to_ground"] = list(TARGET_TO_GROUND)

# 布局（单位 u，u = min(视口宽, 视口高) / 1080 px）。参考图按 1280×720 画。
LAYOUT = {
    "viewport": [1280, 720],
    "pad": 36,
    "gap": 36,
    "card_w": 588,
    "legend_h": 91,
    "radius": 18,
}

# 参考图与页面的配色（与 index.html 的 CSS 变量同名同值）
PALETTE = {
    "paper": "#FBF9F5",
    "paper-2": "#EAE5DC",
    "ink": "#14161C",
    "ink-2": "#5A5E6B",
    "line": "#D8D2C6",
    "stage-1": "#A9A297",
    "stage-2": "#8F887D",
}

BOND_RADIUS_NM = 0.008  # 键柱半径，参考图里按同一比例画


# --------------------------------------------------------------------------
# 向量工具
# --------------------------------------------------------------------------
def sub(a, b):
    return [a[i] - b[i] for i in range(3)]


def add(a, b):
    return [a[i] + b[i] for i in range(3)]


def scale(a, s):
    return [a[i] * s for i in range(3)]


def dot(a, b):
    return sum(a[i] * b[i] for i in range(3))


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def unit(a):
    n = math.sqrt(dot(a, a))
    return [x / n for x in a]


def place(pb, pc, pd, r, angle_deg, dihedral_deg):
    """由内坐标求新原子位置：与 b 相距 r，∠a-b-c = angle_deg，二面角 a-b-c-d = dihedral_deg。"""
    bc = unit(sub(pc, pb))
    n = unit(cross(sub(pb, pd), bc))
    m = cross(n, bc)
    th = math.radians(angle_deg)
    ph = math.radians(dihedral_deg)
    d = [
        math.cos(th) * bc[i] + math.sin(th) * (math.cos(ph) * m[i] - math.sin(ph) * n[i])
        for i in range(3)
    ]
    return add(pb, scale(d, r))


def dihedral(p0, p1, p2, p3):
    """a-b-c-d 的二面角（度，(-180, 180]）。"""
    b0 = sub(p0, p1)
    b1 = unit(sub(p2, p1))
    b2 = sub(p3, p2)
    v = sub(b0, scale(b1, dot(b0, b1)))
    w = sub(b2, scale(b1, dot(b2, b1)))
    return math.degrees(math.atan2(dot(cross(b1, v), w), dot(v, w)))


def angle(p0, p1, p2):
    """∠p0-p1-p2（度）。"""
    u = unit(sub(p0, p1))
    v = unit(sub(p2, p1))
    return math.degrees(math.acos(max(-1.0, min(1.0, dot(u, v)))))


def wrap180(deg):
    return (deg + 180.0) % 360.0 - 180.0


def clean(v):
    """四舍五入到 4 位小数，并把 -0.0 归一成 0.0。"""
    r = round(v, 4)
    return 0.0 if r == 0 else r


# --------------------------------------------------------------------------
# 分子
# --------------------------------------------------------------------------
def build_atoms():
    pos = {}
    order = []
    for atom_id, element, bonded, r, ang_ref, ang, dih_ref, dih in Z_MATRIX:
        if bonded is None:
            p = [0.0, 0.0, 0.0]
        elif ang_ref is None:
            p = [r, 0.0, 0.0]
        elif dih_ref is None:
            # 第三个原子：放在 xy 平面内，与 +x 的夹角为 180° - 键角
            th = math.radians(180.0 - ang)
            p = add(pos[bonded], [r * math.cos(th), r * math.sin(th), 0.0])
        else:
            p = place(pos[bonded], pos[ang_ref], pos[dih_ref], r, ang, dih)
            got = dihedral(p, pos[bonded], pos[ang_ref], pos[dih_ref])
            if abs(wrap180(got - dih)) > 1e-6:
                raise AssertionError(f"{atom_id}: 二面角 {got:.6f} ≠ {dih}")
            got_ang = angle(p, pos[bonded], pos[ang_ref])
            if abs(got_ang - ang) > 1e-6:
                raise AssertionError(f"{atom_id}: 键角 {got_ang:.6f} ≠ {ang}")
        pos[atom_id] = p
        order.append((atom_id, element))
    return order, pos


def distance(a, b):
    return math.sqrt(dot(sub(a, b), sub(a, b)))


def build_molecule():
    order, pos = build_atoms()
    if len(order) != 9 or len(BONDS) != 8:
        raise AssertionError("乙醇应当是 9 个原子、8 根键")
    bonds = []
    for a, b in BONDS:
        d = distance(pos[a], pos[b])
        bonds.append({"a": a, "b": b, "length_nm": clean(d)})
    # 键长与内坐标参数一致（未取整前）
    for atom_id, _element, bonded, r, *_rest in Z_MATRIX:
        if bonded is None:
            continue
        if abs(distance(pos[atom_id], pos[bonded]) - r) > 1e-9:
            raise AssertionError(f"{atom_id}-{bonded}: 键长与参数不符")
    # 交叉式：O1 与 H1 反式，H4 与 H3 反式
    if abs(wrap180(dihedral(pos["H1"], pos["C1"], pos["C2"], pos["O1"]) - 180.0)) > 1e-6:
        raise AssertionError("H1 应与 O1 反式")
    if abs(wrap180(dihedral(pos["H4"], pos["C2"], pos["C1"], pos["H3"]) - 180.0)) > 1e-6:
        raise AssertionError("H4 应与 H3 反式")
    # 每个碳上的六个键角都是四面体角
    for centre in ("C1", "C2"):
        nbrs = [b if a == centre else a for a, b in BONDS if centre in (a, b)]
        for i in range(len(nbrs)):
            for j in range(i + 1, len(nbrs)):
                got = angle(pos[nbrs[i]], pos[centre], pos[nbrs[j]])
                if abs(got - TETRA) > 0.01:
                    raise AssertionError(f"{centre} 上的键角 {nbrs[i]}-{centre}-{nbrs[j]} = {got:.4f}，应为 {TETRA}")
    # 非键原子之间不能靠得太近（交叉式里最近的一对是同一碳上的两个氢，约 0.178 nm）
    ids = [atom_id for atom_id, _ in order]
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            pair = (ids[i], ids[j])
            if pair in BONDS or (pair[1], pair[0]) in BONDS:
                continue
            d = distance(pos[pair[0]], pos[pair[1]])
            if d < 0.15:
                raise AssertionError(f"非键原子 {pair[0]}…{pair[1]} 相距 {d:.4f} nm，太近")
    atoms = []
    for atom_id, element in order:
        x, y, z = pos[atom_id]
        atoms.append({"id": atom_id, "element": element, "x": clean(x), "y": clean(y), "z": clean(z)})
    return atoms, bonds


def centroid(atoms):
    n = len(atoms)
    return [sum(a[k] for a in atoms) / n for k in ("x", "y", "z")]


def element_radius(symbol):
    for sym, _name, _color, radius in ELEMENTS:
        if sym == symbol:
            return radius
    raise KeyError(symbol)


def ground_y(atoms):
    """地面高度：最低的原子球底再往下 GROUND_CLEARANCE_NM。"""
    lowest = min(a["y"] - element_radius(a["element"]) for a in atoms)
    return lowest - GROUND_CLEARANCE_NM


def composition_target(atoms):
    """相机目标点：质心与「质心正下方的地面点」之间、距质心 TARGET_TO_GROUND 处。"""
    c = centroid(atoms)
    gy = ground_y(atoms)
    k = TARGET_TO_GROUND[0] / TARGET_TO_GROUND[1]
    return [c[0], c[1] - (c[1] - gy) * k, c[2]]


# --------------------------------------------------------------------------
# 布局与投影
# --------------------------------------------------------------------------
def layout_px():
    vw, vh = LAYOUT["viewport"]
    u = min(vw, vh) / 1080.0
    pad = LAYOUT["pad"] * u
    gap = LAYOUT["gap"] * u
    card_w = LAYOUT["card_w"] * u
    legend_h = LAYOUT["legend_h"] * u
    card = {"x": pad, "y": pad, "w": card_w, "h": vh - 2 * pad}
    stage = {"x": pad + card_w + gap, "y": pad, "w": vw - 2 * pad - card_w - gap, "h": vh - 2 * pad - gap - legend_h}
    legend = {"x": stage["x"], "y": stage["y"] + stage["h"] + gap, "w": stage["w"], "h": legend_h}
    return {"u": u, "card": card, "stage": stage, "legend": legend, "radius": LAYOUT["radius"] * u}


def project(p, c, az_deg, el_deg, px_per_nm):
    """沿默认机位方向的正投影：返回 (屏幕 x 向右, 屏幕 y 向下)，单位 px。"""
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    d = sub(p, c)
    right = [math.cos(az), 0.0, -math.sin(az)]
    up = [-math.sin(az) * math.sin(el), math.cos(el), -math.cos(az) * math.sin(el)]
    return dot(d, right) * px_per_nm, -dot(d, up) * px_per_nm


def fmt(v, nd=2):
    s = f"{v:.{nd}f}"
    if s.startswith("-") and float(s) == 0:
        s = s[1:]
    return s


# --------------------------------------------------------------------------
# 写文件
# --------------------------------------------------------------------------
def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def atoms_csv(atoms):
    lines = ["atom_id,element,x_nm,y_nm,z_nm"]
    for a in atoms:
        lines.append(f"{a['id']},{a['element']},{a['x']:.4f},{a['y']:.4f},{a['z']:.4f}")
    return "\n".join(lines) + "\n"


def bonds_csv(bonds):
    lines = ["atom_a,atom_b,length_nm"]
    for b in bonds:
        lines.append(f"{b['a']},{b['b']},{b['length_nm']:.4f}")
    return "\n".join(lines) + "\n"


def scene_data_js(atoms, bonds):
    data = {
        "generator": "tools/gen_data.py",
        "molecule": {"name": "乙醇", "formula": "C2H6O", "atom_count": len(atoms), "bond_count": len(bonds)},
        "units": {"length": "nm", "scene_unit": "nm"},
        "elements": {
            sym: {"name": name, "color": color, "radius_nm": radius}
            for sym, name, color, radius in ELEMENTS
        },
        "atoms": atoms,
        "bonds": bonds,
        "camera": CAMERA,
    }
    body = json.dumps(data, ensure_ascii=False, indent=2)
    return (
        "/* 由 tools/gen_data.py 生成，请勿手改。坐标单位 nm，场景单位即 nm。 */\n"
        "window.SCENE_DATA = " + body + ";\n"
    )


def layout_svg(atoms, bonds):
    lay = layout_px()
    vw, vh = LAYOUT["viewport"]
    stage = lay["stage"]
    c = composition_target(atoms)
    az, el = CAMERA["azimuth_deg"], CAMERA["elevation_deg"]
    dist = CAMERA["distance_nm"]
    scale_px = (stage["h"] / 2.0) / (math.tan(math.radians(CAMERA["fov_deg"] / 2.0)) * dist)
    cx = stage["x"] + stage["w"] / 2.0
    cy = stage["y"] + stage["h"] / 2.0
    by_id = {a["id"]: a for a in atoms}
    radius = {sym: r for sym, _n, _c, r in ELEMENTS}
    color = {sym: col for sym, _n, col, _r in ELEMENTS}
    pts = {}
    for a in atoms:
        px, py = project([a["x"], a["y"], a["z"]], c, az, el, scale_px)
        pts[a["id"]] = (cx + px, cy + py)

    out = []
    out.append('<?xml version="1.0" encoding="UTF-8"?>')
    out.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw} {vh}" width="{vw}" height="{vh}" '
        f'font-family="system-ui, \'Microsoft YaHei\', \'PingFang SC\', sans-serif">'
    )
    out.append("  <title>布局参考图 · 乙醇球棍模型</title>")
    out.append(
        "  <desc>1280×720 基准的页面布局：左侧信息卡，右侧舞台与图例条；舞台内是默认机位下分子的正投影。"
        "由 tools/gen_data.py 生成。</desc>"
    )
    out.append(f'  <rect id="page" x="0" y="0" width="{vw}" height="{vh}" fill="{PALETTE["paper-2"]}"/>')
    r = fmt(lay["radius"])
    for key in ("card", "stage", "legend"):
        box = lay[key]
        fill = PALETTE["stage-1"] if key == "stage" else PALETTE["paper"]
        out.append(
            f'  <rect id="{key}" data-role="{key}" x="{fmt(box["x"])}" y="{fmt(box["y"])}" '
            f'width="{fmt(box["w"])}" height="{fmt(box["h"])}" rx="{r}" fill="{fill}" '
            f'stroke="{PALETTE["line"]}" stroke-width="1"/>'
        )
    # 信息卡里的三块
    card = lay["card"]
    inner_x = card["x"] + 24
    inner_w = card["w"] - 48
    blocks = [("标题块", 24, 85), ("选中原子面板", 133, 345), ("操作提示", 502, 64)]
    for label, y, h in blocks:
        out.append(
            f'  <rect x="{fmt(inner_x)}" y="{fmt(card["y"] + y)}" width="{fmt(inner_w)}" height="{fmt(h)}" '
            f'rx="6" fill="none" stroke="{PALETTE["line"]}" stroke-width="1" stroke-dasharray="4 4"/>'
        )
        out.append(
            f'  <text x="{fmt(inner_x + 10)}" y="{fmt(card["y"] + y + 26)}" font-size="16" '
            f'fill="{PALETTE["ink-2"]}">{label}</text>'
        )
    # 图例条里的三项
    lg = lay["legend"]
    out.append(
        f'  <text x="{fmt(lg["x"] + 20)}" y="{fmt(lg["y"] + lg["h"] / 2 + 6)}" font-size="20" '
        f'fill="{PALETTE["ink"]}">元素图例</text>'
    )
    counts = {}
    for a in atoms:
        counts[a["element"]] = counts.get(a["element"], 0) + 1
    lx = lg["x"] + 150
    for sym, name, col, rad in ELEMENTS:
        out.append(
            f'  <circle cx="{fmt(lx)}" cy="{fmt(lg["y"] + lg["h"] / 2)}" r="11" fill="{col}" '
            f'stroke="{PALETTE["line"]}" stroke-width="1"/>'
        )
        out.append(
            f'  <text x="{fmt(lx + 20)}" y="{fmt(lg["y"] + lg["h"] / 2 + 6)}" font-size="18" '
            f'fill="{PALETTE["ink"]}">{sym} {name} ×{counts[sym]}</text>'
        )
        lx += 150
    # 舞台里的分子正投影
    out.append(
        f'  <g id="molecule" data-az="{az}" data-el="{el}" data-fov="{CAMERA["fov_deg"]}" '
        f'data-dist="{dist}" data-scale="{fmt(scale_px, 3)}" '
        f'data-target="{fmt(c[0], 4)},{fmt(c[1], 4)},{fmt(c[2], 4)}" '
        f'data-bond-radius="{BOND_RADIUS_NM}" data-cx="{fmt(cx, 3)}" data-cy="{fmt(cy, 3)}">'
    )
    stroke_w = 2 * BOND_RADIUS_NM * scale_px
    for b in bonds:
        (x1, y1), (x2, y2) = pts[b["a"]], pts[b["b"]]
        mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        ca, cb = color[by_id[b["a"]]["element"]], color[by_id[b["b"]]["element"]]
        out.append(f'    <g class="bond" data-bond="{b["a"]}-{b["b"]}">')
        out.append(
            f'      <line data-half="a" x1="{fmt(x1, 3)}" y1="{fmt(y1, 3)}" x2="{fmt(mx, 3)}" y2="{fmt(my, 3)}" '
            f'stroke="{ca}" stroke-width="{fmt(stroke_w, 3)}" stroke-linecap="butt"/>'
        )
        out.append(
            f'      <line data-half="b" x1="{fmt(mx, 3)}" y1="{fmt(my, 3)}" x2="{fmt(x2, 3)}" y2="{fmt(y2, 3)}" '
            f'stroke="{cb}" stroke-width="{fmt(stroke_w, 3)}" stroke-linecap="butt"/>'
        )
        out.append("    </g>")
    for a in atoms:
        x, y = pts[a["id"]]
        rad = radius[a["element"]] * scale_px
        out.append(
            f'    <circle class="atom" data-atom="{a["id"]}" data-element="{a["element"]}" '
            f'cx="{fmt(x, 3)}" cy="{fmt(y, 3)}" r="{fmt(rad, 3)}" fill="{color[a["element"]]}" '
            f'stroke="{PALETTE["ink-2"]}" stroke-width="1"/>'
        )
    for a in atoms:
        x, y = pts[a["id"]]
        dx, dy = x - cx, y - cy
        n = math.hypot(dx, dy) or 1.0
        lx2 = x + dx / n * (radius[a["element"]] * scale_px + 16)
        ly2 = y + dy / n * (radius[a["element"]] * scale_px + 16) + 5
        out.append(
            f'    <text class="atom-label" data-atom="{a["id"]}" x="{fmt(lx2, 2)}" y="{fmt(ly2, 2)}" '
            f'font-size="14" text-anchor="middle" fill="{PALETTE["ink"]}">{a["id"]}</text>'
        )
    out.append("  </g>")
    # 标注
    out.append(
        f'  <text x="{fmt(card["x"])}" y="{fmt(vh - 6)}" font-size="13" fill="{PALETTE["ink-2"]}">'
        f'布局参考图 · 1280×720 基准（u = 短边 / 1080 = {fmt(lay["u"], 4)} px）· 由 tools/gen_data.py 生成</text>'
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main():
    # 打印的是中文：固定用 UTF-8，免得在别的代码页下被调用方读成乱码。
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="生成乙醇球棍模型的输入数据与布局参考图")
    default_out = Path(__file__).resolve().parents[1]
    parser.add_argument("--out", type=Path, default=default_out, help="输出根目录（默认 task/）")
    args = parser.parse_args()
    out = args.out.resolve()

    atoms, bonds = build_molecule()
    write_text(out / "02-inputs" / "atoms.csv", atoms_csv(atoms))
    write_text(out / "02-inputs" / "bonds.csv", bonds_csv(bonds))
    write_text(out / "02-inputs" / "参考图-布局.svg", layout_svg(atoms, bonds))
    write_text(out / "03-reference" / "src" / "scene-data.js", scene_data_js(atoms, bonds))

    print(f"atoms.csv            {len(atoms)} 行")
    print(f"bonds.csv            {len(bonds)} 行")
    print("参考图-布局.svg      1280×720 基准")
    print("scene-data.js        window.SCENE_DATA")
    for b in bonds:
        print(f"  {b['a']}-{b['b']}  {b['length_nm']:.4f} nm")


if __name__ == "__main__":
    main()
