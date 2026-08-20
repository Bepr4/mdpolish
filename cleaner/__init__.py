"""govdoc-md-cleaner: 政务文档 Markdown 清洗工具包。

针对 PDF→Markdown 转换产物（MinerU / OCR 管线输出）的常见脏数据，
提供基于 YAML 规则的、可复现、可审计的清洗能力。
"""

from cleaner.cleaner import MarkdownCleaner, CleanResult, load_rules
from cleaner.cli import main

__version__ = "0.1.0"
__all__ = ["MarkdownCleaner", "CleanResult", "load_rules", "main"]
