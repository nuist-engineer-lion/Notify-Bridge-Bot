"""Scheduled repair record sync and complaint labels for internal reminders."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

from croniter import croniter
from nonebot.adapters.onebot.v11 import MessageSegment

from .. import config as cfg
from ..log_setup import get_logger
from . import smartsheet, store as repair_store
from .settings import RepairSettings, Technician

log = get_logger(__name__)
BEIJING = timezone(timedelta(hours=8))
POLL_SECONDS = 30
RETRY_SECONDS = 300
_wake = asyncio.Event()
_pending: tuple[int, int] | None = None
_busy = False


def latest_slot(settings: RepairSettings, now: datetime) -> str:
    minute = now.astimezone(BEIJING).replace(second=0, microsecond=0)
    # get_prev excludes its starting minute. Include the current minute if due.
    scheduled = croniter(settings.cron, minute + timedelta(minutes=1)).get_prev(datetime)
    return scheduled.isoformat(timespec="minutes")


def queue_manual_sync(group_id: int, message_id: int) -> str:
    global _pending
    if not cfg.REPAIR_HAT.enabled:
        return "维修记录同步未启用，请检查 repair_hat.enabled。"
    if _busy or _pending is not None:
        return "维修记录同步正在执行，请稍后重试。"
    _pending = group_id, message_id
    _wake.set()
    return "已提交维修记录同步，同步后将回复结果。"


async def sync_loop() -> None:
    global _busy, _pending
    completed = None
    failed_schedule = None
    retry_at = 0.0
    while True:
        _wake.clear()
        manual, _pending = _pending, None
        settings = cfg.REPAIR_HAT
        reply = "维修记录同步未启用。"
        if settings.enabled:
            slot = latest_slot(settings, datetime.now(BEIJING))
            schedule = settings.source_url, slot
            retry_key = settings.source_url, settings.cron
            waiting_to_retry = retry_key == failed_schedule and time.monotonic() < retry_at
            if manual or (schedule != completed and not waiting_to_retry):
                _busy = True
                try:
                    due = None
                    if schedule != completed:
                        last = await asyncio.to_thread(repair_store.scheduled_through, settings.source_url)
                        if last is None or last < slot:
                            due = slot
                        else:
                            completed = schedule
                    if manual or due:
                        snapshot = await asyncio.to_thread(smartsheet.pull_view, settings.source_url)
                        result = await asyncio.to_thread(repair_store.save_view, settings.source_url, snapshot, due)
                        if failed_schedule == retry_key:
                            failed_schedule = None
                        if due:
                            completed = schedule
                        log.info("维修记录已同步: revision=%d, total=%d, changed=%d, removed=%d",
                                 result.revision, result.total, result.changed, result.removed)
                        reply = (f"维修记录版本 {result.revision}，共 {result.total} 条，"
                                 f"新增或更新 {result.changed} 条，移出视图 {result.removed} 条。")
                        if manual:
                            try:
                                status = await asyncio.to_thread(repair_store.delivery_status)
                            except Exception as exc:
                                log.warning("读取维修记录镜像状态失败: %s", type(exc).__name__)
                                status = "数据已入库，暂时无法确认 D1 状态"
                            reply += f"{status}。"
                except Exception as exc:
                    failed_schedule = retry_key
                    retry_at = time.monotonic() + RETRY_SECONDS
                    reason = str(exc) if isinstance(exc, smartsheet.PullError) else type(exc).__name__
                    log.warning("维修记录同步失败: %s", reason)
                    reply = f"维修记录同步失败（{reason}），请稍后重试。"
                finally:
                    _busy = False

        if manual:
            group_id, message_id = manual
            try:
                await cfg.client.call_api(
                    "send_group_msg", group_id=str(group_id),
                    message=[MessageSegment.reply(str(message_id)), MessageSegment.text(reply)],
                )
            except Exception as exc:
                log.warning("发送维修记录同步回执失败: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(_wake.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            pass


async def complaint_technician(settings: RepairSettings, customer_qq: int, messages: list[dict]) -> Technician | None:
    # Use an actual incoming message as the time and identity of this detection.
    incoming = next((message for message in reversed(messages)
                     if str((message.get("sender") or {}).get("user_id")) == str(customer_qq)
                     and message.get("message_id") is not None and message.get("time") is not None), None)
    if incoming is not None:
        try:
            return await asyncio.to_thread(
                repair_store.associate_complaint, settings.source_url, settings.aliases, str(customer_qq),
                str(incoming["message_id"]), int(float(incoming["time"]) * 1000),
            )
        except Exception as exc:
            log.warning("查询客诉维修人失败: %s", type(exc).__name__)
    return None
