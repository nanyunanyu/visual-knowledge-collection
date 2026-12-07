<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { RefreshRight } from "@element-plus/icons-vue";
import { api, date, statusText, statusType, visionLabels, type Data, type VisionSummary, type VisionState } from "../api";

type Detail = {
  status: string;
  archived_at: string;
  events: Data[];
  sources: Data[];
  source_total: number;
  discovery: Data | null;
  vision: VisionSummary;
  target_images: number;
  collected_images: number;
  retryable_count: number;
};
const route = useRoute();
const router = useRouter();
const batchId = computed(() => String(route.params.id || ""));
const summary = ref<Data | null>(null);
const detail = ref<Detail | null>(null);
const error = ref(""), loading = ref(false);
const taskPage = ref(1), candidatePage = ref(1), pageSize = 100;
const startingVision = ref(false), stoppingVision = ref(false), resumeOpen = ref(false), retryingSources = ref(false), revalidating = ref(false);
const sourceTable = ref(), selectedIds = ref<string[]>([]);
let restoringSelection = false, selectionEpoch = 0;
const visionStates = (Object.keys(visionLabels) as VisionState[]).filter(key => key !== "not_applicable");
const batchKind: Record<string, string> = { discovery: "自主探索", incremental: "增量采集", revalidate: "重新验证" };
const candidateLabels: Record<string, string> = { duplicate: "跳过", testing: "验证中", collecting: "采集中", succeeded: "已采集", partial: "待继续", no_images: "无新增图片", failed: "未通过", cancelled: "已取消" };
let requestId = 0, timer: number | undefined;
const vision = computed(() => detail.value?.vision || null);
const visionFailed = computed(() => (vision.value?.counts.recognition_failed || 0) + (vision.value?.counts.generation_failed || 0) + (vision.value?.counts.audit_failed || 0));
const collected = computed(() => detail.value?.collected_images ?? summary.value?.total ?? 0);
const target = computed(() => detail.value?.target_images ?? summary.value?.target_images ?? 0);
const progress = computed(() => target.value ? Math.min(100, Math.round(100 * Number(collected.value) / Number(target.value))) : 0);
const kindLabel = computed(() => batchKind[summary.value?.kind] || (summary.value?.status === "imported" ? "导入" : "手选来源"));
const isArchived = computed(() => Boolean(detail.value?.archived_at || summary.value?.archived_at));
const retryBlocked = computed(() => isArchived.value || vision.value?.job?.status === "running" || !!error.value || retryingSources.value);
const retryableCount = computed(() => detail.value?.retryable_count || 0);
const showVision = computed(() => {
  const item = vision.value;
  return Boolean(item && (Object.keys(item.counts).length || item.job || item.legacy_recheck_count));
});
const stageLabels: Record<string, string> = {
  search: "搜索", dispatch: "调度", sniff: "嗅探分析", script: "编写脚本", sandbox: "沙箱试采",
  validation: "验证", collect: "采集", complete: "完成", vision: "识别",
  adapter: "适配", adapt: "适配", retry: "重试", cancel: "取消", resume: "恢复", failed: "失败",
};
const scriptOpen = ref(false), scriptLoading = ref(false), scriptDetail = ref<Data | null>(null);
async function openScript(row: Data) {
  scriptOpen.value = true;
  scriptLoading.value = true;
  scriptDetail.value = null;
  try {
    scriptDetail.value = await api<Data>(`/sources/${encodeURIComponent(String(row.source_id))}/adapter`);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { scriptLoading.value = false; }
}
const eventFilter = ref<"all" | "alert" | "active">("all");
const showEarlierEvents = ref(false);
const eventDetailOpen = ref<Record<string, boolean>>({});
const eventPreview = 40;
const alertStatuses = new Set(["failed", "warning", "partial"]);
const activeStatuses = new Set(["running", "queued"]);
function eventAlert(status: unknown) { return alertStatuses.has(String(status)); }
function eventActive(status: unknown) { return activeStatuses.has(String(status)); }
const filteredEvents = computed(() => {
  const events = detail.value?.events || [];
  if (eventFilter.value === "alert") return events.filter(item => eventAlert(item.status));
  if (eventFilter.value === "active") return events.filter(item => eventActive(item.status));
  return events;
});
const visibleEvents = computed(() => showEarlierEvents.value ? filteredEvents.value : filteredEvents.value.slice(0, eventPreview));
const hiddenEventCount = computed(() => Math.max(0, filteredEvents.value.length - visibleEvents.value.length));
const eventCounts = computed(() => {
  const events = detail.value?.events || [];
  return { all: events.length, alert: events.filter(item => eventAlert(item.status)).length, active: events.filter(item => eventActive(item.status)).length };
});
const latestRunningId = computed(() => String((detail.value?.events || []).find(item => item.status === "running")?.id || ""));
function stageLabel(stage: unknown) { const key = String(stage || ""); return stageLabels[key] || key; }
function sourceName(item: Data) {
  const named = String(item.source_name || "").trim();
  if (named) return named;
  const match = (detail.value?.sources || []).find(row => row.source_id === item.source_id);
  return String(match?.name || "").trim();
}
function eventRail(status: unknown) { return statusType[String(status)] || "info"; }
function eventTime(value?: string) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return date(value);
  const sameDay = parsed.toDateString() === new Date().toDateString();
  return parsed.toLocaleString("zh-CN", sameDay
    ? { hour: "2-digit", minute: "2-digit", hour12: false }
    : { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
}
function detailOpen(item: Data) {
  const id = String(item.id);
  return id in eventDetailOpen.value ? eventDetailOpen.value[id] : eventAlert(item.status);
}
function toggleDetail(item: Data) {
  if (!String(item.detail || "").trim()) return;
  const id = String(item.id);
  eventDetailOpen.value = { ...eventDetailOpen.value, [id]: !detailOpen(item) };
}

function sourceHref(value: unknown) {
  const match = String(value || "").trim().match(/https?:\/\/[^\s，,、；;）)】]+/i);
  return match ? match[0].replace(/[.,，、；;。)）】]+$/g, "") : "";
}
function stop() { if (timer !== undefined) window.clearInterval(timer); timer = undefined; }
async function loadSummary() {
  const id = batchId.value;
  try {
    const rows = await api<Data[]>("/batches?archived=all");
    if (id !== batchId.value) return;
    summary.value = rows.find(item => item.id === id) || summary.value;
  } catch (e) { if (id === batchId.value && !summary.value) error.value = (e as Error).message; }
}
async function refresh() {
  const id = batchId.value;
  const request = ++requestId;
  const params = new URLSearchParams({ source_offset: String((taskPage.value - 1) * pageSize), candidate_offset: String((candidatePage.value - 1) * pageSize) });
  try {
    const result = await api<Detail>(`/batches/${encodeURIComponent(id)}/sources?${params}`);
    if (request !== requestId || id !== batchId.value) return;
    restoringSelection = true;
    detail.value = result;
    error.value = "";
    if (summary.value) Object.assign(summary.value, { status: result.status, archived_at: result.archived_at, target_images: result.target_images, collected_images: result.collected_images });
    pruneSelection();
    await restoreSelection();
  } catch (e) {
    if (request === requestId && id === batchId.value) error.value = (e as Error).message;
  } finally { if (request === requestId) loading.value = false; }
}
function start() {
  stop();
  loading.value = true;
  summary.value = null;
  detail.value = null;
  error.value = "";
  void loadSummary();
  void refresh();
  timer = window.setInterval(() => void refresh(), 2500);
}
function retryable(row: Data) { return ["failed", "partial"].includes(String(row.status)); }
function pruneSelection() {
  const known = new Map((detail.value?.sources || []).map(row => [String(row.source_id), String(row.status)]));
  selectedIds.value = selectedIds.value.filter(id => {
    const status = known.get(id);
    return status === undefined || status === "failed" || status === "partial";
  });
}
async function restoreSelection() {
  const epoch = ++selectionEpoch;
  restoringSelection = true;
  await nextTick();
  if (epoch !== selectionEpoch) return;
  const table = sourceTable.value;
  if (table && detail.value) {
    const chosen = new Set(selectedIds.value);
    for (const row of detail.value.sources) table.toggleRowSelection?.(row, chosen.has(String(row.source_id)));
  }
  await nextTick();
  if (epoch === selectionEpoch) restoringSelection = false;
}
function onSelect(rows: Data[]) {
  if (restoringSelection) return;
  const visible = new Set((detail.value?.sources || []).map(row => String(row.source_id)));
  selectedIds.value = [...selectedIds.value.filter(id => !visible.has(id)), ...rows.map(row => String(row.source_id))];
}
async function retrySources(all: boolean) {
  if (retryBlocked.value) return;
  const ids = selectedIds.value;
  const count = all ? retryableCount.value : ids.length;
  if (!count) return;
  if (all || count > 1) {
    try {
      await ElMessageBox.confirm(`将重新采集 ${count} 个失败或待继续的来源。搜索和视觉模型可能计费。`, all ? "重试全部失败/待继续" : "重试选中来源", { confirmButtonText: "开始重试", cancelButtonText: "取消" });
    } catch { return; }
  }
  if (retryBlocked.value) return;
  retryingSources.value = true;
  try {
    const result = await api<{ queued: number }>(`/batches/${encodeURIComponent(batchId.value)}/sources/retry`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(all ? { all: true } : { source_ids: ids }),
    });
    ElMessage.success(`已重新排队 ${result.queued} 个来源`);
    if (!all) selectedIds.value = selectedIds.value.filter(id => !ids.includes(id));
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { retryingSources.value = false; }
}
async function retry(row: Data) {
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/sources/${encodeURIComponent(row.source_id)}/retry`, { method: "POST" });
    ElMessage.success("已在本批次重新排队");
    selectedIds.value = selectedIds.value.filter(id => id !== String(row.source_id));
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function revalidateSource(row: Data) {
  if (revalidating.value) return;
  try {
    await ElMessageBox.confirm("将按当前页面重新验证这个来源，并由 Agent 重做采集规则。已经入库的图片会保留。模型调用可能计费。", "重新验证", { confirmButtonText: "重新验证", cancelButtonText: "取消" });
  } catch { return; }
  if (revalidating.value) return;
  revalidating.value = true;
  try {
    const result = await api<{ id: string }>(`/sources/${encodeURIComponent(String(row.source_id))}/run`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ revalidate: true }),
    });
    ElMessage.success("重新验证已排队");
    await router.push("/batches/" + result.id);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { revalidating.value = false; }
}
async function stopVision() {
  if (vision.value?.job?.status !== "running" || stoppingVision.value) return;
  stoppingVision.value = true;
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/vision/cancel`, { method: "POST" });
    ElMessage.success("已停止识别，正在处理的这一张会完成");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refresh(); stoppingVision.value = false; }
}
async function retryVision() {
  if (!vision.value?.can_retry || startingVision.value) return;
  startingVision.value = true;
  try {
    const result = await api<{ total: number }>(`/batches/${encodeURIComponent(batchId.value)}/vision/retry`, { method: "POST" });
    ElMessage.success(`已提交 ${result.total} 张图片补跑`);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refresh(); startingVision.value = false; }
}
async function recheckVision() {
  const current = vision.value;
  if (!current?.can_recheck || startingVision.value) return;
  try {
    await ElMessageBox.confirm(`对 ${current.legacy_recheck_count} 张旧批次图片重新判定相关性，并为合格图片生成解析。模型调用可能计费。`, "按新标准复核旧批次", { confirmButtonText: "开始复核", cancelButtonText: "取消" });
  } catch { return; }
  if (!vision.value?.can_recheck || startingVision.value) return;
  startingVision.value = true;
  try {
    const result = await api<{ total: number }>(`/batches/${encodeURIComponent(batchId.value)}/vision/recheck`, { method: "POST" });
    ElMessage.success(`已提交 ${result.total} 张旧批次图片复核`);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refresh(); startingVision.value = false; }
}
async function archiveBatch() {
  try {
    await ElMessageBox.confirm("归档后该批次会从当前列表中移出，记录仍可在图文审核中查看。", "归档批次", { confirmButtonText: "归档", cancelButtonText: "取消" });
  } catch { return; }
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/archive`, { method: "POST" });
    ElMessage.success("已归档批次");
    await loadSummary();
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function unarchiveBatch() {
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/unarchive`, { method: "POST" });
    ElMessage.success("已取消归档");
    await loadSummary();
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function cancelBatch() {
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/cancel`, { method: "POST" });
    ElMessage.success("已请求取消批次");
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function confirmResume(retryFailed: boolean) {
  resumeOpen.value = false;
  try {
    await api(`/batches/${encodeURIComponent(batchId.value)}/resume`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ retry_failed: retryFailed }),
    });
    ElMessage.success(retryFailed ? "已恢复，失败来源会重新尝试" : "已恢复未完成的部分");
    await refresh();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function exportBatch() {
  try {
    const res = await fetch(`/api/v1/export/${encodeURIComponent(batchId.value)}`);
    if (!res.ok) { const body = await res.json().catch(() => ({})); throw new Error(body.detail || `导出失败 (${res.status})`); }
    const blob = await res.blob(), url = URL.createObjectURL(blob), a = document.createElement("a");
    a.href = url; a.download = `dataset-${batchId.value.slice(0, 8)}.zip`; a.click(); URL.revokeObjectURL(url);
  } catch (e) { ElMessage.error((e as Error).message); }
}
watch(batchId, () => {
  taskPage.value = 1; candidatePage.value = 1; selectedIds.value = [];
  eventFilter.value = "all"; showEarlierEvents.value = false; eventDetailOpen.value = {};
  start();
}, { immediate: true });
watch(eventFilter, () => { showEarlierEvents.value = false; });
onUnmounted(() => { stop(); requestId++; });
</script>
<template>
  <div class="page-heading">
    <div>
      <button type="button" class="text-link back-link" @click="router.push('/batches')">← 返回列表</button>
      <h1>{{ summary?.name || "批次运行详情" }}</h1>
      <p>
        <el-tag v-if="detail || summary" :type="statusType[(detail?.status || summary?.status) as string] || 'info'">{{ statusText[(detail?.status || summary?.status) as string] || detail?.status || summary?.status }}</el-tag>
        <el-tag v-if="isArchived" type="info" effect="plain">已归档</el-tag>
        {{ summary?.project_name || "未分组" }} · {{ kindLabel }}
      </p>
    </div>
    <div class="detail-actions">
      <el-button @click="router.push('/records?batch_id=' + batchId)">审核记录</el-button>
      <el-button @click="exportBatch">导出</el-button>
      <el-button v-if="isArchived" @click="unarchiveBatch">取消归档</el-button>
      <el-button v-else-if="!['queued','running'].includes(detail?.status || summary?.status || '')" @click="archiveBatch">归档</el-button>
      <el-button v-if="['queued','running'].includes(detail?.status || '')" type="danger" plain @click="cancelBatch">取消批次</el-button>
      <el-button v-if="detail?.status === 'cancelled' && !isArchived" type="primary" plain @click="resumeOpen = true">恢复</el-button>
    </div>
  </div>
  <el-alert v-if="error" :title="error" type="error" :closable="false" class="detail-alert" />
  <section v-loading="loading && !detail" class="summary-grid" aria-label="批次摘要">
    <div class="summary-card"><span>已入库</span><b>{{ collected }}<small v-if="target"> / {{ target }}</small></b><el-progress v-if="target" :percentage="progress" :show-text="false" /></div>
    <div class="summary-card"><span>来源任务</span><b>{{ detail?.source_total ?? "—" }}</b></div>
    <div class="summary-card"><span>创建时间</span><b class="summary-time">{{ date(summary?.created_at) }}</b></div>
  </section>
  <template v-if="detail">
    <el-alert v-if="detail.discovery?.detail" class="detail-alert" :title="detail.discovery.detail" :type="detail.discovery.accepted_sources >= detail.discovery.target_sources && detail.status === 'completed' ? 'success' : 'warning'" :closable="false" />
    <section v-if="detail.discovery?.kind === 'discovery'" class="panel">
      <div class="section-heading">
        <div><h2>探索结果</h2><p>{{ detail.discovery.discipline || "重点学科" }}{{ detail.discovery.topic ? ` · ${detail.discovery.topic}` : "" }} · 已采集 {{ detail.discovery.accepted_sources }} / {{ detail.discovery.target_sources }} 个图库 · 已搜索 {{ detail.discovery.search_rounds }} 轮</p></div>
      </div>
      <el-table :data="detail.discovery.candidates" empty-text="等待搜索结果">
        <el-table-column label="图库入口与搜索出处" min-width="240" show-overflow-tooltip>
          <template #default="{ row }"><a :href="row.url" target="_blank" rel="noopener noreferrer">{{ row.url }}</a><br /><a :href="row.origin_url" target="_blank" rel="noopener noreferrer" class="muted">搜索出处 ↗</a></template>
        </el-table-column>
        <el-table-column label="结果" width="120"><template #default="{ row }"><el-tag effect="plain">{{ candidateLabels[row.state] || row.state }}</el-tag></template></el-table-column>
        <el-table-column prop="detail" label="说明" min-width="200" show-overflow-tooltip />
      </el-table>
      <el-pagination v-if="detail.discovery.candidate_total > pageSize" v-model:current-page="candidatePage" :page-size="pageSize" :total="detail.discovery.candidate_total" layout="total, prev, pager, next" @current-change="refresh" />
    </section>
    <section v-if="detail.source_total" class="panel">
      <div class="section-heading">
        <div><h2>来源进度</h2><p>每个来源独立记录阶段、进度和入库数量。失败和待继续的来源可以同时重试。</p></div>
        <div class="detail-actions">
          <el-button :loading="retryingSources" :disabled="retryBlocked || !selectedIds.length" @click="retrySources(false)">重试选中</el-button>
          <el-button type="primary" :icon="RefreshRight" :loading="retryingSources" :disabled="retryBlocked || !retryableCount" @click="retrySources(true)">重试全部失败/待继续<span v-if="retryableCount">（{{ retryableCount }}）</span></el-button>
        </div>
      </div>
      <el-table ref="sourceTable" :data="detail.sources" row-key="source_id" @selection-change="onSelect">
        <el-table-column type="selection" width="42" :selectable="(row: Data) => retryable(row) && vision?.job?.status !== 'running'" />
        <el-table-column label="来源" min-width="180" show-overflow-tooltip><template #default="{ row }"><a v-if="sourceHref(row.url)" class="text-link" :href="sourceHref(row.url)" target="_blank" rel="noopener noreferrer">{{ row.name }}</a><span v-else>{{ row.name }}</span></template></el-table-column>
        <el-table-column prop="stage" label="阶段" width="120" />
        <el-table-column label="状态" width="120"><template #default="{ row }"><el-tag :type="statusType[row.status] || 'info'">{{ statusText[row.status] || row.status }}</el-tag></template></el-table-column>
        <el-table-column label="进度" width="160"><template #default="{ row }"><el-progress :percentage="row.progress || 0" /></template></el-table-column>
        <el-table-column prop="collected_count" label="已入库" width="90" />
        <el-table-column prop="error" label="错误/说明" min-width="220" show-overflow-tooltip />
        <el-table-column label="操作" width="170"><template #default="{ row }"><el-button v-if="retryable(row)" link type="primary" :disabled="retryBlocked" @click="retry(row)">{{ row.status === "partial" ? "继续采集" : "重试来源" }}</el-button><el-button v-else-if="row.low_yield" link type="primary" :disabled="revalidating" @click="revalidateSource(row)">重新验证</el-button><el-button v-if="row.adapter_json" link type="info" @click="openScript(row)">查看脚本</el-button></template></el-table-column>
      </el-table>
      <el-pagination v-if="detail.source_total > pageSize" v-model:current-page="taskPage" :page-size="pageSize" :total="detail.source_total" layout="total, prev, pager, next" @current-change="refresh" />
    </section>
    <section v-if="showVision && vision" class="panel" aria-label="AI 处理">
      <div class="section-heading">
        <div><h2>AI 处理</h2><p>识别和知识点生成的结果会保留在这里。</p></div>
        <div class="detail-actions">
          <el-button v-if="vision.counts.audit_blocked" type="danger" plain @click="router.push(`/records?batch_id=${encodeURIComponent(batchId)}&audit_status=blocked`)">查看审核阻断项（{{ vision.counts.audit_blocked }}）</el-button>
          <el-button v-if="vision.legacy_recheck_count" :loading="startingVision" :disabled="!vision.can_recheck || !!error" @click="recheckVision">按新标准复核旧批次（{{ vision.legacy_recheck_count }}）</el-button>
          <el-button v-if="vision.job?.status === 'running'" type="danger" plain :loading="stoppingVision" @click="stopVision">停止识别</el-button>
          <el-button type="primary" :icon="RefreshRight" :loading="startingVision" :disabled="!vision.can_retry || !!error" @click="retryVision">一键补跑 AI</el-button>
        </div>
      </div>
      <el-alert v-if="vision.review_running" title="该批次有图片正在图文审核中批量处理" type="info" :closable="false" />
      <div class="vision-cards"><div v-for="key in visionStates" v-show="(!key.endsWith('_running') && key !== 'audit_passed') || vision.counts[key]" :key="key"><span>{{ visionLabels[key] }}</span><b>{{ vision.counts[key] || 0 }}</b></div></div>
      <div v-if="vision.job" class="vision-progress" aria-live="polite">
        <span>{{ vision.job.kind === "recheck" ? "旧批次复核" : "补跑" }}{{ vision.job.status === "running" ? "中" : vision.job.status === "completed" ? "结束" : vision.job.status === "cancelled" ? "已停止" : "中断" }}：{{ vision.job.processed }} / {{ vision.job.total }}</span>
        <el-progress :percentage="vision.job.total ? Math.floor(100 * vision.job.processed / vision.job.total) : 0" :show-text="false" :status="vision.job.status === 'failed' ? 'exception' : undefined" />
      </div>
      <el-alert v-if="vision.job?.error" :title="vision.job.error" type="error" :closable="false" />
      <el-table v-if="vision.failures.length" :data="vision.failures" max-height="280" aria-label="AI 失败记录">
        <el-table-column prop="file" label="图片" min-width="160" show-overflow-tooltip />
        <el-table-column label="失败步骤" width="110"><template #default="{ row }">{{ visionLabels[row.state as VisionState] }}</template></el-table-column>
        <el-table-column prop="error" label="失败原因" min-width="240" />
      </el-table>
      <p v-if="visionFailed > vision.failures.length" class="muted">按文件名显示前 {{ vision.failures.length }} 条，共 {{ visionFailed }} 条失败记录。</p>
    </section>
    <section v-if="detail.events.length" class="panel" aria-label="执行事件">
      <div class="section-heading event-heading">
        <div><h2>执行事件</h2><p>按时间倒序。失败和提示默认展开。</p></div>
        <div class="event-filters" role="group" aria-label="筛选执行事件">
          <button type="button" :class="{ selected: eventFilter === 'all' }" :aria-pressed="eventFilter === 'all'" @click="eventFilter = 'all'">全部 {{ eventCounts.all }}</button>
          <button type="button" :class="{ selected: eventFilter === 'alert' }" :aria-pressed="eventFilter === 'alert'" @click="eventFilter = 'alert'">异常 {{ eventCounts.alert }}</button>
          <button type="button" :class="{ selected: eventFilter === 'active' }" :aria-pressed="eventFilter === 'active'" @click="eventFilter = 'active'">进行中 {{ eventCounts.active }}</button>
        </div>
      </div>
      <p v-if="!filteredEvents.length" class="event-empty">没有符合筛选的事件。</p>
      <div v-else class="event-feed">
        <article v-for="item in visibleEvents" :key="item.id" class="event-row" :class="[`rail-${eventRail(item.status)}`, { pulse: String(item.id) === latestRunningId }]">
          <button type="button" class="event-main" :class="{ static: !String(item.detail || '').trim() }" :aria-expanded="String(item.detail || '').trim() ? detailOpen(item) : undefined" @click="toggleDetail(item)">
            <span class="event-head">
              <b v-if="stageLabel(item.stage) !== (statusText[item.status] || item.status)">{{ stageLabel(item.stage) }}</b>
              <el-tag size="small" :type="eventRail(item.status)">{{ statusText[item.status] || item.status }}</el-tag>
              <span v-if="sourceName(item)" class="event-source" :title="sourceName(item)">{{ sourceName(item) }}</span>
            </span>
            <time :datetime="item.created_at" :title="date(item.created_at)">{{ eventTime(item.created_at) }}</time>
            <span v-if="String(item.detail || '').trim()" class="event-detail" :class="{ clamped: !detailOpen(item) }">{{ item.detail }}</span>
          </button>
        </article>
      </div>
      <button v-if="hiddenEventCount" type="button" class="text-link event-more" @click="showEarlierEvents = true">展开更早的记录（{{ hiddenEventCount }}）</button>
    </section>
  </template>
  <el-dialog v-model="resumeOpen" title="恢复批次" width="min(480px, calc(100vw - 32px))" align-center>
    <p>被取消打断的搜索和来源会接着跑，已经入库的图片会保留。搜索和视觉模型可能继续计费。</p>
    <template #footer>
      <el-button @click="resumeOpen = false">取消</el-button>
      <el-button @click="confirmResume(false)">只继续未完成</el-button>
      <el-button type="primary" @click="confirmResume(true)">清除失败并重试</el-button>
    </template>
  </el-dialog>
  <el-dialog v-model="scriptOpen" title="来源采集脚本" width="min(720px, calc(100vw - 32px))">
    <div v-loading="scriptLoading">
      <template v-if="scriptDetail?.current">
        <p><b>{{ scriptDetail.source_name }}</b> · v{{ scriptDetail.current.version }} · <el-tag size="small" :type="scriptDetail.current.enabled ? 'success' : 'danger'">{{ scriptDetail.current.enabled ? '已启用' : '已停用' }}</el-tag></p>
        <p v-if="scriptDetail.current.strategy_summary" class="muted">{{ scriptDetail.current.strategy_summary }}</p>
        <pre v-if="scriptDetail.current.script_code" class="batch-script-code"><code>{{ scriptDetail.current.script_code }}</code></pre>
      </template>
      <el-empty v-else-if="!scriptLoading" description="暂无脚本记录" />
    </div>
  </el-dialog>
</template>

<style scoped>
.back-link { display: inline-block; margin-bottom: 8px; background: none; border: 0; padding: 0; cursor: pointer; }
.page-heading p { display: flex; align-items: center; gap: 8px; }
.detail-actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; }
.detail-actions .el-button + .el-button { margin-left: 0; }
.detail-alert { margin-bottom: 16px; }
.summary-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin-bottom: 16px; }
.summary-card { background: var(--el-bg-color, #fff); border: 1px solid var(--el-border-color-light, #e5edf6); border-radius: 11px; padding: 16px 18px; }
.summary-card span { display: block; color: #8b9caf; font-size: 12px; }
.summary-card b { display: block; margin-top: 6px; font-size: 26px; font-weight: 600; letter-spacing: -.4px; color: var(--el-text-color-primary, #2d4a65); }
.summary-card small { font-size: 14px; color: #8b9caf; font-weight: 500; }
.summary-time { font-size: 16px !important; font-weight: 550 !important; }
.panel .el-pagination { margin-top: 12px; }
.vision-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(108px, 1fr)); gap: 10px; margin: 4px 0 16px; }
.vision-cards div { border: 1px solid var(--el-border-color-light); border-radius: 8px; padding: 10px 12px; }
.vision-cards span { display: block; color: var(--el-text-color-secondary); font-size: 12px; }
.vision-cards b { display: block; margin-top: 4px; font-size: 20px; font-variant-numeric: tabular-nums; }
.vision-progress { display: grid; gap: 8px; margin-bottom: 12px; }
.event-heading { align-items: flex-start; flex-wrap: wrap; }
.event-filters { display: flex; flex-wrap: wrap; gap: 6px; }
.event-filters button { border: 1px solid #e1eaf3; background: #fff; color: #526b80; border-radius: 999px; padding: 3px 10px; font-size: 12px; cursor: pointer; }
.event-filters button.selected { background: #edf6ff; border-color: #c6dff8; color: #398be0; }
.event-feed { max-height: 520px; overflow: auto; }
.event-empty { margin: 0; font-size: 12px; color: #8397ab; }
.event-row { border-left: 3px solid #c9d4de; }
.event-row + .event-row { border-top: 1px solid #f0f4f8; }
.event-row.rail-success { border-left-color: #40a583; }
.event-row.rail-danger { border-left-color: #d66b72; }
.event-row.rail-warning { border-left-color: #e6a23c; }
.event-row.rail-primary { border-left-color: #438fe1; }
.event-main { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 12px; row-gap: 2px; width: 100%; padding: 11px 2px 11px 12px; border: 0; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.event-main.static { cursor: default; }
.event-head { display: flex; align-items: center; gap: 8px; min-width: 0; }
.event-head b { flex-shrink: 0; font-size: 13px; font-weight: 600; color: #203950; }
.event-source { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #8397ab; font-size: 12px; }
.event-main time { padding-top: 2px; font-size: 11px; color: #94a5b6; font-variant-numeric: tabular-nums; white-space: nowrap; }
.event-detail { display: block; grid-column: 1 / -1; margin: 2px 0 0; font-size: 12px; line-height: 1.7; color: #526b80; word-break: break-word; }
.event-detail.clamped { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.event-more { margin-top: 12px; background: none; border: 0; padding: 0; cursor: pointer; }
.event-row.pulse { animation: event-pulse 1.6s ease-in-out infinite; }
.batch-script-code { margin: 8px 0 0; padding: 12px; max-height: 360px; overflow: auto; border-radius: 6px; background: #101824; color: #e4edf7; font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
@keyframes event-pulse { 0%, 100% { border-left-color: #438fe1; } 50% { border-left-color: #c6dff8; } }
@keyframes event-pulse-dark { 0%, 100% { border-left-color: #77b7f5; } 50% { border-left-color: #426b92; } }
@media (prefers-reduced-motion: reduce) { .event-row.pulse { animation: none; } }
html.dark .event-filters button { background: #182738; border-color: #34485e; color: #a9bfd3; }
html.dark .event-filters button.selected { background: #1a3046; border-color: #426b92; color: #9bcfff; }
html.dark .event-row + .event-row { border-top-color: #30465c; }
html.dark .event-row.rail-success { border-left-color: #61bc9b; }
html.dark .event-row.rail-danger { border-left-color: #ed8990; }
html.dark .event-row.rail-warning { border-left-color: #e0b15a; }
html.dark .event-row.rail-primary { border-left-color: #77b7f5; }
html.dark .event-row.rail-info { border-left-color: #4d6478; }
html.dark .event-head b { color: #d7e6f5; }
html.dark .event-detail { color: #a9bfd3; }
html.dark .event-row.pulse { animation-name: event-pulse-dark; }
@media (max-width: 800px) { .summary-grid { grid-template-columns: 1fr; } }
</style>
