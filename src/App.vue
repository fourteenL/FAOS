<script setup>
import { nextTick, onMounted, ref, watch } from "vue";
import { message, Modal, notification } from "ant-design-vue";
import { holdTxt, useAppStore } from "./stores/app.js";
import StatusBanner from "./components/StatusBanner.vue";
import MarketTable from "./components/MarketTable.vue";
import StrategyAdmin from "./components/StrategyAdmin.vue";
import SubscriptionDrawer from "./components/SubscriptionDrawer.vue";
import TriggerList from "./components/TriggerList.vue";
import AccountPositions from "./components/AccountPositions.vue";
import NoticeBell from "./components/NoticeBell.vue";
import SplitLayout from "./components/SplitLayout.vue";
import OrderPanel from "./components/OrderPanel.vue";
import SettingsDrawer from "./components/SettingsDrawer.vue";
import Login from "./components/Login.vue";
import ProductFilter from "./components/ProductFilter.vue";
import { applyAppTitle } from "./utils/app_title.js";
import { setLoginWindowSize, setMainWindowSize } from "./utils/window_size.js";

const store = useAppStore();
const settingsDrawer = ref(null);
const loggedIn = ref(false);
const subscriptionDrawer = ref(null);
const triggerList = ref(null);

// 登录→主界面过渡动画（2026-10-25）：登录页上下向中间收起 → 主界面由中间向上下展开
const phase = ref("login");  // login | collapsing | expanding | main

async function onLoggedIn() {
  phase.value = "collapsing";            // 登录页收起（380ms）
  await new Promise((r) => setTimeout(r, 390));
  loggedIn.value = true;                 // 切主界面
  setMainWindowSize();                   // 窗口放大（与展开动画并行）
  await nextTick();
  phase.value = "expanding";             // 主界面展开（420ms）
  await new Promise((r) => setTimeout(r, 430));
  phase.value = "main";
}

function openSettings() {
  settingsDrawer.value?.open();
}

function openSubscription() {
  subscriptionDrawer.value?.open();
}

function openTriggerList() {
  triggerList.value?.open();
}

async function doStopAll() {
  try {
    await store.stopAll();
  } catch (e) {
    /* 结果经通知推送 */
  }
}

// 登录中关闭窗口二次确认（2026-11-09 用户需求）：11-09 实证用户在 SimNow 拥堵期
// 1~2 分钟没连上就退出重开，越退越难连（会话残留）。拦截关闭请求弹确认——
// 注册 onCloseRequested 后默认行为=handler 未 preventDefault 则自动 destroy
// （Tauri 2 JS API 语义），故不拦截时直接 return 即正常关闭
let windowDestroying = false;
async function interceptCloseWhileLoggingIn() {
  try {
    const { getCurrentWindow } = await import("@tauri-apps/api/window");
    await getCurrentWindow().onCloseRequested(async (event) => {
      if (windowDestroying) return;
      const IN_PROGRESS = ["connected", "logining", "reconnecting"];
      if (!IN_PROGRESS.includes(store.ctpState)) return; // 非登录中：正常关闭
      event.preventDefault();
      const s = store.ctpWaitStart ? Math.floor((Date.now() - store.ctpWaitStart) / 1000) : 0;
      const waited = s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
      Modal.confirm({
        title: `正在登录柜台（已等待 ${waited}）`,
        content: "SimNow 前置拥堵时登录需数分钟，属正常现象，程序会自动重连（最多 3 次）。"
          + "频繁退出重开会留下会话残留，会越退越难连上——建议耐心等待。确定仍要退出吗？",
        okText: "仍要退出",
        cancelText: "继续等待",
        onOk: async () => {
          windowDestroying = true;
          try { await getCurrentWindow().destroy(); } catch (e) { /* 关闭失败忽略 */ }
        },
      });
    });
  } catch (e) { /* 拦截注册失败（非 tauri 环境）不影响关闭 */ }
}

onMounted(async () => {
  applyAppTitle(); // 窗口标题带版本号（如 FAOS 差价套利 v0.1.0-beta.6）
  setLoginWindowSize(); // 登录页=小窗（登录成功切主尺寸）
  interceptCloseWhileLoggingIn();
  try {
    await store.init(); // 状态/事件绑定先行（登录页也需要连接状态）
  } catch (e) {
    message.error("后端初始化失败: " + e);
  }
  // 初始化后统一弹 notice
  import("./stores/app.js").then(() => {});
});

watch(loggedIn, (v) => { v ? setMainWindowSize() : setLoginWindowSize(); });

function watchNotices() {
  let seen = 0;
  const NOTIFY = {
    error: notification.error,
    warn: notification.warning,
    success: notification.success,
    info: notification.info,
  };
  const TITLE = { error: "错误", warn: "提示", success: "成功", info: "提示" };
  store.$subscribe(() => {
    if (store.notices.length > seen) {
      for (const n of store.notices.slice(seen)) {
        (NOTIFY[n.level] || notification.info)({
          message: TITLE[n.level] || "提示",
          description: n.msg,
        });
      }
      seen = store.notices.length;
    }
  });
}
watchNotices();

</script>

<template>
  <div v-if="!loggedIn" class="login-stage" :class="{ collapsing: phase === 'collapsing' }">
    <Login @logged-in="onLoggedIn" />
  </div>
  <a-layout v-else :class="{ expanding: phase === 'expanding' }" style="height: 100vh">
    <a-layout-header style="height: auto; padding: 0; background: #fff; color: #333">
      <StatusBanner>
        <template #actions>
          <a-popconfirm title="停止全部策略？（撤所有触发单+停所有算法，持仓保留）" @confirm="doStopAll">
            <a-button size="small" danger>全部停止</a-button>
          </a-popconfirm>
          <a-button size="small" @click="openTriggerList">触发单 ({{ store.strategies.reduce((n, s) => n + (s.triggers?.length || 0), 0) }})</a-button>
          <a-button size="small" @click="openSubscription">订阅管理</a-button>
          <AccountPositions />
          <a-button size="small" @click="openSettings">设置</a-button>
        </template>
        <template #right>
          <NoticeBell />
        </template>
      </StatusBanner>
      <SettingsDrawer ref="settingsDrawer" />
      <SubscriptionDrawer ref="subscriptionDrawer" />
      <TriggerList ref="triggerList" />
    </a-layout-header>
    <a-layout-content style="height: calc(100vh - 40px)">
      <SplitLayout>
        <template #top>
          <div style="padding: 8px">
            <ProductFilter />
            <MarketTable />
          </div>
        </template>
        <template #bottom>
          <div class="left-pane">
            <div class="pane-title">策略管理<template v-if="store.selected"><span class="title-sub">#{{ store.selected.id }} {{ store.selected.pair }} {{ holdTxt(store.selected) }}</span></template></div>
            <div class="pane-scroll">
              <StrategyAdmin />
            </div>
          </div>
          <div class="right-pane">
            <template v-if="store.selected">
              <div class="pane-title">策略 #{{ store.selected.id }} {{ store.selected.pair }}</div>
              <div class="pane-scroll">
                <OrderPanel />
              </div>
            </template>
            <div v-else style="padding: 16px; color: #999">点击上方表格或左侧策略选择一个策略</div>
          </div>
        </template>
      </SplitLayout>
    </a-layout-content>
  </a-layout>
</template>

<style>
body { margin: 0; font-family: "Microsoft YaHei", sans-serif; }
/* 登录→主界面过渡（2026-10-25）：收起=上下向中间塌陷，展开=由中线向上下撑开 */
.login-stage { height: 100vh; overflow: hidden; }
.login-stage.collapsing { animation: collapse-to-center .38s ease-in both; }
@keyframes collapse-to-center {
  to { transform: scaleY(0); opacity: .2; }
}
main.expanding, .ant-layout.expanding {
  animation: expand-from-center .42s cubic-bezier(.2, .7, .3, 1) both;
}
@keyframes expand-from-center {
  from { transform: scaleY(0); opacity: .3; }
  to { transform: scaleY(1); opacity: 1; }
}
.left-pane {
  flex: 0 0 46%; display: flex; flex-direction: column;
  overflow: hidden; border-right: 1px solid #f0f0f0;
}
.right-pane { flex: 1 1 auto; display: flex; flex-direction: column; overflow: hidden; }
/* 标题固定（2026-11-07 二改）：flex 分层——标题脱离滚动流（sticky 在临界滚动位
   子像素振荡抖动，11-07 用户实证），只有内容区独立滚动 */
.pane-title {
  font-weight: 600; padding: 8px; background: #fafafa;
  border-bottom: 1px solid #f0f0f0; flex: 0 0 auto;
}
.title-sub { font-weight: 400; font-size: 12px; color: #666; margin-left: 8px; }
.pane-scroll { flex: 1 1 auto; overflow: auto; min-height: 0; }
</style>
