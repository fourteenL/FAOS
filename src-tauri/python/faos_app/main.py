"""FAOS 差价套利 - pytauri 后端入口与启动装配。

pytauri 相关导入集中在本模块与 commands/push —— 纯 Python 进程（pytest）
中 pytauri 需要 Rust 侧先注册 ext_mod，服务模块不得导入它们。
"""

from faos_app.log import banner, log

import os

from anyio.from_thread import start_blocking_portal
from pytauri import (
    Manager,
    builder_factory,
    context_factory,
)
from pytauri_utils.async_tools import AsyncTools
from vnpy_spreadtrading import SpreadTradingApp

from faos_app.commands import commands
from faos_app.config import (
    Settings,
    default_data_dir,
    load_effective_settings,
    settings_path,
)
from faos_app.local_spread import LocalSpreadFeed
from faos_app.push import Pusher
from faos_app.state import AppState
from faos_app.store import StrategyStore
from faos_app.strategy_manager import StrategyManager
from faos_app.trigger_monitor import TriggerMonitor


def _build_services(settings: Settings, portal, pusher: Pusher) -> AppState:
    """构造服务并接线（本地价差触发：CTP 两腿 tick → 合成 → 监控；行情推送链路已退役）。"""
    store = StrategyStore(default_data_dir() / "strategies.json")
    if store.recovered_note:  # 坏文件自愈（2026-10-26）：界面提醒，证据在备份文件
        pusher.notice("warn", f"策略数据恢复：{store.recovered_note}")
    from faos_app.cloud_sync import CloudSync

    # 云端策略同步（2026-10-27）：strategies.json 落盘即异步双写 Redis；
    # CTP 就绪后云端优先覆盖本地（见 _on_ctp_ready）。未配置/不可达静默降级。
    cs = settings.cloud
    cloud = CloudSync(cs.redis_host, cs.redis_port, cs.redis_password, cs.redis_db,
                      state_path=default_data_dir() / "cloud_sync_state.json")
    store.save_hook = cloud.push_async

    from faos_app.ctp import CtpService

    ctp = CtpService(push=pusher)

    manager = StrategyManager(
        store, pusher,
        legs_subscriber=ctp.subscribe_symbols,          # 策略创建 → CTP 订阅两腿行情
        contracts_provider=ctp.get_contract_symbols,    # 品种本地展开（vnpy 合约列表）
        contract_stale_notifier=lambda product: pusher.notice(
            "warn", f"品种 {product} 使用本地合约种子（非实时，开盘连接 CTP 后自动刷新）"),
        settings=settings,
    )
    monitor = TriggerMonitor(manager)  # 执行器在 CTP/价差引擎就绪后注入
    state = AppState(settings=settings, store=store,
                     manager=manager, monitor=monitor, pusher=pusher)
    state.ctp = ctp

    # 启动恢复：清除运行中算法状态、触发单重挂
    manager.recover()

    try:
        ctp.start(settings.ctp, portal, connect=False)  # CTP 由用户手动连接（SimNow 仅交易时段可登录）
        spread_engine = ctp.main_engine.add_app(SpreadTradingApp)
        spread_engine.start()  # 注册 tick/委托/成交/timer 事件路由——不调 start 算法收不到行情、撤单重报不运转
        from faos_app.spread_service import SpreadService

        spread_service = SpreadService(
            ctp=ctp, push=pusher, algo_settings=settings.algo,
            engine=spread_engine, event_engine=ctp.event_engine,
            monitor=monitor, store=store, portal=portal,
        )
        monitor.set_executor(spread_service)
        state.spread_service = spread_service
        manager.set_pending_units_provider(spread_service.pending_open_units)  # 挂单方向份额度校验计入在途开仓
        manager.set_account_pool_provider(spread_service.account_close_pool)  # 平仓池账本为 0 时回落柜台实际
        manager.on_stop_hooks.append(spread_service.stop_algos)
        manager.on_direction_stop_hooks.append(spread_service.stop_algos_direction)  # 方向级停止同步停该侧算法
        spread_service.set_strategy_stopper(manager.stop)  # A 腿撤单触限 → 停策略（撤单在 service 内兜底）
        spread_service.set_rearm_fn(manager.place_trigger)  # 追价超时零成交 → 原价重挂触发单

        # 收盘前 30 秒风控：自动停全部下单+撤所有挂单并提醒（2026-10-19 定稿）
        from faos_app.strategy_manager import CloseRiskGuard
        from datetime import datetime as _dt
        # 兜底总撤前先预标记（撤单回报不计入 A 腿撤单数）
        def _risk_cancel_all():
            spread_service.mark_stopping_orders()
            return ctp.cancel_all_active_orders()

        close_risk = CloseRiskGuard(manager, settings, cancel_all=_risk_cancel_all)

        async def _close_risk_loop():
            import anyio

            while True:
                await anyio.sleep(1)
                try:
                    close_risk.tick(_dt.now())
                except Exception:
                    pass
                try:
                    # 跨交易日巡检：撤单计数清零 + 清上一交易日遗留挂单（2026-12-15）
                    manager.roll_daily_state(_dt.now())
                except Exception:
                    pass

        portal.start_task_soon(_close_risk_loop)
        spread_service.start_watchdog(portal)  # 追价超时看门狗

        # 本地价差合成：两腿 tick → 四向价差 → 触发监控（替代原 MQTT 行情推送）
        LocalSpreadFeed(ctp, manager, monitor, portal=portal, quote_pusher=pusher.spread,
                        settings=settings)

        from faos_app.leg_ops import LegOps

        state.leg_ops = LegOps(ctp, store, chasing_provider=spread_service.chasing_texts,
                               manual_order_registrar=spread_service.register_manual_order)
        state.cloud_sync = cloud
        # CTP 就绪（合约查询完成）后经 portal 串行化做持仓校正
        ctp.on_ready = lambda: portal.start_task_soon(_on_ctp_ready, state, ctp, portal)
    except Exception as e:  # CTP 初始化失败不阻塞应用启动
        pusher.notice("error", f"CTP 初始化失败: {e}")
        log(f"FAOS_CTP_INIT_FAIL {e}")

    return state


def _apply_cloud_strategies(state, data: list) -> int:
    """云端 strategies 覆盖本地（2026-10-27 用户定稿：云端优先）：校验→整体替换
    （落盘）→recover（清算法状态/账本结转/重订行情）→推送前端。坏条跳过不崩。
    替换与推送（含被移除策略的删除事件，2026-11-12「策略不存在的自动删除」）
    在 StrategyManager.replace_from_cloud——本模块 pytest 不可导入（pytauri）。"""
    from faos_app.models import Strategy

    good, bad_idx = [], []
    for i, x in enumerate(data):
        try:
            good.append(Strategy.model_validate(x))
        except Exception:
            bad_idx.append(i)
    n = state.manager.replace_from_cloud(good)
    if bad_idx:
        state.pusher.notice(
            "warn", f"云端策略数据第 {bad_idx} 条损坏已跳过（保留 {len(good)} 条）")
    return n


def _on_ctp_ready(state, ctp, portal) -> None:
    """CTP 就绪（合约加载完成）：云端策略同步 + 刷新合约种子 + 重订行情（兜底）+
    清理上一柜台会话残留挂单（同账号异地登录/异常退出遗留）+ 持仓校正。"""
    manager = state.manager
    # 云端同步（2026-11-11 定稿：**仅登录后 CTP 首次就绪做一次完整比对**，
    # 之后只备份上传不再验证/覆盖——2026-11-05「数据突然被改」）。
    # 比对方向改**锚点判定**（2026-11-11 用户实证「两机订阅不一样」：秒级时间戳
    # 恒输给亚秒 mtime → 每次登录都本地赢 → 跨机接管失效互相覆盖）——本机记
    # 「上次与云端同步时的锚点」，云端时间戳==锚点 → 本机改动上传；!=（被别机
    # 更新过）→ 云端覆盖本地；本机从未同步过（新机）→ 云端接管。摆脱时钟差。
    # 2026-11-04 附加：断连重连会重放 on_ready——_cloud_synced 首跑标记保证
    # 重连也不再比对。
    cloud = getattr(state, "cloud_sync", None)
    if cloud is not None and cloud.enabled and not getattr(state, "_cloud_synced", False):
        state._cloud_synced = True  # 首跑标记：断连重连的后续就绪不再比对
        try:
            cloud.set_account(state.settings.ctp.用户名)
            cloud_data = cloud.pull()

            from faos_app.cloud_sync import decide_sync

            local_count = len(manager.store.list())
            last_seen = cloud._read_state()
            verdict = decide_sync(cloud_data, last_seen, local_count)
            if verdict == "apply_cloud":
                n = _apply_cloud_strategies(state, cloud_data["strategies"])
                cloud.remember_applied(cloud_data.get("updated_at"))  # 锚点=本次已应用云端版本
                log(f"FAOS_CLOUD_APPLIED {cloud.key} 云端被其他机器更新过，覆盖本地 "
                    f"{n} 条策略（云端时间 {cloud_data.get('updated_at')}，"
                    f"本机锚点 {last_seen}）")
                state.pusher.notice(
                    "info", f"云端策略同步：云端数据较新，已覆盖本地（{n} 条策略）——"
                    "如与本机预期不符请核对")
            else:
                payload = "[\n" + ",\n".join(
                    "  " + s.model_dump_json() for s in manager.store.list()) + "\n]"
                if cloud.upload_local(payload):
                    log(f"FAOS_CLOUD_LOCAL_WON {cloud.key} 云端未被其他机器更新，"
                        f"已上传本机 {local_count} 条覆盖云端")
                    state.pusher.notice(
                        "info", f"云端策略同步：已上传本机数据（{local_count} 条策略）"
                        if cloud_data is not None else
                        "云端策略同步：云端无该账号数据，已上传本机数据作为初始基线"
                        "（其他电脑登录同一账号将自动同步）")
        except Exception as e:
            log(f"FAOS_CLOUD_SYNC_FAIL {e}")
    try:
        n = ctp.refresh_contract_seed()
        if n:
            log(f"FAOS_CONTRACT_SEED_REFRESHED {n}")
    except Exception as e:
        log(f"FAOS_CONTRACT_SEED_FAIL {e}")
    n = manager.resubscribe_all()
    log(f"FAOS_LEGS_RESUBSCRIBED {n}")
    try:
        manager.clamp_ledger_to_account(ctp)  # 裁剪历史虚拟份数（只减不增）
    except Exception as e:
        log(f"FAOS_LEDGER_CLAMP_FAIL {e}")
    try:
        if state.spread_service is not None:
            state.spread_service.mark_stopping_orders()
        cleaned = ctp.cancel_all_active_orders()
        if cleaned:
            # 残留单里若有平仓委托：它可能在断线/离线期间已成交（账本离线无记录）
            # ——2026-11-10 用户实证「au2710 少一手空」：隔夜残留平仓单成交后柜台
            # 少 1 手，启动 clamp 账本对齐。点名提醒核对持仓。
            try:
                close_n = sum(1 for o in ctp.get_all_active_orders()
                              if getattr(o, "offset", None) is not None
                              and "平" in str(getattr(o.offset, "value", "")))
            except Exception:
                close_n = None
            log(f"FAOS_STALE_ORDERS_CLEANED {cleaned}"
                + (f"（含平仓委托 {close_n} 笔）" if close_n else ""))
            manager.push.notice(
                "warn", f"已清理上一柜台会话的残留挂单 {cleaned} 笔"
                "（同账号异地登录/上次异常退出的遗留；后登录会话为准）"
                + (f"，其中平仓委托 {close_n} 笔——若在断线期间已成交，"
                   "账本将无法记录，请与无限易核对持仓" if close_n else ""))
    except Exception as e:
        log(f"FAOS_STALE_ORDERS_CLEAN_FAIL {e}")
    manager.reconcile_holdings(ctp)
    # 首次登录持仓对账（2026-11-20 用户定稿：持仓以柜台账本为准）——延迟到持仓
    # 查询稳定（网关登录后 ~2-4s 才查首次持仓；连续两帧快照一致再对齐，防把
    # 未加载完的空持仓当真平仓误裁），仅本会话首次（重连时在途委托冻结柜台量，
    # 对齐会误裁真实仓——11-04 休眠重连教训）
    if not getattr(state, "_ledger_aligned", False):
        state._ledger_aligned = True

        async def _align_when_stable():
            import anyio

            def _pos_key():
                return sorted((p.vt_symbol, str(getattr(p.direction, "value", "")),
                               float(p.volume or 0), float(getattr(p, "yd_volume", 0) or 0))
                              for p in ctp.get_positions())

            await anyio.sleep(5)  # 网关登录后首次持仓查询窗口
            prev = None
            for _ in range(10):
                cur = _pos_key()
                if cur == prev:
                    break  # 连续两帧一致（含稳定为空=真平仓）
                prev = cur
                await anyio.sleep(1)
            try:
                from faos_app.counter_snapshot import load_snapshot

                snap = load_snapshot(default_data_dir(), state.settings.ctp.用户名)
                manager.align_ledger_to_counter(
                    ctp, snapshot=snap,
                    snapshot_path=default_data_dir(),
                    account=state.settings.ctp.用户名)
            except Exception as e:
                log(f"FAOS_LEDGER_ALIGN_FAIL {e}")

        portal.start_task_soon(_align_when_stable)


def main() -> int:
    settings = load_effective_settings(settings_path())  # 默认 → repo/exe 本地配置 → APPDATA
    from faos_app.log import cleanup_old_logs, configure as log_configure

    log_configure(settings.log.days)  # 日志保留天数（设置面板可改）
    banner()
    log("FAOS_SETTINGS_LOADED")
    cleanup_old_logs()  # 启动清理过期日志
    # 启动阶段标记（2026-10-26）：部分机器进程在 SETTINGS_LOADED 后无声死亡——
    # 阶段日志把死亡区间缩到一步；stderr 已另行落盘 faos-stderr-*.log
    log("FAOS_STARTUP_STAGE portal")
    with (
        start_blocking_portal("asyncio") as portal,
        AsyncTools(portal) as async_tools,
    ):
        log("FAOS_STARTUP_STAGE builder")
        app = builder_factory().build(
            context=context_factory(),
            invoke_handler=commands.generate_handler(portal),
        )
        log("FAOS_STARTUP_STAGE services")
        pusher = Pusher(app.handle())
        state = _build_services(settings, portal, pusher)
        Manager.manage(app, state)

        # 连接状态同步到 AppState（get_app_status 初始拉取用）
        pusher.on_conn_state = lambda kind, st: state.set_ctp_state(st)
        # CTP 由用户在界面手动连接（避免启动期事件竞态；SimNow 仅交易时段）
        log("FAOS_STARTUP_OK")
        try:
            exit_code = app.run_return()  # 点击 X / 所有窗口关闭后返回
        finally:
            # 关闭即停止所有活动（2026-10-21 定稿）：撤全部触发单+停算法，
            # 再撤柜台全部活动委托兜底（算法外残留），最后正常登出——
            # 防止挂单留存柜台成为下个会话的孤儿单
            try:
                if state.manager is not None:
                    state.manager.stop_all()
                if state.ctp is not None:
                    if state.spread_service is not None:
                        state.spread_service.mark_stopping_orders()
                    n = state.ctp.cancel_all_active_orders()
                    if n:
                        log(f"FAOS_EXIT_ORDERS_CANCELLED {n}")
                    import time as _t

                    _t.sleep(0.5)  # 撤单请求落柜台后再断开
            except Exception as e:
                log(f"FAOS_EXIT_STOP_FAIL {e}")
            # 优雅断开（柜台可见的正常登出），随后硬退出：
            # portal join 与 vnpy/CTP 非守护线程可能挂住 with 退出，点击 X 后必须保证进程终结
            try:
                if state.ctp is not None:
                    # 柜台持仓快照落盘（2026-11-20）：下次首次登录对账的证据基线
                    # ——柜台相对快照的桶级增减=外部平仓证据，用于桶级证据归因
                    from faos_app.counter_snapshot import save_snapshot

                    save_snapshot(default_data_dir(), state.settings.ctp.用户名,
                                  state.ctp.get_positions())
                    state.ctp.shutdown()  # MainEngine.close 正常登出
            except Exception as e:
                log(f"FAOS_CLEANUP_CTP_FAIL {e}")
            log("FAOS_CLEAN_EXIT")
            os._exit(exit_code)  # 终结一切后台线程/任务，防止进程残留
