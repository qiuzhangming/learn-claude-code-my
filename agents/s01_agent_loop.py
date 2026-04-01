#!/usr/bin/env python3
# 运行骨架：最基础的循环，让模型第一次真正连接到外部世界。
"""
s01_agent_loop.py - Agent 循环

一个 AI 编码 Agent 的核心秘密，其实可以归结成一个循环模式：

    while stop_reason == "tool_use":
        response = LLM(messages, tools)
        execute tools
        append results

    +----------+      +-------+      +---------+
    |   User   | ---> |  LLM  | ---> |  Tool   |
    |  prompt  |      |       |      | execute |
    +----------+      +---+---+      +----+----+
                          ^               |
                          |   tool_result |
                          +---------------+
                          (loop continues)

这就是最核心的循环：不断把工具执行结果回灌给模型，
直到模型自己决定停止。生产级 Agent 会在它外面再叠加
策略、钩子和生命周期控制。

如果你是初学者，可以把这个文件理解成三层：

1. 最外层是命令行 REPL。
   用户在终端输入一句话，例如“帮我看看当前目录里有什么文件”。

2. 中间层是 `agent_loop(messages)`。
   它负责反复调用大模型，直到模型不再请求工具。

3. 最内层是工具实现 `run_bash()`。
   这里暂时只暴露了一个工具：执行 shell 命令。

整条数据流是这样的：

用户输入文本
-> 放进 `messages`
-> 发给模型
-> 模型决定是“直接回答”还是“调用工具”
-> 如果调用工具，就执行工具
-> 把工具结果再塞回 `messages`
-> 再次发给模型
-> 如此循环，直到模型输出最终文字答案

注意：这个文件的重点不是“命令执行”本身，而是
“模型输出 -> 工具执行 -> 结果回填 -> 再次推理”
这个闭环。
"""

import os
import subprocess
try:
    import readline
    # 这里不是 Agent 核心逻辑，只是为了让本地终端输入体验更正常。
    # #143: 修复 macOS 的 libedit / readline 兼容层在 UTF-8 输入场景下，
    # 退格键、Meta 键和特殊控制字符处理不稳定的问题。
    #
    # parse_and_bind(...) 不是在执行 Python 代码，
    # 而是在把一条 Readline 配置语句“读进去并立即生效”。
    #
    # bind-tty-special-chars 控制的是：
    # 是否把终端驱动层定义的“特殊控制字符”自动绑定成 Readline 自己的编辑行为。
    # 这里的特殊字符可以理解成 Ctrl+C、Ctrl+D、退格等这类终端级按键。
    # 设为 off 表示：不要让 Readline 额外接管这批特殊字符，减少和终端实现打架。
    # 在 macOS 的 libedit 兼容层里，这能缓解中文 / UTF-8 输入时退格异常的问题。
    readline.parse_and_bind('set bind-tty-special-chars off')
    # input-meta on 表示：允许 Readline 正确接收带有第 8 位的“元字符”输入。
    # 对我们来说，可以粗略理解成“更好地接收非纯 ASCII 字符”，
    # 这样中文或其它多字节字符输入时更不容易被错误截断。
    readline.parse_and_bind('set input-meta on')
    # output-meta on 表示：输出这些元字符时直接按原样输出，
    # 不要把它们转义成其它表示形式。
    # 这样终端显示 UTF-8 / 非 ASCII 字符时会更自然。
    readline.parse_and_bind('set output-meta on')
    # convert-meta off 表示：不要把带 Meta 的字符再转换成 ESC 前缀序列。
    # 关闭这层转换后，Readline 会更倾向于保留原始字符，
    # 这对多字节字符和某些终端环境下的中文输入更稳定。
    readline.parse_and_bind('set convert-meta off')
    # enable-meta-keybindings on 表示：启用 Meta 相关快捷键绑定。
    # 这里的 Meta 可以理解成 Alt / Option 这类修饰键。
    # 打开它能让 Readline 在需要时继续识别相关按键组合，
    # 既尽量保住快捷键体验，又配合前面的设置减少字符编码问题。
    readline.parse_and_bind('set enable-meta-keybindings on')
except ImportError:
    pass
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# 这样我们就可以把 MODEL 名称、API 地址、密钥等配置放到代码外管理。
# override=True 的意思是：如果当前进程里已经有同名环境变量，
# 也允许用 .env 里的值把它覆盖掉。
# 这样做相当于明确规定“本地这个项目运行时，优先以 .env 文件为准”。
load_dotenv(override=True)

# 如果用户配置了自定义网关地址，就移除默认认证 token，
# 避免某些代理/兼容层场景下认证参数冲突。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 可以理解成“当前 Python 进程的环境变量字典”。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 的意思是：
    # 如果这个环境变量存在，就把它删除；如果不存在，就返回 None，不报错。
    # 这里之所以用 pop 而不是 del，是因为 pop 在变量不存在时更安全。
    # 这样做是为了在自定义网关场景下去掉默认认证 token，避免请求参数冲突。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

# 创建大模型客户端。之后所有 `client.messages.create(...)`
# 都会通过这个对象发请求。
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))

# 这里要求环境变量里必须存在 MODEL_ID。
# 如果没有，程序会在启动时直接报错，提醒你先配置模型。
MODEL = os.environ["MODEL_ID"]

# system prompt 是“长期指令”，每轮都会一起发给模型。
# 这里明确告诉模型：
# 1. 你是一个 coding agent
# 2. 当前工作目录是什么
# 3. 该优先用 bash 工具解决问题
# 4. 少解释，多行动
SYSTEM = f"You are a coding agent at {os.getcwd()}. Use bash to solve tasks. Act, don't explain."

# TOOLS 描述的是“模型可以调用哪些工具”。
# 这不是给 Python 程序看的注释，而是会真正发给模型的结构化工具声明。
# 当前只有一个工具 bash，并且它只接受一个字段：command。
TOOLS = [{
    "name": "bash",
    "description": "Run a shell command.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}]
def run_bash(command: str) -> str:
    """
    在当前工作目录执行 shell 命令，并返回命令输出。

    这个函数就是“工具的真实实现”：
    模型在响应里说“我要调用 bash(command=...)”时，
    最终实际跑的就是这里。
    """
    # 这里只做了非常初级的危险命令拦截。
    # 真实生产环境一般会做更严格的沙箱、权限控制和审计。
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        # subprocess.run(...) 会同步执行命令，也就是：
        # 命令没跑完之前，这个函数不会继续往下走。
        r = subprocess.run(command, shell=True, cwd=os.getcwd(),
                           capture_output=True, text=True, timeout=120)

        # stdout 是标准输出，stderr 是错误输出。
        # 这里直接把两者拼起来，简化模型的读取逻辑。
        out = (r.stdout + r.stderr).strip()

        # 结果为空时，返回一个固定占位文本，避免给模型空字符串。
        # 同时限制最大长度，防止超大输出把上下文挤爆。
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        # 如果命令超时，返回一条明确的错误字符串给模型。
        return "Error: Timeout (120s)"


# -- 核心模式：持续调用工具，直到模型明确停止 --
def agent_loop(messages: list):
    """
    执行最小可用的 Agent 循环。

    参数 `messages` 是整个对话历史。
    它通常长这样：

    [
        {"role": "user", "content": "帮我列出当前目录"},
        {"role": "assistant", "content": ...模型上一次输出...},
        {"role": "user", "content": ...工具执行结果...},
    ]

    这个函数会不断修改同一个 `messages` 列表，
    让模型始终看到完整上下文。
    """
    # 在条件成立时持续执行当前循环。
    while True:
        # 调用模型。
        # 这里把 system、历史消息、工具定义一起发给模型，
        # 让它决定这一轮是直接回答，还是先调用工具。
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )

        # 先把本轮 assistant 的输出写回历史，保证后续上下文完整。
        # 注意：这里保存的不是纯文本，而是 response.content。
        # 它里面既可能有普通文本块，也可能有 tool_use 块。
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})

        # 如果模型没有继续调用工具，说明这一轮已经完成。
        # 这时通常意味着模型已经给出了最终文字答案。
        if response.stop_reason != "tool_use":
            return

        # 逐个执行工具调用，并把结果整理成 tool_result 返回给模型。
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []

        # response.content 可能包含多个块。
        # 有些块是普通文本，有些块是工具调用说明。
        for block in response.content:
            if block.type == "tool_use":
                # 把将要执行的命令打印到终端，方便人类观察。
                # 这里把结果打印到终端。
                print(f"\033[33m$ {block.input['command']}\033[0m")

                # 真正执行工具。
                # 这里把当前执行结果保存到 output 中，后面会继续回填或打印。
                output = run_bash(block.input["command"])

                # 只预览前 200 个字符，避免终端刷屏。
                # 这里把结果打印到终端。
                print(output[:200])

                # 这里是最关键的一步：
                # 我们把工具执行结果封装成 tool_result。
                #
                # `tool_use_id` 必须对应模型刚才发出的那次 tool_use 的 id，
                # 这样模型下一轮才能知道“这条结果是哪个工具调用返回的”。
                # 这里把本轮工具结果加入结果列表。
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": output})

        # 为什么这里 role 要写成 "user"？
        # 因为在 Anthropic 的消息格式里，
        # tool_result 是作为“下一轮用户提供的新信息”回灌给模型的。
        # 你可以把它理解为：
        # “外部世界刚刚把工具执行结果告诉了模型。”
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存整个会话的消息历史。
    # 它会在多轮提问之间持续存在，因此模型能记住前面的上下文。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。终端里会显示 s01 >> 提示符。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms01 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D 或 Ctrl+C 时退出程序。
            # 这里跳出当前循环。
            break

        # 输入空字符串、q、exit 都视为退出。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 用户输入作为新的一条 user 消息加入历史。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})

        # 把整个历史交给 agent_loop，让它自行完成“思考 -> 调工具 -> 再思考”。
        agent_loop(history)

        # agent_loop 返回后，history 的最后一项通常是 assistant 的最终回复。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            # response_content 里可能有多个块。
            # 这里只把真正的文本块打印出来，忽略工具调用块。
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)

        # 额外打印一个空行，让多轮交互更清晰。
        # 这里把结果打印到终端。
        print()
