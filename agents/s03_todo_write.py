#!/usr/bin/env python3
# 运行骨架：规划系统，在不写死路线的前提下让模型保持方向感。
"""
s03_todo_write.py - TodoWrite 任务跟踪

模型通过 TodoManager 自己维护进度；如果它太久没更新，
系统会插入提醒，逼它把任务状态补齐。

    +----------+      +-------+      +---------+
    |   User   | ---> |  LLM  | ---> | Tools   |
    |  prompt  |      |       |      | + todo  |
    +----------+      +---+---+      +----+----+
                          ^               |
                          |   tool_result |
                          +---------------+
                                |
                    +-----------+-----------+
                    | TodoManager state     |
                    | [ ] task A            |
                    | [>] task B <- doing   |
                    | [x] task C            |
                    +-----------------------+
                                |
                    if rounds_since_todo >= 3:
                      inject <reminder>

关键点："模型可以自我追踪进度，而且这份进度对外可见。"

如果你把 s02 看成“Agent 学会用更多工具”，
那么 s03 可以看成“Agent 学会管理自己的过程”。

这里新增的不是读写文件能力，而是“任务状态”能力。
模型不再只是埋头调用工具，它还要显式说明：

- 有哪些待办
- 当前正在做哪一项
- 哪些已经完成

这样做有两个好处：

1. 模型自己不容易跑偏
2. 人类可以看见它的计划和进度

你可以把 `TodoManager` 理解成一个非常小的项目管理板，
只不过这个任务板是由模型自己维护的。
"""

import os
import subprocess
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：如果系统环境里已经有同名变量，
# 这里仍然会优先采用 .env 文件里的值进行覆盖。
# 对初学者来说，可以把它理解成“运行这个项目时，以 .env 配置为准”。
load_dotenv(override=True)

# 环境初始化逻辑与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是环境变量字典。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的含义是：
    # 如果存在这个环境变量，就删掉它；如果不存在，就返回 None，不报错。
    # 第二个参数 None 就是“找不到时的默认返回值”。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 这个 system prompt 明确要求模型：
# 1. 多步骤任务优先写 todo
# 2. 开始前标记 in_progress
# 3. 结束后标记 completed
SYSTEM = f"""You are a coding agent at {WORKDIR}.
Use the todo tool to plan multi-step tasks. Mark in_progress before starting, completed when done.
Prefer tools over prose."""


# -- TodoManager：由 LLM 直接写入的结构化任务状态 --
class TodoManager:
    """维护一组结构化 todo，并负责校验与渲染。"""
    def __init__(self):
        """初始化内存中的 todo 列表。"""
        self.items = []
    def update(self, items: list) -> str:
        """
        校验并整体替换 todo 列表，然后返回可读渲染结果。

        注意这里不是“增量修改某一项”，而是整份列表整体重写。
        这样实现更简单，也更适合让模型一次性提交当前完整状态。
        """
        if len(items) > 20:
            raise ValueError("Max 20 todos allowed")
        validated = []
        in_progress_count = 0
        for i, item in enumerate(items):
            # 模型传来的内容不一定完全可信，所以这里先做规范化。
            text = str(item.get("text", "")).strip()
            status = str(item.get("status", "pending")).lower()
            item_id = str(item.get("id", str(i + 1)))
            if not text:
                raise ValueError(f"Item {item_id}: text required")
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Item {item_id}: invalid status '{status}'")
            if status == "in_progress":
                in_progress_count += 1
            validated.append({"id": item_id, "text": text, "status": status})
        if in_progress_count > 1:
            # 这里只允许同时有一个进行中的任务，便于保持聚焦。
            raise ValueError("Only one task can be in_progress at a time")
        self.items = validated
        return self.render()
    def render(self) -> str:
        """
        把当前 todo 列表渲染成终端可读文本。

        这个返回值既方便人类阅读，也会回灌给模型，
        让模型看到自己刚刚写下的任务板长什么样。
        """
        if not self.items:
            return "No todos."
        lines = []
        for item in self.items:
            marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}[item["status"]]
            # 这里向文本行列表中追加一项。
            lines.append(f"{marker} #{item['id']}: {item['text']}")
        done = sum(1 for t in self.items if t["status"] == "completed")
        # 这里向文本行列表中追加一项。
        lines.append(f"\n({done}/{len(self.items)} completed)")
        return "\n".join(lines)
TODO = TodoManager()
# `TODO` 是全局唯一的一份任务板状态。
# 整个 REPL 会话里都会持续复用它。


# -- 工具实现 --
def safe_path(p: str) -> Path:
    """把路径限制在当前工作区内，避免文件操作越界。"""
    # `WORKDIR / p` 表示把工作目录和传入路径拼接起来。
    # 这里的 `/` 是 Path 对象重载后的路径拼接运算符，不是数学除法。
    # `.resolve()` 会把拼接结果进一步变成规范化后的绝对路径，
    # 这样像 `.`、`..` 这种路径片段都会被真正算出来。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 用来检查：
    # 这个最终路径是不是还老老实实待在工作区目录下面。
    # 如果不是，就说明路径已经越界，需要拦截。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并阻止明显危险的命令片段。"""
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
    """读取文件内容，可按行截断输出。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """向工作区文件写入内容。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """对文件执行一次基于旧文本的精确替换。"""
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
    # 前四个还是基础工具，最后额外加了 todo 状态更新工具。
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "todo":       lambda **kw: TODO.update(kw["items"]),
}
TOOLS = [
    # 这份声明会发给模型，告诉它现在除了文件工具之外，还能调用 todo。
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
    {"name": "todo", "description": "Update task list. Track progress on multi-step tasks.",
     "input_schema": {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}, "text": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}}, "required": ["id", "text", "status"]}}}, "required": ["items"]}},
]


# -- 带提醒注入的 Agent 循环 --
def agent_loop(messages: list):
    """
    在标准循环外增加 todo 催更机制。

    新增的核心状态是 `rounds_since_todo`：
    如果模型连续好几轮都没更新 todo，我们就提醒它补状态。
    """
    rounds_since_todo = 0
    # 在条件成立时持续执行当前循环。
    while True:
        # 提醒信息会在本轮工具结果返回时一并注入给模型。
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
        used_todo = False
        for block in response.content:
            if block.type == "tool_use":
                # 与前几节一样，先按工具名找到真正执行函数。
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
                if block.name == "todo":
                    # 记录本轮是否真的更新过 todo。
                    used_todo = True

        # 如果本轮没更新 todo，就累计一次。
        rounds_since_todo = 0 if used_todo else rounds_since_todo + 1
        if rounds_since_todo >= 3:
            # 连续多轮不更新，就插一条提醒，逼模型重新整理进度。
            # 这里把本轮工具结果加入结果列表。
            results.append({"type": "text", "text": "<reminder>Update your todos.</reminder>"})
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存整段对话；todo 状态本身则保存在全局 TODO 对象里。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms03 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时结束 REPL。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都表示退出。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 把本轮用户问题加入历史，再交给 Agent 循环。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 取出 assistant 最后一轮回复，并只打印其中的文本块。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 空行仅用于提升终端可读性。
        # 这里把结果打印到终端。
        print()
