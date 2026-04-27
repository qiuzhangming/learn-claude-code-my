#!/usr/bin/env python3
# 运行骨架：团队协议层，让模型之间的握手过程更结构化。
"""
s10_team_protocols.py - 团队协议

这里实现两套协议：优雅关机协议和计划审批协议。
它们都建立在同一套 `request_id` 关联模式上，并复用 s09 的团队消息系统。

    Shutdown FSM: pending -> approved | rejected

    Lead                              Teammate
    +---------------------+          +---------------------+
    | shutdown_request     |          |                     |
    | {                    | -------> | receives request    |
    |   request_id: abc    |          | decides: approve?   |
    | }                    |          |                     |
    +---------------------+          +---------------------+
                                             |
    +---------------------+          +-------v-------------+
    | shutdown_response    | <------- | shutdown_response   |
    | {                    |          | {                   |
    |   request_id: abc    |          |   request_id: abc   |
    |   approve: true      |          |   approve: true     |
    | }                    |          | }                   |
    +---------------------+          +---------------------+
            |
            v
    status -> "shutdown", thread stops

    Plan approval FSM: pending -> approved | rejected

    Teammate                          Lead
    +---------------------+          +---------------------+
    | plan_approval        |          |                     |
    | submit: {plan:"..."}| -------> | reviews plan text   |
    +---------------------+          | approve/reject?     |
                                     +---------------------+
                                             |
    +---------------------+          +-------v-------------+
    | plan_approval_resp   | <------- | plan_approval       |
    | {approve: true}      |          | review: {req_id,    |
    +---------------------+          |   approve: true}     |
                                     +---------------------+

    Trackers: {request_id: {"target|from": name, "status": "pending|..."}}

关键点："同一套 request_id 关联机制，可以服务不同协议域。"

如果你是初学者，可以把这个文件理解成：
"普通发消息已经不够了，团队开始需要正式流程。"

这里新增的不是“更多人”，而是“更规范的协作方式”。

为什么要有协议？

- 普通消息只是说了一句话
- 协议消息则要求双方都知道：这是什么请求、对应哪次响应、当前状态是什么

所以这里引入 `request_id`：
它就像工单编号，能把“发起请求”和“回来的响应”准确串起来。
"""

import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示允许 .env 文件中的值覆盖已有环境变量。
# 对学习示例来说，这样更容易保证“你看到的运行配置”就是项目目录里的那份配置。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是当前 Python 进程中的环境变量字典。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 表示删除这个键；
    # 如果这个键不存在，就返回 None，而不是抛 KeyError。
    # 所以它适合拿来做这种“有则删之”的兼容处理。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]
TEAM_DIR = WORKDIR / ".team"
INBOX_DIR = TEAM_DIR / "inbox"
# 这份 system prompt 面向“团队主控 Agent”。
# 与 s09 相比，这里多出来的重点不是协作本身，而是流程治理：
# 主控除了分工，还要处理关机协议和计划审批协议。
SYSTEM = f"You are a team lead at {WORKDIR}. Manage teammates with shutdown and plan approval protocols."
VALID_MSG_TYPES = {
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_approval_response",
}

# -- 请求跟踪器：通过 request_id 关联请求与响应 --
# 这两个字典就是协议层的“内存状态表”。
# 可以把它们理解成两块共享白板：
# - shutdown_requests 记录关机请求的当前状态
# - plan_requests 记录计划审批请求的当前状态
# request_id 就像工单编号，负责把“发出的请求”和“回来的响应”准确配对。
shutdown_requests = {}
plan_requests = {}
# 因为 lead 线程和多个 teammate 线程都会同时读写这两张状态表，
# 所以这里要用一把全局锁保护并发访问，避免状态互相覆盖或读到半更新数据。
_tracker_lock = threading.Lock()


def _short_text(value, limit: int = 80) -> str:
    """把长文本压成一行短摘要，方便日志输出时快速看懂流程。"""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _format_message_summary(msg: dict) -> str:
    """把一条消息格式化成适合 print 的简短描述。"""
    req = f" request_id={msg['request_id']}" if "request_id" in msg else ""
    plan = f" plan={_short_text(msg['plan'], 40)}" if "plan" in msg else ""
    decision = ""
    if "approve" in msg:
        decision = f" approve={msg['approve']}"
    return (
        f"{msg.get('type', 'message')} from={msg.get('from', '?')}{req}{decision}"
        f"{plan} content={_short_text(msg.get('content', ''))}"
    )


def _trace(scope: str, message: str):
    """统一控制示例脚本里的流程日志格式。"""
    print(f"[{scope}] {message}")


# -- MessageBus：每个队友一个 JSONL 收件箱 --
class MessageBus:
    """
    基于 JSONL 文件的团队消息总线。

    它的职责很单纯：
    - send：往某个人的 inbox 文件里追加消息
    - read_inbox：把该人的未读消息全部取出来，然后清空 inbox

    所以 MessageBus 本身不理解协议语义，
    它只负责“送信”和“收信”。
    """
    def __init__(self, inbox_dir: Path):
        """初始化收件箱目录。"""
        self.dir = inbox_dir
        self.dir.mkdir(parents=True, exist_ok=True)
    def send(self, sender: str, to: str, content: str,
             msg_type: str = "message", extra: dict = None) -> str:
        """
        向目标收件箱追加一条协议或普通消息。

        `msg_type` 决定这是一条普通消息，还是某种协议消息；
        `extra` 则用于携带 request_id、approve 这类协议字段。
        """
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
        # inbox 按“每人一个 jsonl 文件”的方式保存。
        # 追加写入意味着消息不会覆盖之前的未读消息。
        with open(inbox_path, "a") as f:
            f.write(json.dumps(msg) + "\n")
        _trace("bus", f"{sender} -> {to} | {_format_message_summary(msg)}")
        return f"Sent {msg_type} to {to}"
    def read_inbox(self, name: str) -> list:
        """
        读取并清空指定收件箱。

        这里采用“drain”语义：
        取出来的消息会立刻从 inbox 里清掉。
        这样同一条消息不会在下一轮又被重复读取。
        """
        inbox_path = self.dir / f"{name}.jsonl"
        if not inbox_path.exists():
            return []
        messages = []
        for line in inbox_path.read_text().strip().splitlines():
            if line:
                messages.append(json.loads(line))
        inbox_path.write_text("")
        if messages:
            summaries = "; ".join(_format_message_summary(msg) for msg in messages)
            _trace("inbox", f"{name} 收到 {len(messages)} 条消息并清空收件箱: {summaries}")
        return messages
    def broadcast(self, sender: str, content: str, teammates: list) -> str:
        """向所有队友广播消息。"""
        count = 0
        for name in teammates:
            if name != sender:
                self.send(sender, name, content, "broadcast")
                count += 1
        return f"Broadcast to {count} teammates"
BUS = MessageBus(INBOX_DIR)


# -- TeammateManager：带关机协议与计划审批协议 --
class TeammateManager:
    """
    负责运行支持协议握手的持久化队友线程。

    和 s09 相比，这个类不只是“帮队友开线程”，
    还负责把协议能力接进队友执行环境：
    - 队友要能回应 shutdown_request
    - 队友要能主动提交 plan_approval
    """
    def __init__(self, team_dir: Path):
        """初始化团队目录、配置和线程状态。"""
        self.dir = team_dir
        self.dir.mkdir(exist_ok=True)
        self.config_path = self.dir / "config.json"
        self.config = self._load_config()
        self.threads = {}
    def _load_config(self) -> dict:
        """读取团队配置，若不存在则返回默认值。"""
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}
    def _save_config(self):
        """持久化当前团队配置。"""
        self.config_path.write_text(json.dumps(self.config, indent=2))
    def _find_member(self, name: str) -> dict:
        """按名称查找队友。"""
        for m in self.config["members"]:
            if m["name"] == name:
                return m
        return None
    def spawn(self, name: str, role: str, prompt: str) -> str:
        """
        启动或重启一个带协议支持的队友线程。

        这里依旧保留 s09 的“命名队友”模型：
        同名队友不是每次都新建身份，而是可以被重新唤醒继续工作。
        """
        member = self._find_member(name)
        if member:
            # 如果同名队友还在忙，就拒绝重复启动，避免一个名字对应多个工作线程。
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            member["status"] = "working"
            member["role"] = role
        else:
            # 第一次出现的名字会被正式登记进团队配置。
            member = {"name": name, "role": role, "status": "working"}
            self.config["members"].append(member)
        self._save_config()
        # 每个队友都在自己的后台线程里运行，这样 lead 不会被单个队友阻塞。
        _trace("team", f"启动队友 '{name}' role={role} status=working")
        thread = threading.Thread(
            target=self._teammate_loop,
            args=(name, role, prompt),
            daemon=True,
        )
        self.threads[name] = thread
        thread.start()
        return f"Spawned '{name}' (role: {role})"
    def _teammate_loop(self, name: str, role: str, prompt: str):
        """
        队友线程主循环，负责执行工作并处理协议消息。

        和 s09 相比，这里最大的不同是：
        队友不只是“会收消息”，还必须能正确回应协议请求。
        """
        # 这里的队友专属 system prompt 明确加入了协议责任：
        # 重大工作前先走 plan_approval，收到 shutdown_request 时要回复 shutdown_response。
        # 这样模型自己就会把协议当成日常工作规则，而不是只靠外层代码强行兜底。
        sys_prompt = (
            f"You are '{name}', role: {role}, at {WORKDIR}. "
            f"Submit plans via plan_approval before major work. "
            f"Respond to shutdown_request with shutdown_response."
        )
        # 每个队友有自己的独立消息历史。
        # 协议消息、普通消息、工具结果都会进入这份本地上下文，
        # 但不会直接和 lead 的历史混在一起。
        messages = [{"role": "user", "content": prompt}]
        tools = self._teammate_tools()
        # should_exit 是“优雅关机已获批准”的线程内标记。
        # 它不是收到请求就退出，而是等本轮工具处理结束后再安全收尾。
        should_exit = False
        _trace(name, f"线程启动，角色={role}，初始任务={_short_text(prompt)}")
        for _ in range(50):
            inbox = BUS.read_inbox(name)
            for msg in inbox:
                # 协议消息和普通消息都会被塞进上下文，
                # 让模型自己决定如何响应。
                messages.append({"role": "user", "content": json.dumps(msg)})
            if inbox:
                _trace(name, f"已把 {len(inbox)} 条 inbox 消息注入上下文，准备继续决策")
            if should_exit:
                # 如果上一轮已经批准关机，就在新一轮开始前真正退出工作循环。
                _trace(name, "上一轮已经批准关机，本轮不再请求模型，开始退出线程")
                break
            try:
                response = client.messages.create(
                    model=MODEL,
                    system=sys_prompt,
                    messages=messages,
                    tools=tools,
                    max_tokens=8000,
                )
            except Exception as e:
                # 模型调用异常时，当前队友线程直接结束。
                _trace(name, f"模型调用异常，线程提前结束: {e}")
                break
            messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason != "tool_use":
                # 如果模型不再请求工具，说明本轮工作自然结束。
                _trace(name, "模型本轮没有继续请求工具，线程自然结束")
                break
            results = []
            for block in response.content:
                if block.type == "tool_use":
                    # 这里真正执行的不是“模型里的工具定义”，
                    # 而是下面 `_exec()` 里那套 Python 实现。
                    output = self._exec(name, block.name, block.input)
                    _trace(name, f"工具 {block.name} 完成 -> {_short_text(output, 120)}")
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": str(output),
                    })
                    if block.name == "shutdown_response" and block.input.get("approve"):
                        # 如果队友主动批准关机，就在本轮结束后退出线程。
                        _trace(name, f"已批准关机 request_id={block.input.get('request_id')}; 本轮收尾后退出")
                        should_exit = True
            messages.append({"role": "user", "content": results})
        member = self._find_member(name)
        if member:
            # 线程退出时，会把“最终状态”写回团队配置：
            # - 批准关机 -> shutdown
            # - 正常结束工作 -> idle
            member["status"] = "shutdown" if should_exit else "idle"
            self._save_config()
            _trace(name, f"线程结束，最终状态={member['status']}")
    def _exec(self, sender: str, tool_name: str, args: dict) -> str:
        """
        执行队友工具，并在需要时更新协议跟踪器。

        这里是协议层的关键落点：
        普通工具只返回结果；
        协议工具除了返回结果，还会改 tracker、发响应消息、更新流程状态。
        """
        # 基础文件/命令工具仍然沿用 s02 的实现。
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
            # 队友对某个关机请求给出回应后，
            # 一方面更新本地状态表，另一方面把回应发回给 lead。
            req_id = args["request_id"]
            approve = args["approve"]
            # tracker 里的状态是“流程真相来源”，所以必须先更新它。
            with _tracker_lock:
                if req_id in shutdown_requests:
                    shutdown_requests[req_id]["status"] = "approved" if approve else "rejected"
                    _trace(
                        "shutdown",
                        f"{sender} 更新关机请求 {req_id}: status={shutdown_requests[req_id]['status']}",
                    )
            # 再把同样的 request_id 连同审批结果发回 lead。
            # 这样 lead 后续能把 inbox 里的响应和 tracker 状态对应起来。
            BUS.send(
                sender, "lead", args.get("reason", ""),
                "shutdown_response", {"request_id": req_id, "approve": approve},
            )
            return f"Shutdown {'approved' if approve else 'rejected'}"
        if tool_name == "plan_approval":
            # 队友提交计划时，会生成一个新的 request_id，
            # 然后等待 lead 后续审批。
            plan_text = args.get("plan", "")
            req_id = str(uuid.uuid4())[:8]
            # 先把计划请求登记进 tracker，状态从 pending 开始。
            with _tracker_lock:
                plan_requests[req_id] = {"from": sender, "plan": plan_text, "status": "pending"}
                _trace(
                    "plan",
                    f"{sender} 提交计划审批 request_id={req_id} status=pending plan={_short_text(plan_text)}",
                )
            # 再把计划文本和 request_id 发给 lead 的 inbox，等待后续审批。
            BUS.send(
                sender, "lead", plan_text, "plan_approval_response",
                {"request_id": req_id, "plan": plan_text},
            )
            return f"Plan submitted (request_id={req_id}). Waiting for lead approval."
        return f"Unknown tool: {tool_name}"
    def _teammate_tools(self) -> list:
        """
        返回队友线程可见的基础工具和协议工具。

        这里其实是在定义“队友可参与哪些流程”：
        基础工具负责干活；
        shutdown_response 和 plan_approval 负责让队友进入正式协议。
        """
        # 基础工具仍延续 s02，再叠加 shutdown / plan 两类协议工具。
        return [
            {"name": "bash", "description": "Run a shell command.",
             "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
            {"name": "read_file", "description": "Read file contents.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
            {"name": "write_file", "description": "Write content to file.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
            {"name": "edit_file", "description": "Replace exact text in file.",
             "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
            {"name": "send_message", "description": "Send message to a teammate.",
             "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
            {"name": "read_inbox", "description": "Read and drain your inbox.",
             "input_schema": {"type": "object", "properties": {}}},
            {"name": "shutdown_response", "description": "Respond to a shutdown request. Approve to shut down, reject to keep working.",
             "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}, "approve": {"type": "boolean"}, "reason": {"type": "string"}}, "required": ["request_id", "approve"]}},
            {"name": "plan_approval", "description": "Submit a plan for lead approval. Provide plan text.",
             "input_schema": {"type": "object", "properties": {"plan": {"type": "string"}}, "required": ["plan"]}},
        ]
    def list_all(self) -> str:
        """列出团队当前成员状态。"""
        if not self.config["members"]:
            return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        for m in self.config["members"]:
            lines.append(f"  {m['name']} ({m['role']}): {m['status']}")
        return "\n".join(lines)
    def member_names(self) -> list:
        """返回团队成员名称。"""
        return [m["name"] for m in self.config["members"]]
TEAM = TeammateManager(TEAM_DIR)


# -- 基础工具实现（沿用 s02 的思路） --
def _safe_path(p: str) -> Path:
    """把路径限制在工作区内。"""
    # `WORKDIR / p` 会先把工作区目录和用户给的路径拼接起来。
    # 这里的 `/` 是 Path 的路径拼接语法，不是除法。
    # `.resolve()` 会把结果解析成最终绝对路径，
    # 让后面的安全检查面对的是“真实落点”。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 的意思是：
    # 检查这个真实路径是否仍然在工作区目录下面。
    # 如果不在，就说明出现了路径逃逸，要立刻阻止。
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
    """把内容写入工作区文件。"""
    try:
        fp = _safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def _run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本精确替换文件。"""
    try:
        fp = _safe_path(path)
        c = fp.read_text()
        if old_text not in c:
            return f"Error: Text not found in {path}"
        fp.write_text(c.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


# -- 主管 Agent 专用的协议处理函数 --
def handle_shutdown_request(teammate: str) -> str:
    """
    向指定队友发起优雅关机请求，并记录 request_id。

    这是关机协议的“发起端”：
    lead 不是直接把对方状态改成 shutdown，
    而是先登记一条 pending 请求，再发消息等待对方回应。
    """
    req_id = str(uuid.uuid4())[:8]
    # 先把请求登记进 tracker，后面所有响应都靠这个 request_id 来对齐。
    with _tracker_lock:
        shutdown_requests[req_id] = {"target": teammate, "status": "pending"}
    _trace("shutdown", f"lead 创建关机请求 {req_id} -> target={teammate} status=pending")
    BUS.send(
        "lead", teammate, "Please shut down gracefully.",
        "shutdown_request", {"request_id": req_id},
    )
    return f"Shutdown request {req_id} sent to '{teammate}' (status: pending)"
def handle_plan_review(request_id: str, approve: bool, feedback: str = "") -> str:
    """
    审批某个计划请求，并把结果发回对应队友。

    这是计划审批协议里 lead 这一侧的“决策落点”：
    它既要更新 tracker 状态，也要把审批结果通过消息发回原队友。
    """
    with _tracker_lock:
        req = plan_requests.get(request_id)
    if not req:
        _trace("plan", f"lead 审批失败: request_id={request_id} 不存在")
        return f"Error: Unknown plan request_id '{request_id}'"
    # 找到请求后，把 tracker 状态改成 approved 或 rejected。
    with _tracker_lock:
        req["status"] = "approved" if approve else "rejected"
        _trace(
            "plan",
            f"lead 审批 request_id={request_id} from={req['from']} -> status={req['status']} feedback={_short_text(feedback)}",
        )
    BUS.send(
        "lead", req["from"], feedback, "plan_approval_response",
        {"request_id": request_id, "approve": approve, "feedback": feedback},
    )
    return f"Plan {req['status']} for '{req['from']}'"
def _check_shutdown_status(request_id: str) -> str:
    """查询某个关机请求当前的状态，方便 lead 跟踪流程有没有走完。"""
    with _tracker_lock:
        return json.dumps(shutdown_requests.get(request_id, {"error": "not found"}))


# -- 主管 Agent 的工具分发（12 个工具） --
# 这里的 lead 工具集可以分成三层：
# 1. 基础文件工具：bash/read/write/edit
# 2. 团队协作工具：spawn_teammate/list_teammates/send_message/read_inbox/broadcast
# 3. 协议工具：shutdown_request / shutdown_response / plan_approval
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
}

# 这份 TOOLS 是发给 lead 模型看的能力清单。
# 和 s09 相比，真正新增的重点不是“能发更多消息”，
# 而是把协议动作也显式变成了模型可调用工具。
TOOLS = [
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text in file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "spawn_teammate", "description": "Spawn a persistent teammate.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "prompt": {"type": "string"}}, "required": ["name", "role", "prompt"]}},
    {"name": "list_teammates", "description": "List all teammates.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_message", "description": "Send a message to a teammate.",
     "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
    {"name": "read_inbox", "description": "Read and drain the lead's inbox.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "broadcast", "description": "Send a message to all teammates.",
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},
    {"name": "shutdown_request", "description": "Request a teammate to shut down gracefully. Returns a request_id for tracking.",
     "input_schema": {"type": "object", "properties": {"teammate": {"type": "string"}}, "required": ["teammate"]}},
    {"name": "shutdown_response", "description": "Check the status of a shutdown request by request_id.",
     "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]}},
    {"name": "plan_approval", "description": "Approve or reject a teammate's plan. Provide request_id + approve + optional feedback.",
     "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}, "approve": {"type": "boolean"}, "feedback": {"type": "string"}}, "required": ["request_id", "approve"]}},
]
def agent_loop(messages: list):
    """
    执行主管 Agent 循环，并在每轮前同步读取收件箱。

    和普通单 Agent 最大的不同是：
    lead 每轮开始前都要先吸收团队里其它线程发回来的协议消息，
    然后再决定下一步怎么调度或审批。
    """
    while True:
        inbox = BUS.read_inbox("lead")
        if inbox:
            # lead 在每轮开始前都会先把未读协议消息注入上下文。
            _trace("lead", f"本轮开始先处理 inbox，共 {len(inbox)} 条协议/普通消息")
            messages.append({
                "role": "user",
                "content": f"<inbox>{json.dumps(inbox, indent=2)}</inbox>",
            })
        response = client.messages.create(
            model=MODEL,
            system=SYSTEM,
            messages=messages,
            tools=TOOLS,
            max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        results = []
        for block in response.content:
            if block.type == "tool_use":
                handler = TOOL_HANDLERS.get(block.name)
                try:
                    output = handler(**block.input) if handler else f"Unknown tool: {block.name}"
                except Exception as e:
                    output = f"Error: {e}"
                _trace("lead", f"执行工具 {block.name} input={_short_text(block.input)}")
                _trace("lead", f"工具 {block.name} 输出 -> {_short_text(output, 200)}")
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": str(output),
                })
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存 lead 与用户之间的会话历史；
    # 协议状态另外保存在 request tracker 里。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms10 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都作为退出命令。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break
        # `/team` 直接查看当前团队成员状态。
        if query.strip() == "/team":
            # 这里把结果打印到终端。
            print(TEAM.list_all())
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue
        # `/inbox` 直接查看 lead 当前未读的协议/普通消息。
        if query.strip() == "/inbox":
            # 这里把结果打印到终端。
            print(json.dumps(BUS.read_inbox("lead"), indent=2))
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue

        # 其它输入交给 lead Agent 正常处理。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 打印 assistant 最终给出的文本块。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 空行仅用于更清晰地分隔轮次。
        # 这里把结果打印到终端。
        print()
