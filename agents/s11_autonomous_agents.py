#!/usr/bin/env python3
# 运行骨架：自治模式，让模型在没人明确吩咐时也能自己找活干。
"""
s11_autonomous_agents.py - 自治 Agent

这里在 s10 协议层之上再加入三件事：空闲轮询任务板、自动认领无人任务，
以及在上下文压缩后重新注入身份信息。

    Teammate lifecycle:
    +-------+
    | spawn |
    +---+---+
        |
        v
    +-------+  tool_use    +-------+
    | WORK  | <----------- |  LLM  |
    +---+---+              +-------+
        |
        | stop_reason != tool_use
        v
    +--------+
    | IDLE   | poll every 5s for up to 60s
    +---+----+
        |
        +---> check inbox -> message? -> resume WORK
        |
        +---> scan .tasks/ -> unclaimed? -> claim -> resume WORK
        |
        +---> timeout (60s) -> shutdown

    Identity re-injection after compression:
    messages = [identity_block, ...remaining...]
    "You are 'coder', role: backend, team: my-team"

关键点："Agent 能自己发现并接手工作。"

如果你是初学者，可以把这个文件理解成：
"队友不再等主管派活，而是会自己轮询看看有没有新任务。"

这里最重要的新增不是某个单独工具，而是“生命周期”变了：

- 工作阶段：像普通 Agent 一样思考和调工具
- 空闲阶段：定时检查 inbox 和任务板
- 找到新活：自动恢复工作
- 长时间没活：自己关机

这就让队友从“被动 worker”变成了“会自找事情做的 worker”。
"""

# 这里导入 json，供后面代码使用。
import json
# 这里导入 os，供后面代码使用。
import os
# 这里导入 subprocess，供后面代码使用。
import subprocess
# 这里导入 threading，供后面代码使用。
import threading
# 这里导入 time，供后面代码使用。
import time
# 这里导入 uuid，供后面代码使用。
import uuid
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 的作用是：如果环境里已经有同名配置，也照样用 .env 的值覆盖。
# 这样能降低历史终端配置或系统配置对当前示例的干扰。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 可以当成字典来看，里面存的是当前进程的环境变量。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的意思是：
    # 如果存在这个变量，就删除；如果不存在，就返回 None，不报错。
    # 这样能更安全地清理掉可能干扰自定义网关的默认 token。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]
TEAM_DIR = WORKDIR / ".team"
INBOX_DIR = TEAM_DIR / "inbox"
TASKS_DIR = WORKDIR / ".tasks"
POLL_INTERVAL = 5
IDLE_TIMEOUT = 60

# 这两个参数共同决定：
# 队友在空闲阶段多久轮询一次，以及总共会等多久。
# 这份主控 Agent 的 system prompt 和 s09/s10 相比又前进了一步：
# 它明确告诉模型“队友是自治的”，也就是他们不只是被动等指派，
# 还会自己寻找和认领可做的任务。
SYSTEM = f"You are a team lead at {WORKDIR}. Teammates are autonomous -- they find work themselves."
VALID_MSG_TYPES = {
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_approval_response",
}

# -- 请求跟踪器 --
shutdown_requests = {}
plan_requests = {}
_tracker_lock = threading.Lock()

# 认领任务时需要额外的锁，避免多个队友同时抢到同一条任务。
_claim_lock = threading.Lock()


# -- MessageBus：每个队友一个 JSONL 收件箱 --
class MessageBus:
    """基于 JSONL 文件的团队消息总线。"""
    def __init__(self, inbox_dir: Path):
        """初始化收件箱目录。"""
        self.dir = inbox_dir
        self.dir.mkdir(parents=True, exist_ok=True)
    def send(self, sender: str, to: str, content: str,
             msg_type: str = "message", extra: dict = None) -> str:
        """向目标队友追加一条消息。"""
        if msg_type not in VALID_MSG_TYPES:
            return f"Error: Invalid type '{msg_type}'. Valid: {VALID_MSG_TYPES}"
        msg = {
            "type": msg_type,
            "from": sender,
            "content": content,
            "timestamp": time.time(),
        }
        if extra:
            msg.update(extra)
        inbox_path = self.dir / f"{to}.jsonl"
        # 在上下文管理器中执行下面的代码。
        with open(inbox_path, "a") as f:
            f.write(json.dumps(msg) + "\n")
        return f"Sent {msg_type} to {to}"
    def read_inbox(self, name: str) -> list:
        """读取并清空指定队友的收件箱。"""
        inbox_path = self.dir / f"{name}.jsonl"
        if not inbox_path.exists():
            return []
        # 这里初始化或重建当前要发给模型的消息历史。
        messages = []
        for line in inbox_path.read_text().strip().splitlines():
            if line:
                # 这里把新的内容追加到消息历史中。
                messages.append(json.loads(line))
        inbox_path.write_text("")
        return messages
    def broadcast(self, sender: str, content: str, teammates: list) -> str:
        """把消息广播给除发送者外的所有队友。"""
        count = 0
        for name in teammates:
            if name != sender:
                self.send(sender, name, content, "broadcast")
                count += 1
        return f"Broadcast to {count} teammates"
BUS = MessageBus(INBOX_DIR)


# -- 任务板扫描 --
def scan_unclaimed_tasks() -> list:
    """
    扫描任务目录，返回可立即认领的未分配任务。

    这里的筛选条件是：
    pending、无人 owner、没有 blockedBy。
    """
    TASKS_DIR.mkdir(exist_ok=True)
    unclaimed = []
    for f in sorted(TASKS_DIR.glob("task_*.json")):
        task = json.loads(f.read_text())
        if (task.get("status") == "pending"
                and not task.get("owner")
                and not task.get("blockedBy")):
            unclaimed.append(task)
    return unclaimed
def claim_task(task_id: int, owner: str) -> str:
    """
    原子化认领任务，避免多个自治队友抢到同一项工作。

    “原子化”在这里主要靠 `_claim_lock` 保证。
    """
    # 在上下文管理器中执行下面的代码。
    with _claim_lock:
        path = TASKS_DIR / f"task_{task_id}.json"
        if not path.exists():
            return f"Error: Task {task_id} not found"
        task = json.loads(path.read_text())
        if task.get("owner"):
            existing_owner = task.get("owner") or "someone else"
            return f"Error: Task {task_id} has already been claimed by {existing_owner}"
        if task.get("status") != "pending":
            status = task.get("status")
            return f"Error: Task {task_id} cannot be claimed because its status is '{status}'"
        if task.get("blockedBy"):
            return f"Error: Task {task_id} is blocked by other task(s) and cannot be claimed yet"
        task["owner"] = owner
        task["status"] = "in_progress"
        path.write_text(json.dumps(task, indent=2))
    return f"Claimed task #{task_id} for {owner}"


# -- 压缩后重新注入身份信息 --
def make_identity_block(name: str, role: str, team_name: str) -> dict:
    """生成一条身份提示，帮助被压缩后的上下文恢复角色设定。"""
    return {
        "role": "user",
        "content": f"<identity>You are '{name}', role: {role}, team: {team_name}. Continue your work.</identity>",
    }


# -- Autonomous TeammateManager：自治队友管理器 --
class TeammateManager:
    """负责运行会主动找活、主动轮询的自治队友线程。"""
    def __init__(self, team_dir: Path):
        """初始化团队目录、配置和线程表。"""
        self.dir = team_dir
        self.dir.mkdir(exist_ok=True)
        self.config_path = self.dir / "config.json"
        self.config = self._load_config()
        self.threads = {}
    def _load_config(self) -> dict:
        """读取团队配置，若不存在则返回默认配置。"""
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}
    def _save_config(self):
        """把当前配置写回磁盘。"""
        self.config_path.write_text(json.dumps(self.config, indent=2))
    def _find_member(self, name: str) -> dict:
        """按名称查找队友。"""
        for m in self.config["members"]:
            if m["name"] == name:
                return m
        return None
    def _set_status(self, name: str, status: str):
        """更新某个队友的状态并持久化。"""
        member = self._find_member(name)
        if member:
            member["status"] = status
            self._save_config()
    def spawn(self, name: str, role: str, prompt: str) -> str:
        """启动一个自治队友线程。"""
        member = self._find_member(name)
        if member:
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            member["status"] = "working"
            member["role"] = role
        else:
            member = {"name": name, "role": role, "status": "working"}
            self.config["members"].append(member)
        self._save_config()
        thread = threading.Thread(
            target=self._loop,
            args=(name, role, prompt),
            daemon=True,
        )
        self.threads[name] = thread
        thread.start()
        return f"Spawned '{name}' (role: {role})"
    def _loop(self, name: str, role: str, prompt: str):
        """
        自治队友主循环，分为工作阶段和空闲轮询阶段。

        这是本文件最核心的部分：
        它把“会工作”和“会等活”结合到了同一个线程里。
        """
        team_name = self.config["team_name"]
        # 这里的队友 system prompt 重点强调“自治工作模式”：
        # 当前任务做完后，不是直接停住，而是调用 idle 进入待机，
        # 然后继续自动领取新的任务。
        sys_prompt = (
            f"You are '{name}', role: {role}, team: {team_name}, at {WORKDIR}. "
            f"Use idle tool when you have no more work. You will auto-claim new tasks."
        )
        # 这里初始化或重建当前要发给模型的消息历史。
        messages = [{"role": "user", "content": prompt}]
        # 这里准备当前要提供给模型使用的工具列表。
        tools = self._teammate_tools()

        # 在条件成立时持续执行当前循环。
        while True:
            # -- 工作阶段：像普通 Agent 一样持续思考和调工具 --
            for _ in range(50):
                inbox = BUS.read_inbox(name)
                for msg in inbox:
                    if msg.get("type") == "shutdown_request":
                        self._set_status(name, "shutdown")
                        return
                    # 这里把新的内容追加到消息历史中。
                    messages.append({"role": "user", "content": json.dumps(msg)})
                try:
                    # 这里把模型本轮返回的结果保存到 response 中。
                    response = client.messages.create(
                        model=MODEL,
                        system=sys_prompt,
                        messages=messages,
                        tools=tools,
                        max_tokens=8000,
                    )
                except Exception:
                    self._set_status(name, "idle")
                    return
                # 这里把新的内容追加到消息历史中。
                messages.append({"role": "assistant", "content": response.content})
                if response.stop_reason != "tool_use":
                    # 这里跳出当前循环。
                    break
                # 这里准备一个空列表，用来收集本轮工具执行结果。
                results = []
                idle_requested = False
                for block in response.content:
                    if block.type == "tool_use":
                        if block.name == "idle":
                            # 模型显式表示“当前没有活了”，转入空闲轮询态。
                            idle_requested = True
                            # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                            output = "Entering idle phase. Will poll for new tasks."
                        else:
                            # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                            output = self._exec(name, block.name, block.input)
                        # 这里把结果打印到终端。
                        print(f"  [{name}] {block.name}: {str(output)[:120]}")
                        # 这里把本轮工具结果加入结果列表。
                        results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": str(output),
                        })
                # 这里把新的内容追加到消息历史中。
                messages.append({"role": "user", "content": results})
                if idle_requested:
                    # 这里跳出当前循环。
                    break

            # -- 空闲阶段：轮询收件箱和任务板，看看是否有新工作 --
            self._set_status(name, "idle")
            resume = False
            polls = IDLE_TIMEOUT // max(POLL_INTERVAL, 1)
            for _ in range(polls):
                # 这里让当前线程暂停一段时间。
                time.sleep(POLL_INTERVAL)
                inbox = BUS.read_inbox(name)
                if inbox:
                    # 只要有新消息，就退出空闲态，恢复工作。
                    for msg in inbox:
                        if msg.get("type") == "shutdown_request":
                            self._set_status(name, "shutdown")
                            return
                        # 这里把新的内容追加到消息历史中。
                        messages.append({"role": "user", "content": json.dumps(msg)})
                    resume = True
                    # 这里跳出当前循环。
                    break
                unclaimed = scan_unclaimed_tasks()
                if unclaimed:
                    # 这里选择最前面的一个可认领任务，作为自动接手目标。
                    task = unclaimed[0]
                    result = claim_task(task["id"], name)
                    if result.startswith("Error:"):
                        # 这里跳过本轮后续逻辑，直接进入下一轮循环。
                        continue
                    task_prompt = (
                        f"<auto-claimed>Task #{task['id']}: {task['subject']}\n"
                        f"{task.get('description', '')}</auto-claimed>"
                    )
                    if len(messages) <= 3:
                        # 如果上下文在压缩后变得太短，就补一段身份提示，
                        # 防止队友忘了自己是谁、在干什么。
                        messages.insert(0, make_identity_block(name, role, team_name))
                        messages.insert(1, {"role": "assistant", "content": f"I am {name}. Continuing."})
                    # 这里把新的内容追加到消息历史中。
                    messages.append({"role": "user", "content": task_prompt})
                    # 这里把新的内容追加到消息历史中。
                    messages.append({"role": "assistant", "content": f"Claimed task #{task['id']}. Working on it."})
                    resume = True
                    # 这里跳出当前循环。
                    break
            if not resume:
                # 长时间没有新消息、也没有新任务，就结束该自治队友。
                self._set_status(name, "shutdown")
                return
            self._set_status(name, "working")
    def _exec(self, sender: str, tool_name: str, args: dict) -> str:
        """执行自治队友可见的工具调用。"""
        # 基础工具仍然沿用 s02 的文件/命令能力，再叠加协作协议与任务认领。
        if tool_name == "bash":
            return _run_bash(args["command"])
        if tool_name == "read_file":
            return _run_read(args["path"])
        if tool_name == "write_file":
            return _run_write(args["path"], args["content"])
        if tool_name == "edit_file":
            return _run_edit(args["path"], args["old_text"], args["new_text"])
        if tool_name == "send_message":
            return BUS.send(sender, args["to"], args["content"], args.get("msg_type", "message"))
        if tool_name == "read_inbox":
            return json.dumps(BUS.read_inbox(sender), indent=2)
        if tool_name == "shutdown_response":
            req_id = args["request_id"]
            # 在上下文管理器中执行下面的代码。
            with _tracker_lock:
                if req_id in shutdown_requests:
                    shutdown_requests[req_id]["status"] = "approved" if args["approve"] else "rejected"
            BUS.send(
                sender, "lead", args.get("reason", ""),
                "shutdown_response", {"request_id": req_id, "approve": args["approve"]},
            )
            return f"Shutdown {'approved' if args['approve'] else 'rejected'}"
        if tool_name == "plan_approval":
            plan_text = args.get("plan", "")
            req_id = str(uuid.uuid4())[:8]
            # 在上下文管理器中执行下面的代码。
            with _tracker_lock:
                plan_requests[req_id] = {"from": sender, "plan": plan_text, "status": "pending"}
            BUS.send(
                sender, "lead", plan_text, "plan_approval_response",
                # 这一行继续补当前列表、字典或调用参数。
                {"request_id": req_id, "plan": plan_text},
            )
            return f"Plan submitted (request_id={req_id}). Waiting for approval."
        if tool_name == "claim_task":
            return claim_task(args["task_id"], sender)
        return f"Unknown tool: {tool_name}"
    def _teammate_tools(self) -> list:
        """返回自治队友可见的全部工具列表。"""
        # 基础工具保持不变，额外补上 idle 和 claim_task 两个自治相关动作。
        return [
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "bash", "description": "Run a shell command.",
             "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "read_file", "description": "Read file contents.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "write_file", "description": "Write content to file.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "edit_file", "description": "Replace exact text in file.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "send_message", "description": "Send message to a teammate.",
             "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "read_inbox", "description": "Read and drain your inbox.",
             "input_schema": {"type": "object", "properties": {}}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "shutdown_response", "description": "Respond to a shutdown request.",
             "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}, "approve": {"type": "boolean"}, "reason": {"type": "string"}}, "required": ["request_id", "approve"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "plan_approval", "description": "Submit a plan for lead approval.",
             "input_schema": {"type": "object", "properties": {"plan": {"type": "string"}}, "required": ["plan"]}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "idle", "description": "Signal that you have no more work. Enters idle polling phase.",
             "input_schema": {"type": "object", "properties": {}}},
            # 这一行继续补当前列表、字典或调用参数。
            {"name": "claim_task", "description": "Claim a task from the task board by ID.",
             "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
        ]
    def list_all(self) -> str:
        """列出当前团队成员状态。"""
        if not self.config["members"]:
            return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        for m in self.config["members"]:
            # 这里向文本行列表中追加一项。
            lines.append(f"  {m['name']} ({m['role']}): {m['status']}")
        return "\n".join(lines)
    def member_names(self) -> list:
        """返回所有成员名称。"""
        return [m["name"] for m in self.config["members"]]
TEAM = TeammateManager(TEAM_DIR)


# -- 基础工具实现（沿用 s02 的思路） --
def _safe_path(p: str) -> Path:
    """把路径限制在当前工作区内。"""
    # 先通过 `WORKDIR / p` 把工作目录和输入路径拼起来。
    # 在 pathlib 里，这里的 `/` 表示路径拼接。
    # 再用 `.resolve()` 把它变成规范绝对路径，
    # 这样我们看到的就是这个路径最终真正指向的位置。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 用来确认：
    # 最终路径是不是仍在工作区目录里。
    # 如果答案是否定的，就说明这条路径越界了。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def _run_bash(command: str) -> str:
    """执行 shell 命令，并拦截危险命令。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        r = subprocess.run(
            command, shell=True, cwd=WORKDIR,
            capture_output=True, text=True, timeout=120,
        )
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
def _run_read(path: str, limit: int = None) -> str:
    """读取文件内容，可选截断。"""
    try:
        lines = _safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def _run_write(path: str, content: str) -> str:
    """向工作区文件写内容。"""
    try:
        fp = _safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def _run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本精确替换文件内容。"""
    try:
        fp = _safe_path(path)
        c = fp.read_text()
        if old_text not in c:
            return f"Error: Text not found in {path}"
        fp.write_text(c.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


# -- 主管 Agent 专用协议处理函数 --
def handle_shutdown_request(teammate: str) -> str:
    """向指定队友发起关机请求。"""
    req_id = str(uuid.uuid4())[:8]
    # 在上下文管理器中执行下面的代码。
    with _tracker_lock:
        shutdown_requests[req_id] = {"target": teammate, "status": "pending"}
    BUS.send(
        "lead", teammate, "Please shut down gracefully.",
        "shutdown_request", {"request_id": req_id},
    )
    return f"Shutdown request {req_id} sent to '{teammate}'"
def handle_plan_review(request_id: str, approve: bool, feedback: str = "") -> str:
    """审批某个自治队友提交的计划。"""
    # 在上下文管理器中执行下面的代码。
    with _tracker_lock:
        req = plan_requests.get(request_id)
    if not req:
        return f"Error: Unknown plan request_id '{request_id}'"
    # 在上下文管理器中执行下面的代码。
    with _tracker_lock:
        req["status"] = "approved" if approve else "rejected"
    BUS.send(
        "lead", req["from"], feedback, "plan_approval_response",
        # 这一行继续补当前列表、字典或调用参数。
        {"request_id": request_id, "approve": approve, "feedback": feedback},
    )
    return f"Plan {req['status']} for '{req['from']}'"
def _check_shutdown_status(request_id: str) -> str:
    """查询某个关机请求的当前状态。"""
    # 在上下文管理器中执行下面的代码。
    with _tracker_lock:
        return json.dumps(shutdown_requests.get(request_id, {"error": "not found"}))


# -- 主管 Agent 的工具分发（14 个工具） --
TOOL_HANDLERS = {
    "bash":              lambda **kw: _run_bash(kw["command"]),
    "read_file":         lambda **kw: _run_read(kw["path"], kw.get("limit")),
    "write_file":        lambda **kw: _run_write(kw["path"], kw["content"]),
    "edit_file":         lambda **kw: _run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "spawn_teammate":    lambda **kw: TEAM.spawn(kw["name"], kw["role"], kw["prompt"]),
    "list_teammates":    lambda **kw: TEAM.list_all(),
    "send_message":      lambda **kw: BUS.send("lead", kw["to"], kw["content"], kw.get("msg_type", "message")),
    "read_inbox":        lambda **kw: json.dumps(BUS.read_inbox("lead"), indent=2),
    "broadcast":         lambda **kw: BUS.broadcast("lead", kw["content"], TEAM.member_names()),
    "shutdown_request":  lambda **kw: handle_shutdown_request(kw["teammate"]),
    "shutdown_response": lambda **kw: _check_shutdown_status(kw.get("request_id", "")),
    "plan_approval":     lambda **kw: handle_plan_review(kw["request_id"], kw["approve"], kw.get("feedback", "")),
    "idle":              lambda **kw: "Lead does not idle.",
    "claim_task":        lambda **kw: claim_task(kw["task_id"], "lead"),
}

# 这些基础工具与 s02 保持一致，并扩展了自治管理相关工具。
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
    {"name": "spawn_teammate", "description": "Spawn an autonomous teammate.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "prompt": {"type": "string"}}, "required": ["name", "role", "prompt"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "list_teammates", "description": "List all teammates.",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "send_message", "description": "Send a message to a teammate.",
     "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "read_inbox", "description": "Read and drain the lead's inbox.",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "broadcast", "description": "Send a message to all teammates.",
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "shutdown_request", "description": "Request a teammate to shut down.",
     "input_schema": {"type": "object", "properties": {"teammate": {"type": "string"}}, "required": ["teammate"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "shutdown_response", "description": "Check shutdown request status.",
     "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "plan_approval", "description": "Approve or reject a teammate's plan.",
     "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}, "approve": {"type": "boolean"}, "feedback": {"type": "string"}}, "required": ["request_id", "approve"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "idle", "description": "Enter idle state (for lead -- rarely used).",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "claim_task", "description": "Claim a task from the board by ID.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},
]
def agent_loop(messages: list):
    """执行主管 Agent 循环，并在每轮开始前同步收件箱。"""
    # 在条件成立时持续执行当前循环。
    while True:
        inbox = BUS.read_inbox("lead")
        if inbox:
            # 这里把新的内容追加到消息历史中。
            messages.append({
                "role": "user",
                "content": f"<inbox>{json.dumps(inbox, indent=2)}</inbox>",
            })
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL,
            system=SYSTEM,
            messages=messages,
            tools=TOOLS,
            max_tokens=8000,
        )
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        for block in response.content:
            if block.type == "tool_use":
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
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": str(output),
                })
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存 lead 与用户之间的对话历史；
    # 自治队友自己的上下文各自保存在各自线程里。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms11 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都视为退出。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break
        # `/team` 直接打印当前团队状态。
        if query.strip() == "/team":
            # 这里把结果打印到终端。
            print(TEAM.list_all())
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue
        # `/inbox` 直接打印 lead 收件箱的未读消息。
        if query.strip() == "/inbox":
            # 这里把结果打印到终端。
            print(json.dumps(BUS.read_inbox("lead"), indent=2))
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue
        # `/tasks` 是本地调试快捷命令，用来快速查看任务板当前情况。
        if query.strip() == "/tasks":
            TASKS_DIR.mkdir(exist_ok=True)
            for f in sorted(TASKS_DIR.glob("task_*.json")):
                t = json.loads(f.read_text())
                marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}.get(t["status"], "[?]")
                owner = f" @{t['owner']}" if t.get("owner") else ""
                # 这里把结果打印到终端。
                print(f"  {marker} #{t['id']}: {t['subject']}{owner}")
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue

        # 其它输入交给 lead Agent，后续可能会触发自治队友协作。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 打印最终文本回复。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 用空行分隔轮次。
        # 这里把结果打印到终端。
        print()
