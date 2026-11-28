# 科研文献翻译与对照核查

这个 Skill 帮助 Agent 将科研文献整理为逐段双语对照，并保留来源位置和术语表。Agent 负责翻译、上下文判断和核对，随附脚本用于准备来源清单、保存续译进度以及提示数字、引用、公式和术语的潜在差异。

## 使用

将本目录作为 Skill 加载，向 Agent 提供论文或 UTF-8 文本、目标语言和需要翻译的范围。已有的术语表和译名要求可以一起提供。入口和完整流程见 [SKILL.md](SKILL.md)。

清单、续译和核查脚本使用 Python 3 标准库，命令统一写作 `python3`；若环境只提供 `python`，先用 `command -v python3 || command -v python` 确认实际名称再替换。解析 PDF 时，`scripts/extract_pdf.py` 需要 `pdfplumber`，本地测试使用 0.11.9。

以 PDF 第 1–3 页为例，可先建立来源清单和逐段工作文件：

```bash
python3 scripts/extract_pdf.py INPUT.pdf work/pdf --pages 1-3
python3 scripts/build_source_map.py work/pdf/layout.json --type layout --out work/source_map.json
python3 scripts/prepare_translation.py work/source_map.json --out work/aligned.json
```

对于 UTF-8 文本，将第一、二条命令替换为：

```bash
python3 scripts/build_source_map.py INPUT.txt --type text --out work/source_map.json
```

Agent 完成各段译文并维护术语表后，可以对照来源清单运行检查：

```bash
python3 scripts/audit.py work/aligned.json --source-map work/source_map.json --out work/audit.json
```

如来源清单更新，可对工作文件使用 `--resume` 续译。原文或段落标识发生变化时，旧译文会保留在待核对列表中。

## 核查范围

来源清单记录已提取文本的位置，需要对照原文件检查页面、阅读顺序和段落边界。扫描件、图片中的表格及复杂版式可能需要 OCR 或其他提取工具。

自动检查给出复核线索。数字、术语、否定与因果关系仍需结合上下文逐段核对，包括自动检查未提示的句子。当前版本在部分论文页面可能出现英文碎词，遇到这种情况应对照原页并使用可用的其他提取工具。

比赛场景下，Agent 应按照实际提供的案例与输出要求组织最终结果，并标明缺失和不确定内容。
