import time
import asyncio

from nonebot.adapters.onebot.v11.event import FriendRequestEvent
from nonebot.adapters.onebot.v11.exception import ActionFailed

from .. import config as cfg
from ..log_setup import get_logger

log = get_logger(__name__)

# API 等待和欢迎语延迟期间也阻止同一用户并发进入。
_pending_friend_users: set[int] = set()


def prune_friend_request_cache(now: float) -> None:
    """申请去重与刚通过好友后的私聊忽略使用独立的保留时间。"""
    for cache, retention in (
        (cfg.processed_friend_requests, cfg.FRIEND_REQUEST_DEDUP_SECONDS),
        (cfg.processed_friend_users, cfg.FRIEND_REQUEST_DEDUP_SECONDS),
        (cfg.friend_approve_time, cfg.PROCESSED_FRIEND_REQUESTS_EXPIRE),
    ):
        expired = [key for key, ts in cache.items() if now - ts >= retention]
        for key in expired:
            del cache[key]


async def handle_friend_request(event: FriendRequestEvent) -> bool:
    """自动通过好友申请并私聊发送欢迎消息。"""
    uid = event.user_id
    flag = event.flag

    log.debug("收到好友申请: user_id=%s", uid)
    now = time.time()
    last_flag_time = cfg.processed_friend_requests.get(flag)
    last_user_time = cfg.processed_friend_users.get(uid)
    if uid in _pending_friend_users or any(
        ts is not None and now - ts < cfg.FRIEND_REQUEST_DEDUP_SECONDS
        for ts in (last_flag_time, last_user_time)
    ):
        log.debug("忽略重复好友申请: user_id=%s", uid)
        return True

    _pending_friend_users.add(uid)
    approved = False
    try:
        await cfg.client.call_api("set_friend_add_request", flag=flag, approve=True)
        # 审批成功即标记，失败可重试；后续欢迎语或通知失败不重复审批。
        approved = True
        approved_at = time.time()
        cfg.processed_friend_requests[flag] = approved_at
        cfg.processed_friend_users[uid] = approved_at
        cfg.friend_approve_time[uid] = approved_at
        log.info("已自动通过好友申请: user_id=%s", uid)

        await asyncio.sleep(cfg.FRIEND_WELCOME_DELAY)

        for attempt in range(cfg.FRIEND_WELCOME_RETRIES):
            try:
                await cfg.client.call_api(
                    "send_private_msg",
                    user_id=str(uid),
                    message=cfg.WELCOME_MESSAGE,
                )
                break
            except ActionFailed as e:
                if attempt < cfg.FRIEND_WELCOME_RETRIES - 1:
                    log.warning(
                        "欢迎消息发送失败，重试 %d/%d: user_id=%s, retcode=%s",
                        attempt + 1, cfg.FRIEND_WELCOME_RETRIES, uid, e.info.get("retcode"),
                    )
                    await asyncio.sleep(cfg.FRIEND_WELCOME_RETRY_INTERVAL)
                else:
                    log.error(
                        "欢迎消息全部重试失败: user_id=%s retcode=%s",
                        uid, e.info.get("retcode"),
                    )
            except Exception:
                log.exception("欢迎消息发送失败: user_id=%s", uid)
                break

    except Exception:
        log.exception("自动通过好友申请失败: user_id=%s", uid)
    finally:
        if approved:
            # 从处理结束起保留完整去重窗口，覆盖欢迎语等待、重试及期间的缓存清理。
            completed_at = time.time()
            cfg.processed_friend_requests[flag] = completed_at
            cfg.processed_friend_users[uid] = completed_at
        _pending_friend_users.discard(uid)
    return True
