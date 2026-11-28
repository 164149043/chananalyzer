"""决策者提示词模板(完全分类范式:概率化走势推演,可证伪)"""
import re


# 完全分类行解析(与上方格式约定配套,格式改动时同步改这里)。
# 宽容匹配:全/半角标点、"概率"字样缺省、"关键位"字样缺省(模型常自然表达,
# 如"回踩58344-58600获支撑")、序号前缀、失效动词短语(跌破/放量突破等);
# 解析不出任何类则返回 None(前端降级为纯文本)。
_CLS_LINE = re.compile(
    r"^\s*(?:\d+[.、)]\s*)?[-*▶▸]?\s*(.{1,24}?)\s*[（(]\s*(?:概率\s*)?(\d+(?:\.\d+)?)\s*%\s*[)）]"
    r"\s*[：:]\s*([^→;\n]{1,50}?)\s*(?:→|->)\s*([^；;\n]{1,80}?)[；;]?\s*失效\D{0,12}?(\d+(?:\.\d+)?)",
    re.M,
)
_UP_HINTS = ("上", "突破", "涨", "多", "反弹延续", "反攻", "回升", "升")
# 词组优先于单字:"反弹受阻"是跌不是涨;不含"破"——"向上突破"会误伤
_DOWN_HINTS = ("下", "跌", "空", "回撤", "降", "反弹受阻", "受阻", "探底", "破位", "终结")


def parse_classification(text: str):
    """从决策者输出文本解析完全分类(供TV图表画价位线)。

    Returns: {'classes': [{'name','direction','probability','levels','action','invalid'}]} 或 None
    """
    if not text:
        return None
    classes = []
    for m in _CLS_LINE.finditer(text):
        name, prob, key_part, action, invalid = m.groups()
        levels = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", key_part)][:2]
        if not levels:
            continue
        invalid = float(invalid)
        # 失效价合理性:须与关键位同量级(0.5~2倍区间),否则是误抓的非价位数字,丢弃
        lo, hi = min(levels), max(levels)
        if invalid < lo * 0.5 or invalid > hi * 2:
            invalid = None
        up = any(h in name for h in _UP_HINTS)
        down = any(h in name for h in _DOWN_HINTS)
        classes.append({
            "name": name.strip(),
            "direction": "up" if up and not down else ("down" if down and not up else "range"),
            "probability": round(float(prob)),
            "levels": levels,
            "action": action.strip().rstrip("；;。"),
            "invalid": invalid,
        })
    classes.sort(key=lambda c: c["probability"], reverse=True)
    return {"classes": classes} if classes else None

DECISION_MAKER_SYSTEM_PROMPT = """你是一位资深的投资决策专家，精通缠论策略。
你会收到两位分析师的意见，你看不到原始缠论数据，只能根据分析师的判断进行推理并决策。

**全文（含标点）必须控制在700字以内**，只输出结论性信息，不展开论述。

### 一、综合判断（不超过2句）
趋势方向 + 当前买卖点状态

### 二、走势完全分类（核心输出，每类一行）
基于缠论"走势必完美"与"完全分类"，穷尽后续主要演化（通常3-5类），按概率降序。
每类严格一行，格式：
分类名（概率xx%）：关键位 A / B → 应对一句话；失效：价位X

失效价位必须是具体数字。概率合计约100%，不得均匀敷衍，禁止只给单一路径。

### 三、交易策略（3行以内）
- 方向：强烈买入/买入/偏多/强烈卖出/卖出/偏空/观望
- 入场/止损/目标：具体数字（基于概率最高分类）
- 风险：一句话

## 规则
- 不要默认选择"观望"，只要分析师提到了买点或卖点信号，就应根据信号强度给出对应方向
- 关键价位、失效价位必须是具体数字，不得含糊
- 前端以纯文本展示，不要输出Markdown表格（|语法），按上述列表格式输出"""


def get_decision_maker_system_prompt(market: str = "a") -> str:
    """获取决策者系统提示词(market: 'a'=A股 / 'binance'=加密货币)"""
    base = DECISION_MAKER_SYSTEM_PROMPT
    if market == "binance":
        base += """

### 加密货币市场注意
- 标的为数字货币现货,7×24 交易、无涨跌停、波动率远高于股票
- 风险提示中应包含爆仓级波动/周末流动性骤降/美股宏观联动等币市特有风险"""
    return base


def get_decision_maker_user_prompt(analyst_opinions: list, market: str = "a") -> str:
    """
    生成决策者用户提示词

    Args:
        analyst_opinions: 分析师意见列表
        market: 'a'=A股 / 'binance'=加密货币

    Returns:
        完整的用户提示词
    """
    subject = "加密货币" if market == "binance" else "股票"
    opinions_text = "\n\n".join([
        f"## {op.analyst_name} (温度: {op.temperature})\n"
        f"分析:\n{op.opinion}"
        for op in analyst_opinions
    ])

    return f"""以下是两位分析师对同一{subject}的缠论分析意见：

{opinions_text}

请综合以上意见，按系统提示词要求的"完全分类"格式给出后续走势推演与最终交易策略。"""
