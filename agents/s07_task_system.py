#!/usr/bin/env python3
# 运行骨架：持久化任务系统，让目标不再依赖当前对话存活。
"""
s07_task_system.py - 持久化任务

任务以 JSON 文件形式存放在 `.tasks/` 中，因此即使上下文被压缩也不会丢失。
每个任务还能通过 `blockedBy` 形成依赖关系。

    .tasks/
      task_1.json  {"id":1, "subject":"...", "status":"completed", ...}
      task_2.json  {"id":2, "blockedBy":[1], "status":"pending", ...}
      task_3.json  {"id":3, "blockedBy":[2], ...}

    Dependency resolution:
    +----------+     +----------+     +----------+
    | task 1   | --> | task 2   | --> | task 3   |
    | complete |     | blocked  |     | blocked  |
    +----------+     +----------+     +----------+
         |                ^
         +--- completing task 1 removes it from task 2's blockedBy

关键点："只要状态放在对话外面，它就能穿过压缩继续存在。"

如果你是初学者，可以把这个文件理解成：
"把任务从聊天记录里搬到文件系统里。"

为什么要这么做？

- 聊天记录可能会被压缩
- 模型可能会忘记很久以前提过的目标
- 但磁盘上的 JSON 文件不会因为上下文被压缩而消失

所以这里把任务状态做成真正的外部状态：

- 对话负责推理
- `.tasks/` 目录负责记忆

这和很多真实系统的思路一样：
模型只是控制器，真正的状态放在对话外部。
"""

import json
import os
import subprocess
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：已有环境变量不会被保留，而是可以被 .env 中的值覆盖。
# 这样写是为了减少环境残留对示例运行结果的干扰。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是当前进程里的环境变量集合。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 表示：
    # 把这个环境变量删除掉；如果本来就没有，也不要报错。
    # 这里传入的 None 是“删除失败时返回什么”的默认值。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 所有任务都存放在项目根下的 .tasks/ 目录里。
TASKS_DIR = WORKDIR / ".tasks"
# 这份 system prompt 的重点，是把“任务系统”变成模型默认工作方式的一部分。
# 它在提醒模型：遇到多步骤工作时，不要只靠短期记忆硬撑，
# 而应该优先创建、更新和跟踪任务。
SYSTEM = f"You are a coding agent at {WORKDIR}. Use task tools to plan and track work."


# -- TaskManager：带依赖关系的 CRUD，底层持久化为 JSON 文件 --
class TaskManager:
    """用文件系统保存任务状态，并维护简单依赖图。"""
    def __init__(self, tasks_dir: Path):
        """初始化任务目录，并计算下一个可用任务 ID。"""
        self.dir = tasks_dir
        self.dir.mkdir(exist_ok=True)
        self._next_id = self._max_id() + 1
    def _max_id(self) -> int:
        """扫描现有任务文件，找出最大任务编号。"""
        ids = [int(f.stem.split("_")[1]) for f in self.dir.glob("task_*.json")]
        return max(ids) if ids else 0
    def _load(self, task_id: int) -> dict:
        """按任务 ID 读取单个任务。"""
        path = self.dir / f"task_{task_id}.json"
        if not path.exists():
            raise ValueError(f"Task {task_id} not found")
        return json.loads(path.read_text())
    def _save(self, task: dict):
        """把任务对象写回磁盘。"""
        path = self.dir / f"task_{task['id']}.json"
        path.write_text(json.dumps(task, indent=2, ensure_ascii=False))
    def create(self, subject: str, description: str = "") -> str:
        """
        创建新任务并返回序列化后的结果。

        每个任务都是一个独立 JSON 文件，
        所以任务系统天然具备“跨轮保留状态”的能力。
        """
        task = {
            "id": self._next_id, "subject": subject, "description": description,
            "status": "pending", "blockedBy": [], "owner": "",
        }
        self._save(task)
        self._next_id += 1
        return json.dumps(task, indent=2, ensure_ascii=False)
    def get(self, task_id: int) -> str:
        """读取并返回某个任务的完整详情。"""
        return json.dumps(self._load(task_id), indent=2, ensure_ascii=False)
    def update(self, task_id: int, status: str = None,
               add_blocked_by: list = None, remove_blocked_by: list = None) -> str:
        """
        更新任务状态或依赖，并在任务完成时解除下游阻塞。

        这里最重要的逻辑是：
        当一个任务被标记为 completed 时，
        它会自动从其他任务的 blockedBy 列表中移除。
        """
        task = self._load(task_id)
        if status:
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Invalid status: {status}")
            task["status"] = status
            if status == "completed":
                self._clear_dependency(task_id)
        if add_blocked_by:
            task["blockedBy"] = list(set(task["blockedBy"] + add_blocked_by))
        if remove_blocked_by:
            task["blockedBy"] = [x for x in task["blockedBy"] if x not in remove_blocked_by]
        self._save(task)
        return json.dumps(task, indent=2, ensure_ascii=False)
    def _clear_dependency(self, completed_id: int):
        """把已完成任务从其它任务的 blockedBy 列表中移除。"""
        for f in self.dir.glob("task_*.json"):
            task = json.loads(f.read_text())
            if completed_id in task.get("blockedBy", []):
                task["blockedBy"].remove(completed_id)
                self._save(task)
    def list_all(self) -> str:
        """
        按可读摘要形式列出当前所有任务。

        这个输出既方便人类看，也方便模型快速扫一遍任务板。
        """
        tasks = []
        files = sorted(
            self.dir.glob("task_*.json"),
            key=lambda f: int(f.stem.split("_")[1])
        )
        for f in files:
            tasks.append(json.loads(f.read_text()))
        if not tasks:
            return "No tasks."
        lines = []
        for t in tasks:
            marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}.get(t["status"], "[?]")
            blocked = f" (blocked by: {t['blockedBy']})" if t.get("blockedBy") else ""
            # 这里向文本行列表中追加一项。
            lines.append(f"{marker} #{t['id']}: {t['subject']}{blocked}")
        return "\n".join(lines)
TASKS = TaskManager(TASKS_DIR)
# 全局只维护一份任务管理器，整个 REPL 会话共享这份状态入口。


# -- 基础工具实现 --
def safe_path(p: str) -> Path:
    """把文件路径限制在当前工作区内。"""
    # `WORKDIR / p` 会先把工作目录和传入路径拼起来。
    # 这里的 `/` 是路径拼接，不是除法。
    # `.resolve()` 会继续把路径解析成规范绝对路径，
    # 以便后面做安全检查时看到的是最终真实位置。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 的作用是判断：
    # 这个真实路径是不是还位于 `WORKDIR` 目录之下。
    # 如果不是，就说明出现了路径越界。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并拦截危险命令。"""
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
    """读取文件内容，必要时按行截断。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """写文件内容到工作区。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """执行一次基于旧文本的精确替换。"""
    try:
        fp = safe_path(path)
        c = fp.read_text()
        if old_text not in c:
            return f"Error: Text not found in {path}"
        fp.write_text(c.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"
TOOL_HANDLERS = {
    # 前四个仍然是基础工具，后四个是任务板相关能力。
    "bash":        lambda **kw: run_bash(kw["command"]),
    "read_file":   lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file":  lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":   lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "task_create": lambda **kw: TASKS.create(kw["subject"], kw.get("description", "")),
    "task_update": lambda **kw: TASKS.update(kw["task_id"], kw.get("status"), kw.get("addBlockedBy"), kw.get("removeBlockedBy")),
    "task_list":   lambda **kw: TASKS.list_all(),
    "task_get":    lambda **kw: TASKS.get(kw["task_id"]),
}
TOOLS = [
    # 这里把“任务板能力”以工具形式暴露给模型。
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
    {"name": "task_create", "description": "Create a new task.",
     "input_schema": {"type": "object", "properties": {"subject": {"type": "string"}, "description": {"type": "string"}}, "required": ["subject"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "task_update", "description": "Update a task's status or dependencies.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}, "addBlockedBy": {"type": "array", "items": {"type": "integer"}}, "removeBlockedBy": {"type": "array", "items": {"type": "integer"}}}, "required": ["task_id"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "task_list", "description": "List all tasks with status summary.",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "task_get", "description": "Get full details of a task by ID.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
]
def agent_loop(messages: list):
    """
    执行支持任务板工具的 Agent 循环。

    和前几节相比，主循环仍然很稳定；
    变化点只是模型现在多了对外部任务状态的读写接口。
    """
    # 在条件成立时持续执行当前循环。
    while True:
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
        for block in response.content:
            if block.type == "tool_use":
                # 根据工具名分发到对应实现。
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
if __name__ == "__main__":
    # history 保存对话历史；
    # 真正的任务状态则持久化在 .tasks/ 目录里。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms07 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都表示退出 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 将用户输入加入消息历史，交给 Agent 决定是否读写任务板。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 打印 assistant 回复中的文本块。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 多打印一个空行区分轮次。
        # 这里把结果打印到终端。
        print()
