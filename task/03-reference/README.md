# 乙醇球棍模型 · 参考成品

乙醇分子（C₂H₅OH）的 Three.js 球棍模型：9 个原子、8 根键，原子坐标由内坐标算出。拖拽旋转、滚轮缩放，点选原子后给出元素、编号、坐标与键长，带元素图例。

零构建、零外链：页面只加载本目录下的三个脚本，不访问网络。

## 启动

任选一种：

1. 双击 `index.html`。
2. 起本地服务。仓库根目录是 `task/` 的上一级，下面两种写法都对：

   | 在哪里执行 | 命令 |
   |---|---|
   | `task/` 目录下 | `python -m http.server 4173 --directory 03-reference` |
   | 仓库根目录 | `python -m http.server 4173 --directory task/03-reference` |

   然后在浏览器地址栏输入 `localhost:4173`（4173 被占用时换一个端口）。

需要支持 WebGL 的浏览器。字体用系统字体。

## 操作

| 操作 | 效果 |
|---|---|
| 拖拽舞台 | 旋转（方位角、俯仰角，俯仰限制在 −30° 到 75°） |
| 滚轮 | 缩放（距离限制在 0.65 到 2.80 nm） |
| 点击原子 | 选中：面板给出元素、编号、坐标与键长；镜头推近到 0.8 倍距离 |
| 点击空白 | 取消选中，镜头拉回 |
| ← → | 依次切换原子（最后一个按 → 回到第一个） |
| Esc | 取消选中 |
| 双击舞台 / 「复位视角」 | 回到默认机位并取消选中 |

## 文件

| 文件 | 内容 |
|---|---|
| `index.html` | 页面结构与全部样式（内联 CSS） |
| `src/scene-data.js` | 页面直接加载的数据：原子、键、元素表、默认机位与限位。由 `tools/gen_data.py` 生成 |
| `src/scene.js` | 场景：原子球、键柱、灯光、环境、轨道相机、拾取、面板与图例 |
| `vendor/three.min.js` | three.js 0.149.0 的 UMD 构建（MIT） |
| `vendor/THREE-LICENSE.txt` | three.js 的 MIT 许可证全文 |

## 构建说明

没有构建步骤：`index.html` 用 `<script src>` 直接加载上面三个脚本，样式内联在页面里，不需要打包器、模块加载器或网络。

数据重新生成，两种写法：

| 在哪里执行 | 命令 |
|---|---|
| `task/` 目录下 | `python tools/gen_data.py` |
| 仓库根目录 | `python task/tools/gen_data.py` |

脚本按内坐标参数算出 `02-inputs/atoms.csv`、`02-inputs/bonds.csv`、`02-inputs/参考图-布局.svg` 和 `src/scene-data.js`。它是确定性的，每次写出的文件逐字节相同；页面上的每个数字都来自这四个文件里的同一份数据。

## 判定

| 在哪里执行 | 命令 |
|---|---|
| `task/` 目录下 | `python 04-rubric/check.py` |
| 仓库根目录 | `python task/04-rubric/check.py` |

依赖 Python 3 与 Playwright（`pip install playwright` 后 `playwright install chromium`）。脚本用无头 Chromium（SwiftShader 软渲染）分别以 `file://` 和本地服务打开页面，逐条断言并打印实测值；退出码 `0` 全部达标，`1` 有未达标，`2` 缺依赖或 WebGL 不可用。脚本不依赖当前目录。判定标准见 `04-rubric/rubric.md`。

## 实现要点

- **颜色管线**：r149 默认是 legacy 模式。这里设 `THREE.ColorManagement.legacyMode = false`、`renderer.outputEncoding = THREE.sRGBEncoding`，十六进制颜色按 sRGB 解释，材质颜色与图例一致。
- **灯光**：光源对象只有一盏 `HemisphereLight` 加一盏 `DirectionalLight`（`check.py` 的 F3 断言灯为 2 盏），`physicallyCorrectLights = true`。
- **环境反射**：`scene.environment` 由 `PMREMGenerator.fromScene` 从一个只放几块 `MeshBasicMaterial` 面板的程序化场景生成，不引 addon、不加外部文件。它给材质提供环境漫反射与镜面反射，不新增光源对象。
- **键**：每根键一根 `CylinderGeometry`（`heightSegments` = 2），顶点色从一端原子的元素色渐变到另一端。
- **渲染**：按需渲染，没有常驻动画循环；像素比上限 2，阴影贴图 1024。
- **调试句柄**：`window.__MOLECULE__` 暴露渲染器、场景、相机、网格与 `whenIdle()`，供判定脚本读取真实对象。

## 已知限制

- 不做移动端适配；视口短边小于 540 px 时字号不再继续缩小。
- 镜头推到最近距离（0.65 nm）时，分子会超出舞台边界。
- 图例色块给的是材质色（CPK 取值）；渲染帧上的球体颜色受灯光、环境反射与色调映射影响，与图例色块不完全相同。
- 坐标是理想化内坐标参数算出的模型值，不是实验测定结构。
