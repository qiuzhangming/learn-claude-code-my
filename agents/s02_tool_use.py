#!/usr/bin/env python3
# 运行骨架：工具分发层，把模型能触达的能力扩展开来。
"""
s02_tool_use.py - 工具系统

s01 里的 Agent 循环完全没变，这里只是把工具加入工具列表，
再补一个分发表把调用路由到不同实现。

    +----------+      +-------+      +------------------+
    |   User   | ---> |  LLM  | ---> | Tool Dispatch    |
    |  prompt  |      |       |      | {                |
    +----------+      +---+---+      |   bash: run_bash |
                          ^          |   read: run_read |
                          |          |   write: run_wr  |
                          +----------+   edit: run_edit |
                          tool_result| }                |
                                     +------------------+

关键点："循环本身不用改，只需要扩充工具。"

如果你是初学者，可以这样理解 s02 相比 s01 的变化：

1. s01 只有一个工具：`bash`
2. s02 新增了多个工具：读文件、写文件、编辑文件
3. 但真正的 Agent 主循环几乎没变

所以这个文件想说明的是：
"Agent 的能力扩展，主要靠新增工具声明和工具分发，而不是重写主循环。"

这个文件里有两份非常重要的结构：

- `TOOLS`
  这是发给模型看的“工具菜单”，告诉模型有哪些工具、每个工具叫什么、参数长什么样。

- `TOOL_HANDLERS`
  这是 Python 自己用的“工具路由表”，负责把模型说的工具名映射到真正执行的函数。

可以把它想成两层：

模型世界：我想调用 `read_file(path="a.txt")`
Python 世界：收到 `read_file` 后，去执行 `run_read(...)`
"""

import os
import subprocess
from pathlib import Path

from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：即使某个环境变量原本已经存在，
# 也允许用 .env 文件中的值覆盖它。
# 这样本地运行这一节代码时，会更明确地以项目里的 .env 配置为准。
load_dotenv(override=True)

# 如果走自定义 API 网关，可能不希望带默认鉴权头；
# 这里保持和前一节一致的初始化逻辑。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是当前进程的环境变量集合，可以把它当成字典来理解。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 表示：
    # 有这个键就删除，没有这个键就返回 None，而且不会抛异常。
    # 这样比直接用 del 更稳妥，适合做“有就删，没有就算了”的清理操作。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

# WORKDIR 是当前工作目录。
# 后面的所有文件工具都会默认以这里为根。
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# system prompt 告诉模型它的身份、所在目录以及总体工作方式。
SYSTEM = f"You are a coding agent at {WORKDIR}. Use tools to solve tasks. Act, don't explain."
def safe_path(p: str) -> Path:
    """
    把用户传入的相对路径解析成绝对路径，并限制它只能落在工作区内。

    这是文件工具里最基础的一道保护：
    模型可以读写工作区里的文件，但不能借路径跳出当前项目目录。
    """
    # `WORKDIR / p` 里的 `/` 不是除法，而是 Path 提供的“路径拼接”写法。
    # 它会把工作目录和用户传进来的相对路径拼起来。
    # 例如 `WORKDIR` 是 `/project`，`p` 是 `src/a.py`，
    # 那么拼出来大致就是 `/project/src/a.py`。
    # 再调用 `.resolve()`，会把这个路径整理成规范的绝对路径，
    # 同时处理掉 `.`、`..`、软链接等情况，得到最终真实路径。
    path = (WORKDIR / p).resolve()
    # `is_relative_to(WORKDIR)` 的意思是：
    # 检查“解析后的最终路径”是否仍然位于 `WORKDIR` 这个目录里面。
    # 如果结果是否定的，就说明这个路径已经逃出了工作区，
    # 比如用户传了 `../../xxx` 这类越界路径。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """
    执行 shell 命令，并阻止明显危险的操作。

    这是“bash 工具”的真实实现。
    也就是说，模型在工具调用里写 `bash(command="ls")`，
    实际最终跑到的是这个函数。
    """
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
    """
    读取文件内容，可选按行截断，防止一次返回过大。

    返回值最终会进入模型上下文，所以不能无限长。
    `limit` 的作用是：如果模型只是想先看前几行，就没必要把整文件都塞回去。
    """
    try:
        text = safe_path(path).read_text()
        lines = text.splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """
    在工作区内写文件，必要时自动创建父目录。

    这个工具适合“整文件写入”场景。
    如果模型已经知道完整目标内容，就可以直接调用它。
    """
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """
    对文件做一次精确文本替换，避免整文件重写。

    它比 `write_file` 更保守：
    只有当旧文本确实存在时，才会替换第一次出现的位置。
    这样更适合小范围修改。
    """
    try:
        fp = safe_path(path)
        content = fp.read_text()
        if old_text not in content:
            return f"Error: Text not found in {path}"
        fp.write_text(content.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


# -- 工具分发表：{工具名: 处理函数} --
# 这里相当于一个“路由器”：
# 模型输出的是工具名，Python 通过这个表找到该调用哪个函数。
TOOL_HANDLERS = {
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
}
TOOLS = [
    # 这一大段结构不会直接执行，它是工具的“说明书”，会发给模型。
    # 模型是否能正确调用工具，很大程度取决于这里定义得是否清晰。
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
def agent_loop(messages: list):
    """
    执行带工具分发能力的标准 Agent 循环。

    和 s01 相比，主循环几乎没变。
    最大区别只有一点：
    当模型请求不同工具时，我们不再手写 `if block.name == ...`，
    而是通过 `TOOL_HANDLERS` 自动分发。
    """
    # 在条件成立时持续执行当前循环。
    while True:
        # 把历史消息、系统提示词和工具定义发给模型。
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )

        # 把模型这一轮完整输出追加到历史。
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})

        # 如果模型没有调用工具，说明它已经给出最终回答。
        if response.stop_reason != "tool_use":
            return

        # 否则就逐个执行工具调用，并整理成 tool_result。
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        for block in response.content:
            if block.type == "tool_use":
                # 按工具名从分发表中拿到对应处理函数。
                handler = TOOL_HANDLERS.get(block.name)
                # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                output = handler(**block.input) if handler else f"Unknown tool: {block.name}"

                # 在终端打印一点执行结果，方便人类观察。
                # 这里把结果打印到终端。
                print(f"> {block.name}:")
                # 这里把结果打印到终端。
                print(output[:200])

                # tool_use_id 用来把“工具请求”和“工具结果”对应起来。
                # 这里把本轮工具结果加入结果列表。
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        # 把本轮所有工具结果作为新的 user 消息回填给模型。
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存整段会话，因此模型可以在多轮之间保留上下文。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 从终端读取一行用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms02 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都当作退出命令。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 把用户输入加入历史，然后交给 Agent 循环处理。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # agent_loop 返回后，最后一条一般是 assistant 的最终文本回复。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            # 这里只打印文本块，忽略工具调用块本身。
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 多打印一个空行，让多轮交互更清楚。
        # 这里把结果打印到终端。
        print()
