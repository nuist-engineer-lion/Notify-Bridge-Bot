from typing import Any, NotRequired, TypedDict


class CustomerData(TypedDict):
    temp_group_id: NotRequired[int | None]  # 0 表示临时会话未上报来源群
    last_active: float
    msg_ids: list[int]
    is_newly_reported: bool
    reported_milestones: set[int]
    pending_since: float  # 本轮开始等待回复的时间戳
    session_id: int | None  # 对话周期在会话库中的 ID（None 表示尚未建立）


class ForwardMonitorData(TypedDict):
    customer_ids: list[int]
    group_id: int
    created_at: float


class DelayedNotification(TypedDict):
    forward_unconfirmed: NotRequired[bool]
    type: str
    customers: list[tuple[int, "CustomerData"]]
    milestone: int | None
    timestamp: float


class RecallableSendData(TypedDict):
    # .say 成功后可通过表情限时撤回的一次发送记录（以群内反馈消息 ID 为键）
    customer_msg_id: int
    customer_id: int
    group_id: int
    sent_at: float
    operator_id: int


# 用于存档的消息记录类型（简化）
MessageRecord = dict[str, Any]


# ================= 状态文件结构定义（用于精确类型恢复） =================
class StateCustomerData(TypedDict):
    temp_group_id: NotRequired[int | None]
    last_active: float
    msg_ids: list[int]
    is_newly_reported: bool
    reported_milestones: list[int]  # JSON 中为 list
    pending_since: float
    session_id: int | None


class StateForwardData(TypedDict):
    customer_ids: list[int]
    group_id: int
    created_at: float


class StateDelayedNotification(TypedDict):
    forward_unconfirmed: NotRequired[bool]
    type: str
    customers: list[tuple[int, "StateCustomerData"]]  # 存储的是 StateCustomerData
    milestone: int | None
    timestamp: float


class AppState(TypedDict, total=False):
    unreplied_customers: dict[str, "StateCustomerData"]
    monitored_forwards: dict[str, "StateForwardData"]
    monitored_forward_order: list[int]
    last_command_time: dict[str, float]
    delayed_notifications: list["StateDelayedNotification"]
    last_night_summary_sent_date: str
    friend_summary_baseline: list[int] | None
    last_friend_summary_date: str
    mute_until: float  # 静音截止时间戳；0 或缺省表示未静音
