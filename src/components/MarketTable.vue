<script setup>
import { computed, onUnmounted, ref, watch } from "vue";
import { message } from "ant-design-vue";
import { useAppStore } from "../stores/app.js";
import { marketClock } from "../utils/market_open.js";
import DragSortModal from "./DragSortModal.vue";

const emit = defineEmits(["select"]);
const store = useAppStore();
const market = marketClock();  // 交易时段指示：开盘策略号绿/休市红（每 30 秒刷新）
onUnmounted(market.stop);

// 方向标签：平仓优先识别（2026-10-13 用户定稿：持空+多开单=平仓中，不再显示歧义的"空多"）
function directionOf(row) {
  const held = row.held_units || 0;
  const long = row.held_long_units || 0;
  const short = row.held_short_units || 0;
  const armed = (action) => (row.triggers || []).some((t) => t.action === action);
  const exec = row.executing_action;
  if (held < 0 && (armed("open_long") || exec === "open_long"))
    return { label: "做空·平仓中", cls: "dir-short" };
  if (held > 0 && (armed("open_short") || exec === "open_short"))
    return { label: "做多·平仓中", cls: "dir-long" };
  if (long > 0 && short > 0) return { label: "空多·锁仓", cls: "dir-both" };  // 双向持仓并存（2026-10-20：净额看不到）
  const hasLong = held > 0 || armed("open_long") || exec === "open_long";
  const hasShort = held < 0 || armed("open_short") || exec === "open_short";
  if (hasLong && hasShort) return { label: "空多", cls: "dir-both" };
  if (hasShort) return { label: "做空", cls: "dir-short" };
  if (hasLong) return { label: "做多", cls: "dir-long" };
  return { label: "空闲", cls: "" };  // 2026-10-15 定稿：做多绿/做空红/空闲无色
}

// 行高亮：执行中（浅红）> 挂单中（浅金）> 选中（浅蓝）
function rowBg(row) {
  if ((row.active_algos || []).length || row.status === "executing") return "#fff1f0";
  if ((row.triggers || []).length) return "#fffbe6";
  if (store.selectedId === row.id) return "#e6f4ff";
  return "";
}

// 策略归属的腿仓位（2026-11-12 用户需求：策略行持仓列改读策略自身今昨账本）——
// 旧实现由价差份数推导（假设两腿完美配对），单腿平仓/账本修正/跨机数据差异后
// 与实际脱节（无限易有仓策略行不显示）。leg_book 有该腿记录 → 今+昨合计；
// 老策略无账本 → 回退价差份数推导。份数单位=手（挂单 lots 即手数，历史版本
// 误再乘单份导致「开 4 手显示 8」的 10-20 修保持）
function legPos(row, leg, dir) {
  const sym = String(leg === "a" ? row.leg_a : row.leg_b || "").split(".")[0];
  const entry = row.leg_book?.[sym];
  if (entry) {
    const d = dir === "long" ? "long" : "short";
    return (entry[`${d}_td`] || 0) + (entry[`${d}_yd`] || 0);
  }
  const longVol = row.held_long_units || 0;
  const shortVol = row.held_short_units || 0;
  let v = 0;
  if (leg === "a" && dir === "short") v += shortVol;  // 做空价差：A 空头
  if (leg === "b" && dir === "long") v += shortVol;   // B 多头
  if (leg === "a" && dir === "long") v += longVol;    // 做多价差：A 多头
  if (leg === "b" && dir === "short") v += longVol;   // B 空头
  return v;
}

// 仓位单元格（2026-11-21 用户需求改版：有持仓=整格背景色+黑字加粗，替代文字着色）
// 背景按策略方向：做空持仓浅红、做多持仓浅绿、锁仓（净 0 双向并存）浅橙中性
function posCell(row, leg, dir) {
  const v = legPos(row, leg, dir);
  return { text: v > 0 ? v : "--", hold: v > 0,
           cls: v > 0 ? ["pos-hold"] : [] };
}

function cellBg(row, leg, dir) {
  const v = legPos(row, leg, dir);
  if (!(v > 0)) return null;
  const held = row.held_units || 0;
  if (held < 0) return "#ffccc7";
  if (held > 0) return "#d9f7be";
  return "#ffe7ba";
}

// 单元格背景挂到 td（customCell）——有持仓整格着色，字体色继承黑
const posCellStyle = (leg, dir) => (record) => {
  const bg = cellBg(record, leg, dir);
  return bg ? { style: { background: bg } } : {};
};

function fmt(v) {
  return v == null ? "--" : Number(v).toFixed(2);
}

// 持仓悬停（2026-10-24）：该腿柜台实际双向今昨持仓（10s 刷新），与无限易快速核对
function posTip(row, leg) {
  const sym = leg === "a" ? row.leg_a : row.leg_b;
  const ap = store.accountPositions[`${sym}.SHFE`];
  if (!ap) return `${sym}：柜台数据未加载（点顶栏「持仓」可查看全部）`;
  return `${sym} 柜台实际：多 今${ap.long_today}/昨${ap.long_yd} · 空 今${ap.short_today}/昨${ap.short_yd}`;
}

// 四向差价列 = 策略保存的人工价（行情推送退役，差价手动填入）
function manualOf(row, key) {
  return row[key] == null ? null : row[key];
}

// 全列定宽 + tableLayout=fixed：差价/仓位内容变化（单帧尖刺、涨跌加粗）不再引起整表重排
const columns = computed(() => [
  { title: "编号", dataIndex: "id", key: "id", width: 60, align: "center" },
  { title: "A合约", dataIndex: "leg_a", key: "leg_a", width: 78, align: "center" },
  { title: "B合约", dataIndex: "leg_b", key: "leg_b", width: 78, align: "center" },
  { title: "A撤单", key: "cancel_a", width: 80, align: "center" },
  { title: "空开", key: "short_open", width: 76, align: "center" },
  { title: "空平", key: "short_cover", width: 76, align: "center" },
  { title: "A空仓", key: "a_short", width: 64, align: "center", customCell: posCellStyle("a", "short") },
  { title: "B空仓", key: "b_short", width: 64, align: "center", customCell: posCellStyle("b", "short") },
  { title: "多开", key: "long_open", width: 76, align: "center" },
  { title: "多平", key: "long_cover", width: 76, align: "center" },
  { title: "A多仓", key: "a_long", width: 64, align: "center", customCell: posCellStyle("a", "long") },
  { title: "B多仓", key: "b_long", width: 64, align: "center", customCell: posCellStyle("b", "long") },
  { title: "状态", key: "status", width: 130, align: "center" },
  { title: "单份", dataIndex: "single_lots", key: "single_lots", align: "center", width: 70 },
  { title: "总份", dataIndex: "total_lots", key: "total_lots", align: "center", width: 70 },
]);

function onRow(row) {
  return {
    onClick: () => {
      store.select(row.id);
      emit("select", row.id);
    },
    style: { cursor: "pointer", background: rowBg(row) },
  };
}

function cancelCountOf(row) {
  // 后端权威计数（撤单回报驱动+去重+归属过滤）；前端自算版已删（双源不一致）
  return row.cancel_count_a ?? 0;
}

// 排序：自定义（弹窗拖动列表调序）/ 合约升序 / 合约降序（2026-10-16 定稿）
const sortMode = ref("custom");
const sortModal = ref(null);

function openSortModal() {
  sortModal.value?.open(rows.value);
}

async function saveSortOrder(orderedIds) {
  try {
    await store.reorderStrategies(orderedIds);
    sortMode.value = "custom";  // 保存后表格按自定义顺序渲染
    message.success("顺序已保存");
  } catch (e) {
    message.error("排序保存失败: " + e);
  }
}
const rows = computed(() => {
  const list = [...store.visibleStrategies];
  if (sortMode.value === "asc")
    list.sort((a, b) => String(a.leg_a).localeCompare(b.leg_a) || a.id - b.id);
  else if (sortMode.value === "desc")
    list.sort((a, b) => String(b.leg_a).localeCompare(a.leg_a) || b.id - a.id);
  return list;  // custom：store 已按 sort_key 排
});

</script>

<template>
  <div class="mt-root">
  <div class="bar">
    <span class="muted">排序</span>
    <button :class="{ tg: true, on: sortMode === 'custom' }" @click="sortMode = 'custom'">自定义</button>
    <button :class="{ tg: true, on: sortMode === 'asc' }" @click="sortMode = 'asc'">合约↑</button>
    <button :class="{ tg: true, on: sortMode === 'desc' }" @click="sortMode = 'desc'">合约↓</button>
    <button :class="{ tg: true, on: false }" title="拖动调整自定义顺序" @click="openSortModal">调序</button>
  </div>
  <a-empty v-if="!store.visibleStrategies.length" description="暂无订阅的策略，请在「订阅管理」中创建并订阅" />
  <a-table
    v-else
    :columns="columns"
    :data-source="rows"
    :pagination="false"
    size="small"
    row-key="id"
    table-layout="fixed"
    :custom-row="onRow"
  >
    <template #headerCell="{ column }">
      <span>{{ column.title }}</span>
    </template>
    <template #bodyCell="{ column, record }">
      <template v-if="column.key === 'cancel_a'">{{ cancelCountOf(record) }}</template>
      <template v-else-if="column.key === 'id'">
        <span :class="market.value ? 'mkt-open' : 'mkt-closed'">#{{ record.id }}</span>
      </template>
      <template v-else-if="column.key === 'short_open'">
        <span>{{ fmt(manualOf(record, "manual_open_short")) }}</span>
      </template>
      <template v-else-if="column.key === 'short_cover'">
        <span>{{ fmt(manualOf(record, "manual_close_short")) }}</span>
      </template>
      <template v-else-if="column.key === 'long_open'">
        <span>{{ fmt(manualOf(record, "manual_open_long")) }}</span>
      </template>
      <template v-else-if="column.key === 'long_cover'">
        <span>{{ fmt(manualOf(record, "manual_close_long")) }}</span>
      </template>
      <template v-else-if="column.key === 'a_short'">
        <span :class="posCell(record, 'a', 'short').cls" :title="posTip(record, 'a')">{{ posCell(record, 'a', 'short').text }}</span>
      </template>
      <template v-else-if="column.key === 'b_short'">
        <span :class="posCell(record, 'b', 'short').cls" :title="posTip(record, 'b')">{{ posCell(record, 'b', 'short').text }}</span>
      </template>
      <template v-else-if="column.key === 'a_long'">
        <span :class="posCell(record, 'a', 'long').cls" :title="posTip(record, 'a')">{{ posCell(record, 'a', 'long').text }}</span>
      </template>
      <template v-else-if="column.key === 'b_long'">
        <span :class="posCell(record, 'b', 'long').cls" :title="posTip(record, 'b')">{{ posCell(record, 'b', 'long').text }}</span>
      </template>
      <template v-else-if="column.key === 'status'">
        <span :class="directionOf(record).cls">{{ directionOf(record).label }}</span>
      </template>
    </template>
  </a-table>
    <DragSortModal ref="sortModal" @save="saveSortOrder" />
  </div>
</template>


<style scoped>
.up { color: #cf1322; font-weight: 600; }
.down { color: #389e0d; font-weight: 600; }
.dir-long { color: #389e0d; font-weight: 600; }   /* 做多=绿 */
.dir-short { color: #cf1322; font-weight: 600; }  /* 做空=红 */
.dir-both { color: #1677ff; font-weight: 600; }   /* 空多（双向）=蓝 */
.pos-hold { font-weight: 600; color: #000; }      /* 有持仓：黑字加粗（背景色在 td 上，2026-11-21） */
.mkt-open { color: #389e0d; font-weight: 600; }   /* 交易时段：策略号绿 */
.mkt-closed { color: #cf1322; font-weight: 600; } /* 休市：策略号红 */
:deep(td) { font-variant-numeric: tabular-nums; }  /* 等宽数字：位数变化不改变单元格宽度 */
:deep(.ant-table-thead > tr > th) {                  /* 表头吸顶：滚动时列头固定 */
  position: sticky; top: 0; z-index: 2;
  background: #fafafa; box-shadow: 0 1px 0 #f0f0f0;
}
.bar { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; }
.muted { padding-left: 6px; }
.tg { border: 1px solid #d9d9d9; background: #fff; border-radius: 4px; font-size: 12px;
  padding: 1px 8px; cursor: pointer; }
.tg.on { color: #1677ff; border-color: #1677ff; }
.mt-root { min-height: 0; }
.idcell { display: inline-flex; gap: 2px; align-items: center; }
.drag-hd { cursor: grab; color: #999; font-size: 13px; line-height: 1; user-select: none; }
.drag-hd:active { cursor: grabbing; }
</style>
