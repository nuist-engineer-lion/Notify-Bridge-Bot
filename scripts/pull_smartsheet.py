"""Download a publicly readable Tencent Docs Smartsheet view as JSON."""

import argparse
import json
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.repairs.smartsheet import PullError, pull_view


def main() -> int:
    parser = argparse.ArgumentParser(description="从可匿名读取的腾讯文档智能表格拉取当前视图")
    parser.add_argument("url", help="腾讯文档智能表格分享链接")
    parser.add_argument("--output", type=Path, help="JSON 路径，默认 archives/smartsheet/<文档 ID>.json")
    args = parser.parse_args()
    try:
        snapshot = pull_view(args.url)
        output = args.output or Path("archives/smartsheet") / f"{snapshot['document_id']}.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent) as directory:
            temporary = Path(directory) / output.name
            temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(output)
    except (OSError, PullError) as exc:
        print(f"拉取失败：{exc}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, zlib.error):
        print("拉取失败：腾讯文档返回的数据格式与预期不符", file=sys.stderr)
        return 1

    print(f"已拉取 {snapshot['title']}，版本 {snapshot['revision']}，"
          f"{len(snapshot['records'])} 条记录、{len(snapshot['fields'])} 个字段，已保存到 {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
