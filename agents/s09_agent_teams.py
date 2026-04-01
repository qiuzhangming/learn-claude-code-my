#!/usr/bin/env python3
# 运行骨架：团队邮箱系统，让多个模型通过文件协作。
"""
s09_agent_teams.py - Agent 团队协作

这里引入持久化命名队友。每个队友在独立线程里运行自己的 Agent 循环，
彼此通过基于文件的 JSONL 收件箱通信。

    Subagent (s04):  spawn -> execute -> return summary -> destroyed
    Teammate (s09):  spawn -> work -> idle -> work -> ... -> shutdown

    .team/config.json                   .team/inbox/
    +----------------------------+      +------------------+
    | {"team_name": "default",   |      | alice.jsonl      |
    |  "members": [              |      | bob.jsonl        |
    |    {"name":"alice",        |      | lead.jsonl       |
    |     "role":"coder",        |      +------------------+
    |     "status":"idle"}       |
    |  ]}                        |      send_message("alice", "fix bug"):
    +----------------------------+        open("alice.jsonl", "a").write(msg)

                                        read_inbox("alice"):
    spawn_teammate("alice","coder",...)   msgs = [json.loads(l) for l in ...]
         |                                open("alice.jsonl", "w").close()
         v                                return msgs  # drain
    Thread: alice             Thread: bob
    +------------------+      +------------------+
    | agent_loop       |      | agent_loop       |
    | status: working  |      | status: idle     |
    | ... runs tools   |      | ... waits ...    |
    | status -> idle   |      |                  |
    +------------------+      +------------------+

    5 message types (all declared, not all handled here):
    +-------------------------+-----------------------------------+
    | message                 | Normal text message               |
    | broadcast               | Sent to all teammates             |
    | shutdown_request        | Request graceful shutdown (s10)   |
    | shutdown_response       | Approve/reject shutdown (s10)     |
    | plan_approval_response  | Approve/reject plan (s10)         |
    +-------------------------+-----------------------------------+

关键点："持久存在的队友，可以彼此通信。"

如果你是初学者，可以把这个文件理解成：
"不再只有一个 Agent，而是有一个主管和多个队友。"

这里的关键变化有两个：

1. 每个队友都有自己的线程
2. 每个队友都有自己的收件箱文件

所以团队协作的最小模型变成了：

- `config.json` 记录“团队里有哪些人”
- `inbox/*.jsonl` 记录“谁给谁发了什么消息”

注意这里并没有做很复杂的分布式系统，
而是用“文件 + 线程”实现了一个非常小、非常直观的多 Agent 协作版本。
"""

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：当前进程中已有的同名环境变量也会被 .env 覆盖。
# 这样可以避免之前终端会话里残留的配置影响这一节示例。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 可以看成一个保存环境变量的字典。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的效果是：
    # 找到就删掉，找不到就返回 None，并且不报错。
    # 这里这样写，是为了安全地移除可能存在的默认认证 token。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]
TEAM_DIR = WORKDIR / ".team"

# 每个成员的收件箱都是一个独立的 jsonl 文件。
INBOX_DIR = TEAM_DIR / "inbox"

# system prompt 里的 lead 表示“主控 Agent”，负责创建和协调队友。
SYSTEM = f"You are a team lead at {WORKDIR}. Spawn teammates and communicate via inboxes."
VALID_MSG_TYPES = {
    # 当前先把可用消息类型声明全，后面几节会逐步把协议扩展起来。
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_approval_response",
}


# -- MessageBus：每个队友一个 JSONL 收件箱 --
class MessageBus:
    """基于 JSONL 文件实现的简单团队消息总线。"""
    def __init__(self, inbox_dir: Path):
        """初始化收件箱目录。"""
        self.dir = inbox_dir
        self.dir.mkdir(parents=True, exist_ok=True)
    def send(self, sender: str, to: str, content: str,
             msg_type: str = "message", extra: dict = None) -> str:
        """
        向指定队友的收件箱追加一条消息。

        这里使用“追加写”而不是覆盖写，
        因为收件箱本质上是一个消息日志。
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
        # 在上下文管理器中执行下面的代码。
        with open(inbox_path, "a") as f:
            f.write(json.dumps(msg) + "\n")
        return f"Sent {msg_type} to {to}"
    def read_inbox(self, name: str) -> list:
        """
        读取并清空某个队友的收件箱。

        这叫 drain 行为：
        读完之后把文件清空，表示这些消息已经被消费掉了。
        """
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
        """向除发送者外的所有队友广播一条消息。"""
        count = 0
        for name in teammates:
            if name != sender:
                self.send(sender, name, content, "broadcast")
                count += 1
        return f"Broadcast to {count} teammates"
BUS = MessageBus(INBOX_DIR)
# BUS 是全局唯一的消息总线实例，lead 和所有 teammate 共用它。


# -- TeammateManager：基于 config.json 持久化命名队友 --
class TeammateManager:
    """
    负责创建、运行和跟踪“持久化队友”。

    可以把这个类理解成队友的“人事 + 调度 + 生命周期管理器”：
    - 人事：记录团队里有哪些成员
    - 调度：决定何时启动或唤醒某个队友
    - 生命周期：跟踪队友是 working、idle 还是 shutdown

    和 s04 里的一次性 subagent 不同，
    这里的队友有固定名字和角色，可以在多轮协作中反复复用。
    """
    def __init__(self, team_dir: Path):
        """
        初始化团队目录、配置文件路径和线程注册表。

        这里维护两类状态：
        1. 磁盘上的持久化状态：config.json
        2. 内存里的运行时状态：self.threads
        """
        self.dir = team_dir
        self.dir.mkdir(exist_ok=True)
        self.config_path = self.dir / "config.json"
        self.config = self._load_config()
        # `threads` 只记录“当前 Python 进程里已经启动过的线程对象”。
        # 它和 config.json 不同：
        # - config.json 记录的是团队成员档案
        # - self.threads 记录的是当前运行时有哪些线程实例
        self.threads = {}
    def _load_config(self) -> dict:
        """
        读取团队配置；若不存在则返回默认配置。

        这里让队友“有档案可查”，而不是每次启动程序都完全从零开始。
        """
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}
    def _save_config(self):
        """把当前团队配置写回磁盘，保证角色和状态变更可持久化。"""
        self.config_path.write_text(json.dumps(self.config, indent=2))
    def _find_member(self, name: str) -> dict:
        """按名称查找队友配置项，相当于按名字查团队成员档案。"""
        for m in self.config["members"]:
            if m["name"] == name:
                return m
        return None
    def spawn(self, name: str, role: str, prompt: str) -> str:
        """
        启动一个持久化队友线程，或唤醒已存在队友。

        与 s04 的 subagent 不同，这里的队友不会做完一次任务就销毁；
        它会保留身份，并在未来继续被通信和复用。
        """
        # 先查这个名字的队友是否已经存在于团队档案里。
        member = self._find_member(name)
        if member:
            # 如果这个人已经存在，但还在工作中，就不允许重复启动，
            # 否则同名队友会出现两个并行线程，状态会变得混乱。
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            # 已存在但当前空闲或已关机时，可以把它重新切回 working。
            member["status"] = "working"
            member["role"] = role
        else:
            # 第一次出现的名字，会在团队配置里注册成一个新成员。
            member = {"name": name, "role": role, "status": "working"}
            self.config["members"].append(member)

        # 先把“谁在工作、谁存在于团队里”写回配置文件。
        self._save_config()

        # 真正的工作由一个独立线程来跑。
        # 这样 lead Agent 不会被某个队友长时间阻塞住。
        thread = threading.Thread(
            target=self._teammate_loop,
            args=(name, role, prompt),
            daemon=True,
        )
        # 线程对象放进注册表，便于当前进程内追踪。
        self.threads[name] = thread
        # start() 之后，队友线程才真正开始执行。
        thread.start()
        return f"Spawned '{name}' (role: {role})"
    def _teammate_loop(self, name: str, role: str, prompt: str):
        """
        队友线程主循环：收信、调用模型、执行工具、更新状态。

        可以把它想成“每个队友内部都跑着一个小型 agent_loop”。
        它有自己的：
        - system prompt
        - messages 历史
        - 可用工具集

        所以队友并不是 lead 的一个普通函数调用，
        而是一个有独立上下文的长期工作线程。
        """
        # 这里的队友 system prompt 重点是建立“单兵协作”模式：
        # 队友知道自己的名字、角色和工作目录，并且被明确要求通过 send_message 沟通。
        # 也就是说，队友不是直接改主控上下文，而是通过收件箱协议协作。
        sys_prompt = (
            f"You are '{name}', role: {role}, at {WORKDIR}. "
            f"Use send_message to communicate. Complete your task."
        )
        # 每个队友都有自己单独的消息历史。
        # 这份历史不会直接和 lead 的 history 混在一起。
        messages = [{"role": "user", "content": prompt}]
        # 队友能看到的工具比 lead 更少，主要是基础工具 + 通信工具。
        tools = self._teammate_tools()
        for _ in range(50):
            # 每轮开始前先看看 inbox 里有没有新消息。
            inbox = BUS.read_inbox(name)
            for msg in inbox:
                # 队友接收到的消息会作为新的 user 内容塞进自己的上下文。
                messages.append({"role": "user", "content": json.dumps(msg)})
            try:
                # 这里和普通 agent_loop 一样，把自己的历史和工具发给模型。
                response = client.messages.create(
                    model=MODEL,
                    system=sys_prompt,
                    messages=messages,
                    tools=tools,
                    max_tokens=8000,
                )
            except Exception:
                # 如果模型调用本身失败，就结束当前队友线程。
                break
            # 先把 assistant 本轮输出记入队友自己的历史。
            messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason != "tool_use":
                # 如果模型不再请求工具，说明这轮工作自然结束。
                break
            # 像主循环一样，把一轮工具结果统一收集后再回填。
            results = []
            for block in response.content:
                if block.type == "tool_use":
                    # 队友请求工具时，由管理器统一代为执行。
                    # 这样可以把“线程管理”和“工具实现”集中在同一层代码里。
                    output = self._exec(name, block.name, block.input)
                    # 这里打印的是队友视角的工作日志，方便在终端里观察协作过程。
                    print(f"  [{name}] {block.name}: {str(output)[:120]}")
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": str(output),
                    })
            # 工具结果作为新的 user 消息回到队友上下文，让它继续下一轮思考。
            messages.append({"role": "user", "content": results})

        # 循环结束后，再根据实际情况更新成员状态。
        member = self._find_member(name)
        if member and member["status"] != "shutdown":
            # 正常退出工作循环后，把队友状态切回 idle。
            member["status"] = "idle"
            self._save_config()
    def _exec(self, sender: str, tool_name: str, args: dict) -> str:
        """
        执行队友可用的工具调用。

        可以把它理解成“队友线程内部的工具分发器”：
        模型只负责决定调用哪个工具，真正执行还是要落到 Python 代码这里。
        """
        # 基础文件/命令工具沿用前面章节的实现，只在这里额外补上消息能力。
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
        return f"Unknown tool: {tool_name}"
    def _teammate_tools(self) -> list:
        """
        返回队友线程可见的工具列表。

        这里相当于在定义“队友权限边界”：
        队友不是 lead，所以它拿不到整个主控工具集；
        它只拥有完成本职工作和队友协作所必需的那几类能力。
        """
        # 基础工具保持与 s02 同风格，只额外加入通信相关工具。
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
        ]
    def list_all(self) -> str:
        """列出所有队友及其角色、状态，方便 lead 或用户查看当前团队全貌。"""
        if not self.config["members"]:
            return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        for m in self.config["members"]:
            lines.append(f"  {m['name']} ({m['role']}): {m['status']}")
        return "\n".join(lines)
    def member_names(self) -> list:
        """返回当前团队成员名称列表，主要供 broadcast 这类操作复用。"""
        return [m["name"] for m in self.config["members"]]

# `TEAM` 是全局唯一的队友管理器实例。
# lead Agent 之后所有和“创建队友、查看队友、群发消息”有关的动作，都会通过它完成。
TEAM = TeammateManager(TEAM_DIR)


# -- 基础工具实现（沿用 s02 的思路） --
def _safe_path(p: str) -> Path:
    """把文件路径限制在当前工作区内。"""
    # `WORKDIR / p` 表示把工作目录和传入路径拼成一个完整 Path。
    # 这里的 `/` 是 pathlib 的路径拼接运算符。
    # `.resolve()` 会进一步把它解析成真实的绝对路径，
    # 这样像 `../../` 这类跳目录路径就会被真正算出来。
    path = (WORKDIR / p).resolve()
    # `is_relative_to(WORKDIR)` 用来判断这个真实路径是否仍属于工作区。
    # 如果返回 False，就说明路径已经逃逸到工作区外。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def _run_bash(command: str) -> str:
    """执行 shell 命令，并拦截明显危险的操作。"""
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
    """向工作区文件写入内容。"""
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


# -- 主管 Agent 的工具分发（9 个工具） --
TOOL_HANDLERS = {
    "bash":            lambda **kw: _run_bash(kw["command"]),
    "read_file":       lambda **kw: _run_read(kw["path"], kw.get("limit")),
    "write_file":      lambda **kw: _run_write(kw["path"], kw["content"]),
    "edit_file":       lambda **kw: _run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "spawn_teammate":  lambda **kw: TEAM.spawn(kw["name"], kw["role"], kw["prompt"]),
    "list_teammates":  lambda **kw: TEAM.list_all(),
    "send_message":    lambda **kw: BUS.send("lead", kw["to"], kw["content"], kw.get("msg_type", "message")),
    "read_inbox":      lambda **kw: json.dumps(BUS.read_inbox("lead"), indent=2),
    "broadcast":       lambda **kw: BUS.broadcast("lead", kw["content"], TEAM.member_names()),
}

# 这些基础工具与 s02 的设计保持一致，只补上团队协作能力。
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
    {"name": "spawn_teammate", "description": "Spawn a persistent teammate that runs in its own thread.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "prompt": {"type": "string"}}, "required": ["name", "role", "prompt"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "list_teammates", "description": "List all teammates with name, role, status.",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "send_message", "description": "Send a message to a teammate's inbox.",
     "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}, "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}}, "required": ["to", "content"]}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "read_inbox", "description": "Read and drain the lead's inbox.",
     "input_schema": {"type": "object", "properties": {}}},
    # 这一行继续补当前列表、字典或调用参数。
    {"name": "broadcast", "description": "Send a message to all teammates.",
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},
]
def agent_loop(messages: list):
    """
    执行主管 Agent 循环，并在每轮开始前读取 lead 收件箱。

    主管 Agent 和普通单 Agent 最大的区别是：
    它除了和用户对话，还要持续接收队友消息。
    """
    # 在条件成立时持续执行当前循环。
    while True:
        inbox = BUS.read_inbox("lead")
        if inbox:
            # 把 lead 收到的队友消息包装成一条 user 消息回灌给模型。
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
    # history 保存 lead（主管 Agent）与用户之间的对话历史。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms09 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都视为退出 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break
        # `/team` 是一个本地快捷命令，直接查看团队当前状态。
        if query.strip() == "/team":
            # 这里把结果打印到终端。
            print(TEAM.list_all())
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue
        # `/inbox` 直接查看 lead 收件箱当前未读消息。
        if query.strip() == "/inbox":
            # 这里把结果打印到终端。
            print(json.dumps(BUS.read_inbox("lead"), indent=2))
            # 这里跳过本轮后续逻辑，直接进入下一轮循环。
            continue

        # 其它普通输入则交给 lead Agent 正常处理。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 只打印最终文本回复。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 用空行分隔轮次。
        # 这里把结果打印到终端。
        print()
