<script setup>
import { computed, onUnmounted, ref } from "vue";
import { useAppStore } from "../stores/app.js";

const store = useAppStore();

// 登录等待时长（2026-11-09 用户需求）：连接中/登录中/重连中显示已等多久；
// 登录中超 60s 追加提示——11-09 实证用户在 SimNow 拥堵期反复重启越退越难连
const now = ref(Date.now());
const timer = setInterval(() => { now.value = Date.now(); }, 1000);
onUnmounted(() => clearInterval(timer));
const IN_PROGRESS = ["connected", "logining", "reconnecting"];
const waitSecs = computed(() => {
  if (!store.ctpWaitStart || !IN_PROGRESS.includes(store.ctpState)) return 0;
  return Math.max(0, Math.floor((now.value - store.ctpWaitStart) / 1000));
});
const waitText = computed(() => {
  const s = waitSecs.value;
  if (s < 3) return "";
  return s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
});
const stallHint = computed(() => store.ctpState === "logining" && waitSecs.value >= 60);

const DOT = { connected: "#52c41a", ready: "#52c41a", reconnecting: "#faad14", logining: "#faad14", disconnected: "#d9d9d9", error: "#ff4d4f" };
const ZH = { connected: "已连接", ready: "就绪", reconnecting: "重连中", logining: "登录中", disconnected: "未连接", error: "错误" };

const ctpColor = computed(() => DOT[store.ctpState] || "#d9d9d9");
const ZH_ALL = { ...ZH, connecting: "连接中…" };

async function connectCtp() {
  try {
    await store.connectCtp();
  } catch (e) {
    /* 状态经事件更新 */
  }
}
</script>

<template>
  <div class="banner">
    <slot name="actions" />
    <span class="item">
      <span class="dot" :style="{ background: ctpColor }" /> CTP(SimNow)：{{ ZH_ALL[store.ctpState] || store.ctpState }}
      <span v-if="store.ctpStep && store.ctpState !== 'ready'" class="step">{{ store.ctpStep }}…</span>
      <span v-if="waitText" class="wait" title="从本轮连接开始累计；就绪/断开清零">已等 {{ waitText }}</span>
      <span v-if="stallHint" class="step" title="SimNow 前置拥堵时登录需数分钟属正常，程序会自动重连（最多 3 次）；频繁退出重开会留会话残留更难连上">拥堵属正常·请耐心等待勿重启</span>
      <a v-if="!['ready', 'connected', 'logining'].includes(store.ctpState)" style="margin-left: 6px" @click="connectCtp">连接</a>
    </span>
    <slot name="right" />
  </div>
</template>

<style scoped>
.banner { display: flex; gap: 24px; align-items: center; padding: 2px 12px; background: #fafafa; border-bottom: 1px solid #f0f0f0; font-size: 13px; height: 32px; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
.step { color: #faad14; font-size: 12px; margin-left: 8px; }
.wait { color: #888; font-size: 12px; margin-left: 8px; }
</style>
