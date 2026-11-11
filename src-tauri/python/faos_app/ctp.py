"""CTP 服务：vnpy MainEngine + CtpGateway 封装。

事件（vnpy EventEngine 线程回调）→ 转换 → Pusher 推前端：
- EVENT_ORDER / EVENT_TRADE 即时透传
- EVENT_LOG 关键标记 → 连接状态机（connected / ready / disconnected）

vnpy 对象可经 engine_factory 注入（测试用 fake）。
"""

import time
from dataclasses import asdict
from typing import Callable, Optional

from threading import Lock

from vnpy.trader.constant import Exchange

from faos_app.config import CtpSettings


_STEP_LABELS = [
    ("交易服务器连接成功", "① 连接交易服务器"),
    ("行情服务器连接成功", "① 连接行情服务器"),
    ("交易服务器授权验证成功", "② 授权验证"),
    ("交易服务器登录成功", "③ 登录"),
    ("结算信息确认成功", "④ 结算确认"),
    ("合约信息查询成功", "⑤ 合约加载完成"),
]


def _step_of(msg: str) -> str:
    """vnpy 日志 → 顶栏进度步骤文案（原文下发兜底）。"""
    for marker, label in _STEP_LABELS:
        if marker in msg:
            return label
    return msg


def build_ctp_setting(s: CtpSettings) -> dict:
    """CtpSettings → vnpy_ctp 网关中文键 setting dict。"""
    return {
        "用户名": s.用户名,
        "密码": s.密码,
        "经纪商代码": s.经纪商代码,
        "交易服务器": s.交易服务器,
        "行情服务器": s.行情服务器,
        "产品名称": s.产品名称,
        "授权编码": s.授权编码,
        "柜台环境": s.柜台环境,
    }


def _dir_str(direction) -> str:
    name = getattr(direction, "value", str(direction))
    return {"多": "long", "空": "short"}.get(name, str(name).lower())


def position_to_dict(p) -> dict:
    return {
        "vt_symbol": p.vt_symbol,
        "direction": _dir_str(p.direction),
        "volume": float(p.volume),
        "frozen": float(getattr(p, "frozen", 0)),
        "price": float(getattr(p, "price", 0)),
        "pnl": float(getattr(p, "pnl", 0)),
    }


_STATUS_ZH = {
    "SUBMITTING": "提交中", "NOTTRADED": "未成交", "PARTTRADED": "部分成交",
    "ALLTRADED": "全部成交", "CANCELLED": "已撤销", "REJECTED": "拒单",
}


def order_to_dict(o) -> dict:
    d = asdict(o)
    d["vt_orderid"] = o.vt_orderid
    d["vt_symbol"] = o.vt_symbol
    d["direction"] = _dir_str(o.direction)
    status = getattr(o.status, "value", str(o.status))
    d["status"] = status
    d["status_zh"] = _STATUS_ZH.get(str(status).upper(), str(status))
    d["offset"] = getattr(o.offset, "value", str(getattr(o, "offset", "")))
    return d


def trade_to_dict(t) -> dict:
    d = asdict(t)
    d["vt_tradeid"] = t.vt_tradeid
    d["vt_orderid"] = t.vt_orderid
    d["vt_symbol"] = t.vt_symbol
    d["direction"] = _dir_str(t.direction)
    d["offset"] = getattr(t.offset, "value", str(getattr(t, "offset", "")))
    return d


class CtpService:
    def __init__(self, push, engine_factory: Optional[Callable] = None,
                 ):
        self._push = push
        self._engine_factory = engine_factory
        self.main_engine = None
        self.event_engine = None
        self.state = "disconnected"
        self._position_timer_task = None
        self._portal = None
        self.on_ready: Optional[Callable[[], None]] = None  # 合约查询完成回调（含持仓校正）
        self._ready_fired = False
        self._connected = False
        self.oi_map: dict = {}  # vt_symbol -> 最新持仓量（市场主力判定）
        # 登录停滞自愈（2026-10-15 用户定稿：卡④结算确认自动重连）
        self._login_since: Optional[float] = None   # 进入③/④（logining）的时刻
        self._reconnect_count = 0                   # 本轮连续自动重连次数（就绪/断开复位）
        self._last_setting: Optional[dict] = None   # 最近一次拨号参数（重连复用）
        self._gave_up_notified = False
        # 断网自动重连（2026-11-10 用户需求：原因 8193「发送失败」等 socket 断开后
        # 只能手动点连接——现在 3s 起指数退避自动重连直到恢复；与登录停滞自愈是
        # 两条路径：停滞=连接在只是无响应（重发 login），断开=socket 已断（重建连接））
        self._auto_reconnect_count = 0              # 断网自动重连累计（就绪复位）
        self._reconnect_pending = False             # 已调度待执行的防重标记
        self._shutting_down = False                 # 退出标志（应用关闭停止重连）

    # -- 生命周期 -----------------------------------------------------------

    def start(self, settings: CtpSettings, portal=None, connect: bool = False) -> None:
        if self._engine_factory is not None:
            self.main_engine, self.event_engine = self._engine_factory()
        else:
            from vnpy.event import EventEngine
            from vnpy.trader.engine import MainEngine

            ee = EventEngine()
            me = MainEngine(ee)
            self.event_engine, self.main_engine = ee, me
        self._portal = portal

        from vnpy_ctp.gateway.ctp_gateway import CtpGateway

        self.main_engine.add_gateway(CtpGateway)

        from vnpy.trader.event import EVENT_LOG, EVENT_ORDER, EVENT_TICK, EVENT_TRADE

        self.event_engine.register(EVENT_ORDER, self._wrap(self._on_order))
        self.event_engine.register(EVENT_TRADE, self._wrap(self._on_trade))
        self.event_engine.register(EVENT_LOG, self._wrap(self._on_log))
        self.event_engine.register(EVENT_TICK, self._wrap(self._on_tick_oi))
        # MainEngine.__init__ 已 start EventEngine，不再重复启动
        self._start_login_watchdog()

    def connect(self, settings: CtpSettings) -> None:
        """手动拨号入口（幂等）：SimNow 仅交易时段可登录。"""
        if self.main_engine is None:
            raise ValueError("CTP 服务未初始化")
        if self._connected:
            return
        self._connected = True
        self._last_setting = build_ctp_setting(settings)
        self.main_engine.connect(self._last_setting, "CTP")

    # -- 登录停滞自愈（卡③/④ 超 60s 自动重连，最多 3 次） --------------------------

    def _start_login_watchdog(self) -> None:
        """每 10s 巡检：③/④ 停滞超时 → 自动重连（SimNow 结算确认偶发无响应/同账号会话互踢）。"""
        if self._portal is None:
            return

        async def loop():
            while True:
                await __import__("anyio").sleep(10)
                try:
                    self.handle_login_stall(time.monotonic())
                except Exception:
                    pass

        self._portal.start_task_soon(loop)

    def check_login_stall(self, now: float, max_stall: float = 60.0) -> bool:
        """③/④ 停滞检测（纯决策）：logining 状态超 max_stall 秒未就绪。"""
        if self.state != "logining" or self._login_since is None:
            return False
        return (now - self._login_since) >= max_stall

    def handle_login_stall(self, now: float, max_stall: float = 60.0,
                           max_retry: int = 3) -> Optional[str]:
        """停滞处理：关旧网关重拨（返回 "reconnect"）；超过上限一次性告警（"gave_up"/None）。"""
        if not self.check_login_stall(now, max_stall):
            return None
        if self._reconnect_count >= max_retry:
            if not self._gave_up_notified:
                self._gave_up_notified = True
                self._push.notice(
                    "error",
                    "登录在结算确认停滞，自动重连 3 次未成功——请检查网络，"
                    "或另一台电脑是否占用同账号会话（SimNow 每组仅允许一处登录），处理后重新登录")
            return "gave_up"
        self._reconnect_count += 1
        self._login_since = None  # 重开计时窗口
        from faos_app.log import log

        log(f"FAOS_CTP_LOGIN_STALL_RECONNECT 第{self._reconnect_count}次 "
            f"(logining 停滞>{max_stall:.0f}s)")
        self._push.notice("warn", "登录在结算确认停滞，自动重连"
                          f"（第 {self._reconnect_count} 次）")
        self._reconnect_gateway()
        return "reconnect"

    def _reconnect_gateway(self) -> None:
        """温和重试：在原 API 上重发登录请求（柜台自动重走 授权→登录→结算确认→合约查询）。

        严禁销毁/重建网关——CTP 回调线程阻塞在登录调用时 close/re-create 会原生崩溃
        整个进程（2026-10-15 beta.10 实测三连崩，每条 STALL_RECONNECT 日志后进程即消失）。
        重发请求是 CTP 线程安全入口，不触碰 API 生命周期。"""
        try:
            gw = self.main_engine.get_gateway("CTP") if self.main_engine else None
            td = getattr(gw, "td_api", None)
            if td is not None:
                td.login()  # 重发登录 → onRspUserLogin 自动再发结算确认
            elif self._last_setting is not None:
                self.main_engine.connect(self._last_setting, "CTP")
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CTP_RECONNECT_FAIL {e}")

    def shutdown(self) -> None:
        self._shutting_down = True  # 断网自动重连停止调度
        if self.main_engine is not None:
            try:
                self.main_engine.close()
            except Exception:
                pass

    # -- 状态 ----------------------------------------------------------------

    def is_ready(self) -> bool:
        return self.state == "ready"

    # -- 事件回调（vnpy EventEngine 线程） --------------------------------------

    def _wrap(self, fn):
        """vnpy 事件引擎传入 Event 对象（payload 在 .data）；handler 异常不得杀死分发线程。"""

        def handler(event) -> None:
            try:
                fn(getattr(event, "data", event))
            except Exception as e:
                from faos_app.log import log

                log(f"FAOS_EVENT_HANDLER_FAIL {getattr(fn, '__name__', fn)}: {e}")

        return handler

    def _on_tick_oi(self, tick) -> None:
        """tick 持仓量 → 主力判定数据（品种订阅时实测最大持仓=市场主力）。"""
        oi = getattr(tick, "open_interest", 0) or 0
        if oi > 0:
            self.oi_map[tick.vt_symbol] = float(oi)

    def _on_order(self, data) -> None:
        self._push.order(order_to_dict(data))

    def _on_trade(self, data) -> None:
        self._push.trade(trade_to_dict(data))

    def _on_log(self, data) -> None:
        msg = data if isinstance(data, str) else getattr(data, "msg", None) or data.get("msg", "")
        if "交易服务器连接成功" in msg or "行情服务器连接成功" in msg:
            self._set_state("connected", _step_of(msg))
        elif "交易服务器授权验证成功" in msg:
            self._set_state("connected", _step_of(msg))
        elif "交易服务器登录成功" in msg:
            self._set_state("logining", _step_of(msg))
        elif "结算信息确认成功" in msg:
            self._set_state("logining", _step_of(msg))
        elif "合约信息查询成功" in msg:
            self._set_state("ready", _step_of(msg))
            if not self._ready_fired:
                self._ready_fired = True
                self._push.notice("success", "CTP 登录成功，交易已就绪")
                if self.on_ready is not None:
                    self.on_ready()
        elif "连接断开" in msg:
            # 断开分流（2026-11-10）：行情/交易前置是独立 socket——行情断开交易
            # 不受影响（保持 ready，行情停滞前端已有可视化），交易断开才整体断开。
            # 两类都会调度自动重连（原因 8193=发送失败/8192=心跳超时/4097=读失败
            # /4098=写失败，网络瞬断、休眠唤醒、前置主动断）。
            is_md = "行情服务器" in msg
            reason = self._reason_zh(msg)
            notice = f"CTP {'行情' if is_md else '交易'}连接断开（{reason}）: {msg}"
            self._ready_fired = False  # 重连成功后再次就绪时重放回调
            self._connected = False    # 允许重新手动拨号
            if is_md and self.state == "ready":
                # 交易通道正常：整体状态保持 ready（不吓用户），行情停滞前端可见
                self._push.notice("warn", notice + "——交易不受影响，"
                                  "行情若持续不恢复将自动重连")
            else:
                self._set_state("disconnected", msg)
                self._push.notice("warn", notice + "，将自动重连")
            self._schedule_auto_reconnect(reason)
        elif "失败" in msg or "错误" in msg:
            # 撤单竞态（CTP 错误 26）：委托在撤单请求到达前已全成交/已撤销——
            # 属正常竞态（2026-10-21 用户实证误报为红色错误吓人），仅记日志不外报
            if "已全成交或已撤销" in msg or "代码:26" in msg:
                from faos_app.log import log  # 局部导入（模块级无 log，10-22 NameError 实证）

                log(f"FAOS_CANCEL_BENIGN {msg}")
                return
            self._push.notice("error", f"CTP: {msg}")

    @staticmethod
    def _reason_zh(msg: str) -> str:
        """CTP onFrontDisconnected 原因码 → 中文（unknown 原样保留数字）。"""
        REASONS = {"8193": "发送失败", "8192": "心跳超时", "4097": "读取失败",
                   "4098": "写入失败", "4099": "其他错误"}
        for code, zh in REASONS.items():
            if f"原因{code}" in msg:
                return zh
        return "网络异常"

    def _schedule_auto_reconnect(self, reason: str) -> None:
        """断网自动重连调度（2026-11-10 用户需求）：3s 起指数退避（上限 60s），
        一直重试直到恢复/手动停止/手动拨号接管。防重入（md+td 相继断开只调一次）。"""
        from faos_app.log import log

        if self._shutting_down or self._reconnect_pending:
            return
        if self._portal is None:  # 无 portal（部分测试环境）：只记录不调度
            log(f"FAOS_CTP_AUTO_RECONNECT_SKIP 无调度线程（{reason}）")
            return
        self._reconnect_pending = True
        self._auto_reconnect_count += 1
        delay = min(3 * (2 ** (self._auto_reconnect_count - 1)), 60)
        n = self._auto_reconnect_count
        log(f"FAOS_CTP_AUTO_RECONNECT 第{n}次调度，{delay}s 后重连（{reason}）")
        self._push.notice("warn", f"CTP 断开，{delay} 秒后自动重连"
                          f"（第 {n} 次；恢复后自动重订行情）")
        if self._portal is None:
            return

        async def runner():
            import anyio

            await anyio.sleep(delay)
            self._reconnect_pending = False
            if self._shutting_down:
                return
            if self.state in ("connected", "logining"):
                return  # 手动拨号/停滞自愈已接管：不重复动作
            self._reconnect_gateway_full()

        self._portal.start_task_soon(runner)

    def _reconnect_gateway_full(self) -> None:
        """断网重连执行：关闭已断的 API（回调线程已随 onFrontDisconnected 退出，
        close 幂等安全——与登录阻塞中销毁网关会原生崩溃的场景不同，beta.10 教训
        仅适用于回调线程仍阻塞时）→ 重建连接，自动重走 授权→登录→结算→合约查询。"""
        from faos_app.log import log

        if self.main_engine is None or not self._last_setting:
            log("FAOS_CTP_AUTO_RECONNECT_FAIL 无拨号参数（未手动连接过）")
            return
        try:
            gw = self.main_engine.get_gateway("CTP")
            for api in (getattr(gw, "td_api", None), getattr(gw, "md_api", None)):
                if api is not None:
                    try:
                        api.close()
                    except Exception:
                        pass  # 回调线程已退出，close 幂等
            self.main_engine.connect(self._last_setting, "CTP")
            log("FAOS_CTP_AUTO_RECONNECT_DIAL 已发起重连拨号")
        except Exception as e:
            log(f"FAOS_CTP_AUTO_RECONNECT_FAIL {e}")
            self._reconnect_pending = False
            self._schedule_auto_reconnect(f"重连失败 {e}")  # 退避继续重试

    def _set_state(self, state: str, msg: Optional[str] = None) -> None:
        self.state = state
        if state == "logining" and self._login_since is None:
            self._login_since = time.monotonic()  # ③/④ 计时起点（停滞自愈）
        elif state == "ready":
            self._login_since = None
            self._reconnect_count = 0   # 就绪复位：下一轮可再自愈
            self._gave_up_notified = False
            if self._auto_reconnect_count > 0:
                self._push.notice("success", f"CTP 自动重连成功"
                                  f"（历经 {self._auto_reconnect_count} 次重试），交易已恢复")
                from faos_app.log import log

                log(f"FAOS_CTP_AUTO_RECONNECT_OK 历经 {self._auto_reconnect_count} 次重试")
            self._auto_reconnect_count = 0  # 就绪复位：下一轮断网从 3s 重新退避
        elif state == "disconnected":
            self._login_since = None
            self._reconnect_count = 0
        self._push.conn_state("ctp", state, msg)  # 前端监听 py://conn-state（kind=ctp；msg=进度步骤）

    # -- 测试/驱动 ------------------------------------------------------------

    def flush_positions(self, now: Optional[float] = None) -> None:
        self._coalescer.flush(now if now is not None else time.monotonic())

    # -- 交易相关 ------------------------------------------------------------

    def subscribe_symbols(self, vt_symbols: list) -> None:
        if self.main_engine is None:
            return
        from vnpy.trader.object import SubscribeRequest

        for sym in vt_symbols:
            symbol, _, exchange = sym.partition(".")
            req = SubscribeRequest(symbol=symbol, exchange=Exchange(exchange or "SHFE"))
            self.main_engine.subscribe(req, "CTP")

    def get_open_interest(self) -> dict:
        """各合约最新持仓量快照（主力判定用）。"""
        return dict(self.oi_map)

    def get_contract_symbols(self) -> list:
        """vnpy OMS 已加载的全部 SHFE 合约号（品种本地展开用）。"""
        oms = self._oms()
        if not oms:
            return []
        return [vt for vt in oms.contracts if vt.endswith(".SHFE")]

    def refresh_contract_seed(self) -> int:
        """以 OMS 合约覆盖刷新种子文件（CTP 就绪回调调用，供离线测试兜底）。"""
        symbols = self.get_contract_symbols()
        if symbols:
            from faos_app.contract_seed import save_seed

            save_seed(symbols, oi_map=self.get_open_interest())
        return len(symbols)

    def get_positions(self) -> list:
        oms = self._oms()
        return list(oms.get_all_positions()) if oms else []

    def get_trades_recent(self, limit: int = 20) -> list:
        oms = self._oms()
        if not oms:
            return []
        return list(oms.get_all_trades())[-limit:]

    def get_all_active_orders(self) -> list:
        oms = self._oms()
        return list(oms.get_all_active_orders()) if oms else []

    def cancel_order(self, vt_orderid: str) -> None:
        """按 vt_orderid 撤单：查 OMS 活动订单 → CancelRequest → 网关。"""
        from vnpy.trader.object import CancelRequest

        if self.main_engine is None:
            return
        oms = self._oms()
        order = oms.active_orders.get(vt_orderid) if oms else None
        if order is None:
            return
        req = CancelRequest(
            orderid=order.orderid,
            symbol=order.symbol,
            exchange=order.exchange,
        )
        self.main_engine.cancel_order(req, "CTP")

    def cancel_all_active_orders(self) -> int:
        """撤销柜台上本账号全部活动委托（2026-10-21 定稿）。

        两个场景：①应用关闭时停止所有活动（先撤再正常登出）②CTP 就绪后清理
        上一柜台会话的残留挂单——SimNow 单会话同账号异地登录互踢后，旧会话
        挂的限价单仍留存柜台（挂单不随会话消失），后登录方统一清理。"""
        n = 0
        for o in self.get_all_active_orders():
            try:
                self.cancel_order(o.vt_orderid)
                n += 1
            except Exception:
                pass
        return n

    def _oms(self):
        if self.main_engine is None:
            return None
        try:
            return self.main_engine.get_engine("oms")
        except Exception:
            return None

    def get_tick(self, vt_symbol: str):
        """OMS 最新 tick（单腿平仓定价用）。"""
        oms = self._oms()
        return oms.get_tick(vt_symbol) if oms else None

    def send_leg_order(self, vt_symbol: str, direction, offset,
                       price: float, volume: float, reference: str = "") -> str:
        """单腿直接限价委托（今昨仓管理平仓用，绕过价差算法）。返回 vt_orderid。

        reference 非空时随单携带（如 "{APP_NAME}_{pair}"）——成交回报据此归属
        策略账本（spread_service._order_pair 同源机制，2026-11-11）。"""
        from vnpy.trader.constant import OrderType
        from vnpy.trader.object import OrderRequest

        if self.main_engine is None:
            raise ValueError("CTP 未连接，无法下单")
        symbol, _, exchange = vt_symbol.partition(".")
        req = OrderRequest(
            symbol=symbol,
            exchange=Exchange(exchange or "SHFE"),
            direction=direction,
            offset=offset,
            type=OrderType.LIMIT,
            price=price,
            volume=volume,
            reference=reference or "",
        )
        return self.main_engine.send_order(req, "CTP")
