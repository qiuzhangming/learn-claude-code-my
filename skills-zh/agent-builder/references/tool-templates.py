"""
工具模板文件。

你可以把这里的内容理解成“给 Agent 准备工具箱”的参考实现。

每个工具通常包含两部分：
1. 定义：给模型看的 JSON Schema，用来告诉模型这个工具叫什么、做什么、需要什么参数
2. 实现：真正由 Python 执行的函数
"""

# 导入 Path，用来安全地处理工作区路径。
from pathlib import Path
# 导入 subprocess，用来执行 shell 命令。
import subprocess

# 记录当前工作目录，后面所有相对路径都以它为基准。
WORKDIR = Path.cwd()


# =============================================================================
# 工具定义区（供 TOOLS 列表引用）
# =============================================================================

# bash 工具让模型可以运行 shell 命令。
BASH_TOOL = {
    # name 是工具的唯一标识名。
    "name": "bash",
    # description 是给模型看的工具说明。
    "description": "运行 shell 命令。适用于 ls、find、grep、git、npm、python 等场景。",
    # input_schema 规定模型调用这个工具时能传哪些参数。
    "input_schema": {
        # 整体入参是一个对象。
        "type": "object",
        # properties 定义对象字段。
        "properties": {
            # command 是真正要执行的 shell 字符串。
            "command": {
                # 这个字段的类型是字符串。
                "type": "string",
                # 这里继续告诉模型 command 字段的意义。
                "description": "要执行的 shell 命令",
            },
        },
        # required 说明 command 必填。
        "required": ["command"],
    },
}

# read_file 工具用于读取文本文件。
READ_FILE_TOOL = {
    # 这是工具名。
    "name": "read_file",
    # 描述说明返回的是 UTF-8 文本。
    "description": "读取文件内容，并返回 UTF-8 文本。",
    # 定义这个工具的入参。
    "input_schema": {
        # 入参仍是对象。
        "type": "object",
        # path 和 limit 都定义在 properties 中。
        "properties": {
            # path 表示要读取的相对路径。
            "path": {
                # 路径字段是字符串。
                "type": "string",
                # 用文字说明它是相对路径。
                "description": "文件的相对路径",
            },
            # limit 允许调用方限制读取的最大行数。
            "limit": {
                # 这里是整数。
                "type": "integer",
                # 不传时默认读取全部。
                "description": "最多读取多少行（默认读取全部）",
            },
        },
        # 至少必须提供 path。
        "required": ["path"],
    },
}

# write_file 工具用于把文本写入文件。
WRITE_FILE_TOOL = {
    # 工具名固定为 write_file。
    "name": "write_file",
    # 说明它会在必要时自动创建父目录。
    "description": "把内容写入文件；如果父目录不存在，会自动创建。",
    # 继续定义入参结构。
    "input_schema": {
        # 入参整体仍然是对象。
        "type": "object",
        # 需要 path 和 content 两个字段。
        "properties": {
            # path 表示目标文件路径。
            "path": {
                # 路径本身是字符串。
                "type": "string",
                # 给模型一个易懂的字段解释。
                "description": "目标文件的相对路径",
            },
            # content 是要写入的内容。
            "content": {
                # 内容也是字符串。
                "type": "string",
                # 说明这里应传入完整文本。
                "description": "要写入文件的内容",
            },
        },
        # 这两个字段都是必填。
        "required": ["path", "content"],
    },
}

# edit_file 工具用于做“手术式”文本替换。
EDIT_FILE_TOOL = {
    # 工具名。
    "name": "edit_file",
    # 描述强调它只适合精确替换，而不是大面积重写。
    "description": "在文件中替换精确文本，适合做小范围、精确的修改。",
    # 定义 edit_file 的参数结构。
    "input_schema": {
        # 参数整体是对象。
        "type": "object",
        # 这里有 path、old_text、new_text 三个字段。
        "properties": {
            # path 指目标文件。
            "path": {
                # 路径字段类型是字符串。
                "type": "string",
                # 给模型说明这是相对路径。
                "description": "目标文件的相对路径",
            },
            # old_text 表示要被找到并替换掉的原始文本。
            "old_text": {
                # 它本身也是字符串。
                "type": "string",
                # 这里强调必须精确匹配。
                "description": "要查找的原始文本（必须完全匹配）",
            },
            # new_text 表示替换后的文本。
            "new_text": {
                # 同样是字符串。
                "type": "string",
                # 给出更明确的字段含义。
                "description": "用于替换的新文本",
            },
        },
        # 这三个字段都不能缺。
        "required": ["path", "old_text", "new_text"],
    },
}

# TodoWrite 工具常用于让模型维护一个结构化任务列表。
TODO_WRITE_TOOL = {
    # 注意这里的工具名是 TodoWrite。
    "name": "TodoWrite",
    # 描述它的用途是维护任务和进度。
    "description": "更新任务列表，用于规划任务和跟踪进度。",
    # 定义传参格式。
    "input_schema": {
        # 最外层还是对象。
        "type": "object",
        # 这个对象里最重要的是 items 字段。
        "properties": {
            # items 是一整个任务数组。
            "items": {
                # 它的类型是数组。
                "type": "array",
                # 描述强调这里应传完整任务列表，而不是增量。
                "description": "完整的任务列表",
                # 数组中的每一项又是一个对象。
                "items": {
                    # 每个任务项都是对象。
                    "type": "object",
                    # 任务对象内部再定义各字段。
                    "properties": {
                        # content 是任务描述。
                        "content": {
                            "type": "string",
                            "description": "任务描述",
                        },
                        # status 表示任务状态。
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed"],
                        },
                        # activeForm 用来写当前进行态，比如“Reading files”。
                        "activeForm": {
                            "type": "string",
                            "description": "当前进行态描述，例如 'Reading files'",
                        },
                    },
                    # 每条任务都必须有这三个字段。
                    "required": ["content", "status", "activeForm"],
                },
            },
        },
        # 最外层对象必须包含 items。
        "required": ["items"],
    },
}

# 这个字符串模板展示了如何动态生成 Task 工具定义。
# 它本身不是立即执行的代码，而是一段给你复制改造的示例文本。
TASK_TOOL_TEMPLATE = """
# 根据 agent 类型动态生成
TASK_TOOL = {
    "name": "Task",
    "description": f"为聚焦的子任务启动一个子 Agent。\\n\\nAgent 类型：\\n{get_agent_descriptions()}",
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": "简短任务名（3 到 5 个词）"},
            "prompt": {"type": "string", "description": "详细指令"},
            "agent_type": {"type": "string", "enum": list(AGENT_TYPES.keys())},
        },
        "required": ["description", "prompt", "agent_type"],
    },
}
"""


# =============================================================================
# 工具实现区
# =============================================================================

# 这个函数负责做路径安全检查。
def safe_path(p: str) -> Path:
    """
    安全检查：确保路径始终落在工作区内部。

    这样可以阻止诸如 `../../../etc/passwd` 这类路径逃逸攻击。
    """
    # `WORKDIR / p` 会先把工作目录和传入路径拼接起来。
    # 这里的 `/` 是 pathlib 的路径拼接语法，不是数学里的除法。
    # `.resolve()` 再把结果解析成规范绝对路径，
    # 这样像 `.`、`..`、软链接这类情况都会被真正展开。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 的意思是：
    # 检查这个最终真实路径是否仍然属于工作区目录。
    # 如果不属于，就说明路径已经逃出工作区，需要立刻拒绝。
    if not path.is_relative_to(WORKDIR):
        # 直接抛出异常，让调用方知道路径非法。
        raise ValueError(f"Path escapes workspace: {p}")
    # 安全路径通过检查后返回给调用方。
    return path


# 这个函数是真正执行 bash 命令的地方。
def run_bash(command: str) -> str:
    """
    执行 shell 命令，并做基本安全保护。

    这里包含几种安全措施：
    - 屏蔽明显危险的命令
    - 最长只执行 60 秒
    - 最多只返回 50KB 输出
    """
    # 先定义一个最简单的危险命令黑名单。
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    # 如果命令里包含黑名单片段，就直接拒绝。
    if any(item in command for item in dangerous):
        return "Error: Dangerous command blocked"

    # 真正执行命令时，用 try/except 防止整个程序被异常中断。
    try:
        # subprocess.run 会同步执行命令并等待结果。
        result = subprocess.run(
            # command 是要执行的命令字符串。
            command,
            # 让 shell 负责解析命令字符串。
            shell=True,
            # 把命令执行位置限制在工作区根目录。
            cwd=WORKDIR,
            # 捕获标准输出和标准错误。
            capture_output=True,
            # 自动把输出解码成文本。
            text=True,
            # 60 秒后自动超时。
            timeout=60,
        )
        # 把 stdout 和 stderr 拼成一个统一的结果。
        output = (result.stdout + result.stderr).strip()
        # 如果有输出，就截断到 50KB；没有输出则返回提示文本。
        return output[:50000] if output else "(no output)"
    # 单独处理超时异常，给出更明确的错误信息。
    except subprocess.TimeoutExpired:
        return "Error: Command timed out (60s)"
    # 其它异常统一转成字符串返回。
    except Exception as error:
        return f"Error: {error}"


# 这个函数负责读取文件内容。
def run_read_file(path: str, limit: int = None) -> str:
    """
    读取文件内容，并可选地限制最大行数。

    这里提供三个常用特性：
    - 安全路径解析
    - 可选的行数限制
    - 最终输出截断到 50KB
    """
    # 读取文件同样要用 try/except 做保护。
    try:
        # 先通过 safe_path 做安全校验，再读取全文。
        text = safe_path(path).read_text()
        # splitlines 可以把文本拆成按行组成的列表。
        lines = text.splitlines()

        # 如果传了 limit，而且 limit 小于总行数，就只保留前几行。
        if limit and limit < len(lines):
            # 截取前 limit 行。
            lines = lines[:limit]
            # 追加一行提示，说明后面还有多少行没有展示。
            lines.append(f"... ({len(text.splitlines()) - limit} more lines)")

        # 把行列表重新拼回字符串，并再做一次 50KB 截断。
        return "\n".join(lines)[:50000]
    # 任何异常都转换成错误字符串返回。
    except Exception as error:
        return f"Error: {error}"


# 这个函数负责把文本写入文件。
def run_write_file(path: str, content: str) -> str:
    """
    把内容写入文件；如果目录不存在，会自动创建。

    这里保留了三个重要特性：
    - 路径安全校验
    - 自动创建父目录
    - 返回写入字节数，方便确认
    """
    # 写文件时也继续做异常保护。
    try:
        # 先拿到经过安全检查后的完整路径。
        file_path = safe_path(path)
        # 确保父目录存在。
        file_path.parent.mkdir(parents=True, exist_ok=True)
        # 把传入内容写进文件。
        file_path.write_text(content)
        # 返回一条确认信息，告诉调用方写入成功。
        return f"Wrote {len(content)} bytes to {path}"
    # 如果写入失败，就把异常信息回传出去。
    except Exception as error:
        return f"Error: {error}"


# 这个函数负责做精确文本替换。
def run_edit_file(path: str, old_text: str, new_text: str) -> str:
    """
    在文件中替换精确文本，也就是“手术式编辑”。

    这里的设计重点是：
    - 用普通字符串匹配，而不是正则
    - 只替换第一次出现的位置，降低误伤风险
    - 如果没找到文本，就清楚地返回错误
    """
    # 编辑文件同样需要异常兜底。
    try:
        # 先拿到安全文件路径。
        file_path = safe_path(path)
        # 把原文件内容全部读出来。
        content = file_path.read_text()

        # 如果旧文本不存在，就直接返回错误，不做任何写入。
        if old_text not in content:
            return f"Error: Text not found in {path}"

        # 只把第一次出现的旧文本替换成新文本。
        new_content = content.replace(old_text, new_text, 1)
        # 把替换后的内容重新写回文件。
        file_path.write_text(new_content)
        # 返回成功提示。
        return f"Edited {path}"
    # 捕获所有异常并回传错误文本。
    except Exception as error:
        return f"Error: {error}"


# =============================================================================
# 分发器模式
# =============================================================================

# execute_tool 负责把“工具名”分发到对应的 Python 实现函数。
def execute_tool(name: str, args: dict) -> str:
    """
    把工具调用分发到具体实现。

    这种模式的好处是：以后加新工具时很顺手。
    基本只要做三件事：
    1. 往 TOOLS 列表里加定义
    2. 新写一个实现函数
    3. 在这里补一条分发规则
    """
    # 如果请求的是 bash，就调用 run_bash。
    if name == "bash":
        return run_bash(args["command"])
    # 如果请求的是 read_file，就调用 run_read_file。
    if name == "read_file":
        return run_read_file(args["path"], args.get("limit"))
    # 如果请求的是 write_file，就调用 run_write_file。
    if name == "write_file":
        return run_write_file(args["path"], args["content"])
    # 如果请求的是 edit_file，就调用 run_edit_file。
    if name == "edit_file":
        return run_edit_file(args["path"], args["old_text"], args["new_text"])
    # 这里预留位置，方便后续继续扩展更多工具。
    return f"Unknown tool: {name}"
