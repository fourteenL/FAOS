"""价差执行服务：SpreadData 定义 + SpreadTaker 算法执行器（SpreadExecutor 实现）。

- 每策略一个 SpreadData：price_formula "A-B"，A 腿主动（吃价追价），B 腿（主力）被动对冲
- execute()：CTP 未就绪返回 None（触发单挂起）；否则 start_algo
- EVENT_SPREAD_ALGO 事件 → 推前端；算法结束 → held_units 累计 + monitor.on_algo_finished
"""

from dataclasses import asdict
from typing import Optional

from vnpy.trader.constant import Direction, Status
from vnpy.trader.event import EVENT_ORDER, EVENT_TRADE
from vnpy_spreadtrading import APP_NAME
from vnpy_spreadtrading.base import EVENT_SPREAD_ALGO, AlgoItem, LegData, SpreadData

from faos_app.models import Strategy, TriggerAction

_FINISHED_STATUS = {Status.ALLTRADED, Status.CANCELLED, Status.REJECTED}
_ACTION_DIRECTION = {
    TriggerAction.open_long: Direction.LONG,
    TriggerAction.open_short: Direction.SHORT,
    TriggerAction.close_short: Direction.LONG,
    TriggerAction.close_long: Direction.SHORT,
}

_ACTION_DONE_NOTICE = {
    TriggerAction.open_short: "做空成功（成交 {v:.0f} 份）",
    TriggerAction.open_long: "做多成功（成交 {v:.0f} 份）",
    TriggerAction.close_short: "空平成功（买回 {v:.0f} 份）",
    TriggerAction.close_long: "多平成功（卖出 {v:.0f} 份）",
}


def vt_symbol_of(symbol: str) -> str:
    """裸合约号 → vnpy vt_symbol（上期所）。"""
    return symbol if "." in symbol else f"{symbol}.SHFE"


class SpreadService:
    def __init__(self, ctp, push, algo_settings, engine=None, event_engine=None,
                 monitor=None, store=None, portal=None):
        self._ctp = ctp
        self._push = push
        self._algo = algo_settings
        self._engine = engine
        self._store = store
        self._monitor = monitor
        self._portal = portal
        self._spreads: dict[str, SpreadData] = {}
        self._algo_started: dict[str, float] = {}  # I8 看门狗: algoid -> 启动时刻
        self._algo_walltime: dict[str, str] = {}  # algoid -> 开仓时间 HH:MM:SS（快照展示）
        self._strategy_stopper = None  # 触限急停回调（main 注入 manager.stop）
        self._cap_halted: set = set()  # 已触限急停的策略（新算法启动成功后复位）
        self._algo_direction: dict[str, object] = {}  # algoid -> Direction（方向停止用）
        self._algo_action: dict[str, object] = {}  # algoid -> TriggerAction（成功通知文案用）
        self._algo_close_mark: dict[str, bool] = {}  # algoid -> 是否平仓单（反向开仓，通知文案用）
        self._algo_rearm: dict = {}   # algoid -> (strategy_id, action, spread, lots) 看门狗超时重挂用
        self._algo_traded: dict[str, float] = {}  # algoid -> 已成交量（重挂判定）
        self._rearm_fn = None  # 超时重挂回调（main 注入 manager.place_trigger）
        self._algo_latest: dict[str, "AlgoItem"] = {}  # pair -> 最新算法快照（追价文案用）
        self._algo_wait_warned: set = set()  # pair -> 已告警（盘口停滞提醒一次性）
        # 策略级今昨账本（2026-10-19 定稿，修平仓归属错位）：本策略算法成交入账。
        # 归属：算法委托 reference="SpreadTrading_{pair}" → 委托号→pair 映射 → 成交入账。
        self._order_pair: dict[str, str] = {}  # vt_orderid -> pair（算法委托）
        self._booked_tradeids: set = set()  # 已入账成交号（事件重放去重）
        self._stopping_orders: set = set()  # 主动撤（停止/超时/急停/退出/清理）的委托号——撤单数不计
        self._manual_orders: set = set()  # 手动单（今昨仓管理平仓，2026-11-11）：不计撤单风控、成交后重算价差份数
        self._rearm_counts: dict = {}  # (sid, action, spread) → 连续超时重挂次数（通知/日志可见）
        if event_engine is not None:
            self._install_algo_class()
            event_engine.register(EVENT_SPREAD_ALGO, self._wrap_algo_handler)
            event_engine.register(EVENT_ORDER, self._wrap_algo_handler)
            event_engine.register(EVENT_TRADE, self._wrap_algo_handler)

    def attach(self, engine, event_engine) -> None:
        """main.py 装配时注入真实 SpreadEngine（add_app 返回值）。"""
        self._engine = engine
        self._install_algo_class()
        event_engine.register(EVENT_SPREAD_ALGO, self._wrap_algo_handler)
        event_engine.register(EVENT_ORDER, self._wrap_algo_handler)
        event_engine.register(EVENT_TRADE, self._wrap_algo_handler)

    def _install_algo_class(self) -> None:
        """用 FAOS 定制算法（每腿滑点/报单类型）替换默认 SpreadTaker。"""
        from faos_app.spread_algo import FaosTakerAlgo

        if self._engine is None:
            return
        if hasattr(self._engine, "algo_engine"):
            self._engine.algo_engine.algo_class = FaosTakerAlgo  # 真实 SpreadEngine
        elif hasattr(self._engine, "algo_class"):
            self._engine.algo_class = FaosTakerAlgo  # 测试 FakeEngine

    def _wrap_algo_handler(self, event) -> None:
        """vnpy 事件线程：解包 Event.data；有 portal 时串行化到 portal 线程处理。"""
        try:
            item = getattr(event, "data", event)
            if self._portal is not None:
                self._portal.start_task_soon(self._process_algo_event, item)
            else:
                self._process_algo_event(item)
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_ALGO_HANDLER_FAIL {e}")

    # -- SpreadData ---------------------------------------------------------

    def ensure_spread(self, strategy: Strategy) -> SpreadData:
        spread = self._spreads.get(strategy.pair)
        if spread is not None:
            return spread
        leg_a, leg_b = vt_symbol_of(strategy.leg_a), vt_symbol_of(strategy.leg_b)
        if self._engine is not None:
            # 真实 SpreadDataEngine.add_spread 以设置字典入参并自行构造/注册 SpreadData
            # （save=False：策略唯一事实源是 strategies.json，不让引擎再持久化一份）
            self._install_algo_class()
            self._engine.add_spread(
                strategy.pair,
                [
                    {"vt_symbol": leg_a, "variable": "A", "trading_direction": 1, "trading_multiplier": 1},
                    {"vt_symbol": leg_b, "variable": "B", "trading_direction": -1, "trading_multiplier": -1},
                ],
                "A-B", leg_a, 1, save=False,
            )
            # 真实 SpreadEngine 的注册表在其 data_engine 上（Fake 直挂自身）
            data_engine = getattr(self._engine, "data_engine", self._engine)
            spread = data_engine.spreads[strategy.pair]
        else:
            leg_a_data, leg_b_data = LegData(leg_a), LegData(leg_b)
            spread = SpreadData(
                name=strategy.pair,
                legs=[leg_a_data, leg_b_data],
                variable_symbols={"A": leg_a, "B": leg_b},
                variable_directions={"A": 1, "B": -1},
                price_formula="A-B",
                trading_multipliers={leg_a: 1, leg_b: -1},
                active_symbol=leg_a,
                min_volume=1,
            )
        self._spreads[strategy.pair] = spread
        self._ctp.subscribe_symbols([leg_a, leg_b])
        return spread

    def set_strategy_stopper(self, fn) -> None:
        """触限急停回调（main 注入 manager.stop：撤触发单+停算法+状态复位）。"""
        self._strategy_stopper = fn

    def _halt_on_cap(self, strategy: Strategy) -> None:
        """A 腿撤单触限急停（2026-10-14 用户定稿）：只弹窗拒新单不够——追价挂单
        还留在柜台；须马上停止策略并撤销两腿全部活动委托（他策略的挂单不动）。"""
        if strategy.id in self._cap_halted:
            return
        self._cap_halted.add(strategy.id)
        from faos_app.log import log

        log(f"FAOS_CANCEL_CAP_HALT #{strategy.id} {strategy.pair} "
            f"撤单 {strategy.cancel_count_a}/{strategy.max_cancels_a}")
        if self._strategy_stopper is not None:
            try:
                self._strategy_stopper(strategy.id)
            except Exception as e:
                log(f"FAOS_CANCEL_CAP_HALT_FAIL #{strategy.id} {e}")
        self.mark_stopping_orders([strategy.pair])
        cancelled = 0
        for leg in (strategy.leg_a, strategy.leg_b):
            sym = vt_symbol_of(leg)
            for o in list(self._ctp.get_all_active_orders()):
                if o.vt_symbol != sym:
                    continue
                try:
                    self._ctp.cancel_order(o.vt_orderid)
                    cancelled += 1
                except Exception:
                    pass
        self._push.notice(
            "error",
            f"策略 #{strategy.id} A 腿撤单达上限 {strategy.max_cancels_a}，"
            f"已停止策略并撤销 {cancelled} 笔挂单（持仓保留）；"
            "请检查行情/追价参数后调大上限再重新挂单")

    # -- SpreadExecutor -------------------------------------------------------

    def execute(self, strategy: Strategy, trigger) -> Optional[str]:
        if strategy.cancel_count_a >= strategy.max_cancels_a:
            raise ValueError(
                f"A 腿撤单已达上限 {strategy.max_cancels_a}（当前 {strategy.cancel_count_a}），"
                "暂停下单，请检查行情/参数后在策略管理调整上限")
        if not self._ctp.is_ready():
            return None
        self.ensure_spread(strategy)
        if self._engine is None:
            return None
        import time as _time

        # 平仓通道=按钮专用（2026-10-16 定稿修订）：按挂单 is_close 标记判定，
        # 不再看方向与持仓的关系——手动反向挂单=正常开仓（锁仓，不净任何持仓）
        closing = bool(getattr(trigger, "is_close", False))
        # 开平发单语义（2026-10-26 用户定稿，退役账户级转换介入）：vnpy lock
        # 转换在上期所「先平对向昨仓再开」，会吃掉共享腿他策略/隔夜持仓
        # （10-23 加预检拦截 → 10-26 夜盘风暴实证拦截本身与业务冲突且挡不住
        # 竞态）——开仓一律显式 Offset.OPEN 原样发柜台（SHFE 双向持仓=真锁仓，
        # 10-19 终稿语义保留），由 FaosTakerAlgo 全量接管发单偏移。
        # 平仓按柜台实际显式拆平今/平昨（见 _plan_close_split），溢出不发。
        extra = {
            "slip_a": strategy.slip_a,
            "slip_b": strategy.slip_b,
            "order_type_a": strategy.order_type_a,
            "order_type_b": strategy.order_type_b,
        }
        volume = trigger.lots
        if closing:
            split, send_total = self._plan_close_split(strategy, trigger)
            if split is None:
                raise ValueError("柜台持仓不可知，拒绝平仓（防净仓转换反手开新仓）")
            if not split or send_total <= 1e-9:
                raise ValueError("柜台无可平持仓（策略账本与柜台实际均为 0 或方向不符）"
                                 "——不为平仓反手开新仓")
            extra["close_split"] = split
            volume = send_total
        algoid: str = self._engine.start_algo(
            spread_name=strategy.pair,
            direction=_ACTION_DIRECTION[trigger.action],
            price=trigger.spread,
            volume=volume,
            payup=self._algo.payup,
            interval=self._algo.interval,
            lock=not closing,  # 基类签名保留；发单偏移已由 FaosTakerAlgo 显式指定，
                               # 账户级 lock/净仓转换不再介入任何腿
            extra=extra,
        )
        if algoid:
            self._algo_started[algoid] = _time.monotonic()
            self._algo_walltime[algoid] = _time.strftime("%H:%M:%S")  # 开仓时间（成交记录列表展示）
            self._algo_direction[algoid] = _ACTION_DIRECTION[trigger.action]
            self._algo_action[algoid] = trigger.action
            self._cap_halted.discard(strategy.id)  # 上限调大后恢复交易：急停标记复位
            self._algo_close_mark[algoid] = closing
            # 重挂要保留平仓通道身份（2026-10-21 修正：旧实现超时重挂把平仓单变成
            # 普通开仓单，会反向开新仓）
            self._algo_rearm[algoid] = (strategy.id, trigger.action, trigger.spread,
                                        trigger.lots, closing, bool(getattr(trigger, "stop_loss", False)))
            self._algo_traded[algoid] = 0
        return algoid or None

    def _position_book(self) -> Optional[dict]:
        """柜台实际持仓簿（**可用口径**）：vnpy OffsetConverter 增量持仓优先
        （与下单转换层同源，成交即时更新，无 OMS 2 秒查询快照竞态——2026-10-26
        夜盘「刚成交完读旧值放行事故单」实证）；**扣减冻结量**（在途平仓委托
        锁定的持仓，vnpy calculate_frozen 维护——2026-11-02 夜盘实证：#29 拆分
        时 #28 在途委托占着共享 ag2612 的量，不扣 frozen 会拆出对冲不了的缺口
        → 单腿敞口）；fake/异常回落 OMS 快照；两者都不可得返回 None。
        {vt_symbol: {long_td, long_yd, short_td, short_yd}}（各量 max(0, 可用)）。"""
        try:
            converter = self._ctp.main_engine.get_converter("CTP")
            out = {}
            for vt, h in (converter.holdings or {}).items():
                out[vt] = {
                    "long_td": max(0.0, float(h.long_td - getattr(h, "long_td_frozen", 0) or 0)),
                    "long_yd": max(0.0, float(h.long_yd - getattr(h, "long_yd_frozen", 0) or 0)),
                    "short_td": max(0.0, float(h.short_td - getattr(h, "short_td_frozen", 0) or 0)),
                    "short_yd": max(0.0, float(h.short_yd - getattr(h, "short_yd_frozen", 0) or 0)),
                }
            return out
        except Exception:
            pass
        try:
            from faos_app.leg_ops import account_position_book

            book = account_position_book(self._ctp.get_positions())
        except Exception:
            return None
        # 键名归一：account_position_book 产 *_today，统一成 PositionHolding 的 *_td
        return {vt: {k.replace("today", "td"): v for k, v in row.items()}
                for vt, row in book.items()}

    def account_close_pool(self, strategy: Strategy, action) -> Optional[float]:
        """账户实际可平份数（按策略两腿取两侧最小，2026-10-21；数据源 2026-10-26
        统一到 OffsetConverter）：策略账本为 0 时平仓按钮的兜底池——柜台有仓但
        FAOS 账本未记录（老策略/手动交易/账本漂移）时仍可平，避免「无限易明明
        有仓、FAOS 报无持仓」。"""
        if not self._ctp.is_ready():
            return None  # 柜台数据未知（未连接）：由策略账本独自判断
        book = self._position_book()
        if book is None:
            return None
        a = book.get(vt_symbol_of(strategy.leg_a)) or {}
        b = book.get(vt_symbol_of(strategy.leg_b)) or {}
        tot = lambda row, d: row.get(f"{d}_td", 0) + row.get(f"{d}_yd", 0)
        if action == TriggerAction.open_long:  # 平空：A 买回（需 A 空）、B 卖出（需 B 多）
            return min(tot(a, "short"), tot(b, "long"))
        return min(tot(a, "long"), tot(b, "short"))  # 平多：A 卖（需 A 多）、B 买（需 B 空）

    def stop_algos(self, strategy: Strategy) -> None:
        self.mark_stopping_orders([strategy.pair])
        for algoid in list(strategy.active_algos):
            if self._engine is not None:
                self._engine.stop_algo(algoid)
            self._algo_direction.pop(algoid, None)
            self._algo_action.pop(algoid, None)
            self._algo_close_mark.pop(algoid, None)
        strategy.active_algos = []

    def stop_algos_direction(self, strategy: Strategy, side: str) -> None:
        """方向级停止：仅停止归属 side（"short"|"long"）的运行中算法。

        归属（2026-10-20 夜盘实证修订）：平仓通道算法反向归属——平空仓的
        open_long(LONG) 算法属做空侧（用户在做空区操作平仓），平多仓的
        open_short(SHORT) 算法属做多侧；普通算法按 direction 本侧。
        （旧逻辑按 direction 直判：平空算法被归做多侧 → 做空区停止无效。）"""
        from vnpy.trader.constant import Direction

        self.mark_stopping_orders([strategy.pair])

        def algo_on_side(algoid) -> bool:
            action = self._algo_action.get(algoid)
            closing = self._algo_close_mark.get(algoid, False)
            d = self._algo_direction.get(algoid)
            base = "long" if d == Direction.LONG else "short"
            if action is None or not closing:
                return base == side
            action_base = "long" if action == TriggerAction.open_long else "short"
            if action in (TriggerAction.open_long, TriggerAction.open_short):
                return action_base != side  # 平仓通道反向单：反转归属
            return base == side

        for algoid in list(strategy.active_algos):
            if not algo_on_side(algoid):
                continue
            if self._engine is not None:
                self._engine.stop_algo(algoid)
            self._algo_direction.pop(algoid, None)
            self._algo_action.pop(algoid, None)
            self._algo_close_mark.pop(algoid, None)
            strategy.active_algos.remove(algoid)

    # -- 算法事件 ---------------------------------------------------------------

    def set_rearm_fn(self, fn) -> None:
        """看门狗超时重挂回调（main 注入 manager.place_trigger）。"""
        self._rearm_fn = fn

    def _watchdog_tick(self, now: float) -> None:
        """I8: 停止超时未完成的算法并告警（SpreadTaker 追价不会自止）。

        2026-10-16 用户实证：追价 300s 超时杀算法后触发单已消费——挂单"自动消失"。
        零成交的超时改为原价重挂触发单（行情恢复自动再触发）；部分成交不重挂（人工核对）。"""
        import time as _time

        timeout = getattr(self._algo, "timeout", 300)
        for algoid, started in list(self._algo_started.items()):
            if now - started <= timeout:
                continue
            self._algo_started.pop(algoid, None)
            _r = self._algo_rearm.get(algoid)
            if _r is not None and self._store is not None:
                _s = self._store.get(_r[0])
                if _s is not None:
                    self.mark_stopping_orders([_s.pair])
            if self._engine is not None:
                self._engine.stop_algo(algoid)
            rearm = self._algo_rearm.pop(algoid, None)
            traded = self._algo_traded.get(algoid, 0)
            from faos_app.log import log

            log(f"FAOS_WATCHDOG_TIMEOUT {algoid} 超时 {timeout}s 停止 traded={traded:g}")
            if rearm is not None and traded == 0 and self._rearm_fn is not None:
                try:
                    sid, action, spread, lots, closing, *rest = rearm
                    stop_loss = bool(rest[0]) if rest else False
                    n = self._rearm_counts.get((sid, action.value, spread), 0) + 1
                    self._rearm_counts[(sid, action.value, spread)] = n
                    extra_kw = {"stop_loss": True} if stop_loss else {}
                    self._rearm_fn(sid, action, spread, lots, is_close_order=closing,
                                   timeout_rearm=n, **extra_kw)
                    self._push.notice(
                        "warn", f"价差算法 {algoid} 追价超时（{timeout} 秒未成交），已停止并"
                        + ("原价重挂平仓触发单" if closing else "原价重挂触发单")
                        + f"（第 {n} 次重挂）——行情恢复后自动再触发（挂单未丢失）")
                    continue
                except Exception as e:
                    from faos_app.log import log

                    log(f"FAOS_WATCHDOG_REARM_FAIL {algoid} {e}")
            self._push.notice(
                "warn", f"价差算法 {algoid} 追价超时（{timeout} 秒未完成），已自动停止，请检查腿部持仓"
            )

    def start_watchdog(self, portal) -> None:
        """portal 线程上每 10 秒跑一次看门狗。"""

        async def loop():
            import anyio

            while True:
                await anyio.sleep(10)
                self._watchdog_tick(_time.monotonic())

        import time as _time  # noqa: F401  (loop 内使用)

        portal.start_task_soon(loop)

    def chasing_texts(self) -> dict:
        """每策略的追价文案（腿部卡片显示）：逐跳 = 各腿委托已发出次数。"""
        out = {}
        for pair, it in self._algo_latest.items():
            hops = ""
            if hasattr(it, "chase_a"):
                hops = f"A 已报 {it.chase_a} 跳、B 已报 {it.chase_b} 跳，"
            out[pair] = f"追价中：{hops}成交 {it.traded_volume:.0f}/{it.volume:.0f}"
        return out

    def _process_algo_event(self, item) -> None:
        if hasattr(item, "status") and hasattr(item, "vt_orderid") and not hasattr(item, "algoid"):
            self._process_order_event(item)  # OrderData（EVENT_ORDER）
            return
        if hasattr(item, "offset") and hasattr(item, "vt_orderid"):
            self._process_trade_event(item)  # TradeData（EVENT_TRADE）
            return
        self._process_spread_algo(item)

    def register_manual_order(self, vt_orderid: str) -> None:
        """登记手动单（今昨仓管理平仓，2026-11-11）：委托带 reference → 成交照常
        归属入策略账本；但**不计撤单风控**（撤单上限只统计价差算法 A 腿撤单，
        2026-10-23 定稿口径——手动管理单不属追价算法）。"""
        if vt_orderid:
            self._manual_orders.add(vt_orderid)

    def _process_order_event(self, order) -> None:
        """算法委托回报：登记委托号→策略（供成交入账/撤单计数归属）+ 撤单风控计数。

        归属只信发单瞬间的 SUBMITTING 事件（请求派生 OrderData，带 reference=
        "SpreadTrading_{pair}"）登记的 _order_pair 映射——交易所回报（含 CANCELLED）
        的 OrderData reference 恒为空串（CTP 协议不回传，2026-10-26 夜盘实证：
        按 reference 匹配 → 撤单计数生产环境永远为 0，测试 Fake 手填 reference
        掩盖）。撤单计数口径（2026-10-23 定稿）：只计本策略算法 A 腿委托的
        柜台撤单回报；主动撤（停止/超时/急停/退出/清理，见 mark_stopping_orders）
        与同单重复回报不计。"""
        from vnpy.trader.constant import Status as _Status

        ref = getattr(order, "reference", "") or ""
        prefix = f"{APP_NAME}_"
        if ref.startswith(prefix) and order.vt_orderid not in self._order_pair:
            self._order_pair[order.vt_orderid] = ref[len(prefix):]
        if order.vt_orderid in self._manual_orders:
            return  # 手动平仓单（带归属不入撤单风控，2026-11-11）
        if order.status != _Status.CANCELLED:
            return
        if order.vt_orderid in self._stopping_orders:
            self._stopping_orders.discard(order.vt_orderid)
            return  # 停止/超时/急停/退出/清理的主动撤单不计（2026-10-23 用户定稿）
        pair = self._order_pair.get(order.vt_orderid)
        if pair is None:
            return  # 手动单/其他终端委托（未登记归属）
        s = self._store.get_by_pair(pair) if self._store else None
        if s is None or order.vt_symbol != vt_symbol_of(s.leg_a):
            return  # 只计 A 腿（B 腿对冲撤单不计）
        # 撤单数按交易日清零（2026-10-31 用户定稿：自记当天的撤单数）——跨日
        # 第一笔撤单先归零再计（夜盘 21:00 后归次日，与账本结转同口径）
        from datetime import datetime as _dt

        from faos_app.leg_book import roll_daily_cancel_count

        if roll_daily_cancel_count(s, _dt.now()):
            self._store.update(s)
            self._push.strategy(s)
        if order.vt_orderid in s.cancelled_orderids:
            return  # 同单重复回报只计一次
        s.cancelled_orderids.append(order.vt_orderid)
        s.cancel_count_a += 1
        self._store.update(s)
        self._push.strategy(s)
        if s.cancel_count_a >= s.max_cancels_a:
            self._halt_on_cap(s)

    def _process_trade_event(self, trade) -> None:
        """本策略算法成交 → 策略级今昨账本入账（2026-10-19 定稿，修平仓归属错位）。

        只入账本策略算法的成交（reference 归属）；手动交易/其他终端不动账本，
        差异由 reconcile_holdings 今昨对账告警兜底。入账前先做跨日结转（夜盘
        21:00 边界，今日新仓从今仓起算）。"""
        pair = self._order_pair.get(trade.vt_orderid)
        if not pair or self._store is None:
            return
        if trade.vt_tradeid in self._booked_tradeids:
            return  # 同一成交重复事件只入一次
        s = self._store.get_by_pair(pair)
        if s is None:
            return
        from datetime import datetime as _dt

        from faos_app.leg_book import apply_trade_to_book, roll_book

        self._booked_tradeids.add(trade.vt_tradeid)
        roll_book(s, _dt.now())
        bad = apply_trade_to_book(s, trade.vt_symbol.split(".")[0],
                                  getattr(trade.direction, "value", trade.direction),
                                  getattr(trade.offset, "value", trade.offset),
                                  trade.volume)
        if trade.vt_orderid in self._manual_orders and not s.active_algos:
            # 手动平仓成交（今昨仓管理，2026-11-11）：价差份数按两腿账本取小重算
            # ——策略持仓随平仓即时更新（旧版要等重连 clamp 才纠正，用户实证）。
            # 有运行算法时跳过（held 由算法完成时累计，避免双计；差异由 clamp/对账兜底）
            self._recompute_held_from_book(s, trade)
        self._store.update(s)
        self._push.strategy(s)
        from faos_app.log import log

        if bad:  # 负值归零（平仓量超出策略归属——共享腿他策略仓/事故残留）
            log(f"FAOS_BOOK_NEGATIVE #{s.id} {pair} {trade.vt_symbol} {bad}，已归零")
        log(f"FAOS_LEG_BOOK #{s.id} {pair} {trade.vt_symbol} "
            f"{getattr(trade.direction, 'value', trade.direction)}@"
            f"{getattr(trade.offset, 'value', trade.offset)} "
            f"{trade.volume} → {s.leg_book.get(trade.vt_symbol.split('.')[0])}")

    def _recompute_held_from_book(self, s, trade) -> None:
        """手动平仓成交后按策略自身账本重算价差份数（2026-11-11；11-12 抽公共助手）。

        配对口径：空头份=min(A空, B多)、多头份=min(A多, B空)——两腿账本都在
        （10-19 后策略成交即建账本）时以账本为准（leg_book.recompute_held_units），
        单腿平掉后配对份数正确回落，交替平两腿不会重复扣。任一腿账本缺失（老
        策略）→ 退回本笔扣减：卖平减多头份、买平减空头份（归零封底）。"""
        a_key = vt_symbol_of(s.leg_a).split(".")[0]
        b_key = vt_symbol_of(s.leg_b).split(".")[0]
        from faos_app.leg_book import recompute_held_units

        ea = (s.leg_book or {}).get(a_key)
        eb = (s.leg_book or {}).get(b_key)
        if ea is not None and eb is not None:
            recompute_held_units(s, a_key, b_key)
        else:  # 老策略两腿账本缺一：退回本笔扣减
            d = str(getattr(trade.direction, "value", trade.direction))
            off = str(getattr(trade.offset, "value", trade.offset))
            if off not in ("开", "open", ""):  # 平仓成交才扣（开仓不属手动平仓路径）
                field = "held_long_units" if d in ("空", "short") else "held_short_units"
                setattr(s, field, round(max(0.0, (getattr(s, field) or 0) - trade.volume), 6))
        s.held_units = round(s.held_long_units - s.held_short_units, 6)

    def _plan_close_split(self, strategy: Strategy, trigger) -> tuple:
        """平仓显式今昨拆分（2026-10-28 修订：账本∩柜台逐桶，保策略归属）：
        - 总量=触发单 lots（落单/点火时已 clamp 到 close_pool=账本∩柜台；账本
          为 0 而柜台有仓的老策略兜底语义保留）——不超出账本归属，不吃他策略仓；
        - 今昨结构=**先平本策略账本归属的今昨**（逐桶 ∩ 柜台实际），归属外/账本
          未建的量才按柜台实际先昨后今兜底——10-28 夜盘实证：纯柜台拆分在共享
          B 腿上会吃掉他策略归属的昨仓（#28 平昨 2 中 1 手属他策略账本，
          BOOK_NEGATIVE 归零后各策略加总≠柜台，「与无限易对不上数」）；
        - 发单量=两腿可用量取小（价差份两腿齐平）；柜台不足→按实际可平量发
          （缺口告警），宁可少平，绝不溢出走净仓转换反手开新仓（10-26 夜盘
          事故单实证：A 腿开新仓+B 腿吃共享腿他策略昨仓）。
        B 腿消耗对向方向（价差两腿方向相反，2026-10-24 定稿）。
        返回 (split, send_total)；split=None=柜台不可知，{}=柜台无可平。"""
        book = self._position_book()
        if book is None:
            return None, 0.0
        from datetime import datetime as _dt

        from faos_app.leg_book import roll_book

        roll_book(strategy, _dt.now())
        key = "short" if trigger.action == TriggerAction.open_long else "long"
        opp = "long" if key == "short" else "short"
        legs = (strategy.leg_a, strategy.leg_b)
        rows = []
        for i, leg in enumerate(legs):
            row = book.get(vt_symbol_of(leg)) or {}
            d = key if i == 0 else opp
            acct_yd = max(0.0, float(row.get(f"{d}_yd", 0) or 0))
            acct_td = max(0.0, float(row.get(f"{d}_td", 0) or 0))
            own = (strategy.leg_book or {}).get(leg) or {}
            rows.append({"acct_yd": acct_yd, "acct_td": acct_td,
                         "own_yd": max(0.0, float(own.get(f"{d}_yd", 0) or 0)),
                         "own_td": max(0.0, float(own.get(f"{d}_td", 0) or 0))})
        send = min([float(trigger.lots)] + [r["acct_yd"] + r["acct_td"] for r in rows])
        if 1e-9 < send < trigger.lots - 1e-9:
            self._push.notice(
                "warn",
                f"{strategy.pair} 平仓 {trigger.lots:g} 份：柜台实际可平仅 {send:g} 份"
                "（两腿按实际持仓取小），缺口部分未发单——剩余持仓请在无限易/"
                "今昨仓管理核对后处理")
        if send <= 1e-9:
            return {}, 0.0
        split = {}
        for leg, r in zip(legs, rows):
            vt = vt_symbol_of(leg)
            # 先平自己账本归属的昨/今（逐桶 ∩ 柜台），归属外的量按柜台剩余先昨后今
            yd = min(r["own_yd"], r["acct_yd"], send)
            td = min(r["own_td"], r["acct_td"], send - yd)
            rem = send - yd - td
            yd += min(rem, r["acct_yd"] - yd)  # 归属外溢出：柜台剩余昨仓优先（省费）
            td += send - yd - td
            split[vt] = {"yd": round(yd, 6), "td": round(td, 6)}
        return split, round(send, 6)

    def _auto_cycle_chain(self, s, action, closing: bool, traded: float) -> None:
        """自动开平接力（2026-11-21 用户需求）：全部成交后自动挂对向单。

        开仓成交 → 按保存的平仓差价挂平仓单（is_close 通道、份数=本次成交、
        place_trigger 内 clamp 可平、旧同向挂单自动替换）；平仓成交 → 按保存的
        开仓差价再挂开仓单（份数=单份、总份校验兜底）。价格未保存/拒单 →
        告警断链（不崩）；链路经 _rearm_fn（=manager.place_trigger）。"""
        from faos_app.log import log

        if self._rearm_fn is None:
            return
        if closing:  # 平仓成交 → 再挂开仓
            if action == TriggerAction.open_long and s.auto_cycle_short:
                nxt, price, side_zh = TriggerAction.open_short, s.manual_open_short, "做空"
            elif action == TriggerAction.open_short and s.auto_cycle_long:
                nxt, price, side_zh = TriggerAction.open_long, s.manual_open_long, "做多"
            else:
                return
            lots, kind = s.single_lots, "开仓"
        else:  # 开仓成交 → 自动挂平仓
            if action == TriggerAction.open_short and s.auto_cycle_short:
                nxt, price, side_zh = TriggerAction.open_long, s.manual_close_short, "做空"
            elif action == TriggerAction.open_long and s.auto_cycle_long:
                nxt, price, side_zh = TriggerAction.open_short, s.manual_close_long, "做多"
            else:
                return
            lots, kind = traded, "平仓"
        if price is None:
            log(f"FAOS_AUTO_CYCLE_STOP #{s.id} {s.pair} {kind}差价未设置，自动开平中断")
            self._push.notice(
                "warn", f"{s.pair} 自动开平中断：未保存{kind}差价（{side_zh}侧）——"
                f"请填写{kind}差价后重新启动")
            return
        try:
            old = next((t for t in s.triggers if t.action == nxt), None)
            self._rearm_fn(s.id, nxt, float(price), lots,
                           is_close_order=not closing,
                           replace_trigger_id=old.trigger_id if old else None,
                           skip_pair_check=True)  # 自动循环接力不校验配对（2026-11-24 实证断链）
            log(f"FAOS_AUTO_CYCLE_CHAIN #{s.id} {s.pair} {kind}全部成交，自动挂"
                f"{('平仓' if not closing else '开仓')}单 {nxt.value}@{price:g}×{lots:g}"
                "（自动开平循环）")
            self._push.notice(
                "info", f"{s.pair} 自动开平：{kind}成交 {traded:g} 份，已自动挂"
                f"{'平仓' if not closing else '开仓'}单 @差价 {price:g}")
        except Exception as e:  # 总份满/无可平/风控锁等：告警断链不崩
            log(f"FAOS_AUTO_CYCLE_STOP #{s.id} {s.pair} 自动挂{kind}对向单被拒：{e}")
            self._push.notice(
                "warn", f"{s.pair} 自动开平中断：自动挂{'平仓' if not closing else '开仓'}"
                f"单被拒（{e}）——处理后如需继续请重新挂单")

    def _process_spread_algo(self, item: AlgoItem) -> None:
        # 盘口停滞提醒：算法跑 20 秒一笔未发（count=秒）→ 大概率某腿无双边报价（死腿/收盘）
        if (item.status not in _FINISHED_STATUS and item.count >= 20
                and getattr(item, "chase_a", 0) == 0 and getattr(item, "chase_b", 0) == 0
                and item.spread_name not in self._algo_wait_warned):
            self._algo_wait_warned.add(item.spread_name)
            self._push.notice(
                "warn",
                f"{item.spread_name} 算法已启动但价差盘口无效（某腿可能无双边报价/行情停滞），"
                "暂不下单；请检查两腿合约流动性，长期无价差将超时自动停止")
        self._algo_latest[item.spread_name] = item  # 未完成算法的最新快照
        if item.algoid in self._algo_started:
            # 腿部感知的已成交量（2026-10-28）：价差口径两腿取小，单腿成交时为 0
            # ——重挂判定/敞口检测按腿部最大成交
            self._algo_traded[item.algoid] = max(
                item.traded_volume, getattr(item, "leg_max_traded", 0) or 0)
        d = asdict(item)
        d["direction"] = getattr(item.direction, "value", str(item.direction))
        d["status"] = getattr(item.status, "value", str(item.status))
        # 触发价（2026-11-07：差价信息卡的滑点基准）+ 动作/通道（2026-11-07：
        # 成交列表的方向文案「做多/做空（平仓）」）——rearm/action/close_mark
        # 均在 push 之后才 pop，运行帧/完成帧都能取到
        _r = self._algo_rearm.get(item.algoid)
        d["trigger_price"] = _r[2] if _r else None
        d["start_time"] = (getattr(item, "first_fill_time", "") or ""
                           or self._algo_walltime.get(item.algoid))
        d["action"] = self._algo_action.get(item.algoid).value \
            if self._algo_action.get(item.algoid) else None
        d["is_close"] = bool(self._algo_close_mark.get(item.algoid))
        self._push.algo(d)
        if item.status not in _FINISHED_STATUS:
            return
        self._algo_latest.pop(item.spread_name, None)  # 完成/停止 → 清除追价文案
        s = self._store.get_by_pair(item.spread_name) if self._store else None
        if s is None:
            return
        self._algo_started.pop(item.algoid, None)
        self._algo_direction.pop(item.algoid, None)
        _done_rearm = self._algo_rearm.get(item.algoid)
        self._algo_rearm.pop(item.algoid, None)
        self._algo_traded.pop(item.algoid, None)
        action = self._algo_action.pop(item.algoid, None)
        closing = self._algo_close_mark.pop(item.algoid, False)
        if item.traded_volume > 0:
            if closing and action == TriggerAction.open_long:
                tpl = "平空完成（买回 {v:.0f} 份）{slip}"
            elif closing and action == TriggerAction.open_short:
                tpl = "平多完成（卖出 {v:.0f} 份）{slip}"
            else:
                tpl = _ACTION_DONE_NOTICE.get(action, "价差算法完成（成交 {v:.0f} 份）") + "{slip}"
            # 滑点提醒（2026-10-19 定稿）：成交均价较触发价的差 + A 腿追价次数
            slip = ""
            rearm = _done_rearm
            chase_a = getattr(item, "chase_a", 0)
            parts = []
            if rearm is not None and getattr(item, "traded_price", 0):
                diff = round(item.traded_price - rearm[2], 6)
                if abs(diff) > 1e-9:
                    good = "有利" if ((action == TriggerAction.open_long and diff < 0)
                                      or (action == TriggerAction.open_short and diff > 0)) else "不利"
                    parts.append(f"滑点 {abs(diff):g}（{good}，成交均价 {item.traded_price:g} vs 触发 {rearm[2]:g}）")
            if chase_a > 1:
                parts.append(f"A 腿追价 {chase_a - 1} 次")
            if parts:
                slip = "；" + "，".join(parts)
            self._push.notice("success", tpl.format(v=item.traded_volume, slip=slip))
        from faos_app.log import log

        log(f"FAOS_ALGO_DONE {item.spread_name} {item.status.value} traded={item.traded_volume}")
        # 双向记账（2026-10-20 引入，10-21 修正方向）：多头份/空头份分别累计。
        # 平仓通道成交是「消耗」不是「新增」——平空单 direction=LONG 但应减空头份
        # （2026-10-21 实证：按 direction 累加导致平仓后净额反增 +1、虚拟份数滚大
        #  → 总份校验失效（柜台 6 手/FAOS 显示 4））
        traced = item.traded_volume
        if closing and action == TriggerAction.open_long:      # 平空：买回消耗空头份
            s.held_short_units = round(s.held_short_units - traced, 6)
        elif closing and action == TriggerAction.open_short:   # 平多：卖出消耗多头份
            s.held_long_units = round(s.held_long_units - traced, 6)
        elif item.direction == Direction.LONG:
            s.held_long_units = round(s.held_long_units + traced, 6)
        else:
            s.held_short_units = round(s.held_short_units + traced, 6)
        if s.held_long_units < 0 or s.held_short_units < 0:
            log(f"FAOS_BOOK_NEGATIVE {item.spread_name} 账本为负（平仓量超出策略归属）"
                f" long={s.held_long_units:g} short={s.held_short_units:g}，已归零")
            s.held_long_units = max(0.0, s.held_long_units)
            s.held_short_units = max(0.0, s.held_short_units)
        s.held_units = round(s.held_long_units - s.held_short_units, 6)
        self._store.update(s)
        self._push.strategy(s)
        # 平仓完成即清（2026-10-27 用户定稿，修「平 3 出 5」改价接力平）：平仓是
        # 一次性动作，全部成交后同向残留的平仓触发单（改价/连点产生的排队单）
        # 自动撤销——旧实现会在上一张完成后立即接力执行（10-27 夜盘实证：@36
        # 成交 3 份后 @99 触发单立刻点火又平 2 份）。想继续平请再点平仓按钮。
        if item.status == Status.ALLTRADED and closing and action is not None:
            residue = [t for t in s.triggers if t.is_close and t.action == action]
            if residue:
                s.triggers = [t for t in s.triggers if t not in residue]
                self._store.update(s)
                self._push.strategy(s)
                log(f"FAOS_OP #{s.id} {s.pair} 平仓完成（{traced:g} 份），自动撤销残留"
                    f"平仓挂单 {[(t.action.value, t.spread) for t in residue]}"
                    "（防改价接力平；继续平请重新点平仓）")
                self._push.notice(
                    "info", f"#{s.id} {s.pair} 平仓已完成，残留的平仓挂单已自动撤销"
                    "（继续平仓请重新点「平仓」按钮）")
        # 自动开平接力（2026-11-21 用户需求）：该方向勾选「自动开平」时——开仓
        # 全部成交 → 自动按保存的平仓差价挂平仓单（is_close 通道，份数=本次成交、
        # clamp 可平）；平仓全部成交 → 自动按保存的开仓差价再挂开仓单（份数=单份）。
        # 循环直到手动停止/撤单/算法未全部成交（中断告警）；拒单（总份满/无可平）
        # 告警断链不崩。
        side_short = (action == TriggerAction.open_short) != bool(closing) if action else None
        if item.status == Status.ALLTRADED and item.traded_volume > 0 and action is not None:
            self._auto_cycle_chain(s, action, bool(closing), item.traded_volume)
        elif side_short is not None and max(item.traded_volume,
                                            getattr(item, "leg_max_traded", 0) or 0) > 0:
            auto_on = s.auto_cycle_short if side_short else s.auto_cycle_long
            if auto_on:  # 有成交但未全部成交：循环断链，防在敞口上继续接力
                log(f"FAOS_AUTO_CYCLE_STOP #{s.id} {s.pair} 算法未全部成交"
                    f"（{item.status.value}），自动开平中断")
                self._push.notice(
                    "warn", f"{s.pair} 自动开平中断：算法未全部成交（敞口请核对）；"
                    "处理后如需继续自动开平请重新挂单")
        # 停止/超时路径的部分成交：两腿可能未对冲完（单腿敞口）——点名提醒核对
        # 停止/超时路径的部分成交：两腿可能未对冲完（单腿敞口）——点名提醒核对。
        # 按腿部最大成交判定（2026-10-28：价差口径 traded 两腿取小，A 成交 B 未成交
        # 时为 0 → 旧条件漏报单腿敞口，10-28 夜盘 #27 实证）
        leg_max = getattr(item, "leg_max_traded", 0) or 0
        if item.status == Status.CANCELLED and max(item.traded_volume, leg_max) > 0:
            shortfall = getattr(item, "hedge_shortfall", 0) or 0
            self._push.notice(
                "warn",
                f"{item.spread_name} 算法停止时已成交 {item.traded_volume:.0f} 份"
                f"（腿部最大成交 {leg_max:g} 份"
                + (f"，对冲缺口 {shortfall:g} 份柜台无可平" if shortfall > 1e-9 else "")
                + "），两腿可能未全部对冲（单腿敞口），请在腿部卡片/无限易核对持仓")
        elif item.status == Status.ALLTRADED:
            # 全部成交但腿不齐（2026-11-02 #29 实证：A 成交 3/B 只对冲 2，价差口径
            # 已到 traded → 旧逻辑不告警，敞口静默留存）——按腿部最小成交检测；
            # leg_min 仅 FaosAlgoItem 携带（基类 item 无此字段 → 不检测防误报）
            leg_min = getattr(item, "leg_min_traded", None)
            if leg_min is not None:  # None=非 FAOS 快照（测试基类 item）：不检测
                leg_max_done = max(item.traded_volume, leg_max)
                if leg_max_done - leg_min > 1e-9:
                    self._push.notice(
                        "warn",
                        f"{item.spread_name} 算法已完成但两腿不齐（最大 {leg_max_done:g} 份/"
                        f"最小 {leg_min:g} 份，对冲缺口 {leg_max_done - leg_min:g} 份）——"
                        "存在单腿敞口，请在无限易核对并手动处理")
        if self._monitor is not None:
            self._monitor.on_algo_finished(s.id, item.algoid)

    def mark_stopping_orders(self, pairs=None) -> None:
        """预标记即将主动撤的算法委托（停止/超时/急停/退出/会话清理）：
        其撤单回报不计入 A 腿撤单数（2026-10-23 用户定稿，修「撤单数虚增」）。
        归属查 _order_pair（发单时刻登记，2026-10-26 修订——交易所活动委托回报
        的 reference 恒空，按 reference 匹配从未生效过）。pairs=None 标记全部。"""
        try:
            orders = self._ctp.get_all_active_orders()
        except Exception:
            return
        if orders is None:
            return
        if len(self._stopping_orders) > 10000:
            self._stopping_orders.clear()
        for o in orders:
            pair = self._order_pair.get(o.vt_orderid)
            if pair is None:
                continue  # 手动单/其他终端委托
            if pairs is not None and pair not in pairs:
                continue
            self._stopping_orders.add(o.vt_orderid)

    def pending_open_units(self, strategy_id: int) -> dict:
        """该策略在途**开仓**算法的方向份数 {"long": x, "short": y}（2026-10-24
        用户定稿：总份按方向独立——做多/做空各自限总份，互不占用）。

        只计开仓（closing 不占开仓额度——平仓是减仓）；在途开仓计入
        （2026-10-20 实证：执行中 held 未更新，1 秒内双挂同向单 → 总份 1 开成 2 份）。"""
        out = {"long": 0.0, "short": 0.0}
        for rearm in self._algo_rearm.values():
            sid, action, _, lots, closing, *_ = rearm
            if sid != strategy_id or closing:
                continue
            key = "long" if _ACTION_DIRECTION[action] == Direction.LONG else "short"
            out[key] = round(out[key] + lots, 6)
        return out
