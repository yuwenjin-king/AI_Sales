"""Structured evidence cards, commercial-fact provenance checks, and conflict detection.

Imported sheets and knowledge documents are untrusted data: helpers here only
extract and compare text for display; they never grant tools or change scope.
"""

from __future__ import annotations

import re
from typing import Any

FACT_LABELS = {
    "price": "价格",
    "discount": "折扣",
    "delivery": "交付",
    "contract": "合同承诺",
}

_DISCOUNT_RE = re.compile(r"折扣|优惠|[0-9一二三四五六七八九十两]+\s*折|[0-9]+\s*[%％]")
_PRICE_RE = re.compile(r"[¥￥$]\s*\d|\d+(?:\.\d+)?\s*(?:万元|万|元)")
_DELIVERY_RE = re.compile(
    r"(?:交付|交期|上线|部署|发货|到货).*(?:\d+\s*(?:个)?(?:工作)?(?:天|日|周|月|小时)|次日|当日)"
    r"|(?:\d+\s*(?:个)?(?:工作)?(?:天|日|周|月|小时)).*(?:交付|交期|上线|部署|发货|到货)"
)
_CONTRACT_RE = re.compile(r"合同|签约|承诺|SLA|服务等级|退款|赔偿|自动续费|续约|违约", re.I)
_SENTENCE_SPLIT = re.compile(r"[。；;!?\n]+")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_NEGATION_RE = re.compile(r"不支持|不可|不能|禁止|不承诺|无|不")


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(text or "") if part.strip()]


def classify_fact(sentence: str) -> str | None:
    if _DISCOUNT_RE.search(sentence):
        return "discount"
    if _PRICE_RE.search(sentence):
        return "price"
    if _DELIVERY_RE.search(sentence):
        return "delivery"
    if _CONTRACT_RE.search(sentence):
        return "contract"
    return None


def extract_facts(content: str) -> list[dict[str, str]]:
    """Return commercial commitment sentences from an article as untrusted data."""
    facts: list[dict[str, str]] = []
    for sentence in split_sentences(content):
        kind = classify_fact(sentence)
        if kind:
            facts.append({"kind": kind, "label": FACT_LABELS[kind], "text": sentence})
    return facts


def _normalize_text(text: str) -> str:
    return re.sub(r"[\s，,、。.;；:：]+", "", text).casefold()


def _claim_signature(kind: str, text: str) -> tuple[str, str]:
    numbers = sorted({num.rstrip("0").rstrip(".") if "." in num else num for num in _NUMBER_RE.findall(text)})
    if numbers:
        return ("numbers", ",".join(numbers))
    normalized = _normalize_text(text)
    if kind == "contract":
        return ("negation" if _NEGATION_RE.search(text) else "affirm", normalized)
    return ("text", normalized)


def _keyword_tokens(article: dict[str, Any]) -> set[str]:
    keyword = str(article.get("keyword") or "").casefold()
    tokens = {part.strip() for part in re.split(r"[,，、;；\s/|]+", keyword) if part.strip()}
    return tokens or ({keyword} if keyword else set())


def _shares_topic(left: dict[str, Any], right: dict[str, Any]) -> bool:
    a = _keyword_tokens(left)
    b = _keyword_tokens(right)
    if not a or not b:
        return False
    for x in a:
        for y in b:
            if x == y or (len(x) >= 2 and len(y) >= 2 and (x in y or y in x)):
                return True
    return False


def detect_conflicts(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect contradictory commercial facts across retrieved articles sharing a topic."""
    conflicts: list[dict[str, Any]] = []
    for i, left in enumerate(articles):
        left_facts = left.get("facts") or extract_facts(str(left.get("content") or ""))
        if not left_facts:
            continue
        for right in articles[i + 1 :]:
            if not _shares_topic(left, right):
                continue
            right_facts = right.get("facts") or extract_facts(str(right.get("content") or ""))
            if not right_facts:
                continue
            seen_categories: set[str] = set()
            for lf in left_facts:
                for rf in right_facts:
                    if lf["kind"] != rf["kind"]:
                        continue
                    if lf["kind"] in seen_categories:
                        continue
                    if lf["kind"] == "contract":
                        lnumbers = sorted(set(_NUMBER_RE.findall(lf["text"])))
                        rnumbers = sorted(set(_NUMBER_RE.findall(rf["text"])))
                        lneg = bool(_NEGATION_RE.search(lf["text"]))
                        rneg = bool(_NEGATION_RE.search(rf["text"]))
                        if lnumbers == rnumbers and lneg == rneg:
                            continue
                        lv = lnumbers[-1] if lnumbers else ("neg" if lneg else "affirm")
                        rv = rnumbers[-1] if rnumbers else ("neg" if rneg else "affirm")
                    else:
                        lk, lv = _claim_signature(lf["kind"], lf["text"])
                        rk, rv = _claim_signature(rf["kind"], rf["text"])
                        if lk != rk or lv == rv:
                            continue
                    seen_categories.add(lf["kind"])
                    conflict = {
                        "id": f"conflict:{i}:{lf['kind']}:{lv}:{rv}",
                        "category": lf["kind"],
                        "label": FACT_LABELS[lf["kind"]],
                        "message": (
                            f"{FACT_LABELS[lf['kind']]}资料冲突："
                            f"《{left.get('title', '资料')}》与"
                            f"《{right.get('title', '资料')}》表述不一致，请人工确认。"
                        ),
                        "claims": [
                            {
                                "article_id": left.get("id"),
                                "title": left.get("title", ""),
                                "text": lf["text"],
                                "source": left.get("source", ""),
                                "updated_at": left.get("updated_at", ""),
                            },
                            {
                                "article_id": right.get("id"),
                                "title": right.get("title", ""),
                                "text": rf["text"],
                                "source": right.get("source", ""),
                                "updated_at": right.get("updated_at", ""),
                            },
                        ],
                    }
                    conflicts.append(conflict)
                    break
                if lf["kind"] in seen_categories:
                    break
    return conflicts


def evidence_card(
    article: dict[str, Any],
    *,
    tz_name: str | None = None,
    score: float | None = None,
    exact: bool | None = None,
) -> dict[str, Any]:
    from ai_sales.core.time import format_local

    updated_raw = article.get("updated_at")
    updated = format_local(updated_raw, tz_name) if updated_raw else ""
    source = str(article.get("source") or "未标注来源")
    facts_raw = extract_facts(str(article.get("content") or ""))
    facts = [
        {
            **fact,
            "article_id": article.get("id"),
            "title": article.get("title", ""),
            "source": source,
            "updated_at": updated,
        }
        for fact in facts_raw
    ]
    card: dict[str, Any] = {
        "id": article.get("id"),
        "title": article.get("title", ""),
        "keyword": article.get("keyword", ""),
        "content": article.get("content", ""),
        "published": article.get("published", 0),
        "source": source,
        "updated_at": updated,
        "facts": facts,
        "has_commercial": bool(facts),
    }
    if score is not None:
        card["score"] = score
    if exact is not None:
        card["exact"] = exact
    return card


def source_coverage(cards: list[dict[str, Any]]) -> dict[str, Any]:
    facts = [fact for card in cards for fact in card.get("facts", [])]
    sourced = [
        fact
        for fact in facts
        if fact.get("source")
        and fact.get("source") != "未标注来源"
        and fact.get("updated_at")
    ]
    total = len(facts)
    return {
        "key_facts": total,
        "sourced_facts": len(sourced),
        "coverage": round(len(sourced) / total, 4) if total else 1.0,
        "verified": len(sourced) == total,
    }
