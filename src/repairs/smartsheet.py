"""Read a publicly accessible Tencent Docs Smartsheet view."""

import base64
import http.cookiejar
import json
import re
import zlib
from html import unescape
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, OpenerDirector, Request, build_opener


OPEN_DOC_SCRIPT = re.compile(r'<script\b[^>]*\bid=["\']opendoc-jsonp["\'][^>]*\bsrc=["\']([^"\']+)')
JSONP = re.compile(r"\s*clientVarsCallback\((.*)\)\s*;?\s*", re.DOTALL)
SHEET_SCHEMA = 3005
RECORD_PAGE = 3028
FIELD_TYPES = {1: "text", 4: "datetime", 17: "select"}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_VIEW_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 10_000


class PullError(Exception):
    pass


def get_text(opener: OpenerDirector, url: str, *, referer: str | None = None) -> str:
    headers = {"Referer": referer} if referer else {}
    with opener.open(Request(url, headers=headers), timeout=20) as response:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise PullError("腾讯文档单次响应超过 4 MiB")
    return data.decode("utf-8")


def read_page(opener: OpenerDirector, endpoint: str, source: str, remaining: int) -> tuple[dict, dict, list, int]:
    match = JSONP.fullmatch(get_text(opener, endpoint, referer=source))
    if match is None:
        raise PullError("腾讯文档未返回预期的数据响应")
    client = json.loads(match[1])["clientVars"]
    if client["privilegeAttribute"].get("can_read") != 1:
        raise PullError("该链接未开放匿名读取权限")
    collab = client["collab_client_vars"]
    page, = collab["initialAttributedText"]["text"]
    count = page["total_record_count"]
    if type(count) is not int or not 0 <= count <= MAX_RECORDS:
        raise PullError(f"腾讯文档记录数无效或超过 {MAX_RECORDS:,} 条")
    encoded = page["smartsheet"]
    if not encoded:
        return client, page, [], remaining
    packed = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
    limit = min(MAX_PAGE_BYTES, remaining)
    decoder = zlib.decompressobj()
    try:
        expanded = decoder.decompress(packed, limit + 1)
    except zlib.error as exc:
        raise PullError("腾讯文档数据解压失败") from exc
    if len(expanded) > limit:
        raise PullError("腾讯文档解压数据超过大小限制（单页 4 MiB，整张视图 16 MiB）")
    if not decoder.eof:
        raise PullError("腾讯文档返回了不完整的压缩数据")
    operations = [operation for section in json.loads(expanded) for operation in section]
    return client, page, operations, remaining - len(expanded)


def read_value(cell: dict, field_type: int, options: dict[str, str]) -> str | int | list[str]:
    if cell["k30"] != field_type:
        raise PullError("单元格类型与字段类型不一致")
    if field_type == 1:
        return "".join(part["k2"] for part in cell["k1"])
    if field_type == 4:
        return int(cell["k4"])
    return [options[option] for option in cell["k17"]]


def document_id(source: str) -> str:
    url = urlsplit(source)
    document = re.fullmatch(r"/smartsheet/([a-zA-Z0-9_-]+)", url.path)
    if url.scheme != "https" or url.netloc != "docs.qq.com" or document is None:
        raise PullError("请输入 https://docs.qq.com/smartsheet/ 开头的腾讯文档分享链接")
    return document[1]


def pull_view(source: str) -> dict:
    doc_id = document_id(source)
    opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
    script = OPEN_DOC_SCRIPT.search(get_text(opener, source))
    if script is None:
        raise PullError("分享页没有提供数据入口，请确认此链接可匿名查看")
    endpoint = urlsplit(urljoin(source, unescape(script[1])))
    if (endpoint.scheme, endpoint.netloc, endpoint.path) != ("https", "docs.qq.com", "/dop-api/opendoc"):
        raise PullError("分享页返回了未知的数据入口")
    params = dict(parse_qsl(endpoint.query, keep_blank_values=True))
    if params.get("id") != doc_id or params.get("startrow") != "0":
        raise PullError("分享页返回的文档 ID 或起始页与预期不符")
    tab = params["tab"]
    view_id = params["viewId"]
    page_size = int(params["endrow"]) + 1
    if page_size <= 0:
        raise PullError("分享页返回了无效的分页范围")

    client, page, operations, remaining = read_page(opener, endpoint.geturl(), source, MAX_VIEW_BYTES)
    title = client["title"]
    revision = client["collab_client_vars"]["rev"]
    count = page["total_record_count"]
    schema, = [op["c"]["k3"] for op in operations if op["t"] == SHEET_SCHEMA and op["c"]["k1"] == tab]
    view, = [view for view in schema["k4"] if view["k30"] == view_id]
    # The view defines record and field order. Operation maps are unordered.
    record_ids, field_ids = view["k1"]["k1"], view["k1"]["k2"]
    if len(record_ids) != count or len(set(record_ids)) != count:
        raise PullError("视图记录清单与腾讯文档返回的记录数不符")

    fields = []
    field_specs = {}
    for field_id in field_ids:
        field = schema["k3"][field_id]
        field_type = field["k31"]
        if field_type not in FIELD_TYPES:
            raise PullError(f"当前脚本不支持字段类型 {field_type}")
        fields.append({"id": field_id, "name": field["k30"], "type": FIELD_TYPES[field_type]})
        options = {item["k1"]: item["k2"] for item in field["k17"]["k3"]} if field_type == 17 else {}
        field_specs[field_id] = field_type, options

    records = []
    for start in range(0, count, page_size):
        end = min(start + page_size, count) - 1
        if start:
            params.update(startrow=str(start), endrow=str(end))
            page_url = endpoint._replace(query=urlencode(params)).geturl()
            client, page, operations, remaining = read_page(opener, page_url, source, remaining)
        if client["collab_client_vars"]["rev"] != revision or page["total_record_count"] != count:
            raise PullError("分页期间表格版本或记录数发生变化，请重试")
        if (page["start_row_index"], page["end_row_index"]) != (start, end):
            raise PullError("腾讯文档返回的分页范围与请求不符")

        rows = {}
        for op in operations:
            if op["t"] == RECORD_PAGE and op["c"]["k1"] == tab:
                batch = op["c"]["k2"]["k1"]
                if rows.keys() & batch.keys():
                    raise PullError("同一页返回了重复记录")
                rows.update(batch)
        expected_ids = record_ids[start:end + 1]
        if rows.keys() != set(expected_ids):
            raise PullError("分页结果与视图记录清单不符")
        for record_id in expected_ids:
            cells = rows[record_id]["k1"]
            values = {
                field_id: read_value(cells[field_id], field_type, options) if field_id in cells else None
                for field_id, (field_type, options) in field_specs.items()
            }
            records.append({"id": record_id, "values": values})

    return {
        "document_id": doc_id,
        "title": title,
        "sheet_id": tab,
        "view_id": view_id,
        "view_name": view["k31"],
        "revision": revision,
        "fields": fields,
        "records": records,
    }
