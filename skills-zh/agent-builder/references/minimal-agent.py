#!/usr/bin/env python3
"""
最小 Agent 模板。

你可以把这个文件复制出去，再按自己的场景做定制。

这是一个能工作的最小 Agent 版本，核心只有三样东西：
1. 模型客户端
2. 工具列表
3. Agent 循环

使用方式：
1. 先设置好 `ANTHROPIC_API_KEY` 环境变量
2. 运行 `python minimal-agent.py`
3. 在命令行里输入任务，输入 `q` 退出
"""

# 导入 Anthropic 客户端，用来向模型发起请求。
from anthropic import Anthropic
# 导入 Path，方便用面向对象的方式处理路径。
from pathlib import Path
# 导入 subprocess，用来执行 shell 命令。
import subprocess
# 导入 os，用来读取环境变量。
import os

# 创建模型客户端，并从环境变量中读取 API Key。
client = Anthropic(
    api_key=os.getenv("ANTHROPIC_API_KEY"),
)
# 读取模型名；如果用户没有设置，就使用默认模型。
MODEL = os.getenv("MODEL_NAME", "claude-sonnet-4-20250514")
# 把当前工作目录记录下来，后续所有文件和命令都以这里为基准。
WORKDIR = Path.cwd()

# 系统提示词告诉模型：它是谁、它在哪、以及工作时要遵守什么规则。
SYSTEM = f"""你是位于 {WORKDIR} 的编程 Agent。

规则：
- 使用工具完成任务
- 能动手就尽量动手，不要只解释
- 完成后用简洁的话总结你做了什么
"""

# 这里定义最小可用工具集。
# 对初学者来说，可以先把它理解成“提供给模型调用的函数目录”。
TOOLS = [
    {
        # 这是工具名；模型调用工具时会用到这个名字。
        "name": "bash",
        # 这是给模型看的说明文字，帮助它理解工具用途。
        "description": "运行 shell 命令",
        # input_schema 用 JSON Schema 描述参数结构。
        "input_schema": {
            # 表示工具入参是一个对象。
            "type": "object",
            # properties 定义这个对象里有哪些字段。
            "properties": {
                # bash 工具只需要一个 command 字段。
                "command": {
                    # command 的类型是字符串。
                    "type": "string",
                },
            },
            # required 说明 command 是必填项。
            "required": ["command"],
        },
    },
    {
        # 第二个工具用于读取文件。
        "name": "read_file",
        # 描述越清晰，模型越容易正确选中它。
        "description": "读取文件内容",
        # 这里继续定义 read_file 的参数结构。
        "input_schema": {
            # 参数整体仍然是对象。
            "type": "object",
            # path 是唯一需要的字段。
            "properties": {
                # path 表示相对路径。
                "path": {
                    # 路径本身用字符串表示。
                    "type": "string",
                },
            },
            # read_file 调用时必须传 path。
            "required": ["path"],
        },
    },
    {
        # 第三个工具用于写文件。
        "name": "write_file",
        # 它让模型可以把生成结果落盘。
        "description": "把内容写入文件",
        # 定义 write_file 的参数。
        "input_schema": {
            # 依旧是对象形式。
            "type": "object",
            # 写文件需要路径和内容两个字段。
            "properties": {
                # path 指定目标文件位置。
                "path": {
                    # 路径类型仍然是字符串。
                    "type": "string",
                },
                # content 指要写进去的文本。
                "content": {
                    # 文本内容也是字符串。
                    "type": "string",
                },
            },
            # 这两个字段都必须提供。
            "required": ["path", "content"],
        },
    },
]


# 这个函数是真正执行工具的地方。
# 模型只会“决定调用哪个工具”，真正干活的是这里的 Python 代码。
def execute_tool(name: str, args: dict) -> str:
    """执行指定工具，并把执行结果作为字符串返回。"""
    # 如果模型请求的是 bash 工具，就运行 shell 命令。
    if name == "bash":
        # try/except 用来兜底，避免命令异常把整个 Agent 弄崩。
        try:
            # subprocess.run 会同步执行命令，并等待结果返回。
            result = subprocess.run(
                # 从 args 字典里取出 command 字段。
                args["command"],
                # shell=True 表示让 shell 去解析整条命令字符串。
                shell=True,
                # 把命令执行位置固定在当前工作目录下。
                cwd=WORKDIR,
                # 捕获标准输出和标准错误，便于回传给模型。
                capture_output=True,
                # 把字节结果自动解码成文本。
                text=True,
                # 最长只允许跑 60 秒，避免命令卡死。
                timeout=60,
            )
            # 把标准输出和标准错误拼起来，再去掉首尾空白。
            output = (result.stdout + result.stderr).strip()
            # 如果没有任何输出，就返回一个占位说明。
            return output or "(empty)"
        # 如果超时，就给模型一个明确错误。
        except subprocess.TimeoutExpired:
            return "Error: Timeout"

    # 如果模型请求的是 read_file，就读取文件内容。
    if name == "read_file":
        # 文件读取同样需要异常兜底。
        try:
            # 把工作目录和相对路径拼成完整路径，再读文本内容。
            return (WORKDIR / args["path"]).read_text()[:50000]
        # 读取失败时，把错误文本返回给模型。
        except Exception as error:
            return f"Error: {error}"

    # 如果模型请求的是 write_file，就把内容写入文件。
    if name == "write_file":
        # 写文件也可能失败，所以继续用 try/except 保护。
        try:
            # 先计算目标文件路径。
            path = WORKDIR / args["path"]
            # 如果上级目录不存在，就顺手一并创建出来。
            path.parent.mkdir(parents=True, exist_ok=True)
            # 把内容真正写到文件里。
            path.write_text(args["content"])
            # 返回一条确认消息，告诉模型写了多少字节。
            return f"Wrote {len(args['content'])} bytes to {args['path']}"
        # 任何写入异常都原样转成字符串返回。
        except Exception as error:
            return f"Error: {error}"

    # 如果传入了未知工具名，就返回错误提示。
    return f"Unknown tool: {name}"


# 这是最核心的 Agent 循环函数。
# 它会不断把历史消息发给模型，直到模型不再请求工具，而是直接给出最终回复。
def agent(prompt: str, history: list = None) -> str:
    """运行 Agent 循环，直到拿到最终文本回复。"""
    # 不要直接把默认值写成 []，否则多次调用会共享同一个列表。
    if history is None:
        # 没传历史时，就从空历史开始。
        history = []

    # 先把用户这次输入追加到历史消息里。
    history.append({"role": "user", "content": prompt})

    # 进入循环，直到模型返回最终答案为止。
    while True:
        # 向模型发送当前历史、系统提示词和工具定义。
        response = client.messages.create(
            # 指定使用哪个模型。
            model=MODEL,
            # 把系统规则一并传给模型。
            system=SYSTEM,
            # messages 里包含到当前为止的完整对话历史。
            messages=history,
            # tools 告诉模型它现在有哪些能力可调用。
            tools=TOOLS,
            # 限制本次生成的最大 token 数。
            max_tokens=8000,
        )

        # 无论模型这次是要调用工具还是直接回答，都先把 assistant 输出记进历史。
        history.append({"role": "assistant", "content": response.content})

        # 如果 stop_reason 不是 tool_use，说明模型已经给出最终答案了。
        if response.stop_reason != "tool_use":
            # 把所有文本块拼起来，作为最终回复返回。
            return "".join(
                block.text
                for block in response.content
                if hasattr(block, "text")
            )

        # 如果走到这里，说明模型要求调用一个或多个工具。
        results = []
        # 遍历本轮模型返回的所有内容块。
        for block in response.content:
            # 只处理 tool_use 类型的内容块。
            if block.type == "tool_use":
                # 把工具调用信息打印出来，方便人在终端里观察过程。
                print(f"> {block.name}: {block.input}")
                # 真正执行工具，并拿到输出结果。
                output = execute_tool(block.name, block.input)
                # 只截一小段打印出来，避免终端刷屏太多。
                print(f"  {output[:100]}...")
                # 把这次工具结果整理成模型要求的结构。
                results.append(
                    {
                        # tool_result 表示这是某个工具调用的返回值。
                        "type": "tool_result",
                        # tool_use_id 必须对应到刚才那次工具调用的 id。
                        "tool_use_id": block.id,
                        # content 里放真正的工具输出文本。
                        "content": output,
                    }
                )

        # 关键点：工具结果要作为一条新的 user 消息回填给模型。
        history.append({"role": "user", "content": results})


# 只有直接运行这个文件时，下面这段 REPL 才会执行。
if __name__ == "__main__":
    # 先打印一个简单的启动说明。
    print(f"最小 Agent - {WORKDIR}")
    # 告诉用户如何退出。
    print("输入 'q' 退出。\n")

    # history 放在循环外，这样多轮对话才能共享同一份上下文。
    history = []
    # 开始一个持续读取输入的交互循环。
    while True:
        # 读取用户输入，并去掉首尾空白。
        try:
            query = input(">> ").strip()
        # 如果用户按了 Ctrl+D 或 Ctrl+C，就结束程序。
        except (EOFError, KeyboardInterrupt):
            break
        # 输入 q、quit、exit 或空字符串时也退出。
        if query in ("q", "quit", "exit", ""):
            break
        # 调用 agent 处理这次请求，并打印最终结果。
        print(agent(query, history))
        # 再补一个空行，让终端输出更易读。
        print()
