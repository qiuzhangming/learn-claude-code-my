---
name: pdf
description: 处理 PDF 文件，包括提取文本、创建 PDF、合并文档。适用于用户要求读取 PDF、生成 PDF 或处理 PDF 文件的场景。
---

# PDF 处理技能

你现在具备处理 PDF 的能力。请按下面这些工作流执行：

## 读取 PDF

**方案 1：快速提取文本（优先推荐）**
```bash
# 使用 pdftotext（poppler-utils）
pdftotext input.pdf -  # 输出到标准输出
pdftotext input.pdf output.txt  # 输出到文件

# 如果没有 pdftotext，可以试：
python3 -c "
import fitz  # PyMuPDF
doc = fitz.open('input.pdf')
for page in doc:
    print(page.get_text())
"
```

**方案 2：逐页读取并查看元数据**
```python
import fitz  # pip install pymupdf

doc = fitz.open("input.pdf")
print(f"总页数: {len(doc)}")
print(f"元数据: {doc.metadata}")

for i, page in enumerate(doc):
    text = page.get_text()
    print(f"--- 第 {i+1} 页 ---")
    print(text)
```

## 创建 PDF

**方案 1：从 Markdown 生成（推荐）**
```bash
# 使用 pandoc
pandoc input.md -o output.pdf

# 自定义样式
pandoc input.md -o output.pdf --pdf-engine=xelatex -V geometry:margin=1in
```

**方案 2：通过代码生成**
```python
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

c = canvas.Canvas("output.pdf", pagesize=letter)
c.drawString(100, 750, "Hello, PDF!")
c.save()
```

**方案 3：从 HTML 生成**
```bash
# 使用 wkhtmltopdf
wkhtmltopdf input.html output.pdf

# 或者用 Python
python3 -c "
import pdfkit
pdfkit.from_file('input.html', 'output.pdf')
"
```

## 合并 PDF

```python
import fitz

result = fitz.open()
for pdf_path in ["file1.pdf", "file2.pdf", "file3.pdf"]:
    doc = fitz.open(pdf_path)
    result.insert_pdf(doc)
result.save("merged.pdf")
```

## 拆分 PDF

```python
import fitz

doc = fitz.open("input.pdf")
for i in range(len(doc)):
    single = fitz.open()
    single.insert_pdf(doc, from_page=i, to_page=i)
    single.save(f"page_{i+1}.pdf")
```

## 关键库

| 任务 | 库 | 安装方式 |
|------|---------|---------|
| 读/写/合并 | PyMuPDF | `pip install pymupdf` |
| 从零创建 | ReportLab | `pip install reportlab` |
| HTML 转 PDF | pdfkit | `pip install pdfkit` + wkhtmltopdf |
| 文本提取 | pdftotext | `brew install poppler` / `apt install poppler-utils` |

## 最佳实践

1. **使用前先检查工具是否已安装**
2. **注意编码问题**：PDF 里可能包含多种字符编码
3. **大 PDF 要逐页处理**：避免一次性吃掉太多内存
4. **扫描版 PDF 要考虑 OCR**：如果文本提取结果为空，可以用 `pytesseract`
