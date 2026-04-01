#!/usr/bin/env python3
# 运行骨架：上下文隔离，避免主模型的思路被子任务污染。
"""
s04_subagent.py - 子 Agent

创建一个带全新 `messages=[]` 的子 Agent。子 Agent 在自己的上下文里工作，
与父 Agent 共享文件系统，但只把摘要结果返回给父 Agent。

    Parent agent                     Subagent
    +------------------+             +------------------+
    | messages=[...]   |             | messages=[]      |  <-- fresh
    |                  |  dispatch   |                  |
    | tool: task       | ---------->| while tool_use:  |
    |   prompt="..."   |            |   call tools     |
    |   description="" |            |   append results |
    |                  |  summary   |                  |
    |   result = "..." | <--------- | return last text |
    +------------------+             +------------------+
              |
    父 Agent 的上下文保持干净。
    子 Agent 的上下文在任务结束后直接丢弃。

关键点："把任务拆到独立循环里，上下文隔离就顺带得到了。"

如果你是初学者，可以把这个文件理解成：

- 父 Agent 负责总任务
- 子 Agent 负责某个子问题
- 父子共用同一个文件系统
- 但不共用完整消息历史

这里最重要的思想是“隔离”。

为什么要隔离？
因为有些子任务会产生很多中间步骤，例如：

- 大量搜索
- 反复读取文件
- 长时间试错

如果把这些过程全塞回父 Agent 的上下文，主线程会越来越乱。
所以这里选择：
让子 Agent 自己折腾，最后只给父 Agent 一个摘要。
"""

import os
import subprocess
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 的意思是允许 .env 中的值覆盖当前进程里已有的同名环境变量。
# 这样做可以减少旧环境变量残留导致的配置混乱，
# 让这一节示例更稳定地按项目本地配置运行。
load_dotenv(override=True)

# 与前几节一致，先完成环境初始化。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 可以看成当前进程的环境变量字典。
    # 这里用 pop 删除 ANTHROPIC_AUTH_TOKEN：
    # 存在就删除，不存在就返回 None，不会因为缺少这个变量而报错。
    # 这种写法常用于“安全清理某个可选配置”。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 父 Agent 的系统提示词：强调“可以委派任务”。
SYSTEM = f"You are a coding agent at {WORKDIR}. Use the task tool to delegate exploration or subtasks."

# 子 Agent 的系统提示词：强调“完成指定任务后要总结结果”。
SUBAGENT_SYSTEM = f"You are a coding subagent at {WORKDIR}. Complete the given task, then summarize your findings."


# -- 父子 Agent 共用的工具实现 --
def safe_path(p: str) -> Path:
    """确保文件访问不会越出当前工作区。"""
    # `WORKDIR / p` 的作用是把工作目录和用户给的路径拼起来。
    # 这里的 `/` 是 pathlib 的路径拼接语法。
    # `.resolve()` 会把结果解析成最终绝对路径，顺便消化掉 `..` 这类跳目录写法。
    path = (WORKDIR / p).resolve()
    # `is_relative_to(WORKDIR)` 的含义是：
    # 判断这个最终路径是否仍然属于工作区。
    # 如果已经不在工作区里，就说明发生了路径逃逸。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并拦截显然危险的操作。"""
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
    """读取文件并支持按行截断。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """写文件，缺失目录会自动创建。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """做一次精确的文本替换，避免误改其它位置。"""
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
    # 父 Agent 和子 Agent 共用同一套基础文件/命令工具实现。
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
}

# 子 Agent 只保留基础工具，不允许继续递归生成新的 task。
# 这一步很重要：
# 如果不给限制，子 Agent 还可以再生成子 Agent，结构会迅速变复杂。
CHILD_TOOLS = [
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
]


# -- 子 Agent：全新上下文、受限工具集、仅返回摘要 --
def run_subagent(prompt: str) -> str:
    """运行一个隔离的子循环，并只把最终文本摘要返回给父 Agent。"""
    sub_messages = [{"role": "user", "content": prompt}]  # 子 Agent 从干净上下文启动。
    for _ in range(30):  # 设上限，避免子 Agent 意外无限循环。
        # 注意这里传给模型的是 sub_messages，而不是父 Agent 的 messages。
        # 这就是上下文隔离真正发生的地方。
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SUBAGENT_SYSTEM, messages=sub_messages,
            tools=CHILD_TOOLS, max_tokens=8000,
        )
        sub_messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            # 这里跳出当前循环。
            break
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        for block in response.content:
            if block.type == "tool_use":
                # 子 Agent 的工具执行逻辑和父 Agent 一样，
                # 只是它能用的工具更少。
                handler = TOOL_HANDLERS.get(block.name)
                # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                output = handler(**block.input) if handler else f"Unknown tool: {block.name}"
                # 这里把本轮工具结果加入结果列表。
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)[:50000]})
        sub_messages.append({"role": "user", "content": results})
    # 只把最终文本回复给父 Agent，子 Agent 的完整历史不会回传。
    return "".join(b.text for b in response.content if hasattr(b, "text")) or "(no summary)"


# -- 父 Agent 工具：基础工具 + task 分发器 --
PARENT_TOOLS = CHILD_TOOLS + [
    # 父 Agent 比子 Agent 多出的唯一能力，就是可以发起 task 委派。
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "task", "description": "Spawn a subagent with fresh context. It shares the filesystem but not conversation history.",
     "input_schema": {"type": "object", "properties": {"prompt": {"type": "string"}, "description": {"type": "string", "description": "Short description of the task"}}, "required": ["prompt"]}},
]
def agent_loop(messages: list):
    """执行父 Agent 循环，必要时把子任务分派给子 Agent。"""
    # 在条件成立时持续执行当前循环。
    while True:
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=PARENT_TOOLS, max_tokens=8000,
        )
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        for block in response.content:
            if block.type == "tool_use":
                if block.name == "task":
                    # 如果模型请求的是 task，就不是直接做工具调用，
                    # 而是启动一个新的子 Agent 来处理这个 prompt。
                    desc = block.input.get("description", "subtask")
                    # 这里把结果打印到终端。
                    print(f"> task ({desc}): {block.input['prompt'][:80]}")
                    # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                    output = run_subagent(block.input["prompt"])
                else:
                    # 普通基础工具仍然直接在父 Agent 里执行。
                    handler = TOOL_HANDLERS.get(block.name)
                    # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                    output = handler(**block.input) if handler else f"Unknown tool: {block.name}"
                # 这里把结果打印到终端。
                print(f"  {str(output)[:200]}")
                # 这里把本轮工具结果加入结果列表。
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # 父 Agent 的对话历史保存在这里；
    # 子 Agent 的历史会在 run_subagent() 内部单独维护。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户在终端输入的任务。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms04 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都视为退出 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 把用户问题加入父 Agent 的消息历史。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 打印父 Agent 最终回复中的文本内容。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 额外空行方便区分轮次。
        # 这里把结果打印到终端。
        print()
