<script setup>
import { computed, ref } from "vue";
import { message } from "ant-design-vue";
import { useAppStore } from "../stores/app.js";

const store = useAppStore();
const visible = ref(false);

// 全策略活动触发单汇总：{策略号, 合约对, 方向, 触发价, 份数, trigger_id}
const rows = computed(() => {
  const out = [];
  for (const s of store.strategies) {
    for (const t of s.triggers || []) {
      // 平仓标注按单据 is_close 通道（2026-10-21：不再按持仓方向猜——反向普通挂单
      // 是正常开仓锁仓，误标「平仓」会让人以为点了平仓）
      const closing = !!t.is_close;
      // 等待可视化（2026-10-24）：挂出至今的等待时长 + 超时自动重挂次数
      const sec = Math.max(0, Math.floor((Date.now() - new Date(t.created_at).getTime()) / 1000));
      const wait = sec >= 60 ? `${Math.floor(sec / 60)} 分 ${sec % 60} 秒` : `${sec} 秒`;
      const rearm = t.rearm_count > 0 ? ` · 已重挂 ${t.rearm_count} 次` : "";
      out.push({
        id: s.id, pair: s.pair, action: t.action, spread: t.spread,
        lots: t.lots, trigger_id: t.trigger_id,
        label: (ACTION_ZH[t.action] || t.action) + (closing ? "（平仓）" : "")
          + (t.stop_loss ? "（止损）" : ""),
        wait: `等 ${wait}${rearm}`,
      });
    }
  }
  return out;
});

const ACTION_ZH = { open_short: "做空开", open_long: "做多开", close_short: "空平", close_long: "多平" };

async function cancel(row) {
  try {
    await store.cancelTrigger(row.id, row.trigger_id);
    message.success("已取消");
  } catch (e) {
    message.error(String(e));
  }
}

function open() {
  visible.value = true;
}
defineExpose({ open });
</script>

<template>
  <div v-if="visible" class="fpanel" @click.self="visible = false">
    <div class="fpanel-card">
      <div class="fpanel-head">
        <span>活动触发单（{{ rows.length }}）</span>
        <a class="close" @click="visible = false">×</a>
      </div>
      <div class="fpanel-body">
        <div v-if="!rows.length" class="muted">无活动触发单</div>
        <table v-else class="tlist">
        <thead>
          <tr><th>策略号</th><th>合约对</th><th>方向</th><th>触发价</th><th>份数</th><th>等待</th><th>操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in rows" :key="r.trigger_id">
            <td>#{{ r.id }}</td>
            <td class="mono">{{ r.pair }}</td>
            <td>{{ r.label }}</td>
            <td class="mono">{{ r.spread }}</td>
            <td>{{ r.lots }}</td>
            <td class="muted">{{ r.wait }}</td>
            <td><a style="color: #cf1322" @click="cancel(r)">取消</a></td>
          </tr>
        </tbody>
        </table>
        <p class="hint">触发单为本地监控，等差价条件满足后自动拆腿下单（柜台在触发前不可见）。</p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.fpanel { position: fixed; inset: 0; z-index: 1000; background: rgba(0,0,0,.45);
  display: flex; align-items: flex-start; justify-content: center; padding-top: 56px; }
.fpanel-card { width: 440px; max-height: 70vh; overflow: hidden;
    background: #fff; border-radius: 8px; box-shadow: 0 6px 24px rgba(0,0,0,.18); padding: 12px 14px;
  display: flex; flex-direction: column; }
.fpanel-head { display: flex; justify-content: space-between; font-weight: 600; font-size: 14px;
  margin-bottom: 8px; flex-shrink: 0; padding-bottom: 8px; border-bottom: 1px solid #f0f0f0; }
.close { font-size: 18px; color: #999; line-height: 1; }
.fpanel-body { overflow-y: auto; flex: 1 1 auto; min-height: 0; }
.muted { color: #999; font-size: 12px; }
.hint { color: #bbb; font-size: 12px; margin: 8px 0 0; }
.tlist { width: 100%; font-size: 12px; border-collapse: collapse; }
.tlist th, .tlist td { padding: 4px 6px; text-align: center; border-bottom: 1px solid #f5f5f5; }
.tlist th { color: #999; font-weight: 400; }
.mono { font-family: monospace; }
</style>
