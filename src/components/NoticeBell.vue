<script setup>
import { computed, ref } from "vue";
import { BellOutlined } from "@ant-design/icons-vue";
import { useAppStore } from "../stores/app.js";

const store = useAppStore();
const open = ref(false);

const DOT = { success: "#52c41a", warn: "#faad14", error: "#ff4d4f", info: "#d9d9d9" };
const unreadCount = computed(() => store.notices.filter((n) => !n.read).length);
// 列表=本次会话全部通知（最新在上）；含已读（灰显）——用户点「已读」才移除
const rows = computed(() => [...store.notices].reverse());

function fmtTs(ts) {
  const d = new Date(ts);
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function toggle() {
  open.value = !open.value;
}

function remove(n) {
  store.markNoticeRead(n.ts);  // 点击已读=移除该条（2026-11-11 用户需求）
}
</script>

<template>
  <span>
    <span class="bell" title="会话通知" @click="toggle">
      <a-badge :count="unreadCount" :overflow-count="99" size="small">
        <BellOutlined class="bell-icon" />
      </a-badge>
    </span>
    <div v-if="open" class="fpanel" @click.self="open = false">
      <div class="fpanel-card">
        <div class="fpanel-head">
          <span>本次会话通知（{{ rows.length }} 条 / 未读 {{ unreadCount }}）</span>
          <a class="close" @click="open = false">×</a>
        </div>
        <div class="fpanel-body">
          <div v-if="!rows.length" class="empty">暂无通知</div>
          <div v-for="n in rows" :key="n.ts" class="n-row" :class="{ unread: !n.read }">
            <span class="n-dot" :style="{ background: DOT[n.level] || DOT.info }"></span>
            <span class="n-ts">{{ fmtTs(n.ts) }}</span>
            <span class="n-msg" :title="n.msg">{{ n.msg }}</span>
            <a class="n-read" @click="remove(n)">已读</a>
          </div>
        </div>
        <div class="fbtns">
          <a-button size="small" :disabled="!rows.length" @click="store.markAllNoticesRead()">
            全部已读
          </a-button>
        </div>
      </div>
    </div>
  </span>
</template>

<style scoped>
.bell { cursor: pointer; font-size: 17px; color: #555; line-height: 1; }
.bell-icon { font-size: 16px; color: inherit; }
.n-row { display: flex; gap: 8px; align-items: flex-start; font-size: 12px;
  line-height: 1.35; padding: 3px 6px; border-radius: 4px; }
.n-row.unread { background: #f0f7ff; }
.n-dot { width: 8px; height: 8px; border-radius: 50%; margin-top: 4px; flex-shrink: 0; }
.n-ts { color: #999; flex-shrink: 0; }
.n-msg { flex: 1 1 auto; word-break: break-all; }
.n-read { color: #1677ff; flex-shrink: 0; }
.empty { color: #999; font-size: 12px; }
/* 与其余顶栏弹出框同风格（fpanel 基准样式在各组件 scoped 内） */
.fpanel { position: fixed; inset: 0; z-index: 1000; background: rgba(0,0,0,.45);
  display: flex; align-items: flex-start; justify-content: center; padding-top: 56px; }
.fpanel-card { width: 440px; max-height: 70vh; overflow: hidden;
  background: #fff; border-radius: 8px; box-shadow: 0 6px 24px rgba(0,0,0,.18); padding: 12px 14px;
  display: flex; flex-direction: column; }
.fpanel-head { display: flex; justify-content: space-between; font-weight: 600; font-size: 14px;
  margin-bottom: 8px; flex-shrink: 0; padding-bottom: 8px; border-bottom: 1px solid #f0f0f0; }
.close { font-size: 18px; color: #999; line-height: 1; }
.fpanel-body { overflow-y: auto; flex: 1 1 auto; min-height: 0;
  display: flex; flex-direction: column; gap: 6px; }
.fbtns { display: flex; gap: 8px; justify-content: flex-end;
  flex-shrink: 0; padding-top: 10px; border-top: 1px solid #f0f0f0; }
</style>
