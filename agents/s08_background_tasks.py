#!/usr/bin/env python3
# 运行骨架：后台执行，让模型在等待命令完成时继续思考。
"""
s08_background_tasks.py - 后台任务

命令会放到后台线程执行；每次调用 LLM 之前，会先把完成通知队列取空，
再把结果注入给模型。

    Main thread                Background thread
    +-----------------+        +-----------------+
    | agent loop      |        | task executes   |
    | ...             |        | ...             |
    | [LLM call] <---+------- | enqueue(result) |
    |  ^drain queue   |        +-----------------+
    +-----------------+

    Timeline:
    Agent ----[spawn A]----[spawn B]----[other work]----
                 |              |
                 v              v
              [A runs]      [B runs]        (parallel)
                 |              |
                 +-- notification queue --> [results injected]

关键点："命令发出去就先让它跑，Agent 不必原地阻塞等待。"

如果你是初学者，可以把这个文件理解成：
"让 Agent 学会一边等，一边做别的事。"

普通 `bash` 工具是阻塞的：
命令没跑完，Agent 就得卡在那里。

而这里新增的 `background_run` 则是：

1. 先把命令丢给后台线程
2. 立即把任务 ID 返回给模型
3. 等以后某一轮再把完成结果通知给模型

所以它有点像现实中的异步任务队列，只是这里用线程做了一个最小版本。
"""

import os
import subprocess
import threading
import uuid
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 的含义是：如果当前环境里已经有同名变量，
# 这里仍然优先采用 .env 文件中的值。
# 这样更方便在本地调试时统一管理模型和网关配置。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是环境变量字典。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的含义是：
    # 有这个键就删除，没有这个键就返回 None，不会中断程序。
    # 这比直接删除更稳，因为有些环境下这个变量本来就可能不存在。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 这个 system prompt 明确提示模型：
# 长命令优先交给 background_run，而不是一直阻塞在 bash 上。
SYSTEM = f"You are a coding agent at {WORKDIR}. Use background_run for long-running commands."


# -- BackgroundManager：后台线程执行 + 完成通知队列 --
class BackgroundManager:
    """管理后台命令执行、状态记录和结果通知。"""
    def __init__(self):
        """维护后台任务状态，以及待发送给模型的完成通知。"""
        # `tasks` 保存后台任务的完整状态表。
        # 每个 task_id 会对应一份状态、命令和结果。
        self.tasks = {}  # task_id -> {status, result, command}
        # `_notification_queue` 是“待通知模型”的结果队列。
        # 后台线程执行完命令后，不会直接打断主循环，
        # 而是先把简短完成通知放进这个队列，等主循环下一轮再统一注入给模型。
        self._notification_queue = []  # 已完成任务的结果通知。
        # 这是一把线程锁，用来保护 `_notification_queue`。
        # 原因是：
        # - 后台线程会往队列里 append 通知
        # - 主线程会把队列整体取出并清空
        # 如果两边同时操作同一个列表，就可能丢通知或读到不一致状态。
        # 所以这里先准备一把互斥锁，让这些关键操作一次只允许一个线程进入。
        self._lock = threading.Lock()
    def run(self, command: str) -> str:
        """
        启动后台线程，并立即把 task_id 返回给调用方。

        这一步的核心是“立刻返回”。
        也就是说，模型无需等待命令执行结束，就能继续下一轮思考。
        """
        task_id = str(uuid.uuid4())[:8]
        # 这里执行当前语句。
        self.tasks[task_id] = {"status": "running", "result": None, "command": command}
        thread = threading.Thread(
            target=self._execute, args=(task_id, command), daemon=True
        # 这里把当前这段结构收束起来。
        )
        thread.start()
        return f"Background task {task_id} started: {command[:80]}"
    def _execute(self, task_id: str, command: str):
        """
        线程入口：执行子进程、记录结果，并把通知压入队列。

        这段代码运行在后台线程里，不阻塞主 Agent 循环。
        """
        # 先尝试执行下面这段逻辑。
        try:
            r = subprocess.run(
                command, shell=True, cwd=WORKDIR,
                capture_output=True, text=True, timeout=300
            # 这里把当前这段结构收束起来。
            )
            # 这里把当前执行结果保存到 output 变量中。
            output = (r.stdout + r.stderr).strip()[:50000]
            status = "completed"
        # 如果上面的代码报错，就转到这个异常处理分支。
        except subprocess.TimeoutExpired:
            # 这里把当前执行结果保存到 output 变量中。
            output = "Error: Timeout (300s)"
            status = "timeout"
        # 如果上面的代码报错，就转到这个异常处理分支。
        except Exception as e:
            # 这里把当前执行结果保存到 output 变量中。
            output = f"Error: {e}"
            status = "error"
        # 后台线程执行完成后，把最终状态写回任务表。
        self.tasks[task_id]["status"] = status
        # 同时把结果正文也存起来，供后续查询。
        self.tasks[task_id]["result"] = output or "(no output)"

        # `with self._lock:` 可以理解成“先加锁，再执行这段代码，退出时自动解锁”。
        # 这里加锁不是为了保护整个 BackgroundManager，
        # 而是专门保护 `_notification_queue` 这份会被多个线程同时访问的共享列表。
        with self._lock:
            # 通知队列里只放一个较短摘要，
            # 防止异步结果过长，下一轮直接把上下文挤爆。
            self._notification_queue.append({
                "task_id": task_id,
                "status": status,
                "command": command[:80],
                "result": (output or "(no output)")[:500],
            })
    def check(self, task_id: str = None) -> str:
        """查询单个后台任务，或返回所有后台任务概览。"""
        if task_id:
            t = self.tasks.get(task_id)
            if not t:
                return f"Error: Unknown task {task_id}"
            return f"[{t['status']}] {t['command'][:60]}\n{t.get('result') or '(running)'}"
        lines = []
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for tid, t in self.tasks.items():
            # 这里向文本行列表中追加一项。
            lines.append(f"{tid}: [{t['status']}] {t['command'][:60]}")
        return "\n".join(lines) if lines else "No background tasks."
    def drain_notifications(self) -> list:
        """取出并清空所有待处理的完成通知。"""
        # 这里同样要加锁，因为“复制列表内容”和“清空列表”必须视为一个原子操作。
        # 否则可能出现：
        # - 主线程刚复制完列表，后台线程又插入一条
        # - 接着主线程 clear，把新插入的那条也一起清掉
        # 最终就会发生通知丢失。
        with self._lock:
            notifs = list(self._notification_queue)
            self._notification_queue.clear()
        return notifs
BG = BackgroundManager()
# 全局只有一个后台任务管理器，负责整个会话期内的异步任务。


# -- 工具实现 --
def safe_path(p: str) -> Path:
    """限制文件读写路径，防止越出工作区。"""
    # `WORKDIR / p` 会先把工作目录和传入路径拼接起来。
    # 在 pathlib 里，这里的 `/` 表示拼路径，不是做除法。
    # `.resolve()` 会把它变成规范绝对路径，顺便处理 `..`、`.` 等片段。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 用来检查：
    # 解析后的最终路径是否还在工作区目录内部。
    # 如果已经跑到外面，就要拒绝这次访问。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """同步执行 shell 命令。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    # 先尝试执行下面这段逻辑。
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    # 如果上面的代码报错，就转到这个异常处理分支。
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
def run_read(path: str, limit: int = None) -> str:
    """读取文件内容，并支持按行截断。"""
    # 先尝试执行下面这段逻辑。
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    # 如果上面的代码报错，就转到这个异常处理分支。
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """向工作区写文件。"""
    # 先尝试执行下面这段逻辑。
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    # 如果上面的代码报错，就转到这个异常处理分支。
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本做一次精确替换。"""
    # 先尝试执行下面这段逻辑。
    try:
        fp = safe_path(path)
        c = fp.read_text()
        if old_text not in c:
            return f"Error: Text not found in {path}"
        fp.write_text(c.replace(old_text, new_text, 1))
        return f"Edited {path}"
    # 如果上面的代码报错，就转到这个异常处理分支。
    except Exception as e:
        return f"Error: {e}"
TOOL_HANDLERS = {
    # `background_run` 和 `check_background` 是本节新增的两个关键工具。
    # 这里设置当前字典中的一个键值项。
    "bash":             lambda **kw: run_bash(kw["command"]),
    # 这里设置当前字典中的一个键值项。
    "read_file":        lambda **kw: run_read(kw["path"], kw.get("limit")),
    # 这里设置当前字典中的一个键值项。
    "write_file":       lambda **kw: run_write(kw["path"], kw["content"]),
    # 这里设置当前字典中的一个键值项。
    "edit_file":        lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    # 这里设置当前字典中的一个键值项。
    "background_run":   lambda **kw: BG.run(kw["command"]),
    # 这里设置当前字典中的一个键值项。
    "check_background": lambda **kw: BG.check(kw.get("task_id")),
# 这里把当前这段结构收束起来。
}
TOOLS = [
    # 模型看到这份工具菜单后，就学会了“同步跑”和“异步跑”两种方式。
    {"name": "bash", "description": "Run a shell command (blocking).",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to file.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text in file.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "background_run", "description": "Run command in background thread. Returns task_id immediately.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "check_background", "description": "Check background task status. Omit task_id to list all.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}}},
# 这里把当前这段结构收束起来。
]
def agent_loop(messages: list):
    """执行带后台任务通知注入能力的 Agent 循环。"""
    # 只要条件还成立，就会继续重复当前循环。
    while True:
        # 先把已完成的后台结果注入消息历史，保证模型能及时获知异步任务进展。
        notifs = BG.drain_notifications()
        if notifs and messages:
            # 这里把后台完成结果包装成一段结构化文本，
            # 让模型在下一轮推理时知道：之前开的异步任务已经结束了。
            notif_text = "\n".join(
                # 这里执行当前语句。
                f"[bg:{n['task_id']}] {n['status']}: {n['result']}" for n in notifs
            # 这里把当前这段结构收束起来。
            )
            # 这里把新内容追加进消息历史，供下一轮继续使用。
            messages.append({"role": "user", "content": f"<background-results>\n{notif_text}\n</background-results>"})
        # 这里把模型返回结果保存到 response 变量中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        # 这里把当前这段结构收束起来。
        )
        # 这里把新内容追加进消息历史，供下一轮继续使用。
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        # 这里初始化本轮工具结果列表。
        results = []
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for block in response.content:
            if block.type == "tool_use":
                handler = TOOL_HANDLERS.get(block.name)
                # 先尝试执行下面这段逻辑。
                try:
                    # 这里把当前执行结果保存到 output 变量中。
                    output = handler(**block.input) if handler else f"Unknown tool: {block.name}"
                # 如果上面的代码报错，就转到这个异常处理分支。
                except Exception as e:
                    # 这里把当前执行结果保存到 output 变量中。
                    output = f"Error: {e}"
                # 这里把信息打印到终端，方便观察当前运行结果。
                print(f"> {block.name}:")
                # 这里把信息打印到终端，方便观察当前运行结果。
                print(str(output)[:200])
                # 这里把本轮工具结果加入 results，稍后统一回填给模型。
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
        # 这里把新内容追加进消息历史，供下一轮继续使用。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存对话历史；
    # 后台任务状态则额外保存在全局 BG 管理器里。
    # 这里初始化会话历史。
    history = []
    # 只要条件还成立，就会继续重复当前循环。
    while True:
        # 先尝试执行下面这段逻辑。
        try:
            # 读取用户输入。
            # 这里把用户输入保存到 query 变量中。
            query = input("\033[36ms08 >> \033[0m")
        # 如果上面的代码报错，就转到这个异常处理分支。
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里直接跳出当前循环。
            break
        # 空输入、q、exit 都视为退出。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里直接跳出当前循环。
            break

        # 把用户请求加入历史，然后让 Agent 去决定是同步跑还是后台跑。
        # 这里把用户输入追加进会话历史。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 最终只打印 assistant 里的文本内容。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把信息打印到终端，方便观察当前运行结果。
                    print(block.text)
        # 空行仅用于显示更整洁。
        # 这里把信息打印到终端，方便观察当前运行结果。
        print()
