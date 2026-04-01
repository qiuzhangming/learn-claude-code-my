#!/usr/bin/env python3
# 运行骨架：把所有机制合在一起，形成完整的 Agent 驾驶舱。
"""
s_full.py - 完整参考 Agent

这是把 s01-s11 的机制全部拼装起来的综合参考实现。
s12 的 worktree 隔离单独讲，这里不并入。
它不是逐步教学脚本，而是“所有部件装到一起之后”的最终参考版本。

    +------------------------------------------------------------------+
    |                        FULL AGENT                                 |
    |                                                                   |
    |  System prompt (s05 skills, task-first + optional todo nag)      |
    |                                                                   |
    |  Before each LLM call:                                            |
    |  +--------------------+  +------------------+  +--------------+  |
    |  | Microcompact (s06) |  | Drain bg (s08)   |  | Check inbox  |  |
    |  | Auto-compact (s06) |  | notifications    |  | (s09)        |  |
    |  +--------------------+  +------------------+  +--------------+  |
    |                                                                   |
    |  Tool dispatch (s02 pattern):                                     |
    |  +--------+----------+----------+---------+-----------+          |
    |  | bash   | read     | write    | edit    | TodoWrite |          |
    |  | task   | load_sk  | compress | bg_run  | bg_check  |          |
    |  | t_crt  | t_get    | t_upd    | t_list  | spawn_tm  |          |
    |  | list_tm| send_msg | rd_inbox | bcast   | shutdown  |          |
    |  | plan   | idle     | claim    |         |           |          |
    |  +--------+----------+----------+---------+-----------+          |
    |                                                                   |
    |  Subagent (s04):  spawn -> work -> return summary                 |
    |  Teammate (s09):  spawn -> work -> idle -> auto-claim (s11)      |
    |  Shutdown (s10):  request_id handshake                            |
    |  Plan gate (s10): submit -> approve/reject                        |
    +------------------------------------------------------------------+

    REPL 命令：/compact /tasks /team /inbox

如果你是初学者，可以把这份文件当成“整门课的总装图”来看。

前面各节分别只讲一个能力：

- s02 讲工具分发
- s03 讲 todo
- s04 讲子 Agent
- s05 讲技能加载
- s06 讲上下文压缩
- s07 讲任务持久化
- s08 讲后台任务
- s09-s11 讲团队和协议

而这里做的事情是：
把这些能力都塞进同一个主循环里，让它们协同工作。

所以阅读这份文件时，建议你不要死盯每一行，
而是先看清三件事：

1. 有哪些“全局状态对象”
2. 主循环每轮开始前会做哪些预处理
3. 工具分发时会落到哪些功能模块
"""

# 这里导入 json 模块。
import json
# 这里导入 os 模块。
import os
# 这里导入 re 模块。
import re
# 这里导入 subprocess 模块。
import subprocess
# 这里导入 threading 模块。
import threading
# 这里导入 time 模块。
import time
# 这里导入 uuid 模块。
import uuid
from pathlib import Path
from queue import Queue
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：如果系统环境里已经有同名变量，
# 这里也允许 .env 中的值覆盖掉原来的配置。
# 这样做有助于让完整版本示例在本地运行时保持配置一致。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是当前进程的环境变量字典。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 表示尝试删除这个环境变量。
    # 如果删除成功，会返回原值；如果本来不存在，就返回 None，不抛异常。
    # 这种写法比 del 更安全，适合做兼容性清理。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 下面这些目录/参数，分别对应不同子系统的外部状态。
TEAM_DIR = WORKDIR / ".team"
INBOX_DIR = TEAM_DIR / "inbox"
TASKS_DIR = WORKDIR / ".tasks"
SKILLS_DIR = WORKDIR / "skills"
TRANSCRIPT_DIR = WORKDIR / ".transcripts"
TOKEN_THRESHOLD = 100000
POLL_INTERVAL = 5
IDLE_TIMEOUT = 60
VALID_MSG_TYPES = {"message", "broadcast", "shutdown_request",
                   # 这里执行当前语句。
                   "shutdown_response", "plan_approval_response"}
# 这里统一集中声明消息类型，避免团队相关子系统各自维护一份。


# === 章节：基础工具 ===
def safe_path(p: str) -> Path:
    """把路径限制在当前工作区内，避免读写越界。"""
    # `WORKDIR / p` 的作用是先把工作目录和输入路径拼起来。
    # 这里的 `/` 是 Path 的路径拼接语法。
    # `.resolve()` 会继续把它转成规范绝对路径，
    # 好让后面的安全判断基于真实路径而不是原始字符串。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 检查的是：
    # 这个最终路径是否仍然位于工作区目录内部。
    # 如果不在，就说明这次文件访问越界了。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并拦截明显危险的操作。"""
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
    """读取文件内容，可选按行截断。"""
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
    """向工作区文件写入内容。"""
    # 先尝试执行下面这段逻辑。
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    # 如果上面的代码报错，就转到这个异常处理分支。
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本精确替换文件内容。"""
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


# === 章节：Todo 管理（s03） ===
class TodoManager:
    """维护完整参考实现中的 todo 状态。"""
    def __init__(self):
        """初始化内存中的 todo 列表。"""
        # 这里执行当前语句。
        self.items = []
    def update(self, items: list) -> str:
        """校验并整体替换 todo 列表。"""
        # 这里执行当前语句。
        validated, ip = [], 0
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for i, item in enumerate(items):
            content = str(item.get("content", "")).strip()
            status = str(item.get("status", "pending")).lower()
            af = str(item.get("activeForm", "")).strip()
            if not content: raise ValueError(f"Item {i}: content required")
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Item {i}: invalid status '{status}'")
            if not af: raise ValueError(f"Item {i}: activeForm required")
            if status == "in_progress": ip += 1
            validated.append({"content": content, "status": status, "activeForm": af})
        if len(validated) > 20: raise ValueError("Max 20 todos")
        if ip > 1: raise ValueError("Only one in_progress allowed")
        # 这里执行当前语句。
        self.items = validated
        return self.render()
    def render(self) -> str:
        """把 todo 状态渲染为可读文本。"""
        if not self.items: return "No todos."
        lines = []
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for item in self.items:
            m = {"completed": "[x]", "in_progress": "[>]", "pending": "[ ]"}.get(item["status"], "[?]")
            suffix = f" <- {item['activeForm']}" if item["status"] == "in_progress" else ""
            # 这里向文本行列表中追加一项。
            lines.append(f"{m} {item['content']}{suffix}")
        done = sum(1 for t in self.items if t["status"] == "completed")
        # 这里向文本行列表中追加一项。
        lines.append(f"\n({done}/{len(self.items)} completed)")
        return "\n".join(lines)
    def has_open_items(self) -> bool:
        """判断是否仍有未完成的 todo 项。"""
        return any(item.get("status") != "completed" for item in self.items)


# === 章节：子 Agent（s04） ===
def run_subagent(prompt: str, agent_type: str = "Explore") -> str:
    """
    运行隔离的子 Agent，并返回最终摘要文本。

    在总装版里，这个函数相当于“把某个子问题外包出去”的入口。
    """
    sub_tools = [
        {"name": "bash", "description": "Run command.",
         # 这里设置当前字典中的一个键值项。
         "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
        {"name": "read_file", "description": "Read file.",
         # 这里设置当前字典中的一个键值项。
         "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    # 这里把当前这段结构收束起来。
    ]
    if agent_type != "Explore":
        # 这里执行当前语句。
        sub_tools += [
            {"name": "write_file", "description": "Write file.",
             # 这里设置当前字典中的一个键值项。
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
            {"name": "edit_file", "description": "Edit file.",
             # 这里设置当前字典中的一个键值项。
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
        # 这里把当前这段结构收束起来。
        ]
    sub_handlers = {
        # 子 Agent 底层仍然复用主进程里的基础文件工具实现。
        # 这里设置当前字典中的一个键值项。
        "bash": lambda **kw: run_bash(kw["command"]),
        # 这里设置当前字典中的一个键值项。
        "read_file": lambda **kw: run_read(kw["path"]),
        # 这里设置当前字典中的一个键值项。
        "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
        # 这里设置当前字典中的一个键值项。
        "edit_file": lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    # 这里把当前这段结构收束起来。
    }
    sub_msgs = [{"role": "user", "content": prompt}]
    resp = None
    # 这里会把当前序列或集合中的元素逐个取出来处理。
    for _ in range(30):
        # 子 Agent 使用自己的消息历史，和主 Agent 隔离。
        resp = client.messages.create(model=MODEL, messages=sub_msgs, tools=sub_tools, max_tokens=8000)
        sub_msgs.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "tool_use":
            # 这里直接跳出当前循环。
            break
        # 这里初始化本轮工具结果列表。
        results = []
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for b in resp.content:
            if b.type == "tool_use":
                h = sub_handlers.get(b.name, lambda **kw: "Unknown tool")
                # 这里把本轮工具结果加入 results，稍后统一回填给模型。
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": str(h(**b.input))[:50000]})
        sub_msgs.append({"role": "user", "content": results})
    if resp:
        return "".join(b.text for b in resp.content if hasattr(b, "text")) or "(no summary)"
    return "(subagent failed)"


# === 章节：技能加载（s05） ===
class SkillLoader:
    """扫描技能目录，并提供简介和完整技能正文。"""
    def __init__(self, skills_dir: Path):
        """扫描技能目录并缓存技能元数据与正文。"""
        # 这里执行当前语句。
        self.skills = {}
        if skills_dir.exists():
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for f in sorted(skills_dir.rglob("SKILL.md")):
                text = f.read_text()
                match = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
                # 这里执行当前语句。
                meta, body = {}, text
                if match:
                    # 这里会把当前序列或集合中的元素逐个取出来处理。
                    for line in match.group(1).strip().splitlines():
                        if ":" in line:
                            # 这里执行当前语句。
                            k, v = line.split(":", 1)
                            # 这里执行当前语句。
                            meta[k.strip()] = v.strip()
                    body = match.group(2).strip()
                name = meta.get("name", f.parent.name)
                # 这里执行当前语句。
                self.skills[name] = {"meta": meta, "body": body}
    def descriptions(self) -> str:
        """返回适合注入系统提示词的技能简介列表。"""
        if not self.skills: return "(no skills)"
        return "\n".join(f"  - {n}: {s['meta'].get('description', '-')}" for n, s in self.skills.items())
    def load(self, name: str) -> str:
        """返回指定技能的完整正文。"""
        s = self.skills.get(name)
        if not s: return f"Error: Unknown skill '{name}'. Available: {', '.join(self.skills.keys())}"
        return f"<skill name=\"{name}\">\n{s['body']}\n</skill>"


# === 章节：上下文压缩（s06） ===
def estimate_tokens(messages: list) -> int:
    """用粗略方法估算消息历史 token 数。"""
    return len(json.dumps(messages, default=str)) // 4
def microcompact(messages: list):
    """
    清理较旧的工具输出，减少上下文体积。

    这是“轻量压缩”，目标是以最小代价让上下文别长得太快。
    """
    indices = []
    # 这里会把当前序列或集合中的元素逐个取出来处理。
    for i, msg in enumerate(messages):
        if msg["role"] == "user" and isinstance(msg.get("content"), list):
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    indices.append(part)
    if len(indices) <= 3:
        return
    # 这里会把当前序列或集合中的元素逐个取出来处理。
    for part in indices[:-3]:
        if isinstance(part.get("content"), str) and len(part["content"]) > 100:
            # 这里执行当前语句。
            part["content"] = "[cleared]"
def auto_compact(messages: list) -> list:
    """
    把完整历史写盘，并用摘要替换消息上下文。

    这是“重度压缩”，用在上下文已经太长的场景。
    """
    TRANSCRIPT_DIR.mkdir(exist_ok=True)
    path = TRANSCRIPT_DIR / f"transcript_{int(time.time())}.jsonl"
    with open(path, "w") as f:
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for msg in messages:
            f.write(json.dumps(msg, default=str) + "\n")
    conv_text = json.dumps(messages, default=str)[-80000:]
    resp = client.messages.create(
        model=MODEL,
        messages=[{"role": "user", "content": f"Summarize for continuity:\n{conv_text}"}],
        max_tokens=2000,
    # 这里把当前这段结构收束起来。
    )
    # 这里把摘要结果保存到 summary 变量中。
    summary = resp.content[0].text
    return [
        {"role": "user", "content": f"[Compressed. Transcript: {path}]\n{summary}"},
    # 这里把当前这段结构收束起来。
    ]


# === 章节：文件任务系统（s07） ===
class TaskManager:
    """维护基于文件的持久化任务状态。"""
    def __init__(self):
        """初始化任务目录。"""
        TASKS_DIR.mkdir(exist_ok=True)
    def _next_id(self) -> int:
        """计算下一个可用任务 ID。"""
        ids = [int(f.stem.split("_")[1]) for f in TASKS_DIR.glob("task_*.json")]
        return max(ids, default=0) + 1
    def _load(self, tid: int) -> dict:
        """读取单个任务。"""
        p = TASKS_DIR / f"task_{tid}.json"
        if not p.exists(): raise ValueError(f"Task {tid} not found")
        return json.loads(p.read_text())
    def _save(self, task: dict):
        """把任务写回磁盘。"""
        (TASKS_DIR / f"task_{task['id']}.json").write_text(json.dumps(task, indent=2))
    def create(self, subject: str, description: str = "") -> str:
        """创建新任务。"""
        task = {"id": self._next_id(), "subject": subject, "description": description,
                # 这里设置当前字典中的一个键值项。
                "status": "pending", "owner": None, "blockedBy": []}
        self._save(task)
        return json.dumps(task, indent=2)
    def get(self, tid: int) -> str:
        """获取指定任务详情。"""
        return json.dumps(self._load(tid), indent=2)
    def update(self, tid: int, status: str = None,
               add_blocked_by: list = None, remove_blocked_by: list = None) -> str:
        """更新任务状态或依赖关系。"""
        task = self._load(tid)
        if status:
            # 这里执行当前语句。
            task["status"] = status
            if status == "completed":
                # 这里会把当前序列或集合中的元素逐个取出来处理。
                for f in TASKS_DIR.glob("task_*.json"):
                    t = json.loads(f.read_text())
                    if tid in t.get("blockedBy", []):
                        # 这里执行当前语句。
                        t["blockedBy"].remove(tid)
                        self._save(t)
            if status == "deleted":
                (TASKS_DIR / f"task_{tid}.json").unlink(missing_ok=True)
                return f"Task {tid} deleted"
        if add_blocked_by:
            # 这里执行当前语句。
            task["blockedBy"] = list(set(task["blockedBy"] + add_blocked_by))
        if remove_blocked_by:
            # 这里执行当前语句。
            task["blockedBy"] = [x for x in task["blockedBy"] if x not in remove_blocked_by]
        self._save(task)
        return json.dumps(task, indent=2)
    def list_all(self) -> str:
        """按摘要格式列出全部任务。"""
        tasks = [json.loads(f.read_text()) for f in sorted(TASKS_DIR.glob("task_*.json"))]
        if not tasks: return "No tasks."
        lines = []
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for t in tasks:
            m = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}.get(t["status"], "[?]")
            owner = f" @{t['owner']}" if t.get("owner") else ""
            blocked = f" (blocked by: {t['blockedBy']})" if t.get("blockedBy") else ""
            # 这里向文本行列表中追加一项。
            lines.append(f"{m} #{t['id']}: {t['subject']}{owner}{blocked}")
        return "\n".join(lines)
    def claim(self, tid: int, owner: str) -> str:
        """把任务标记为某个 owner 正在处理。"""
        task = self._load(tid)
        # 这里执行当前语句。
        task["owner"] = owner
        # 这里执行当前语句。
        task["status"] = "in_progress"
        self._save(task)
        return f"Claimed task #{tid} for {owner}"


# === 章节：后台任务（s08） ===
class BackgroundManager:
    """统一管理后台命令线程和完成通知。"""
    def __init__(self):
        """维护后台任务状态和通知队列。"""
        # 这里执行当前语句。
        self.tasks = {}
        # 这里执行当前语句。
        self.notifications = Queue()
    def run(self, command: str, timeout: int = 120) -> str:
        """启动后台线程执行命令，并立即返回任务 ID。"""
        tid = str(uuid.uuid4())[:8]
        # 这里执行当前语句。
        self.tasks[tid] = {"status": "running", "command": command, "result": None}
        threading.Thread(target=self._exec, args=(tid, command, timeout), daemon=True).start()
        return f"Background task {tid} started: {command[:80]}"
    def _exec(self, tid: str, command: str, timeout: int):
        """后台线程入口：执行命令并把结果投递进通知队列。"""
        # 先尝试执行下面这段逻辑。
        try:
            r = subprocess.run(command, shell=True, cwd=WORKDIR,
                               capture_output=True, text=True, timeout=timeout)
            # 这里把当前执行结果保存到 output 变量中。
            output = (r.stdout + r.stderr).strip()[:50000]
            # 这里执行当前语句。
            self.tasks[tid].update({"status": "completed", "result": output or "(no output)"})
        # 如果上面的代码报错，就转到这个异常处理分支。
        except Exception as e:
            # 这里执行当前语句。
            self.tasks[tid].update({"status": "error", "result": str(e)})
        self.notifications.put({"task_id": tid, "status": self.tasks[tid]["status"],
                                # 这里设置当前字典中的一个键值项。
                                "result": self.tasks[tid]["result"][:500]})
    def check(self, tid: str = None) -> str:
        """查询单个后台任务或列出全部后台任务。"""
        if tid:
            t = self.tasks.get(tid)
            return f"[{t['status']}] {t.get('result') or '(running)'}" if t else f"Unknown: {tid}"
        return "\n".join(f"{k}: [{v['status']}] {v['command'][:60]}" for k, v in self.tasks.items()) or "No bg tasks."
    def drain(self) -> list:
        """取出并清空当前通知队列。"""
        notifs = []
        # 只要条件还成立，就会继续重复当前循环。
        while not self.notifications.empty():
            notifs.append(self.notifications.get_nowait())
        return notifs


# === 章节：消息系统（s09） ===
class MessageBus:
    """负责团队成员之间的文件式消息传递。"""
    def __init__(self):
        """初始化团队收件箱目录。"""
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
    def send(self, sender: str, to: str, content: str,
             msg_type: str = "message", extra: dict = None) -> str:
        """向某个收件箱追加一条消息。"""
        msg = {"type": msg_type, "from": sender, "content": content,
               # 这里设置当前字典中的一个键值项。
               "timestamp": time.time()}
        if extra: msg.update(extra)
        with open(INBOX_DIR / f"{to}.jsonl", "a") as f:
            f.write(json.dumps(msg) + "\n")
        return f"Sent {msg_type} to {to}"
    def read_inbox(self, name: str) -> list:
        """读取并清空指定名称的收件箱。"""
        path = INBOX_DIR / f"{name}.jsonl"
        if not path.exists(): return []
        msgs = [json.loads(l) for l in path.read_text().strip().splitlines() if l]
        path.write_text("")
        return msgs
    def broadcast(self, sender: str, content: str, names: list) -> str:
        """向团队中除发送者外的成员广播消息。"""
        count = 0
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for n in names:
            if n != sender:
                self.send(sender, n, content, "broadcast")
                # 这里执行当前语句。
                count += 1
        return f"Broadcast to {count} teammates"


# === 章节：关机与计划审批跟踪（s10） ===
shutdown_requests = {}
plan_requests = {}


# === 章节：团队协作与自治（s09/s11） ===
class TeammateManager:
    """负责完整参考实现中的队友生命周期与自治行为。"""
    def __init__(self, bus: MessageBus, task_mgr: TaskManager):
        """初始化团队配置、消息总线和任务管理器。"""
        TEAM_DIR.mkdir(exist_ok=True)
        # 这里执行当前语句。
        self.bus = bus
        # 这里执行当前语句。
        self.task_mgr = task_mgr
        # 这里执行当前语句。
        self.config_path = TEAM_DIR / "config.json"
        # 这里执行当前语句。
        self.config = self._load()
        # 这里执行当前语句。
        self.threads = {}
    def _load(self) -> dict:
        """读取团队配置。"""
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}
    def _save(self):
        """保存团队配置。"""
        self.config_path.write_text(json.dumps(self.config, indent=2))
    def _find(self, name: str) -> dict:
        """按名称查找队友配置项。"""
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for m in self.config["members"]:
            if m["name"] == name: return m
        return None
    def spawn(self, name: str, role: str, prompt: str) -> str:
        """启动或唤醒一个持久化队友线程。"""
        member = self._find(name)
        if member:
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            # 这里执行当前语句。
            member["status"] = "working"
            # 这里执行当前语句。
            member["role"] = role
        # 如果前面的条件都不满足，就走这里的兜底分支。
        else:
            member = {"name": name, "role": role, "status": "working"}
            # 这里执行当前语句。
            self.config["members"].append(member)
        self._save()
        threading.Thread(target=self._loop, args=(name, role, prompt), daemon=True).start()
        return f"Spawned '{name}' (role: {role})"
    def _set_status(self, name: str, status: str):
        """更新队友状态并持久化。"""
        member = self._find(name)
        if member:
            # 这里执行当前语句。
            member["status"] = status
            self._save()
    def _loop(self, name: str, role: str, prompt: str):
        """
        队友主循环，分为工作阶段和空闲轮询阶段。

        这是 s09-s11 团队机制在总装版里的合并入口。
        """
        team_name = self.config["team_name"]
        # 总装版里的队友提示词继承了 s11 的自治思想：
        # 队友完成当前工作后应进入 idle，并继续自动认领新任务，
        # 而不是一直等主控显式唤醒。
        sys_prompt = (f"You are '{name}', role: {role}, team: {team_name}, at {WORKDIR}. "
                      f"Use idle when done with current work. You may auto-claim tasks.")
        # 这里初始化或重建消息历史。
        messages = [{"role": "user", "content": prompt}]
        # 这里准备当前要提供给模型使用的工具列表。
        tools = [
            {"name": "bash", "description": "Run command.", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
            {"name": "read_file", "description": "Read file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
            {"name": "write_file", "description": "Write file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
            {"name": "edit_file", "description": "Edit file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
            {"name": "send_message", "description": "Send message.", "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}}, "required": ["to", "content"]}},
            {"name": "idle", "description": "Signal no more work.", "input_schema": {"type": "object", "properties": {}}},
            {"name": "claim_task", "description": "Claim task by ID.", "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
        # 这里把当前这段结构收束起来。
        ]
        # 只要条件还成立，就会继续重复当前循环。
        while True:
            # -- 工作阶段 --
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for _ in range(50):
                # 队友每轮开始前都会先收信，再决定下一步动作。
                inbox = self.bus.read_inbox(name)
                # 这里会把当前序列或集合中的元素逐个取出来处理。
                for msg in inbox:
                    if msg.get("type") == "shutdown_request":
                        self._set_status(name, "shutdown")
                        return
                    # 这里把新内容追加进消息历史，供下一轮继续使用。
                    messages.append({"role": "user", "content": json.dumps(msg)})
                # 先尝试执行下面这段逻辑。
                try:
                    # 这里把模型返回结果保存到 response 变量中。
                    response = client.messages.create(
                        model=MODEL, system=sys_prompt, messages=messages,
                        tools=tools, max_tokens=8000)
                # 如果上面的代码报错，就转到这个异常处理分支。
                except Exception:
                    self._set_status(name, "shutdown")
                    return
                # 这里把新内容追加进消息历史，供下一轮继续使用。
                messages.append({"role": "assistant", "content": response.content})
                if response.stop_reason != "tool_use":
                    # 这里直接跳出当前循环。
                    break
                # 这里初始化本轮工具结果列表。
                results = []
                idle_requested = False
                # 这里会把当前序列或集合中的元素逐个取出来处理。
                for block in response.content:
                    if block.type == "tool_use":
                        if block.name == "idle":
                            idle_requested = True
                            # 这里把当前执行结果保存到 output 变量中。
                            output = "Entering idle phase."
                        # 如果前面的条件没命中，但当前条件成立，就进入这个分支。
                        elif block.name == "claim_task":
                            # 队友可以主动认领任务板中的任务。
                            # 这里把当前执行结果保存到 output 变量中。
                            output = self.task_mgr.claim(block.input["task_id"], name)
                        # 如果前面的条件没命中，但当前条件成立，就进入这个分支。
                        elif block.name == "send_message":
                            # 这里把当前执行结果保存到 output 变量中。
                            output = self.bus.send(name, block.input["to"], block.input["content"])
                        # 如果前面的条件都不满足，就走这里的兜底分支。
                        else:
                            dispatch = {"bash": lambda **kw: run_bash(kw["command"]),
                                        # 这里设置当前字典中的一个键值项。
                                        "read_file": lambda **kw: run_read(kw["path"]),
                                        # 这里设置当前字典中的一个键值项。
                                        "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
                                        # 这里设置当前字典中的一个键值项。
                                        "edit_file": lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"])}
                            # 这里把当前执行结果保存到 output 变量中。
                            output = dispatch.get(block.name, lambda **kw: "Unknown")(**block.input)
                        # 这里把信息打印到终端，方便观察当前运行结果。
                        print(f"  [{name}] {block.name}: {str(output)[:120]}")
                        # 这里把本轮工具结果加入 results，稍后统一回填给模型。
                        results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
                # 这里把新内容追加进消息历史，供下一轮继续使用。
                messages.append({"role": "user", "content": results})
                if idle_requested:
                    # 这里直接跳出当前循环。
                    break
            # -- 空闲阶段：轮询消息和未认领任务 --
            self._set_status(name, "idle")
            resume = False
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for _ in range(IDLE_TIMEOUT // max(POLL_INTERVAL, 1)):
                # 这里让当前线程暂停一段时间。
                time.sleep(POLL_INTERVAL)
                inbox = self.bus.read_inbox(name)
                if inbox:
                    # 这里会把当前序列或集合中的元素逐个取出来处理。
                    for msg in inbox:
                        if msg.get("type") == "shutdown_request":
                            self._set_status(name, "shutdown")
                            return
                        # 这里把新内容追加进消息历史，供下一轮继续使用。
                        messages.append({"role": "user", "content": json.dumps(msg)})
                    resume = True
                    # 这里直接跳出当前循环。
                    break
                unclaimed = []
                # 这里会把当前序列或集合中的元素逐个取出来处理。
                for f in sorted(TASKS_DIR.glob("task_*.json")):
                    t = json.loads(f.read_text())
                    if t.get("status") == "pending" and not t.get("owner") and not t.get("blockedBy"):
                        unclaimed.append(t)
                if unclaimed:
                    # 如果发现了无主任务，就自动认领并恢复工作阶段。
                    task = unclaimed[0]
                    self.task_mgr.claim(task["id"], name)
                    # 当上下文被压缩得很短时，重新注入身份提示，避免角色漂移。
                    if len(messages) <= 3:
                        messages.insert(0, {"role": "user", "content":
                            # 这里执行当前语句。
                            f"<identity>You are '{name}', role: {role}, team: {team_name}.</identity>"})
                        messages.insert(1, {"role": "assistant", "content": f"I am {name}. Continuing."})
                    # 这里把新内容追加进消息历史，供下一轮继续使用。
                    messages.append({"role": "user", "content":
                        # 这里执行当前语句。
                        f"<auto-claimed>Task #{task['id']}: {task['subject']}\n{task.get('description', '')}</auto-claimed>"})
                    # 这里把新内容追加进消息历史，供下一轮继续使用。
                    messages.append({"role": "assistant", "content": f"Claimed task #{task['id']}. Working on it."})
                    resume = True
                    # 这里直接跳出当前循环。
                    break
            if not resume:
                self._set_status(name, "shutdown")
                return
            self._set_status(name, "working")
    def list_all(self) -> str:
        """列出所有队友及其当前状态。"""
        if not self.config["members"]: return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for m in self.config["members"]:
            # 这里向文本行列表中追加一项。
            lines.append(f"  {m['name']} ({m['role']}): {m['status']}")
        return "\n".join(lines)
    def member_names(self) -> list:
        """返回团队成员名称列表。"""
        return [m["name"] for m in self.config["members"]]


# === 章节：全局实例 ===
# 这里集中创建各子系统的单例对象。
# 可以把它们看成“主循环会反复使用的全局服务”。
TODO = TodoManager()
SKILLS = SkillLoader(SKILLS_DIR)
TASK_MGR = TaskManager()
BG = BackgroundManager()
BUS = MessageBus()
TEAM = TeammateManager(BUS, TASK_MGR)

# === 章节：系统提示词 ===
# 总装版的 system prompt 会把多章节能力一次性交给模型。
# 这里的重点不是单独强调某一个工具，而是明确各类能力的默认分工：
# - 长期多步骤任务优先走 task_* 工具
# - 短期检查清单用 TodoWrite
# - 子任务拆分交给 task
# - 专门知识按需通过 load_skill 读取
SYSTEM = f"""You are a coding agent at {WORKDIR}. Use tools to solve tasks.
Prefer task_create/task_update/task_list for multi-step work. Use TodoWrite for short checklists.
Use task for subagent delegation. Use load_skill for specialized knowledge.
Skills: {SKILLS.descriptions()}"""


# === 章节：关机协议（s10） ===
def handle_shutdown_request(teammate: str) -> str:
    """向指定队友发送关机请求，并记录 request_id。"""
    req_id = str(uuid.uuid4())[:8]
    # 这里执行当前语句。
    shutdown_requests[req_id] = {"target": teammate, "status": "pending"}
    BUS.send("lead", teammate, "Please shut down.", "shutdown_request", {"request_id": req_id})
    return f"Shutdown request {req_id} sent to '{teammate}'"

# === 章节：计划审批（s10） ===
def handle_plan_review(request_id: str, approve: bool, feedback: str = "") -> str:
    """审批某个队友提交的计划。"""
    req = plan_requests.get(request_id)
    if not req: return f"Error: Unknown plan request_id '{request_id}'"
    # 这里执行当前语句。
    req["status"] = "approved" if approve else "rejected"
    BUS.send("lead", req["from"], feedback, "plan_approval_response",
             {"request_id": request_id, "approve": approve, "feedback": feedback})
    return f"Plan {req['status']} for '{req['from']}'"


# === 章节：工具分发（s02） ===
# 这张表是总装版的“总路由表”。
# 各节新增的能力，最终都会汇总到这里。
TOOL_HANDLERS = {
    # 这里设置当前字典中的一个键值项。
    "bash":             lambda **kw: run_bash(kw["command"]),
    # 这里设置当前字典中的一个键值项。
    "read_file":        lambda **kw: run_read(kw["path"], kw.get("limit")),
    # 这里设置当前字典中的一个键值项。
    "write_file":       lambda **kw: run_write(kw["path"], kw["content"]),
    # 这里设置当前字典中的一个键值项。
    "edit_file":        lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    # 这里设置当前字典中的一个键值项。
    "TodoWrite":        lambda **kw: TODO.update(kw["items"]),
    # 这里设置当前字典中的一个键值项。
    "task":             lambda **kw: run_subagent(kw["prompt"], kw.get("agent_type", "Explore")),
    # 这里设置当前字典中的一个键值项。
    "load_skill":       lambda **kw: SKILLS.load(kw["name"]),
    # 这里设置当前字典中的一个键值项。
    "compress":         lambda **kw: "Compressing...",
    # 这里设置当前字典中的一个键值项。
    "background_run":   lambda **kw: BG.run(kw["command"], kw.get("timeout", 120)),
    # 这里设置当前字典中的一个键值项。
    "check_background": lambda **kw: BG.check(kw.get("task_id")),
    # 这里设置当前字典中的一个键值项。
    "task_create":      lambda **kw: TASK_MGR.create(kw["subject"], kw.get("description", "")),
    # 这里设置当前字典中的一个键值项。
    "task_get":         lambda **kw: TASK_MGR.get(kw["task_id"]),
    # 这里设置当前字典中的一个键值项。
    "task_update":      lambda **kw: TASK_MGR.update(kw["task_id"], kw.get("status"), kw.get("add_blocked_by"), kw.get("remove_blocked_by")),
    # 这里设置当前字典中的一个键值项。
    "task_list":        lambda **kw: TASK_MGR.list_all(),
    # 这里设置当前字典中的一个键值项。
    "spawn_teammate":   lambda **kw: TEAM.spawn(kw["name"], kw["role"], kw["prompt"]),
    # 这里设置当前字典中的一个键值项。
    "list_teammates":   lambda **kw: TEAM.list_all(),
    # 这里设置当前字典中的一个键值项。
    "send_message":     lambda **kw: BUS.send("lead", kw["to"], kw["content"], kw.get("msg_type", "message")),
    # 这里设置当前字典中的一个键值项。
    "read_inbox":       lambda **kw: json.dumps(BUS.read_inbox("lead"), indent=2),
    # 这里设置当前字典中的一个键值项。
    "broadcast":        lambda **kw: BUS.broadcast("lead", kw["content"], TEAM.member_names()),
    # 这里设置当前字典中的一个键值项。
    "shutdown_request": lambda **kw: handle_shutdown_request(kw["teammate"]),
    # 这里设置当前字典中的一个键值项。
    "plan_approval":    lambda **kw: handle_plan_review(kw["request_id"], kw["approve"], kw.get("feedback", "")),
    # 这里设置当前字典中的一个键值项。
    "idle":             lambda **kw: "Lead does not idle.",
    # 这里设置当前字典中的一个键值项。
    "claim_task":       lambda **kw: TASK_MGR.claim(kw["task_id"], "lead"),
# 这里把当前这段结构收束起来。
}
TOOLS = [
    {"name": "bash", "description": "Run a shell command.",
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
    {"name": "TodoWrite", "description": "Update task tracking list.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"content": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}, "activeForm": {"type": "string"}}, "required": ["content", "status", "activeForm"]}}}, "required": ["items"]}},
    {"name": "task", "description": "Spawn a subagent for isolated exploration or work.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"prompt": {"type": "string"}, "agent_type": {"type": "string", "enum": ["Explore", "general-purpose"]}}, "required": ["prompt"]}},
    {"name": "load_skill", "description": "Load specialized knowledge by name.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "compress", "description": "Manually compress conversation context.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "background_run", "description": "Run command in background thread.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["command"]}},
    {"name": "check_background", "description": "Check background task status.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}}},
    {"name": "task_create", "description": "Create a persistent file task.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"subject": {"type": "string"}, "description": {"type": "string"}}, "required": ["subject"]}},
    {"name": "task_get", "description": "Get task details by ID.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
    {"name": "task_update", "description": "Update task status or dependencies.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "deleted"]}, "add_blocked_by": {"type": "array", "items": {"type": "integer"}}, "remove_blocked_by": {"type": "array", "items": {"type": "integer"}}}, "required": ["task_id"]}},
    {"name": "task_list", "description": "List all tasks.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "spawn_teammate", "description": "Spawn a persistent autonomous teammate.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "prompt": {"type": "string"}}, "required": ["name", "role", "prompt"]}},
    {"name": "list_teammates", "description": "List all teammates.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_message", "description": "Send a message to a teammate.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
    {"name": "read_inbox", "description": "Read and drain the lead's inbox.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "broadcast", "description": "Send message to all teammates.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},
    {"name": "shutdown_request", "description": "Request a teammate to shut down.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"teammate": {"type": "string"}}, "required": ["teammate"]}},
    {"name": "plan_approval", "description": "Approve or reject a teammate's plan.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}, "approve": {"type": "boolean"}, "feedback": {"type": "string"}}, "required": ["request_id", "approve"]}},
    {"name": "idle", "description": "Enter idle state.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "claim_task", "description": "Claim a task from the board.",
     # 这里设置当前字典中的一个键值项。
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
# 这里把当前这段结构收束起来。
]


# === 章节：Agent 主循环 ===
def agent_loop(messages: list):
    """执行完整参考实现的主循环，串起压缩、后台、团队和工具调度。"""
    rounds_without_todo = 0
    # 只要条件还成立，就会继续重复当前循环。
    while True:
        # s06：先执行压缩流水线，避免上下文无限膨胀。
        microcompact(messages)
        if estimate_tokens(messages) > TOKEN_THRESHOLD:
            # 这里把信息打印到终端，方便观察当前运行结果。
            print("[auto-compact triggered]")
            # 这里执行当前语句。
            messages[:] = auto_compact(messages)

        # s08：把后台任务的完成通知注入给模型。
        notifs = BG.drain()
        if notifs:
            txt = "\n".join(f"[bg:{n['task_id']}] {n['status']}: {n['result']}" for n in notifs)
            # 这里把新内容追加进消息历史，供下一轮继续使用。
            messages.append({"role": "user", "content": f"<background-results>\n{txt}\n</background-results>"})

        # s10：同步 lead 收件箱，避免错过队友的协议消息或普通消息。
        inbox = BUS.read_inbox("lead")
        if inbox:
            # 这里把新内容追加进消息历史，供下一轮继续使用。
            messages.append({"role": "user", "content": f"<inbox>{json.dumps(inbox, indent=2)}</inbox>"})

        # 调用模型生成下一步动作。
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

        # 执行模型请求的工具调用，并把结果回填给它。
        # 这里初始化本轮工具结果列表。
        results = []
        used_todo = False
        manual_compress = False
        # 这里会把当前序列或集合中的元素逐个取出来处理。
        for block in response.content:
            if block.type == "tool_use":
                if block.name == "compress":
                    # 手动压缩会在本轮所有工具执行完之后统一处理。
                    manual_compress = True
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
                if block.name == "TodoWrite":
                    # 记录本轮是否更新了 todo，后面决定要不要提醒。
                    used_todo = True
        # s03：只有存在未完成 todo 时，才按轮次插入提醒。
        rounds_without_todo = 0 if used_todo else rounds_without_todo + 1
        if TODO.has_open_items() and rounds_without_todo >= 3:
            # 这里把本轮工具结果加入 results，稍后统一回填给模型。
            results.append({"type": "text", "text": "<reminder>Update your todos.</reminder>"})
        # 这里把新内容追加进消息历史，供下一轮继续使用。
        messages.append({"role": "user", "content": results})
        # s06：如果模型显式请求压缩，则立即压缩并结束当前轮循环。
        if manual_compress:
            # 这里把信息打印到终端，方便观察当前运行结果。
            print("[manual compact]")
            # 这里执行当前语句。
            messages[:] = auto_compact(messages)
            return


# === 章节：命令行 REPL ===
if __name__ == "__main__":
    # 这层 REPL 只是总装版的命令行外壳。
    # 真正的能力都在前面的各个子系统和 agent_loop 里。
    # 这里初始化会话历史。
    history = []
    # 只要条件还成立，就会继续重复当前循环。
    while True:
        # 先尝试执行下面这段逻辑。
        try:
            # 读取用户输入。
            # 这里把用户输入保存到 query 变量中。
            query = input("\033[36ms_full >> \033[0m")
        # 如果上面的代码报错，就转到这个异常处理分支。
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里直接跳出当前循环。
            break
        # 空输入、q、exit 都视为退出 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里直接跳出当前循环。
            break
        # `/compact` 是本地快捷命令，直接强制压缩当前 history。
        if query.strip() == "/compact":
            if history:
                # 这里把信息打印到终端，方便观察当前运行结果。
                print("[manual compact via /compact]")
                # 这里执行当前语句。
                history[:] = auto_compact(history)
            # 这里跳过本轮剩余逻辑，直接进入下一轮。
            continue
        # `/tasks` 快速查看任务板。
        if query.strip() == "/tasks":
            # 这里把信息打印到终端，方便观察当前运行结果。
            print(TASK_MGR.list_all())
            # 这里跳过本轮剩余逻辑，直接进入下一轮。
            continue
        # `/team` 快速查看团队状态。
        if query.strip() == "/team":
            # 这里把信息打印到终端，方便观察当前运行结果。
            print(TEAM.list_all())
            # 这里跳过本轮剩余逻辑，直接进入下一轮。
            continue
        # `/inbox` 直接查看 lead 收件箱。
        if query.strip() == "/inbox":
            # 这里把信息打印到终端，方便观察当前运行结果。
            print(json.dumps(BUS.read_inbox("lead"), indent=2))
            # 这里跳过本轮剩余逻辑，直接进入下一轮。
            continue

        # 普通输入交给总装版 Agent 循环处理。
        # 这里把用户输入追加进会话历史。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 打印 assistant 最终回复里的文本块。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            # 这里会把当前序列或集合中的元素逐个取出来处理。
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把信息打印到终端，方便观察当前运行结果。
                    print(block.text)
        # 空行用于分隔轮次。
        # 这里把信息打印到终端，方便观察当前运行结果。
        print()
