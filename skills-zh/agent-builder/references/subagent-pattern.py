"""
子 Agent 模式示例。

这个文件演示的是：如何通过 Task 工具启动“上下文隔离”的子 Agent。

核心洞察是：
主 Agent 在探索、搜索、试错时，很容易把大量细节塞进主会话历史里，
最后让主上下文越来越脏、越来越难推理。子 Agent 的作用，就是把这类
高噪声任务放到独立上下文里处理，最后只把结论带回来。
"""

# 导入 time，用来计算子 Agent 执行耗时。
import time
# 导入 sys，用来做原地刷新进度输出。
import sys

# 这里默认你已经在别处定义好了 client、MODEL 和 execute_tool。
# 这个文件只负责讲“子 Agent 模式”本身的结构，不负责提供完整运行环境。


# =============================================================================
# Agent 类型注册表
# =============================================================================

# 这个字典相当于“子 Agent 配置中心”。
# 每种 agent_type 都有自己的职责说明、可用工具范围和系统提示词。
AGENT_TYPES = {
    # explore 类型适合查资料、找文件、做分析。
    "explore": {
        # description 是给主模型看的说明，帮助它知道什么时候该调用这种子 Agent。
        "description": "只读探索型 Agent，适合搜索代码、定位文件、做分析",
        # tools 决定这个子 Agent 只能用哪些工具；这里只给只读能力。
        "tools": ["bash", "read_file"],
        # prompt 是这个子 Agent 自己的行为指令。
        "prompt": "你是探索型子 Agent。负责搜索和分析，但绝不要修改文件。完成后返回简洁总结。",
    },

    # code 类型适合真正动手实现功能。
    "code": {
        # 它的职责是写代码、修 bug、落地修改。
        "description": "完整能力的编码型 Agent，适合实现功能和修复问题",
        # 星号表示可以拿到所有基础工具。
        "tools": "*",
        # 这里要求它高效执行修改，并在结束时给出总结。
        "prompt": "你是编码型 Agent。请高效完成请求中的改动，并在结束时总结你改了什么。",
    },

    # plan 类型适合先做方案设计，不直接修改代码。
    "plan": {
        # 这种 Agent 更偏分析和设计。
        "description": "规划型 Agent，适合设计实现方案",
        # 继续保持只读权限，防止它在规划阶段顺手改代码。
        "tools": ["bash", "read_file"],
        # 提示词要求它产出编号计划，而不是动手修改。
        "prompt": "你是规划型 Agent。请分析代码库并输出编号实现计划，不要做任何代码改动。",
    },

    # 你也可以在这里继续添加自定义类型。
    # "test": {
    #     "description": "测试型 Agent，适合运行测试并分析结果",
    #     "tools": ["bash", "read_file"],
    #     "prompt": "运行测试并汇报结果，不要修改代码。",
    # },
}


# 这个函数把 AGENT_TYPES 字典整理成一段可展示的说明文本。
def get_agent_descriptions() -> str:
    """生成 Task 工具描述里要展示的 Agent 类型说明。"""
    # 用换行拼接每个类型的名字和说明，便于展示给模型。
    return "\n".join(
        f"- {name}: {config['description']}"
        for name, config in AGENT_TYPES.items()
    )


# 这个函数根据 agent_type 过滤可用工具。
def get_tools_for_agent(agent_type: str, base_tools: list) -> list:
    """
    按子 Agent 类型筛选可用工具。

    规则很简单：
    - 如果配置是 `*`，就给它全部基础工具
    - 否则只给白名单里的工具

    注意：
    子 Agent 默认不再拥有 Task 工具，避免无限递归地一层套一层。
    """
    # 先读取当前类型允许使用哪些工具；没配时默认给全部。
    allowed = AGENT_TYPES.get(agent_type, {}).get("tools", "*")

    # 如果是星号，就直接返回整套基础工具。
    if allowed == "*":
        return base_tools

    # 否则按工具名做白名单过滤。
    return [tool for tool in base_tools if tool["name"] in allowed]


# =============================================================================
# Task 工具定义
# =============================================================================

# 这就是主 Agent 暴露给模型的 Task 工具。
# 模型可以通过它把某个子任务委托给一个上下文隔离的子 Agent。
TASK_TOOL = {
    # Task 是工具名。
    "name": "Task",
    # 描述里重点强调“隔离上下文”这个能力。
    "description": f"""为聚焦子任务启动一个子 Agent。

子 Agent 运行在隔离上下文中，它们看不到父 Agent 的历史消息。
这种设计可以保持主会话整洁，避免探索噪声污染主上下文。

可用 Agent 类型：
{get_agent_descriptions()}

使用示例：
- Task(explore): "找出所有使用 auth 模块的文件"
- Task(plan): "为数据库设计迁移策略"
- Task(code): "实现用户注册表单"
""",
    # 这里定义 Task 工具的参数结构。
    "input_schema": {
        # 参数整体是对象。
        "type": "object",
        # properties 里定义各字段。
        "properties": {
            # description 用于展示短进度标题。
            "description": {
                "type": "string",
                "description": "用于进度展示的简短任务名（3 到 5 个词）",
            },
            # prompt 是真正发给子 Agent 的详细任务说明。
            "prompt": {
                "type": "string",
                "description": "发给子 Agent 的详细指令",
            },
            # agent_type 决定要启动哪种子 Agent。
            "agent_type": {
                "type": "string",
                "enum": list(AGENT_TYPES.keys()),
                "description": "要启动的 Agent 类型",
            },
        },
        # 这三个字段都必须存在。
        "required": ["description", "prompt", "agent_type"],
    },
}


# =============================================================================
# 子 Agent 执行逻辑
# =============================================================================

# 这个函数是真正运行子 Agent 的地方。
def run_task(
    description: str,
    prompt: str,
    agent_type: str,
    client,
    model: str,
    workdir,
    base_tools: list,
    execute_tool,
) -> str:
    """
    在隔离上下文中执行一个子 Agent 任务。

    这里有四个关键设计点：
    1. 隔离历史：子 Agent 从空历史开始，看不到父 Agent 的上下文
    2. 工具过滤：不同类型的子 Agent 权限不同
    3. 专属提示词：每种类型有自己的行为约束
    4. 只回传结论：父 Agent 最终只收到子 Agent 的总结

    参数说明：
    - description：用于终端进度展示的短名字
    - prompt：真正交给子 Agent 的任务说明
    - agent_type：必须是 AGENT_TYPES 里的某个键
    - client：模型客户端
    - model：要使用的模型名
    - workdir：当前工作目录
    - base_tools：主 Agent 的基础工具列表
    - execute_tool：真正执行工具的函数

    返回值：
    - 子 Agent 的最终文本总结
    """
    # 如果传入了未知 agent_type，就直接返回错误，不再继续。
    if agent_type not in AGENT_TYPES:
        return f"Error: Unknown agent type '{agent_type}'"

    # 先取出该类型对应的完整配置。
    config = AGENT_TYPES[agent_type]

    # 为子 Agent 生成一份专属系统提示词。
    sub_system = f"""你是位于 {workdir} 的 {agent_type} 子 Agent。

{config["prompt"]}

完成任务后，请返回清晰、简洁的总结。"""

    # 根据 agent_type 过滤出本次可用的工具列表。
    sub_tools = get_tools_for_agent(agent_type, base_tools)

    # 这行非常关键：子 Agent 的消息历史从头开始。
    # 它只看到当前 prompt，看不到父 Agent 之前的长对话。
    sub_messages = [{"role": "user", "content": prompt}]

    # 在终端里先打印一行，表示子 Agent 已经启动。
    print(f"  [{agent_type}] {description}")
    # 记录开始时间，后面用来计算耗时。
    start = time.time()
    # 统计子 Agent 共调用了多少次工具。
    tool_count = 0

    # 子 Agent 本身也复用了和主 Agent 几乎一样的循环结构。
    while True:
        # 把当前子历史、系统提示词和工具发给模型。
        response = client.messages.create(
            model=model,
            system=sub_system,
            messages=sub_messages,
            tools=sub_tools,
            max_tokens=8000,
        )

        # 如果这轮不再请求工具，说明子 Agent 已经完成。
        if response.stop_reason != "tool_use":
            break

        # 从所有内容块里筛出工具调用块。
        tool_calls = [block for block in response.content if block.type == "tool_use"]
        # results 用来收集本轮每个工具调用的返回值。
        results = []

        # 逐个执行模型请求的工具。
        for tool_call in tool_calls:
            # 每成功执行一个工具，就把计数加一。
            tool_count += 1
            # 真的执行工具。
            output = execute_tool(tool_call.name, tool_call.input)
            # 把输出整理成 tool_result 结构。
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_call.id,
                    "content": output,
                }
            )

            # 计算当前已经过去了多少秒。
            elapsed = time.time() - start
            # 用 \r 把光标移回行首，实现“原地刷新”进度条效果。
            sys.stdout.write(
                f"\r  [{agent_type}] {description} ... {tool_count} tools, {elapsed:.1f}s"
            )
            # flush 立刻把缓冲区内容刷到终端。
            sys.stdout.flush()

        # 先把本轮 assistant 输出记进子历史。
        sub_messages.append({"role": "assistant", "content": response.content})
        # 再把工具结果作为 user 消息回填给子 Agent。
        sub_messages.append({"role": "user", "content": results})

    # 循环结束后，再打印一条最终状态，说明子 Agent 已完成。
    elapsed = time.time() - start
    sys.stdout.write(
        f"\r  [{agent_type}] {description} - done ({tool_count} tools, {elapsed:.1f}s)\n"
    )

    # 父 Agent 只需要最终总结，不需要知道子 Agent 的全部中间过程。
    for block in response.content:
        # 文本块里真正存着子 Agent 的结论。
        if hasattr(block, "text"):
            return block.text

    # 如果模型没有返回文本块，就给一个兜底说明。
    return "(subagent returned no text)"


# =============================================================================
# 使用示例
# =============================================================================

"""
# 在主 Agent 的 execute_tool 函数里这样接入：

def execute_tool(name: str, args: dict) -> str:
    if name == "Task":
        return run_task(
            description=args["description"],
            prompt=args["prompt"],
            agent_type=args["agent_type"],
            client=client,
            model=MODEL,
            workdir=WORKDIR,
            base_tools=BASE_TOOLS,
            execute_tool=execute_tool,  # 把自己传进去，供子 Agent 复用工具执行逻辑
        )
    # ... 其它工具 ...


# 在 TOOLS 列表里这样挂上 Task：
TOOLS = BASE_TOOLS + [TASK_TOOL]
"""
