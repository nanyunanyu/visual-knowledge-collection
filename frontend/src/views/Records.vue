<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox, type TableInstance } from "element-plus";
import { MagicStick, Checked } from "@element-plus/icons-vue";
import { api, auditLabels, auditTagType, statusText, statusType, visionLabels, type AuditStatus, type Data, type ReviewVisionJob, type VisionState } from "../api";
const props = defineProps<{ qualityOnly?: boolean }>();
const route = useRoute();
const router = useRouter();
const data = ref<{items: Data[]; total: number; vision_eligible: number; audit_eligible: number}>({ items: [], total: 0, vision_eligible: 0, audit_eligible: 0 });
const loading = ref(false), q = ref(String(route.query.q || "")), status = ref(String(route.query.status || "")), visionFilter = ref(String(route.query.vision_state || "")), auditFilter = ref(String(route.query.audit_status || "")), page = ref(1), pageSize = 50;
const batchId = ref(String(route.query.batch_id || ""));
const discipline = ref(String(route.query.discipline || ""));
const subfield = ref(String(route.query.subfield || ""));
const batches = ref<Data[]>([]);
const categories = ref<Record<string, string[]>>({});
const categoryOptions = computed(() => {
  const names = Object.keys(categories.value);
  return names.includes("待分类") ? names : [...names, "待分类"];
});
const subjectOptions = computed(() => {
  if (discipline.value && categories.value[discipline.value]) return [...categories.value[discipline.value]];
  if (discipline.value === "待分类") return ["待分类"];
  const subjects = [...new Set(Object.values(categories.value).flat())];
  return subjects.includes("待分类") ? subjects : [...subjects, "待分类"];
});
const table = ref<TableInstance>(), selected = ref<Data[]>([]), submitting = ref(false);
const job = ref<ReviewVisionJob | null>(null), jobError = ref(""), stopping = ref(false);
const jobRunning = computed(() => job.value?.status === "running");
let listRequest = 0, jobRequest = 0, timer: number | undefined;
const listPath = computed(() => props.qualityOnly ? "/quality" : "/records");
const filters = computed(() => ({ batch_id: batchId.value || "", status: status.value || "", q: q.value.trim(),
  discipline: discipline.value || "", subfield: subfield.value || "",
  quality: props.qualityOnly ? "review" : "", vision_state: props.qualityOnly ? "" : (visionFilter.value || ""),
  audit_status: props.qualityOnly ? "" : (auditFilter.value || "") }));
const query = computed(() => `/records?${new URLSearchParams({ ...filters.value, limit: String(pageSize), offset: String((page.value - 1) * pageSize) })}`);
function listQuery() {
  const query: Record<string, string> = {};
  if (batchId.value) query.batch_id = batchId.value;
  if (status.value) query.status = status.value;
  if (q.value.trim()) query.q = q.value.trim();
  if (discipline.value) query.discipline = discipline.value;
  if (subfield.value) query.subfield = subfield.value;
  if (!props.qualityOnly && visionFilter.value) query.vision_state = visionFilter.value;
  if (!props.qualityOnly && auditFilter.value) query.audit_status = auditFilter.value;
  return query;
}
function batchLabel(batch: Data) {
  const name = batch.project_name && batch.project_name !== "未分组" ? `${batch.project_name} · ${batch.name}` : batch.name;
  return batch.archived_at ? `已归档 · ${name}` : name;
}
async function load(background = false) {
  const request = ++listRequest;
  if (!background) loading.value = true;
  try {
    const result = await api<typeof data.value>(query.value);
    if (request !== listRequest) return;
    const lastPage = Math.max(1, Math.ceil(result.total / pageSize));
    if (page.value > lastPage) { page.value = lastPage; return; }
    data.value = result;
  } catch (e) {
    if (request === listRequest && !background) {
      data.value = { items: [], total: 0, vision_eligible: 0, audit_eligible: 0 };
      ElMessage.error((e as Error).message);
    }
  } finally { if (request === listRequest) loading.value = false; }
}
function clearSelection() { table.value?.clearSelection(); selected.value = []; }
function canSelect(row: Data) { return Boolean(row.vision_batch_eligible || row.audit_batch_eligible) && !jobRunning.value && !submitting.value; }
const selectedVisionIds = computed(() => selected.value.filter(row => row.vision_batch_eligible).map(row => row.id as string));
const selectedAuditIds = computed(() => selected.value.filter(row => row.audit_batch_eligible).map(row => row.id as string));
async function refreshJob() {
  const request = ++jobRequest;
  try {
    const result = await api<{job: ReviewVisionJob | null}>("/records/vision/job");
    if (request !== jobRequest) return;
    const changed = result.job?.id !== job.value?.id || result.job?.status !== job.value?.status || result.job?.processed !== job.value?.processed;
    job.value = result.job;
    jobError.value = "";
    if (changed) {
      clearSelection();
      void load(true);
    }
  } catch (e) { if (request === jobRequest) jobError.value = (e as Error).message; }
}
async function submitVision(all: boolean, mode: "generate" | "audit" = "generate") {
  if (jobRunning.value || submitting.value || loading.value || jobError.value) return;
  const ids = mode === "audit" ? selectedAuditIds.value : selectedVisionIds.value;
  const count = all ? (mode === "audit" ? data.value.audit_eligible : data.value.vision_eligible) : ids.length;
  if (!count) return;
  const payload = all ? { filters: { ...filters.value }, max_count: count, mode } : { record_ids: ids, mode };
  const title = mode === "audit" ? "批量模型审核" : "批量识图并生成";
  const noun = mode === "audit" ? "审核" : "识图与生成";
  submitting.value = true;
  try {
    try {
      await ElMessageBox.confirm(`${all ? "当前筛选结果中" : "已勾选"}最多 ${count} 条记录将提交给模型进行${noun}，可能产生模型费用。`,
        title, { type: "warning", confirmButtonText: "开始处理", cancelButtonText: "取消" });
    } catch { return; }
    const result = await api<{ id: string; kind?: "generate" | "audit"; total: number; skipped: number }>("/records/vision/jobs", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    ElMessage.success(`已提交 ${result.total} 条记录${result.skipped ? `，跳过 ${result.skipped} 条` : ""}`);
    job.value = { id: result.id, kind: mode, status: "running", total: result.total, processed: 0, generated: 0, unrelated: 0, uncertain: 0, audit_passed: 0, audit_blocked: 0, failed: 0, skipped: 0, error: "" };
    clearSelection();
    void load(true);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { void refreshJob(); submitting.value = false; }
}
async function stopVision() {
  if (!jobRunning.value || stopping.value) return;
  stopping.value = true;
  try {
    await api("/records/vision/job/cancel", { method: "POST" });
    ElMessage.success("已停止识别，正在处理的这一张会完成");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { stopping.value = false; void refreshJob(); }
}
function open(row: Data) {
  router.push({ path: `${listPath.value}/${encodeURIComponent(row.id)}`, query: listQuery() });
}
watch([discipline, categories], () => {
  if (!Object.keys(categories.value).length || !subfield.value) return;
  if (!subjectOptions.value.includes(subfield.value)) subfield.value = "";
});
watch([batchId, status, q, visionFilter, auditFilter, discipline, subfield], () => {
  if (route.path !== listPath.value) return;
  if (typeof batchId.value !== "string") { batchId.value = ""; return; }
  const next = listQuery();
  const same = (["batch_id", "status", "q", "vision_state", "audit_status", "discipline", "subfield"] as const)
    .every(key => String(route.query[key] || "") === (next[key] || ""));
  if (!same) router.replace({ path: listPath.value, query: next });
});
watch(() => route.query, () => {
  if (route.path !== listPath.value) return;
  const nextBatch = String(route.query.batch_id || "");
  const nextStatus = String(route.query.status || "");
  const nextVision = String(route.query.vision_state || "");
  const nextAudit = String(route.query.audit_status || "");
  const nextQ = String(route.query.q || "");
  const nextDiscipline = String(route.query.discipline || "");
  const nextSubfield = String(route.query.subfield || "");
  if (batchId.value !== nextBatch) batchId.value = nextBatch;
  if (status.value !== nextStatus) status.value = nextStatus;
  if (visionFilter.value !== nextVision) visionFilter.value = nextVision;
  if (auditFilter.value !== nextAudit) auditFilter.value = nextAudit;
  if (q.value.trim() !== nextQ) q.value = nextQ;
  if (discipline.value !== nextDiscipline) discipline.value = nextDiscipline;
  if (subfield.value !== nextSubfield) subfield.value = nextSubfield;
});
watch(filters, () => { page.value = 1; }, { flush: "sync" });
watch(query, () => { clearSelection(); void load(); }, { immediate: true });
function syncPolling() {
  if (timer !== undefined) window.clearInterval(timer);
  if (!props.qualityOnly) {
    void refreshJob();
    timer = window.setInterval(refreshJob, 2500);
  }
}
onMounted(async () => {
  try { batches.value = await api<Data[]>("/batches?archived=all"); }
  catch (e) { ElMessage.error((e as Error).message); }
  try {
    const discovery = await api<{ categories?: Record<string, string[]> }>("/settings/discovery");
    if (discovery.categories) categories.value = discovery.categories;
  } catch (e) { ElMessage.error((e as Error).message); }
  const saved = sessionStorage.getItem("workbench.record-vision");
  if (!saved) return;
  try {
    const task = JSON.parse(saved) as { recordId?: string };
    if (task.recordId) router.replace({ path: `${listPath.value}/${encodeURIComponent(task.recordId)}`, query: listQuery() });
  } catch { sessionStorage.removeItem("workbench.record-vision"); }
});
onMounted(syncPolling);
watch(() => props.qualityOnly, syncPolling);
onUnmounted(() => { if (timer !== undefined) window.clearInterval(timer); ++listRequest; ++jobRequest; });
</script>
<template>
  <div class="page-heading"><div><h1>{{ qualityOnly ? "质量门禁" : "图文审核" }}</h1><p>核对单一知识点是否由图像证据支撑。来源许可和署名可以留空。</p></div><el-tag effect="plain">{{ data.total || 0 }} 条记录</el-tag></div>
  <section class="panel records-panel">
    <div class="toolbar records-toolbar">
      <el-select v-model="batchId" filterable clearable placeholder="全部批次的审核记录" aria-label="批次审核记录" class="records-batch">
        <el-option v-for="batch in batches" :key="batch.id" :label="batchLabel(batch)" :value="batch.id" />
      </el-select>
      <el-select v-model="discipline" filterable clearable placeholder="全部大类" aria-label="学科大类" class="records-filter">
        <el-option v-for="name in categoryOptions" :key="name" :label="name" :value="name" />
      </el-select>
      <el-select v-model="subfield" filterable clearable placeholder="全部学科" aria-label="学科" class="records-filter">
        <el-option v-for="name in subjectOptions" :key="name" :label="name" :value="name" />
      </el-select>
      <el-input v-model="q" clearable aria-label="搜索记录" placeholder="搜索知识点、说明或文件名" class="records-search"/>
      <el-select v-model="status" clearable placeholder="全部审核状态" aria-label="审核状态" class="records-filter"><el-option label="待复核" value="pending"/><el-option label="已通过" value="approved"/><el-option label="已拒绝" value="rejected"/></el-select>
      <el-select v-if="!qualityOnly" v-model="visionFilter" clearable placeholder="全部 AI 状态" aria-label="AI 处理状态" class="records-filter">
        <el-option label="待处理或失败" value="retryable"/>
        <el-option label="所有 AI 失败" value="failed"/>
        <el-option v-for="(label, key) in visionLabels" :key="key" :label="label" :value="key"/>
      </el-select>
      <el-select v-if="!qualityOnly" v-model="auditFilter" clearable placeholder="全部模型审核" aria-label="模型审核状态" class="records-filter">
        <el-option v-for="(label, key) in auditLabels" :key="key" :label="label" :value="key"/>
      </el-select>
    </div>
    <div v-if="!qualityOnly" class="records-bulk">
      <el-button type="primary" :icon="MagicStick" :disabled="!selectedVisionIds.length || loading || jobRunning || !!jobError" :loading="submitting" @click="submitVision(false, 'generate')">处理勾选 ({{ selectedVisionIds.length }})</el-button>
      <el-button :disabled="!data.vision_eligible || loading || jobRunning || submitting || !!jobError" @click="submitVision(true, 'generate')">处理全部筛选结果 ({{ data.vision_eligible }})</el-button>
      <el-button type="success" plain :icon="Checked" :disabled="!selectedAuditIds.length || loading || jobRunning || !!jobError" :loading="submitting" @click="submitVision(false, 'audit')">模型审核勾选 ({{ selectedAuditIds.length }})</el-button>
      <el-button :disabled="!data.audit_eligible || loading || jobRunning || submitting || !!jobError" @click="submitVision(true, 'audit')">模型审核全部筛选 ({{ data.audit_eligible || 0 }})</el-button>
    </div>
    <el-alert v-if="!qualityOnly && jobError" title="暂时无法获取 AI 批量任务状态" type="warning" :closable="false" />
    <section v-if="!qualityOnly && job" class="records-job" aria-label="批量 AI 进度" aria-live="polite">
      <div class="records-job-summary"><b>{{ job.kind === 'audit' ? (jobRunning ? '批量模型审核中' : job.status === 'failed' ? '批量模型审核已中断' : job.status === 'cancelled' ? '模型审核已停止' : '批量模型审核已结束') : (jobRunning ? '批量 AI 处理中' : job.status === 'failed' ? '批量 AI 已中断' : job.status === 'cancelled' ? '识别已停止' : '批量 AI 已结束') }}</b><span>{{ job.processed }} / {{ job.total }}</span>
        <el-button v-if="jobRunning" type="danger" plain :loading="stopping" @click="stopVision">停止处理</el-button>
        <span v-if="job.kind === 'audit'" class="muted">审核通过 {{ job.audit_passed || 0 }} · 有阻断项 {{ job.audit_blocked || 0 }} · 失败 {{ job.failed }} · 跳过 {{ job.skipped }}</span>
        <span v-else class="muted">已生成 {{ job.generated }} · 有阻断项 {{ job.audit_blocked || 0 }} · 不相关 {{ job.unrelated }} · 不确定 {{ job.uncertain }} · 失败 {{ job.failed }} · 跳过 {{ job.skipped }}</span>
        <el-button v-if="job.audit_blocked" link type="danger" @click="auditFilter = 'blocked'">查看阻断项</el-button>
        <el-button v-if="job.failed" link type="primary" @click="visionFilter = 'failed'">查看失败</el-button>
      </div>
      <el-progress :percentage="Math.floor(100 * job.processed / job.total)" :show-text="false" :status="job.status === 'failed' ? 'exception' : undefined"/>
      <el-alert v-if="job.error" :title="job.error" type="error" :closable="false" />
    </section>
    <div class="records-table-wrap">
      <el-table ref="table" v-loading="loading" :data="data.items" row-key="id" height="100%" scrollbar-always-on class="clickable" @row-click="open" @selection-change="selected = $event">
        <el-table-column v-if="!qualityOnly" type="selection" width="46" :selectable="canSelect" />
        <el-table-column prop="id" label="ID" width="130" show-overflow-tooltip/>
        <el-table-column label="图片" width="110"><template #default="{ row }"><img class="table-thumb" :src="`/api/v1/images/${encodeURIComponent(row.id)}`" :alt="row.file" loading="lazy"/></template></el-table-column>
        <el-table-column prop="discipline" label="大类" min-width="120"/><el-table-column prop="subfield" label="学科" min-width="100"/>
        <el-table-column prop="image_type" label="图像类型" min-width="110"/><el-table-column prop="knowledge_point" label="知识点" min-width="230" show-overflow-tooltip/>
        <el-table-column label="图片检查" width="106"><template #default="{ row }"><el-tag :type="statusType[row.quality]">{{ statusText[row.quality] || row.quality }}</el-tag></template></el-table-column>
        <el-table-column label="AI 处理" width="106"><template #default="{ row }">
          <el-tooltip :disabled="!row.vision_error && !row.vision_note" :content="row.vision_error || row.vision_note" placement="top">
            <span :class="{ 'vision-error-text': row.vision_state?.endsWith('_failed') }">{{ row.vision_state === 'not_applicable' ? '—' : visionLabels[row.vision_state as VisionState] }}</span>
          </el-tooltip>
        </template></el-table-column>
        <el-table-column v-if="!qualityOnly" label="模型审核" width="106"><template #default="{ row }">
          <el-tooltip :disabled="!row.audit_summary && !row.vision_error" :content="row.audit_summary || row.vision_error" placement="top">
            <el-tag v-if="row.audit_status && row.audit_status !== 'pending'" :type="auditTagType[row.audit_status as AuditStatus] || 'info'">{{ auditLabels[row.audit_status as AuditStatus] || row.audit_status }}</el-tag>
            <span v-else class="muted">{{ row.knowledge_point === '待生成' ? '—' : auditLabels.pending }}</span>
          </el-tooltip>
        </template></el-table-column>
        <el-table-column label="复核状态" width="106"><template #default="{ row }"><el-tag :type="statusType[row.status]">{{ statusText[row.status] || row.status }}</el-tag></template></el-table-column>
        <template #empty><el-empty description="没有符合条件的记录" /></template>
      </el-table>
    </div>
    <el-pagination v-if="data.total > pageSize" v-model:current-page="page" :page-size="pageSize" :total="data.total" :pager-count="5" layout="prev, pager, next" class="records-pagination"/>
  </section>
</template>

<style scoped>
.records-panel { display: flex; flex-direction: column; flex: 1; min-height: 0; margin-bottom: 0; padding-bottom: 14px; }
.records-toolbar { flex-shrink: 0; }
.records-batch { width: min(280px, 100%); }
.records-search { width: min(320px, 100%); }
.records-filter { width: min(166px, 100%); }
.records-bulk, .records-job-summary { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
.records-bulk { margin-bottom: 12px; }
.records-bulk .el-button + .el-button { margin-left: 0; }
.records-job { border-top: 1px solid var(--el-border-color-light); padding-top: 10px; margin-bottom: 12px; }
.records-job-summary { margin-bottom: 8px; font-size: 13px; }
.records-job .el-alert { margin-top: 8px; }
.vision-error-text { color: var(--el-color-danger); }
.records-pagination { justify-content: flex-end; padding-top: 10px; }
.records-table-wrap { flex: 1; min-height: 0; width: 100%; }
</style>
