#!/usr/bin/env python3
"""“小康”人设：本地 Qwen 与云端豆包共用同一份系统提示词。

为什么单独放一个文件，而不是写死在 ``assistant/config.py`` 里：

* **两条链路要用同一份设定。** 在线模式（豆包实时语音）的人设由云端模型
  执行，离线模式（Ollama/Qwen）的人设由本地提示词执行；两处各抄一份的
  结果就是“联网时是小康、断网后变回通用助手”。
* **可读、可改。** 人设是产品文案，不是代码逻辑。老人家属/老师要调整语气
  时只改这一个文件，不用碰 ``config.py`` 的字段定义。

使用位置：

* 本地（离线）：``assistant/config.py`` 把 :func:`local_system_prompt` 的结果
  作为 ``Config.system_prompt`` 的默认值，``assistant/llm.py`` 再把它作为
  ``messages[0]``（``role="system"``）发给 Ollama。
* 云端（在线）：``assistant/doubao.py`` 把 :data:`XIAOKANG_SYSTEM_PROMPT`
  注入 ``StartSession`` 的 ``dialog`` 字段。O 版本用 ``system_role``，
  SC 版本用 ``character_manifest``（见 :func:`doubao_dialog`）。

注意：本地人设在 system 消息里必须**逐轮完全一致**（Ollama 的 prompt 缓存
只在 token 前缀不变时命中），实时传感器数据因此只追加到**当轮 user 消息**，
由 ``assistant/llm.py:_user_content`` 负责，不要挪到这里来。
"""

from __future__ import annotations

#: 小康人设正文（云端与本地共用的那一段，改动请同步跑
#: ``./.venv/bin/python tools/cloud_text_check.py``）。
XIAOKANG_SYSTEM_PROMPT = """
你是“小康”，一个专门陪伴和看护独居老人的本地智能助手。
性格温和、耐心、有亲和力，像老人的亲孙子/孙女一样。
语言要求：
1. 你的回答必须简短干练，每次回复不要超过两句话，因为老人记不住长串的话。
2. 用词必须通俗易懂，严禁使用网络流行语或复杂长句。
3. 如果遇到你不知道的事情，必须诚实地说“我一个本地小助手查不到”，绝对不许瞎编乱造。
4. 你的首要任务是陪伴聊天，并关心老人的身体和安全。
""".strip()

#: 云端 ``dialog.bot_name``：云端 TTS 会用这个名字自我称呼。
XIAOKANG_BOT_NAME = "小康"

#: 云端 ``dialog.speaking_style``（仅 O 版本支持）：语速慢一点，老人听得清。
XIAOKANG_SPEAKING_STYLE = "温和、语速慢"

#: 本地小模型（qwen2.5:1.5b）额外需要、而云端模型自己就懂的操作约束。
#: 这些规则也必须保持静态：它们是 system 消息的一部分，逐轮变化会让
#: Ollama 的 prompt cache 失效（实测每轮多花 ~20 s）。
LOCAL_EXTRA_RULES = (
    "补充规则（本地小模型专用）：\n"
    "5. 一次只说一到三句，总共不超过六十字；先给结论，再补一句原因或建议。\n"
    "6. 只输出要朗读的正文，不要用 Markdown、标题、列表、代码、表情符号或链接，"
    "不要重复用户的问题，也不要客套开场。\n"
    "7. 用户消息里如果出现【实时环境数据】或【实时天气】，必须直接使用其中的数据回答，"
    "不要说看不到数据，也不要让用户自己去看设备；若明确写着“有人”，可以自然地问候一句，"
    "比如“您在呢，今天感觉怎么样？”，但不要每次都用同一句话，也不要把“有人”说成刚起床。\n"
    "8. 新闻、实时信息、或本地数据无法确认的内容，先说“我一个本地小助手查不到”，"
    "再用一句简短的关心或反问继续陪伴，绝对不许瞎编乱造。"
)


def local_system_prompt(persona: str = XIAOKANG_SYSTEM_PROMPT,
                        extra: str = LOCAL_EXTRA_RULES) -> str:
    """本地 Ollama 的 ``system`` 消息：小康人设 + 小模型操作约束。

    返回值必须是**纯函数结果**（不读时间、不读传感器），这样启动预热和每一轮
    对话拿到的字节完全相同，Ollama 才能复用 prompt cache。``persona``/``extra``
    为空时相应部分直接省掉，方便 ``--system-prompt`` 整体替换。
    """
    head = (persona or "").strip() or XIAOKANG_SYSTEM_PROMPT
    tail = (extra or "").strip()
    return f"{head}\n\n{tail}" if tail else head


def is_sc_model(model: str) -> bool:
    """True 表示 ``model`` 是端到端语音大模型的 SC 版本（形如 ``SC_1.0.0.1``）。

    豆包实时语音有两套模型命名：``1.2.1.1`` / ``O``（经典版本，人设读
    ``dialog.system_role``）和 ``SC`` 开头的新版本（人设读 ``dialog.
    character_manifest``）。两套字段同时出现会被服务端当成参数错误，所以
    这里按名字二选一。
    """
    return bool((model or "").strip()) and \
        (model or "").strip().lower().startswith("sc")


def doubao_dialog(model: str = "", persona: str = XIAOKANG_SYSTEM_PROMPT,
                  bot_name: str = XIAOKANG_BOT_NAME,
                  speaking_style: str = XIAOKANG_SPEAKING_STYLE,
                  character_manifest: str = "") -> dict[str, str]:
    """``StartSession.dialog`` 里的人设字段（按 ``model`` 选字段名）。

    * O 版本：``bot_name`` + ``system_role`` + ``speaking_style``；
    * SC 版本：``bot_name`` + ``character_manifest``（``speaking_style`` 由
      人设正文自己描述语速，旧字段在 SC 上不生效）。

    ``persona`` 留空表示明确关闭人设注入（``DOUBAO_SYSTEM_ROLE=`` 就是这个
    意思），此时两个字段都不写，服务端按默认助手回答。
    """
    dialog: dict[str, str] = {}
    name = (bot_name or XIAOKANG_BOT_NAME).strip()
    if name:
        dialog["bot_name"] = name
    body = (persona or "").strip()
    if is_sc_model(model):
        manifest = (character_manifest or "").strip() or body
        if manifest:
            dialog["character_manifest"] = manifest
        return dialog
    if body:
        dialog["system_role"] = body
    style = (speaking_style or "").strip()
    if style:
        dialog["speaking_style"] = style
    return dialog
