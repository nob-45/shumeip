# ESP32-CAM (OV3660) → 树莓派 USB 串口实时取流 + 隐私热力图 + YOLO 目标识别

把 ESP32-CAM 的画面**只通过 USB 串口**（不依赖 Wi-Fi）实时送到树莓派，
在树莓派上解码并作为 MJPEG 网页服务出来，用 VNC 里的浏览器直接看直播。

在此之上新增两级处理（**顺序强制：先 YOLO，后热力图**）：

* **隐私保护** —— 把画面转成伪彩"热力图"，肉眼无法辨认原始细节；
* **目标识别** —— 在**原始画面**上跑轻量级 **YOLOv8n**（ONNX），
  再把检测框/类别/置信度叠加到热力图上（或按检测框做局部遮挡）。

**状态：✅ 已在实机端到端验证通过**（真实 OV3660 摄像头 + 真实 USB 串口，
自检 28 项通过 / 1 警告，见 §2.7；YOLO 跑在独立子进程里，默认只保留 `person` 类）

> ⚠️ 行为变化：检测默认只保留 **person**（`--classes 0`）。`cell phone`、`bus`
> 之类的其它类别不会再出现在检测结果里 —— 这是有意为之（人是最需要隐私保护的目标，
> 而且白名单在 NMS 之前生效，省 CPU）。要恢复完整的 80 类用 `--classes all`。


---

## 1. 实测结果（真实硬件）

| 项目 | 实测值 |
|---|---|
| 主控 | ESP32-D0WD-V3 rev v3.1，4 MB flash |
| MAC | `58:2a:bd:78:cc:04` |
| 摄像头 | **OV3660** 识别成功（`pid=0x3660`，xclk = 20 MHz） |
| 串口 | `/dev/ttyUSB0`（CH340，`1a86:7523`）@ **921600** baud |
| QVGA 320×240 | **18 ~ 28 fps**（取决于画面复杂度），约 2.8 ~ 3.6 KB/帧，坏帧 0 |
| VGA 640×480 | **8.9 fps**，约 10 KB/帧 |
| 隐私处理流 `/processed` | **18.5 fps**（QVGA，与左窗基本同速；热力图本身 ~7 ms/帧，叠上检测框（框内模糊）约 ~14 ms/帧；旧默认 `--max-fps 20` 会把它压到 9.8 fps，见 §2.3） |
| YOLO 推理 | **7.3 fps @ 256×256**，平均 **142.6 ms/帧**（跑在独立子进程里，`nice=10`，见 §2.2） |
| 启动横幅 | `ESP32CAM_READY fw=1.0 psram=yes heap=267884 size=QVGA 320x240` |
| 网页 | `http://localhost:8080/` |

> 自检证据（两组独立测试）：
> * `/tmp/stream.bin`：4 秒内收到 **73 个完整 JPEG（73 SOI + 73 EOI）** ≈ **18.25 fps**（明亮复杂场景）。
> * `/tmp/final_stream.bin`：4 秒内收到 **112 个完整 JPEG** ≈ **28 fps**（当前场景），
>   同时 `/status` 报 `fps=27.77, frames=989, bad_frames=0`。
>
> 帧率会随画面内容波动——JPEG 是变长压缩，画面越简单、帧越小、fps 越高。

---

## 2. 隐私热力图 + YOLO 目标识别（新增功能）

### 2.1 处理顺序（强制约定）

```
ESP32-CAM ─USB串口─→ 原始 JPEG ─┬─→ ① YOLOv8n 推理（在【原始帧】上）──→ 检测框/类别
                                │
                                └─→ ② 隐私/热力图处理（用①的框做局部遮挡）
                                              │
                                        ③ JPEG 编码 → /processed MJPEG
```

**必须先在原图上推理，再转热力图。** 这不是风格问题：实测（见 §2.4）
当 `block≥12` 时热力图把可检测性**彻底破坏**（完整 80 类时 5 个目标 → **0 个**；
默认 person 白名单下 4 个 → **0 个**）。先转热力图再喂 YOLO，就等于永远检不到东西。

### 2.2 进程/线程模型：为什么不会阻塞串口

| 执行单元 | 职责 | 实测节奏 |
|---|---|---|
| `esp32cam-link`（父进程线程） | 读串口、按 `AA 55+长度` 重组 JPEG（**原有代码，未改动**） | 13.6 ~ 16.4 fps |
| **`vision-yolo`（子进程）** | 在**最新**原始帧上跑 YOLOv8n，独立节奏、独立 nice | 7.3 fps @256 |
| `vision-infer-feed`（父进程线程） | 把最新一帧投进子进程的单槽信箱；检测关掉时**一帧都不投** | 与链路同速 |
| `vision-infer-ipc`（父进程线程） | 收子进程的结果，维护 `alive/ready/restarts`，崩了就重启 | — |
| `vision-render`（父进程线程） | 解码 → 复用子进程的检测框（或严格同步等它）→ 热力图 → JPEG 编码 | **18.5 fps**（QVGA，与链路同速） |
| Flask | 只做 HTTP/多部分转发 | — |

**YOLO 跑在独立进程里，而不是渲染线程里。** `VisionPipeline` 构造时就 `fork` 出
`vision-yolo` 子进程，并且**先在子进程里降优先级、再创建 ONNX session**
（`host/vision_pipeline.py::inference_child_main`）。因此 onnxruntime 的 intra-op
线程池、推理循环、子进程的 IPC 都**不与渲染线程共享 GIL**，也不与之共享线程优先级：
父进程（串口读 + 渲染 + Flask）始终 `nice=0`，子进程 `nice=10`。
这不是声明而是可查的事实——`/vision` 的 `inference.pid` 给的是**另一个进程号**，
`inference.cpu_priority`、`/proc/<pid>/stat` 第 19 列（nice）与
`host/bench_render.py` 的 `yolo_cpu`（读 `/proc/<子进程pid>/stat` 的 utime+stime）
都指向这个子进程。

信箱是「**只保留最新值**」而不是队列：父进程侧用 `LatestSlot`，跨进程侧用
`frame_q(maxsize=1)`（控制通道 `ctrl_q` 与结果通道 `res_q(maxsize=16)` 分开），
慢的一环只会丢帧，永远不积压、不占用串口读线程。
`--detect-interval` 让 YOLO 成为**采样器**：热力图永远不等它，框在 `--box-ttl`
（默认 4 s）后自动过期。检测关掉时会连「投帧」都跳过，跨进程搬运成本归零。

**实测 A/B（同一场景、同一进程内在线切换）**：

| 状态 | 串口 fps |
|---|---|
| 视觉全开（检测 + 渲染） | **16.17** |
| 视觉全关（`detect=off` + `render=off`） | **15.71** |
| 视觉恢复 | **16.36** |
| 串口带宽上限（921600/10/5420 B） | 17.0 |

→ 视觉处理对串口**零影响**（差异在噪声内），串口本身已跑到带宽上限。

**为什么右窗（`/processed`）不再被推理拖累（GIL + CPU 预算）**

光把活放到别的线程还不够：GIL 和 CPU 预算是共享的。`--detect-interval 0` 时 YOLO 会
**连续推理**，ORT 的 2 个 intra-op 线程加上推理循环会和渲染线程抢核、抢 GIL，
渲染线程的帧间隔被拉到一倍以上，右窗表现为**卡顿**。三条修复：

1. **推理是采样器，不是流水线一级**：默认 `--detect-interval 1.0`（每秒一帧），
   热力图永远不等推理；框在 `--box-ttl`（默认 4 s）后自动过期，不会把陈旧的框冻结在画面上。
2. **推理搬进独立进程，整进程降优先级**：`--yolo-nice 10`。nice 分**进程**和**每线程**
   两级，而 `fork` 发生在任何 ONNX session 存在之前，所以「进程 nice + 在子进程里建
   session」一次覆盖推理循环、ORT 线程池和子进程的 IPC——父进程一个线程都不会被降级
   （`host/vision_pipeline.py::inference_child_main`）。
3. **跨进程只搬「最新一帧」**：`frame_q(maxsize=1)` + 父进程侧 `LatestSlot`，慢的一环只
   丢帧不积压；`/vision/detect/off` 之后连投帧都停掉，IPC 成本归零（不把子进程用不上的
   JPEG 序列化过去）。

**进程隔离实测**（`tests/assets` 缩放到 **320×240** 的 4 张图，12 fps 重放、各 12 s、
`--detect-interval 1.0 --yolo-nice 10`，`host/bench_render.py`）：

| 框样式 | 阶段 | render p95 / max | `/processed` fps | 父进程 CPU | `yolo_cpu` 子进程 |
|---|---|---|---|---|---|
| `black` | 检测关 | 91.1 / 104.6 ms | 11.76 | 29.4% | 1.0% |
| `black` | 检测开 | **98.8** / 112.0 ms | 11.64（-1.0%） | **31.5%（+2.1 个点）** | **28.6%** |
| `blur`（默认） | 检测关 | 91.9 / 99.0 ms | 11.76 | 28.8% | 1.0% |
| `blur`（默认） | 检测开 | 103.5 / 117.7 ms | 11.61（-1.3%） | 36.7%（+7.9 个点） | 27.7% |

两点结论：

* **推理本身不再进父进程**：`cpu%` 只统计本进程的线程，检测打开后父进程只多 **2.1 个点**
  （`black`），真正的算力全部出现在 `yolo_cpu` 指出的子进程上（≈ **28% of one core**）。
  旧实现（推理还在进程内，同一批图，`proof/bench_render_fix1.txt`）同一项是
  **109.8% → 154.3%（+44.5 个点）**，而且 `nice=0,10` 混在同一个进程的线程表里。
* **剩下的 p95 惩罚来自渲染线程自己要干的活**：默认 `--box-render blur` 要在每个框内做
  高斯模糊，比 `black` 多花 5.8 个 CPU 点（7.9 里的 5.8）、p95 也高 3.9 ms（+11.6 vs +7.7）；
  换成最便宜的 `--box-render black` 就落进 bench 的 10% 判据，verdict 直接变成
  `detection does NOT degrade the render cadence`。可调项是 `--box-render` / `--box-ttl`。

> ⚠️ 用 `tests/assets` 里**混分辨率**的图（320×240 / 640×480 / 810×1080 / 1280×720）做这项
> 测量时，p95 会被那两张大图的**热力图本身**主导：单帧 heat map 就要 61 ms，框内模糊再
> 加约 30 ms ——与推理跑在哪里无关。判断"推理是否拖累渲染"请用摄像头真实分辨率
> （320×240）的帧，或者直接看 `yolo_cpu` 那一列。

真机复核（真实 ESP32-CAM，QVGA 串口 27.5 fps，`--max-fps 30`，同一进程内在线切换、
每段 12 s）：

| 状态 | `/processed` fps | 渲染 `avg_ms` | 其中 `privacy_ms` | 串口 fps |
|---|---|---|---|---|
| 检测开 | 16.77 | 13.47 | 9.65 | 27.55 |
| 检测关 | 16.68 | 13.32 | 6.43 | 28.27 |
| 检测再开 | 16.75 | 13.42 | 7.86 | 28.24 |

右窗三次**完全一样**（16.7 fps —— 这个数是 `--max-fps 30` 闸门撞上串口突发的结果，
与检测无关：§2.3 里 `--max-fps 40` 也正好是 16.77 fps），串口在噪声内。
唯一随检测变化的是 `privacy_ms`（框内模糊 +2~3 ms，渲染线程自己的活）。

下面两张表是**推理还在进程内**时的历史实测（那一轮做的是「采样器 + 进程内 nice」），
保留作为对照：

同机实测（本地图片 12 fps 重放，两个 MJPEG 客户端同时在线，检测关/开各 10 s，
`host/bench_stream.py`），`/processed` 帧间隔：

| 配置 | 检测关 p95 / max | 检测开 p95 / max | 检测开 fps |
|---|---|---|---|
| 旧行为 `--detect-interval 0 --yolo-nice 0` | 133.6 / 238.2 ms | **263.9 / 359.8 ms** | 9.25（-15%） |
| 默认（修复后） | 130.7 / 163.4 ms | **148.1 / 217.9 ms** | 11.06（-2%） |

同一次运行里左窗 `/stream` 基本不受影响（修复后 p95 94.2 → 94.3 ms；
旧行为 94.3 → 115.5 ms）；进程内实测推理带来的额外 CPU 从 **+182%** 降到 **+44%**，
渲染帧间隔的 p95 惩罚从 **+58 ms** 降到 **~+20 ms**。

真实硬件复核（ESP32 重启后，QVGA 串口 18 fps，`--max-fps 0`，同样各 10 s）——
修复后右窗与左窗**同速**，代价只剩 p95 +6 ms：

| 配置（真机） | 检测关 p95 / max | 检测开 p95 / max | 检测开 fps | 渲染自身 privacy_ms |
|---|---|---|---|---|
| 旧行为 `--detect-interval 0 --yolo-nice 0` | 79.2 / 108.5 ms | **92.1 / 128.0 ms** | 17.78（-2.7%） | 10.2 → **27.8** |
| 默认（修复后） | 76.9 / 101.0 ms | **82.9 / 100.7 ms** | 18.29（-1.4%） | 6.1 → 6.3 |

最后那一列是最直观的证据：旧配置下渲染线程**自己**的热力图步骤被推理拖慢 2.7 倍
（10.2 → 27.8 ms），修复后基本不动（6.1 → 6.3 ms）。左窗 `/stream` 两次都在噪声内
（18.56 → 18.26 与 18.51 → 17.97）。

剩下的那点抖动已经落到**本次测量的噪声底**，不再是推理本身（以上几条对照实验都还是
**进程内版本**）：把 `--detect-interval` 调大只能再省一点 CPU（`2.0` 时额外 ≈ **+35%**），
p95 惩罚并没有按频率等比缩小（+24 ms）；换更便宜的框样式
（`--box-render black`，+25 ms）或调小 `sys.setswitchinterval`（+27 ms）也一样。
进程隔离把其中最大的一块——推理占用**父进程**的 CPU 与 GIL——整体移出了父进程，
见上面的「进程隔离实测」。复现命令见 `host/bench_stream.py`、`host/bench_render.py`
的文档字符串。

### 2.3 隐私模式

用 `--privacy-mode` 选择，运行中也能在网页上或通过 `/vision/mode/<名>` 实时切换：

| 模式 | 效果 |
|---|---|
| `heatmap_boxes`（**默认**） | 全帧热力图，检测框内保留（模糊的）原始画面 + 画框/类别/置信度 |
| `heatmap_clear` | 同上，但框内保持**清晰**（演示 / 验证用） |
| `heatmap` | 纯热力图，完全不做局部保留 |
| `thermal` | 更强：大块马赛克 + `inferno` 配色 |
| `pixelate` | 纯马赛克（灰度，无色彩映射） |
| `blur` | 纯高斯模糊 |
| `off` | 原样输出（可单独叠加检测框） |

其它可调项：

* `--colormap`：`turbo`（默认，比 jet 好看）/ `jet` / `rainbow` / `inferno` /
  `magma` / `hot` / `bone` / `viridis`
* `--box-render`：框内怎么画 —— `blur`（默认，保留上下文但认不出人）/
  `clear` / `heat` / `black`（纯遮挡，最私密）
* `--block N`：马赛克块大小，越大越私密（默认 6）
* `--detect-interval`：两次推理之间的最短间隔，默认 `1.0` 秒（YOLO 是**采样器**，
  热力图不等它）；`0` = 连续推理，会把 `/processed` 拖卡
* `--yolo-nice`：**YOLO 子进程**的 nice 值，默认 `10`（父进程里的渲染/串口线程优先级更高）；
  `0` = 不降优先级
* `--classes`：检测类别白名单（COCO 名字或 id，逗号分隔），**默认 `0` = 只保留 person**。
  过滤在 argmax/NMS **之前**就作用在置信度矩阵上，所以白名单越窄越省 CPU；
  `--classes all` 恢复完整 80 类（旧行为），`--classes person,dog` 之类也可以
* `--detect-load-timeout`：等待子进程报告「模型已加载」的秒数，默认 `60`；超时就先起服务，
  热力图照常出图（YOLO 稍后就绪），冷启动慢的机器不会卡住整个网页服务
* `--box-ttl`：缓存的检测框最多还能画多久，默认 `4.0` 秒（`0` = 一直画到下一次推理）
* `--max-fps`：`/processed` 的渲染上限，默认 **`0` = 不限制**（有多少帧就渲染多少）。
  ⚠️ **不要把它设在链路速率附近**：这个闸门是「距上次渲染不足 `1/max-fps` 就丢掉这一帧」，
  而 921600 baud 下的到达间隔本身是**突发式**的（QVGA 实测 `p50≈50 ms`、`p95≈75 ms`，
  均值却只有 54 ms），于是 `--max-fps 20` 会稳定丢掉每两帧中的一帧。实测（同一台机器、
  同一路串口，各测 8 秒）：

  | 配置 | `/stream` | `/processed` |
  |---|---|---|
  | `--max-fps 0`（现默认） | 18.46 fps | **18.55 fps** |
  | `--max-fps 40` | 18.61 fps | 16.77 fps |
  | `--max-fps 20`（旧默认） | 18.06 fps | **9.78 fps** |

  渲染本身只要 ~11 ms/帧，所以这个上限省不下 CPU，只白白让右窗慢一半。
  确需限流（例如同时跑别的负载）请设在**明显高于链路速率**的值。

热力图做法：灰度 → 马赛克降采样 → 高斯模糊 → 平滑辉光混合 → CLAHE 对比度
拉伸 → 归一化 → `cv2.applyColorMap` 伪彩映射；再画一个色标图例和状态条，
所以输出是**一眼可辨的热力图**，而不是普通照片。

### 2.4 隐私强度 ↔ 可检测性 权衡（实测）

用 `bus.jpg`（含 bus + 4 人）在 `imgsz=256`、**`conf=0.35`** 下实测（表内为
**`--classes all`**，即完整 80 类）：

| 隐私设置 | YOLO 检出数 | 最高置信度 | 高饱和像素占比 `sat>120` |
|---|---|---|---|
| 原图（无隐私） | **5** | bus 0.83 | 19.6% |
| `heatmap block=6` | 2 | person 0.65 | 100% |
| `heatmap block=12` | **0** | — | 100% |
| `heatmap block=20` | 0 | — | 100% |
| `heatmap block=32` | 0 | — | 100% |
| `thermal block=20` | 0 | — | 100% |
| `pixelate block=24` | 0 | — | 100% |

换成默认的白名单 `--classes 0`（只留 person）后，同一批测试是：原图 **4**（person 最高
0.82）→ `block=6` 1 → `block=12` **0** → `thermal block=20` **0**。结论一模一样，
只是 bus 不再参与计数（也顺带说明白名单确实在起作用）。

> 两个结论：
> 1. `block≥12` 后热力图对检测器是**完全破坏性**的 —— 这就是顺序不能颠倒的硬证据；
> 2. 反过来，这张表可以当"隐私强度旋钮"用：想留住多少结构，就选多大的 block。

> ⚠️ 注意：把 `--conf` 降到 0.30 时，`block=12` 的热力图仍可能出现**一个 0.33 左右的
> 弱假阳性**。所以"完全破坏"是相对于**正常置信度阈值**而言的，别把阈值压到 0.1 就以为
> 热力图没保护作用。`blocks ≥ 20` 或 `thermal` 在任何阈值下都检不出。

### 2.5 性能：为什么默认 256×256

先把这台机器的天花板测出来：**OpenBLAS sgemm(1024³) = 16.7 GFLOPS**。
YOLOv8n@320 是 2.2 GFLOPs，因此 ~200 ms 就是硬地板（CPU 基线只有 NEON，
没有 fp16 SIMD，也没有 GPU / NPU 可用）。各输入尺寸实测（`host/bench_detector.py`）：

| 模型输入 | onnxruntime 2线程 | onnxruntime 4线程 | opencv-dnn | ncnn |
|---|---|---|---|---|
| 192×192 | 78.6 ms | 103.4 ms | **60.6 ms (16.5 fps)** | — |
| 256×256 | **121.4 ms (8.2 fps)** | 166.3 ms | 134.3 ms | — |
| 320×320 | **217.1 ms (4.6 fps)** | 267.6 ms | 222.2 ms | 246.3 ms |

* **2 线程稳定快于 4 线程**（内存带宽已饱和 + 线程开销），故默认 `--yolo-threads 2`。
* **ncnn 在这台机器上并不更快**（246 ms），所以最终没有采用；
  `bench_detector.py` 仍保留它做对比。
* 默认 `--imgsz 256`；要更快用 `--imgsz 192`（配 `--backend opencv` 最快），
  要更准用 `--imgsz 320`。
* **检测帧率 ≠ 输出帧率**：渲染线程独立复用最近一次检测结果，
  所以热力图视频仍有 9 ~ 11 fps，而检测框每秒刷新 7 ~ 8 次。



### 2.6 启动与验证

```bash
cd ~/.cline/data/workspaces/chat/esp32cam-usb-stream

# 首次：准备模型（192 / 256 / 320，只跑一次）
./tools/export_models.sh

# 启动（视觉管线默认开启）
./tools/start_server.sh 8080 /dev/ttyUSB0

# 一键自检（真实 HTTP + 真实串口，会保存截图到 proof/）
./.venv/bin/python host/vision_selftest.py --url http://localhost:8080

# 基准测试：比较各输入尺寸 / 各推理后端
./.venv/bin/python host/bench_detector.py --imgsz 256

# 只用原始流（最低 CPU）
VISION=off ./tools/start_server.sh
```

### 2.7 自检结果（真实硬件，28 项通过 / 1 警告）

```
$ ./.venv/bin/python host/vision_selftest.py --url http://localhost:8080
[1] 服务可达性        ✅ /status（mode=serial, frames=382）  ✅ /vision
                      ✅ 模型已加载 256x256 backend=onnxruntime
                      ✅ YOLO 跑在独立进程  -- detect_in=multiprocessing.Process
                                               isolation=multiprocessing.Process (fork)
                      ✅ 子进程存活且已加载  -- pid=14048 nice(/proc/14048)=10 加载=0.59s 重启=0
                      ✅ 隔离方式            -- detect_style=process/async
                      ✅ 类别白名单          -- person only -> ['person']
[2] 画面风格分析      ✅ 热力图饱和度 46.0 -> 217.8
                      ✅ sat>120 占比 1.9% -> 97.1%（纯热力图为 97.2%）
                      ✅ 同分辨率逐像素差 82.3/255
                      ✅ /snapshot/heatmap 为纯热力图（97.2%）
                      ✅ /snapshot/detect 仍是原始画面（3.0% -> 检测框画在未处理帧上）
[3] 目标识别证据      ⚠️ 本次实时画面里没有人（labels=-）-> 自动回退本地测试图
                      ✅ bus.jpg -> 4 个目标（person 全中，最高 0.82；bus 被白名单滤掉）
[4] 实时流            ✅ /stream    157 帧 / 6.2s ≈ 25.5 fps
                      ✅ /processed 155 帧 / 6.1s ≈ 25.5 fps（与左窗同速）
[5] 处理顺序证明      ✅ 原图 4 个目标 → block=12: 0 → thermal block=20: 0
[6] 实时控制接口      ✅ 8/8（mode / colormap / detect / conf / maxfps）
结果: 28 通过 / 1 警告 / 0 失败
```

那次运行还顺手证明了子进程确实被管住：服务 `pid=14038`、YOLO `pid=14048`
（`ppid=14038`、`NI=10`），`kill` 服务后 `pgrep -P 14038` 为空——
子进程被 `terminate + join` 回收，没有留孤儿。

`--classes` 白名单的两端（同一张 `tests/assets/bus.jpg`，看 `/snapshot/detect` 的响应头）：

| 启动参数 | `/vision` 的 `detector.class_filter` | `X-Detections` | `X-Detection-Labels` |
|---|---|---|---|
| 默认 `--classes 0` | `person only` | **4** | `person:0.82,person:0.69,person:0.69,person:0.36` |
| `--classes all` | `all 80 COCO` | **5** | `bus:0.83,person:0.82,person:0.69,person:0.69,person:0.36` |

`/snapshot/detect` 是**同步**路径：这次请求会先投给子进程现算一帧
（`inference.sync_requests` +1、`sync_timeouts` 保持 0），所以它同时验证了
「白名单」和「跨进程同步推理」两件事。

另一次运行里，摄像头正对室内时**实时帧也真的检出了人**：
`X-Detection-Labels: person:0.59, person:0.57`（旧版本这里还会多一个
`cell phone:0.57`，现在被默认白名单 `--classes 0` 滤掉了；要恢复旧行为用
`--classes all`）。

---

## 3. 目录结构

```
esp32cam-usb-stream/
├── firmware/esp32cam_serial_stream/esp32cam_serial_stream.ino   # ESP32 固件
├── host/
│   ├── esp32cam_link.py        # 串口协议解析（帧同步 + JPEG 重组）
│   ├── camera_server.py        # Flask：MJPEG + 快照 + 状态 + 视觉控制接口
│   ├── vision_pipeline.py      # ★ YOLO **子进程**（multiprocessing）+ 渲染线程 + 单槽信箱 + 文件帧源
│   ├── yolo_detector.py        # ★ YOLOv8 ONNX 检测器（onnxruntime / opencv 双后端 + 类别白名单）
│   ├── privacy_filter.py       # ★ 热力图/马赛克/模糊 + 检测框与色标绘制
│   ├── vision_selftest.py      # ★ 端到端验收自检（HTTP + 顺序证明 + 进程隔离/白名单取证）
│   ├── bench_detector.py       # ★ 各输入尺寸 / 各后端推理基准
│   ├── bench_render.py         # ★ 进程内渲染帧间隔（检测关/开）+ 父进程与 YOLO 子进程各自的 CPU/nice
│   ├── bench_stream.py         # ★ HTTP 端到端：/stream 与 /processed 帧间隔 A/B
│   ├── export_yolov8n_onnx.py  # ★ yolov8n.pt → ONNX / NCNN 导出（只需 torch）
│   ├── probe_serial.py         # 无网络自检：只读串口并保存帧
│   └── requirements.txt
├── tools/
│   ├── build_and_flash.sh      # 编译 + 烧录固件
│   ├── setup_vision.sh         # 安装视觉依赖（含 CPU-only torch）
│   ├── export_models.sh        # 一键导出 192/256/320 模型
│   ├── start_server.sh         # 后台启动网页服务（视觉默认开启；CLASSES/YOLO_NICE/... 环境变量）
│   └── stop_server.sh          # 停止服务并核对 YOLO 子进程已回收
├── models/                     # yolov8n.pt + yolov8n-{192,256,320}.onnx
├── tests/assets/               # 验收用图（bus.jpg 含 bus+4 人 / zidane.jpg / 实拍）
├── captures/                   # 抓取到的原始 *.jpg
├── proof/                      # ★ 自检截图（原图/热力图/纯热力图/检测框）
└── proof_snapshot_*.jpg        # 早期验证用快照
```

---

## 4. 日常使用

### 启动服务（推荐）

```bash
cd ~/.cline/data/workspaces/chat/esp32cam-usb-stream
./tools/start_server.sh            # 默认 8080 端口 / /dev/ttyUSB0
```

脚本会顺便打印 YOLO **子进程 pid**（`YOLO 子进程: 1879 (独立进程, nice 10...)`）
和当前检测类别，日志里还有一行 `[web] 进程隔离: YOLO 跑在独立进程 pid=...`
——不用翻代码就能确认推理没跑在 Web/串口进程里。

常用开关（都是环境变量，等价于直接传 `--xxx`；参数仍会原样转发给 `camera_server.py`）：

```bash
CLASSES=all ./tools/start_server.sh              # 恢复旧行为：完整 80 类
CLASSES=person,dog ./tools/start_server.sh       # 自定义白名单
YOLO_NICE=0 ./tools/start_server.sh              # 不给子进程降优先级
DETECT_INTERVAL=0.5 ./tools/start_server.sh      # 每秒采样两次
VISION_SYNC=on ./tools/start_server.sh           # 严格逐帧顺序（慢，仍在子进程）
BOX_RENDER=black MAX_FPS=40 ./tools/start_server.sh
VISION=off ./tools/start_server.sh               # 完全关掉视觉（原流，最省 CPU）
./tools/start_server.sh 8090 /dev/ttyUSB0 --source dir:tests/assets
```

然后**在 VNC 桌面里打开浏览器**访问：

* 主页面（原图 + 热力图双视图、检测结果、在线调参） → <http://localhost:8080/>
* 原始 MJPEG → <http://localhost:8080/stream>
* **热力图 + 检测框 MJPEG** → <http://localhost:8080/processed>
* 单帧抓拍 → <http://localhost:8080/snapshot>
* 运行状态 → <http://localhost:8080/status> ｜ 视觉状态 <http://localhost:8080/vision>

服务监听 `0.0.0.0`，所以同网段的其它设备也可以用 `http://<树莓派IP>:8080/` 打开。

### 停止服务

```bash
./tools/stop_server.sh
```

它会先 SIGTERM 主进程（最多等 5 s，必要时 SIGKILL），再核对 **YOLO 子进程是否被回收**：

```
sent SIGTERM to 1860 (children: 1879)
YOLO child process: reaped
```

主进程收到 SIGTERM 时会 `terminate + join` 子进程，所以正常情况下看不到残留；
万一父进程先崩，脚本会把孤儿子进程也杀掉（不会留下一个偷偷吃 CPU 的 YOLO）。

### 前台运行（调试用，可直接看日志）

```bash
cd host
# 默认：256×256 检测 + heatmap_boxes 隐私模式
../.venv/bin/python camera_server.py --port /dev/ttyUSB0 --baud 921600 --http-port 8080

# 更快检测（12.7 fps）：192 输入 + opencv 后端
../.venv/bin/python camera_server.py --imgsz 192 --backend opencv

# 最强隐私：大块马赛克 + 纯遮挡框
../.venv/bin/python camera_server.py --block 12 --box-render black

# 只做热力图，不跑检测（最省 CPU）
../.venv/bin/python camera_server.py --no-detect

# 用本地图片重放整条管线（无摄像头也能验证）
../.venv/bin/python camera_server.py --source dir:../tests/assets --http-port 8090

# 严格同步顺序（每帧都先推理再转热力图，帧率较低；推理仍在子进程里）
../.venv/bin/python camera_server.py --vision-sync

# 只看指定类别（默认就是 --classes 0 = person）
../.venv/bin/python camera_server.py --classes all          # 旧行为：完整 80 类
../.venv/bin/python camera_server.py --classes person,dog   # 白名单，逗号分隔
```

完整参数：`../.venv/bin/python camera_server.py --help`

---

## 5. HTTP 接口

### 5.1 视频与快照

| 路径 | 说明 |
|---|---|
| `/` | 控制页面：**左右双视图**（原图 + 热力图），实时状态、检测结果、在线调参 |
| `/stream` | 原始画面 `multipart/x-mixed-replace` MJPEG（`<img>` 直接播放） |
| `/processed` | **热力图 + 检测框** MJPEG（默认主视图） |
| `/snapshot` | 最新**原始帧**，经 Pillow 真实解码→再编码，证明数据可用（`/snapshot/raw` 是同一路由的别名） |
| `/snapshot/processed` | 热力图 + 检测框 单帧 JPEG |
| `/snapshot/heatmap` | 纯热力图（不做局部保留） |
| `/snapshot/detect` | **原始帧 + YOLO 检测框**（现算一次推理，用于验收） |

`/snapshot/*` 会附带诊断响应头：`X-Detections`、`X-Detection-Labels`
（例如 `person:0.59,person:0.44`；默认白名单只列 person，用 `--classes all` 才会出现
`cell phone` 之类的其它类别），方便脚本化验证。

### 5.2 状态

| 路径 | 说明 |
|---|---|
| `/status` | JSON：串口统计 + `vision` 子对象（帧率/耗时分解/当前检测结果） |
| `/vision` | JSON：只含视觉阶段 —— 模式、配色、模型、推理耗时分布、最新检测框坐标 |

`/vision` 返回示例（节选）：

```json
{
  "order": "1) YOLO on original  2) privacy heat map",
  "mode": "heatmap_boxes",
  "detect_enabled": true,
  "detect_style": "process/async",
  "detect_in": "multiprocessing.Process",
  "render":    {"fps": 11.6, "avg_ms": 14.1, "decode_ms": 0.9,
                "detect_ms": 0.0, "privacy_ms": 7.5, "encode_ms": 1.1},
  "inference": {"runs": 24, "fps": 0.99, "last_ms": 202.3, "avg_ms": 202.2,
                "min_ms": 190.4, "max_ms": 322.0, "detected": 24,
                "total_detections": 31, "skipped_frames": 204, "errors": 0,
                "enabled": true, "interval_s": 1.0,
                "cpu_priority": "nice=10 (yields to render/serial threads)",
                "last_labels": ["person:0.44"],
                "isolation": "multiprocessing.Process (fork)",
                "pid": 12975, "parent_pid": 12967, "alive": true, "ready": true,
                "load_s": 0.5, "restarts": 0,
                "frames_sent": 228, "frames_superseded": 204,
                "sync_requests": 0, "sync_timeouts": 0, "last_error": ""},
  "detector":  {"model": ".../models/yolov8n-256.onnx", "backend": "onnxruntime",
                "input_size": "256x256", "dynamic_input": false,
                "num_classes": 80, "classes": [0], "class_labels": ["person"],
                "class_filter": "person only", "conf_thres": 0.35, "iou_thres": 0.45,
                "providers": ["CPUExecutionProvider"], "threads": 2},
  "detections": [{"label": "person", "score": 0.44, "x1": 42, "y1": 31,
                  "x2": 190, "y2": 224, "cls_id": 0}],
  "detection_age_s": 0.041
}
```

怎么读这些字段：

* `inference.pid` **不等于**服务进程的 pid、`inference.isolation` 是
  `multiprocessing.Process (fork)` —— 这就是「推理真的在另一个进程里」的直接证据，
  用 `ps -o pid,ppid,ni,cmd -p <inference.pid>` 或 `/proc/<pid>/stat` 都能复核。
* `inference.cpu_priority` 是**子进程**实际生效的 nice（父进程永远是 `nice=0`）。
* `inference.skipped_frames` / `frames_superseded` 是单槽信箱的丢弃计数（慢的一环只丢帧），
  `restarts` 是子进程崩溃后被父进程重启的次数；连续崩 3 次后不再重启（`last_error` 给出原因，
  已缓存的框会按 `--box-ttl` 自然过期），串口/热力图不受影响。
* `detector.class_filter` 显示当前白名单，默认 `person only`。
* `render.detect_ms` 在异步模式下≈0（只是取一次最新批次）；`--vision-sync` 时它才是
  真正等待那一帧推理的时间。`privacy_ms`/`decode_ms`/`encode_ms` 永远是**最后一帧**的值。

### 5.3 视觉控制（运行中实时生效，无需重启）

| 路径 | 取值 |
|---|---|
| `/vision/mode/<m>` | `heatmap` `heatmap_boxes` `heatmap_clear` `thermal` `pixelate` `blur` `off` |
| `/vision/colormap/<c>` | `turbo` `jet` `rainbow` `inferno` `magma` `hot` `bone` `viridis` |
| `/vision/boxrender/<b>` | `blur` `clear` `heat` `black` |
| `/vision/detect/<on\|off>` | 开/关目标检测（关掉省 ~2 个核） |
| `/vision/render/<on\|off>` | 开/关整个热力图处理（关掉等于透传原始帧） |
| `/vision/conf/<0.05-0.95>` | 置信度阈值 |
| `/vision/interval/<秒>` | 两次推理之间的最短间隔（省 CPU） |
| `/vision/boxttl/<秒>` | 缓存检测框的过期时间（`0` = 一直画到下一次推理） |
| `/vision/maxfps/<帧率>` | 处理流输出上限，`0` = 不限（**建议就用 `0`**；设成接近链路速率的值会让右窗掉一半帧，见 §2.3） |
| `/vision/quality/<20-95>` | 输出 JPEG 质量 |

### 5.4 摄像头指令

| 路径 | 说明 |
|---|---|
| `/cmd/<name>` | 下发串口指令，返回 `{"ok":true,"sent":"<name>"}` |

可用指令：`start`、`stop`、`single`（拍单帧）、`next_size`（轮换分辨率）、`reset`（重启摄像头）。

`/status` 返回示例：

```json
{"age":0.08,"bad_frames":0,"banner":"SIZE=VGA 640x480","baud":921600,
 "bytes_total":3867321,"connected":true,"fps":8.85,"frames":1024,
 "last_height":480,"last_size":10047,"last_width":640,
 "port":"/dev/ttyUSB0","last_error":""}
```

其中 `age` 是距最后一帧的秒数（> 3 s 说明设备掉线），`bad_frames` 是校验失败的帧数。

### 命令行自检（不打开浏览器也能验证）

```bash
curl -sS http://localhost:8080/status                          # 看 fps / frames / bad_frames
curl -sS -o /tmp/snap.jpg http://localhost:8080/snapshot       # 抓一张图
curl -sS --max-time 4 http://localhost:8080/stream -o /tmp/s.bin   # 抓 4 秒的裸流
python3 -c "d=open('/tmp/s.bin','rb').read(); print('帧数', d.count(b'\xff\xd8'))"
curl -sS http://localhost:8080/cmd/next_size                   # 切换分辨率
```

---

## 6. 分辨率与帧率（串口带宽换算）

921600 baud ≈ 92 KB/s 有效载荷。实测：

| 分辨率 | 帧大小 | 实测帧率 | 备注 |
|---|---|---|---|
| QVGA 320×240 | ~3.6 KB | **18.1 fps** | 默认，最流畅 |
| HVGA 480×320 | ~5 KB | ~14 fps | |
| VGA 640×480 | ~10 KB | **8.9 fps** | 最清晰 |

想要更高帧率可以把波特率提到 `2000000`（多数 CH340 支持，需固件与命令行同步改）；
QVGA 下带宽只用了约 70%，提上去理论上可达 ~30 fps。

---

## 7. 重新编译 / 烧录固件

```bash
cd ~/.cline/data/workspaces/chat/esp32cam-usb-stream
./tools/build_and_flash.sh
```

关键点：

* 开发板 `esp32:esp32:esp32cam`，核心 `esp32:esp32@3.3.12`。
* CH340 的 **RTS→EN、DTR→GPIO0** 自动复位电路有效，**不需要手动接 GPIO0 跳线**。
* 固件**上电即自动开始推流**，插上 Pi 就能出帧。

> ⚠️ 烧录时必须先停掉网页服务（它占着 `/dev/ttyUSB0`）：`./tools/stop_server.sh`

---

## 8. 排错

| 现象 | 处理 |
|---|---|
| `/status` 里 `age` 越来越大 | ESP32 掉电/复位了。检查 USB 供电（ESP32-CAM 峰值电流较大，建议接 Pi 的 USB3 口或带供电的 Hub） |
| `bad_frames` 持续增长 | 波特率不匹配或线材质量差，先降到 `460800` 试 |
| `Permission denied: /dev/ttyUSB0` | `sudo usermod -aG dialout $USER` 后重新登录 |
| 画面全黑 | 排线没插紧，或镜头盖没撕；重新插拔 FPC 排线（金手指朝向 PCB 内侧） |
| **画面模糊** | **这是镜头对焦问题**：ESP32-CAM 镜头出厂对焦在 1 m 以外，拍近物会糊。轻轻旋转镜头螺纹即可对焦（逆时针/顺时针都试，边转边看抓拍） |
| **热力图流不出画面** | 检查日志有没有 `[web] 警告: 找不到模型 ...`；没模型时只会退化成"仅热力图"。先跑 `./tools/export_models.sh` |
| `/processed` 返回 503 | 服务是用 `--no-vision` 启动的。去掉该参数，或看 `/vision` 的报错（`--no-vision` 时 `/vision`、`/snapshot/detect`、`/snapshot/processed` 都返回 503，`/snapshot` 仍是 200） |
| 检测不到目标 | 先确认 `--conf` 是否太高（默认 0.35），以及摄像头对着的**近景**是否在 YOLO 训练分布内。串口带宽有限，帧率低时移动物体会拖影，也会掉检 |
| **只检出人，检不到别的类别** | 这是默认行为：`--classes 0` 只保留 **person**（也更省 CPU）。要恢复完整 80 类用 `--classes all`，只要几类用 `--classes person,dog`。`/vision` 的 `detector.class_filter` 会显示当前白名单；注意 `tests/assets/bus.jpg` 在默认白名单下是 **4 个人**而不是 5 个目标 |
| 想省 CPU / 提高热力图帧率 | `/vision/detect/off`（停检测，省约 2 个核）或 `--detect-interval 0.3`（限制推理频率）；也可以 `--imgsz 192`；默认的白名单 `--classes 0` 已经是最省的（过滤在 NMS 之前） |
| 右窗 `/processed` 卡顿（左窗正常） | 先看 `/vision` 的 `render.max_fps`：**不是 `0` 就先改成 `0`**（见 §2.3，`20` 这种贴近链路速率的限流会让右窗只剩一半帧）；再确认推理没有变成连续跑（`inference.interval_s` 应为 `1.0`）；再确认推理确实在**另一个进程**里（`inference.pid` ≠ 服务进程 pid、`cpu_priority` 为 `nice=10`）。若都正常，把 `--box-render blur` 换成 `black` 试试——框内模糊是渲染线程自己干的活，见 §2.2 的进程隔离实测。复现/对比用 `host/bench_stream.py`（HTTP 层）或 `host/bench_render.py`（在本进程内跑完渲染管线，能分别报父进程与 YOLO 子进程各自的 CPU/nice） |
| 检测框忽然全没了，热力图照常 | YOLO 子进程可能崩了。`/vision` 看 `inference.alive` / `ready` / `restarts` / `last_error`，并用 `ps -o pid,ppid,ni,cmd -p <inference.pid>` 核对；父进程会自动重启它（最多 3 次），缓存的框按 `--box-ttl` 过期。串口与热力图不受影响，必要时重启服务即可 |
| 服务起来后头几秒没有检测框 | 子进程在加载 ONNX 模型，父进程最多等 `--detect-load-timeout`（默认 60 s）；热力图**不等**它，所以视频照常出图，框稍后出现 |
| 右窗帧率只有左窗一半（画面不卡，只是"慢"） | 几乎一定是 `--max-fps` 设得太接近链路速率：先 `curl http://localhost:8080/vision/maxfps/0`，右窗应立刻从 ~9.8 fps 跳到 ~18.5 fps（QVGA 实测） |
| 推理比预期慢 | 确认 `--yolo-threads 2`（4 线程在本机**更慢**）；`--backend opencv` 在 192 输入下最快（60 ms）；用 `host/bench_detector.py` 复测 |
| 热力图太"清楚" / 太糊 | 调 `--block`（默认 6；12 以上检测器就完全认不出）和 `--box-render {blur,clear,heat,black}` |
| 页面打开但是黑框 | 看 `pre` 里的固件日志；再 `curl /snapshot` 确认服务端本身有图 |
| 找不到串口 | `../.venv/bin/python host/camera_server.py --list-ports` |
| **重启服务后分辨率变回 QVGA** | 这是正常的：CH340 打开串口时会通过 DTR/RTS 复位 ESP32，固件重新初始化后回到默认分辨率。用 `curl http://localhost:8080/cmd/next_size` 再切回去即可（该设置在改动前一直有效） |
| 服务启动瞬间 ESP32 会重启一次 | 同上，属预期行为，不是故障 |

---

## 9. 串口私有协议

```
帧格式（ESP32 → Pi，UART0 / USB）：
  ┌────────┬──────────────────┬────────────────────┐
  │ AA 55  │ uint32 LE  长度   │ JPEG 数据 (n 字节) │
  └────────┴──────────────────┴────────────────────┘

指令（Pi → ESP32，ASCII 单字节 + '\n'）：
  C = 连续推流（start）      S = 停止（stop）
  T = 拍单帧（single）       I = 下一分辨率（next_size）
  F = 报告状态               R = 重启摄像头（reset）

固件以 ASCII 行输出日志，Pi 端直接转显到网页上，例如：
  [esp32] CAM_OK xclk=20000000 sensor=OV3660 pid=0x3660
  [esp32] ESP32CAM_READY fw=1.0 mac=04CC78BD2A58 psram=yes heap=267884 size=QVGA 320x240
```

采用 `AA 55` 魔数 + 长度前缀，即使中途丢字节也能在下一次同步时自动重新对齐；
链路上层用 `bad_frames` 统计校验失败次数。

---

## 10. 依赖环境

* 树莓派 4B（4 核 A72 @1.8 GHz，8 GB），Debian 13 (trixie) aarch64，
  用户 `pi` 属于 `dialout` 组。
* 项目内 Python venv：`/home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream/.venv`
  * **原有**：Flask 3.1.3、Pillow 12.3、pyserial 3.5、esptool 5.5.0
  * **新增（视觉运行必需）**：
    * `numpy` 2.5.3
    * `opencv-python-headless` 4.14.0（**故意锁 4.x**，OpenCV 5 有大版本 API 变更）
    * `onnxruntime` 1.31.0（CPU EP；本机 ORT 无 XNNPACK/ACL EP）
  * **仅导出模型时需要**（`tools/export_models.sh` 自动处理）：
    * `torch` 2.14.1**+cpu** / `torchvision` 0.29.1**+cpu**
      必须用 `--index-url https://download.pytorch.org/whl/cpu`，
      否则默认 PyPI wheel 会拖进约 2 GB 的 NVIDIA CUDA 运行时（树莓派用不到）
    * `ultralytics` 8.4.174（用 `--no-deps` 装，避免它把 `opencv-python` 换成 GUI 版）
* 项目内 Arduino 工具链：`arduino-cli` + `esp32:esp32@3.3.12`。
* 查看环境：`VNC 桌面 → 浏览器 → http://localhost:8080/`
  （本机为 Wayland + wayvnc，无 X11 `DISPLAY`，所以用浏览器而非 `xdg-open` 更省事）

### 安装命令

```bash
cd ~/.cline/data/workspaces/chat/esp32cam-usb-stream

# 1) 运行时依赖
./.venv/bin/pip install 'opencv-python-headless<5' numpy onnxruntime

# 2) 导出模型所需（含 CPU-only torch）
./tools/setup_vision.sh

# 3) 导出 192/256/320 模型
./tools/export_models.sh
```

也可以只装运行时（`./tools/setup_vision.sh --runtime-only`），
然后手动把别人导出好的 `yolov8n-<N>.onnx` 放进 `models/`。

### 已知限制

* 本 Pi 4 的 CPU 只有 NEON 基线（无 `ASIMDHP` fp16 算术），
  也没有可用的 GPU / NPU，所以 YOLOv8n 在 320 输入下 ~217 ms 已是硬地板。
  真要更高帧率只能换更小的模型（如 YOLOv8n-pose 之类裁剪版）或加硬件加速器。
* `applyColorMap` 的热力图会**保留几何轮廓**（这正是它比纯遮挡"友好"的原因），
  因此它仍是可被现代检测器部分识破的弱隐私手段。要更强隐私请用
  `--block 12` 以上、`--privacy-mode thermal` 或 `--box-render black`。
