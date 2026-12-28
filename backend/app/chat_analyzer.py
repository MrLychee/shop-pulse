"""E-commerce CS reply quality analyzer (precision rules + two-stage OpenAI-compatible AI)."""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .chat_cleaner import clean_conversation, detect_quick_replies


@dataclass(frozen=True)
class QcRule:
    code: str
    severity: str  # P0 | P1 | P2
    tag: str
    patterns: tuple[str, ...]
    exemptions: tuple[str, ...]
    why: str
    recommended_reply: str
    rectification: str


RULES: tuple[QcRule, ...] = (
    QcRule(
        code="QR-002",
        severity="P0",
        tag="外部推诿/裸转",
        patterns=(
            "找平台",
            "找官方",
            "找快递",
            "自己联系物流",
            "自己联系快递",
            "不归我管",
            "不归客服管",
            "您自己处理",
            "自己去联系",
        ),
        exemptions=("我帮您", "为您", "核实", "反馈", "登记", "协助", "跟进"),
        why="客服直接把问题甩给平台、物流或买家自己，未先承接并给出明确跟进路径。",
        recommended_reply="理解您的着急，我先帮您核实当前进度并登记反馈，稍后有结果第一时间同步您处理方案。",
        rectification="统一首接负责话术：严禁裸转外部方，必须先安抚并说明核实与反馈时限。",
    ),
    QcRule(
        code="QR-003",
        severity="P0",
        tag="态度不当/不当引导",
        patterns=(
            "爱要不要",
            "您看下其他家",
            "去别家",
            "别买了",
            "不买算了",
            "关我什么事",
            "态度就是这样",
            "不信我们也没办法",
            "不信我也没办法",
            "爱信不信",
            "你爱退不退",
            "随便你",
        ),
        exemptions=(),
        why="出现明显贬损、冷漠、消极对抗或将买家直接引向其他商家的表达，严重影响店铺口碑与转化。",
        recommended_reply="非常抱歉给您带来不好的体验，您的诉求我已记录，现在就帮您确认可行的解决办法。",
        rectification="纳入当周重点复盘一对一沟通，强化情绪安抚与禁止消极对抗/引导流失红线。",
    ),
    QcRule(
        code="QR-001",
        severity="P1",
        tag="裸拒/无效拒绝",
        patterns=(
            "没有权限",
            "处理不了",
            "申请不了",
            "无法备注",
            "我也不清楚",
            "这边管不了",
            "没办法",
            "做不了",
            "解决不了",
            "帮不了你",
            "不支持退退款",
            "不支持退款",
            "不支持退货",
        ),
        exemptions=("会帮您", "为您", "核实", "反馈", "登记", "专员", "稍后", "方案", "替代", "申请退货", "退回"),
        why="客服表达无法处理，但没有说明原因、替代方案或转交跟进路径。",
        recommended_reply="抱歉目前这个操作需要专员进一步核对，我先为您登记原因并提交加急处理，确认后第一时间回复您。",
        rectification="补充常见受限场景（改址/补发/价保/售后）的升级转交与替代方案卡。",
    ),
    QcRule(
        code="QR-005",
        severity="P1",
        tag="情绪升级/投诉风险",
        patterns=(
            "投诉你们",
            "投诉商家",
            "我要投诉",
            "去投诉",
            "差评",
            "12315",
            "工商",
            "骗人",
            "假货",
            "垃圾",
            "一直没解决",
            "等了好几天",
            "怎么还不处理",
            "虚假宣传",
        ),
        exemptions=(),
        why="买家已出现明显不满、投诉或差评风险信号，需要优先介入闭环。",
        recommended_reply="非常理解您的心情，确实让您久等了。我已把您的问题标为加急并亲自跟进，预计【X小时内】给您明确回复。",
        rectification="配置投诉/差评预警词二次复核，确保每条升级单有专人闭环回访。",
    ),
)

CURT_REPLIES = {"好的", "好", "嗯", "嗯嗯", "哦", "噢", "行", "知道了", "收到", "亲"}

# Real interrogative cues (excludes imperative shipping reminders like '麻烦尽快发货谢谢').
REAL_QUESTION_RE = re.compile(
    r"(?:[?？]"
    r"|(?:吗|嘛|么|呢)(?:[!！。.？?\s]|$)"
    r"|(?:怎么|什么时候|多久|多大|多高|多重|多少钱|几岁|几个|几层|尺寸|大小|重量|厚度|材质)"
    r"|(?:有没有|能不能|可以吗|行不行|一样吗|是不是|哪里发|什么快递|包不包|含不含|送不送|防滑|保温|漏水|有味道|没味道))"
)

# Polite shipping/remark reminders that are appropriately answered with '好的'.
POLITE_REQUEST_RE = re.compile(
    r"^(?:麻烦|请|帮我|希望|拜托|明天|今天|记得|注意|尽快|早点|千万别|不要发错).*(?:发货|发一下|备注|打包|检查|发错)"
)

# Shipping address paste blocks (e.g., buyer notes '不要放驿站否则投诉').
ADDRESS_BLOCK_RE = re.compile(r"(?:收件人\s*[:：]|手机号码\s*[:：]|所在地区\s*[:：]|详细地址\s*[:：])")

# Complaint aimed purely at courier/logistics rather than the merchant.
COURIER_COMPLAINT_RE = re.compile(r"投诉(?:这|这个|一下|他们)?(?:快递|物流|派件|驿站|配送)")

# Dispute / after-sales / dissatisfaction keywords that qualify a conversation for AI semantic review.
AI_TRIGGER_KEYWORDS = (
    "漏水", "味道", "气味", "臭", "破", "坏", "少件", "错发", "发错", "颜色", "色差",
    "怎么发", "发的是", "退货", "退款", "退钱", "补发", "换货", "运费", "降价", "差价", "贵了",
    "不合适", "不一样", "不对", "质量", "没收到", "怎么回事", "什么情况",
    "为什么", "为啥", "不行", "骗", "坑", "差评", "投诉", "态度", "太慢",
    "还没发", "压痕", "鼓包", "售后", "补偿", "试用", "保价", "发票",
)

SEVERITY_RANK = {"P0": 3, "P1": 2, "P2": 1, "ok": 0}


def _ai_env() -> tuple[str, str, str]:
    base_url = (os.getenv("QC_AI_BASE_URL") or os.getenv("CHAT_AI_API_URL") or "").strip().rstrip("/")
    api_key = (os.getenv("QC_AI_API_KEY") or os.getenv("CHAT_AI_API_KEY") or "").strip()
    model = (os.getenv("QC_AI_MODEL") or os.getenv("CHAT_AI_MODEL") or "").strip()
    return base_url, api_key, model


def ai_configured() -> bool:
    return all(_ai_env())


def _pick_higher_severity(a: str, b: str) -> str:
    return a if SEVERITY_RANK.get(a, 0) >= SEVERITY_RANK.get(b, 0) else b


def _is_real_question(text: str) -> bool:
    s = text.strip()
    if len(s) < 4:
        return False
    if ADDRESS_BLOCK_RE.search(s):
        return False
    if POLITE_REQUEST_RE.search(s) and "?" not in s and "？" not in s:
        return False
    return bool(REAL_QUESTION_RE.search(s))


def analyze_conversation_rules(conv: dict[str, Any], quick_replies: set[str] | None = None) -> dict[str, Any]:
    """Run deterministic precision CS quality rules on a cleaned conversation."""
    cleaned_msgs = conv.get("cleaned_messages") or []
    effective = [m for m in cleaned_msgs if not m.get("is_noise")]
    quick_set = quick_replies or set()

    for m in effective:
        if m["role"] in ("agent", "robot") and m["text"] in quick_set:
            m["is_quick_reply"] = True

    risk_level = "ok"
    tags: list[str] = []
    evidence_ids: list[str] = []
    whys: list[str] = []
    mistakes: list[str] = []
    rec_replies: list[str] = []
    rectifications: list[str] = []
    buyer_quote = ""
    agent_quote = ""

    def _add_issue(sev: str, tag: str, why: str, mistake: str, rec: str, rect: str, msg_id: str | None = None):
        nonlocal risk_level
        risk_level = _pick_higher_severity(risk_level, sev)
        if tag not in tags:
            tags.append(tag)
        if why and why not in whys:
            whys.append(why)
        if mistake and mistake not in mistakes:
            mistakes.append(mistake)
        if rec and rec not in rec_replies:
            rec_replies.append(rec)
        if rect and rect not in rectifications:
            rectifications.append(rect)
        if msg_id and msg_id not in evidence_ids:
            evidence_ids.append(msg_id)

    for idx, msg in enumerate(effective):
        text = msg["text"]
        role = msg["role"]
        mid = msg["msg_id"]

        # Only audit human agent messages for agent-side phrasing rules (robots are checked by AI stage)
        if role == "agent":
            for rule in RULES:
                if rule.code == "QR-005":
                    continue
                if any(p in text for p in rule.patterns):
                    window = " ".join(m["text"] for m in effective[max(0, idx - 1) : min(len(effective), idx + 3)])
                    if rule.exemptions and any(ex in window for ex in rule.exemptions):
                        continue
                    _add_issue(
                        rule.severity,
                        rule.tag,
                        rule.why,
                        f"客服原话「{text[:60]}」",
                        rule.recommended_reply,
                        rule.rectification,
                        mid,
                    )
                    if not agent_quote:
                        agent_quote = text[:160]
                    if not buyer_quote:
                        prev_b = next((m["text"] for m in reversed(effective[:idx]) if m["role"] == "buyer"), "")
                        buyer_quote = prev_b[:160]

            # Detect curt / perfunctory reply right after a genuine buyer product/policy question
            if text in CURT_REPLIES and idx > 0 and effective[idx - 1]["role"] == "buyer":
                prev_text = effective[idx - 1]["text"]
                has_followup = idx + 1 < len(effective) and effective[idx + 1]["role"] == "agent"
                if _is_real_question(prev_text) and not has_followup:
                    _add_issue(
                        "P2",
                        "敷衍/机械回复",
                        "买家提出具体产品或售后问题后，客服仅用单字/短词敷衍收尾，未给出实质解答。",
                        f"面对提问「{prev_text[:40]}」仅回复「{text}」",
                        "先复述客户关注点并直接给出明确结论；若需查询请告知大概回复时间。",
                        "复盘简短回复习惯，要求提问类消息禁止以单字「好的/嗯/哦」直接结束。",
                        mid,
                    )
                    if not buyer_quote:
                        buyer_quote = prev_text[:160]
                    if not agent_quote:
                        agent_quote = text[:160]

        # Check escalation risk on real buyer messages (skip address paste blocks & resolved courier complaints)
        if role == "buyer":
            if ADDRESS_BLOCK_RE.search(text):
                continue
            esc_rule = next(r for r in RULES if r.code == "QR-005")
            if any(p in text for p in esc_rule.patterns):
                if COURIER_COMPLAINT_RE.search(text) and not any(
                    k in text for k in ("投诉你们", "投诉商家", "差评", "12315", "骗人", "假货")
                ):
                    after_agent = " ".join(m["text"] for m in effective[idx + 1 :] if m["role"] == "agent")
                    if any(k in after_agent for k in ("反馈", "核实", "联系快递", "帮您", "处理", "抱歉")):
                        continue
                _add_issue(
                    esc_rule.severity,
                    esc_rule.tag,
                    esc_rule.why,
                    f"买家原话出现不满/投诉风险信号「{text[:50]}」",
                    esc_rule.recommended_reply,
                    esc_rule.rectification,
                    mid,
                )
                if not buyer_quote:
                    buyer_quote = text[:160]

    # Check tail unanswered buyer question (only genuine buyer messages, never misclassified agent replies)
    if conv.get("tail_unanswered") and effective:
        last_b = next(
            (m for m in reversed(effective) if m["role"] == "buyer" and m["text"] not in ("[图片]", "[订单卡片]")),
            None,
        )
        if last_b and _is_real_question(last_b["text"]):
            _add_issue(
                "P2",
                "疑似漏回/未收口",
                "会话末尾以买家具体提问结束，当前记录内未见客服继续跟进答复。",
                f"买家最后提问「{last_b['text'][:50]}」未见后续回复",
                "亲，刚才看到您咨询的问题这边马上帮您核实，确认后立刻回复您哦。",
                "检查班次交接与未回会话提醒，确保提问类消息闭环收口。",
                last_b["msg_id"],
            )
            if not buyer_quote:
                buyer_quote = last_b["text"][:160]

    summary = " / ".join(tags) if tags else "未命中明显规则风险"
    return {
        "conversation_pk": conv["id"],
        "risk_level": risk_level,
        "issue_tags": tags,
        "summary": summary,
        "why_problem": "；".join(whys) if whys else "",
        "agent_mistakes": "；".join(mistakes) if mistakes else "",
        "recommended_reply": rec_replies[0] if rec_replies else "",
        "rectification_action": rectifications[0] if rectifications else "",
        "buyer_quote": buyer_quote,
        "agent_quote": agent_quote,
        "evidence_msg_ids": evidence_ids,
        "engine": "rules",
    }


def is_ai_review_candidate(cleaned_conv: dict[str, Any], rule_result: dict[str, Any]) -> bool:
    """Decide whether a conversation warrants Stage-2 LLM semantic QC."""
    # Always verify rule-flagged conversations to suppress false positives and enrich coaching.
    if rule_result.get("risk_level") in ("P0", "P1", "P2"):
        return True
    effective = [m for m in (cleaned_conv.get("cleaned_messages") or []) if not m.get("is_noise")]
    buyer_msgs = [m for m in effective if m["role"] == "buyer"]
    agent_msgs = [m for m in effective if m["role"] == "agent"]
    if not buyer_msgs or not agent_msgs:
        return False
    # Substantive human conversation with after-sales / dispute / dissatisfaction cues
    combined_text = " ".join(m["text"] for m in effective if m["role"] in ("buyer", "agent"))
    if any(kw in combined_text for kw in AI_TRIGGER_KEYWORDS):
        return True
    # Also review longer multi-turn human exchanges (>= 4 buyer turns) for subtle miscommunication
    return len(buyer_msgs) >= 4 and len(agent_msgs) >= 2


def batch_clean_and_analyze(conversations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = [clean_conversation(c) for c in conversations]
    quick_replies = detect_quick_replies(cleaned)
    return [analyze_conversation_rules(c, quick_replies) for c in cleaned]


def analyze_conversation_ai(conv: dict[str, Any]) -> dict[str, Any]:
    """Call OpenAI-compatible LLM to diagnose subtle '乱回复 / 答非所问 / 口径矛盾' and suppress false positives."""
    base_url, api_key, model = _ai_env()
    if not (base_url and api_key and model):
        raise RuntimeError("未配置大模型接口（CHAT_AI_API_URL / CHAT_AI_API_KEY / CHAT_AI_MODEL），当前仅支持规则分析")

    cleaned = conv if "cleaned_messages" in conv else clean_conversation(conv)
    lines = []
    for m in cleaned["cleaned_messages"]:
        if m["is_noise"]:
            continue
        role_zh = {"buyer": "买家", "agent": "人工客服", "robot": "机器人"}.get(m["role"], "未知")
        sender_label = f"({m['sender']})" if m["sender"] else ""
        lines.append(f"[{m['msg_id']}] {role_zh}{sender_label}: {m['text'][:300]}")
    transcript = "\n".join(lines[-60:]) or "(无有效文本消息)"

    prompt = (
        "你是资深电商客服质检主管，负责给公司自营店铺（泡澡桶/母婴家居日用）的人工客服做客观、精准的对话质检。\n"
        "请严格区分「真实服务问题」与「正常业务说明」，宁可不误报，也不漏掉真正的服务翻车。\n\n"
        "【严禁误报为问题（应判 ok）】\n"
        "1. 正常告知店铺规则：如不支持指定快递/默认随机发货、不支持定制尺码、不支持加水试用但可空桶试大小、如实告知无运费险等，只要态度礼貌、解释清楚，均判 ok。\n"
        "2. 收货地址备注里的防放驿站字样（如「不要放驿站否则投诉」），不是对店铺投诉，判 ok。\n"
        "3. 买家催发货/备注提醒（如「麻烦尽快发货谢谢」），客服回复「好的/好的亲」属正常确认，判 ok。\n"
        "4. 买家抱怨快递/物流，人工客服已礼貌承接并表示核实反馈快递的，判 ok。\n"
        "5. 仅机器人接待、无人工介入且未引发买家明确不满或冲突的常规咨询，判 ok。\n\n"
        "【必须重点检出的真实问题】\n"
        "- P0（严重）：人工客服态度恶劣/怼客/贬损/消极对抗（如「不信我们也没办法」「爱买不买」）、裸推诿让买家自己找平台或快递、违规承诺或欺骗。\n"
        "- P1（高风险）：明显答非所问/乱回复（如买家问产品参数却回复毫不相干内容或反问「这不是有订单么」）；"
        "机器人与人工口径严重矛盾（如一个说无运费险、一个说有运费险）且未向买家解释致歉；"
        "明确售后质量问题（错发颜色/漏水/严重异味/少件破损）人工客服敷衍打发（如只回「发的就是这种颜色哦」）不核实不给方案；"
        "买家对商家明确不满/投诉/差评风险但客服未安抚承接。\n"
        "- P2（关注）：买家提具体产品/售后疑问，人工客服仅回单字「嗯」「哦」敷衍；遗漏买家明确提问未答复导致末尾漏回。\n\n"
        "请只返回严格 JSON 对象（不要 Markdown），字段如下：\n"
        '{"risk_level":"P0|P1|P2|ok","issue_tags":["..."],"summary":"一句话定性（正常则写正常接待）",'
        '"why_problem":"为什么是问题（ok留空）","agent_mistakes":"客服具体错在哪（ok留空）",'
        '"recommended_reply":"建议的标准回复话术（ok留空）","rectification_action":"团队/个人整改建议（ok留空）",'
        '"buyer_quote":"关键买家原话","agent_quote":"关键客服原话","evidence_msg_ids":["msg_id"]}\n\n'
        f"店铺：{conv.get('shop_name')} ({conv.get('platform')})\n会话记录：\n{transcript}"
    )

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": "你是客观精准的电商客服质检专家。只输出严格 JSON，不要解释文字或 Markdown 代码块。"},
                {"role": "user", "content": prompt},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    req = Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=45) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, ValueError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"大模型调用失败：{exc}") from exc

    content = str(raw["choices"][0]["message"]["content"] or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE).strip()
    parsed = json.loads(content)
    sev = str(parsed.get("risk_level") or "ok").strip()
    if sev not in SEVERITY_RANK:
        sev = "ok"
    if sev == "ok":
        return {
            "conversation_pk": conv["id"],
            "risk_level": "ok",
            "issue_tags": [],
            "summary": str(parsed.get("summary") or "AI 复核正常接待")[:200],
            "why_problem": "",
            "agent_mistakes": "",
            "recommended_reply": "",
            "rectification_action": "",
            "buyer_quote": "",
            "agent_quote": "",
            "evidence_msg_ids": [],
            "engine": "ai",
        }
    return {
        "conversation_pk": conv["id"],
        "risk_level": sev,
        "issue_tags": [str(x) for x in (parsed.get("issue_tags") or []) if str(x).strip()][:8],
        "summary": str(parsed.get("summary") or "")[:200],
        "why_problem": str(parsed.get("why_problem") or "")[:800],
        "agent_mistakes": str(parsed.get("agent_mistakes") or "")[:800],
        "recommended_reply": str(parsed.get("recommended_reply") or "")[:800],
        "rectification_action": str(parsed.get("rectification_action") or "")[:800],
        "buyer_quote": str(parsed.get("buyer_quote") or "")[:300],
        "agent_quote": str(parsed.get("agent_quote") or "")[:300],
        "evidence_msg_ids": [str(x) for x in (parsed.get("evidence_msg_ids") or []) if str(x).strip()][:8],
        "engine": "ai",
    }


def batch_two_stage_analyze(
    conversations: list[dict[str, Any]],
    *,
    use_ai: bool = True,
    max_ai: int = 80,
    max_workers: int = 6,
    skip_ai_pks: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Stage 1: clean + precision rules for all conversations.
    Stage 2: concurrent LLM semantic review for high-value candidates when AI is configured.
    """
    cleaned = [clean_conversation(c) for c in conversations]
    quick_replies = detect_quick_replies(cleaned)
    results = [analyze_conversation_rules(c, quick_replies) for c in cleaned]
    stats = {"rule_risks": sum(1 for r in results if r["risk_level"] != "ok"), "ai_candidates": 0, "ai_reviewed": 0, "ai_failed": 0}

    if not use_ai or not ai_configured() or max_ai <= 0:
        return results, stats

    skip_set = skip_ai_pks or set()
    # Prioritize rule-flagged items first, then after-sales/dispute human chats
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for idx, (c, r) in enumerate(zip(cleaned, results)):
        if c["id"] in skip_set:
            continue
        if is_ai_review_candidate(c, r):
            prio = 0 if r["risk_level"] in ("P0", "P1", "P2") else 1
            candidates.append((prio, idx, c))
    candidates.sort(key=lambda item: (item[0], item[1]))
    selected = candidates[:max_ai]
    stats["ai_candidates"] = len(candidates)

    if not selected:
        return results, stats

    with ThreadPoolExecutor(max_workers=min(max_workers, len(selected))) as pool:
        future_map = {pool.submit(analyze_conversation_ai, c): idx for _, idx, c in selected}
        for fut in as_completed(future_map):
            idx = future_map[fut]
            try:
                results[idx] = fut.result()
                stats["ai_reviewed"] += 1
            except Exception:
                stats["ai_failed"] += 1

    return results, stats
