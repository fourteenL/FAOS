"""FAOS 定制价差吃价算法：每腿独立滑点 + 报单价格类型 + 平仓显式今昨拆分。

vnpy_spreadtrading.SpreadTakerAlgo 的两腿共用 send_leg_order 出口，此处重写它，
按 vt_symbol 区分 A 腿（主动）用 extra["slip_a"]、B 腿（被动）用 extra["slip_b"]。
报单类型：对手价（默认）/排队价/最新价/市价（以对手价+滑点限价实现）。

平仓今昨拆分（2026-10-19 定稿，修平仓归属错位）：extra["close_split"] 携带
SpreadService 按策略账本算好的 {vt_symbol: {"yd": n, "td": m}}，发送时先平昨
（上期所平今费率高）后期、显式指定 Offset 绕过账户级净仓转换；撤单追价重发时
按本算法已成交的今/昨量（on_trade 累计）重算剩余；计划外的量回落账户级。
"""

from dataclasses import asdict, dataclass
from datetime import datetime

from vnpy.trader.constant import Direction, Offset, OrderType, Status
from vnpy.trader.object import OrderRequest
from vnpy.trader.utility import round_to
from vnpy_spreadtrading import APP_NAME
from vnpy_spreadtrading.algo import SpreadTakerAlgo
from vnpy_spreadtrading.base import AlgoItem

_FINAL_STATUS = {Status.ALLTRADED, Status.CANCELLED, Status.REJECTED}


def leg_order_price(tick, pricetick: float, slip: int, order_type: str, side: str) -> float:
    """腿委托定价。side: "buy"|"sell"；未知类型回落对手价。挂价=排队价。"""
    if order_type in ("挂价", "排队价"):
        return tick.bid_price_1 if side == "buy" else tick.ask_price_1
    if order_type == "最新价":
        base = tick.last_price or (tick.ask_price_1 if side == "buy" else tick.bid_price_1)
        return base + pricetick * slip if side == "buy" else base - pricetick * slip
    # 对手价 / 市价（市价以对手价+滑点限价实现）
    return tick.ask_price_1 + pricetick * slip if side == "buy" else tick.bid_price_1 - pricetick * slip


@dataclass
class FaosAlgoItem(AlgoItem):
    """带逐跳计数的算法快照：chase_a/chase_b = 该腿委托已发出次数（首报+每次追价）。

    leg_max_traded = 腿部最大成交量（2026-10-28）：价差口径 traded_volume=两腿
    取小，A 成交 B 未成交时为 0——单腿敞口检测（看门狗重挂/停止告警）必须按
    腿部最大成交判定（10-28 夜盘 #27 A 腿平昨 1 成交、B 腿 300s 未成交被停，
    traded=0 → 敞口警告没弹、看门狗误当零成交尝试重挂）。
    leg_min_traded = 腿部最小成交量（2026-11-02）：全部成交但腿不齐（A 3/B 2）
    时价差口径已达 traded，仍需告警敞口。hedge_shortfall = 补拆后仍缺的对冲量。
    first_fill_time = 首笔成交时间（2026-11-19：交易所时间戳，对齐无限易成交
    时间——旧版开仓时间=算法启动时间，慢成交时对不上，11-19 实证差 50 秒）。"""

    chase_a: int = 0
    chase_b: int = 0
    leg_max_traded: float = 0.0
    leg_min_traded: float = 0.0
    hedge_shortfall: float = 0.0
    first_fill_time: str = ""


class FaosTakerAlgo(SpreadTakerAlgo):
    """按腿滑点与报单类型定价的吃价算法；平仓按策略账本显式拆平今/平昨。"""

    algo_name: str = "FaosTaker"

    def __init__(self, algo_engine, algoid, spread, direction, price, volume,
                 payup, interval, lock, extra):
        # 基类 __init__（vnpy_spreadtrading 1.4.0）不保存 extra，此处自存
        super().__init__(algo_engine, algoid, spread, direction, price, volume,
                         payup, interval, lock, extra)
        self.extra = extra or {}
        self.leg_sends: dict[str, int] = {}
        self.leg_offset_done: dict[str, dict] = {}  # vt_symbol -> {"td","yd"} 本算法已成交今/昨量
        self.hedge_shortfall: float = 0.0  # 对冲缺口（补拆后柜台仍无可平的量，敞口口径）
        self.first_fill_time: str = ""  # 首笔成交时间 HH:MM:SS（交易所时间戳）

    def _slip_for(self, vt_symbol: str) -> int:
        extra = self.extra or {}
        slip = extra.get("slip_a") if vt_symbol == self.spread.active_leg.vt_symbol else extra.get("slip_b")
        return slip if slip is not None else self.payup

    def _order_type_for(self, vt_symbol: str) -> str:
        extra = self.extra or {}
        ot = extra.get("order_type_a") if vt_symbol == self.spread.active_leg.vt_symbol else extra.get("order_type_b")
        return ot or "对手价"

    def get_item(self) -> AlgoItem:
        base = super().get_item()
        active = self.spread.active_leg.vt_symbol
        passive_total = sum(n for sym, n in self.leg_sends.items() if sym != active)
        leg_vals = [float(v) for v in self.leg_traded.values()] or [0.0]
        return FaosAlgoItem(**asdict(base), chase_a=self.leg_sends.get(active, 0),
                            chase_b=passive_total,
                            leg_max_traded=max(leg_vals), leg_min_traded=min(leg_vals),
                            hedge_shortfall=float(getattr(self, "hedge_shortfall", 0)),
                            first_fill_time=self.first_fill_time)

    def take_active_leg(self) -> None:
        """主动腿一次报全量（2026-10-20 夜盘实证：基类按盘口量分轮——单份 2 被
        拆成 1+1 两轮报单凑）。限价追价模式下超盘口量可排队/追价，无需分轮；
        B 腿对冲按 A 成交量一次全量发。"""
        active_symbol = self.spread.active_leg.vt_symbol
        spread_volume_left = self.target - self.traded
        leg_order_volume = self.spread.calculate_leg_volume(active_symbol, spread_volume_left)
        if leg_order_volume:
            self.send_leg_order(active_symbol, leg_order_volume)

    def on_tick(self, tick) -> None:
        """停止=真停（2026-10-20 用户实证「停不下来」）：基类停止后仍继续补被动腿
        直到对冲完成（无限易挂单不断），此处停止后不再发任何新单——残留单腿敞口
        由 SpreadService 部分成交提醒点名，人工处理。"""
        if self.stopped:
            return
        super().on_tick(tick)

    def on_order(self, order) -> None:
        if self.stopped:
            return  # 停止后撤单回报不再触发补腿
        super().on_order(order)

    def check_algo_cancelled(self) -> None:
        """停止即终结（不等对冲完成——基类条件含 is_hedge_finished 会永远停不下来）。"""
        from vnpy.trader.constant import Status as _Status

        if self.stopped and self.is_order_finished():
            self.status = _Status.CANCELLED
            self.write_log("算法已停止（停止即终结，不再补腿；未对冲敞口请人工核对）")
            self.put_event()

    # 注意：**不覆写 update_order 提前移除 ALLTRADED 委托**（2026-10-23 定稿）。
    # 2026-10-21 曾加「委托终结即移出在途」防「卡执行中」，但委托全成交回报可能
    # 先于成交回报到达——该间隙 is_order_finished 变真导致对冲腿重复下单
    # （10-22 夜 B 腿买 2 次实证）。回到 vnpy 基类结算（成交回报驱动移出），
    # 极端缺成交回报的场景由 300 秒看门狗超时兜底停止。

    def cancel_leg_order(self, vt_symbol: str) -> None:
        """撤在途委托（已终结的跳过：CTP 错误 26「报单已全成交或已撤销，不能再撤」）。"""
        for vt_orderid in list(self.leg_orders.get(vt_symbol, [])):
            order = self.orders.get(vt_orderid)
            if order is not None and order.status in _FINAL_STATUS:
                ids = self.leg_orders.get(vt_symbol)
                if ids and vt_orderid in ids:
                    ids.remove(vt_orderid)
                continue
            self.algo_engine.cancel_order(self, vt_orderid)

    def on_trade(self, trade) -> None:
        """平仓拆分算法：按成交 Offset 累计本算法已成交的今/昨量（重发时重算剩余）；
        首笔成交记录交易所时间戳（开仓时间展示，2026-11-19 对齐无限易）。"""
        if not self.first_fill_time:
            dt = trade.datetime or datetime.now()
            self.first_fill_time = dt.strftime("%H:%M:%S") if hasattr(dt, "strftime") else str(dt)
        plan = (self.extra or {}).get("close_split", {})
        if trade.vt_symbol not in plan:
            return
        off = str(getattr(trade.offset, "value", trade.offset))
        done = self.leg_offset_done.setdefault(trade.vt_symbol, {"td": 0.0, "yd": 0.0})
        if "昨" in off or "yesterday" in off.lower():
            done["yd"] += trade.volume
        elif "今" in off or "today" in off.lower():
            done["td"] += trade.volume

    def send_leg_order(self, vt_symbol: str, leg_volume: float) -> None:
        leg = self.spread.legs[vt_symbol]
        leg_tick = self.get_tick(vt_symbol)
        leg_contract = self.get_contract(vt_symbol)
        if not (leg_tick and leg_contract):
            return
        if leg_volume == 0:
            return
        slip = self._slip_for(vt_symbol)
        order_type = self._order_type_for(vt_symbol)
        self.leg_sends[vt_symbol] = self.leg_sends.get(vt_symbol, 0) + 1
        if leg_volume > 0:
            price = leg_order_price(leg_tick, leg_contract.pricetick, slip, order_type, "buy")
            direction = Direction.LONG
        else:
            price = leg_order_price(leg_tick, leg_contract.pricetick, slip, order_type, "sell")
            direction = Direction.SHORT
        plan_map = (self.extra or {}).get("close_split")
        plan = plan_map.get(vt_symbol) if plan_map else None
        vol = abs(leg_volume)
        if plan_map is not None and plan is None:
            # 平仓模式下腿无拆分计划（异常形态）→ 不发单（防净仓转换乱仓）
            self.write_log(f"平仓腿 {vt_symbol} 无拆分计划，不发单（防净仓转换乱仓）")
            return
        if plan:
            # 剩余计划 = 初始拆分 − 本算法已成交今/昨；先昨后期
            done = self.leg_offset_done.get(vt_symbol, {"td": 0.0, "yd": 0.0})
            yd_left = max(0.0, plan["yd"] - done["yd"])
            td_left = max(0.0, plan["td"] - done["td"])
            yd_use = min(yd_left, vol)
            td_use = min(td_left, vol - yd_use)
            overflow = vol - yd_use - td_use
            if overflow > 1e-9:
                # 对冲缺口（2026-11-02 夜盘 #29 实证：并发平仓下初始拆分被别的
                # 策略抢先消耗，B 腿计划 < A 已成交 → 敞口干等 300s）：按柜台
                # 实时可用补拆——缺口=本算法 A 已成交的对冲欠账，属本策略必平量
                # （不管柜台那笔仓账本归属记在谁家，实物对冲是本分），先昨后今。
                fill_yd, fill_td, still = self._counterpart_fill(vt_symbol, direction, overflow)
                yd_use += fill_yd
                td_use += fill_td
                overflow = still
            if overflow > 1e-9:
                # 补拆后仍缺（柜台实无可平）→ 先发计划内/补拆量，再立即停止
                # （不等 300s 看门狗）：CANCELLED → 服务层单腿敞口告警立即弹出
                self.hedge_shortfall = round(self.hedge_shortfall + overflow, 6)
                self.write_log(f"对冲缺口 {overflow:g} 手且柜台无可平，发完已有计划后"
                               f"立即停止算法（敞口请人工核对 {vt_symbol}）")
                pending_stop = True
            else:
                pending_stop = False
            if yd_use > 0:
                self._send_offset_order(vt_symbol, price, yd_use, direction, Offset.CLOSEYESTERDAY)
            if td_use > 0:
                self._send_offset_order(vt_symbol, price, td_use, direction, Offset.CLOSETODAY)
            if pending_stop:
                self.stop()  # 发单后置 stopped（_send_offset_order 拦 stopped 主动腿）
            return
        # 开仓全显式 OPEN（2026-10-26 用户定稿）：绕过账户级 lock/净仓转换——
        # 上期所 lock 转换会「先平对向昨仓再开」，吃掉共享腿他策略/隔夜持仓；
        # OPEN 原样发柜台=SHFE 双向持仓真锁仓（10-19 开平语义终稿）
        self._send_offset_order(vt_symbol, price, vol, direction, Offset.OPEN)

    def _counterpart_fill(self, vt_symbol: str, direction, need: float):
        """按柜台实时可用补拆对冲缺口：返回 (补平昨, 补平今, 仍缺)。

        可用=OffsetConverter 该腿**对向方向**的持仓（扣冻结）；不可得（fake/异常）
        → (0, 0, need)（不补不误停，兼容 fake 测试环境）。"""
        try:
            converter = self.algo_engine.main_engine.get_converter("CTP")
            h = converter.holdings.get(vt_symbol)
            if h is None:
                return 0.0, 0.0, need
            opp = "long" if direction == Direction.SHORT else "short"
            yd = max(0.0, float(getattr(h, f"{opp}_yd", 0) - getattr(h, f"{opp}_yd_frozen", 0)))
            td = max(0.0, float(getattr(h, f"{opp}_td", 0) - getattr(h, f"{opp}_td_frozen", 0)))
        except Exception:
            return 0.0, 0.0, need
        yd_use = min(yd, need)
        td_use = min(td, need - yd_use)
        return yd_use, td_use, round(need - yd_use - td_use, 6)

    def _send_offset_order(self, vt_symbol: str, price: float, volume: float,
                           direction, offset) -> None:
        """显式今昨平仓委托：绕过账户级净仓转换直接指定 Offset（策略账本拆分）。

        复刻 AlgoEngine.send_order 的登记（order_algo_map / 价差委托映射 / oms），
        保证算法收到该委托的回报事件（update_order/update_trade）与撤单路由正常。"""
        if self.stopped and vt_symbol == self.spread.active_leg.vt_symbol:
            return  # 停止中禁主动腿发新单（对齐基类 send_order）
        contract = self.get_contract(vt_symbol)
        if contract is None:
            return
        if getattr(contract, "min_volume", 0):
            volume = round_to(volume, contract.min_volume)
        price = round_to(price, contract.pricetick)
        tick = self.get_tick(vt_symbol)
        if tick:
            if direction == Direction.LONG and tick.limit_up:
                price = min(price, tick.limit_up)
            elif direction == Direction.SHORT and tick.limit_down:
                price = max(price, tick.limit_down)
        req = OrderRequest(
            symbol=contract.symbol, exchange=contract.exchange,
            direction=direction, offset=offset, type=OrderType.LIMIT,
            price=price, volume=volume,
            reference=f"{APP_NAME}_{self.spread_name}",
        )
        engine = self.algo_engine
        vt_orderid = engine.main_engine.send_order(req, contract.gateway_name)
        if not vt_orderid:
            return
        engine.main_engine.update_order_request(req, vt_orderid, contract.gateway_name)
        engine.order_algo_map[vt_orderid] = self
        engine.data_engine.update_order_spread_map(vt_orderid, self.spread)
        self.leg_orders[vt_symbol].append(vt_orderid)
        off_zh = "平昨" if offset == Offset.CLOSEYESTERDAY else "平今"
        self.write_log(f"发出委托[{vt_orderid}]，{vt_symbol}，"
                       f"{getattr(direction, 'value', direction)}，{off_zh}，{volume}@{price}")
