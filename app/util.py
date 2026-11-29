"""时间与 MAC 地址的解析 / 规范化工具。"""
from __future__ import annotations

import re
from datetime import datetime, timezone

_HEX12 = re.compile(r"^[0-9a-fA-F]{12}$")


def parse_time(value) -> float:
    """ISO 8601 字符串 -> epoch 秒。裸时间（无时区）按 UTC 处理。"""
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"无效的时间格式（需要 ISO 8601）: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def fmt_time(ts: float) -> str:
    """epoch 秒 -> UTC ISO 8601 字符串（Z 结尾）。"""
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def normalize_mac(mac: str) -> str:
    """接受 00:11:22:33:44:55 / 00-11-22-33-44-55 / 0011.2233.4455 / 001122334455
    等写法，统一规范为小写冒号分隔形式。非法输入抛 ValueError。"""
    digits = re.sub(r"[^0-9a-fA-F]", "", str(mac))
    if not _HEX12.match(digits):
        raise ValueError(f"无效的 MAC 地址: {mac!r}")
    digits = digits.lower()
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))
