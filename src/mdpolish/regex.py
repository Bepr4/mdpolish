"""把非空正则匹配翻译成精确编辑的修改器工厂。"""

from __future__ import annotations

import re

from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan
from mdpolish.modifier import Modifier, ModifierContractError

# 调用方未显式提供 applicability 时使用的默认值。
# 文案明确两点: 只处理正则命中位置; 不解析文档结构, 也不自动启用。
_DEFAULT_APPLICABILITY = "处理调用方正则表达式明确匹配的文本；不推断文档结构，也不自动启用。"
# 所有由本工厂产出的候选修改共享同一个 reason, 便于审计和报告。
_REASON = "应用调用方声明的正则表达式替换"


def regex_replace(
    *,
    modifier_id: str,
    version: str,
    pattern: str,
    replacement: str,
    flags: int | re.RegexFlag = 0,
    applicability: str = _DEFAULT_APPLICABILITY,
) -> Modifier:
    """构造一个把正则非空匹配转成精确 TextEdit 的 Modifier。

    本函数只负责"提议"——返回的 Modifier 不会自行改动字符串;
    真正的范围、原文、冲突和原子应用由核心执行器负责。
    """
    # 1. 参数类型校验: 保证下游按字面值比较 parameters 时不会混入非字符串。
    if not isinstance(pattern, str):
        raise ModifierContractError("regex pattern must be a string")
    if not isinstance(replacement, str):
        raise ModifierContractError("regex replacement must be a string")
    if type(flags) is not int and not isinstance(flags, re.RegexFlag):
        raise ModifierContractError("regex flags must be an integer or RegexFlag")

    # 2. 提前编译正则: 把 re.error 直接翻译成 ModifierContractError,
    #    让调用方在创建阶段就看到失败, 而不是运行 Pipeline 时才暴露。
    try:
        compiled = re.compile(pattern, flags)
    except (re.error, ValueError) as error:
        raise ModifierContractError("regex pattern and flags must compile successfully") from error

    # 3. 零长度匹配守卫: search("") 是最小成本探测。
    #    零长度匹配会在 finditer 里产生无限推进或死循环, 必须在工厂阶段拒绝。
    empty_match = compiled.search("")
    if empty_match is not None and empty_match.start() == empty_match.end():
        raise ModifierContractError("regex patterns that produce zero-length matches are not supported")

    def propose(snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        """把当前快照里所有非空正则匹配转换为一条 ProposedChange / 一个 TextEdit。"""
        proposals: list[ProposedChange] = []
        # 4. finditer 给出非重叠、按出现顺序的多匹配;
        #    Python 标准库保证循环次数有限, 前提是模式不是零长度。
        for match in compiled.finditer(snapshot.markdown):
            # 5. 二次零长度守卫: 覆盖运行时才暴露的零长度匹配(例如某些 lookahead
            #    在不同前缀下行为不同), 任一条命中立刻让整批 Modifier 不执行。
            if match.start() == match.end():
                raise ModifierContractError("regex patterns that produce zero-length matches are not supported")

            # 6. match.expand 让 replacement 支持 \1、\g<name> 这类反向引用,
            #    保持与 re.sub 相同的替换语义。
            expanded = match.expand(replacement)
            # 7. 命中原文; 执行器会用它与快照同位置实际文本二次比对。
            expected = match.group()

            # 8. 替换后等于原文(典型场景: 把 "a" 替换成 "a")的命中不产出编辑。
            #    一来省去执行器的零修改拒绝路径, 二来让 result.changes 只含真改动。
            if expected == expanded:
                continue

            proposals.append(
                ProposedChange(
                    # 9. 把当前快照哈希绑进候选和每条编辑, 下游可据此拒绝跨快照复用。
                    snapshot_sha256=snapshot.sha256,
                    reason=_REASON,
                    edits=(
                        TextEdit(
                            snapshot_sha256=snapshot.sha256,
                            # 10. 半开区间 [start, end), 与 Python len/切片口径一致;
                            #     不做 UTF-16、字节或显示列宽换算。
                            span=TextSpan(match.start(), match.end()),
                            expected_text=expected,
                            replacement=expanded,
                        ),
                    ),
                )
            )
        # 11. 返回不可变 tuple, 便于上游 dataclass 字段直接持有。
        return tuple(proposals)

    return Modifier(
        modifier_id=modifier_id,
        version=version,
        # 12. parameters 只放原始字面值, flags 强制转 int,
        #     保证 Modifier 的相等/哈希判断只看输入数据, 而不是 re.Pattern 内存地址。
        parameters={"flags": int(flags), "pattern": pattern, "replacement": replacement},
        applicability=applicability,
        propose=propose,
    )
