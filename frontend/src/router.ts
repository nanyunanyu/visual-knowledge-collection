import { createRouter, createWebHistory } from "vue-router";
import Dashboard from "./views/Dashboard.vue";
import Records from "./views/Records.vue";
import RecordDetail from "./views/RecordDetail.vue";
import Batches from "./views/Batches.vue";
import BatchDetail from "./views/BatchDetail.vue";
import Settings from "./views/Settings.vue";
import Sources from "./views/Sources.vue";

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/", component: Dashboard, meta: { title: "生产总览" } },
    { path: "/records", component: Records, meta: { title: "图文审核" } },
    { path: "/records/:id", component: RecordDetail, meta: { title: "图文审核" } },
    { path: "/quality", component: Records, props: { qualityOnly: true }, meta: { title: "质量门禁" } },
    { path: "/quality/:id", component: RecordDetail, props: { qualityOnly: true }, meta: { title: "质量门禁" } },
    { path: "/batches", component: Batches, meta: { title: "批次管理" } },
    { path: "/batches/:id", component: BatchDetail, meta: { title: "批次管理" } },
    { path: "/sources", component: Sources, meta: { title: "来源台账" } },
    { path: "/settings", component: Settings, meta: { title: "设置" } },
  ],
});
