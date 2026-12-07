"""Configuration shared by repair record sync and complaint reminders."""

import re
from dataclasses import dataclass
from datetime import time
from typing import NamedTuple
from unicodedata import normalize

from .smartsheet import PullError, document_id

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class Technician(NamedTuple):
    name: str
    qq: str


@dataclass(frozen=True)
class RepairSettings:
    enabled: bool
    source_url: str
    weekday: int
    sync_time: time
    aliases: dict[str, Technician]


def normalize_alias(name: str) -> str:
    return " ".join(normalize("NFKC", name).split()).casefold()


def normalize_qq(value: str) -> str | None:
    value = normalize("NFKC", value).strip()
    return value if re.fullmatch(r"[1-9][0-9]{4,10}", value) else None


def parse_repair_settings(value) -> RepairSettings:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("repair_hat 必须为配置映射")
    enabled = value.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("repair_hat.enabled 必须为布尔值")
    url = value.get("source_url", "")
    try:
        if not isinstance(url, str):
            raise ValueError
        url = url.strip()
        if enabled or url:
            document_id(url)
    except (PullError, ValueError) as exc:
        raise ValueError("repair_hat.source_url 必须为腾讯文档智能表格分享链接") from exc

    weekday = value.get("weekday", "sunday")
    if weekday not in WEEKDAYS:
        raise ValueError("repair_hat.weekday 必须为 monday 至 sunday 的英文星期名")
    raw_time = value.get("time", "17:30")
    if not isinstance(raw_time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", raw_time):
        raise ValueError('repair_hat.time 必须使用带引号的 "HH:MM" 格式')

    technicians = value.get("technicians", {})
    if not isinstance(technicians, dict):
        raise ValueError("repair_hat.technicians 必须按维修人主名称配置 QQ 和别名")
    aliases: dict[str, Technician] = {}
    assigned_qqs = set()
    for key, entry in technicians.items():
        if isinstance(entry, dict):
            primary, qq, names = key, entry.get("qq"), entry.get("aliases", [])
        elif isinstance(entry, list) and entry:
            # Older configs used QQ as the key and listed the primary name first.
            primary, qq, names = entry[0], key, entry[1:]
        else:
            raise ValueError("repair_hat.technicians 必须按维修人主名称配置 QQ 和别名")
        normalized_qq = normalize_qq(str(qq))
        if normalized_qq is None or not isinstance(names, list):
            raise ValueError("维修人需要有效 QQ 号，aliases 必须为名称列表")
        if normalized_qq in assigned_qqs:
            raise ValueError("同一个维修人 QQ 只能配置一个主名称，其他名称请放在 aliases")
        assigned_qqs.add(normalized_qq)
        for name in [primary, *names]:
            if not isinstance(name, str) or not name.strip().isprintable():
                raise ValueError("维修人名称必须为非空的单行文本")
        technician = Technician(primary.strip(), normalized_qq)
        for name in [primary, *names]:
            alias = normalize_alias(name)
            if aliases.setdefault(alias, technician) != technician:
                raise ValueError("同一个维修人名称不能对应多个 QQ 号")
    return RepairSettings(enabled, url, WEEKDAYS.index(weekday), time.fromisoformat(raw_time), aliases)
