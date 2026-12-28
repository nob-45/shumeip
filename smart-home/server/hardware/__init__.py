"""真实硬件适配层。

每个传感器一个模块，互不依赖，坏了只影响自己那一项：

============  ==============================================================
``radar.py``  LD2410B 毫米波雷达：``/dev/serial0`` @ 256000 8N1（原始帧解析）
``env.py``    SHT40 温湿度 + ADS1115/MQ-7 一氧化碳：I2C（``smbus2``）
``water.py``  A02YYUW 超声波水位：USB 串口 @ 9600 8N1
``camera.py`` ESP32-CAM 串口 JPEG → YOLO → 脱敏热力图（复用 ``esp32cam-usb-stream``）
``bundle.py`` 汇总上面四路，缺哪路就用仿真值补哪路，并在 JSON 里明确标注
============  ==============================================================

设计原则
--------
* **永不因为硬件缺失而崩溃**：每个 reader 都是独立线程，打不开就带着原因重试；
  `HardwareBundle.apply()` 只覆盖“新鲜”的字段，其余保留仿真值并写进
  `simulated_fields`。
* **隐私边界不变**：`camera.py` 输出的是 `PrivacyFilter` 渲染后的 JPEG
  （热力图 + 模糊检测窗），原始帧不会离开该进程；它与 smart-home 原有
  `HeatmapRenderer` 一样，只通过 ``protocol.frame()`` 这一条出口。
* 所有阈值/端口/型号都可用命令行覆盖，见 ``python3 -m server --help``。
"""

from __future__ import annotations

from .bundle import HardwareBundle, HardwareError
from .env import Ads1115, EnvReader, SHT40, crc8_sensirion, mq7_ppm
from .radar import Ld2410Parser, Ld2410Reader, parse_frame
from .water import A02YYUWReader, parse_frame as parse_water_frame

__all__ = [
    "HardwareBundle",
    "HardwareError",
    "SHT40",
    "Ads1115",
    "EnvReader",
    "crc8_sensirion",
    "mq7_ppm",
    "Ld2410Parser",
    "Ld2410Reader",
    "parse_frame",
    "A02YYUWReader",
    "parse_water_frame",
]
