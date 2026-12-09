"""保存された原文の文字位置（0始まりの半開区間）で根拠候補を作る。"""

import re

VERSION = "abstract-segments-1"
# 数式やグループの内部では候補境界を無視する。未閉鎖なら残りを一緒に残す。
TOKENS = re.compile(r"\\(?:begin|end)\{[^{}]+\}|\\[()\[\]]|\\.|\$\$?|[{}\[\]()]|[.!?。！？]")
CLOSERS = {"(": ")", "[": "]", "{": "}", r"\(": r"\)", r"\[": r"\]"}
ABBREVIATION = re.compile(
    r"(?:\b(?:e\.g|i\.e|et al|etc|cf|resp|vs|figs?|eqs?|thm|prop|def|no|dr|prof)|\b[a-z])\.$",
    re.IGNORECASE,
)
NEXT_SENTENCE = re.compile(r"\s+(?=[A-Z\d$\\「『])")


def segments(abstract):
    """確実な文境界を優先し、空白も含めて全ての文字を一度だけ格納する。"""
    ends = []
    stack = []
    for match in TOKENS.finditer(abstract):
        token = match.group()
        if stack and token == stack[-1]:
            stack.pop()
        elif token in CLOSERS:
            stack.append(CLOSERS[token])
        elif token.startswith(r"\begin{"):
            stack.append(token.replace("begin", "end", 1))
        elif token in ("$", "$$"):
            stack.append(token)
        elif not stack and token in ".!?。！？":
            if token == "." and ABBREVIATION.search(abstract, max(0, match.start() - 16), match.end()):
                continue
            separator = NEXT_SENTENCE.match(abstract, match.end())
            if separator:
                ends.append(separator.end())
            elif (
                token in "。！？" and match.end() < len(abstract) and not abstract[match.end()].isspace()
            ):
                ends.append(match.end())
    spans = []
    start = 0
    for end in [*ends, len(abstract)]:
        if start < end:
            spans.append(dict(id=len(spans) + 1, start=start, end=end, text=abstract[start:end]))
            start = end
    return spans
