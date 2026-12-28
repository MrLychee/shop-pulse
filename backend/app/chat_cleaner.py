"""Chat message cleaning, role normalization, and noise filtering.

Calibrated against real Tmall Qianniu, Pinduoduo, and Douyin Feige chat samples
collected into collector/runtime/chats/ and production chat_qc.sqlite3.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any

# Platform / system prompts that must never be treated as buyer or agent speech.
SYSTEM_TEXT_MARKERS = (
    "当前用户来自",
    "[当前用户来自",
    "用户正在查看",
    "用户正在浏览",
    "系统关闭会话",
    "评价客服服务",
    "评价AI智能客服服务",
    "诚邀您通过下方卡片",
    "请确认收货地址",
    "为避免插嘴、抢答，机器人已暂停接待",
    "您接待过此消费者",
    "该问题机器人没有答案",
    "请处理消费者服务工单",
    "消费者申请售后，建议先与消费者友好协商",
    "【责任澄清单待处理】",
    "温馨提示：拼多多致力于营造文明愉快的购物环境",
    "若您在购物过程中有不愉快的体验，可投诉商家",
    "当前消费者需人工介入回复",
    "你已介入回复消费者",
    "已为你停止托管",
    "请做好用户接待，及时解决问题",
    "系统检测买家提及",
    "店小蜜售后卡片",
    "卖家给您发送了商品卡片",
    "您好，当前请求已接收到，无须重复点击",
    "亲，请核实一下您的订单信息",
    "亲，您有一笔订单待支付",
    "人工客服的工作时间是",
    "自动回复",
    "请升级新版客户端",
    "[常见问题列表]",
    "【卡片消息】",
    "[物流提醒]",
)

# Pure auto-greetings / assignment banners treated as noise rather than substantive replies.
AUTO_GREETING_RE = re.compile(
    r"^(?:"
    r"Hi[，,]?\s*欢迎光临本店.*|"
    r"欢迎(?:您)?光临(?:本店|，我是贴心的店铺智能助理).*|"
    r"人工客服\s*\S+\s*为您服务|"
    r"客服\S+接入|"
    r"\[?(?:订单卡片|商品卡片|卡片消息|物流提醒|用户正在查看.*|用户正在浏览.*)\]?"
    r")$",
    re.IGNORECASE,
)

# URL-only browse cards sent when a buyer clicks into chat from a product page.
URL_ONLY_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)

# Emoticon-only / punctuation-only messages (e.g., '/:^_^', '/:-F', '[动画表情]', '……').
EMOJI_OR_PUNCT_RE = re.compile(
    r"^(?:/:[\^\-a-zA-Z0-9_~@*#$%^&()+=<>!?:]+|\[动画表情\]|\[表情\]|[\s.。…!！?？~～,，、·]+)+$"
)

# Polite acknowledgments or closing remarks that do not require an agent follow-up.
CLOSING_ACK_RE = re.compile(
    r"^(?:好的?|好哒|好嘞|嗯+|哦+|噢+|行|行吧|可以|收到|明白|知道了|谢谢|多谢|感谢|辛苦了?|OK|ok|没问题|好吧|那好吧|不用了|没事了)"
    r"[哈呀啊呢哦嘛啦亲!！~～。.？?\s]*$"
)

BOT_AGENT_MARKERS = ("服务助手", "机器人", "智能客服", "小蜜", "店小蜜", "AI客服", "自动接待", "智能助理")

PDD_SYSTEM_TYPES = {"31", "41", "8"}

DOUYIN_SYSTEM_EXT_TYPES = {
    "user_enter_from_goods",
    "user_enter_from_order",
    "template_card",
    "allocated_service",
    "invite_comment",
    "system_notify",
    "card",
}

SHOP_NICK_MARKERS = (":", "：", "旗舰店", "专营店", "专卖店", "官方店", "客服", "小蜜", "服务助手")

WHITESPACE_RE = re.compile(r"\s+")


def _try_json(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _normalize_text(text: str) -> str:
    return WHITESPACE_RE.sub(" ", str(text or "")).strip()


def _looks_like_shop_nick(nick: str) -> bool:
    if not nick:
        return False
    return any(marker in nick for marker in SHOP_NICK_MARKERS)


def clean_message(msg: dict[str, Any], *, platform: str = "", buyer_key: str = "") -> dict[str, Any]:
    """Return a cleaned view of a single raw chat message without mutating the source."""
    raw_content = str(msg.get("content") or "")
    display_text = str(msg.get("display_text") or "").strip()
    raw_role = str(msg.get("raw_role") or "unknown").strip().lower()
    sender = str(msg.get("sender") or "").strip()
    raw_payload = msg.get("raw_payload") if isinstance(msg.get("raw_payload"), dict) else {}
    ctype = str(msg.get("content_type") or "text").strip().lower()

    payload_type = str(raw_payload.get("type") or raw_payload.get("contentType") or "")
    dy_msg_type = raw_payload.get("msg_type")
    dy_ext_type = str(raw_payload.get("ext_type") or "").strip().lower()
    dy_sender_role = str(raw_payload.get("sender_role") or "").strip()

    parsed_content = _try_json(raw_content) if raw_content.startswith("{") else None
    text = display_text

    # Unwrap JSON card/payload if display_text is missing
    if not text and parsed_content:
        text = str(
            parsed_content.get("text")
            or parsed_content.get("title")
            or parsed_content.get("summary")
            or ""
        ).strip()
        if not text and isinstance(parsed_content.get("data"), str):
            nested = _try_json(parsed_content["data"])
            if nested:
                text = str(
                    nested.get("text") or nested.get("title") or nested.get("summary") or ""
                ).strip()
    if not text:
        text = raw_content.strip()

    text = _normalize_text(text)

    # Role inference & noise detection
    is_noise = False
    clean_role = raw_role

    # 1. Platform-specific structural signals (highest reliability)
    if platform == "pdd" and payload_type in PDD_SYSTEM_TYPES:
        clean_role = "system"
        is_noise = True

    if platform == "douyin":
        if dy_msg_type == 1005 or dy_ext_type in DOUYIN_SYSTEM_EXT_TYPES:
            clean_role = "system"
            is_noise = True
        elif dy_ext_type == "robot" or (clean_role == "unknown" and sender == "系统" and dy_ext_type == "text"):
            if AUTO_GREETING_RE.match(text):
                clean_role = "system"
                is_noise = True
            else:
                clean_role = "robot"
        elif clean_role == "unknown" and sender == "系统":
            clean_role = "system"
            is_noise = True
        elif clean_role == "robot" and dy_sender_role == "3" and AUTO_GREETING_RE.match(text):
            clean_role = "system"
            is_noise = True

    # 2. Tmall / Taobao Qianniu role disambiguation for raw_role == 'unknown'
    if clean_role == "unknown" and parsed_content is not None:
        ext = parsed_content.get("extensions")
        if isinstance(ext, dict):
            sender_nick = str(ext.get("sender_nick") or "").strip()
            if sender_nick:
                clean_role = "agent" if _looks_like_shop_nick(sender_nick) else "buyer"
            elif ext.get("bizDataExt"):
                clean_role = "buyer"
            elif len(ext) == 0 and ctype != "image":
                # Calibrated on 686/686 real Qianniu messages: empty extensions on text/card = human agent reply.
                clean_role = "agent"

    # Tmall mislabels shop-sent "请确认收货地址" as raw_role="buyer" with shop nick as sender.
    if clean_role == "buyer" and _looks_like_shop_nick(sender):
        clean_role = "system"
        is_noise = True

    # 3. Text-based system/noise markers
    if ctype == "card" and not text:
        clean_role = "system"
        is_noise = True

    if any(marker in text for marker in SYSTEM_TEXT_MARKERS):
        clean_role = "system"
        is_noise = True

    if AUTO_GREETING_RE.match(text):
        clean_role = "system"
        is_noise = True

    if URL_ONLY_RE.match(text):
        is_noise = True

    # Identify automated robot accounts on agent messages
    if clean_role == "agent" and (
        any(marker in sender for marker in BOT_AGENT_MARKERS)
        or "我是贴心的店铺智能助理" in text
    ):
        clean_role = "robot"

    if clean_role == "system":
        is_noise = True

    if not text and not msg.get("image_urls"):
        is_noise = True

    if text.startswith("[系统]"):
        clean_role = "system"
        is_noise = True

    if ctype == "image" or (not text and msg.get("image_urls")):
        text = text or "[图片]"

    return {
        "msg_id": str(msg.get("msg_id") or ""),
        "send_time": str(msg.get("send_time") or ""),
        "send_ts_ms": msg.get("send_ts_ms"),
        "sender": sender,
        "role": clean_role,
        "content_type": ctype,
        "text": text,
        "image_urls": list(msg.get("image_urls") or []),
        "is_noise": is_noise,
        "is_quick_reply": False,
    }


def detect_quick_replies(
    cleaned_conversations: list[dict[str, Any]], *, min_len: int = 10, min_convs: int = 3
) -> set[str]:
    """Identify repeated agent/robot canned responses appearing across multiple conversations."""
    seen_convs: dict[str, set[str]] = defaultdict(set)
    for conv in cleaned_conversations:
        cid = str(conv.get("id") or conv.get("conversation_id") or "")
        for msg in conv.get("cleaned_messages") or []:
            if msg["role"] not in ("agent", "robot") or msg["is_noise"]:
                continue
            txt = msg["text"]
            if len(txt) >= min_len:
                seen_convs[txt].add(cid)
    return {txt for txt, cids in seen_convs.items() if len(cids) >= min_convs}


def clean_conversation(conv: dict[str, Any], *, platform: str = "") -> dict[str, Any]:
    """Clean all messages in a conversation and compute accurate turn metrics."""
    eff_platform = platform or str(conv.get("platform") or "")
    buyer_key = str(conv.get("buyer_key") or "")
    cleaned_msgs = [
        clean_message(m, platform=eff_platform, buyer_key=buyer_key)
        for m in (conv.get("messages") or [])
    ]
    effective_msgs = [m for m in cleaned_msgs if not m["is_noise"]]
    buyer_msgs = [m for m in effective_msgs if m["role"] == "buyer"]
    agent_msgs = [m for m in effective_msgs if m["role"] == "agent"]
    robot_msgs = [m for m in effective_msgs if m["role"] == "robot"]

    # Check if conversation ends with an unanswered substantive buyer message
    tail_unanswered = False
    substantive = [
        m for m in effective_msgs
        if m["role"] in ("buyer", "agent", "robot")
        and not EMOJI_OR_PUNCT_RE.match(m["text"])
        and m["text"] not in ("[图片]", "[订单卡片]", "[商品卡片]")
    ]
    if substantive:
        last = substantive[-1]
        last_text = last["text"]
        if (
            last["role"] == "buyer"
            and len(last_text) >= 4
            and not CLOSING_ACK_RE.match(last_text)
        ):
            tail_unanswered = True

    return {
        **conv,
        "cleaned_messages": cleaned_msgs,
        "effective_count": len(effective_msgs),
        "buyer_count": len(buyer_msgs),
        "agent_count": len(agent_msgs),
        "robot_count": len(robot_msgs),
        "tail_unanswered": tail_unanswered,
    }
