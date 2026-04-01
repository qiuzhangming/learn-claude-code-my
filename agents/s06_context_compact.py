#!/usr/bin/env python3
# 运行骨架：上下文压缩，让长会话可以持续运行。
"""
s06_context_compact.py - 上下文压缩

这里实现三层压缩流水线，让 Agent 在长会话里尽量“边忘边干”：

    Every turn:
    +------------------+
    | Tool call result |
    +------------------+
            |
            v
    [Layer 1: micro_compact]        (silent, every turn)
      Replace non-read_file tool_result content older than last 3
      with "[Previous: used {tool_name}]"
            |
            v
    [Check: tokens > 50000?]
       |               |
       no              yes
       |               |
       v               v
    continue    [Layer 2: auto_compact]
                  Save full transcript to .transcripts/
                  Ask LLM to summarize conversation.
                  Replace all messages with [summary].
                        |
                        v
                [Layer 3: compact tool]
                  Model calls compact -> immediate summarization.
                  Same as auto, triggered manually.

关键点："Agent 可以有策略地遗忘，从而持续工作。"

如果你是初学者，可以把这个文件理解成：
"聊天记录太长了，Agent 需要定期收拾内存。"

这里的关键不是“删除信息”，而是“分层保留信息”：

1. 最近、最重要的细节尽量保留
2. 较老、较长的工具输出先压缩成摘要占位
3. 实在太长时，把完整历史落盘，再生成一份新的摘要上下文

所以它很像人做笔记：

- 手边最近的草稿先保留
- 太久前的细节折叠一下
- 最后整理成总结，继续干活
"""

import json
import os
import subprocess
import time
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 的意思是：允许 .env 里的值覆盖进程中原有的同名环境变量。
# 这通常用于本地开发场景，确保项目按当前目录下的 .env 配置运行。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 可以当成“环境变量字典”来理解。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的效果是：
    # 如果找到这个键就删除；如果没找到，就返回 None，不抛异常。
    # 因为传了第二个参数 None，所以这里属于一种安全删除写法。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 这里只需要一个非常简单的 system prompt，
# 因为重点不在“能力新增”，而在“上下文如何被压缩”。
SYSTEM = f"You are a coding agent at {WORKDIR}. Use tools to solve tasks."

# 超过这个粗略阈值时，触发自动整段压缩。
THRESHOLD = 50000

# 完整转录会先保存到磁盘，防止压缩后彻底丢失原始细节。
TRANSCRIPT_DIR = WORKDIR / ".transcripts"

# 静默压缩时，最近几条工具结果会优先保留。
KEEP_RECENT = 3

# 某些工具结果更像“参考资料”，不应该轻易压缩。
PRESERVE_RESULT_TOOLS = {"read_file"}
def estimate_tokens(messages: list) -> int:
    """
    粗略估算 token 数，按大约 4 个字符折算 1 个 token。

    这不是精确 tokenizer，只是一个足够便宜的近似值，
    用来判断“现在是不是快要撑爆上下文了”。
    """
    return len(str(messages)) // 4


# -- 第一层：micro_compact，把较旧工具结果替换成占位符 --
def micro_compact(messages: list) -> list:
    """
    清理较旧的工具输出，优先保留最近结果和 read_file 内容。

    这一层的目标不是总结整个会话，
    而只是把“已经没那么重要的长输出”换成占位提示。

    可以把它理解成“轻量瘦身”：
    - 不改对话整体结构
    - 不删除整条消息
    - 只动较早的 tool_result
    - 把长输出替换成简短说明

    这样做的好处是：
    1. 最近几轮上下文仍然完整，模型不会突然失忆
    2. 旧工具结果占用的 token 会明显下降
    3. 从消息结构上看，历史仍然是连续的，只是旧内容被缩短了
    """
    # 第一步：先把历史里所有 tool_result 找出来。
    # 这里收集的不只是结果文本，还连同它在 messages 里的位置一起记住，
    # 因为后面需要“原地修改”那条消息，而不是新建一份独立副本。
    tool_results = []
    for msg_idx, msg in enumerate(messages):
        if msg["role"] == "user" and isinstance(msg.get("content"), list):
            for part_idx, part in enumerate(msg["content"]):
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    tool_results.append((msg_idx, part_idx, part))

    # 如果 tool_result 总数本来就不多，就完全不压缩。
    # KEEP_RECENT 表示“最近多少条工具结果要完整保留”。
    # 当总量都没超过这个阈值时，压缩收益太小，直接保持原样更合适。
    if len(tool_results) <= KEEP_RECENT:
        return messages

    # 第二步：建立 tool_use_id -> 工具名 的映射。
    # 原因是 tool_result 自己通常只带 tool_use_id，
    # 但我们最终想生成的占位符最好能写出“之前调用过什么工具”，
    # 比如 `[Previous: used bash]`，这样模型后面读到时还能知道旧结果的大致来源。
    tool_name_map = {}
    for msg in messages:
        if msg["role"] == "assistant":
            content = msg.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if hasattr(block, "type") and block.type == "tool_use":
                        tool_name_map[block.id] = block.name

    # 第三步：只考虑“较早”的工具结果。
    # `tool_results[:-KEEP_RECENT]` 的意思是：
    # 把最后 KEEP_RECENT 条最近结果排除掉，只动更老的那些。
    # 这是为了尽量保住当前工作记忆，让模型还能看到最近几步到底发生了什么。
    to_clear = tool_results[:-KEEP_RECENT]
    for _, _, result in to_clear:
        # 如果结果不是字符串，或者本来就很短，就不值得压。
        # 因为这类内容占用不了多少上下文，压缩收益很低，
        # 反而可能把少量仍有价值的信息也一起模糊掉。
        if not isinstance(result.get("content"), str) or len(result["content"]) <= 100:
            continue

        # 每个 tool_result 都能通过 tool_use_id 对应回它来自哪次工具调用。
        # 如果找不到对应记录，就退化成 unknown。
        tool_id = result.get("tool_use_id", "")
        tool_name = tool_name_map.get(tool_id, "unknown")

        # 有些工具结果更像“长期参考材料”，不应该轻易压缩。
        # 例如 read_file 的结果经常就是当前推理所依赖的源码或文档片段。
        # 如果把它压掉，模型后面往往还得重新读一次文件，反而更浪费。
        if tool_name in PRESERVE_RESULT_TOOLS:
            continue

        # 真正执行压缩时，不是删除整条 tool_result，
        # 而是把原来的长文本替换成一个很短的占位说明。
        # 这样模型仍然能知道：
        # “这里以前执行过某个工具，并且有过结果”
        # 只是具体长输出已经不再保留全文。
        result["content"] = f"[Previous: used {tool_name}]"

    # 这里返回的虽然还是 messages，
    # 但注意：上面对 result["content"] 的修改其实已经直接改到了原列表内部。
    # 所以这个函数本质上是“原地压缩”，return 只是把同一个对象继续传下去。
    return messages


# -- 第二层：auto_compact，把完整会话落盘后再整体摘要 --
def auto_compact(messages: list) -> list:
    """
    把完整会话落盘，再生成一份可继续工作的摘要历史。

    这一层和 micro_compact 不同：
    - micro_compact 只是局部替换旧工具结果
    - auto_compact 则是把整段长历史“折叠”成一份摘要

    之所以要先落盘再压缩，是因为：
    1. 原始细节可能以后还需要回查
    2. 压缩后的 messages 不再保存完整历史
    3. 如果不先存档，很多上下文会彻底丢失

    最终返回的新消息列表会非常短，
    后续模型继续工作时，将主要依赖这份摘要而不是完整历史。
    """
    # 第一步：确保转录目录存在。
    # 完整历史会被保存到 `.transcripts/` 里，作为压缩后的“长期记忆备份”。
    TRANSCRIPT_DIR.mkdir(exist_ok=True)

    # 用时间戳生成一个唯一转录文件名，避免多次压缩互相覆盖。
    transcript_path = TRANSCRIPT_DIR / f"transcript_{int(time.time())}.jsonl"

    # 第二步：把当前完整 messages 逐条写入 jsonl 文件。
    # 这里每行都是一条 JSON，便于后面人工查看或程序重新读取。
    # `default=str` 的作用是：
    # 如果某些对象不能直接 JSON 序列化，就先退化成字符串，避免存档失败。
    with open(transcript_path, "w") as f:
        for msg in messages:
            f.write(json.dumps(msg, default=str) + "\n")

    # 这条打印是给人看的，提醒你完整转录已经被保存到了哪里。
    print(f"[transcript saved: {transcript_path}]")

    # 第三步：把当前会话历史转换成一段长文本，交给模型做摘要。
    # 这里没有把整份 transcript 文件重新喂给模型，而是只取序列化后末尾 80000 个字符。
    # 这样做是一个务实折中：
    # - 最近内容通常最相关
    # - 如果把全部历史再塞给模型，压缩本身就可能再次超出上下文
    conversation_text = json.dumps(messages, default=str)[-80000:]

    # 这里单独发起一次摘要请求，让模型提炼“继续工作最需要知道的信息”。
    # 提示词里要求保留三类关键内容：
    # 1. 已完成了什么
    # 2. 当前处于什么状态
    # 3. 过程中做过哪些关键决策
    response = client.messages.create(
        model=MODEL,
        messages=[{"role": "user", "content":
            "Summarize this conversation for continuity. Include: "
            "1) What was accomplished, 2) Current state, 3) Key decisions made. "
            "Be concise but preserve critical details.\n\n" + conversation_text}],
        max_tokens=2000,
    )

    # 提取模型返回的摘要正文。
    summary = response.content[0].text

    # 第四步：用一条新的“摘要消息”替换原来的整段长历史。
    # 这里不是把摘要追加到旧历史后面，而是直接返回一份新的短 messages。
    # 这样下一轮再发给模型时，上下文体积会立刻大幅下降。
    #
    # 消息里同时保留 transcript 路径，是为了：
    # - 告诉人类完整记录保存在哪里
    # - 也给模型一个“如果以后需要，可重新读取该文件”的线索
    return [
        {"role": "user", "content": f"[Conversation compressed. Transcript: {transcript_path}]\n\n{summary}"},
    ]


# -- 工具实现 --
def safe_path(p: str) -> Path:
    """确保路径访问被限制在工作区内。"""
    # 先用 `WORKDIR / p` 做路径拼接。
    # 这里的 `/` 是 Path 类型的语法糖，表示“把这两段路径接起来”。
    # `.resolve()` 则会把拼好的路径解析成规范绝对路径，
    # 例如把 `../` 这种跳目录写法真正展开。
    path = (WORKDIR / p).resolve()
    # `is_relative_to(WORKDIR)` 用来检查解析后的路径是否仍属于工作区。
    # 如果检查失败，就说明这条路径已经跑到工作区外面去了。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并阻断显著危险的操作。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
def run_read(path: str, limit: int = None) -> str:
    """读取文件，并支持按行限制返回量。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """写入文件内容。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本精确替换文件内容。"""
    try:
        fp = safe_path(path)
        content = fp.read_text()
        if old_text not in content:
            return f"Error: Text not found in {path}"
        fp.write_text(content.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"
TOOL_HANDLERS = {
    # `compact` 工具本身不直接压缩；
    # 它只是让主循环知道“本轮结束后要立刻做一次 manual compact”。
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "compact":    lambda **kw: "Manual compression requested.",
}
TOOLS = [
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "read_file", "description": "Read file contents.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "write_file", "description": "Write content to file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "edit_file", "description": "Replace exact text in file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "compact", "description": "Trigger manual conversation compression.",
     "input_schema": {"type": "object", "properties": {"focus": {"type": "string", "description": "What to preserve in the summary"}}}},
]
def agent_loop(messages: list):
    """执行带自动/手动压缩能力的 Agent 循环。"""
    # 在条件成立时持续执行当前循环。
    while True:
        # 第一层压缩在每次 LLM 调用前执行，尽量静默回收上下文。
        micro_compact(messages)
        # 当上下文估算 token 超过阈值时，再触发整段压缩。
        if estimate_tokens(messages) > THRESHOLD:
            # 这里把结果打印到终端。
            print("[auto_compact triggered]")
            messages[:] = auto_compact(messages)

        # 压缩完成后，再把当前消息历史发给模型。
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        manual_compact = False
        for block in response.content:
            if block.type == "tool_use":
                if block.name == "compact":
                    # 这里只先记一个标记，不立即压缩；
                    # 这样本轮其它工具结果也能先回填进历史。
                    manual_compact = True
                    # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                    output = "Compressing..."
                else:
                    handler = TOOL_HANDLERS.get(block.name)
                    try:
                        # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                        output = handler(**block.input) if handler else f"Unknown tool: {block.name}"
                    except Exception as e:
                        # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                        output = f"Error: {e}"
                # 这里把结果打印到终端。
                print(f"> {block.name}:")
                # 这里把结果打印到终端。
                print(str(output)[:200])
                # 这里把本轮工具结果加入结果列表。
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
        # 第三层由模型显式触发，通常用于它主动判断上下文该收缩了。
        if manual_compact:
            # 这里把结果打印到终端。
            print("[manual compact]")
            messages[:] = auto_compact(messages)
            return
if __name__ == "__main__":
    # history 是当前还在上下文中的消息历史；
    # 如果发生压缩，它会被摘要后的新内容替换。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms06 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都视为结束当前 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 把本轮用户消息加入历史，再进入带压缩逻辑的 Agent 循环。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 压缩后最后一条仍然会是 assistant 的最终输出或摘要结果。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 额外空行提升终端可读性。
        # 这里把结果打印到终端。
        print()
