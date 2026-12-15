"""策略管理器：创建/订阅/删除/停止/触发单挂管（行情订阅=本地 CTP 腿订阅，服务端行情链路已退役）。"""

import re
from datetime import datetime
from typing import Callable, Optional
from uuid import uuid4

from faos_app.models import SpreadQuote, Strategy, StrategyStatus, Trigger, TriggerAction
from faos_app.store import StrategyStore

_OPEN_ACTIONS = {TriggerAction.open_short, TriggerAction.open_long}
_LIQUID_TOP_N = 6  # 活跃月份截取数（持仓量前 N 参与组合；远月无报价=价差无法合成）
_SYMBOL_RE = re.compile(r"^[a-zA-Z]{1,3}\d{3,4}$")  # 合约号=品种字母+月号（ag2706；裸 2706 无行情）


def _valid_symbol(sym: str) -> bool:
    return bool(_SYMBOL_RE.match(sym))


def _filter_liquid_months_impl(product, matched, oi_hint):
    """有持仓量数据时只保留 OI 前 N 的月份（死腿远月不参与组合）。"""
    if not oi_hint:
        return matched
    ranked = sorted(((v, s) for s, v in ((sym, oi_hint.get(f"{sym}.SHFE", 0)) for sym in matched)
                     if v and v > 0), reverse=True)
    if len(ranked) <= _LIQUID_TOP_N:
        return [s for _, s in ranked] if ranked else matched
    return sorted(s for _, s in ranked[:_LIQUID_TOP_N])


def _is_delivery_month(symbol: str) -> bool:
    """合约交割月=当前月（如 10 月的 ag2610）→ 临近交割流动性枯竭，不参与组合。"""
    from datetime import date

    from faos_app.contract_seed import _contract_month

    ym = _contract_month(symbol)
    if not ym:
        return False
    today = date.today()
    return ym == (today.year, today.month)


def _has_position(s) -> bool:
    """策略是否有持仓记录：价差份或两腿账本任一桶非 0（手录/单腿残留均计入）。

    2026-12-05 用户需求（12-02 实证 #53）：交割月/非法合约的**自动清理只处理
    空策略**——有持仓的策略一旦被删，仓位在 FAOS 侧失管（只能重建策略+手录）。"""
    if (s.held_long_units or 0) > 1e-9 or (s.held_short_units or 0) > 1e-9:
        return True
    for entry in (s.leg_book or {}).values():
        for k in ("long_td", "long_yd", "short_td", "short_yd"):
            if (entry.get(k, 0) or 0) > 1e-9:
                return True
    return False


_SENTINEL_ABS = 999  # 「立即触发」哨兵价阈值（±999/±9999）：跳过配对校验


def _validate_price_pair(open_price: float, close_price: float, side_zh: str) -> None:
    """开平价差配对校验（2026-10-28 用户需求）：多开 < 多平、空开 > 空平——
    开平方向价差不满足时平仓必亏（低价开高价平/高价开低价平才有利润）。
    任一侧未设置（0）或为哨兵价（|价|≥999 立即触发用）→ 跳过。"""
    if open_price is None or close_price is None:  # 未设置（None）→ 无配对可校验
        return
    # 0 是合法价差值（2026-11-03 用户实证：空开 0/空平 22 曾因 not 0 被当未设置
    # 跳过校验放行——0 必须参与比较：0 > 22 不成立 → 拒）
    if abs(open_price) >= _SENTINEL_ABS or abs(close_price) >= _SENTINEL_ABS:
        return
    if side_zh == "做多" and open_price >= close_price:
        raise ValueError(
            f"做多开仓价 {open_price:g} 不低于平仓价 {close_price:g}"
            f"（多开必须小于多平：低价开、高价平才有利润）")
    if side_zh == "做空" and open_price <= close_price:
        raise ValueError(
            f"做空开仓价 {open_price:g} 不高于平仓价 {close_price:g}"
            f"（空开必须大于空平：高价开、低价平才有利润）")


_MANUAL_FIELD = {
    TriggerAction.open_short: "manual_open_short",
    TriggerAction.open_long: "manual_open_long",
    TriggerAction.close_short: "manual_close_short",
    TriggerAction.close_long: "manual_close_long",
}
_CLOSE_COMPANION = {
    TriggerAction.open_short: "manual_close_short",
    TriggerAction.open_long: "manual_close_long",
    TriggerAction.close_short: "manual_open_short",
    TriggerAction.close_long: "manual_open_long",
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class StrategyManager:
    def __init__(self, store: StrategyStore, push,
                 legs_subscriber: Optional[Callable[[list], None]] = None,
                 contracts_provider: Optional[Callable[[], list]] = None,
                 contract_stale_notifier: Optional[Callable[[str], None]] = None,
                 settings=None):
        self._store = store
        self._push = push
        self._legs_subscriber = legs_subscriber or (lambda symbols: None)  # CTP 行情订阅两腿
        self._contracts_provider = contracts_provider or (lambda: [])      # vnpy 合约列表（品种展开用）
        self._contract_stale_notifier = contract_stale_notifier or (lambda product: None)
        self._settings = settings
        self._pending_units_provider = None  # 在途算法净敞口查询（main 注入 spread_service.pending_units）
        self._close_risk_locked = False      # 收盘风控下单锁（窗口内拒新挂单）
        self._account_pool_provider = None   # 账户可平份数查询（main 注入 spread_service.account_close_pool）
        self._dominant_hints: dict[str, dict] = {}  # product -> {vt_symbol: 持仓量}（市场实测）
        # 停止策略时的扩展点（T10 的 spread_service 注册撤算法钩子）
        self.on_stop_hooks: list[Callable[[Strategy], None]] = []
        # 方向级停止扩展点：hook(strategy, side)，side ∈ {"short","long"}
        self.on_direction_stop_hooks: list[Callable[[Strategy, str], None]] = []
        self.ORDER_TYPES = ("对手价", "挂价", "最新价", "市价")

    @property
    def store(self) -> StrategyStore:
        return self._store

    @property
    def push(self):
        return self._push

    def set_close_risk_lock(self, on: bool) -> None:
        """收盘风控下单锁（True=窗口内拒新挂单；时点后自动解除）。"""
        self._close_risk_locked = bool(on)

    def set_pending_units_provider(self, fn) -> None:
        """在途算法净敞口查询注入（main 装配：spread_service.pending_units）。"""
        self._pending_units_provider = fn

    def set_account_pool_provider(self, fn) -> None:
        """账户实际可平份数查询注入（main 装配：spread_service.account_close_pool）。

        平仓池兜底（2026-10-21）：策略账本为 0 但柜台有仓（老策略/手动交易/账本
        漂移）时，按账户实际持仓放行平仓——避免「无限易明明有仓、FAOS 报无持仓」。"""
        self._account_pool_provider = fn

    def _account_pool(self, strategy: "Strategy", action) -> Optional[float]:
        """柜台实际可平份数；None=未知（未连接/查询失败）。"""
        if self._account_pool_provider is None:
            return None
        try:
            v = self._account_pool_provider(strategy, action)
            return None if v is None else float(v)
        except Exception:
            return None

    def close_pool(self, strategy: "Strategy", action) -> float:
        """可平份数（平仓按钮/点火校验统一口径）：策略账本 ∩ 柜台实际。

        - 柜台未知（未连接）→ 只信账本（离线不误挡）
        - 账本为 0 而柜台有仓（老策略/手动交易/账本漂移）→ 按柜台实际
        - 两者都有 → 取小（绝不超出柜台可平量，防溢出量走净仓转换反向开新仓）"""
        ledger = (strategy.held_short_units if action == TriggerAction.open_long
                  else strategy.held_long_units)
        acct = self._account_pool(strategy, action)
        if acct is None:
            return ledger
        if ledger < 1e-9:
            return acct
        return min(ledger, acct)

    def _pending_units(self, strategy_id: int) -> dict:
        """在途开仓方向份数 {"long","short"}；provider 缺席/异常时全 0。"""
        if self._pending_units_provider is None:
            return {"long": 0.0, "short": 0.0}
        try:
            v = self._pending_units_provider(strategy_id)
            return v if isinstance(v, dict) else {"long": 0.0, "short": 0.0}
        except Exception:
            return {"long": 0.0, "short": 0.0}

    # -- 创建 / 生命周期 ------------------------------------------------------

    def create_pair(self, leg_a: str, leg_b: str, single_lots: float, total_lots: float) -> Strategy:
        leg_a, leg_b = leg_a.strip(), leg_b.strip()
        if not leg_a or not leg_b or leg_a == leg_b:
            raise ValueError("合约对无效：两腿必须不同且非空")
        for leg in (leg_a, leg_b):
            if not _valid_symbol(leg):
                raise ValueError(
                    f"合约号 {leg} 无效：应为品种字母+月号，如 ag2706（漏品种前缀则永无行情，挂单永不触发）")
        if "&" in leg_a or "&" in leg_b:
            raise ValueError("合约号不能包含 &")
        if self._find_by_pair(f"{leg_a}&{leg_b}") is not None:
            raise ValueError(f"合约对 {leg_a}&{leg_b} 已存在（同一行情流不允许重复策略）")
        s = Strategy(
            id=self._store.next_id(), leg_a=leg_a, leg_b=leg_b,
            single_lots=single_lots, total_lots=total_lots,
            sort_key=self._next_sort_key(),
        )
        s.status = StrategyStatus.active  # 本地创建即生效（无服务端回执）
        self._store.add(s)
        self._legs_subscriber([f"{leg_a}.SHFE", f"{leg_b}.SHFE"])  # CTP 订阅两腿行情
        self._push.strategy(s)
        return s

    def _next_sort_key(self) -> float:
        return max((s.sort_key for s in self._store.list()), default=0) + 1

    def reorder_strategies(self, ordered_ids: list) -> list[Strategy]:
        """拖动排序（2026-10-14 定稿）：按传入顺序重排 sort_key（1..n）；
        未包含的策略按原序附后，未知 id 忽略，空单不动。"""
        items = sorted(self._store.list(), key=lambda x: (x.sort_key, x.id))
        by_id = {x.id: x for x in items}
        known = [i for i in ordered_ids if i in by_id]
        if not known:
            return items
        rest = [s.id for s in items if s.id not in set(known)]
        for idx, sid in enumerate(known + rest, start=1):
            st = by_id[sid]
            if st.sort_key != idx:
                st.sort_key = idx
                self._store.update(st)
                self._push.strategy(st)
        return sorted(self._store.list(), key=lambda x: (x.sort_key, x.id))

    def create_product(self, product: str, single_lots: float, total_lots: float) -> tuple[int, int]:
        """品种展开：B 腿固定为品种主力合约（配置覆盖>最近未来月），A 腿=其余合约依次配对。"""
        product = product.strip()
        if not product.isalpha():
            raise ValueError("品种代码应为纯字母，如 ag")
        from faos_app.contract_seed import symbols_for_product

        matched, seed_dominant, stale = symbols_for_product(
            product, self._contracts_provider())
        matched = [s for s in matched if not _is_delivery_month(s)]  # 当月交割=死腿（盘口枯竭，夜盘实测）
        matched = self._filter_liquid_months(product, matched)  # 远月死腿（OI 不足）剔除
        # 主力优先级：用户显式配置（月号或全名）> 市场持仓量实测 > 种子显式值 > 日期推断
        want = self._dominant_overrides().get(product.lower())
        configured = next((s for s in matched if s.endswith(str(want))), None) if want else None
        dominant = configured or self._dominant_hint_of(product, matched) or seed_dominant
        if not dominant:
            dominant = matched[0] if matched else ""
        if stale:  # 来源为种子/兜底（非开盘或 OMS 未就绪），提醒后仍可用（离线测试）
            self._contract_stale_notifier(product)
        if not matched:
            raise ValueError(f"品种 {product} 无可用合约（开盘连接 CTP 后自动刷新合约表；或检查品种代码）")
        others = [s for s in matched if s != dominant]
        created, legs = 0, []
        for sym in others:  # 组合：sym&主力（B 腿=主力，被动对冲腿）
            pair = f"{sym}&{dominant}"
            if self._find_by_pair(pair) is not None:
                continue
            s = Strategy(id=self._store.next_id(), leg_a=sym, leg_b=dominant,
                         product=product, single_lots=single_lots, total_lots=total_lots,
                         sort_key=self._next_sort_key(),
                         status=StrategyStatus.active)
            self._store.add(s)
            self._push.strategy(s)
            legs += [f"{sym}.SHFE", f"{dominant}.SHFE"]
            created += 1
        if legs:
            self._legs_subscriber(sorted(set(legs)))
        existing = sum(1 for s in self._store.list() if self._product_of(s.pair) == product)
        return created, existing

    def _filter_liquid_months(self, product: str, matched: list) -> list:
        hint = self._dominant_hints.get(product.strip().lower())
        try:
            return _filter_liquid_months_impl(product, matched, hint)
        except Exception:
            return matched

    def _dominant_overrides(self) -> dict:
        """主力配置覆盖（settings.product_dominant，可选）。"""
        return dict(getattr(self._settings, "product_dominant", None) or {})

    def set_dominant_hint(self, product: str, oi_map: dict) -> None:
        """市场持仓量提示（品种订阅前实测；create_product 时优先于日期推断）。"""
        product = product.strip().lower()
        self._dominant_hints[product] = dict(oi_map or {})
        try:  # 市场主力回写种子（离线兜底与下次刷新都用市场实测值）
            from faos_app.contract_seed import update_seed_dominant

            ranked = sorted(((v, c) for c, v in self._dominant_hints[product].items() if v > 0),
                            reverse=True)
            if ranked:
                update_seed_dominant(product, ranked[0][1].split(".")[0])
        except Exception:
            pass

    def _dominant_hint_of(self, product: str, matched: list) -> Optional[str]:
        hint = self._dominant_hints.get(product.strip().lower())
        if not hint:
            return None
        ranked = sorted(((oi, s) for s, oi in hint.items() if oi > 0), reverse=True)
        for _, vt in ranked:
            sym = vt.split(".")[0]
            if sym in matched:
                return sym
        return None

    def subscribe_product_contracts(self, product: str) -> list:
        """订阅该品种全部合约行情（为持仓量实测供数）；返回裸合约号列表。"""
        from faos_app.contract_seed import symbols_for_product

        matched, _, _ = symbols_for_product(product.strip().lower(), self._contracts_provider())
        if matched:
            self._legs_subscriber([f"{s}.SHFE" for s in matched])
        return matched

    def subscribe(self, strategy_id: int) -> Strategy:
        s = self._require(strategy_id)
        self._legs_subscriber([f"{s.leg_a}.SHFE", f"{s.leg_b}.SHFE"])
        if s.status in (StrategyStatus.unsubscribed, StrategyStatus.stopped):
            s.status = StrategyStatus.pending
            self._store.update(s)
            self._push.strategy(s)
        return s

    def delete(self, strategy_id: int) -> list[Strategy]:
        s = self._require(strategy_id)
        for hook in self.on_stop_hooks:  # 撤算法/触发单，避免孤儿腿
            hook(s)
        self._store.remove(strategy_id)
        self._push.strategy_deleted(strategy_id)
        return self._store.list()

    def delete_product(self, product: str) -> list[Strategy]:
        """品种退订：删除该品种全部策略并一次批量退订行情。"""
        product = product.strip().lower()
        if not product.isalpha():
            raise ValueError("品种代码应为纯字母，如 ag")
        matched = [s for s in self._store.list()
                   if self._product_of(s.pair).lower() == product]
        for s in matched:
            for hook in self.on_stop_hooks:
                hook(s)
            self._store.remove(s.id)
            self._push.strategy_deleted(s.id)
        return self._store.list()

    def stop(self, strategy_id: int) -> Strategy:
        """停止：撤触发单+停算法，策略保持在线（active）——重启式下单需可再挂单。"""
        s = self._require(strategy_id)
        from faos_app.log import log

        log(f"FAOS_OP #{strategy_id} {s.pair} 停止策略（撤挂单 "
            f"{[(t.action.value, t.spread) for t in s.triggers] or '无'}+停算法 {s.active_algos or '无'}，持仓保留）")
        for hook in self.on_stop_hooks:
            hook(s)
        s.triggers = []
        s.active_algos = []
        s.executing_action = None  # DONE 事件可能晚到/永不到，方向不残留幻影
        s.status = StrategyStatus.active  # 一律保持在线（pending 期间停止同样转 active，回执由严格同步处理）
        self._store.update(s)
        self._push.strategy(s)
        return s

    def resubscribe_all(self) -> int:
        """重订全部策略两腿行情（登录成功/on_ready 兜底——会话态订阅防丢）。"""
        all_legs = sorted({f"{s.leg_a}.SHFE" for s in self._store.list()}
                          | {f"{s.leg_b}.SHFE" for s in self._store.list()})
        if all_legs:
            self._legs_subscriber(all_legs)
        return len(all_legs)

    def stop_all(self) -> list[Strategy]:
        """一键停止全部策略（撤触发单+停算法，持仓保留，策略保持在线）。"""
        from faos_app.log import log

        log(f"FAOS_OP 全部停止（{len(self._store.list())} 个策略，撤挂单+停算法，持仓保留）")
        for s in list(self._store.list()):
            self.stop(s.id)
        return self._store.list()

    def set_config(self, strategy_id: int, slip_a=None,
                   slip_b=None, order_type_a=None, order_type_b=None,
                   max_cancels_a=None,
                   auto_cycle_short=None, auto_cycle_long=None) -> Strategy:
        """策略交易参数：AB 腿各自的滑点与报单类型；自动开平循环开关（方向独立）。"""
        s = self._require(strategy_id)
        if slip_a is not None:
            if slip_a < 0:
                raise ValueError("A 腿滑点不能为负数")
            s.slip_a = slip_a
        if slip_b is not None:
            if slip_b < 0:
                raise ValueError("B 腿滑点不能为负数")
            s.slip_b = slip_b
        for field, val in (("order_type_a", order_type_a), ("order_type_b", order_type_b)):
            if val is not None:
                if val not in self.ORDER_TYPES:
                    raise ValueError(f"报单类型无效，应为 {'/'.join(self.ORDER_TYPES)}")
                setattr(s, field, val)
        if max_cancels_a is not None:
            # 2026-10-17 定稿：A 腿撤单上限上限=2000——不填默认 2000，超过按 2000 处理
            if max_cancels_a < 1:
                raise ValueError("A 腿撤单上限必须为正数")
            s.max_cancels_a = min(int(max_cancels_a), 2000)
        for field, val in (("auto_cycle_short", auto_cycle_short),
                           ("auto_cycle_long", auto_cycle_long)):
            if val is not None:  # 自动开平（2026-11-21）：None=不改
                setattr(s, field, bool(val))
        self._store.update(s)
        self._push.strategy(s)
        return s

    def stop_direction(self, strategy_id: int, side: str) -> Strategy:
        """方向级停止：撤销该侧触发单，停该侧算法，持仓保留。

        归属侧（2026-10-20 夜盘实证修订）：平仓通道单反向归属——平空仓挂的
        open_long(is_close) 属做空侧（用户在做空区点平仓/停止平仓），平多仓的
        open_short(is_close) 属做多侧；普通开仓挂单按 action 本侧。"""
        if side not in ("short", "long"):
            raise ValueError(f"未知方向: {side}")
        s = self._require(strategy_id)
        from faos_app.log import log

        log(f"FAOS_OP #{strategy_id} {s.pair} 停止{'做空' if side == 'short' else '做多'}侧"
            f"（撤挂单+停该侧算法，持仓保留）")

        def on_side(action_value: str, is_close: bool) -> bool:
            base = "short" if action_value in ("open_short", "close_short") else "long"
            if not is_close or action_value not in ("open_short", "open_long"):
                return base == side  # 普通挂单/原生平仓动作按本侧
            return base != side  # 平仓通道反向单：反转归属（平空=open_long→做空侧）

        s.triggers = [t for t in s.triggers if not on_side(t.action.value, bool(t.is_close))]
        for hook in self.on_direction_stop_hooks:
            hook(s, side)
        if not s.active_algos:
            s.executing_action = None  # 本侧算法停后无其它算法 → 方向交还 held_units 驱动
            s.status = StrategyStatus.armed if s.triggers else StrategyStatus.active
        self._store.update(s)
        self._push.strategy(s)
        return s

    def set_lots(self, strategy_id: int, single_lots: Optional[float] = None,
                 total_lots: Optional[float] = None) -> Strategy:
        s = self._require(strategy_id)
        old = (s.single_lots, s.total_lots)
        if single_lots is not None:
            if single_lots <= 0:
                raise ValueError("单份必须为正数")
            s.single_lots = single_lots
        if total_lots is not None:
            if total_lots < 0:
                raise ValueError("总份不能为负数")
            s.total_lots = total_lots
        if s.single_lots > s.total_lots:
            raise ValueError("单份不能大于总份")
        from faos_app.log import log

        log(f"FAOS_OP #{strategy_id} {s.pair} 设置份数 单份/总份 {old[0]:g}/{old[1]:g} → "
            f"{s.single_lots:g}/{s.total_lots:g}")
        self._store.update(s)
        self._push.strategy(s)
        return s

    # -- 触发单 ---------------------------------------------------------------

    def save_manual_prices(self, strategy_id: int, open_short=None, close_short=None,
                           open_long=None, close_long=None,
                           stop_loss: bool = False) -> Strategy:
        """保存人工差价（不下单、不动触发单）——「修改」按钮在无在途挂单时的通道。

        2026-12-08 用户实证：差价的唯一持久化途径曾是「成功挂/改单」，无挂单点
        修改只弹警告不保存。2026-12-15 用户实证补充：保存差价也要做开平配对
        校验（多开<多平、空开>空平；12-14 log 多开 -3 / 多平 -9 被直接保存放行）；
        **stop_loss=True（止损标记）跳过配对校验**（保留止损允许，2026-12-15 用户
        定稿）；哨兵价不落（与 place_trigger 同口径，±999 立即触发测试价不冲掉人工价）。"""
        s = self._require(strategy_id)
        updates = {}
        for val, field in ((open_short, "manual_open_short"),
                           (close_short, "manual_close_short"),
                           (open_long, "manual_open_long"),
                           (close_long, "manual_close_long")):
            if val is None:
                continue  # 未填字段不动（部分保存）
            if abs(float(val)) >= _SENTINEL_ABS:
                continue  # 哨兵价不落盘（测试/立即触发单不冲掉人工价差）
            updates[field] = float(val)
        if not updates:
            return s
        if not stop_loss:
            # 以「写入后的生效值」校验（新值优先、未写侧用已存值；未设置侧跳过）
            def _eff(field):
                return updates.get(field, getattr(s, field))

            _validate_price_pair(_eff("manual_open_long"), _eff("manual_close_long"), "做多")
            _validate_price_pair(_eff("manual_open_short"), _eff("manual_close_short"), "做空")
        for field, val in updates.items():
            setattr(s, field, val)
        from faos_app.log import log

        log(f"FAOS_OP #{strategy_id} {s.pair} 保存差价（未下单"
            f"{'·止损标记' if stop_loss else ''}）"
            f" 空开={s.manual_open_short} 空平={s.manual_close_short}"
            f" 多开={s.manual_open_long} 多平={s.manual_close_long}")
        self._store.update(s)
        self._push.strategy(s)
        return s

    def place_trigger(self, strategy_id: int, action: TriggerAction, spread: float,
                      lots: Optional[float] = None, companion_spread: Optional[float] = None,
                      replace_trigger_id: Optional[str] = None,
                      is_close_order: bool = False,
                      timeout_rearm: int = 0,
                      skip_pair_check: bool = False,
                      stop_loss: bool = False) -> Trigger:
        """挂触发单；被拒（重复/超总份/无持仓等）时写 FAOS_TRIGGER_REJECT 日志再抛出。

        2026-10-13 实测教训：用户平仓被拒但 faos.log 无痕迹，问题无法定位——
        被拒的挂单必须留证据（REJECT 带持仓/总份上下文）。replace_trigger_id=
        修改挂单价场景（净敞口按新旧差值计）。stop_loss=止损标记（跳过配对校验，
        2026-12-15 用户定稿：保留止损允许，平仓默认仍受多平>多开约束）。"""
        try:
            return self._place_trigger(strategy_id, action, spread, lots, companion_spread,
                                       replace_trigger_id, is_close_order, timeout_rearm,
                                       skip_pair_check, stop_loss)
        except ValueError as e:
            from faos_app.log import log

            st = self._require(strategy_id)
            log(f"FAOS_TRIGGER_REJECT #{strategy_id} {action.value}@{spread} "
                f"lots={lots if lots is not None else '默认'} {e} "
                f"[held={st.held_units:+g} 总份={st.total_lots:g} "
                f"挂单={[(t.action.value, t.spread) for t in st.triggers] or '无'}]")
            raise

    def _place_trigger(self, strategy_id: int, action: TriggerAction, spread: float,
                       lots: Optional[float] = None, companion_spread: Optional[float] = None,
                       replace_trigger_id: Optional[str] = None,
                       is_close_order: bool = False,
                       timeout_rearm: int = 0,
                       skip_pair_check: bool = False,
                       stop_loss: bool = False) -> Trigger:
        s = self._require(strategy_id)
        if self._close_risk_locked:
            raise ValueError("临近收盘/休市（风控锁），时点前暂不接受新挂单，时点后自动恢复")
        if s.status == StrategyStatus.stopped:
            raise ValueError("策略已停止，无法挂触发单")
        lots = s.single_lots if lots is None else lots
        if lots <= 0:
            raise ValueError("手数必须为正数")
        # 平仓份数封顶持仓（2026-10-20 实证「持 1 平 2 → 溢出量走净仓转换开新仓」：
        # 单腿+错向敞口）——平仓按钮通道一律 clamp 到该方向持仓份数，无仓拒单。
        # 2026-10-20 夜盘修订：按方向双向份（锁仓时净额=0 会误拒双向持仓的平仓）
        if is_close_order and action in _OPEN_ACTIONS:
            pool = self.close_pool(s, action)  # 账本 ∩ 柜台实际（见 close_pool 口径）
            if pool < 1e-9:
                # 2026-11-19 用户实证「报错但也能平出来」：旧文案硬编码「均为 0」且
                # 不区分在途平仓——本方向平仓算法执行中时柜台被冻结、可平为 0，等成交
                # 即可，勿重复点击；真无仓时报实际数值并指路「修改持仓」对齐
                if s.executing_action == action.value and s.active_algos:
                    raise ValueError("该方向已有平仓委托在途（执行中），请等成交回报，勿重复点击")
                ledger = (s.held_short_units if action == TriggerAction.open_long
                          else s.held_long_units)
                acct = self._account_pool(s, action)
                raise ValueError(
                    f"该方向无价差持仓可平（策略账本 {ledger:g} 手 / 柜台可平 "
                    + ("未知" if acct is None else f"{acct:g} 手")
                    + "）——如已在无限易平掉/本无此仓，请在今昨仓管理「修改持仓」录入实际持仓对齐")
            lots = min(lots, pool)
        # 开平语义第五次演进（2026-10-19 夜盘实测后用户终稿）：反方向挂单恢复为
        # 正常开仓（上期所双向锁仓=设计效果，与同向加仓一致）；平仓唯一入口仍是
        # 「平仓」按钮的 is_close 通道。此前当日曾停用反方向（防程序猜平仓意图），
        # 实测用户持仓位时反向开单被一律拦下（faos.log 21:31 REJECT 实证）——
        # 误导源是 UI 按持仓方向猜「平仓」标注，改为按单据 is_close 真实通道标注。
        same = next((t for t in s.triggers
                     if t.action == action
                     and bool(getattr(t, "is_close", False)) == bool(is_close_order)), None)
        if same is not None and same.trigger_id != replace_trigger_id:
            if is_close_order:
                raise ValueError("该方向已有平仓触发单（请用「平仓」按钮改价或等待成交）")
            if action in _OPEN_ACTIONS:
                raise ValueError("该方向开仓触发单已存在（做空/做多可并存，同方向仅一张），请用「修改」改价")
            raise ValueError("该方向平仓触发单已存在")
        if action == TriggerAction.close_short and s.held_units >= 0:
            raise ValueError("无空头价差持仓，无法挂空平触发单")
        if action == TriggerAction.close_long and s.held_units <= 0:
            raise ValueError("无多头价差持仓，无法挂多平触发单")
        if action in _OPEN_ACTIONS and not is_close_order:
            # 总份校验（方向独立口径）；平仓通道（is_close）不占额度——份数已 clamp 到持仓；
            # 修改挂单价（replace）时旧挂单将被撤掉——净敞口按新旧差值计
            # （2026-10-15 夜盘实证：持仓满份时改自己挂单的价被误拒，只能调总份绕过）；
            # 在途算法计入（2026-10-20 实证：执行中 held 未更新，1 秒双挂 → 总份 1 开成 2 份）
            effective = lots
            if replace_trigger_id is not None:
                old_t = next((t for t in s.triggers
                              if t.trigger_id == replace_trigger_id and t.action == action), None)
                if old_t is not None:
                    effective = lots - old_t.lots
            # 方向独立口径（2026-10-24 用户定稿）：做多/做空各自限总份、互不占用
            # （例：单份 2 总份 4 → 多仓可开满 4 份，同时空仓也可开满 4 份）；
            # 在途开仓计入（执行中 held 未更新，防 1 秒双挂超额）；平仓通道不占额度。
            key = "long" if action == TriggerAction.open_long else "short"
            pend = self._pending_units(s.id)
            held_dir = s.held_long_units if key == "long" else s.held_short_units
            after = round(held_dir + pend[key] + effective, 6)
            if after > s.total_lots:
                raise ValueError(
                    f"超出{'做多' if key == 'long' else '做空'}总份限制："
                    f"持仓 {held_dir:g} + 在途 {pend[key]:g} + 本单 {effective:g}"
                    f" = {after:g} 份 > 总份 {s.total_lots:g} 份（做多/做空各自限总份）")
        # 开平价差配对校验（2026-10-28）：按**通道侧**定位开/平字段——平仓通道
        # 反向归属（平空=open_long(is_close) 属做空侧，平多=open_short(is_close)
        # 属做多侧，与方向级停止同一口径）；以写入后的生效值校验（新值优先、
        # 未写侧用已存值）；哨兵价/未设置跳过
        if is_close_order:
            side_zh = "做空" if action == TriggerAction.open_long else "做多"
        elif action in (TriggerAction.open_short, TriggerAction.close_short):
            side_zh = "做空"
        else:
            side_zh = "做多"
        if side_zh == "做空":
            open_f, close_f = "manual_open_short", "manual_close_short"
        else:
            open_f, close_f = "manual_open_long", "manual_close_long"
        writes_open = not is_close_order and action in (TriggerAction.open_short,
                                                        TriggerAction.open_long)
        writes_close = (is_close_order and action in (TriggerAction.open_short,
                                                      TriggerAction.open_long)) \
            or action in (TriggerAction.close_short, TriggerAction.close_long)
        if not skip_pair_check and not stop_loss:
            if writes_open:
                new_open = spread
                new_close = companion_spread if companion_spread is not None \
                    else getattr(s, close_f)
                # 开仓配对校验（2026-10-28 用户需求：多开 < 多平、空开 > 空平）。
                # 自动开平接力不校验（skip_pair_check，2026-11-24 用户实证：第一手
                # 开 -2 平 -9 后改第二手 开 3 平 2.5，平仓成交后链挂开仓单被「空开 -1
                # 不高于空平 2.5」拦死断链、剩 3 手空仓无人管——循环是用户明确开启的
                # 既定策略，每手价差本就人工填写，程序不猜盈亏）
                _validate_price_pair(new_open, new_close, side_zh)
            elif writes_close:
                # 平仓对已存开价校验（2026-12-15 用户实证恢复 10-28 口径：12-14 09:35
                # 多开 -3、多平 -9 的倒挂平仓被判为「平仓的限制没加上」）。默认强制；
                # 止损平仓由显式 stop_loss 标记放行（保留 11-02 止损自由，用户定稿）。
                _validate_price_pair(getattr(s, open_f), spread, side_zh)
        # 平仓单只写平价字段（含平仓通道反向单与原生 close_* 动作）
        # 哨兵价不落策略价差（2026-11-11 用户实证：±999/±9999 立即触发/测试单
        # 会把人工保存的差价冲掉，之后输入框与表格列显示的都是哨兵值）
        sentinel = abs(float(spread)) >= _SENTINEL_ABS
        if is_close_order and action in (TriggerAction.open_short, TriggerAction.open_long):
            # 平仓通道价格写入对应侧平价字段（2026-10-28 修存量 bug：旧实现按
            # 动作写字段——平空把空平价覆盖进 manual_open_long 多开价列）
            if not sentinel:
                setattr(s, close_f, spread)
        elif not sentinel:
            setattr(s, _MANUAL_FIELD[action], spread)  # 下单价保存进策略价差（行情退役后差价来源=人工）
        if companion_spread is not None and abs(float(companion_spread)) < _SENTINEL_ABS:
            # 开仓下单时对应平仓价一并保存（用户定稿）；哨兵同样不落
            setattr(s, _CLOSE_COMPANION[action], companion_spread)
        from faos_app.log import log

        log(f"FAOS_TRIGGER_PLACED #{s.id} {s.pair} {action.value}@{spread} lots={lots}"
            f"{'（平仓通道）' if is_close_order else ''}"
            f"{'（止损）' if stop_loss else ''}"
            + (f"（超时重挂 第{timeout_rearm}次）" if timeout_rearm else ""))
        t = Trigger(trigger_id=f"t{uuid4().hex[:8]}", action=action, spread=spread, lots=lots,
                    is_close=is_close_order, stop_loss=bool(stop_loss), rearm_count=timeout_rearm)
        s.triggers.append(t)
        if s.status in (StrategyStatus.active, StrategyStatus.unsubscribed, StrategyStatus.pending):
            s.status = StrategyStatus.armed
        self._store.update(s)
        self._push.strategy(s)
        return t

    def cancel_trigger(self, strategy_id: int, trigger_id: str) -> Strategy:
        s = self._require(strategy_id)
        t = next((x for x in s.triggers if x.trigger_id == trigger_id), None)
        if t is not None:
            from faos_app.log import log

            log(f"FAOS_OP #{strategy_id} {s.pair} 撤销挂单 {t.action.value}@{t.spread}"
                f"{'（平仓通道）' if t.is_close else ''}")
        s.triggers = [t2 for t2 in s.triggers if t2.trigger_id != trigger_id]
        if s.status == StrategyStatus.armed and not s.triggers:
            s.status = StrategyStatus.active
        self._store.update(s)
        self._push.strategy(s)
        return s

    # -- 重启恢复 ---------------------------------------------------------------

    def replace_from_cloud(self, strategies: list) -> int:
        """云端数据整体替换本地（2026-10-27 定稿云端优先）：落盘→recover→推送前端。

        2026-11-12 用户需求「策略不存在的自动删除」：被云端移除/被 recover 失效
        清理（死腿/非法合约）的本机策略逐条推删除事件——前端自动删幽灵行（旧
        实现只 upsert 新集，被覆盖掉的策略永远留在表格，操作全报「策略不存在」、
        轮询刷 stderr「策略不存在: N」）。返回保留条数。"""
        old_ids = {s.id for s in self._store.list()}
        self._store.replace_all(strategies)
        self.recover()  # 触发单保留重挂、订阅是会话态必须重订；死腿/非法合约在 recover 内自动清理
        removed = sorted(old_ids - {s.id for s in self._store.list()})
        for sid in removed:
            self._push.strategy_deleted(sid)  # 前端移除该行+清选中（幽灵行自动删除）
        for s in self._store.list():
            self._push.strategy(s)
        if removed:
            from faos_app.log import log

            names = "、".join(f"#{i}" for i in removed)
            log(f"FAOS_CLOUD_REMOVED {names}（云端覆盖后本机不再存在的策略，已推送前端删除）")
            self._push.notice(
                "warn", f"云端策略同步：本机 {len(removed)} 条策略已被云端数据移除（{names}）"
                "——已从列表删除；其柜台持仓不受影响，请与无限易核对")
        return len(self._store.list())

    def set_leg_book(self, strategy_id: int, legs: dict) -> Strategy:
        """修改持仓：直接改写策略今昨账本（2026-11-12 用户定稿：保存即生效，
        不发委托——账本修正/录入用，对齐无限易实际持仓）。

        legs: {"A": {long_today, long_yd, short_today, short_yd},
               "B": {...}} 两腿目标桶（手数，非负整数）。旧实现只存隐藏目标
        不动账本——用户点保存期望策略持仓随之变化（两次实证反馈）。
        跨交易日先结转（输入值=当前交易日口径）；价差份数按两腿取小重算
        （配对口径），策略行持仓列（前端读 leg_book）即时反映。"""
        s = self._require(strategy_id)
        from datetime import datetime as _dt

        from faos_app.leg_book import _leg_entry, recompute_held_units, roll_book
        from faos_app.spread_service import vt_symbol_of

        roll_book(s, _dt.now())  # 输入值=当前交易日口径，先结转再写
        for tag, field in (("A", "leg_a"), ("B", "leg_b")):
            want = legs.get(tag)
            if want is None:
                continue  # 未填的腿不动
            sym = vt_symbol_of(getattr(s, field)).split(".")[0]
            entry = _leg_entry(s, sym)
            for k, book_key in (("long_today", "long_td"), ("long_yd", "long_yd"),
                                ("short_today", "short_td"), ("short_yd", "short_yd")):
                v = want.get(k)
                if v is None:
                    continue  # 未填的桶不动
                v = float(v)
                if v < 0:
                    raise ValueError("持仓不能为负数")
                if abs(v - round(v)) > 1e-6:
                    raise ValueError(f"持仓必须为整数手（{tag}腿 {k}={v:g}）")
                entry[book_key] = float(round(v, 6))
        recompute_held_units(s, str(s.leg_a).split(".")[0], str(s.leg_b).split(".")[0])
        self._store.update(s)
        self._push.strategy(s)
        from faos_app.log import log

        log(f"FAOS_OP #{s.id} {s.pair} 修改持仓（账本直改，未发委托）"
            + "；".join(f"{t}={legs.get(t)}" for t in ("A", "B") if legs.get(t) is not None))
        return s

    def align_ledger_to_counter(self, ctp, snapshot=None,
                                snapshot_path=None, account="") -> int:
        """首次登录持仓对账（2026-11-20 用户定稿：**持仓以柜台账本为准**）。

        策略今昨账本与柜台实际不一致 → 自动改为柜台持仓。仅本会话首次就绪执行
        （main 等持仓查询稳定后调度；重连时在途委托会冻结柜台量，对齐会误裁）。
        规则（按合约+方向逐项）：
        - 仅一个策略认领 → 该方向两桶整桶对齐柜台（幽灵削零/无主仓归属双向生效；
          对手方向锁仓桶不动）；
        - 零认领且柜台有仓 → 恰有一个策略的合约对含此合约时归属给它（无限易
          手动仓录入），多策略共用合约则不猜、由对账告警点名；
        - 多策略认领且合计 > 柜台（超认/幽灵）→ **桶级证据归因优先**（2026-11-20
          用户质询「削最小认领可能误削真实仓」）：柜台相对上次快照在某桶减少
          N 手=该桶被外部平掉 N 手，唯一持有该桶的认领者被削——证据归因；无快照
          或证据歧义（多者持有同一桶）才回落「削最小认领」启发式（日志标注）；
        - 多策略认领且合计 < 柜台 → 不自动归属（close_pool「账本 0 按柜台」兜底
          已可平），留对账告警。
        对齐后落盘柜台快照（下次对账的证据基线）。返回修正条数。"""
        from datetime import datetime as _dt

        from faos_app.leg_book import roll_book
        from faos_app.leg_ops import account_position_book
        from faos_app.spread_service import vt_symbol_of

        counter = account_position_book(ctp.get_positions())
        if counter is None:
            counter = {}
        strategies = self._store.list()
        fixes = []
        changed_ids = set()

        # 认领表：(裸合约, 方向) → [(策略, entry)]；合约 → 含它的策略（归属候选）
        claims: dict = {}
        owners: dict = {}
        for s in strategies:
            roll_book(s, _dt.now())
            syms = set()
            for leg_field in ("leg_a", "leg_b"):
                sym = str(getattr(s, leg_field)).split(".")[0]
                syms.add(sym)
                entry = (s.leg_book or {}).get(sym)
                if not entry:
                    continue
                for d in ("long", "short"):
                    tot = max(0.0, float(entry.get(f"{d}_td", 0) or 0)) \
                        + max(0.0, float(entry.get(f"{d}_yd", 0) or 0))
                    if tot > 1e-9:
                        claims.setdefault(sym, {}).setdefault(d, []).append((s, entry))
            for sym in syms:
                owners.setdefault(sym, []).append(s)

        def _counter_buckets(sym):
            row = counter.get(vt_symbol_of(sym))
            return row or {"long_today": 0.0, "long_yd": 0.0,
                           "short_today": 0.0, "short_yd": 0.0}

        for sym, dirs in claims.items():
            row = _counter_buckets(sym)
            for d in ("long", "short"):
                c_total = max(0.0, float(row.get(f"{d}_today", 0) or 0)) \
                    + max(0.0, float(row.get(f"{d}_yd", 0) or 0))
                cl = dirs.get(d, [])
                claimed = sum(max(0.0, e.get(f"{d}_td", 0) or 0)
                              + max(0.0, e.get(f"{d}_yd", 0) or 0) for _, e in cl)
                if len(cl) == 1 and abs(claimed - c_total) > 1e-9:
                    s0, e0 = cl[0]
                    e0[f"{d}_td"] = float(row.get(f"{d}_today", 0) or 0)
                    e0[f"{d}_yd"] = float(row.get(f"{d}_yd", 0) or 0)
                    fixes.append(f"#{s0.id} {sym} {d} 对齐柜台 "
                                 f"今{e0[f'{d}_td']:g}/昨{e0[f'{d}_yd']:g}")
                    changed_ids.add(s0.id)
                elif len(cl) > 1 and claimed > c_total + 1e-9:
                    excess = round(claimed - c_total, 6)
                    # 桶级证据归因优先（2026-11-20 用户质询「削最小认领可能误削真实
                    # 仓」）：柜台相对快照在某桶减少 N 手=该桶被外部平掉 N 手——唯一
                    # 持有该桶的认领者被削；无快照/证据歧义才回落「削最小认领」
                    # 启发式（fixes 文本标注「启发式」）
                    snap_row = (snapshot or {}).get(vt_symbol_of(sym)) or {}
                    while excess > 1e-9:
                        did = False
                        for cb, bk in (("today", "td"), ("yd", "yd")):
                            closed = max(0.0, float(snap_row.get(f"{d}_{cb}", 0) or 0)
                                         - float(row.get(f"{d}_{cb}", 0) or 0))
                            cands = [x for x in cl
                                     if float(x[1].get(f"{d}_{bk}", 0) or 0) > 1e-9]
                            if closed > 1e-9 and len(cands) == 1:
                                e = cands[0][1]
                                cut = min(excess, closed, float(e[f"{d}_{bk}"]))
                                if cut > 1e-9:
                                    e[f"{d}_{bk}"] = round(float(e[f"{d}_{bk}"]) - cut, 6)
                                    excess = round(excess - cut, 6)
                                    fixes.append(f"#{cands[0][0].id} {sym} {d}{bk} "
                                                 f"证据削减 {cut:g} 手（快照增量：该桶被外部平掉）")
                                    changed_ids.add(cands[0][0].id)
                                    did = True
                        if not did:
                            cl2 = sorted(cl, key=lambda x: max(0.0, x[1].get(f"{d}_td", 0) or 0)
                                         + max(0.0, x[1].get(f"{d}_yd", 0) or 0))
                            tgt = next((x for x in cl2
                                        if max(0.0, x[1].get(f"{d}_td", 0) or 0)
                                        + max(0.0, x[1].get(f"{d}_yd", 0) or 0) > 1e-9), None)
                            if tgt is None:
                                break
                            e = tgt[1]
                            cut = min(excess, max(0.0, float(e.get(f"{d}_yd", 0) or 0)))
                            if cut > 1e-9:
                                e[f"{d}_yd"] = round(float(e[f"{d}_yd"]) - cut, 6)
                                excess = round(excess - cut, 6)
                            cut2 = min(excess, max(0.0, float(e.get(f"{d}_td", 0) or 0)))
                            if cut2 > 1e-9:
                                e[f"{d}_td"] = round(float(e[f"{d}_td"]) - cut2, 6)
                                excess = round(excess - cut2, 6)
                            if cut + cut2 <= 1e-9:
                                break
                            fixes.append(f"#{tgt[0].id} {sym} {d} 超认削减 {cut + cut2:g} 手"
                                         "（无快照证据，启发式削最小认领）")
                            changed_ids.add(tgt[0].id)
                            did = True
                        if not did:
                            break

        # 零认领且柜台有仓：恰有一个策略的合约对含此合约 → 归属（录入实际持仓）
        for sym in sorted(set(counter) | set(owners)):
            raw = sym.split(".")[0]
            row = counter.get(sym) or _counter_buckets(raw)
            for d in ("long", "short"):
                c_total = max(0.0, float(row.get(f"{d}_today", 0) or 0)) \
                    + max(0.0, float(row.get(f"{d}_yd", 0) or 0))
                if c_total <= 1e-9 or claims.get(raw, {}).get(d):
                    continue  # 有认领的上面已处理
                cands = owners.get(raw, [])
                if len(cands) != 1:
                    continue  # 多策略共用合约：不猜归属，对账告警兜底
                s0 = cands[0]
                if s0.leg_book is None:
                    s0.leg_book = {}
                e0 = s0.leg_book.setdefault(
                    raw, {"long_td": 0, "long_yd": 0, "short_td": 0, "short_yd": 0})
                have = max(0.0, float(e0.get(f"{d}_td", 0) or 0)) \
                    + max(0.0, float(e0.get(f"{d}_yd", 0) or 0))
                if have > 1e-9:
                    continue  # 已有认领（兜底防重）
                e0[f"{d}_td"] = float(row.get(f"{d}_today", 0) or 0)
                e0[f"{d}_yd"] = float(row.get(f"{d}_yd", 0) or 0)
                fixes.append(f"#{s0.id} {raw} {d} 无主仓归属柜台 "
                             f"今{e0[f'{d}_td']:g}/昨{e0[f'{d}_yd']:g}")
                changed_ids.add(s0.id)

        from faos_app.leg_book import recompute_held_units

        for s in strategies:
            need = s.id in changed_ids
            if not need and not (s.held_long_units or s.held_short_units):
                # 账本漂移自愈（2026-11-30 用户实证「有仓平不出/平仓按钮灰」）：
                # held 双向均为 0 但自身两腿账本可配对——历史上被错误裁剪（旧
                # clamp 两腿同向取小公式）或云端旧数据写过 0。上面的对齐已保证
                # 账本不超柜台，按两腿账本重算补回即为物理有效值；held 非 0 的
                # 策略不参与（持有份唯一事实源=自身成交账本，drift 由对账告警）。
                need = True
            if not need:
                continue
            if recompute_held_units(s, str(s.leg_a).split(".")[0],
                                    str(s.leg_b).split(".")[0]):
                self._store.update(s)
                self._push.strategy(s)
                if s.id not in changed_ids:
                    fixes.append(f"#{s.id} {s.pair} 价差份按两腿账本恢复 "
                                 f"多{s.held_long_units:g}/空{s.held_short_units:g}"
                                 f"（账本自愈）")
        if fixes:
            from faos_app.log import log

            log(f"FAOS_LEDGER_ALIGNED {len(fixes)} 条：" + "、".join(fixes)
                + "（首次登录对账：柜台为准+两腿账本自愈）")
            self._push.notice(
                "warn", f"首次登录持仓对账：{len(fixes)} 处策略账本与柜台不一致，"
                "已按柜台实际持仓/自身两腿账本自动对齐（" + "；".join(fixes[:6])
                + ("…" if len(fixes) > 6 else "") + "）——如与预期不符请在今昨仓管理核对")
        if snapshot_path:  # 对齐后落盘新基线（下次对账的证据；无修正也落）
            from faos_app.counter_snapshot import save_snapshot

            save_snapshot(snapshot_path, account, ctp.get_positions())
        return len(fixes)

    def _expire_stale_triggers(self, s, now) -> int:
        """清除归属交易日早于当前交易日的遗留挂单（返回清除张数）。

        2026-12-15 用户实证（12-14 20:50 重启）：上一交易日日盘挂单被 recover 原样
        重挂（armed），21:00 夜盘开盘按旧价自动成交多笔。跨交易日必须清空旧挂单；
        15:00 收盘后~20:59（夜盘准备）挂的单归属下一交易日、21:00 边界不清
        （见 leg_book.trigger_trading_day）。"""
        from faos_app.leg_book import trigger_trading_day, trading_day_str

        cur = trading_day_str(now)
        stale = [t for t in s.triggers
                 if (trigger_trading_day(t.created_at) or cur) < cur]
        if not stale:
            return 0
        s.triggers = [t for t in s.triggers if t not in stale]
        if s.status == StrategyStatus.armed and not s.triggers and not s.active_algos:
            s.status = StrategyStatus.active
        return len(stale)

    def roll_daily_state(self, now=None) -> int:
        """跨交易日巡检（周期调用，幂等）：撤单计数清零 + 清掉上一交易日遗留挂单。

        2026-12-15 用户实证（12-14 log）：①应用 20:50 启动（早于 21:00 交易日边界）
        → recover 用旧交易日判定「未跨日」→ 撤单数不归零；②上一交易日挂单重启原样
        重挂、21:00 开盘自动成交多笔。由 main 收盘风控循环每秒调用，交易日翻转即
        清零/清挂单并推送前端。"""
        from datetime import datetime as _dt

        from faos_app.leg_book import roll_daily_cancel_count

        now = now or _dt.now()
        changed_n, dropped_total, ids = 0, 0, []
        for s in self._store.list():
            changed = False
            if roll_daily_cancel_count(s, now):
                changed = True
            n = self._expire_stale_triggers(s, now)
            if n:
                changed = True
                dropped_total += n
                ids.append(f"#{s.id}")
            if changed:
                self._store.update(s)
                self._push.strategy(s)
                changed_n += 1
        if dropped_total:
            from faos_app.log import log

            log(f"FAOS_DAILY_ROLL 跨交易日清理：清除上一交易日遗留挂单 {dropped_total} 张"
                f"（{'、'.join(ids)}）")
            self._push.notice(
                "info", f"跨交易日已重置：撤单计数清零，清除上一交易日遗留挂单 "
                f"{dropped_total} 张（{'、'.join(ids)}）——如需继续请重新挂单")
        return changed_n

    def recover(self) -> None:
        """启动恢复：清除运行中算法状态；触发单保留并重挂（armed）；
        旧默认交易参数（5/5/对手价/对手价）归一为新默认（A挂价+0 / B对手价+100）；
        账本跨日结转（td→yd，2026-10-19：今昨账本驱动平仓拆分）；
        重订全部策略两腿行情（本地价差架构订阅是会话态，不重订则触发永不评估——
        2026-10-12 实证：重启后连主力月都『无报价』）。"""
        from datetime import datetime as _dt
        from faos_app.leg_book import roll_book, roll_daily_cancel_count

        now = _dt.now()
        all_legs = sorted({f"{s.leg_a}.SHFE" for s in self._store.list()}
                          | {f"{s.leg_b}.SHFE" for s in self._store.list()})
        if all_legs:
            self._legs_subscriber(all_legs)  # 网关缓冲到登录后生效
        for s in self._store.list():
            changed = False
            if roll_book(s, now):
                changed = True
            if roll_daily_cancel_count(s, now):  # 撤单数按交易日清零（2026-10-31）
                changed = True
            if self._expire_stale_triggers(s, now):
                changed = True  # 上一交易日遗留挂单清空（2026-12-15 用户实证）
            if (s.slip_a, s.slip_b, s.order_type_a, s.order_type_b) == (5, 5, "对手价", "对手价"):
                s.slip_a, s.slip_b = 0, 100
                s.order_type_a, s.order_type_b = "挂价", "对手价"
                changed = True
            if s.active_algos:
                s.active_algos = []
                s.executing_action = None  # 重启后 DONE 永远不会来，方向不残留幻影
                self._push.notice(
                    "warn",
                    f"策略 #{s.id} 重启前存在未完成价差单，已清除算法状态，请人工核对持仓",
                )
                changed = True
            if s.status == StrategyStatus.executing:
                s.status = StrategyStatus.armed if s.triggers else StrategyStatus.active
                changed = True
            if _is_delivery_month(s.leg_a) or _is_delivery_month(s.leg_b):
                if _has_position(s):
                    # 有持仓不删（2026-12-05 用户需求，12-02 #53 实证）：死腿确实
                    # 无法成交，但持仓记录必须保留——手动平仓后「修改持仓」对齐/删除
                    self._push.notice(
                        "warn",
                        f"策略 #{s.id} {s.pair} 含当月交割合约（盘口枯竭，无法成交）"
                        "但有持仓——已保留；请在无限易手动平仓后于「修改持仓」对齐"
                        "（或删除该策略）")
                    continue
                # 存量死腿组合（无持仓，当月交割腿盘口枯竭价差无法合成）——启动即清理
                for hook in self.on_stop_hooks:
                    hook(s)
                self._store.remove(s.id)
                self._push.strategy_deleted(s.id)
                self._push.notice(
                    "warn", f"策略 #{s.id} {s.pair} 含当月交割合约（盘口枯竭），已自动清理；"
                    "如需该品种请重新订阅（新版自动剔除死腿月份）")
                continue
            if not (_valid_symbol(s.leg_a) and _valid_symbol(s.leg_b)):
                if _has_position(s):
                    # 有持仓不删（同交割月口径）：非法合约号永无行情，但持仓记录
                    # 保留供手动处理
                    self._push.notice(
                        "warn",
                        f"策略 #{s.id} {s.pair} 合约号无效（永无行情）但有持仓——"
                        "已保留，请手动处理")
                    continue
                # 存量非法合约号（裸月号无品种前缀，永无行情）——启动即清理（2026-10-13 实测踩坑）
                self._store.remove(s.id)
                self._push.strategy_deleted(s.id)
                self._push.notice(
                    "warn", f"策略 #{s.id} {s.pair} 合约号无效（缺品种字母前缀，永无行情），已自动清理")
                continue
            if changed:
                self._store.update(s)
                self._push.strategy(s)

    def clamp_ledger_to_account(self, ctp) -> int:
        """按柜台实际持仓裁剪不可能的账本（2026-10-21 数据修复）。

        记账方向 bug（平仓被记成反向新增）会在 strategies.json 留下虚拟份数：
        策略声明某腿某方向份数 > 柜台该合约该方向总持仓 = 物理上不可能。此处只
        向下裁剪这类不可能的声明（只减不增、绝不改正常持仓），柜台无持仓数据
        （未连接/未加载）时不动——避免把正常持仓裁成 0。返回修正条数。

        2026-11-04 用户实证（休眠重连后 au 持仓消失）：重连就绪时持仓查询往往
        只到部分合约（book 非空但缺 au 行）——缺行曾被当 0 仓把 #32 au 账本裁
        零。修：**柜台 book 缺该腿的行 = 数据未知，该腿不裁**（CTP 查询对零仓
        也可能不返回行，缺行无法区分「零仓」与「未查到」；误裁真实仓远比留下
        待 reconcile 告警的虚拟仓危险）。"""
        from faos_app.leg_ops import account_position_book
        from faos_app.spread_service import vt_symbol_of

        try:
            book = account_position_book(ctp.get_positions())
        except Exception:
            return 0
        if not book:
            return 0
        fixes = []
        for s in self._store.list():
            changed = False
            a_row = book.get(vt_symbol_of(s.leg_a))
            b_row = book.get(vt_symbol_of(s.leg_b))
            tot = lambda row, d: row.get(f"{d}_today", 0) + row.get(f"{d}_yd", 0)
            # 价差份的物理上限：**两腿异向才是有效配对**（多头价差=A多+B空、
            # 空头价差=A空+B多，与 account_close_pool/leg_book.recompute_held_units
            # 同一口径；旧实现按两腿同向取小 min(A空,B空)，把两腿异向的有效仓
            # 恒定裁成 0——2026-11-30 实证 au2702&au2612 A空3+B多3 → 空头 3→0）；
            # 任一腿在柜台 book 缺行（数据未知）→ 该方向 cap 视为未知，不裁
            long_cap = None if (a_row is None or b_row is None) \
                else min(tot(a_row, "long"), tot(b_row, "short"))
            short_cap = None if (a_row is None or b_row is None) \
                else min(tot(a_row, "short"), tot(b_row, "long"))
            for field, cap, label in (
                ("held_long_units", long_cap, "多"),
                ("held_short_units", short_cap, "空"),
            ):
                if cap is None:
                    continue  # 柜台缺行：数据未知不裁（防误裁真实持仓）
                have = getattr(s, field) or 0
                if have > cap + 1e-9:
                    setattr(s, field, float(cap))
                    fixes.append(f"#{s.id} {s.pair} {label}头价差 {have:g}→{cap:g} 份")
                    changed = True
            # leg_book 负值归零（2026-10-26 夜盘事故残留实证：ag2612 long_yd -2
            # 长期滞留污染对账）——只修不可能的负数，不动正常结构
            for leg, entry in (s.leg_book or {}).items():
                for k in ("long_td", "long_yd", "short_td", "short_yd"):
                    if entry.get(k, 0) < 0:
                        fixes.append(f"#{s.id} {s.pair} {leg} {k} {entry[k]:g}→0")
                        entry[k] = 0.0
                        changed = True
            if changed:
                s.held_units = round((s.held_long_units or 0) - (s.held_short_units or 0), 6)
                self._store.update(s)
                self._push.strategy(s)
        if fixes:
            from faos_app.log import log

            log(f"FAOS_LEDGER_CLAMPED {len(fixes)} 条：" + "、".join(fixes))
            self._push.notice(
                "warn",
                "已按柜台实际持仓校正策略账本（裁剪超出柜台持仓的虚拟份数，"
                + "、".join(fixes)
                + "）——此前版本平仓记账方向错误遗留；如柜台有多出的持仓请手动平掉")
        return len(fixes)

    def reconcile_holdings(self, ctp) -> None:
        """CTP 就绪后核对账户实际持仓 vs 策略归属持仓（按各策略自身成交记录推导）。

        2026-10-13 用户定稿：告警化，不改写 held_units——全账户 min 配对会把
        手动交易/其他终端的仓位误归属给策略（共享主力腿）。策略持仓唯一事实源
        =自身算法成交累计；差异只弹告警点名腿与手数，人工核对。"""
        from faos_app.spread_service import vt_symbol_of

        def side(sym, want):
            total = 0
            for p in ctp.get_positions():
                v = getattr(p.direction, "value", str(p.direction))
                d = {"多": "long", "空": "short"}.get(v, str(v).lower())
                if p.vt_symbol == sym and d == want:
                    total += p.volume
            return total

        expected: dict = {}  # (vt_symbol, long/short) -> 期望手数（策略双向份推导，单位=手）
        for s in self._store.list():
            lv, sv = s.held_long_units, s.held_short_units
            if lv <= 0 and sv <= 0:
                continue
            a, b = vt_symbol_of(s.leg_a), vt_symbol_of(s.leg_b)
            expected[(a, "long")] = expected.get((a, "long"), 0) + lv   # 做多份：A 多
            expected[(a, "short")] = expected.get((a, "short"), 0) + sv  # 做空份：A 空
            expected[(b, "short")] = expected.get((b, "short"), 0) + lv  # B 空
            expected[(b, "long")] = expected.get((b, "long"), 0) + sv    # B 多

        symbols = {sym for sym, _ in expected}
        symbols |= {p.vt_symbol for p in ctp.get_positions() if p.volume}
        diffs = []
        for sym in sorted(symbols):
            for d, cn in (("long", "多"), ("short", "空")):
                delta = side(sym, d) - expected.get((sym, d), 0)
                if abs(delta) > 1e-6:
                    diffs.append(f"{sym} {cn}{delta:+.0f} 手")
        if diffs:
            self._push.notice(
                "warn",
                "账户持仓与策略记录不一致（可能为手动交易/其他终端/中断残留）："
                + "、".join(diffs)
                + "。策略持仓以自身成交为准，请人工核对。")
            return  # 总量已不一致：今昨比较无意义（口径混入手动交易）
        self._reconcile_today_yesterday(ctp)

    def _reconcile_today_yesterday(self, ctp) -> None:
        """今昨错位对账（2026-10-19 定稿，配合策略级今昨账本）：总量一致但今昨
        结构错位才告警——这是平仓归属错位的准确信号（老策略账本未建/手动平今
        也会触发，点名腿与今昨手数，人工核对）。"""
        from faos_app.leg_book import roll_book
        from faos_app.spread_service import vt_symbol_of
        from datetime import datetime as _dt

        expected: dict = {}  # (vt_symbol, long/short, today/yd) -> 期望手数（策略账本聚合）
        for s in self._store.list():
            roll_book(s, _dt.now())  # 对账口径先结转到当前交易日
            for leg, entry in (s.leg_book or {}).items():
                for d in ("long", "short"):
                    expected[(vt_symbol_of(leg), d, "today")] = \
                        expected.get((vt_symbol_of(leg), d, "today"), 0) + entry[f"{d}_td"]
                    expected[(vt_symbol_of(leg), d, "yd")] = \
                        expected.get((vt_symbol_of(leg), d, "yd"), 0) + entry[f"{d}_yd"]
        if not expected:
            return  # 无策略建账本（全部空账本）→ 今昨对账无从比起

        actual: dict = {}
        for p in ctp.get_positions():
            if not p.volume:
                continue
            v = getattr(p.direction, "value", str(p.direction))
            d = {"多": "long", "空": "short"}.get(v, str(v).lower())
            if d not in ("long", "short"):
                continue
            yd = min(getattr(p, "yd_volume", 0) or 0, p.volume)
            actual[(p.vt_symbol, d, "yd")] = actual.get((p.vt_symbol, d, "yd"), 0) + yd
            actual[(p.vt_symbol, d, "today")] = actual.get((p.vt_symbol, d, "today"), 0) + p.volume - yd

        diffs = []
        for key in sorted(set(expected) | set(actual)):
            delta = actual.get(key, 0) - expected.get(key, 0)
            if abs(delta) > 1e-6:
                sym, d, w = key
                cn = "多" if d == "long" else "空"
                wn = "今仓" if w == "today" else "昨仓"
                diffs.append(f"{sym} {cn}{wn}{delta:+.0f} 手")
        if diffs:
            self._push.notice(
                "warn",
                "持仓今昨结构与策略账本不一致（策略级今昨账本 2026-10-19 起；老策略或"
                "手动平今/平昨会产生此差异，不影响总量）："
                + "、".join(diffs)
                + "。平仓将按账户实际拆分（回落保护），如需精确归属可在「今昨仓管理」手工对齐。")

    # -- 行情驱动 -------------------------------------------------------------

    # -- 内部 -----------------------------------------------------------------

    def _require(self, strategy_id: int) -> Strategy:
        s = self._store.get(strategy_id)
        if s is None:
            raise ValueError(f"策略不存在: {strategy_id}")
        return s

    def _find_by_pair(self, pair: str) -> Optional[Strategy]:
        for s in self._store.list():
            if s.pair == pair:
                return s
        return None

    @staticmethod
    def _product_of(pair: str) -> str:
        leg = pair.partition("&")[0]
        return "".join(ch for ch in leg if ch.isalpha())

# ---- 收盘前风控（2026-10-19 定稿） ----------------------------------------------

DEFAULT_SESSIONS = [
    {"name": "日盘第一节", "start": "09:00", "end": "10:15"},
    {"name": "日盘第二节", "start": "10:30", "end": "11:30"},
    {"name": "日盘第三节", "start": "13:30", "end": "15:00"},
    {"name": "夜盘-有色", "start": "21:00", "end": "次日 1:00"},
    {"name": "夜盘-贵金属", "start": "21:00", "end": "次日 2:30"},
]


def _hm(sec_str: str) -> int:
    """"H:MM" / "次日 H:MM" → 当天秒数（次日=次日时钟的实际时刻）。"""
    t = str(sec_str).strip().replace("次日", "").strip()
    h, m = t.split(":")
    return int(h) * 3600 + int(m) * 60


def _cross_midnight(end_str: str) -> bool:
    return "次日" in str(end_str)


def load_market_sessions(extra_dirs=None) -> list:
    """时段表：config/market_sessions.json（可手工编辑）> 内置默认。"""
    import json as _json
    from pathlib import Path as _Path
    from faos_app.config import default_data_dir
    candidates = [default_data_dir() / "market_sessions.json"]
    if extra_dirs:
        candidates += [_Path(d) / "market_sessions.json" for d in extra_dirs]
    for f in candidates:
        try:
            if f.exists():
                data = _json.loads(f.read_text(encoding="utf-8"))
                sessions = data.get("sessions") if isinstance(data, dict) else data
                if isinstance(sessions, list) and sessions:
                    return sessions
        except Exception:
            continue
    return DEFAULT_SESSIONS


def seconds_to_close(now, window: int = 60, sessions: Optional[list] = None) -> Optional[int]:
    """距最近时段收盘的秒数；各时段 end 前 window 秒内返回最小正数，否则 None。

    时段来自 market_sessions.json（含小节休息与夜盘跨午夜"次日 H:MM"）。"""
    sec_of_day = now.hour * 3600 + now.minute * 60 + now.second
    best = None
    for sess in (sessions if sessions is not None else DEFAULT_SESSIONS):
        try:
            start_sec = _hm(sess["start"])
            end_sec = _hm(sess["end"])
        except Exception:
            continue  # 无效时段配置跳过
        cross = _cross_midnight(sess["end"])
        if cross:
            in_session = sec_of_day >= start_sec or sec_of_day < end_sec
            remain = (end_sec - sec_of_day) % (24 * 3600)
        else:
            in_session = start_sec <= sec_of_day < end_sec
            remain = end_sec - sec_of_day
        if not in_session:
            continue
        if 0 < remain <= window:
            best = remain if best is None else min(best, remain)
    return best


class CloseRiskGuard:
    """收盘/休市风控（2026-10-23 定稿，最小实现——不碰交易发送链路）：

    - 窗口内（end 前 N 秒，默认 60）：stop_all + 开启下单锁（place_trigger 拒绝
      新挂单，含平仓通道——时点后自动解锁）；窗口内持续巡检，发现新活动再撤。
    - 时点边沿（窗口结束的第一 tick）：兜底再 stop_all + 撤销柜台全部剩余挂单
      （FAOS_CLOSE_SWEEP，防无限易残留孤儿单）。

    settings 读取：algo.close_risk_seconds（提前量，0=关闭）。"""

    def __init__(self, manager, settings=None, cancel_all=None):
        self._manager = manager
        self._settings = settings
        self._cancel_all = cancel_all  # 柜台总撤回调（main 注入，可缺省）
        self._in_window = False
        self._notified = False

    def _cfg(self):
        algo = getattr(self._settings, "algo", None)
        window = getattr(algo, "close_risk_seconds", 60) if algo else 60
        sessions = getattr(algo, "market_sessions", None) if algo else None
        if not sessions:  # 设置未覆盖 → 仓库/APPDATA 内置时段表文件
            sessions = load_market_sessions()
        return window, sessions

    def _has_activity(self) -> bool:
        return any(s.triggers or s.active_algos for s in self._manager.store.list())

    def tick(self, now) -> None:
        from faos_app.log import log

        window, sessions = self._cfg()
        if window <= 0:
            if self._in_window:
                self._in_window = False
                self._manager.set_close_risk_lock(False)
            return  # 风控关闭
        remain = seconds_to_close(now, window=window, sessions=sessions)
        if remain is not None:  # 窗口内：锁新单 + 持续撤活动
            first = not self._in_window
            self._in_window = True
            self._manager.set_close_risk_lock(True)
            if self._has_activity():
                log(f"FAOS_CLOSE_RISK 时点前 {remain}s 风控触发：停止全部下单并撤所有挂单")
                self._manager.stop_all()
            if first and not self._notified:
                self._notified = True
                self._manager.push.notice(
                    "warn",
                    f"收盘/休市风险控制：距时点 {remain} 秒，已停止全部下单并撤销挂单"
                    "（持仓保留），时点前暂不接受新挂单——临近收盘/休市流动性枯竭")
        elif self._in_window:  # 时点边沿：兜底总撤一次 + 解锁
            self._in_window = False
            self._manager.set_close_risk_lock(False)
            self._notified = False
            self._manager.stop_all()
            n = 0
            if self._cancel_all is not None:
                try:
                    n = int(self._cancel_all() or 0)
                except Exception as e:
                    log(f"FAOS_CLOSE_SWEEP_FAIL {e}")
            log(f"FAOS_CLOSE_SWEEP 时点后兜底：撤销柜台剩余挂单 {n} 笔")
            self._manager.push.notice(
                "warn", f"已到收盘/休市时点，兜底撤销柜台全部剩余挂单 {n} 笔（持仓保留）")
