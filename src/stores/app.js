import { defineStore } from "pinia";
import { call, listenPy } from "../api/pytauri.js";

export const STATUS_ZH = {
  unsubscribed: "未订阅",
  pending: "等待行情",
  active: "空闲",
  armed: "监控中",
  executing: "执行中",
  stopped: "已停止",
};

/** 策略所属品种：显式 product 优先，否则取 A 腿前导字母（ag2702 -> ag）。 */
export function productOf(s) {
  if (s.product) return s.product;
  const m = String(s.leg_a || "").match(/^[a-zA-Z]+/);
  return m ? m[0].toLowerCase() : "";
}

/** 最小变动价位的小数位数（au 0.02 -> 2；ag 1 -> 0）。 */
// 策略持仓文案（锁仓可见——净额口径下反向开仓后净 0 但双向份并存）；
// App.vue pane 标题与 StrategyAdmin 共用
export function holdTxt(row) {
  const net = row.held_units || 0;
  const lock = Math.min(row.held_long_units || 0, row.held_short_units || 0);
  const base = net < 0 ? "空头价差" : net > 0 ? "多头价差" : "无";
  return `净持仓 ${Math.abs(net)} 份（${base}${lock > 0 ? `，锁仓 ${lock} 份` : ""}）`;
}

export function tickPrecision(tick) {
  const s = String(tick);
  return s.includes(".") ? s.split(".")[1].length : 0;
}

export const useAppStore = defineStore("app", {
  state: () => ({
    strategies: [],
    orders: [],      // 腿部委托回报（LegCard/OrderPanel 刷新用）
    trades: [],      // 腿部成交回报
    algos: [],       // 价差算法状态
    notices: [],
    spreadQuotes: {},  // pair -> { short_open, long_open, live, stale_a, stale_b }（本地合成，填价参考+停滞显示）
    accountPositions: {},  // vt_symbol -> { long_today,long_yd,short_today,short_yd }（柜台真实，含双向；持仓 tooltip 用）
    unreadNoticeCount: 0,  // 未读通知数（铃铛徽标；由 NoticeBell 维护或 watch）
    ctpState: "disconnected",
    ctpStep: "",  // 连接进度步骤（后端关键日志映射）
    ctpWaitStart: 0,  // 本轮连接等待起点（ms；2026-11-09 登录等待时长显示用）
    selectedId: null,
    products: [],
    productFilter: null,
    productTicks: {},
    loggedIn: false,
    bound: false,
  }),
  getters: {
    selected(state) {
      return state.strategies.find((s) => s.id === state.selectedId) || null;
    },
    tickOf(state) {
      return (s) => {
        const p = productOf(s);
        const t = state.productTicks[p];
        return t != null ? t : 1;
      };
    },
    filteredStrategies(state) {
      if (!state.productFilter) return state.strategies;
      return state.strategies.filter((s) => productOf(s) === state.productFilter);
    },
    /** 行情表展示集：品种筛选 ∩ 已订阅（未订阅行不展示，管理在订阅抽屉） */
    visibleStrategies(state) {
      // 自定义排序（2026-10-14 用户定稿）：按 sort_key（创建追加递增，表格 ↑↓ 可调）
      return this.filteredStrategies
        .filter((s) => s.status !== "unsubscribed")
        .sort((a, b) => (a.sort_key ?? 0) - (b.sort_key ?? 0) || a.id - b.id);
    },
  },
  actions: {
    async init() {
      // 先绑定事件再拉状态：连接成功事件不会因「后端先连上、前端后绑定」而丢失
      if (!this.bound) this.bindEvents();
      const status = await call("get_app_status");
      this.ctpState = status.ctp;
      this.products = status.products || [];
      this.productTicks = status.product_ticks || {};
      this.strategies = await call("list_strategies");
    },
    bindEvents() {
      this.bound = true;
      listenPy("strategy", (p) => this.upsertStrategy(p.strategy));
      listenPy("strategy-deleted", (p) => {
        this.strategies = this.strategies.filter((x) => x.id !== p.id);
        if (this.selectedId === p.id) this.selectedId = null;
      });
      listenPy("notice", (p) => {
        // 消息缓存（2026-11-11 用户需求）：暂存本次会话全部通知（铃铛查看），
        // read=false 待用户点击已读才移除；上限 500 防极端会话无限增长
        this.notices.push({ ...p, ts: Date.now(), read: false });
        if (this.notices.length > 500) this.notices.shift();
      });
      listenPy("spread", (p) => {  // 本地合成实时价差（0.5s 节流推送；停滞推 live:false）
        this.spreadQuotes[p.pair] = p;
      });
      listenPy("conn-state", (p) => {
        if (p.kind === "ctp") {
          const IN_PROGRESS = ["connected", "logining", "reconnecting"];
          const prev = this.ctpState;
          this.ctpState = p.state;
          this.ctpStep = p.msg || "";  // 进度步骤（就绪/断开时清空由后端控制）
          if (p.state === "disconnected") this.ctpStep = "";
          // 等待起点（2026-11-09）：进入连接中/登录中/重连中即计时（期间状态切换
          // 不重置），就绪/断开清零——登录等待时长显示/退出提醒用
          if (p.state === "ready" || p.state === "error") {
            this.ctpWaitStart = 0;
          } else if (IN_PROGRESS.includes(p.state) && !IN_PROGRESS.includes(prev)) {
            this.ctpWaitStart = Date.now();
          }
          // disconnected 不清零：自动重连等待期继续累计（2026-11-10 断网重连配套）
        }
      });
      listenPy("order", (p) => {
        const i = this.orders.findIndex((o) => o.vt_orderid === p.vt_orderid);
        if (i >= 0) this.orders.splice(i, 1, p);
        else this.orders.unshift(p);
      });
      listenPy("trade", (p) => {
        this.trades.unshift(p);
        if (this.trades.length > 200) this.trades.pop();
      });
      listenPy("algo", (p) => {
        const i = this.algos.findIndex((a) => a.algoid === p.algoid);
        if (i >= 0) this.algos.splice(i, 1, p);
        else this.algos.unshift(p);
      });
    },
    upsertStrategy(s) {
      const i = this.strategies.findIndex((x) => x.id === s.id);
      if (i >= 0) this.strategies.splice(i, 1, s);
      else this.strategies.push(s);
    },
    select(id) {
      this.selectedId = id;
    },
    // -- 命令包装 ---------------------------------------------------------
    async createStrategy(body) {
      this.strategies = await call("create_strategy", body);
      this.productFilter = null; // 重置筛选，确保新订阅行可见
    },
    async subscribe(id) {
      const s = await call("subscribe_strategy", { strategy_id: id });
      this.upsertStrategy(s);
    },
    async removeStrategy(id) {
      this.strategies = await call("delete_strategy", { strategy_id: id });
    },
    async removeProduct(product) {
      this.strategies = await call("delete_product", { product });
    },
    async stopAll() {
      await call("stop_all", {});
      for (const s of this.strategies) {
        s.triggers = [];
        s.active_algos = [];
        s.status = "active";
      }
    },
    async stopStrategy(id) {
      const s = await call("stop_strategy", { strategy_id: id });
      this.upsertStrategy(s);
    },
    async setLots(id, body) {
      const s = await call("set_lots", { strategy_id: id, ...body });
      this.upsertStrategy(s);
    },
    async setConfig(id, body) {
      const s = await call("set_strategy_config", { strategy_id: id, ...body });
      this.upsertStrategy(s);
    },
    async stopDirection(id, side) {
      const s = await call("stop_strategy_direction", { strategy_id: id, side });
      this.upsertStrategy(s);
    },
    async placeTrigger(id, body) {
      return call("place_trigger", { strategy_id: id, ...body });
    },
    async savePrices(id, prices) {
      // 保存人工差价（不下单）：修改按钮无在途挂单时的通道（2026-12-08）
      const s = await call("save_prices", { strategy_id: id, ...prices });
      this.upsertStrategy(s);
      return s;
    },
    async cancelTrigger(id, triggerId) {
      const s = await call("cancel_trigger", { strategy_id: id, trigger_id: triggerId });
      this.upsertStrategy(s);
    },
    async refreshLegOrders(id) {
      return call("get_leg_orders", { strategy_id: id });
    },
    async refreshAccountPositions() {
      try {
        this.accountPositions = await call("list_account_positions");
      } catch (e) {
        this.accountPositions = {};  /* CTP 未连接 */
      }
    },
    async closeLegTarget(id, leg, targets) {
      return call("close_leg_target", { strategy_id: id, leg, ...targets });
    },
    async setLegBook(id, legs) {
      // 修改持仓：直改策略账本（不发委托）——后端回推新策略（含重算的价差份数）
      const s = await call("set_leg_book", { strategy_id: id, legs });
      this.upsertStrategy(s);
      return s;
    },
    async reorderStrategies(orderedIds) {
      const list = await call("reorder_strategies", { ordered_ids: orderedIds });
      for (const s of list || []) this.upsertStrategy(s);
    },
    async cancelLegOrders(id, leg) {
      return call("cancel_leg_orders", { strategy_id: id, leg });
    },
    async login(body) {
      await call("login", body);
      this.loggedIn = true;
    },
    async getLoginState() {
      return call("get_login_state", {});
    },
    markNoticeRead(ts) {
      this.notices = this.notices.filter((n) => n.ts !== ts);  // 点击已读=移除
    },
    markAllNoticesRead() {
      this.notices = [];
    },
    async connectCtp() {
      await call("connect_ctp", {});
      this.ctpState = "logining";
      if (!this.ctpWaitStart) this.ctpWaitStart = Date.now();
    },
  },
});
