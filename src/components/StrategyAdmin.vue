<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { message } from "ant-design-vue";
import { STATUS_ZH, useAppStore } from "../stores/app.js";
import { marketClock } from "../utils/market_open.js";

const store = useAppStore();
const s = computed(() => store.selected);
const market = marketClock();
onUnmounted(market.stop);

const ORDER_TYPES = ["对手价", "挂价", "最新价", "市价"];
const form = reactive({ slip_a: 0, slip_b: 100, order_type_a: "挂价", order_type_b: "对手价" });
const risk = reactive({ max_cancels_a: 2000 });
const lots = reactive({ single: 1, total: 10 });
const legPos = ref(null);  // A/B 腿持仓快照（今昨拆分，10s 轮询）

// 持仓文案（2026-10-20：锁仓可见——净额口径下反向开仓后净 0 但双向份并存）
function holdTxt(row) {
  const net = row.held_units || 0;
  const lock = Math.min(row.held_long_units || 0, row.held_short_units || 0);
  const base = net < 0 ? "空头价差" : net > 0 ? "多头价差" : "无";
  return `净持仓 ${Math.abs(net)} 份（${base}${lock > 0 ? `，锁仓 ${lock} 份` : ""}）`;
}
// 今昨仓管理（2026-11-11 用户定稿：表格布局+两按钮两阶段）——
// 「修改持仓」仅保存目标（不发委托）；「自动平仓」按已保存目标两腿一起执行
// （差额只平不开、今平今/昨平昨）。tgt 输入框预填当前持仓，切策略重预填
const tgt = reactive({
  A: { long_today: null, long_yd: null, short_today: null, short_yd: null },
  B: { long_today: null, long_yd: null, short_today: null, short_yd: null },
});
const savedTgt = ref(null);      // 「修改持仓」保存的目标（{A:{...},B:{...}}；null=未保存）
let savedForId = null;           // 目标所属策略 id（切策略即失效）
const TGT_KEYS = ["long_today", "long_yd", "short_today", "short_yd"];

function prefillTargets() {
  for (const leg of ["A", "B"]) {
    const snap = legPos.value?.[`leg_${leg.toLowerCase()}`];
    if (!snap) continue;
    for (const k of ["long_today", "long_yd", "short_today", "short_yd"]) {
      if (tgt[leg][k] == null) tgt[leg][k] = snap[k] ?? 0;  // 用户改过的值不覆盖
    }
  }
}

function saveTargets() {
  if (!s.value) return;
  const incomplete = ["A", "B"].some((leg) =>
    TGT_KEYS.some((k) => tgt[leg][k] == null || tgt[leg][k] < 0));
  if (incomplete) {
    message.warning("持仓数据未同步或输入非法，稍候再试");
    return;
  }
  savedTgt.value = { A: { ...tgt.A }, B: { ...tgt.B } };
  savedForId = s.value.id;
  message.success("目标今昨仓已保存（未发委托）；点「自动平仓」按目标执行");
}

async function autoCloseAll() {
  if (!s.value) return;
  if (!savedTgt.value || savedForId !== s.value.id) {
    message.warning("请先点「修改持仓」保存目标，再自动平仓");
    return;
  }
  const results = [];
  for (const leg of ["A", "B"]) {
    try {
      const r = await store.closeLegTarget(s.value.id, leg, { ...savedTgt.value[leg] });
      const parts = (r.sent || []).map((x) => `${x.direction}${x.volume}手·${x.offset}`).join("、");
      results.push(`${leg}腿：${parts || "已达目标，无需平仓"}`);
    } catch (e) {
      results.push(`${leg}腿：${String(e)}`);  // 单腿失败不阻断另一腿（如目标大于当前=只平不开）
    }
  }
  message.info(results.join("；"));
  refreshLegs();
}

let legTimer = null;
async function refreshLegs() {
  if (!s.value) return;
  try {
    legPos.value = await store.refreshLegOrders(s.value.id);
    prefillTargets();
  } catch (e) {
    legPos.value = null;  /* CTP 未连接时保持空 */
  }
}
onMounted(() => {
  legTimer = setInterval(refreshLegs, 10000);
});

onUnmounted(() => clearInterval(legTimer));

watch(
  () => s.value?.id,
  () => {
    if (!s.value) return;
    form.slip_a = s.value.slip_a ?? 0;
    form.slip_b = s.value.slip_b ?? 100;
    form.order_type_a = s.value.order_type_a ?? "挂价";
    form.order_type_b = s.value.order_type_b ?? "对手价";
    risk.max_cancels_a = s.value.max_cancels_a ?? 2000;
    lots.single = s.value.single_lots ?? 1;
    lots.total = s.value.total_lots ?? 10;
    // 今昨仓目标输入：切策略即清空重预填该策略当前持仓（用户定稿 2026-10-15：
    // 不保留上次输入——残留旧值会被误当新目标平仓）
    for (const leg of ["A", "B"]) {
      for (const k of TGT_KEYS) tgt[leg][k] = null;
    }
    legPos.value = null;
    refreshLegs();
  },
  { immediate: true }
);

async function saveLots() {
  try {
    await store.setLots(s.value.id, { single_lots: lots.single, total_lots: lots.total });
    message.success(`份数已保存：单份 ${lots.single} / 总份 ${lots.total}`);
  } catch (e) {
    message.error(String(e));
  }
}

// 份数改动立即保存（2026-10-19 定稿：防抖 800ms 窗口内下单会用旧份数——设2下1/设1下2 的根因）；
// 仅当值真变且策略未切换时保存（切换引起的表单同步不误存）
watch(
  () => [lots.single, lots.total, s.value?.id],
  ([single, total, id], [oldSingle, oldTotal, oldId]) => {
    if (id == null || oldId !== id) return  // 切换策略的表单同步：不保存
    if (single === oldSingle && total === oldTotal) return;
    if (single == null || total == null || single < 1 || total < 1) return
    saveLots();
  }
);

async function saveConfig() {
  try {
    await store.setConfig(s.value.id, {
      slip_a: form.slip_a, slip_b: form.slip_b,
      order_type_a: form.order_type_a, order_type_b: form.order_type_b,
      max_cancels_a: risk.max_cancels_a,
    });
    message.success("参数已保存");
  } catch (e) {
    message.error(String(e));
  }
}

async function stopAll() {
  try {
    await store.stopStrategy(s.value.id);
    message.success("已停止（撤触发单 + 停算法），持仓保留");
  } catch (e) {
    message.error(String(e));
  }
}

async function removeStrategy() {
  try {
    await store.removeStrategy(s.value.id);
    message.success("已删除并退订行情");
  } catch (e) {
    message.error(String(e));
  }
}

</script>

<template>
  <div class="admin">
    <template v-if="s">
      <div class="head">
        <span class="sid" :class="market.value ? 'mkt-open' : 'mkt-closed'">策略号 #{{ s.id }}</span>
        <span class="pair">{{ s.pair }}</span>
        <span class="muted">{{ holdTxt(s) }}</span>
      </div>

      <div class="row2">
        <a-popconfirm title="删除该策略并退订行情？" @confirm="removeStrategy">
          <a-button danger size="small">行情删除</a-button>
        </a-popconfirm>
        <a-popconfirm title="停止该策略？（撤全部触发单+停算法，持仓保留）" @confirm="stopAll">
          <a-button size="small" danger>停止</a-button>
        </a-popconfirm>
        <span class="status">{{ STATUS_ZH[s.status] || s.status }}</span>
      </div>

      <a-divider orientation="left" plain class="div">交易参数与份数</a-divider>
      <div class="grid">
        <div class="field">
          <span>A腿 报单类型</span>
          <a-select v-model:value="form.order_type_a" size="small" style="width: 100px" :options="ORDER_TYPES.map((v) => ({ value: v, label: v }))" />
        </div>
        <div class="field">
          <span>A腿滑点（跳）</span>
          <a-input-number v-model:value="form.slip_a" :min="0" size="small" style="width: 80px" />
        </div>
        <div class="field">
          <span>B腿 报单类型</span>
          <a-select v-model:value="form.order_type_b" size="small" style="width: 100px" :options="ORDER_TYPES.map((v) => ({ value: v, label: v }))" />
        </div>
        <div class="field">
          <span>B腿滑点（跳）</span>
          <a-input-number v-model:value="form.slip_b" :min="0" size="small" style="width: 80px" />
        </div>
        <div class="field">
          <span>A腿撤单上限</span>
          <a-input-number v-model:value="risk.max_cancels_a" :min="1" :max="2000" size="small" style="width: 90px" />
        </div>
        <div class="field">
          <span>单份（每次触发手数）</span>
          <a-input-number v-model:value="lots.single" :min="1" size="small" style="width: 90px" />
        </div>
        <div class="field">
          <span>总份（累计上限）</span>
          <a-input-number v-model:value="lots.total" :min="1" size="small" style="width: 90px" />
        </div>
        <a-button size="small" type="primary" @click="saveConfig">保存参数</a-button>
      </div>

      <a-divider orientation="left" plain class="div">今昨仓管理（只显示当前策略两腿）</a-divider>
      <div class="tgt-table">
        <div class="tgt-row tgt-head">
          <span class="tgt-corner"></span>
          <span class="tgt-h short">做空 今仓</span>
          <span class="tgt-h short">做空 昨仓</span>
          <span class="tgt-h long">做多 今仓</span>
          <span class="tgt-h long">做多 昨仓</span>
        </div>
        <div class="tgt-row">
          <span class="tgt-leg">A腿 {{ legPos?.leg_a?.symbol || "--" }}</span>
          <a-input-number v-model:value="tgt.A.short_today" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.A.short_yd" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.A.long_today" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.A.long_yd" :min="0" size="small" style="width: 56px" />
        </div>
        <div class="tgt-row">
          <span class="tgt-leg">B腿 {{ legPos?.leg_b?.symbol || "--" }}</span>
          <a-input-number v-model:value="tgt.B.short_today" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.B.short_yd" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.B.long_today" :min="0" size="small" style="width: 56px" />
          <a-input-number v-model:value="tgt.B.long_yd" :min="0" size="small" style="width: 56px" />
        </div>
        <div class="tgt-btns">
          <a-button size="small" @click="saveTargets">修改持仓（保存目标）</a-button>
          <a-button size="small" danger @click="autoCloseAll">自动平仓</a-button>
        </div>
      </div>
      <p class="hint">输入框预填当前持仓。「修改持仓」仅保存目标（不发委托，可反复核对）；「自动平仓」两腿按已保存目标执行——差额只平不开，今仓平今/昨仓平昨，对手价立即成交取向。此为单腿手动管理，不经价差算法。</p>

    </template>
    <div v-else class="placeholder">点击上方表格选择一个策略后在此管理</div>
  </div>
</template>

<style scoped>
.admin { padding: 8px; }
.head { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
.sid { font-weight: 700; font-size: 15px; }
.mkt-open { color: #389e0d; }
.mkt-closed { color: #cf1322; }
.pair { font-family: monospace; }
.muted { color: #999; font-size: 12px; }
.row2 { display: flex; gap: 8px; align-items: center; margin: 10px 0 4px; }
.status { color: #666; font-size: 12px; }
.div { margin: 10px 0 6px; font-size: 12px; }
.grid { display: flex; gap: 12px; align-items: flex-end; flex-wrap: wrap; }
.field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #666; }
.hint { color: #bbb; font-size: 12px; margin-top: 8px; }
.placeholder { padding: 16px; color: #999; }
.tgt-table { display: flex; flex-direction: column; gap: 4px; margin-bottom: 6px; }
.tgt-row { display: flex; gap: 8px; align-items: center; }
.tgt-row.tgt-head { font-size: 12px; font-weight: 600; }
.tgt-h { width: 56px; text-align: center; }
.tgt-h.short { color: #cf1322; }
.tgt-h.long { color: #389e0d; }
.tgt-corner { width: 128px; }
.tgt-leg { width: 128px; font-weight: 600; }
.tgt-btns { display: flex; gap: 8px; margin-top: 4px; }
</style>
