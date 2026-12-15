<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { message } from "ant-design-vue";
import { useAppStore, tickPrecision } from "../stores/app.js";

const store = useAppStore();
const form = reactive({ open_short: null, close_short: null, open_long: null, close_long: null });

// 止损平仓标记（2026-12-15 用户定稿）：默认强制执行开平配对校验（多平>多开、
// 空平<空开）；勾选后该方向平仓/保存平价跳过配对校验（保留止损允许）。
const stopLoss = reactive({ short: false, long: false });
const STOP_LOSS_TIP = "止损平仓：允许亏损价差（跳过「多开<多平 / 空开>空平」配对校验）——平仓/保存差价时生效";

const s = computed(() => store.selected);

// 自动开平循环（2026-11-21 用户需求）：勾选后该方向开仓成交自动挂平仓单、
// 平仓成交再挂开仓单循环；价格未保存/拒单/未全部成交自动断链告警
const autoCycle = reactive({ short: false, long: false });
watch(
  () => [s.value?.id, s.value?.auto_cycle_short, s.value?.auto_cycle_long],
  () => {
    autoCycle.short = !!s.value?.auto_cycle_short;
    autoCycle.long = !!s.value?.auto_cycle_long;
  },
  { immediate: true }
);
const CYCLE_TIP = "勾选后：开仓成交自动按保存的平仓差价挂平仓单，平仓成交再按开仓差价挂开仓单，循环执行；手动停止/撤单/未全部成交即中断";
async function saveAutoCycle(side) {
  try {
    await store.setConfig(s.value.id, side === "short"
      ? { auto_cycle_short: autoCycle.short } : { auto_cycle_long: autoCycle.long });
    message.success(`已${autoCycle[side] ? "开启" : "关闭"}${side === "short" ? "做空" : "做多"}自动开平`);
  } catch (e) {
    message.error(String(e));
    autoCycle[side] = !autoCycle[side];  // 失败回滚显示
  }
}

// 成交记录列表（2026-11-07 用户需求：差价信息改列表，多仓多次开平各自看滑点）——
// 数据源=py://algo 快照（后端补 trigger_price/action/is_close）；只列有成交的，
// 最新在上（store.algos 最新在前）。上限 50 条（2026-11-19 用户实证：20 条会截掉
// 早期记录——#38 一天 24+ 条，最早的几条看不到）；单腿成交也算（leg_max_traded，
// 价差口径 traded_price=0 时仍显示）
const fills = computed(() =>
  store.algos
    .filter((a) => a.spread_name === s.value?.pair
      && (a.traded_price > 0 || (a.leg_max_traded || 0) > 0))
    .slice(0, 50)
    .map((a) => {
      let slip = null;
      if (a.trigger_price != null) {
        const diff = Number(a.traded_price) - Number(a.trigger_price);
        if (Math.abs(diff) < 1e-9) {
          slip = { text: "0（无）", cls: "" };
        } else {
          const favorable = a.direction === "LONG" ? diff < 0 : diff > 0;
          slip = {
            text: `${diff > 0 ? "+" : ""}${diff.toFixed(precision.value)}（${favorable ? "有利" : "不利"}）`,
            cls: favorable ? "slip-good" : "slip-bad",
          };
        }
      }
      return { ...a, slip,
        slipTitle: a.trigger_price != null
          ? `成交均价 ${a.traded_price} − 触发价 ${a.trigger_price}（做多有利=负、做空有利=正）` : "" };
    }));

// 品种最小变动价位 → 输入框步进/精度
const tick = computed(() => (s.value ? store.tickOf(s.value) : 1));
const step = computed(() => tick.value);
const precision = computed(() => tickPrecision(tick.value));

// 实时合成价差（填价参考，0.5s 节流推送）：空开=做空触发参考、多开=做多触发参考
const cur = computed(() => store.spreadQuotes[s.value?.pair]);
const fmtLive = (v) => (cur.value?.live && v != null ? Number(v).toFixed(precision.value) : "--");

// 腿停滞可视化（2026-10-19 定稿）：停滞时显示各腿停 tick 秒数（远月/收盘可见）；
// stale=null=从未收到行情。任一腿超阈值即不合成不触发（阈值=设置「行情停滞阈值」）
const staleText = computed(() => {
  const c = cur.value;
  if (!c || c.live) return "";
  const fmtS = (v) => (v == null ? "无行情" : `停 ${v}s`);
  return `A ${fmtS(c.stale_a)} · B ${fmtS(c.stale_b)}`;
});


// 差价来源=人工：面板输入框只跟随策略保存的价（2026-11-11 用户需求：挂单价
// 不再顶掉输入框——旧实现有挂单时显示挂单价、平仓挂单还会顶掉开仓框；挂单价
// 看「挂单监控」列表即可）。下单时后端自动保存新价回策略（哨兵价除外）。
// 脏字段保护：用户改过的输入不被策略事件重置——追价期每次 A 腿撤单都推策略更新
// （撤单计数变化），旧实现会把你正在输入的价格打回旧保存值（表现为"下单后价格变/负价变正"）
const dirty = new Set();
const markDirty = (field) => dirty.add(field);
let lastId = null;

watch(
  () => [s.value?.id, s.value?.manual_open_short, s.value?.manual_open_long,
         s.value?.manual_close_short, s.value?.manual_close_long],
  () => {
    if (!s.value) {
      return;
    }
    if (dirty.size && s.value?.id !== lastId) {
      dirty.clear();  // 切换策略：恢复预填
    }
    lastId = s.value?.id;
    for (const [field, manual] of [
      ["open_short", "manual_open_short"],
      ["close_short", "manual_close_short"],
      ["open_long", "manual_open_long"],
      ["close_long", "manual_close_long"],
    ]) {
      if (dirty.has(field)) {
        continue;  // 用户输入保住
      }
      form[field] = s.value[manual] ?? null;  // 只显示策略保存的差价
    }
  },
  { immediate: true }
);

// 无触发单且无运行算法 → 无可停止的活动，停止按钮置灰
// 停止按方向（做空/做多并存后互不影响）：本方向无挂单且无运行算法 → 置灰
const sideOfAction = (action) => (action === "open_short" || action === "close_short" ? "short" : "long");
const stopDisabled = (side) => {
      const st = s.value;
      if (!st) return true;
      const sideLive = (st.triggers || []).some((t) => sideOfAction(t.action) === side);
      return !sideLive && st.active_algos.length === 0;
};
// 普通开仓挂单（启动/修改的对象）——**排除平仓通道单**：平仓单只由「平仓」按钮
// 替换，修改误碰会把 is_close 改成普通开仓（faos-2026-12-07.log 09:15:38 实证：
// PLACED open_long@-1.14 无平仓通道标记 + 撤销 open_long@-0.92（平仓通道））
const openTriggerOf = (action) => s.value?.triggers.find((t) => t.action === action && !t.is_close);
const closeTriggerOf = (action) => s.value?.triggers.find((t) => t.action === action && t.is_close);

const OPEN_INPUT = { open_short: "open_short", open_long: "open_long" };
const COMPANION_INPUT = { open_short: "close_short", open_long: "close_long" };

// 只保存差价（不下单）——修改按钮在该方向无在途普通开仓单时走此通道
// （2026-12-08 用户实证「点修改价格没保存」：旧实现无挂单只警告、价格不落库）
async function savePricesOnly(action) {
  const openField = OPEN_INPUT[action];
  const closeField = COMPANION_INPUT[action];
  const side = action === "open_short" ? "short" : "long";
  const body = {};
  body[openField] = form[openField] ?? undefined;
  if (form[closeField] != null) body[closeField] = form[closeField];
  if (stopLoss[side]) body.stop_loss = true;  // 止损标记：跳过开平配对校验
  await store.savePrices(s.value.id, body);
  dirty.delete(openField);
  dirty.delete(closeField);
  message.success("差价已保存（该方向无在途挂单，未下单）" + (stopLoss[side] ? "·止损标记" : ""));
}

// 平仓等待可视化（2026-10-24）：本策略平仓单挂出后的状态文案——
// 等待成交时长（created_at 起算）+ 超时自动重挂次数（rearm_count）
function closeWaitText(side) {
  const st = s.value;
  if (!st) return "";
  const action = side === "short" ? "open_long" : "open_short";
  const t = (st.triggers || []).find((x) => x.action === action && x.is_close);
  const running = st.active_algos?.length && st.executing_action === action;
  if (!t && !running) return "";
  const parts = [];
  if (t) {
    const sec = Math.max(0, Math.floor((Date.now() - new Date(t.created_at).getTime()) / 1000));
    parts.push(sec >= 60 ? `已等 ${Math.floor(sec / 60)} 分` : `已等 ${sec} 秒`);
    if (t.rearm_count > 0) parts.push(`已重挂 ${t.rearm_count} 次`);
  }
  if (running) parts.push("执行中");
  return `（${parts.join(" · ")}）`;
}
const clockTick = ref(0);  // 每 10s 触发重算等待时长
let closeTimer = null;
onMounted(() => { closeTimer = setInterval(() => { clockTick.value++; }, 10000); });
onUnmounted(() => clearInterval(closeTimer));
function closeWaitTextTick(side) { clockTick.value; return closeWaitText(side); }

// 平仓唯一入口=反向区「平仓」按钮（is_close 通道）；反方向挂单=正常开仓锁仓
// （2026-10-19 夜盘实测后终稿：上期所双向持仓=设计效果，反向置灰一律移除）
async function doPlace(action, spread, replaceTriggerId) {
  const companion = action === "open_short" ? form.close_short
    : action === "open_long" ? form.close_long : null;  // 开仓时对应平仓价一并保存
  const side = action === "open_short" ? "short" : "long";
  try {
    await store.placeTrigger(s.value.id, {
      action, spread, lots: s.value.single_lots,
      companion_spread: companion ?? undefined,
      replace_trigger_id: replaceTriggerId ?? undefined,
      stop_loss: stopLoss[side] ? true : undefined,  // 止损标记：跳过开平配对校验
    });
    dirty.delete(action);  // 下单确认：该字段恢复跟随（显示挂单价）
    dirty.delete(COMPANION_INPUT[action]);  // 伴随平仓价同批保存：恢复跟随保存价
    // 触发条件随单教学（2026-10-15 夜盘实证：空开填 1000 永不触发——方向搞反）
    const isShort = action === "open_short";
    const curTxt = cur.value?.live
      ? `，当前${isShort ? "空开" : "多开"} ${fmtLive(isShort ? cur.value.short_open : cur.value.long_open)}`
      : "";
    message.success(`触发单已挂出：${isShort ? "做空" : "做多"} ${s.value.single_lots} 份，${isShort ? "空开 ≥" : "多开 ≤"} ${spread} 才触发${curTxt}`
      + `${isShort ? "（填价 ≤ 当前空开即立即触发）" : "（填价 ≥ 当前多开即立即触发）"}`
      + (autoCycle[isShort ? "short" : "long"]
        ? `；已开自动开平——成交后自动${isShort ? "挂平仓/平后再开" : "挂平仓/平后再开"}循环（撤单或停止即中断）` : ""));
  } catch (e) {
    message.error(String(e));
  }
}

// 启动：每方向一张开仓挂单（做空/做多可并存，含持反向仓时的反向开仓=锁仓）；
// 同方向已有未触发挂单提示改用「修改」
async function start(action) {
  const spread = form[OPEN_INPUT[action]];
  if (spread == null) {
    message.warning("请填写触发差价");
    return;
  }
  if (openTriggerOf(action)) {
    const which = action === "open_short" ? "做空" : "做多";
    message.warning(`已有未触发的${which}开仓挂单，请用「修改」改价或先「停止」`);
    return;
  }
  // 平仓通道单（is_close）与普通开仓单分属不同通道，不再互挡：平多执行中允许
  // 反向做空（2026-12-15 用户实证「做多有在执行中的平仓反向做空开不了」）
  await doPlace(action, spread);
}

// 修改：改价 = 先按新价挂替换单（replace 豁免净额校验——持满仓也能改自己挂单的价），
// 成功后再撤旧单。2026-11-19 用户实证「突然重新开仓」：挂单已触发成交后再点修改，
// 旧实现静默变成新开仓（总份 3 单份 1 开一手后又开一手）——无在途挂单一律不新开仓。
// 2026-12-08 用户实证「点修改价格没保存」：无在途普通开仓单时改为**只保存差价**
// （save_prices 通道，不下单）；平仓通道单不在此处替换（is_close 会丢失）。
async function modify(action) {
  const spread = form[OPEN_INPUT[action]];
  if (spread == null) {
    message.warning("请填写触发差价");
    return;
  }
  const old = openTriggerOf(action);
  if (!old) {
    try {
      await savePricesOnly(action);
    } catch (e) {
      message.error(String(e));
    }
    return;
  }
  try {
    await doPlace(action, spread, old.trigger_id);
    await store.cancelTrigger(s.value.id, old.trigger_id);
    message.success("已按新价格重新挂单");
  } catch (e) {
    message.error(String(e));
  }
}

// 停止平仓可点条件：本方向有挂单或算法在跑（含平仓单/开仓单活动——方向级停止一视同仁）
function hasCloseActivity(side) {
  const st = s.value;
  if (!st) return false;
  const sideActs = side === "short"
    ? ["open_short", "close_short", "open_long"] : ["open_long", "close_long", "open_short"];
  // short 区的平仓单是 open_long（反向）——两向活动都算
  const armed = (st.triggers || []).some((t) => t.action.startsWith("open_") || t.action.startsWith("close_"));
  return armed || st.active_algos.length > 0;
}

// 平仓=反向开仓（手动路径保留：持多仓去做空区启动、持空仓去做多区启动）。
// 独立平仓按钮（2026-10-16 用户定稿修订）：按平仓价输入框（空平/多平）挂反向触发单，
// 份数=策略管理的单份（每次触发手数，多次点击逐份平）；不自动取价；同向旧挂单自动替换。
async function closeNow(side) {
  const st = s.value;
  // 按方向双向份（2026-10-20 夜盘修订：锁仓时净额=0，按净额会误判无仓）
  const pool = side === "short" ? (st?.held_short_units || 0) : (st?.held_long_units || 0);
  if (!(pool > 0)) {
    message.warning("无对应持仓可平");
    return;
  }
  const spread = side === "short" ? form.close_short : form.close_long;
  if (spread == null) {
    message.warning(side === "short"
      ? "请填写空平差价（当前多开价附近可尽快触发）"
      : "请填写多平差价（当前空开价附近可尽快触发）");
    return;
  }
  const action = side === "short" ? "open_long" : "open_short";  // 平空=买回=多开方向
  const old = closeTriggerOf(action);  // 只替换旧的平仓通道单（不误撤普通开仓挂单）
  try {
    await store.placeTrigger(st.id, {
      action, spread, lots: st.single_lots,
      replace_trigger_id: old?.trigger_id,
      is_close_order: true,  // 平仓按钮通道（反向开仓的唯一入口）
      stop_loss: stopLoss[side] ? true : undefined,  // 止损平仓标记（跳过配对校验）
    });
    if (old) await store.cancelTrigger(st.id, old.trigger_id);
    message.success(`平仓单已挂出：${side === "short" ? "买回" : "卖出"} ${st.single_lots} 份 @差价 ${spread}`
      + "，到价拆腿（请等完成通知，勿点停止）");
  } catch (e) {
    message.error(String(e));
  }
}

// 停止按方向：撤本方向触发单 + 停本方向算法（挂单/执行互不影响另一方向），持仓保留
async function stopCurrent(side) {
  try {
    await store.stopDirection(s.value.id, side);
    const which = side === "short" ? "做空" : "做多";
    message.success(`已停止${which}侧（撤挂单 + 停算法），持仓保留`);
  } catch (e) {
    message.error(String(e));
  }
}

async function cancelTrigger(triggerId) {
  try {
    await store.cancelTrigger(s.value.id, triggerId);
  } catch (e) {
    message.error(String(e));
  }
}

function fmt(v) {
  return v == null ? "--" : Number(v).toFixed(2);
}

const ACTION_ZH = { open_short: "做空开", open_long: "做多开", close_short: "空平", close_long: "多平" };
</script>

<template>
  <div v-if="s" class="panel">
    <div class="zones">
      <div class="zone">
        <div class="zone-title short">
          做空（卖A买B）
          <a-checkbox v-model:checked="autoCycle.short" size="small" class="cycle-ck" :title="CYCLE_TIP" @change="saveAutoCycle('short')">自动开平</a-checkbox>
        </div>
        <div class="line">
          <label>空开差价</label>
          <a-input-number v-model:value="form.open_short" :step="step" :precision="precision" size="small" style="width: 90px" @change="markDirty('open_short')" />
          <a-button size="small" type="primary" danger @click="start('open_short')">启动</a-button>
          <a-button size="small" @click="modify('open_short')">修改</a-button>
          <a-button size="small" :disabled="stopDisabled('short')" @click="stopCurrent('short')">停止</a-button>
        </div>
        <div class="line">
          <label>空平差价</label>
          <a-input-number v-model:value="form.close_short" :step="step" :precision="precision" size="small" style="width: 90px" @change="markDirty('close_short')" />
          <span class="cur" :class="{ off: !cur?.live }" title="实时空开价差（做空触发条件：空开 ≥ 填价；填价 ≤ 当前值即立即触发）">{{ fmtLive(cur?.short_open) }}</span>
          <span v-if="staleText" class="stale" title="任一腿行情停滞超阈值即不合成不触发（阈值可在设置中调整）；「无行情」=该腿从未收到 tick（远月/夜盘常无行情）">{{ staleText }}</span>
          <a-checkbox v-model:checked="stopLoss.short" size="small" class="loss-ck" :title="STOP_LOSS_TIP">止损</a-checkbox>
          <a-button size="small" danger :disabled="!(s.held_short_units > 0)" title="按空平差价挂买回单，份数=单份（封顶空头持仓）；多次点击逐份平" @click="closeNow('short')">平仓</a-button>
          <span v-if="closeWaitTextTick('short')" class="wait">{{ closeWaitTextTick('short') }}</span>
          <a-button size="small" :disabled="!hasCloseActivity('short')" title="撤销本方向平仓挂单并停止执行中的平仓算法" @click="stopCurrent('short')">停止平仓</a-button>
        </div>
      </div>
      <div class="zone">
        <div class="zone-title long">
          做多（买A卖B）
          <a-checkbox v-model:checked="autoCycle.long" size="small" class="cycle-ck" :title="CYCLE_TIP" @change="saveAutoCycle('long')">自动开平</a-checkbox>
        </div>
        <div class="line">
          <label>多开差价</label>
          <a-input-number v-model:value="form.open_long" :step="step" :precision="precision" size="small" style="width: 90px" @change="markDirty('open_long')" />
          <a-button size="small" class="btn-start-long" @click="start('open_long')">启动</a-button>
          <a-button size="small" @click="modify('open_long')">修改</a-button>
          <a-button size="small" :disabled="stopDisabled('long')" @click="stopCurrent('long')">停止</a-button>
        </div>
        <div class="line">
          <label>多平差价</label>
          <a-input-number v-model:value="form.close_long" :step="step" :precision="precision" size="small" style="width: 90px" @change="markDirty('close_long')" />
          <span class="cur" :class="{ off: !cur?.live }" title="实时多开价差（做多触发条件：多开 ≤ 填价；填价 ≥ 当前值即立即触发）">{{ fmtLive(cur?.long_open) }}</span>
          <span v-if="staleText" class="stale" title="任一腿行情停滞超阈值即不合成不触发（阈值可在设置中调整）；「无行情」=该腿从未收到 tick（远月/夜盘常无行情）">{{ staleText }}</span>
          <a-checkbox v-model:checked="stopLoss.long" size="small" class="loss-ck" :title="STOP_LOSS_TIP">止损</a-checkbox>
          <a-button size="small" danger :disabled="!(s.held_long_units > 0)" title="按多平差价挂卖出单，份数=单份（封顶多头持仓）；多次点击逐份平" @click="closeNow('long')">平仓</a-button>
          <span v-if="closeWaitTextTick('long')" class="wait">{{ closeWaitTextTick('long') }}</span>
          <a-button size="small" :disabled="!hasCloseActivity('long')" title="撤销本方向平仓挂单并停止执行中的平仓算法" @click="stopCurrent('long')">停止平仓</a-button>
        </div>
      </div>
    </div>

    <div class="triggers">
      <div class="sec-title">挂单监控</div>
      <div v-if="!s.triggers.length" class="muted">无挂单</div>
      <div v-for="t in s.triggers" :key="t.trigger_id" class="row">
        <span>
          {{ ACTION_ZH[t.action] }}{{ t.is_close ? "（平仓）" : "" }}{{ t.stop_loss ? "（止损）" : "" }}
          差价 {{ fmt(t.spread) }} × {{ t.lots }} 份
        </span>
        <a @click="cancelTrigger(t.trigger_id)">取消</a>
      </div>
    </div>

    <div class="spread-info">
      <div class="sec-title">成交记录（差价 / 滑点 · 最近 50 条）</div>
      <div v-if="!fills.length" class="muted">暂无成交</div>
      <div v-for="f in fills" :key="f.algoid + f.status" class="fill-row">
        <span class="f-time">{{ f.start_time || "--" }}</span>
        <span class="f-action" :class="f.action === 'open_long' ? 'dir-long' : 'dir-short'">
          {{ ACTION_ZH[f.action] || "价差" }}{{ f.is_close ? "（平仓）" : "" }} {{ Number(f.traded_volume).toFixed(0) }} 份
        </span>
        <span class="f-cell" title="开仓价（触发差价）">{{ f.trigger_price != null ? Number(f.trigger_price).toFixed(precision) : "--" }}</span>
        <span class="f-cell f-fill" title="实际成交均价（差价口径）">{{ f.traded_price != null ? Number(f.traded_price).toFixed(precision) : "--" }}</span>
        <span class="f-slip" :class="f.slip == null ? '' : f.slip.cls" :title="f.slipTitle">{{ f.slip == null ? "--" : f.slip.text }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.panel { padding: 8px; }
.lots-bar { display: flex; gap: 8px; align-items: center; margin-bottom: 8px; flex-wrap: wrap; }
.muted { color: #999; font-size: 12px; }
.zones { display: flex; gap: 12px; }
.zone { flex: 1; border: 1px solid #f0f0f0; border-radius: 6px; padding: 8px; }
.zone-title { font-weight: 600; margin-bottom: 6px; display: flex; align-items: center; gap: 10px; }
.zone-title.short { color: #cf1322; }
.zone-title.long { color: #389e0d; }
.cycle-ck { margin-left: auto; font-weight: 400; font-size: 12px; }
.btn-start-long { background: #389e0d; border-color: #389e0d; color: #fff; font-weight: 600; }
.btn-start-long:hover, .btn-start-long:focus { background: #55b437; border-color: #55b437; color: #fff; }
.line { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; flex-wrap: wrap; }
.cur { font-size: 12px; color: #389e0d; white-space: nowrap; }
.cur.off { color: #999; }
.stale { font-size: 11px; color: #d46b08; white-space: nowrap; }
.wait { font-size: 11px; color: #1677ff; white-space: nowrap; }
.line label { width: 62px; font-size: 12px; color: #666; }
.triggers { margin-top: 10px; }
.sec-title { font-size: 12px; color: #999; margin-bottom: 4px; }
.row { display: flex; justify-content: space-between; font-size: 13px; line-height: 1.9; }
.spread-info { margin-top: 10px; border: 1px solid #f0f0f0; border-radius: 6px; padding: 8px; }
.fill-row { display: flex; gap: 8px; align-items: center; font-size: 12px; padding: 2px 0; }
.fill-row .f-time { color: #888; min-width: 56px; }
.fill-row .f-action { min-width: 118px; font-weight: 600; }
.fill-row .f-action.dir-long { color: #389e0d; }
.fill-row .f-action.dir-short { color: #cf1322; }
.fill-row .f-cell { color: #666; min-width: 56px; }
.fill-row .f-fill { font-weight: 600; min-width: 56px; }
.slip-good { color: #389e0d; }
.slip-bad { color: #cf1322; }
</style>
