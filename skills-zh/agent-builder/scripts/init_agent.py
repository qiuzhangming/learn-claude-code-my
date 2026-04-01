#!/usr/bin/env python3
"""
Agent 脚手架脚本。

这个脚本的作用是：快速生成一个新的 Agent 项目骨架，并把一些常见最佳实践
提前铺好。这样你不需要每次都从零手写最基础的目录、模板和环境文件。

使用方式：
    python init_agent.py <agent-name> [--level 0-4] [--path <output-dir>]

示例：
    python init_agent.py my-agent                 # Level 1（4 个工具）
    python init_agent.py my-agent --level 0      # 最小版（只有 bash）
    python init_agent.py my-agent --level 2      # 带 TodoWrite
    python init_agent.py my-agent --path ./bots  # 输出到自定义目录
"""

# 导入 argparse，用来解析命令行参数。
import argparse
# 导入 sys，用来在出错时退出程序。
import sys
# 导入 Path，方便处理目录和文件路径。
from pathlib import Path

# TEMPLATES 里存放不同复杂度等级的 Agent 代码模板。
# 这里的 value 不是普通文本，而是一整段“待写入磁盘的 Python 源码字符串”。
# 你可以把它理解成：
# 1. 外层这个 init_agent.py 是“代码生成器”
# 2. 里面的多行字符串是“将来要生成出去的代码”
# 3. `template.format(name=name)` 时，会把模板里的 `{name}` 替换成真实 Agent 名称
TEMPLATES = {
    # Level 0 是最小脚手架。
    # 它只提供一个 bash 工具，目的是让你先看懂最小 Agent 循环是怎么工作的。
    0: '''#!/usr/bin/env python3
"""
Level 0 Agent - Bash 就够了（约 50 行）

核心洞察：一个工具（bash）几乎就能做完所有事。
子 Agent 通过自递归实现：python {name}.py "subtask"
"""

# 导入 Anthropic 客户端，用来和模型通信。
from anthropic import Anthropic
# 导入 dotenv，方便从 .env 文件自动加载环境变量。
from dotenv import load_dotenv
# 导入 subprocess，用来执行 shell 命令。
import subprocess
# 导入 os，用来读取环境变量。
import os

# 把 .env 文件中的环境变量加载到当前进程里。
load_dotenv()

# 创建模型客户端。
# 这里既读取 API Key，也允许通过环境变量切换 base_url。
client = Anthropic(
    api_key=os.getenv("ANTHROPIC_API_KEY"),
    base_url=os.getenv("ANTHROPIC_BASE_URL")
)
# 读取模型名；如果没有配置，就使用默认模型。
MODEL = os.getenv("MODEL_NAME", "claude-sonnet-4-20250514")

# SYSTEM 是系统提示词，用来告诉模型自己的角色和工作方式。
SYSTEM = """你是一个编程 Agent。所有事情都尽量通过 bash 完成：
- 读取：cat、grep、find、ls
- 写入：echo 'content' > file
- 子 Agent：python {name}.py "subtask"
"""

# 这里定义唯一的工具：bash。
# 这个版本故意只保留一个工具，方便你看清“模型 + 工具 + 循环”的最小结构。
TOOL = [{{
    "name": "bash",
    "description": "执行 shell 命令",
    "input_schema": {{"type": "object", "properties": {{"command": {{"type": "string"}}}}, "required": ["command"]}}
}}]

# run 就是最小 Agent 循环。
# 它负责把用户输入发给模型，并在模型要求用工具时执行工具。
def run(prompt, history=[]):
    # 把本轮用户输入追加到对话历史中。
    history.append({{"role": "user", "content": prompt}})
    # 不断循环，直到模型停止调用工具并直接给出答案。
    while True:
        # 向模型发送请求，把系统提示词、历史和工具一起带上。
        r = client.messages.create(model=MODEL, system=SYSTEM, messages=history, tools=TOOL, max_tokens=8000)
        # 先把模型本轮输出记入历史。
        history.append({{"role": "assistant", "content": r.content}})
        # 如果模型这次没有请求工具，而是直接回答，就把文本拼起来返回。
        if r.stop_reason != "tool_use":
            return "".join(b.text for b in r.content if hasattr(b, "text"))
        # 如果模型请求了工具，就先准备一个结果列表。
        results = []
        # 逐个查看模型返回的内容块。
        for b in r.content:
            # 只处理真正的工具调用块。
            if b.type == "tool_use":
                # 在终端里打印出本次命令，方便你观察 Agent 在做什么。
                print(f"> {{b.input['command']}}")
                # 用 try/except 保护命令执行，防止异常中断整个循环。
                try:
                    # 运行模型要求的 shell 命令。
                    out = subprocess.run(b.input["command"], shell=True, capture_output=True, text=True, timeout=60)
                    # 把标准输出和标准错误拼起来；如果都为空，就返回占位文本。
                    output = (out.stdout + out.stderr).strip() or "(empty)"
                # 任何执行异常都转换成错误字符串。
                except Exception as e:
                    output = f"Error: {{e}}"
                # 把工具执行结果包装成 tool_result，回填给模型。
                results.append({{"type": "tool_result", "tool_use_id": b.id, "content": output[:50000]}})
        # 把所有工具结果作为新的 user 消息回到历史里，让模型继续下一轮推理。
        history.append({{"role": "user", "content": results}})

# 只有直接运行这个脚本时，才进入命令行交互模式。
if __name__ == "__main__":
    # h 用来保存多轮对话历史。
    h = []
    # 打印启动说明。
    print("{name} - Level 0 Agent\\n输入 'q' 退出。\\n")
    # 持续读取用户输入；输入 q、quit 或空字符串时退出。
    while (q := input(">> ").strip()) not in ("q", "quit", ""):
        # 把当前问题交给 run 处理，并打印答案。
        print(run(q, h), "\\n")
''',

    # Level 1 在最小循环的基础上，再加上读、写、编辑文件能力。
    # 这个级别已经足够支撑大多数简单编程任务，因此很适合初学者精读。
    1: '''#!/usr/bin/env python3
"""
Level 1 Agent - 模型本身就是 Agent（约 200 行）

核心洞察：4 个工具就能覆盖 90% 的编码任务。
模型本身就是 Agent，代码只是把循环跑起来。
"""

# 导入 Anthropic 客户端。
from anthropic import Anthropic
# 导入 dotenv，用于加载 .env 环境变量。
from dotenv import load_dotenv
# 导入 Path，用来安全处理文件路径。
from pathlib import Path
# 导入 subprocess，用来执行 shell 命令。
import subprocess
# 导入 os，用来读取环境变量。
import os

# 先把 .env 文件中的配置加载进来。
load_dotenv()

# 创建客户端，并把 API Key、Base URL 传进去。
client = Anthropic(
    api_key=os.getenv("ANTHROPIC_API_KEY"),
    base_url=os.getenv("ANTHROPIC_BASE_URL")
)
# MODEL 记录当前要使用的模型名。
MODEL = os.getenv("MODEL_NAME", "claude-sonnet-4-20250514")
# WORKDIR 记录当前工作目录，后续所有相对路径都以它为基准。
WORKDIR = Path.cwd()

# SYSTEM 是系统提示词，用来约束模型的工作方式。
SYSTEM = f"""你是位于 {{WORKDIR}} 的编程 Agent。

规则：
- 能用工具就优先用工具，不要只写解释。
- 不要凭空猜文件路径；不确定时先用 ls/find。
- 修改尽量小，不要过度设计。
- 完成后总结改了什么。"""

# 这里定义 4 个核心工具。
# 这也是很多实际编码 Agent 的最小可用工具集。
TOOLS = [
    # bash 负责命令行执行。
    {{"name": "bash", "description": "运行 shell 命令",
     "input_schema": {{"type": "object", "properties": {{"command": {{"type": "string"}}}}, "required": ["command"]}}}},
    # read_file 负责读取文件。
    {{"name": "read_file", "description": "读取文件内容",
     "input_schema": {{"type": "object", "properties": {{"path": {{"type": "string"}}}}, "required": ["path"]}}}},
    # write_file 负责整文件写入。
    {{"name": "write_file", "description": "把内容写入文件",
     "input_schema": {{"type": "object", "properties": {{"path": {{"type": "string"}}, "content": {{"type": "string"}}}}, "required": ["path", "content"]}}}},
    # edit_file 负责精确文本替换。
    {{"name": "edit_file", "description": "在文件中替换精确文本",
     "input_schema": {{"type": "object", "properties": {{"path": {{"type": "string"}}, "old_text": {{"type": "string"}}, "new_text": {{"type": "string"}}}}, "required": ["path", "old_text", "new_text"]}}}},
]

# safe_path 用来阻止路径逃逸。
# 它能避免模型读写工作目录以外的文件。
def safe_path(p: str) -> Path:
    """防止路径逃逸攻击。"""
    # 先把相对路径拼到工作目录，再解析成绝对路径。
    path = (WORKDIR / p).resolve()
    # 如果最终路径已经跑出工作区，就拒绝。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {{p}}")
    # 通过检查后返回安全路径。
    return path

# execute 是工具分发器。
# 它接收“工具名 + 参数”，再决定调用哪段实际 Python 代码。
def execute(name: str, args: dict) -> str:
    """执行工具并返回结果。"""
    # 先处理 bash 工具。
    if name == "bash":
        # 这里是一个很基础的危险命令黑名单。
        dangerous = ["rm -rf /", "sudo", "shutdown", "> /dev/"]
        # 如果命令里出现这些危险片段，就直接阻止。
        if any(d in args["command"] for d in dangerous):
            return "Error: Dangerous command blocked"
        # 用 try/except 保护命令执行。
        try:
            # 真正执行 shell 命令。
            r = subprocess.run(args["command"], shell=True, cwd=WORKDIR, capture_output=True, text=True, timeout=60)
            # 把 stdout 和 stderr 拼起来，再做长度截断。
            return (r.stdout + r.stderr).strip()[:50000] or "(empty)"
        # 单独处理超时，给出更明确的提示。
        except subprocess.TimeoutExpired:
            return "Error: Timeout (60s)"
        # 其它异常也转成字符串返回。
        except Exception as e:
            return f"Error: {{e}}"

    # read_file 负责读取文本内容。
    if name == "read_file":
        try:
            # 先做安全路径检查，再读取文件。
            return safe_path(args["path"]).read_text()[:50000]
        except Exception as e:
            return f"Error: {{e}}"

    # write_file 负责把完整文本写入指定文件。
    if name == "write_file":
        try:
            # 先拿到安全路径。
            p = safe_path(args["path"])
            # 确保上级目录存在。
            p.parent.mkdir(parents=True, exist_ok=True)
            # 把内容写入文件。
            p.write_text(args["content"])
            # 返回一条确认信息。
            return f"Wrote {{len(args['content'])}} bytes to {{args['path']}}"
        except Exception as e:
            return f"Error: {{e}}"

    # edit_file 负责做精确文本替换。
    if name == "edit_file":
        try:
            # 先拿到安全路径。
            p = safe_path(args["path"])
            # 读出原文件内容。
            content = p.read_text()
            # 如果旧文本根本不存在，就不给写回，直接报错。
            if args["old_text"] not in content:
                return f"Error: Text not found in {{args['path']}}"
            # 只替换第一次出现的位置，再写回文件。
            p.write_text(content.replace(args["old_text"], args["new_text"], 1))
            # 返回编辑成功提示。
            return f"Edited {{args['path']}}"
        except Exception as e:
            return f"Error: {{e}}"

    # 如果传进来的工具名不认识，就明确报错。
    return f"Unknown tool: {{name}}"

# agent 是主循环。
# 它负责把历史、工具和系统提示词交给模型，然后反复处理工具调用。
def agent(prompt: str, history: list = None) -> str:
    """运行 Agent 循环。"""
    # 避免把空列表写成默认参数，防止多次调用共享同一个列表对象。
    if history is None:
        history = []
    # 先把当前用户输入追加到历史消息中。
    history.append({{"role": "user", "content": prompt}})

    # 不断循环，直到模型不再请求工具为止。
    while True:
        # 向模型发起一次完整请求。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=history, tools=TOOLS, max_tokens=8000
        )
        # 把本轮 assistant 输出先加入历史。
        history.append({{"role": "assistant", "content": response.content}})

        # 如果 stop_reason 不是 tool_use，说明模型已经给出最终答案。
        if response.stop_reason != "tool_use":
            return "".join(b.text for b in response.content if hasattr(b, "text"))

        # 否则说明模型请求了一个或多个工具。
        results = []
        # 逐个处理本轮内容块。
        for block in response.content:
            # 只处理工具调用块。
            if block.type == "tool_use":
                # 打印工具调用摘要，方便终端观察过程。
                print(f"> {{block.name}}: {{str(block.input)[:100]}}")
                # 真正执行工具。
                output = execute(block.name, block.input)
                # 把输出前 100 个字符打印出来，避免刷屏太多。
                print(f"  {{output[:100]}}...")
                # 把工具结果包装成 tool_result 结构。
                results.append({{"type": "tool_result", "tool_use_id": block.id, "content": output}})
        # 把工具执行结果作为新的 user 消息喂回模型。
        history.append({{"role": "user", "content": results}})

# 只有直接运行脚本时，才进入终端交互模式。
if __name__ == "__main__":
    # 先打印启动信息，告诉用户当前 Agent 名称和工作目录。
    print(f"{name} - Level 1 Agent，当前目录：{{WORKDIR}}")
    # 告诉用户退出方式。
    print("输入 'q' 退出。\\n")
    # h 用来保存多轮对话共享的历史。
    h = []
    # 开始 REPL 循环，持续读取用户输入。
    while True:
        # 读取一行输入，并去掉首尾空白。
        try:
            query = input(">> ").strip()
        # Ctrl+D 或 Ctrl+C 时退出。
        except (EOFError, KeyboardInterrupt):
            break
        # 输入 q、quit、exit 或空字符串时退出。
        if query in ("q", "quit", "exit", ""):
            break
        # 把问题交给 agent 处理，并打印结果。
        print(agent(query, h), "\\n")
''',
}

# ENV_TEMPLATE 是脚手架创建 `.env.example` 时要写入的默认内容。
# 之所以单独抽出来，是为了让 create_agent 在写文件时直接复用这份模板。
ENV_TEMPLATE = '''# API 配置
ANTHROPIC_API_KEY=sk-xxx
ANTHROPIC_BASE_URL=https://api.anthropic.com
MODEL_NAME=claude-sonnet-4-20250514
'''


# create_agent 负责真正把模板落到磁盘上。
def create_agent(name: str, level: int, output_dir: Path):
    """创建一个新的 Agent 项目目录及其基础文件。"""
    # 先检查 level 是否已经被当前脚手架支持。
    if level not in TEMPLATES and level not in (2, 3, 4):
        # 如果用户传了完全不支持的 level，就打印错误说明。
        print(f"Error: Level {level} not yet implemented in scaffold.")
        # 告诉用户当前脚手架明确支持哪些等级。
        print("Available levels: 0 (minimal), 1 (4 tools)")
        # 同时说明 2 到 4 级该去哪里参考。
        print("For levels 2-4, copy from mini-claude-code repository.")
        # 以非零状态码退出程序。
        sys.exit(1)

    # 计算新 Agent 项目的目标目录。
    # 例如 output_dir 是 ./bots，name 是 demo，那么结果就是 ./bots/demo。
    agent_dir = output_dir / name
    # 如果目录不存在，就递归创建。
    agent_dir.mkdir(parents=True, exist_ok=True)

    # 先准备主 Agent 文件路径，例如 my-agent/my-agent.py。
    # 这个文件就是项目里最核心的入口脚本。
    agent_file = agent_dir / f"{name}.py"
    # 如果 level 没有专门模板，就退回到 Level 1 模板。
    # 现在 2、3、4 级虽然命令行允许输入，但脚手架本身还没有提供专门模板，
    # 所以这里会先回落到 Level 1，至少保证能生成一个基础可运行版本。
    template = TEMPLATES.get(level, TEMPLATES[1])
    # 把模板字符串里的 {name} 替换掉，并写入磁盘。
    agent_file.write_text(template.format(name=name))
    # 向终端输出创建结果，方便用户确认。
    print(f"Created: {agent_file}")

    # 再准备 `.env.example` 文件路径。
    # 这个文件不会直接保存真实密钥，而是作为配置示例给用户复制。
    env_file = agent_dir / ".env.example"
    # 把环境变量模板写进去。
    env_file.write_text(ENV_TEMPLATE)
    # 打印确认信息。
    print(f"Created: {env_file}")

    # 再准备 `.gitignore` 文件路径。
    # 这里忽略的是最常见的本地敏感配置和 Python 缓存文件。
    gitignore = agent_dir / ".gitignore"
    # 写入最基础的忽略规则。
    gitignore.write_text(".env\n__pycache__/\n*.pyc\n")
    # 同样打印确认。
    print(f"Created: {gitignore}")

    # 打印创建完成总提示。
    # 这能让用户立刻知道项目被放到了哪里。
    print(f"\nAgent '{name}' created at {agent_dir}")
    # 再打印后续操作步骤，让初学者知道下一步做什么。
    # 这一步很像“脚手架生成后的使用说明”。
    print(f"\nNext steps:")
    print(f"  1. cd {agent_dir}")
    print(f"  2. cp .env.example .env")
    print(f"  3. Edit .env with your API key")
    print(f"  4. pip install anthropic python-dotenv")
    print(f"  5. python {name}.py")


# main 函数负责解析命令行参数并调用 create_agent。
def main():
    # 创建命令行参数解析器。
    parser = argparse.ArgumentParser(
        # description 会显示在帮助信息顶部。
        description="为新的 AI 编程 Agent 项目生成脚手架",
        # 这个 formatter 允许 epilog 保留多行格式。
        formatter_class=argparse.RawDescriptionHelpFormatter,
        # epilog 里列出不同 level 的含义，方便用户对照选择。
        epilog="""
Levels:
  0  最小版（约 50 行）   - 单一 bash 工具，通过自递归实现子 Agent
  1  基础版（约 200 行）  - 4 个核心工具：bash、read、write、edit
  2  Todo（约 300 行）    - 再加 TodoWrite 做结构化规划
  3  Subagent（约 450 行）- 再加 Task 工具做上下文隔离
  4  Skills（约 550 行）  - 再加 Skill 工具引入领域知识
        """,
    )
    # 第一个位置参数是 agent 名称。
    # 由于这是位置参数，所以用户必须提供。
    parser.add_argument("name", help="要创建的 Agent 名称")
    # --level 控制脚手架复杂度等级，默认是 1。
    parser.add_argument(
        "--level",
        type=int,
        default=1,
        choices=[0, 1, 2, 3, 4],
        help="复杂度等级（默认：1）",
    )
    # --path 控制输出目录，默认是当前目录。
    parser.add_argument(
        "--path",
        type=Path,
        default=Path.cwd(),
        help="输出目录（默认：当前目录）",
    )

    # 真正解析命令行参数。
    # 解析后，args.name、args.level、args.path 就都可以直接使用了。
    args = parser.parse_args()
    # 把解析结果传给 create_agent，开始创建项目。
    create_agent(args.name, args.level, args.path)


# 只有直接运行脚本时，才执行 main。
if __name__ == "__main__":
    # 从这里进入命令行脚手架流程。
    main()
