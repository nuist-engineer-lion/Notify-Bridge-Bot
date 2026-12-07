"""OneBot v11 接入：通信、消息与标准事件使用 NoneBot 官方适配器。

适配器的生命周期由现有 asyncio 入口管理，不启动另一套框架主循环。
历史消息、合并转发和表情回应直接调用服务端扩展 API。
"""

import asyncio
import json
import math
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Literal
from uuid import uuid4

from nonebot.adapters import Adapter as BaseAdapter
from nonebot.adapters.onebot.v11 import Adapter, Message, MessageSegment
from nonebot.adapters.onebot.v11.config import Config as OneBotConfig
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError
from nonebot.adapters.onebot.v11.event import (
    GroupMessageEvent as BaseGroupMessageEvent,
    LifecycleMetaEvent,
    NoticeEvent,
    PrivateMessageEvent as BasePrivateMessageEvent,
)
from nonebot.config import Config, Env
from nonebot.drivers import Request, WebSocket
from nonebot.drivers.aiohttp import Driver
from nonebot.internal.driver import Timeout
from pydantic import Field

from .log_setup import get_logger
from .messages import message_segments

log = get_logger(__name__)

_FORWARD_REPORT_GRACE_SECONDS = 600.0
_RECONNECT_DRAIN_SECONDS = 30.0


def validate_ws_settings(ws_url: str, token: str, ws_receive_timeout: float) -> None:
    """沿用官方 URL 校验，但不在错误回显中暴露地址或令牌。"""
    if not isinstance(ws_url, str) or not isinstance(token, str):
        raise ValueError("ws_url 和 ws_token 必须为字符串")
    try:
        OneBotConfig(onebot_ws_urls={ws_url}, onebot_access_token=token or None)
    except ValueError:
        raise ValueError("ws_url 必须为有效的 ws:// 或 wss:// 地址") from None
    if not math.isfinite(ws_receive_timeout) or ws_receive_timeout <= 0:
        raise ValueError("ws_receive_timeout 必须为大于 0 的有限秒数")

# 协议字段核对基线（2026-10-31）：
# SnowLuma/SnowLuma v2.2.1 @8ffd314260e9e2b6967eeca494d87aa5be046c34，已实测；
# NapNeko/NapCatQQ main @98d781d19815d1625b24d717ce280ecf0a4f6d0c，仅源码核对，待实测。
# 下方 SnowLuma 路径相对 packages/onebot/src/，NapCat 路径相对 packages/napcat-onebot/。


class PrivateMessageEvent(BasePrivateMessageEvent):
    """接收私聊及自身发出的私聊，保留回复对象。"""

    post_type: Literal["message", "message_sent"]
    # 两端均以 user_id 表示发送者、target_id 表示私聊对象：
    # SnowLuma event-converter/to-message.ts::convertPrivateMessage、
    # modules/message-actions.ts::cacheSelfSentMessage；NapCat index.ts::handleMsg。
    # SnowLuma 发给自己的 QQ 回推可缺 target_id（已实测），此时不能猜测为某位客户。
    target_id: int | None = None


class GroupMessageEvent(BaseGroupMessageEvent):
    post_type: Literal["message", "message_sent"]


class GroupMsgEmojiLikeEvent(NoticeEvent):
    """群消息表情回应扩展。"""

    notice_type: Literal["group_msg_emoji_like"]
    group_id: int
    user_id: int
    message_id: int
    likes: list[dict[str, Any]] = Field(default_factory=list)
    is_add: bool = True


def normalize_event(data: dict[str, Any]) -> dict[str, Any]:
    """统一消息格式和不同协议端的事件字段。"""
    result = dict(data)
    # 通用 OneBot 输入处理：统一 ID、数组/CQ 消息和标准字段，不依赖具体协议端。
    for key in ("self_id", "user_id", "group_id", "target_id", "sender_id", "message_id"):
        if result.get(key) is not None:
            result[key] = int(result[key])
    post_type = result.get("post_type")
    if post_type in ("message", "message_sent"):
        result["message"] = message_segments(result.get("message", []))
        if "raw_message" not in result:
            result["raw_message"] = str(Message([
                MessageSegment(**segment) for segment in result["message"]
            ]))
        result.setdefault("font", 0)
        result.setdefault("sub_type", "friend" if result.get("message_type") == "private" else "normal")
        sender = dict(result.get("sender") or {})
        sender.setdefault("user_id", result["user_id"])
        sender.setdefault("nickname", "")
        result["sender"] = sender
    if result.get("notice_type") == "group_msg_emoji_like":
        # SnowLuma event-converter/to-notice.ts::convertGroupMsgEmojiLike 用 sub_type=add/remove；
        # NapCat event/notice/OB11MsgEmojiLikeEvent.ts 直接给 is_add，必须保留其 False 值。
        result.setdefault("is_add", result.get("sub_type", "add") == "add")
    if result.get("notice_type") == "notify" and result.get("sub_type") == "poke":
        if result.get("group_id") is None:
            # 两端私聊戳一戳的 user_id 是会话对象，sender_id 才是实际操作者：
            # SnowLuma event-converter/to-notice.ts::convertFriendPoke；
            # NapCat api/friend.ts::parsePrivatePokeEvent。
            # 转成官方 PokeNotifyEvent 的 user_id；无 sender_id 的输入沿用官方字段语义。
            result["user_id"] = result.get("sender_id") or result.get("user_id", 0)
    return result


def _forward_nodes(messages: Any) -> list[dict[str, Any]]:
    """递归转换转发节点，并省略未设置的可选字段。"""
    # 统一发送 nickname/user_id：SnowLuma modules/message-actions.ts::parseForwardNodes
    # 与 NapCat action/msg/SendMsg.ts::uploadForwardedNodesPacket 均直接接受这组字段。
    result = []
    for segment in message_segments(messages):
        if segment["type"] == "node":
            # SnowLuma assertForwardNodeMetadata 拒绝 source 等字符串元数据为 null，
            # 已实测会返回 1400；NapCat types/message.ts 同样将这些字段声明为可选字符串。
            data = segment["data"] = {
                key: value for key, value in segment["data"].items() if value is not None
            }
            if "content" in data:
                data["content"] = _forward_nodes(data["content"])
        result.append(segment)
    return result


def _forward_reference(messages: Any) -> str | None:
    """只读取第一个资料节点末行的编号，聊天记录中的文本不参与匹配。"""
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        return None
    first = messages[0]
    if first.get("type") == "node":
        first = first.get("data") or {}
    if not isinstance(first, dict):
        return None
    parts = message_segments(first.get("message") or first.get("content"), tolerant=True)
    text = "".join(str(p["data"].get("text", "")) for p in parts if p["type"] == "text")
    _, separator, reference = text.rpartition("\n转发编号：")
    return reference if separator else None


class _ForwardReport:
    def __init__(self, group_id: int):
        self.group_id = group_id
        self.reference = uuid4().hex[:16]
        self.confirmed_id: int | None = None
        self.candidates: asyncio.Queue[tuple[int, str]] = asyncio.Queue(maxsize=128)

    def observe(self, message_id: int, resource: str, reference: str | None) -> None:
        if reference is not None:
            if reference != self.reference:
                return
            self.confirmed_id = message_id
        if self.candidates.full():
            self.candidates.get_nowait()
        self.candidates.put_nowait((message_id, resource))

    async def confirm(self, bot) -> int:
        while self.confirmed_id is None:
            message_id, resource = await self.candidates.get()
            if self.confirmed_id is not None:
                break
            try:
                result = await bot.call_api("get_forward_msg", id=resource)
                reference = _forward_reference(result.get("messages") or result.get("message"))
            except Exception as e:
                log.warning("读取自身转发上报失败: group_id=%d message_id=%d error=%s",
                            self.group_id, message_id, type(e).__name__)
                continue
            if reference == self.reference:
                return message_id
        return self.confirmed_id


class _EventBuffer:
    """内存队列满时临时落盘，避免堵塞同一连接上的 API 响应。"""

    def __init__(self, maxsize: int = 1024):
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._overflow: sqlite3.Connection | None = None
        self._closed = False

    def put_nowait(self, data: dict[str, Any]) -> None:
        if self._closed:
            raise asyncio.QueueShutDown
        # 有溢出数据时继续落盘，防止新事件越过旧事件。
        if self._overflow is None and not self._queue.full():
            self._queue.put_nowait(data)
            return
        if self._overflow is None:
            # 空文件名创建自动清理的临时数据库；只用作本次运行的缓冲。
            self._overflow = sqlite3.connect("", isolation_level=None)
            self._overflow.execute("PRAGMA cache_size=-1024")
            self._overflow.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            log.warning("OneBot 事件积压超过内存队列容量，开始使用临时磁盘缓冲")
        self._overflow.execute(
            "INSERT INTO events (data) VALUES (?)",
            (json.dumps(data, ensure_ascii=False, separators=(",", ":")),),
        )

    async def get(self) -> dict[str, Any]:
        if not self._queue.empty():
            return self._queue.get_nowait()
        if self._overflow is not None:
            row = self._overflow.execute("SELECT id, data FROM events ORDER BY id LIMIT 1").fetchone()
            if row is not None:
                self._overflow.execute("DELETE FROM events WHERE id = ?", (row[0],))
                return json.loads(row[1])
            self._overflow.close()
            self._overflow = None
        return await self._queue.get()

    def shutdown(self) -> None:
        self._closed = True
        self._queue.shutdown()

    def close(self) -> None:
        self.shutdown()
        if self._overflow is not None:
            self._overflow.close()
            self._overflow = None


class _BridgeAdapter(Adapter):
    """复用官方连接、重连、鉴权、echo 和 API 实现，事件交给现有业务队列。"""

    def __init__(self, driver: Driver, owner: "OneBotClient"):
        # 不依赖 NoneBot 全局插件配置，允许在现有 asyncio 应用中独立使用。
        BaseAdapter.__init__(self, driver)
        self.owner = owner
        self.onebot_config = OneBotConfig(
            onebot_ws_urls={owner.ws_url},
            onebot_access_token=owner.token or None,
        )
        self.connections = {}
        self.tasks = set()
        self._setup()

    @asynccontextmanager
    async def websocket(self, setup: Request) -> AsyncGenerator[WebSocket, None]:
        # 官方正向 WS 固定传入 30 秒，aiohttp 同时将其用作接收超时。
        # NapCat 的 30 秒心跳需要留出调度/网络余量；仅调整读取，保留有限关闭超时。
        setup.timeout = Timeout(
            total=30.0, connect=30.0, read=self.owner.ws_receive_timeout, close=30.0,
        )
        async with super().websocket(setup) as ws:
            yield ws

    def json_to_event(self, json_data: Any):
        if not isinstance(json_data, dict) or "post_type" not in json_data:
            return super().json_to_event(json_data)
        # 只把建连事件交回官方连接流程，避免框架预处理移除业务所需的 Reply。
        event = (
            super().json_to_event(dict(json_data))
            if json_data.get("meta_event_type") == "lifecycle" else None
        )
        try:
            self.owner._receive(json_data)
        except (TypeError, ValueError, KeyError) as e:
            log.warning("忽略无法入队的 OneBot 事件: error=%s", type(e).__name__)
        return event if isinstance(event, LifecycleMetaEvent) else None

    def bot_connect(self, bot):
        # 连接流程只需消费 lifecycle；客服事件已经按原始顺序进入业务队列。
        bot.handle_event = self._ignore_lifecycle
        super().bot_connect(bot)
        self.owner.self_id = int(bot.self_id)
        self.owner._bot = bot

    async def _ignore_lifecycle(self, event):
        pass

    def bot_disconnect(self, bot):
        self.owner._bot = None
        super().bot_disconnect(bot)


class OneBotClient:
    """将官方适配器嵌入现有异步入口，按顺序分发原始消息事件。"""

    def __init__(self, ws_url: str, token: str = "", *, ws_receive_timeout: float = 90.0):
        validate_ws_settings(ws_url, token, ws_receive_timeout)
        self.ws_url = ws_url
        self.token = token
        self.ws_receive_timeout = ws_receive_timeout
        self.self_id = 0
        self._bot = None
        self._worker: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._connection_changed = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._active_calls = 0
        self._reconnect_holds = 0
        self._queue = _EventBuffer()
        self._forward_reports: set[_ForwardReport] = set()

    @property
    def is_running(self) -> bool:
        return self._bot is not None

    def reconfigure(self, ws_url: str, token: str, *, ws_receive_timeout: float) -> bool:
        """发布新连接参数，后台重建适配器；保留业务迭代器和事件队列。"""
        validate_ws_settings(ws_url, token, ws_receive_timeout)
        if (ws_url, token, ws_receive_timeout) == (self.ws_url, self.token, self.ws_receive_timeout):
            return False
        self.ws_url, self.token, self.ws_receive_timeout = ws_url, token, ws_receive_timeout
        self._connection_changed.set()
        log.info("OneBot WS 配置已更新，将在当前请求结束后重连")
        return True

    def _update_idle(self) -> None:
        if self._stop.is_set() or not (self._active_calls or self._reconnect_holds):
            self._idle.set()
        else:
            self._idle.clear()

    @contextmanager
    def defer_reconnect(self):
        """群内重载先通过旧连接发送结果，再允许切换连接。"""
        self._reconnect_holds += 1
        self._update_idle()
        try:
            yield
        finally:
            self._reconnect_holds -= 1
            self._update_idle()

    def _receive(self, raw: dict[str, Any]) -> None:
        # 心跳仅维持连接；保留 lifecycle，让业务入口及时执行启动初始化。
        if raw.get("post_type") == "meta_event" and raw.get("meta_event_type") != "lifecycle":
            return
        self._queue.put_nowait(raw)
        # 业务循环可能正 await 这次发送，必须在 WS 入队时捕获自身上报。
        if (self._forward_reports and raw.get("post_type") in ("message_sent", "message")
                and raw.get("message_type") == "group" and self.self_id
                and str(raw.get("user_id")) == str(self.self_id)):
            self._observe_forward(raw)

    def _observe_forward(self, raw: dict[str, Any]) -> None:
        reports = [r for r in self._forward_reports if str(r.group_id) == str(raw.get("group_id"))]
        if not reports or raw.get("message_id") is None:
            return
        mid = int(raw["message_id"])
        for segment in message_segments(raw.get("message") or raw.get("raw_message"), tolerant=True):
            data = segment["data"]
            reference = None
            if segment["type"] == "forward":
                reference = _forward_reference(data.get("content"))
                resource = str(data.get("id") or mid)
            elif segment["type"] == "json":
                card = data.get("data")
                if isinstance(card, str):
                    try:
                        card = json.loads(card)
                    except ValueError:
                        continue
                if not isinstance(card, dict) or card.get("app") != "com.tencent.multimsg":
                    continue
                meta = card.get("meta")
                detail = meta.get("detail") if isinstance(meta, dict) else None
                resource = str(detail.get("resid") or mid) if isinstance(detail, dict) else str(mid)
            else:
                continue
            for report in reports:
                report.observe(mid, resource, reference)
            break

    @staticmethod
    def _parse_event(raw: dict[str, Any]):
        data = normalize_event(raw)
        # 官方 json_to_event 是类方法；调用基类，避免重新进入桥接入口。
        if data["post_type"] in ("message", "message_sent"):
            model = {
                "private": PrivateMessageEvent,
                "group": GroupMessageEvent,
            }.get(data.get("message_type"))
            event = model.model_validate(data) if model else Adapter.json_to_event(data)
        elif data.get("notice_type") == "group_msg_emoji_like":
            event = GroupMsgEmojiLikeEvent.model_validate(data)
        else:
            event = Adapter.json_to_event(data)
        return event

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                # 重建时读取最新参数；退出旧适配器前发生的多次更新合并生效。
                self._connection_changed.clear()
                driver = Driver(
                    Env(_env_file=None),
                    Config(_env_file=None, driver="~aiohttp", api_timeout=10.0),
                )
                _BridgeAdapter(driver, self)
                async with driver._lifespan:
                    await self._connection_changed.wait()
                    try:
                        async with asyncio.timeout(_RECONNECT_DRAIN_SECONDS):
                            while not self._stop.is_set() and (self._active_calls or self._reconnect_holds):
                                await self._idle.wait()
                    except TimeoutError:
                        log.warning("等待当前 API 请求结束超时，继续切换 OneBot WS 连接")
                    # 在生命周期退出前阻止新请求落入即将关闭的连接。
                    self._bot = None
                if not self._stop.is_set():
                    log.info("正在使用更新后的配置重连 OneBot WS")
        finally:
            self._bot = None
            self._queue.shutdown()

    def __aiter__(self):
        return self.events()

    async def events(self):
        if self._worker is not None:
            raise RuntimeError("OneBot 事件循环已启动")
        self._stop.clear()
        self._update_idle()
        self._queue.close()
        self._queue = _EventBuffer()
        worker = self._worker = asyncio.create_task(self._run(), name="onebot-adapter")
        try:
            while True:
                try:
                    raw = await self._queue.get()
                except asyncio.QueueShutDown:
                    await worker
                    break
                try:
                    event = self._parse_event(raw)
                except (TypeError, ValueError, KeyError) as e:
                    log.warning("忽略无法解析的 OneBot 事件: error=%s", type(e).__name__)
                    continue
                if event is not None:
                    yield event
        finally:
            await self.close()

    async def close(self) -> None:
        self._stop.set()
        self._connection_changed.set()
        self._update_idle()
        worker = self._worker
        if worker is not None:
            try:
                await worker
            finally:
                self._worker = None
                self._queue.close()

    async def call_api(self, action: str, **params: Any) -> Any:
        """直接使用官方 API 调用与异常语义，扩展接口同样按 action 调用。"""
        bot = self._bot
        if bot is None:
            raise RuntimeError("OneBot 客户端未连接")
        self._active_calls += 1
        self._update_idle()
        try:
            if action == "send_group_forward_msg":
                return await self._send_group_forward(bot, params)
            return await bot.call_api(action, **params)
        finally:
            self._active_calls -= 1
            self._update_idle()

    async def _send_group_forward(self, bot, params: dict) -> Any:
        nodes = params["messages"] = _forward_nodes(params.get("messages", []))
        # 嵌套记录和媒体上传可能超过普通 API 的 10 秒等待时间。
        params.setdefault("_timeout", 120.0)
        # 提醒与 .more 的首节点均为客户资料。
        content = nodes[0]["data"].get("content") if nodes and nodes[0]["type"] == "node" else None
        if not content or len(content) != 1 or content[0]["type"] != "text":
            return await bot.call_api("send_group_forward_msg", **params)
        report = _ForwardReport(int(params["group_id"]))
        content[0]["data"]["text"] += f"\n转发编号：{report.reference}"
        self._forward_reports.add(report)
        try:
            try:
                result = await bot.call_api("send_group_forward_msg", **params)
                if isinstance(result, dict) and result.get("message_id") is not None:
                    return result
            except (NetworkError, TimeoutError):
                pass
            except ActionFailed as e:
                if not any("未确认发送回执" in str(e.info.get(key, "")) for key in ("message", "wording")):
                    raise
            log.warning("合并转发缺少发送回执，核对自身上报: group_id=%d", report.group_id)
            try:
                async with asyncio.timeout(_FORWARD_REPORT_GRACE_SECONDS):
                    mid = await report.confirm(bot)
            except TimeoutError:
                raise TimeoutError("未收到可匹配的合并转发自身上报") from None
            log.info("自身上报已确认合并转发: group_id=%d message_id=%d", report.group_id, mid)
            return {"message_id": mid}
        finally:
            self._forward_reports.discard(report)

    async def get_friend_ids(self) -> set[int]:
        """读取好友晨报所需的 QQ 号集合。"""
        async with asyncio.timeout(30.0):
            friends = await self.call_api("get_friend_list", _timeout=30.0)
        if not isinstance(friends, list):
            raise ValueError("好友列表返回格式错误")

        friend_ids: set[int] = set()
        for friend in friends:
            user_id = friend.get("user_id") if isinstance(friend, dict) else None
            if type(user_id) not in (int, str):
                raise ValueError("好友列表包含无效的 QQ 号")
            qq = int(user_id)
            if qq <= 0:
                raise ValueError("好友列表包含无效的 QQ 号")
            friend_ids.add(qq)
        return friend_ids
