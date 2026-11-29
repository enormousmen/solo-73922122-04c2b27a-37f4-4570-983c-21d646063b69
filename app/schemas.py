"""请求体的 Pydantic 模型（含输入规范化与校验）。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .util import normalize_mac, parse_time


def _strip(v):
    return v.strip() if isinstance(v, str) else v


class LinkIn(BaseModel):
    """登记一条端口接线（同一端口可多次登记，构成改接历史）。"""

    switch: str = Field(min_length=1, max_length=128)
    port: str = Field(min_length=1, max_length=128)
    link_type: Literal["terminal", "switch"]
    neighbor_switch: Optional[str] = Field(default=None, min_length=1, max_length=128)
    neighbor_port: Optional[str] = Field(default=None, min_length=1, max_length=128)
    effective_from: str = Field(description="接线生效时刻，ISO 8601")

    _strip_all = field_validator(
        "switch", "port", "neighbor_switch", "neighbor_port", mode="before"
    )(_strip)

    @field_validator("effective_from")
    @classmethod
    def _check_time(cls, v: str) -> str:
        parse_time(v)  # 非法格式在此抛 ValueError -> 422
        return v

    @model_validator(mode="after")
    def _check_neighbor(self):
        if self.link_type == "switch":
            if not self.neighbor_switch:
                raise ValueError("link_type=switch 时必须提供 neighbor_switch")
            if self.neighbor_switch == self.switch:
                raise ValueError("neighbor_switch 不能是本机")
        else:
            if self.neighbor_switch or self.neighbor_port:
                raise ValueError("link_type=terminal 时不应提供 neighbor_* 字段")
        return self


class MacEntryIn(BaseModel):
    mac: str
    vlan: int = Field(ge=1, le=4094)
    port: str = Field(min_length=1, max_length=128)

    _strip_port = field_validator("port", mode="before")(_strip)

    @field_validator("mac")
    @classmethod
    def _norm(cls, v: str) -> str:
        return normalize_mac(v)  # 非法 MAC 在此抛 ValueError -> 422


class MacTableIn(BaseModel):
    """补报一份 MAC 整表：采集时刻、到期时刻 + 全部表项。"""

    switch: str = Field(min_length=1, max_length=128)
    collected_at: str = Field(description="采集时刻，ISO 8601")
    expires_at: str = Field(description="到期时刻，ISO 8601")
    entries: list[MacEntryIn] = Field(default_factory=list)

    _strip_sw = field_validator("switch", mode="before")(_strip)

    @field_validator("collected_at", "expires_at")
    @classmethod
    def _check_time(cls, v: str) -> str:
        parse_time(v)
        return v

    @model_validator(mode="after")
    def _check_window(self):
        if parse_time(self.expires_at) <= parse_time(self.collected_at):
            raise ValueError("expires_at 必须晚于 collected_at")
        return self


class LocateIn(BaseModel):
    """定位请求：按 VLAN + MAC + 故障时刻，从汇聚交换机起逐跳追踪。"""

    mac: str
    vlan: int = Field(ge=1, le=4094)
    fault_time: str = Field(description="故障时刻，ISO 8601")
    start_switch: Optional[str] = Field(
        default=None, min_length=1, max_length=128,
        description="起始（汇聚）交换机；缺省用服务配置的 DEFAULT_START_SWITCH",
    )

    _strip_start = field_validator("start_switch", mode="before")(_strip)

    @field_validator("mac")
    @classmethod
    def _norm(cls, v: str) -> str:
        return normalize_mac(v)

    @field_validator("fault_time")
    @classmethod
    def _check_time(cls, v: str) -> str:
        parse_time(v)
        return v
