"""Local evidence and contact policy. Free text from private records never becomes a prompt."""

from __future__ import annotations

import re
from typing import Any

from ai_sales.services.common import ACTIONS, STAGES

TOOLS = {"deal": "商机进度", "history": "联系记录", "knowledge": "产品资料"}
INTENTS = {
    "clarify": ("确认需求", "请问您目前最希望解决的问题是什么？"),
    "demo": ("预约演示", "请问您近期哪天方便安排演示？"),
    "trial": ("收集试用反馈", "试用过程中有哪些地方还不够方便？"),
    "quote": ("核实报价范围", "请问预计使用人数和所需功能范围是否已经确定？"),
    "contract": ("核对签约安排", "请问后续审批还需要我们补充哪些资料？"),
}
QUESTION_TOPICS = {
    "demo": "演示|参会|参加|安排|时间|方便|展示|功能",
    "trial": "试用|体验|反馈|使用|感受|问题|改进|困难",
    "quote": "采购|范围|人数|预算|功能|席位|账号|使用|规模|数量|需求",
    "contract": "审批|签约|合同|签署|资料|流程|法务",
}
STAGE_GOALS = {1: "demo", 2: "quote", 3: "contract"}

# Fixed safe questions so private internal notes/memories never leak into external prompts.
QUESTIONS = (
    ("参会|参加人数", ("demo", "clarify"), "参会安排", "请问预计有多少人参会，主要有哪些岗位的同事？"),
    ("权限|访问控制", ("demo", "clarify", "trial"), "权限需求", "请问您希望哪些岗位分别拥有查看或编辑权限？"),
    (
        "采购时间|采购日期|采购计划",
        ("quote", "contract", "clarify"),
        "采购时间",
        "请问您预计何时启动采购流程？",
    ),
    (
        "决策人|审批人|审批流程",
        ("contract", "clarify"),
        "审批流程",
        "请问后续审批涉及哪些部门，需要准备哪些材料？",
    ),
    ("席位|使用人数|账号数", ("quote", "clarify"), "使用人数", "请问首批预计需要开通多少个使用账号？"),
    ("试用问题|卡点|试用困难", ("trial",), "试用障碍", "请问试用中哪一步最影响团队日常使用？"),
)
PRICE = re.compile(
    r"保证|承诺|折扣|优惠|免费|[¥￥$]|[零一二三四五六七八九十两\d]\s*(?:万?元|折|[%％])|百分之"
)


def local_plan(note: str, stage: int | None = None) -> str:
    if stage in (2, 3):
        return STAGE_GOALS[stage]
    for word, intent in [("签约", "contract"), ("报价", "quote"), ("演示", "demo"), ("试用", "trial")]:
        if word in note:
            return intent
    return STAGE_GOALS.get(stage or -1, "clarify")


def choose_tools(requested: list[str], goal: str | None, context: dict[str, Any], note: str) -> list[str]:
    """Complete missing lookups locally without giving the model extra capabilities."""
    tools = list(requested)
    if context["deal"] or goal in ("quote", "contract"):
        tools.append("deal")
    if context["hold"] or re.search("上次|联系记录|是否联系|重复联系", note):
        tools.append("history")
    if context["needs"] or re.search("功能|权限|支持|资料|产品手册|兼容", note):
        tools.append("knowledge")
    return list(dict.fromkeys(tools))


def decide(
    note: str,
    goal: str,
    proposal: str | None,
    context: dict[str, Any],
    evidence: dict[str, Any],
    today: str,
) -> dict[str, Any]:
    """Return an action plan, its evidence, and optionally a more specific local question."""
    deal_row = evidence.get("deal")
    stage = deal_row["stage"] if deal_row else None
    reasons: list[str] = []
    actions: list[str] = []
    checks: list[str] = []
    memory = context["memory"]

    if goal != "auto":
        intent = goal
        reasons.append("销售指定了本次跟进目标。")
        if stage in STAGE_GOALS and intent != STAGE_GOALS[stage]:
            checks.append("指定目标与当前商机阶段不同，请确认本次跟进目的。")
    elif isinstance(stage, int) and stage in (2, 3):
        intent = STAGE_GOALS[stage]
        reasons.append("按当前商机阶段「" + STAGES[stage] + "」优先跟进。")
    elif proposal:
        intent = proposal
        reasons.append("模型根据本次沟通摘要选择了目标。")
    else:
        intent = local_plan(" ".join([note, *context["needs"]]), stage)
        reasons.append("综合沟通摘要、已记录需求和商机阶段匹配本地规则。")

    if deal_row and isinstance(stage, int):
        actions.append(STAGES[stage] + " · " + ACTIONS[stage])
        if deal_row["expected"] < today:
            checks.append("预计签约日期已过，请核实项目是否继续。")
    if context["obstacle"]:
        actions.append("先核对画像中的推进障碍：" + context["obstacle"])
    if any(m["kind"] == "待确认事项" for m in memory):
        checks.append("有未确认事项，请查看客户记忆后再决定是否联系。")
    if any(m["kind"] == "沟通偏好" for m in memory):
        actions.append("按客户记录的沟通偏好核实联系时间和渠道。")
    if "knowledge" in evidence:
        articles = evidence["knowledge"]
        if articles:
            top = articles[0]
            reasons.append(
                "资料《"
                + top["title"]
                + "》"
                + ("命中关键词。" if top["exact"] else "与需求文本相近，需核对原文。")
            )
            actions.append("对照《" + top["title"] + "》确认可介绍的产品能力。")
        else:
            checks.append("没有找到匹配的已发布资料，不要推断产品能力。")

    focus = None
    sources = [("待确认事项", m["content"]) for m in memory if m["kind"] == "待确认事项"]
    sources += [("客户需求", text) for text in context["needs"]]
    sources.append(("沟通摘要", note))
    for origin, text in sources:
        match = next(
            (
                (label, question)
                for pattern, goals, label, question in QUESTIONS
                if intent in goals and re.search(pattern, text)
            ),
            None,
        )
        if match:
            label, focus = match
            reasons.append(origin + "提到" + label + "，优先询问这一项。")
            break

    if context["hold"]:
        checks.insert(0, context["hold"])
        actions = ["在发件箱核实上一封邮件状态，确认后再决定是否继续跟进。"]
    else:
        actions.extend([INTENTS[intent][0] + "，核对沟通摘要。", "由销售本人核对收件人、主题和正文后审批。"])

    return {"intent": intent, "reasons": reasons, "actions": actions, "checks": checks, "focus": focus}


def review_draft(subject: str, body: str) -> list[str]:
    issues: list[str] = []
    if not subject.strip() or not body.strip():
        issues.append("请补全邮件主题和正文。")
    if PRICE.search(subject + "\n" + body):
        issues.append("主题或正文涉及价格、折扣或承诺，请核实授权。")
    if re.search(r"\{\{[^{}]+\}\}|\[待填写\]|【待补充】|XXX", subject + "\n" + body):
        issues.append("邮件中可能还有未替换的占位符。")
    seen: set[str] = set()
    for match in re.finditer(r"[^。！？?\n]*[。！？?\n]", body + "\n"):
        sentence = match.group()
        if not sentence.endswith(("？", "?")):
            continue
        question = sentence[:-1].strip()
        if len(question) >= 4 and question in seen:
            issues.append("同一问句出现多次，请删除重复内容。")
            break
        seen.add(question)
    return issues
