"""策略领域模型。"""

import enum
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, computed_field, model_validator


class TriggerAction(str, enum.Enum):
    open_short = "open_short"    # 空开：卖A买B，触发条件 空开>=X
    open_long = "open_long"      # 多开：买A卖B，触发条件 多开<=X
    close_short = "close_short"  # 空平：买回价差对冲空头，触发条件 空平<=X
    close_long = "close_long"    # 多平：卖出价差对冲多头，触发条件 空开>=X


class SpreadQuote(BaseModel):
    """四向价差（本地由两腿 tick 合成；short_open≡long_cover、long_open≡short_cover）。"""

    short_open: float
    long_open: float
    short_cover: float
    long_cover: float


class StrategyStatus(str, enum.Enum):
    unsubscribed = "unsubscribed"  # 未订阅
    pending = "pending"            # 等待行情
    active = "active"              # 空闲（已订阅）
    armed = "armed"                # 监控中（有未触发的开仓触发单）
    executing = "executing"        # 执行中（价差算法运行）
    stopped = "stopped"            # 已停止


class Trigger(BaseModel):
    trigger_id: str
    action: TriggerAction
    spread: float
    lots: float
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    is_close: bool = False  # 平仓按钮通道（净仓对冲+平仓文案）；普通挂单一律锁仓正常开仓
    stop_loss: bool = False  # 止损平仓标记（2026-12-15）：跳过开平配对校验（允许亏损价差平仓）
    rearm_count: int = 0  # 超时自动重挂次数（看门狗重挂时累加；前端显示「已重挂 N 次」）


class Strategy(BaseModel):
    id: int
    leg_a: str
    leg_b: str
    product: Optional[str] = None
    single_lots: float = 1
    total_lots: float = 1
    status: StrategyStatus = StrategyStatus.unsubscribed
    triggers: list[Trigger] = []
    held_units: float = 0  # 已开价差净份数（=多头份-空头份；锁仓时双向并存净额会归零）
    held_long_units: float = 0   # 多头价差份（做多开仓累计，2026-10-20：锁仓可见——净额口径表达不了双向持仓）
    held_short_units: float = 0  # 空头价差份（做空开仓累计）
    active_algos: list[str] = []
    executing_action: Optional[str] = None  # 执行中的动作（挂单→执行→成交全程方向可见；算法结束清除）
    # 人工填入的策略价差（行情推送退役后差价来源=手动；下单时自动保存到对应字段）
    manual_open_short: Optional[float] = None
    manual_open_long: Optional[float] = None
    manual_close_short: Optional[float] = None
    manual_close_long: Optional[float] = None
    max_cancels_a: int = 2000  # A 腿撤单上限（风控：超限拒挂新单；策略管理面板可配）
    cancel_count_a: int = 0  # A 腿已撤销委托累计（CTP 回报驱动，持久化）
    cancelled_orderids: list[str] = []  # 已计数的撤单单号（去重；重启后从持久化值继续）
    # 撤单数归属交易日（2026-10-31 用户定稿：自记当天的撤单数）——跨交易日
    # 自动清零（夜盘 21:00 后归次日，与账本 book_day 同一口径）；""=旧数据未锚定
    cancel_count_day: str = ""
    sort_key: float = 0  # 自定义排序键（创建追加递增；表格 ↑↓ 与邻位交换）
    slip_a: int = 0  # A 腿（主动）滑点，跳（挂价排队默认不加滑点）
    slip_b: int = 100  # B 腿（被动）滑点，跳（对冲快速成交）
    order_type_a: str = "挂价"  # A 腿报单类型：挂价(排队)/对手价/最新价/市价
    order_type_b: str = "对手价"  # B 腿报单类型
    # 策略级今昨账本（2026-10-19 定稿，修复平仓归属错位）：本策略自身成交累计的
    # 各腿今/昨手数（手，非份）——平仓按此显式拆平今/平昨单，不再按账户聚合仓拆
    # （共享主力腿的两策略各自平仓时账户级拆分会错吃对方的今昨仓）。
    # 结构：{腿裸符号: {long_td, long_yd, short_td, short_yd}}
    leg_book: dict = {}
    book_day: str = ""  # 账本归属交易日（"YYYY-MM-DD"，夜盘 21:00 后归次日）；跨日自动 td→yd
    # 自动开平循环（2026-11-21 用户需求）：勾选后该方向开仓全部成交 → 自动按
    # 保存的平仓差价挂平仓单；平仓全部成交 → 自动按保存的开仓差价再挂开仓单；
    # 循环直到手动停止/撤单/算法未全部成交（断链告警）。方向独立（做空/做多可各自开启）
    auto_cycle_short: bool = False
    auto_cycle_long: bool = False

    @model_validator(mode="before")
    @classmethod
    def _migrate_order_type(cls, data):
        """旧记录迁移：统一 order_type 拆 A/B 两字段；held_units 净额拆双向份（锁仓可见）。"""
        if isinstance(data, dict):
            if "order_type" in data:
                old = data.pop("order_type")
                data.setdefault("order_type_a", old)
                data.setdefault("order_type_b", old)
            if "held_long_units" not in data and "held_units" in data:
                held = float(data.get("held_units") or 0)
                data["held_long_units"] = max(held, 0)
                data["held_short_units"] = max(-held, 0)
        return data
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pair(self) -> str:
        return f"{self.leg_a}&{self.leg_b}"
