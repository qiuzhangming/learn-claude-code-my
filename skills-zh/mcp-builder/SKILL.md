---
name: mcp-builder
description: 构建 MCP（Model Context Protocol）服务器，为 Claude 提供新的能力。适用于用户希望创建 MCP 服务器、给 Claude 添加工具或集成外部服务的场景。
---

# MCP 服务器构建技能

你现在具备构建 MCP（Model Context Protocol）服务器的能力。MCP 让 Claude 可以通过标准化协议与外部服务交互。

## 什么是 MCP？

MCP 服务器可以暴露三类能力：
- **Tools**：Claude 可以调用的函数，类似 API 接口
- **Resources**：Claude 可以读取的数据，类似文件或数据库记录
- **Prompts**：预先构建好的提示词模板

## 快速开始：Python MCP 服务器

### 1. 项目初始化

```bash
# 创建项目
mkdir my-mcp-server && cd my-mcp-server
python3 -m venv venv && source venv/bin/activate

# 安装 MCP SDK
pip install mcp
```

### 2. 基础服务器模板

```python
#!/usr/bin/env python3
"""my_server.py - 一个简单的 MCP 服务器"""

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

# 创建服务器实例
server = Server("my-server")

# 定义一个工具
@server.tool()
async def hello(name: str) -> str:
    """向某个人问好。

    Args:
        name: 要问候的名字
    """
    return f"Hello, {name}!"

@server.tool()
async def add_numbers(a: int, b: int) -> str:
    """把两个数字相加。

    Args:
        a: 第一个数字
        b: 第二个数字
    """
    return str(a + b)

# 启动服务器
async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
```

### 3. 向 Claude 注册

把下面内容加到 `~/.claude/mcp.json`：

```json
{
  "mcpServers": {
    "my-server": {
      "command": "python3",
      "args": ["/path/to/my_server.py"]
    }
  }
}
```

## TypeScript MCP 服务器

### 1. 初始化

```bash
mkdir my-mcp-server && cd my-mcp-server
npm init -y
npm install @modelcontextprotocol/sdk
```

### 2. 模板

```typescript
// src/index.ts
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";

const server = new Server({
  name: "my-server",
  version: "1.0.0",
});

// 定义工具
server.setRequestHandler("tools/list", async () => ({
  tools: [
    {
      name: "hello",
      description: "向某个人问好",
      inputSchema: {
        type: "object",
        properties: {
          name: { type: "string", description: "要问候的名字" },
        },
        required: ["name"],
      },
    },
  ],
}));

server.setRequestHandler("tools/call", async (request) => {
  if (request.params.name === "hello") {
    const name = request.params.arguments.name;
    return { content: [{ type: "text", text: `Hello, ${name}!` }] };
  }
  throw new Error("Unknown tool");
});

// 启动服务器
const transport = new StdioServerTransport();
server.connect(transport);
```

## 进阶模式

### 集成外部 API

```python
import httpx
from mcp.server import Server

server = Server("weather-server")

@server.tool()
async def get_weather(city: str) -> str:
    """获取某个城市的当前天气。"""
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"https://api.weatherapi.com/v1/current.json",
            params={"key": "YOUR_API_KEY", "q": city}
        )
        data = resp.json()
        return f"{city}: {data['current']['temp_c']}C, {data['current']['condition']['text']}"
```

### 数据库访问

```python
import sqlite3
from mcp.server import Server

server = Server("db-server")

@server.tool()
async def query_db(sql: str) -> str:
    """执行只读 SQL 查询。"""
    if not sql.strip().upper().startswith("SELECT"):
        return "Error: Only SELECT queries allowed"

    conn = sqlite3.connect("data.db")
    cursor = conn.execute(sql)
    rows = cursor.fetchall()
    conn.close()
    return str(rows)
```

### Resources（只读数据）

```python
@server.resource("config://settings")
async def get_settings() -> str:
    """应用配置。"""
    return open("settings.json").read()

@server.resource("file://{path}")
async def read_file(path: str) -> str:
    """读取工作区中的文件。"""
    return open(path).read()
```

## 测试

```bash
# 使用 MCP Inspector 测试
npx @anthropics/mcp-inspector python3 my_server.py

# 或者直接发送测试消息
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 my_server.py
```

## 最佳实践

1. **工具描述要清楚**：Claude 依赖这些描述来决定何时调用工具
2. **做好输入校验**：始终校验并清洗输入
3. **错误处理要明确**：返回有意义的错误信息
4. **默认优先异步**：涉及 I/O 时优先用 `async/await`
5. **注意安全性**：没有鉴权时不要暴露敏感操作
6. **尽量幂等**：工具最好可以安全重试
