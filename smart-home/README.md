# 智护安康 · 智慧养老看护面板

「智护安康」智慧养老软件端，前端使用 Vue 3 + Vite + **Tailwind CSS v4**，拆分为四个独立页面；家庭 AI 助手名为「康康」。

| 页面 | 路由 | 内容 |
| --- | --- | --- |
| 摄像头 | `/#/camera` | 客厅实时画面、设备状态、隐私与存储说明、事件记录（已去掉存储仪表、分辨率/帧率等技术参数与录制计划） |
| 传感器 | `/#/sensors` | 温湿度趋势、舒适度仪表、环境与体征（温度、湿度、空气质量、心率、人体存在）、传感器列表与告警（已去掉阈值设置、光照/噪音、ECG 波形与在场分布） |
| AI 对话 | `/#/chat` | 只读的对话记录：会话列表、按文字 / 语音筛选、记录说明（已去掉 7 天柱状、消息条数与主题分布） |
| 告警 | `/#/alerts` | 告警中心：设备异常「先老人、后监护人」，危险事件（跌倒 / 心率不齐 / SOS）直达监护人，含通知浮层、处理时间线与监护人/社区联系人 |

> 前端可独立用内置样例值运行；接入树莓派后，摄像头页与传感器页会自动切换为 Python 服务推送的实时数据（见下方「实时数据」）。

## 运行

项目位于 `F:\test1_H\smart-home`。

开发模式（热更新）：

```powershell
cd F:\test1_H\smart-home
npm.cmd run dev
```

然后浏览器打开 <http://127.0.0.1:5173>。

> 本机 PowerShell 禁用了 `npm.ps1` 脚本，所以命令要用 `npm.cmd`（或直接双击 `启动项目.bat`，或在 cmd 里执行 `npm run dev`）。

构建 + 局域网预览：

```powershell
npm.cmd run build             # 构建到 dist（不带任何演示/模拟标识）
npm.cmd run preview           # 监听 0.0.0.0:4173
```

或直接双击 `一键演示.bat`。同一 Wi-Fi 下的手机可用 `http://<本机局域网IP>:4173` 打开。

## 实时数据（树莓派 WebSocket）

后端在 `server/`，纯 Python（`websockets` + `Pillow` + `numpy`）。默认走隐私模式：原始画面不离开树莓派；
用 `--source esp32` 则改为直连 ESP32-CAM、转发摄像头原始 JPEG（真实画面）：

- 1 Hz 推送传感器 JSON（温湿度、水箱、CO、心率、人体存在…）；
- 默认 15 fps 推送**热力图 JPEG**（Base64），服务端在本地把摄像头帧渲染成脱敏热力图后再编码，
  协议层校验并拒绝任何 `raw / rgb / pixels / original` 字段；
- `--source esp32` 时直连 ESP32-CAM（USB 串口 921600），`read()` 返回摄像头自己编码的 JPEG，
  不做热力图/脱敏，帧消息标记为 `privacy: "real_camera"`（前端据此显示「实时画面」）；
- 多客户端共享同一次渲染；无客户端或前端暂停时停止渲染（省 CPU）；
- 每客户端独立有界队列（默认 2），网络慢时丢旧帧而不是堆积内存；
- 支持令牌鉴权、ping/pong 心跳、暂停/恢复、`/health` 与 `/stats`。

启动：

```bash
cd /home/pi/smart-home
npm install                                # 首次
pip install websockets pillow numpy        # 首次
npm run build && npm run server            # 构建前端 + 启动（同时托管 dist）
```

启动后浏览器打开 `http://<树莓派IP>:8080/`。端口分工：

| 端口 | 用途 |
| --- | --- |
| 8000 | WebSocket 推流 `/ws`（`--port`） |
| 8080 | 构建后的静态网页 + `/health` `/stats`（`--http-port`） |
| 8443 | 同一个页面的 https 版本（`npm run server:https`，见下方「用 https 打开」） |

> 需要「使用本机（电脑）摄像头」时请用 https 地址（或 localhost / SSH 隧道），
> 明文 http 属于不安全上下文，浏览器会禁用摄像头；`npm run server:https` 会把
> 页面切到 `https://<树莓派IP>:8443/`，WebSocket 同步变 `wss`。

网页与推流端口不同时，前端会自动 `fetch('/health')` 读取 `ws_port` / `ws_path` 并连到正确端口，
无需手工配置；也可用 `VITE_WS_URL` 显式指定（例如经 Nginx 反代成同域 `/ws`）。

只跑后端、前端用 vite 开发（`vite.config.js` 已把 `/ws` 代理到 `127.0.0.1:8000`）：

```bash
npm run server:only       # 或 python3 -m server --port 8000
npm run dev               # http://127.0.0.1:5173
```

可选参数：`--token`（前端用 `VITE_WS_TOKEN` 对应）、`--fps`、`--sensor-hz`、`--source synthetic|image|mjpeg|camera|esp32`、
`--camera /dev/video0`、`--mjpeg-url`、`--web-root dist`、`--esp32-port`、`--esp32-rotate 0|90|180|270`、
`--esp32-privacy heatmap_only|real_camera`。
配置项也可写进 `.env`（参考 `.env.example`）。

看真实摄像头画面（默认热力图，网页里可切换）：

```bash
python3 -m server --web-root dist --source esp32 --fps 6 --esp32-rotate 90
```

`--esp32-rotate` 用来把装侧/装倒的摄像头转正（逆时针角度），旋转在服务端用 Pillow 完成。
`--source esp32` 默认 `--esp32-privacy heatmap_only`：热力图在树莓派本地渲染；
想在网页上看原始画面，用左侧「画面模式」切到「实时画面」（或启动时加
`--esp32-privacy real_camera`）。

自检（端到端，含多客户端共享渲染、暂停/恢复、鉴权拒绝、静态站点）：

```bash
npm run verify            # 或 python3 -m server.verify --web-root dist
```

### 摄像头还没接上？先用本机（电脑）摄像头

摄像头页左侧有开关「使用本机（电脑）摄像头」：打开后浏览器用 `getUserMedia`
直接采集当前这台电脑的摄像头，热力图在浏览器里用 Canvas 现算
（马赛克下采样 → 亮度 → 模糊/辉光 → 自动对比度 → Turbo 伪彩，参数与
`server/heatmap.py` 对齐），帧只在页面内存里转成 JPEG，**完全不上传**，
也不经过树莓派。关掉开关即回到服务端推送的热力图/原始画面，原有流程不变。

注意事项：

* 浏览器只允许**安全上下文**调用摄像头：`https://…`、`http://localhost` 或
  `http://127.0.0.1`。用 `http://<树莓派内网IP>:8080` 打开时摄像头会被直接禁用，
  任选一种解决方式（详见下一节「用 https 打开（推荐）」）：
  * **加 https**（一次配置长期有效，手机/平板同样适用）；
  * 在浏览器里把该源加入白名单：Chrome/Edge 设置里加
    `--unsafely-treat-insecure-origin-as-secure=http://<树莓派内网IP>:8080`
    （页面出错时会把这行原样提示出来）；
  * 在自己电脑上开 SSH 隧道 `ssh -L 8080:127.0.0.1:8080 pi@<树莓派IP>`，
    然后打开 `http://localhost:8080`（`localhost` 天生是安全上下文）。
* 首次打开要允许一次摄像头权限；拒绝后开关会在下方显示错误原因。
* 帧率固定 6 fps、320×240，和推流一致；`LOCAL` 角标表示当前帧来自本机。

### 用 https 打开（推荐，本机摄像头需要）

```bash
bash scripts/make-cert.sh          # 生成 certs/{ca.crt,server.crt,server.key}
npm run server:https               # = python3 -m server --web-root dist \
                                   #     --http-port 8080 --https-port 8443 \
                                   #     --tls-cert certs/server.crt --tls-key certs/server.key
```

* 启用 TLS 后页面只走 https（`--https-port`，不填就复用 `--http-port`），
  WebSocket 同步变 `wss`，前端无需改动；日志会打印最终地址。
* 证书 SAN 覆盖 `localhost`、本机主机名和内网 IP；换 IP/换 Wi-Fi 后重新跑一次脚本即可。
* 首次访问 `https://<树莓派IP>:8443/` 会提示证书不受信任，把 `certs/ca.crt` 导入
  「受信任的根证书」即可（Windows：双击 → 安装到「受信任的根证书颁发机构」；
  macOS：钥匙串 → 系统 → 始终信任；Linux：拷进 `/usr/local/share/ca-certificates/`
  后 `update-ca-certificates`，Chromium 还要 `certutil -d sql:$HOME/.pki/nssdb -A -t "C,," -n "ZHK" -i certs/ca.crt`）。
* 不想导入根证书也行：访问一次并点「继续前往」，再给浏览器加
  `--ignore-certificate-errors`（仅限自用机器，树莓派本机 kiosk 就是这么开的）。
* 只在自己电脑上用、又不想动证书，就退回 SSH 隧道方案：`http://localhost:8080`
  同样是安全上下文，摄像头能正常授权。

前端 `src/composables/useLiveFeed.js` 内置指数退避重连、心跳看门狗、`requestAnimationFrame`
帧合并、页面隐藏自动暂停，断线时页面自动回退到 `src/data/mock.js` 的演示数据。

## 部署到公网（免费静态托管）

项目已配置为**可直接部署的静态站点**（相对路径 + hash 路由 + `netlify.toml`），任选其一：

**A. Netlify（最省事，国内一般可访问）**

1. 打开 <https://app.netlify.com/drop>
2. 把 `F:\test1_H\smart-home\dist` 文件夹拖进页面
3. 等待几十秒，拿到 `https://xxx.netlify.app` 网址，发给任何人都能打开

**B. 腾讯云 / 阿里云 OSS（国内访问最快，需实名）**

1. 新建 OSS Bucket，读写权限设为「公共读」，开启「静态网站托管」并把默认首页设为 `index.html`
2. 把 `dist` 里的全部文件上传到 Bucket 根目录
3. 用 Bucket 的静态网站域名访问即可；正式对外需绑定已备案域名

**C. Vercel（有 Node 环境）**

```powershell
npx vercel --prod
```

> 国内网络对部分海外域名解析不稳定，正式对外建议 A 或 B。所有方案都只托管前端，数据互不同步。

## 目录结构

```
smart-home/
├─ index.html
├─ vite.config.js                # 构建 + /ws 开发代理（WS_PROXY）
├─ .env.example                  # VITE_WS_URL / VITE_WS_TOKEN / WS_PROXY
├─ netlify.toml                  # Netlify 部署配置
├─ package.json
├─ 启动项目.bat
├─ public/
│  └─ img/living-room.jpg        # 客厅画面占位图（无实时帧时显示）
├─ preview/                      # 四个页面的预览截图
├─ server/                       # 树莓派 Python 实时服务
│  ├─ __main__.py                # python3 -m server 入口
│  ├─ app.py                     # CLI / 鉴权 / 静态站点 / /health / /stats
│  ├─ hub.py                     # 客户端注册、队列、推流循环、暂停恢复、指标
│  ├─ protocol.py                # 协议版本 + 帧校验（heatmap_only / real_camera）
│  ├─ heatmap.py                 # 本地渲染热力图 → JPEG（Pillow + numpy）
│  ├─ sensors.py                 # 模拟 / 串口 JSON / JSON 文件 / 真实硬件 + SensorHub
│  ├─ sources.py                 # synthetic / image / camera / mjpeg / esp32（原始画面直通）
│  ├─ hw_selftest.py             # 硬件自检（离线解析测试 / --probe 现场读数）
│  ├─ hardware/                  # LD2410B、SHT40+ADS1115、A02YYUW、ESP32-CAM 适配层
│  │  ├─ radar.py                # LD2410 帧解析 + 串口线程（自动重连）
│  │  ├─ env.py                  # SHT40 CRC/换算、ADS1115 单端采样、MQ-7 ppm
│  │  ├─ water.py                # A02YYUW 4 字节帧解析 + 水位百分比
│  │  ├─ camera.py               # 复用 esp32cam-usb-stream：YOLO → 隐私热力图
│  │  └─ bundle.py               # 合并“仿真底稿 + 新鲜真实值”，标注 simulated_fields
│  └─ verify.py                  # 端到端自检脚本
├─ scripts/server-real.sh        # 用 esp32cam-usb-stream 的 .venv 以 --real 启动
└─ src/
   ├─ main.js
   ├─ App.vue                    # 顶栏 + 内容 + 底部 TabBar
   ├─ router.js                  # 四个页面路由（hash 模式）
   ├─ store.js                   # 设备 / 用户等全局状态
   ├─ alerts.js                  # 告警数据、分流规则、通知浮层、处理时间线
   ├─ composables/
   │  └─ useLiveFeed.js          # WebSocket 单例：重连 / 心跳 / 帧合并 / 暂停
   ├─ data/mock.js               # 演示数据（图表、传感器、聊天、告警…）
   ├─ styles/main.css            # Tailwind 入口 + @theme 字体 + 三栏布局工具类
   ├─ views/
   │  ├─ CameraView.vue
   │  ├─ SensorView.vue
   │  ├─ ChatView.vue
   │  └─ AlertView.vue
   └─ components/
      ├─ WaterBackground.vue     # 全屏水面 shader 背景（@paper-design/shaders）
      ├─ AppHeader.vue           # 顶栏：品牌、当前页面、连接状态（实时 fps）、头像
      ├─ BottomTabs.vue          # 底部 TabBar（告警角标）
      ├─ AppIcon.vue             # 统一线性图标（内联 SVG）
      ├─ PanelCard.vue           # 白色卡片容器（标题 / 副标题 / 操作区）
      ├─ AlertToaster.vue        # 告警通知浮层（老人端 / 监护人端）
      ├─ LineChart.vue           # 自适应折线面积图（悬停提示，支持实时时间轴）
      ├─ GaugeRing.vue           # 环形仪表
      ├─ CameraFeed.vue          # 热力图画面 + HUD（LIVE / 隐私角标 / fps / 延迟 / 暂停）
      ├─ AlertList.vue           # 事件 / 告警列表
      ├─ PresenceRadar.vue       # 人体存在雷达（扫描扇区 / 距离点 / 无人待机态）
      └─ ToggleSwitch.vue        # 开关
```

## 设计说明

- **技术栈**：Vue 3 + Vite 6 + Tailwind CSS v4（通过 `@tailwindcss/vite` 插件接入，无需 tailwind.config 文件）。
- **页面骨架**：64px 悬浮顶栏（`fixed`，透明 + `backdrop-blur-sm`，文字 `text-slate-800` + `drop-shadow-sm`）+ 内容区 + 普通文档流的底部 TabBar（同样透明、无边框，仅靠投影保证可读）；主内容区用 `pt-16` 让出顶栏高度。三栏布局由 `src/styles/main.css` 里的 `.page-grid / .col-stack` 控制。
- **卡片规范**：`bg-white` + `rounded-2xl` + `border-slate-200/60` + `shadow-[0_2px_12px_-4px_rgba(0,0,0,0.04)]`，统一封装在 `PanelCard.vue` 的 `.surface` 工具类。
- **背景**：页面背景由 `WaterBackground.vue` 提供，使用 `@paper-design/shaders` 的 `waterFragmentShader` 全屏渲染（WebGL）。**不使用任何图片**——传入 1×1 全透明纹理，让 shader 只输出纯水波与焦散光影（`colorBack #448bab`、`highlight #b5e8bd`、`highlights 1`、`layering .42`、`waves .5`、`caustic 0`、`size 1.9`、`scale .76`、`speed 1.24`）。
- **背景可读性**：canvas 做 `saturate(.72) brightness(1.06)` 压色提亮，再叠一层 62%–86% 的 `slate-50` 渐变薄纱（`.water-veil`）；卡片本身保持 `bg-white`，文字对比度不受影响。
- **传感器联动**：传感器页右侧三张卡片悬停时放大到 103%，单击后左侧 `Tmart Home` 的折线图切换到对应数据（温度 / 湿度 / 空气质量），标题、数值与曲线配色同步变化；三张卡片分别使用琥珀、天蓝、薄荷底色。
- **卡片点击放大**：传感器页四张卡片（趋势、环境与体征、传感器、告警记录）点击后**留在原位**，整卡按同一个比例做 X/Y 等比缩放（`scale = min(宽度目标/原宽, 可用高度/原高)`），放大列按卡片实际视觉宽度重排、其余两列按原比例让位；高度受视口限制以保证整卡可见，因此左侧较高的趋势卡约放大 1.2 倍、其余卡片可放大到 1.4–1.5 倍。再点一次或按 Esc 还原，小屏（≤1100px）不启用。
- **模块内放大**：环境与体征里的 4 个数据块（2×2 网格）和传感器卡里的 3 条数据（纵向网格）可单独点击，被点的模块所在行/列权重变大、其余模块被压缩，形成“放大自己、挤压邻居”的便当格效果；压缩时自动隐藏次要说明，避免溢出。
- **折线图动画**：曲线不画数据点圆点，只保留折线与面积；切换传感器时折线按归一化坐标从旧形状平滑变形到新形状（520ms），图表不重建、不淡入，下方时间刻度保留。
- **降级**：WebGL 不可用时自动回落到静态冷灰渐变；`prefers-reduced-motion` 下动画速度设为 0，只渲染一帧。
- **数字与字体**：指标统一 `font-mono` + `tabular-nums` + `font-bold`（`.num` 工具类），字号拉开对比（如 86% 用 `text-5xl`，辅助信息 `text-[11px]`）。
- **状态色**：正常 `emerald`、告警 `rose`、提醒 `amber`、信息 `sky`；标签使用 10% 透明度的浅底 + 深色文字。
- **图标**：全部为内联 SVG（`AppIcon.vue`），随 `currentColor` 变色，不依赖图标库。
- **断点**：≤1320px 收紧间距，≤1100px 两栏，≤820px 单栏；1440×900 与 1708×961 下三栏内容均不溢出。
- 已适配 `prefers-reduced-motion`。

## 精简说明（去掉了什么）

按养老场景的实际价值，本轮移除了这些「看起来专业、实际低价值」的数据：

| 位置 | 移除内容 | 原因 |
| --- | --- | --- |
| 摄像头 | 存储占用仪表、分辨率 / 帧率 / 编码 / 延迟 | 运维参数，家属与老人不看 |
| 摄像头 | 录制计划、夜视 / 侦测 / 对讲 / 追踪四个开关 | 误配风险高，改为「智能增强」一个开关 + 隐私说明 |
| 摄像头 | REC / RFC / 2K 等技术角标 | 术语噪音，改为「仅家人可见」 |
| 传感器 | 阈值设置卡、光照 / 噪音指标 | 对养老决策价值低 |
| 传感器 | 实时 ECG 波形、置信度、在场分布柱状图 | 非医疗级数据，容易造成「医疗监护」误解 |
| 传感器 | 设备联动四路开关 | 高龄用户误触风险高 |
| 对话 | 7 天记录柱状图、消息条数、主题分布 | 运营视角，不是使用者需要的 |
| 全局 | 分享 / 更多 / 账户三个占位图标 | 无实际功能 |

## 可交互的部分

- 底部 TabBar 切换页面，告警 Tab 上实时显示未处理数量。
- 摄像头页：「智能增强」开关；画面悬停出现抓拍 / 全屏按钮。
- 传感器页：图表悬停查看数值；心率 / 人体存在展示模拟体征（心率标注「参考值，不用于医疗诊断」）。
- 对话页：只读记录浏览——切换会话、按「全部 / 文字 / 语音」筛选、播放语音记录（仅演示动效），页面没有输入框、发送按钮和录音功能。
- 告警页：切换「监护人端 / 老人端」视角；模拟四类告警；确认 / 接单 / 升级 / 标记处理；查看完整通知时间线。

## 告警与通知规则

告警逻辑集中在 `src/alerts.js`，页面在 `src/views/AlertView.vue`，通知浮层为 `src/components/AlertToaster.vue`。

**设备异常（warning）：先老人，后监护人**

1. 触发后只推送**老人端**（浮层 + 列表「待老人确认」），并开始倒计时；
2. 老人点「我知道了」→ 记录「老人已确认」，同步一条**非紧急**通知给监护人；
3. 超时未确认（演示环境 12 秒，正式建议 60 秒）→ 自动**升级监护人 + 社区**，监护人端收到升级提醒；
4. 监护人可以「立即升级」手动加速，「接单处理」后进入处理中，最后「标记已处理」。

**危险事件（critical：跌倒 / 心率不齐 / 一键 SOS）：直达监护人**

1. 识别后**立即**向主监护人发送 SOS（App 推送 + 电话），并同步社区值班，同时通知老人端「已通知家人」；
2. 监护人「接单处理」→ 老人端收到「家人已接单」；
3. 处理完成后关闭告警，全过程写入时间线（谁在什么时间做了什么）。

**演示方式**

- 告警页左栏「模拟告警」可触发四类事件，观察浮层出现在哪个端、倒计时如何升级；
- 右上角可切换「监护人端 / 老人端」，两端的列表文案与可用操作不同；
- 顶栏「告警」标签实时显示未处理条数。

> 说明：当前为前端模拟，推送 / 电话 / 短信通道均为界面演示，未接真实网关；医院 / 社区联动、报警责任与 SLA 需在接入时另行定义。

## 心率与人体存在数据

两块数据都定义在 `src/data/mock.js`，页面部分见 `src/views/SensorView.vue`：

```js
heartRate: {
  bpm: 72, resting: 64, avg: 71, min: 58, max: 96,
  status: '正常', updated: '刚刚', source: '毫米波雷达'
}

presence: {
  detected: true, distance: 2.4, zone: '客厅 · 沙发区域',
  duration: '12 分钟', lastActive: '18 秒前',
  sensor: '毫米波雷达 + PIR'
}
```

- **心率**（中栏体征卡）：BPM、静息 / 今日均 / 区间，并明确标注「参考值，不用于医疗诊断」；不再画实时心电波形。
- **人体存在**（中栏体征卡）：雷达扫描图 +「有人 / 无人」、约 2 m、区域、停留时长、最近活动；无人时雷达停止扫描（`detected: false`）。
- 接入真实设备时，把 `bpm` 等换成设备上报值即可，不要在界面上宣称医疗级监测。

## 对话记录（只读）

对话页只做「记录浏览」，不包含发送消息、语音录制、快捷指令等聊天交互。数据结构在 `src/data/mock.js`：

```js
chatSessions: [
  {
    id: 1, title: '客厅温湿度与灯光', date: '今天', time: '20:08',
    messages: [
      { from: 'user' | 'assistant', kind: 'text' | 'voice' | 'card' | 'stat', time, text, ... }
    ]
  },
  ...
]

chatOverview: { sessions, messages, voice, lastAt, savedAt, retention }
```

- 中间窗口按选中的会话渲染历史消息，从第一条开始阅读，支持「全部 / 文字 / 语音」筛选；语音记录可点击播放（当前只有动效，未接真实音频）。
- 左栏是助手信息与记录说明（保存位置、保留时长、最近同步）；右栏是会话列表与设备提醒。
- 接入真实记录时，把 `chatSessions` 换成后端返回的会话数组即可，视图无需改动。

## 接入真实硬件（可选）

默认跑仿真数据；加 `--real` 后并行接入四路真实硬件，**哪一路没接上就单独回退仿真**，并在数据里标注，不会把仿真值悄悄当成真机数据。

| 通道 | 型号 | 接口 | 关键参数 |
| --- | --- | --- | --- |
| 人体存在 | LD2410B 毫米波雷达 | UART `/dev/serial0` 256000 | `--radar-port` `--radar-baud` |
| 温湿度 | SHT40 | I2C `0x44` | `--sht40-addr` `--i2c-bus` |
| 一氧化碳 | MQ-7 + ADS1115 | I2C `0x48` 的 `A0` | `--co-driver` `--ads-addr` `--co-channel` `--co-r0` `--co-divider` |
| 水位 | A02YYUW 超声波 | USB 串口 9600 | `--water-port` `--tank-depth-cm` `--water-offset-cm` `--tank-litres` |
| 画面 | ESP32-CAM + YOLOv8n | USB 串口 921600 | `--esp32-dir` `--esp32-model` `--privacy-mode` |

接线与系统设置：

- 雷达：5V / GND，雷达 TX→GPIO15(RXD)、RX→GPIO14(TXD)；`/dev/serial0` 需要 `enable_uart=1` 且关闭串口登录（`sudo raspi-config nonint do_serial_hw 0` + `do_serial_cons 1`）。
- SHT40：3V3 / GND / SCL(GPIO3) / SDA(GPIO2)；`sudo raspi-config nonint do_i2c 0` 后重启，`i2cdetect -y 1` 应看到 `0x44`。
- MQ-7 负载电压会超过 3.3V，**必须分压**再接 ADS1115 `A0`；`--co-divider 2` 表示真实电压 = ADC 读数 × 2，`--co-r0` 需在洁净空气中标定后再用。
- A02YYUW 只需 TX→USB-TTL 的 RX；量程 30–4500 mm，用 `--tank-depth-cm` 把测距换成水位百分比。
- 画面默认 `heatmap_boxes`：先在**原始帧**上跑 YOLO，再整体转成热力图，服务端只输出热力图 JPEG，原始画面不出进程。
- 想看真实画面：`--source esp32`（直连串口转发原始 JPEG，标记 `real_camera`），
  `--esp32-rotate` 可把画面转正；此时画面只在局域网内传输，不再做脱敏。

依赖与启动：

```bash
pip install pyserial smbus2      # 雷达/水位用 pyserial，温湿度/CO 用 smbus2
npm run server:real              # = bash scripts/server-real.sh --port 8000 --web-root dist
```

`scripts/server-real.sh` 会优先使用 `esp32cam-usb-stream/.venv`（里面装了 opencv + onnxruntime），可用 `ZHK_PYTHON` / `ZHK_ESP32_DIR` 覆盖。

自检与状态：

```bash
python3 -m server.hw_selftest          # 离线：合成帧解析 / CRC / 换算 / 降级 / 关闭路径，20 项
python3 -m server.hw_selftest --probe  # 现场：每秒打印各路真实读数与缺失原因
```

- 启动日志会逐条打印 `硬件未就绪 · 通道(型号)：原因`（权限不足 / 串口被占用 / I2C 无响应等）。
- `/health` 新增 `mode`（`real` / `demo`）、`video.real`、`sensors.hardware`、`hardware_missing`。
- 前端传感器卡片只显示「实时数据 / 未连接」，页面不再出现演示版/模拟数据字样；`/health` 的 `mode` 仍如实区分 `real` / `demo`。
- `--no-radar` / `--no-env` / `--no-water` 单路关闭；`--no-sim-fallback` 表示宁可启动失败也不用仿真数据（适合真机验收）。

降级与退出行为（旧版/未接传感器不会拖垮服务）：

- 温湿度/CO 与水位是**可选通道**：未接入时只提示一次
  `可选通道降级为仿真值（不影响其它通道，接上后自动恢复）：…`，
  然后每 5 分钟静默重试，接口里对应字段仍是仿真值并在 `simulated_fields` 中标出。
- 雷达、画面同理：单路失败只影响自己，其余照常推送。
- 端口被占用（WS 或网页端口）时记一条
  `无法监听 …（端口被占用时可用 --port 换一个）` 并以退出码 **1** 结束，
  不再打印 traceback；`--no-sim-fallback` 且无任何真实数据时退出码 **2**。
- 关闭路径（Ctrl-C / SIGTERM / 端口冲突 / 初始化失败）是幂等的：任一步出错只记
  `关闭 … 时出错（已忽略）`，并会顺手清理 ESP32-CAM 的 YOLO 子进程，
  避免“日志已打印已退出、进程却卡住不退”的情况。

## 替换为真实数据 / 真实画面

1. 画面：把 `public/img/living-room.jpg` 换成真实截图，或在 `CameraView.vue` 中给 `<CameraFeed :src="...">` 传入摄像头快照 / HLS 播放器的截图。
2. 数据：修改 `src/data/mock.js`，或把各视图中的常量换成接口请求（例如 `onMounted` 里 `fetch('/api/...')`）。
3. 云端：当前没有云端页面；新增页面时在 `src/router.js` 注册路由，底部 TabBar 会自动读取 `navRoutes`。

## 素材说明

- 客厅画面取自你提供的参考设计稿中的监控区域，作为本地演示占位图使用；正式项目请替换为自家摄像头的画面。
- 用户头像与 Amartic 头像为内联 SVG / 参考图裁切，仅用于演示。
