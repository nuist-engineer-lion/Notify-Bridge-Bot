import asyncio
import time

from nonebot.adapters.onebot.v11.event import PokeNotifyEvent

from ..onebot import PrivateMessageEvent
from .. import config as cfg
from ..log_setup import get_logger
from ..state import save_state
from .message_sender import close_session
from .customer_profiles import cache as customer_profiles
from . import history
from ..persistence import storage

log = get_logger(__name__)


def _temp_group(event: PrivateMessageEvent) -> int | None:
    if event.sub_type not in ("group", "temp"):
        return None
    group = getattr(event.sender, "group_id", None) or getattr(event, "group_id", None)
    try:
        return int(group or 0)
    except (TypeError, ValueError):
        return 0


async def _is_duplicate_message(uid: int, message_id: int) -> bool:
    data = cfg.unreplied_customers.get(uid)
    if data is not None and message_id in data["msg_ids"]:
        return True
    try:
        return await storage.has_message(message_id)
    except Exception:
        # 与历史采集的降级策略一致：数据库不可用时仍接收客户的新消息。
        log.warning("查询消息去重记录失败: message_id=%s", message_id, exc_info=True)
        return False


async def handle_private_msg(event: PrivateMessageEvent) -> bool:
    """处理客户发来的私聊消息：加入/更新待回复队列"""
    uid = int(event.user_id)

    if uid in cfg.WHITELIST:
        return False

    if await _is_duplicate_message(uid, event.message_id):
        return True

    now = time.time()

    # 检查用户是否刚通过好友申请（窗口期内忽略其消息）
    if uid in cfg.friend_approve_time and (now - cfg.friend_approve_time[uid]) < cfg.PROCESSED_FRIEND_REQUESTS_EXPIRE:
        log.info("忽略刚通过好友申请的用户 %d 的消息（窗口期 %d 秒），不加入队列",
                 uid, cfg.PROCESSED_FRIEND_REQUESTS_EXPIRE)
        return True

    nickname = getattr(getattr(event, "sender", None), "nickname", "") or ""
    customer_profiles.observe(uid, nickname, observed_at=float(event.time))

    if uid not in cfg.unreplied_customers:
        cfg.unreplied_customers[uid] = {
            "last_active": now,
            "msg_ids": [event.message_id],
            "is_newly_reported": False,
            "reported_milestones": set(),
            "pending_since": now,
            "session_id": None,
        }
        log.info("新增客户 %d 进入待回复队列 (message_id=%s)。当前队列长度: %d",
                 uid, event.message_id, len(cfg.unreplied_customers))
    else:
        cfg.unreplied_customers[uid]["last_active"] = now
        cfg.unreplied_customers[uid]["msg_ids"].append(event.message_id)
        cfg.unreplied_customers[uid]["is_newly_reported"] = False
        cfg.unreplied_customers[uid]["reported_milestones"].clear()
        log.info("客户 %d 追加消息 (msg_id=%s)，累计 %d 条，重置通报倒计时。",
                 uid, event.message_id, len(cfg.unreplied_customers[uid]["msg_ids"]))

    cfg.unreplied_customers[uid]["temp_group_id"] = _temp_group(event)
    # 实时落库：无会话周期则自动建立（周期起点 = pending_since）
    await history.record_customer_message(uid, int(event.message_id), float(event.time), event.message, nickname)

    save_state()
    return True


def _matches_sent_message(msg: dict, event: PrivateMessageEvent) -> bool:
    # 临时会话回推和历史查询可能按不同会话键生成 message_id。
    # 此时用发送者、时间和发送端序号交叉核实，不能只匹配文本。
    try:
        sender = (msg.get("sender") or {}).get("user_id", msg.get("user_id"))
        if int(sender) != event.self_id or int(msg.get("time")) != event.time:
            return False
        if int(msg.get("message_id") or 0) == event.message_id != 0:
            return True
        seq = int(getattr(event, "message_seq", 0) or 0)
        return seq > 0 and seq == int(msg.get("message_seq"))
    except (AttributeError, TypeError, ValueError):
        return False


async def _resolve_temp_target(event: PrivateMessageEvent, group: int) -> int | None:
    candidates = [
        uid for uid, data in cfg.unreplied_customers.items()
        if uid != event.self_id and data.get("temp_group_id", 0) is not None
        and (not group or data.get("temp_group_id", 0) in (0, group))
    ]
    for segment in event.message:
        if segment.type == "reply":
            try:
                quoted = int(segment.data.get("id"))
            except (TypeError, ValueError):
                break
            matches = [uid for uid in candidates if quoted in cfg.unreplied_customers[uid]["msg_ids"]]
            if len(matches) == 1:
                return matches[0]
            break

    matches = []
    try:
        # 限制事件循环等待时间。来源群或队列人数本身不足以确定回复对象。
        async with asyncio.timeout(5):
            for uid in candidates:
                resp = await cfg.client.call_api("get_friend_msg_history", user_id=str(uid), count=10)
                if any(_matches_sent_message(msg, event) for msg in resp.get("messages", [])):
                    matches.append(uid)
    except Exception:
        log.warning("临时会话回复历史核对失败: message_id=%s", event.message_id, exc_info=True)
        return None
    if len(matches) == 1:
        return matches[0]
    log.warning("无法唯一确定临时会话回复对象，保留待回复状态: message_id=%s", event.message_id)
    return None


async def handle_sent_msg(event: PrivateMessageEvent) -> bool:
    """处理客服发出的私聊消息：若目标在队列中则结束会话"""
    tid = event.target_id
    if not tid or tid == event.self_id:
        group = _temp_group(event)
        if group is None or event.user_id != event.self_id:
            return False
        tid = await _resolve_temp_target(event, group)
        if tid is None:
            return False
    if tid in cfg.unreplied_customers:
        if await _is_duplicate_message(tid, event.message_id):
            return True
        cfg.unreplied_customers[tid]["msg_ids"].append(event.message_id)
        # 先记录客服回复（周期内），再关闭会话
        await history.record_staff_reply(
            tid, int(event.message_id), float(event.time), event.message,
            actor_uid=int(event.user_id) if event.user_id else int(cfg.client.self_id),
        )
        await close_session(tid, send_closing=False, close_reason="direct_reply")
        log.info("客服已回复 %s，移除提醒并记录耗时。剩余未回复: %d", tid, len(cfg.unreplied_customers))
        return True
    return False


async def handle_friend_poke(event: PokeNotifyEvent) -> bool:
    """处理私聊戳一戳：自动发送结束语并从队列移除"""
    sid = event.user_id
    if event.target_id == cfg.client.self_id and sid not in cfg.WHITELIST:
        await history.record_poke(sid, actor_uid=int(sid), direction="customer_to_bot")
        closed = await close_session(sid, send_closing=True, close_reason="customer_poke")
        if closed:
            log.info("私聊戳一戳结束会话: user_id=%s", sid)
        else:
            log.info("私聊戳一戳自动发送结束语（客户不在队列）: user_id=%s", sid)
        return True
    return False
