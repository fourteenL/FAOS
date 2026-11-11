"""腿部操作：策略两腿的委托/成交/持仓快照 + 单腿撤单（A撤单/B撤单）。

追逐状态（chasing）由 spread_service 的算法事件缓存，此处仅透出。
"""

from typing import Optional

from faos_app.ctp import order_to_dict, trade_to_dict
from faos_app.models import Strategy
from faos_app.spread_service import vt_symbol_of
from vnpy_spreadtrading import APP_NAME

_LEGS = {"A": "leg_a", "B": "leg_b"}
# 目标字段 → 账本字段（leg_book 键=今 td/昨 yd）
_BOOK_KEY = {"long_today": "long_td", "long_yd": "long_yd",
             "short_today": "short_td", "short_yd": "short_yd"}


class LegOps:
    def __init__(self, ctp, store, chasing_provider=None, manual_order_registrar=None):
        self._ctp = ctp
        self._store = store
        self._chasing_provider = chasing_provider  # () -> {pair: str}
        # 手动单登记器（spread_service.register_manual_order）：成交照常归属入账，
        # 但不计撤单风控（2026-11-11 今昨仓管理平仓带归属配套）
        self._manual_order_registrar = manual_order_registrar

    @staticmethod
    def _own_display(entry: dict, rolled: bool) -> dict:
        """策略自身账本 → 今昨显示口径（own_* 前缀，避免与柜台口径键冲突）。
        未结转（book_day≠当前交易日）时今仓实际已属昨（roll_book 尚未跑）——
        显示按结转后视图，不改账本。"""
        out = {}
        for d in ("long", "short"):
            td = float(entry.get(f"{d}_td", 0) or 0)
            yd = float(entry.get(f"{d}_yd", 0) or 0)
            out[f"own_{d}_today"], out[f"own_{d}_yd"] = (0.0, round(td + yd, 6)) if rolled \
                else (round(td, 6), round(yd, 6))
        return out

    def leg_snapshot(self, strategy_id: int) -> dict:
        s: Strategy = self._store.get(strategy_id)
        if s is None:
            raise ValueError(f"策略不存在: {strategy_id}")
        orders = self._ctp.get_all_active_orders()
        trades = self._ctp.get_trades_recent() if hasattr(self._ctp, "get_trades_recent") else []
        positions = self._ctp.get_positions()
        chasing = (self._chasing_provider or dict)().get(s.pair)
        from datetime import datetime as _dt

        from faos_app.leg_book import trading_day_str

        rolled = s.book_day != trading_day_str(_dt.now())  # 未结转：今仓已属昨（显示口径）

        out = {}
        for tag in ("A", "B"):
            sym = vt_symbol_of(getattr(s, _LEGS[tag]))
            leg_orders = [order_to_dict(o) for o in orders if o.vt_symbol == sym]
            leg_trades = [trade_to_dict(t) for t in trades if t.vt_symbol == sym]
            long_pos = short_pos = long_yd = short_yd = 0
            for p in positions:
                if p.vt_symbol != sym:
                    continue
                yd = getattr(p, "yd_volume", 0) or 0
                d = _dir(p)
                if "long" in d:
                    long_pos += p.volume
                    long_yd += yd
                elif "short" in d:
                    short_pos += p.volume
                    short_yd += yd
            # 本策略自身今昨账本（2026-11-11 用户实证：柜台全账户口径会把共享腿
            # 他策略/手动仓都算进来——「点击 ag 显示全部 ag 仓位」）；今昨仓管理
            # 预填与展示只看本策略成交累计的账本
            own = self._own_display((s.leg_book or {}).get(sym.split(".")[0]) or {}, rolled)
            out[f"leg_{tag.lower()}"] = {
                "symbol": sym,
                "orders": leg_orders,
                "trades_recent": leg_trades,
                "long_pos": float(long_pos),
                "short_pos": float(short_pos),
                # 今昨拆分（上期所平仓需区分平今/平昨；yd_volume 来自 CTP 持仓日期）
                "long_today": float(long_pos - long_yd),
                "long_yd": float(long_yd),
                "short_today": float(short_pos - short_yd),
                "short_yd": float(short_yd),
                **own,  # own_long_today / own_long_yd / own_short_today / own_short_yd
                "chasing": chasing if tag == "A" else None,  # 主动腿 A 才有追价
            }
        return out

    def cancel_leg(self, strategy_id: int, leg: str) -> int:
        if leg not in _LEGS:
            raise ValueError(f"未知腿: {leg}（应为 A 或 B）")
        s: Strategy = self._store.get(strategy_id)
        if s is None:
            raise ValueError(f"策略不存在: {strategy_id}")
        sym = vt_symbol_of(getattr(s, _LEGS[leg]))
        active = [o for o in self._ctp.get_all_active_orders() if o.vt_symbol == sym]
        for o in active:
            self._ctp.cancel_order(o.vt_orderid)
        return len(active)

    def close_leg_to_target(self, strategy_id: int, leg: str, targets: dict) -> dict:
        """单腿平仓到目标数（今昨仓管理；2026-11-11 修订：按**本策略自身账本**差额平）。

        差额 = 本策略 leg_book 该桶 − 目标（填目标点按钮即平差额，2026-10-14 定稿），
        封顶柜台该桶实际可平（账本∩柜台逐桶——账本虚高/他策略占用时宁可少平，
        防超平被 CTP 拒单或吃他策略仓）；只平不开，今仓平今、昨仓平昨，对手价
        立即成交取向；绕过价差算法。发单带策略归属 reference（{APP_NAME}_{pair}）：
        成交回报自动回写本策略账本与价差份数——2026-11-11 用户实证：旧版无归属，
        平完后策略持仓纹丝不动，要等重连 clamp 才被纠正。
        targets: {long_today, long_yd, short_today, short_yd} 目标持仓（未填的项不动）。"""
        if leg not in _LEGS:
            raise ValueError(f"未知腿: {leg}（应为 A 或 B）")
        s: Strategy = self._store.get(strategy_id)
        if s is None:
            raise ValueError(f"策略不存在: {strategy_id}")
        from datetime import datetime as _dt

        from vnpy.trader.constant import Direction, Offset

        from faos_app.leg_book import roll_book

        roll_book(s, _dt.now())  # 跨交易日先结转（今昨口径与柜台一致）
        self._store.update(s)
        sym = vt_symbol_of(getattr(s, _LEGS[leg]))
        entry = (s.leg_book or {}).get(sym.split(".")[0]) or {}
        counter = self._leg_position_split(sym)
        tick = self._ctp.get_tick(sym)
        if tick is None or not (tick.bid_price_1 and tick.ask_price_1):
            raise ValueError(f"{sym} 无有效行情，无法定价平仓（稍候重试）")
        plans = [  # (字段, 方向, 开平, 委托价)
            ("long_today", Direction.SHORT, Offset.CLOSETODAY, tick.bid_price_1),
            ("long_yd", Direction.SHORT, Offset.CLOSEYESTERDAY, tick.bid_price_1),
            ("short_today", Direction.LONG, Offset.CLOSETODAY, tick.ask_price_1),
            ("short_yd", Direction.LONG, Offset.CLOSEYESTERDAY, tick.ask_price_1),
        ]
        sent = []
        shortfall = {}  # 账本有差额但柜台该桶无可平（他策略占用/已被动平）——只报不发
        for key, direction, offset, price in plans:
            want = targets.get(key)
            if want is None:
                continue  # 未填写的项不动
            want = float(want)
            if want < 0:
                raise ValueError("目标持仓不能为负数")
            own = float(entry.get(_BOOK_KEY[key], 0) or 0)
            delta = own - want
            if delta < -1e-9:
                raise ValueError(f"目标大于本策略持仓（{key} 当前 {own:g}）——只平不开")
            if delta <= 1e-9:
                continue
            vol = min(delta, float(counter.get(key, 0) or 0))  # 账本∩柜台逐桶
            if abs(vol - round(vol)) > 1e-6:
                raise ValueError(f"平仓数量必须为整数手（{key} 差额 {delta:g}）")
            volume = int(round(vol))
            if volume < delta - 1e-9:  # 柜台可平不足（含 0）：差额点名，宁可少平
                shortfall[key] = round(delta - volume, 6)
            if volume <= 0:
                continue
            vt_orderid = self._ctp.send_leg_order(sym, direction, offset, price, volume,
                                                  reference=f"{APP_NAME}_{s.pair}")
            if self._manual_order_registrar:
                self._manual_order_registrar(vt_orderid)  # 手动单：不计撤单风控
            sent.append({"key": key, "vt_orderid": vt_orderid, "direction": "卖" if direction == Direction.SHORT else "买",
                         "offset": "平今" if offset == Offset.CLOSETODAY else "平昨",
                         "price": price, "volume": volume})
        if not sent and not shortfall:
            raise ValueError("无平仓数量（目标与本策略持仓一致或未填写）")
        return {"symbol": sym, "sent": sent, "shortfall": shortfall}

    def _leg_position_split(self, sym: str) -> dict:
        """该合约当前持仓的今昨拆分 {long_today, long_yd, short_today, short_yd}。"""
        long_pos = short_pos = long_yd = short_yd = 0
        for p in self._ctp.get_positions():
            if p.vt_symbol != sym:
                continue
            yd = getattr(p, "yd_volume", 0) or 0
            d = _dir(p)
            if "long" in d:
                long_pos += p.volume
                long_yd += yd
            elif "short" in d:
                short_pos += p.volume
                short_yd += yd
        return {"long_today": long_pos - long_yd, "long_yd": long_yd,
                "short_today": short_pos - short_yd, "short_yd": short_yd}


def _dir(p) -> str:
    v = getattr(p.direction, "value", str(p.direction))
    return {"多": "long", "空": "short"}.get(v, str(v).lower())

def account_position_book(positions) -> dict:
    """账户级持仓簿（柜台实际，含双向）：{vt_symbol: {long_today,long_yd,short_today,short_yd}}。

    锁仓隔离后同一合约多空并存——用户定稿 2026-10-15：app 内直接可见真实持仓
    （与无限易一致），不再误以为策略间对冲掉了；今昨拆分供平今/平昨参考。"""
    book = {}
    for p in positions:
        if not p.volume:
            continue
        v = getattr(p.direction, "value", str(p.direction))
        d = {"多": "long", "空": "short"}.get(v, str(v).lower())
        if d not in ("long", "short"):
            continue
        yd = getattr(p, "yd_volume", 0) or 0
        row = book.setdefault(p.vt_symbol,
                              {"long_today": 0, "long_yd": 0, "short_today": 0, "short_yd": 0})
        row[f"{d}_yd"] += yd
        row[f"{d}_today"] += p.volume - yd
    return book
