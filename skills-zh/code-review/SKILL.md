---
name: code-review
description: 进行全面的代码审查，覆盖安全性、性能和可维护性分析。适用于用户要求审查代码、排查 bug 或审计代码库的场景。
---

# 代码审查技能

你现在具备进行系统化代码审查的能力。请按下面这套结构化方法执行：

## 审查清单

### 1. 安全性（最高优先级）

检查以下问题：
- [ ] **注入漏洞**：SQL 注入、命令注入、XSS、模板注入
- [ ] **认证问题**：硬编码凭据、弱认证方案
- [ ] **授权缺陷**：缺失访问控制、IDOR
- [ ] **数据暴露**：日志或错误信息中泄露敏感数据
- [ ] **密码学问题**：算法过弱、密钥管理不当
- [ ] **依赖风险**：已知漏洞依赖（使用 `npm audit`、`pip-audit` 检查）

```bash
# 快速安全扫描
npm audit                    # Node.js
pip-audit                    # Python
cargo audit                  # Rust
grep -r "password\|secret\|api_key" --include="*.py" --include="*.js"
```

### 2. 正确性

检查以下问题：
- [ ] **逻辑错误**：下标偏移一位、空值处理、边界情况
- [ ] **竞态条件**：并发访问缺少同步
- [ ] **资源泄漏**：文件、连接、内存未正确释放
- [ ] **错误处理**：异常被吞掉、缺少错误分支
- [ ] **类型安全**：隐式类型转换、滥用 `any`

### 3. 性能

检查以下问题：
- [ ] **N+1 查询**：循环中触发数据库调用
- [ ] **内存问题**：大对象分配、引用未释放
- [ ] **阻塞操作**：异步代码里执行同步 I/O
- [ ] **低效算法**：本可 O(n) 却写成 O(n^2)
- [ ] **缺失缓存**：重复执行高开销计算

### 4. 可维护性

检查以下问题：
- [ ] **命名**：是否清晰、一致、表意充分
- [ ] **复杂度**：函数超过 50 行、嵌套深度超过 3 层
- [ ] **重复代码**：复制粘贴式逻辑块
- [ ] **死代码**：未使用的导入、永远到不了的分支
- [ ] **注释质量**：过时、重复，或本该写却没写

### 5. 测试

检查以下问题：
- [ ] **覆盖率**：关键路径是否有测试
- [ ] **边界情况**：空值、空集合、边界值是否覆盖
- [ ] **隔离性**：外部依赖是否通过 mock 隔离
- [ ] **断言质量**：断言是否有意义且足够具体

## 审查输出格式

```markdown
## 代码审查：[文件名/组件名]

### 总结
[用 1 到 2 句话概括整体情况]

### 严重问题
1. **[问题名称]**（第 X 行）：[问题描述]
   - 影响：[可能造成什么后果]
   - 修复建议：[建议的解决方案]

### 改进建议
1. **[建议点]**（第 X 行）：[说明]

### 正面评价
- [做得好的地方]

### 结论
[ ] 可以合并
[ ] 需要小改
[ ] 需要大改
```

## 常见应标记的问题模式

### Python
```python
# 错误示例：SQL 注入
cursor.execute(f"SELECT * FROM users WHERE id = {user_id}")
# 正确示例：
cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))

# 错误示例：命令注入
os.system(f"ls {user_input}")
# 正确示例：
subprocess.run(["ls", user_input], check=True)

# 错误示例：可变默认参数
def append(item, lst=[]):  # Bug：多个调用共享同一个可变默认值
# 正确示例：
def append(item, lst=None):
    lst = lst or []
```

### JavaScript/TypeScript
```javascript
// 错误示例：原型污染
Object.assign(target, userInput)
// 正确示例：
Object.assign(target, sanitize(userInput))

// 错误示例：使用 eval
eval(userCode)
// 正确示例：绝不要对用户输入使用 eval

// 错误示例：回调地狱
getData(x => process(x, y => save(y, z => done(z))))
// 正确示例：
const data = await getData();
const processed = await process(data);
await save(processed);
```

## 审查辅助命令

```bash
# 查看近期改动
git diff HEAD~5 --stat
git log --oneline -10

# 查找潜在问题
grep -rn "TODO\|FIXME\|HACK\|XXX" .
grep -rn "password\|secret\|token" . --include="*.py"

# 检查复杂度（Python）
pip install radon && radon cc . -a

# 检查依赖状态
npm outdated  # Node
pip list --outdated  # Python
```

## 审查流程

1. **先理解上下文**：阅读 PR 描述和关联 issue
2. **运行代码**：能构建就构建，能测试就测试，能本地跑就本地跑
3. **自顶向下阅读**：先看主入口和关键路径
4. **检查测试**：改动有没有测试覆盖？测试是否通过？
5. **做安全扫描**：优先跑自动化工具
6. **进行人工审查**：按上面的清单逐项检查
7. **输出反馈**：具体、可执行、给出修复建议，同时保持尊重
