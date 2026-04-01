#!/usr/bin/env python3
# 运行骨架：按需加载知识，只在模型需要时注入领域技能。
"""
s05_skill_loading.py - 技能加载

这里采用两层技能注入，避免把系统提示词塞得过于臃肿：

    Layer 1 (cheap): skill names in system prompt (~100 tokens/skill)
    Layer 2 (on demand): full skill body in tool_result

    skills/
      pdf/
        SKILL.md          <-- frontmatter (name, description) + body
      code-review/
        SKILL.md

    System prompt:
    +--------------------------------------+
    | You are a coding agent.              |
    | Skills available:                    |
    |   - pdf: Process PDF files...        |  <-- Layer 1: metadata only
    |   - code-review: Review code...      |
    +--------------------------------------+

    When model calls load_skill("pdf"):
    +--------------------------------------+
    | tool_result:                         |
    | <skill>                              |
    |   Full PDF processing instructions   |  <-- Layer 2: full body
    |   Step 1: ...                        |
    |   Step 2: ...                        |
    | </skill>                             |
    +--------------------------------------+

关键点："不要把所有知识都塞进 system prompt，需要时再加载。"

如果你是初学者，可以把这个文件理解成“知识的懒加载”。

问题是这样的：

- 如果把所有技能全文都放进 system prompt，会非常占 token
- 但如果完全不告诉模型有哪些技能，模型又不知道自己能加载什么

所以这里把技能拆成两层：

1. 第一层只告诉模型“有哪些技能”
2. 第二层等模型真的需要时，再把某个技能的完整正文读出来

这和编程里的“按需加载模块”是同一个思路：
先给目录，再按需加载具体内容。
"""

import os
import re
import subprocess
import yaml
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示：如果外部环境里已经存在同名变量，
# 这里依然会用 .env 文件中的值把它覆盖掉。
# 这样做的目的，是让当前项目更稳定地使用本地 .env 里的配置。
load_dotenv(override=True)

# 环境初始化逻辑与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是当前 Python 进程的环境变量映射。
    # pop("ANTHROPIC_AUTH_TOKEN", None) 表示：
    # 有这个环境变量就删掉，没有就返回 None，并继续往下执行。
    # 这里用它来清理默认认证 token，避免和自定义网关配置冲突。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# 默认约定所有技能都放在项目里的 skills/ 目录下。
SKILLS_DIR = WORKDIR / "skills"


# -- SkillLoader：扫描 skills/<name>/SKILL.md，并解析 YAML frontmatter --
class SkillLoader:
    """负责扫描技能目录，并提供技能简介与完整正文。"""
    def __init__(self, skills_dir: Path):
        """初始化技能目录并预加载全部技能索引。"""
        self.skills_dir = skills_dir
        self.skills = {}
        self._load_all()
    def _load_all(self):
        """
        递归扫描技能目录，把元数据和正文缓存到内存。

        这里约定每个技能以 `SKILL.md` 为入口文件。
        """
        if not self.skills_dir.exists():
            return
        for f in sorted(self.skills_dir.rglob("SKILL.md")):
            # 每个技能文件既可能有 frontmatter，也可能没有。
            text = f.read_text()
            meta, body = self._parse_frontmatter(text)
            name = meta.get("name", f.parent.name)
            self.skills[name] = {"meta": meta, "body": body, "path": str(f)}
    def _parse_frontmatter(self, text: str) -> tuple:
        """
        解析由 --- 包裹的 YAML frontmatter。

        frontmatter 一般放技能名称、描述、标签等简短元数据；
        正文部分则保留完整操作说明。
        """
        match = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
        if not match:
            return {}, text
        try:
            meta = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            meta = {}
        return meta, match.group(2).strip()
    def get_descriptions(self) -> str:
        """
        第一层注入：返回适合放进系统提示词的简短描述。

        这里尽量只返回低成本摘要，而不是技能全文。
        """
        if not self.skills:
            return "(no skills available)"
        lines = []
        for name, skill in self.skills.items():
            desc = skill["meta"].get("description", "No description")
            tags = skill["meta"].get("tags", "")
            line = f"  - {name}: {desc}"
            if tags:
                line += f" [{tags}]"
            # 这里向文本行列表中追加一项。
            lines.append(line)
        return "\n".join(lines)
    def get_content(self, name: str) -> str:
        """
        第二层注入：返回指定技能的完整正文。

        这一步才是真正把详细知识喂给模型。
        """
        skill = self.skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'. Available: {', '.join(self.skills.keys())}"
        return f"<skill name=\"{name}\">\n{skill['body']}\n</skill>"
SKILL_LOADER = SkillLoader(SKILLS_DIR)

# 第一层：只把技能元数据注入系统提示词，控制 token 成本。
# 这意味着模型一开始只知道“有哪些技能”，但并不知道每个技能全文。
SYSTEM = f"""You are a coding agent at {WORKDIR}.
Use load_skill to access specialized knowledge before tackling unfamiliar topics.

Skills available:
{SKILL_LOADER.get_descriptions()}"""


# -- 工具实现 --
def safe_path(p: str) -> Path:
    """确保文件路径不会逃逸出工作区。"""
    # `WORKDIR / p` 会先把工作目录和传入路径合成一个 Path。
    # 这里的 `/` 只是 pathlib 的便捷拼接语法。
    # `.resolve()` 再把这个路径解析成规范绝对路径，
    # 这样我们检查的是“真正落点”，而不是表面字符串。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 用来确认：
    # 最终解析后的路径是否依然在工作区目录内部。
    # 如果不在，就说明用户构造了越界路径。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """执行 shell 命令，并拦截危险命令。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
def run_read(path: str, limit: int = None) -> str:
    """读取文件内容，并在需要时按行截断。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """向工作区写入文件内容。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """按精确旧文本执行一次替换。"""
    try:
        fp = safe_path(path)
        content = fp.read_text()
        if old_text not in content:
            return f"Error: Text not found in {path}"
        fp.write_text(content.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"
TOOL_HANDLERS = {
    # 和前几节相比，这里新增的关键工具只有 load_skill。
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "load_skill": lambda **kw: SKILL_LOADER.get_content(kw["name"]),
}
TOOLS = [
    # 模型真正能看到的工具菜单。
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
    {"name": "load_skill", "description": "Load specialized knowledge by name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string", "description": "Skill name to load"}}, "required": ["name"]}},
]
def agent_loop(messages: list):
    """
    执行支持技能按需加载的 Agent 循环。

    主循环本身依旧简单：
    关键变化只是模型多了一个 `load_skill` 入口，
    可以在不污染 system prompt 的前提下临时读入专门知识。
    """
    # 在条件成立时持续执行当前循环。
    while True:
        # 这里把模型本轮返回的结果保存到 response 中。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return
        # 这里准备一个空列表，用来收集本轮工具执行结果。
        results = []
        for block in response.content:
            if block.type == "tool_use":
                # 根据模型请求的工具名进行分发。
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
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # history 保存会话历史；
    # 技能内容并不直接写在 history 里，而是在需要时通过 load_skill 注入。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms05 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都作为退出命令。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 将用户问题加入历史，再交给主循环决定是否加载技能。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 只打印 assistant 的文本块，不直接打印工具调用结构。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 额外空行用于分隔轮次。
        # 这里把结果打印到终端。
        print()
