<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import { ArrowRight, Picture, Files, Warning, CircleCheck } from "@element-plus/icons-vue";
import { api, date, statusText, statusType, type Data } from "../api";
import { ElMessage } from "element-plus";
const router = useRouter();
const data = ref<Data | null>(null), loading = ref(false);
const metrics = computed(() => [
  { label: "图文记录", value: data.value?.records ?? 0, unit: "条", icon: Picture },
  { label: "待复核", value: data.value?.statuses?.pending ?? 0, unit: "条", icon: Warning },
  { label: "已通过", value: data.value?.statuses?.approved ?? 0, unit: "条", icon: CircleCheck },
  { label: "学科覆盖", value: data.value?.disciplines ?? 0, unit: "类", icon: Files },
]);
async function load() { loading.value = true; try { data.value = await api("/dashboard"); } catch (e) { ElMessage.error((e as Error).message); } finally { loading.value = false; } }
onMounted(load);
</script>
<template>
  <div class="page-heading"><h1>生产总览</h1><el-button type="primary" @click="router.push('/batches?create=1')">＋ 新建采集批次</el-button></div>
  <section class="panel overview-metrics" aria-label="生产统计">
    <dl class="metrics-list">
      <div v-for="metric in metrics" :key="metric.label" class="metric">
        <dt><el-icon><component :is="metric.icon" /></el-icon>{{ metric.label }}</dt>
        <dd>{{ metric.value }}<span>{{ metric.unit }}</span></dd>
      </div>
    </dl>
  </section>
  <section class="panel pipeline-panel"><div class="section-heading"><div><h2>采集与质量流程</h2><p>每个来源任务独立记录适配、采集、标注和复核结果。</p></div><el-tag effect="plain">5 个环节</el-tag></div><div class="pipeline"><div v-for="(step, i) in ['探索来源','试采与适配','图片质检','知识点生成','人工复核与导出']" :key="step" class="pipeline-step"><span class="step-num">{{ String(i + 1).padStart(2, '0') }}</span><b>{{ step }}</b><small>{{ i === 2 ? `${data?.quality_review ?? 0} 条需确认` : i === 4 ? `${data?.statuses?.approved ?? 0} 条通过` : '可追溯' }}</small></div><el-icon class="step-arrow"><ArrowRight /></el-icon></div></section>
  <div class="dashboard-lower"><section class="panel"><div class="section-heading"><div><h2>最近批次</h2><p>查看来源采集与数据审核进度。</p></div><router-link class="text-link" to="/batches">全部批次 →</router-link></div><el-table v-loading="loading" :data="data?.recent || []" @row-click="(row: Data) => router.push('/batches/' + row.id)" class="clickable"><el-table-column prop="name" label="批次名称" min-width="180"/><el-table-column prop="source_name" label="来源/导入文件" min-width="180" show-overflow-tooltip/><el-table-column label="状态" width="120"><template #default="{ row }"><el-tag :type="statusType[row.status]||'info'">{{ statusText[row.status] || row.status }}</el-tag></template></el-table-column><el-table-column label="创建时间" min-width="170"><template #default="{ row }">{{ date(row.created_at) }}</template></el-table-column></el-table><el-empty v-if="!loading && !data?.recent?.length" description="还没有生产批次，新建批次即可探索图库" /></section><aside class="panel quality-note"><span class="eyebrow">QUALITY BY DESIGN</span><h2>图片说得清，知识才可信。</h2><ul><li><b>{{ data?.quality_review ?? 0 }}</b><span>图像质量待确认</span></li><li><b>{{ data?.missing_license ?? 0 }}</b><span>许可信息待补全</span></li><li><b>{{ data?.statuses?.approved ?? 0 }}</b><span>已审核通过</span></li><li><b>{{ data?.model_calls ?? 0 }}</b><span>视觉模型调用</span></li><li><b>{{ data?.model_tokens ?? 0 }}</b><span>累计模型 token</span></li></ul><p class="muted">只有审核通过且许可已核验的记录能进入正式导出。</p></aside></div>
</template>

<style scoped>
.overview-metrics { padding: 16px 0; }
.metrics-list { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 0; }
.metric { min-width: 0; padding: 0 24px; }
.metric + .metric { border-left: 1px solid var(--el-border-color-light, #e5edf6); }
.metric dt { display: flex; align-items: center; gap: 7px; color: var(--el-text-color-secondary, #8b9caf); font-size: 12px; line-height: 18px; }
.metric dt .el-icon { color: var(--el-color-primary, #438fe1); font-size: 14px; }
.metric dd { margin: 5px 0 0; color: var(--el-text-color-primary, #2d4a65); font-size: 26px; font-weight: 600; line-height: 30px; }
.metric dd span { margin-left: 6px; color: var(--el-text-color-secondary, #8b9caf); font-size: 11px; font-weight: 400; }
@media (max-width: 600px) {
  .overview-metrics { padding: 0; }
  .metrics-list { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .metric { padding: 12px 16px; }
  .metric:nth-child(3) { border-left: 0; }
  .metric:nth-child(n + 3) { border-top: 1px solid var(--el-border-color-light, #e5edf6); }
  .metric dd { font-size: 24px; line-height: 28px; }
}

.pipeline-panel { padding: 16px 20px; }
.pipeline-panel .section-heading { margin-bottom: 12px; }
.pipeline-panel .pipeline { padding: 0; gap: 16px; }
.pipeline-panel .pipeline-step {
  display: grid;
  grid-template-columns: 26px max-content;
  grid-template-rows: auto auto;
  justify-content: center;
  align-items: center;
  column-gap: 8px;
  row-gap: 3px;
  text-align: left;
  min-width: max-content;
}
.pipeline-panel .step-num {
  grid-row: 1 / 3;
  width: 26px;
  height: 26px;
  margin: 0;
  border-radius: 7px;
}
.pipeline-panel .pipeline-step b { font-size: 11px; line-height: 16px; }
.pipeline-panel .pipeline-step small { margin: 0; font-size: 10px; line-height: 14px; }
@media (max-width: 800px) {
  .pipeline-panel { padding: 14px 16px; }
  .pipeline-panel .pipeline { padding-bottom: 4px; }
}
</style>
