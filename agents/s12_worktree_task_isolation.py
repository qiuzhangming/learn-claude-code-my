#!/usr/bin/env python3
# 运行骨架：目录级隔离，让并行任务尽量互不碰撞。
"""
s12_worktree_task_isolation.py - Worktree 与任务隔离

这里把并行执行拆成两层：
任务板负责控制面，worktree 负责执行面。

    .tasks/task_12.json
      {
        "id": 12,
        "subject": "Implement auth refactor",
        "status": "in_progress",
        "worktree": "auth-refactor"
      }

    .worktrees/index.json
      {
        "worktrees": [
          {
            "name": "auth-refactor",
            "path": ".../.worktrees/auth-refactor",
            "branch": "wt/auth-refactor",
            "task_id": 12,
            "status": "active"
          }
        ]
      }

关键点："按目录隔离执行，按任务 ID 协调状态。"

如果你是初学者，可以把这个文件理解成：
"同一个项目里并行改多个任务时，最好让它们跑在不同目录。"

为什么需要 worktree？

- 如果多个任务都在同一个工作目录里改代码，很容易互相覆盖
- 如果每个任务有自己的独立目录，冲突会少很多

所以这里把系统拆成两层：

- 任务板：记录任务是什么、谁在做、绑定了哪个 worktree
- worktree 管理器：真的去创建目录、运行命令、清理目录

这比前几节更接近真实工程里的并行开发流程。
"""

# 这里导入 json，供后面代码使用。
import json
# 这里导入 os，供后面代码使用。
import os
# 这里导入 re，供后面代码使用。
import re
# 这里导入 subprocess，供后面代码使用。
import subprocess
# 这里导入 time，供后面代码使用。
import time
from pathlib import Path
from anthropic import Anthropic
from dotenv import load_dotenv

# 从 .env 文件加载环境变量。
# override=True 表示当前进程已有的同名环境变量会被 .env 文件里的值替换。
# 可以把它理解成：这份示例运行时，优先听当前项目目录中 .env 的配置。
load_dotenv(override=True)

# 环境初始化与前几节保持一致。
if os.getenv("ANTHROPIC_BASE_URL"):
    # os.environ 是环境变量字典。
    # 这里用 pop 删除 ANTHROPIC_AUTH_TOKEN：
    # 有这个变量就删掉，没有就返回 None，不会因为缺失而报错。
    # 第二个参数 None 的作用，就是告诉 pop“没找到时别报错，直接返回 None”。
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]
def detect_repo_root(cwd: Path) -> Path | None:
    """如果当前目录位于 Git 仓库中，则返回仓库根目录，否则返回 None。"""
    try:
        r = subprocess.run(
            # 这一行继续补当前列表、字典或调用参数。
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            return None
        root = Path(r.stdout.strip())
        return root if root.exists() else None
    except Exception:
        return None
REPO_ROOT = detect_repo_root(WORKDIR) or WORKDIR

# 这份 system prompt 是本章方法论的文字版说明：
# 多任务或高风险改动时，不要把所有操作都混在同一个工作树里，
# 而要优先创建 task、分配独立 worktree lane，并在收尾时显式 keep/remove。
# 如果当前目录不在 Git 仓库里，就退化为当前目录；
# 这样代码仍能跑，只是 worktree 相关工具会报告不可用。
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. "
    "Use task + worktree tools for multi-task work. "
    "For parallel or risky changes: create tasks, allocate worktree lanes, "
    "run commands in those lanes, then choose keep/remove for closeout. "
    "Use worktree_events when you need lifecycle visibility."
)


# -- EventBus：追加写事件日志，用于观察生命周期 --
class EventBus:
    """负责记录任务与 worktree 的生命周期事件。"""
    def __init__(self, event_log_path: Path):
        """初始化事件日志文件。"""
        self.path = event_log_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("")
    def emit(
        self,
        event: str,
        task: dict | None = None,
        worktree: dict | None = None,
        error: str | None = None,
    ):
        """
        追加记录一条任务或 worktree 生命周期事件。

        这里的事件日志主要是给“观察”和“回溯”服务的，
        不是核心业务状态本身。
        """
        payload = {
            "event": event,
            "ts": time.time(),
            "task": task or {},
            "worktree": worktree or {},
        }
        if error:
            payload["error"] = error
        # 在上下文管理器中执行下面的代码。
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")
    def list_recent(self, limit: int = 20) -> str:
        """返回最近若干条事件，供模型回看生命周期轨迹。"""
        n = max(1, min(int(limit or 20), 200))
        lines = self.path.read_text(encoding="utf-8").splitlines()
        recent = lines[-n:]
        items = []
        for line in recent:
            try:
                # 这里向当前列表中追加一项。
                items.append(json.loads(line))
            except Exception:
                # 这里向当前列表中追加一项。
                items.append({"event": "parse_error", "raw": line})
        return json.dumps(items, indent=2)


# -- TaskManager：支持 worktree 绑定的持久化任务板 --
class TaskManager:
    """维护可绑定 worktree 的任务板。"""
    def __init__(self, tasks_dir: Path):
        """初始化任务目录，并计算下一个任务 ID。"""
        self.dir = tasks_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._next_id = self._max_id() + 1
    def _max_id(self) -> int:
        """扫描任务文件，找出最大任务编号。"""
        ids = []
        for f in self.dir.glob("task_*.json"):
            try:
                ids.append(int(f.stem.split("_")[1]))
            except Exception:
                pass
        return max(ids) if ids else 0
    def _path(self, task_id: int) -> Path:
        """返回某个任务 ID 对应的文件路径。"""
        return self.dir / f"task_{task_id}.json"
    def _load(self, task_id: int) -> dict:
        """读取单个任务。"""
        path = self._path(task_id)
        if not path.exists():
            raise ValueError(f"Task {task_id} not found")
        return json.loads(path.read_text())
    def _save(self, task: dict):
        """把任务写回磁盘。"""
        self._path(task["id"]).write_text(json.dumps(task, indent=2))
    def create(self, subject: str, description: str = "") -> str:
        """创建新任务。"""
        task = {
            "id": self._next_id,
            "subject": subject,
            "description": description,
            "status": "pending",
            "owner": "",
            "worktree": "",
            "blockedBy": [],
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        self._save(task)
        self._next_id += 1
        return json.dumps(task, indent=2)
    def get(self, task_id: int) -> str:
        """读取并返回指定任务详情。"""
        return json.dumps(self._load(task_id), indent=2)
    def exists(self, task_id: int) -> bool:
        """判断某个任务是否存在。"""
        return self._path(task_id).exists()
    def update(self, task_id: int, status: str = None, owner: str = None) -> str:
        """更新任务状态或 owner。"""
        task = self._load(task_id)
        if status:
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Invalid status: {status}")
            task["status"] = status
        if owner is not None:
            task["owner"] = owner
        task["updated_at"] = time.time()
        self._save(task)
        return json.dumps(task, indent=2)
    def bind_worktree(self, task_id: int, worktree: str, owner: str = "") -> str:
        """
        把任务绑定到某个 worktree，并在需要时推进状态。

        这一步表示：
        “这个任务现在有了自己的执行目录。”
        """
        task = self._load(task_id)
        task["worktree"] = worktree
        if owner:
            task["owner"] = owner
        if task["status"] == "pending":
            task["status"] = "in_progress"
        task["updated_at"] = time.time()
        self._save(task)
        return json.dumps(task, indent=2)
    def unbind_worktree(self, task_id: int) -> str:
        """解除任务与 worktree 的绑定。"""
        task = self._load(task_id)
        task["worktree"] = ""
        task["updated_at"] = time.time()
        self._save(task)
        return json.dumps(task, indent=2)
    def list_all(self) -> str:
        """输出任务板摘要，包含 owner 和 worktree 信息。"""
        tasks = []
        for f in sorted(self.dir.glob("task_*.json")):
            tasks.append(json.loads(f.read_text()))
        if not tasks:
            return "No tasks."
        lines = []
        for t in tasks:
            marker = {
                "pending": "[ ]",
                "in_progress": "[>]",
                "completed": "[x]",
            }.get(t["status"], "[?]")
            owner = f" owner={t['owner']}" if t.get("owner") else ""
            wt = f" wt={t['worktree']}" if t.get("worktree") else ""
            # 这里向文本行列表中追加一项。
            lines.append(f"{marker} #{t['id']}: {t['subject']}{owner}{wt}")
        return "\n".join(lines)
TASKS = TaskManager(REPO_ROOT / ".tasks")
EVENTS = EventBus(REPO_ROOT / ".worktrees" / "events.jsonl")


# -- WorktreeManager：创建/列出/执行/移除 worktree，并维护生命周期索引 --
class WorktreeManager:
    """封装 git worktree 的生命周期管理与任务联动。"""
    def __init__(self, repo_root: Path, tasks: TaskManager, events: EventBus):
        """初始化 worktree 根目录、索引文件和 Git 可用性状态。"""
        self.repo_root = repo_root
        self.tasks = tasks
        self.events = events
        self.dir = repo_root / ".worktrees"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"
        if not self.index_path.exists():
            self.index_path.write_text(json.dumps({"worktrees": []}, indent=2))
        self.git_available = self._is_git_repo()
    def _is_git_repo(self) -> bool:
        """检测 repo_root 是否位于 Git 工作树内部。"""
        try:
            r = subprocess.run(
                # 这一行继续补当前列表、字典或调用参数。
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return r.returncode == 0
        except Exception:
            return False
    def _run_git(self, args: list[str]) -> str:
        """
        统一执行 git 命令，并把错误提升为异常。

        这样上层逻辑就不用每次都手动检查 returncode。
        """
        if not self.git_available:
            raise RuntimeError("Not in a git repository. worktree tools require git.")
        r = subprocess.run(
            # 这一行继续补当前列表、字典或调用参数。
            ["git", *args],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if r.returncode != 0:
            msg = (r.stdout + r.stderr).strip()
            raise RuntimeError(msg or f"git {' '.join(args)} failed")
        return (r.stdout + r.stderr).strip() or "(no output)"
    def _load_index(self) -> dict:
        """读取 worktree 索引文件。"""
        return json.loads(self.index_path.read_text())
    def _save_index(self, data: dict):
        """保存 worktree 索引文件。"""
        self.index_path.write_text(json.dumps(data, indent=2))
    def _find(self, name: str) -> dict | None:
        """按名称查找某个 worktree 条目。"""
        idx = self._load_index()
        for wt in idx.get("worktrees", []):
            if wt.get("name") == name:
                return wt
        return None
    def _validate_name(self, name: str):
        """校验 worktree 名称格式，避免非法目录名或分支名。"""
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", name or ""):
            raise ValueError(
                "Invalid worktree name. Use 1-40 chars: letters, numbers, ., _, -"
            )
    def create(self, name: str, task_id: int = None, base_ref: str = "HEAD") -> str:
        """
        创建一个新的 git worktree，并在需要时绑定到任务。

        这是本文件最核心的入口之一：
        它会同时更新 Git worktree、索引文件、任务板和事件日志。
        """
        self._validate_name(name)
        if self._find(name):
            raise ValueError(f"Worktree '{name}' already exists in index")
        if task_id is not None and not self.tasks.exists(task_id):
            raise ValueError(f"Task {task_id} not found")
        path = self.dir / name
        branch = f"wt/{name}"
        self.events.emit(
            "worktree.create.before",
            task={"id": task_id} if task_id is not None else {},
            worktree={"name": name, "base_ref": base_ref},
        )
        try:
            self._run_git(["worktree", "add", "-b", branch, str(path), base_ref])
            entry = {
                "name": name,
                "path": str(path),
                "branch": branch,
                "task_id": task_id,
                "status": "active",
                "created_at": time.time(),
            }
            idx = self._load_index()
            idx["worktrees"].append(entry)
            self._save_index(idx)
            if task_id is not None:
                self.tasks.bind_worktree(task_id, name)
            self.events.emit(
                "worktree.create.after",
                task={"id": task_id} if task_id is not None else {},
                worktree={
                    "name": name,
                    "path": str(path),
                    "branch": branch,
                    "status": "active",
                },
            )
            return json.dumps(entry, indent=2)
        except Exception as e:
            self.events.emit(
                "worktree.create.failed",
                task={"id": task_id} if task_id is not None else {},
                worktree={"name": name, "base_ref": base_ref},
                error=str(e),
            )
            raise
    def list_all(self) -> str:
        """列出索引中记录的所有 worktree。"""
        idx = self._load_index()
        wts = idx.get("worktrees", [])
        if not wts:
            return "No worktrees in index."
        lines = []
        for wt in wts:
            suffix = f" task={wt['task_id']}" if wt.get("task_id") else ""
            # 这里向文本行列表中追加一项。
            lines.append(
                f"[{wt.get('status', 'unknown')}] {wt['name']} -> "
                f"{wt['path']} ({wt.get('branch', '-')}){suffix}"
            )
        return "\n".join(lines)
    def status(self, name: str) -> str:
        """查看指定 worktree 当前的 git 状态。"""
        wt = self._find(name)
        if not wt:
            return f"Error: Unknown worktree '{name}'"
        path = Path(wt["path"])
        if not path.exists():
            return f"Error: Worktree path missing: {path}"
        r = subprocess.run(
            # 这一行继续补当前列表、字典或调用参数。
            ["git", "status", "--short", "--branch"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=60,
        )
        text = (r.stdout + r.stderr).strip()
        return text or "Clean worktree"
    def run(self, name: str, command: str) -> str:
        """在指定 worktree 目录中执行 shell 命令。"""
        dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
        if any(d in command for d in dangerous):
            return "Error: Dangerous command blocked"
        wt = self._find(name)
        if not wt:
            return f"Error: Unknown worktree '{name}'"
        path = Path(wt["path"])
        if not path.exists():
            return f"Error: Worktree path missing: {path}"
        try:
            r = subprocess.run(
                command,
                shell=True,
                cwd=path,
                capture_output=True,
                text=True,
                timeout=300,
            )
            out = (r.stdout + r.stderr).strip()
            return out[:50000] if out else "(no output)"
        except subprocess.TimeoutExpired:
            return "Error: Timeout (300s)"
    def remove(self, name: str, force: bool = False, complete_task: bool = False) -> str:
        """
        移除 worktree，并可选地把绑定任务标记为完成。

        这一步相当于一个任务执行目录的“收尾动作”。
        """
        wt = self._find(name)
        if not wt:
            return f"Error: Unknown worktree '{name}'"
        self.events.emit(
            "worktree.remove.before",
            task={"id": wt.get("task_id")} if wt.get("task_id") is not None else {},
            worktree={"name": name, "path": wt.get("path")},
        )
        try:
            args = ["worktree", "remove"]
            if force:
                args.append("--force")
            args.append(wt["path"])
            self._run_git(args)
            if complete_task and wt.get("task_id") is not None:
                task_id = wt["task_id"]
                before = json.loads(self.tasks.get(task_id))
                self.tasks.update(task_id, status="completed")
                self.tasks.unbind_worktree(task_id)
                self.events.emit(
                    "task.completed",
                    task={
                        "id": task_id,
                        "subject": before.get("subject", ""),
                        "status": "completed",
                    },
                    worktree={"name": name},
                )
            idx = self._load_index()
            for item in idx.get("worktrees", []):
                if item.get("name") == name:
                    item["status"] = "removed"
                    item["removed_at"] = time.time()
            self._save_index(idx)
            self.events.emit(
                "worktree.remove.after",
                task={"id": wt.get("task_id")} if wt.get("task_id") is not None else {},
                worktree={"name": name, "path": wt.get("path"), "status": "removed"},
            )
            return f"Removed worktree '{name}'"
        except Exception as e:
            self.events.emit(
                "worktree.remove.failed",
                task={"id": wt.get("task_id")} if wt.get("task_id") is not None else {},
                worktree={"name": name, "path": wt.get("path")},
                error=str(e),
            )
            raise
    def keep(self, name: str) -> str:
        """把 worktree 标记为保留状态，而不是直接移除。"""
        wt = self._find(name)
        if not wt:
            return f"Error: Unknown worktree '{name}'"
        idx = self._load_index()
        kept = None
        for item in idx.get("worktrees", []):
            if item.get("name") == name:
                item["status"] = "kept"
                item["kept_at"] = time.time()
                kept = item
        self._save_index(idx)
        self.events.emit(
            "worktree.keep",
            task={"id": wt.get("task_id")} if wt.get("task_id") is not None else {},
            worktree={
                "name": name,
                "path": wt.get("path"),
                "status": "kept",
            },
        )
        return json.dumps(kept, indent=2) if kept else f"Error: Unknown worktree '{name}'"
WORKTREES = WorktreeManager(REPO_ROOT, TASKS, EVENTS)


# -- 基础工具（保持最小集合，风格与前几节一致） --
def safe_path(p: str) -> Path:
    """把路径限制在当前工作区内。"""
    # `WORKDIR / p` 先把工作目录和输入路径拼接起来。
    # 这里的 `/` 是 pathlib 提供的路径拼接写法。
    # `.resolve()` 再把它解析成最终绝对路径，
    # 让像 `..` 这样的跳目录片段都被真正展开。
    path = (WORKDIR / p).resolve()
    # `path.is_relative_to(WORKDIR)` 用来检查：
    # 这个最终真实路径是否还在当前工作区目录之内。
    # 如果已经不在，就说明用户想访问工作区外的内容。
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path
def run_bash(command: str) -> str:
    """在当前工作区同步执行 shell 命令。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        r = subprocess.run(
            command,
            shell=True,
            cwd=WORKDIR,
            capture_output=True,
            text=True,
            timeout=120,
        )
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
def run_read(path: str, limit: int = None) -> str:
    """读取文件内容，可选按行截断。"""
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"
def run_write(path: str, content: str) -> str:
    """向工作区文件写入内容。"""
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes"
    except Exception as e:
        return f"Error: {e}"
def run_edit(path: str, old_text: str, new_text: str) -> str:
    """按旧文本做一次精确替换。"""
    try:
        fp = safe_path(path)
        c = fp.read_text()
        if old_text not in c:
            return f"Error: Text not found in {path}"
        fp.write_text(c.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"
TOOL_HANDLERS = {
    # 这里既有基础文件工具，也有任务板工具和 worktree 生命周期工具。
    "bash": lambda **kw: run_bash(kw["command"]),
    "read_file": lambda **kw: run_read(kw["path"], kw.get("limit")),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file": lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "task_create": lambda **kw: TASKS.create(kw["subject"], kw.get("description", "")),
    "task_list": lambda **kw: TASKS.list_all(),
    "task_get": lambda **kw: TASKS.get(kw["task_id"]),
    "task_update": lambda **kw: TASKS.update(kw["task_id"], kw.get("status"), kw.get("owner")),
    "task_bind_worktree": lambda **kw: TASKS.bind_worktree(kw["task_id"], kw["worktree"], kw.get("owner", "")),
    "worktree_create": lambda **kw: WORKTREES.create(kw["name"], kw.get("task_id"), kw.get("base_ref", "HEAD")),
    "worktree_list": lambda **kw: WORKTREES.list_all(),
    "worktree_status": lambda **kw: WORKTREES.status(kw["name"]),
    "worktree_run": lambda **kw: WORKTREES.run(kw["name"], kw["command"]),
    "worktree_keep": lambda **kw: WORKTREES.keep(kw["name"]),
    "worktree_remove": lambda **kw: WORKTREES.remove(kw["name"], kw.get("force", False), kw.get("complete_task", False)),
    "worktree_events": lambda **kw: EVENTS.list_recent(kw.get("limit", 20)),
}
TOOLS = [
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "bash",
        "description": "Run a shell command in the current workspace (blocking).",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "read_file",
        "description": "Read file contents.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "write_file",
        "description": "Write content to file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "edit_file",
        "description": "Replace exact text in file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "task_create",
        "description": "Create a new task on the shared task board.",
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["subject"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "task_list",
        "description": "List all tasks with status, owner, and worktree binding.",
        "input_schema": {"type": "object", "properties": {}},
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "task_get",
        "description": "Get task details by ID.",
        "input_schema": {
            "type": "object",
            "properties": {"task_id": {"type": "integer"}},
            "required": ["task_id"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "task_update",
        "description": "Update task status or owner.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "status": {
                    "type": "string",
                    "enum": ["pending", "in_progress", "completed"],
                },
                "owner": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "task_bind_worktree",
        "description": "Bind a task to a worktree name.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "worktree": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["task_id", "worktree"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_create",
        "description": "Create a git worktree and optionally bind it to a task.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "task_id": {"type": "integer"},
                "base_ref": {"type": "string"},
            },
            "required": ["name"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_list",
        "description": "List worktrees tracked in .worktrees/index.json.",
        "input_schema": {"type": "object", "properties": {}},
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_status",
        "description": "Show git status for one worktree.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_run",
        "description": "Run a shell command in a named worktree directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "command": {"type": "string"},
            },
            "required": ["name", "command"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_remove",
        "description": "Remove a worktree and optionally mark its bound task completed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "force": {"type": "boolean"},
                "complete_task": {"type": "boolean"},
            },
            "required": ["name"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_keep",
        "description": "Mark a worktree as kept in lifecycle state without removing it.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    # 这一行继续补当前列表、字典或调用参数。
    {
        "name": "worktree_events",
        "description": "List recent worktree/task lifecycle events from .worktrees/events.jsonl.",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
    },
]
def agent_loop(messages: list):
    """执行支持任务板与 worktree 工具的 Agent 循环。"""
    # 在条件成立时持续执行当前循环。
    while True:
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
                results.append(
                    # 这一行继续补当前列表、字典或调用参数。
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": str(output),
                    }
                )
        # 这里把新的内容追加到消息历史中。
        messages.append({"role": "user", "content": results})
if __name__ == "__main__":
    # 程序启动时先告诉你 s12 认为的仓库根目录是什么。
    # 这里把结果打印到终端。
    print(f"Repo root for s12: {REPO_ROOT}")
    if not WORKTREES.git_available:
        # 如果当前不在 Git 仓库里，提前给出提醒，
        # 避免你后面调用 worktree_* 工具时一头雾水。
        # 这里把结果打印到终端。
        print("Note: Not in a git repo. worktree_* tools will return errors.")

    # history 保存 lead Agent 与用户之间的对话历史。
    # 这里准备会话历史列表，用来保存多轮上下文。
    history = []
    # 在条件成立时持续执行当前循环。
    while True:
        try:
            # 读取用户输入。
            # 这里把用户刚输入的内容保存到 query 中。
            query = input("\033[36ms12 >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C 时退出。
            # 这里跳出当前循环。
            break
        # 空输入、q、exit 都视为结束 REPL。
        if query.strip().lower() in ("q", "exit", ""):
            # 这里跳出当前循环。
            break

        # 普通输入加入历史，再交给带 worktree 能力的主循环处理。
        # 这里把用户输入追加到会话历史中。
        history.append({"role": "user", "content": query})
        agent_loop(history)

        # 最终只打印 assistant 回复中的文本块。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    # 这里把结果打印到终端。
                    print(block.text)
        # 空行用于分隔轮次。
        # 这里把结果打印到终端。
        print()
