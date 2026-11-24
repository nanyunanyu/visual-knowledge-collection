<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { ElMessage, ElMessageBox, type TableInstance } from "element-plus";
import { MagicStick } from "@element-plus/icons-vue";
import { api, JobFailed, waitForJob, statusText, statusType, visionLabels, type Annotation, type Data, type ReviewVisionJob, type VisionResult, type VisionState } from "../api";
const props = defineProps<{ qualityOnly?: boolean }>();
const route = useRoute();
const data = ref<{items: Data[]; total: number; vision_eligible: number}>({ items: [], total: 0, vision_eligible: 0 });
const loading = ref(false), q = ref(""), status = ref(""), visionFilter = ref(""), page = ref(1), pageSize = 50;
const table = ref<TableInstance>(), selected = ref<Data[]>([]), submitting = ref(false);
const job = ref<ReviewVisionJob | null>(null), jobError = ref(""), stopping = ref(false);
const jobRunning = computed(() => job.value?.status === "running");
let listRequest = 0, jobRequest = 0, timer: number | undefined;
const detailOpen = ref(false), saving = ref(false), generating = ref(false), record = ref<Data | null>(null);
const suggestion = ref<Annotation | null>(null);
const form = reactive({ discipline: "", subfield: "", image_type: "", knowledge_point: "", description: "" });
const license = reactive({ source_url: "", source_name: "", license: "", attribution: "", usage_scope: "internal_research", license_verified: false, reviewer: "", note: "", quality_override_confirmed: false });
const filters = computed(() => ({ batch_id: String(route.query.batch_id || ""), status: status.value, q: q.value.trim(),
  quality: props.qualityOnly ? "review" : "", vision_state: props.qualityOnly ? "" : visionFilter.value }));
const query = computed(() => `/records?${new URLSearchParams({ ...filters.value, limit: String(pageSize), offset: String((page.value - 1) * pageSize) })}`);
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
      data.value = { items: [], total: 0, vision_eligible: 0 };
      ElMessage.error((e as Error).message);
    }
  } finally { if (request === listRequest) loading.value = false; }
}
function clearSelection() { table.value?.clearSelection(); selected.value = []; }
function canSelect(row: Data) { return Boolean(row.vision_batch_eligible) && !jobRunning.value && !submitting.value; }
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
async function submitVision(all: boolean) {
  if (jobRunning.value || submitting.value || loading.value || jobError.value) return;
  const ids = selected.value.map(row => row.id as string);
  const count = all ? data.value.vision_eligible : ids.length;
  if (!count) return;
  const payload = all ? { filters: { ...filters.value }, max_count: count } : { record_ids: ids };
  submitting.value = true;
  try {
    try {
      await ElMessageBox.confirm(`${all ? '当前筛选结果中' : '已勾选'}最多 ${count} 张图片将提交给视觉模型，可能产生模型费用。`,
        "批量识图并生成", { type: "warning", confirmButtonText: "开始处理", cancelButtonText: "取消" });
    } catch { return; }
    const result = await api<{ id: string; total: number; skipped: number }>("/records/vision/jobs", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    ElMessage.success(`已提交 ${result.total} 张图片${result.skipped ? `，跳过 ${result.skipped} 张` : ''}`);
    job.value = { id: result.id, status: "running", total: result.total, processed: 0, generated: 0, unrelated: 0, uncertain: 0, failed: 0, skipped: 0, error: "" };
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
function open(row: Data) { record.value = { ...row }; suggestion.value = null; for (const key of Object.keys(form) as (keyof typeof form)[]) form[key] = row[key] || ""; for (const key of Object.keys(license) as (keyof typeof license)[]) (license as any)[key] = row[key] ?? (key === "usage_scope" ? "internal_research" : ["license_verified", "quality_override_confirmed"].includes(key) ? false : ""); detailOpen.value = true; }
async function saveText() { if (!record.value) return; saving.value = true; try { await api(`/records/${encodeURIComponent(record.value.id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(form) }); ElMessage.success("标注已保存"); await load(); } catch (e) { ElMessage.error((e as Error).message); } finally { saving.value = false; } }
async function review(next: "approved" | "rejected" | "pending") { if (!record.value) return; saving.value = true; try { await api(`/records/${encodeURIComponent(record.value.id)}/review`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...license, status: next }) }); ElMessage.success(next === "approved" ? "记录已通过审核" : next === "rejected" ? "记录已拒绝" : "记录已退回待复核"); await load(); } catch (e) { ElMessage.error((e as Error).message); } finally { saving.value = false; } }
const visionJobStorage = "workbench.record-vision";
const generationPolling = new AbortController();
async function generate(existing?: { id: string; recordId: string }) {
  if (!record.value) return;
  const current = record.value;
  const previous = { ...form };
  generating.value = true;
  try {
    const id = existing?.id || (await api<{ job_id: string }>(`/records/${encodeURIComponent(current.id)}/generate`, { method: "POST" })).job_id;
    sessionStorage.setItem(visionJobStorage, JSON.stringify({ id, recordId: current.id }));
    const result = await waitForJob<VisionResult>(id, generationPolling.signal);
    sessionStorage.removeItem(visionJobStorage);
    if (detailOpen.value && record.value === current) {
      current.vision_state = result.vision_state;
      current.vision_note = result.vision_note;
      current.vision_error = result.vision_error;
      suggestion.value = result.discarded ? null : result.suggestion;
      if (result.applied && result.suggestion && (Object.keys(previous) as (keyof Annotation)[]).every(key => form[key] === previous[key] && previous[key] === current[key])) {
        Object.assign(current, result.suggestion);
        Object.assign(form, result.suggestion);
        suggestion.value = null;
      }
      if (result.discarded) ElMessage.info("记录已由人工更新，本次 AI 结果未采纳");
    }
    await load();
  } catch (e) {
    if (e instanceof JobFailed) sessionStorage.removeItem(visionJobStorage);
    if ((e as Error).name !== "AbortError") ElMessage.error((e as Error).message);
  } finally { generating.value = false; }
}
function useSuggestion() { if (suggestion.value) Object.assign(form, suggestion.value); suggestion.value = null; }
onMounted(async () => {
  const saved = sessionStorage.getItem(visionJobStorage);
  if (!saved) return;
  const task = JSON.parse(saved) as { id: string; recordId: string };
  try {
    open(await api(`/records/${encodeURIComponent(task.recordId)}`));
    await generate(task);
  } catch {
    sessionStorage.removeItem(visionJobStorage);
  }
});
onUnmounted(() => generationPolling.abort());
watch(filters, () => { page.value = 1; }, { flush: "sync" });
watch(query, () => { clearSelection(); void load(); }, { immediate: true });
function syncPolling() {
  if (timer !== undefined) window.clearInterval(timer);
  if (!props.qualityOnly) {
    void refreshJob();
    timer = window.setInterval(refreshJob, 2500);
  }
}
onMounted(syncPolling);
watch(() => props.qualityOnly, syncPolling);
onUnmounted(() => { if (timer !== undefined) window.clearInterval(timer); ++listRequest; ++jobRequest; });
</script>
<template>
  <div class="page-heading"><div><h1>{{ qualityOnly ? "质量门禁" : "图文审核" }}</h1><p>核对单一知识点是否由图像证据支撑，并补全来源许可信息。</p></div><el-tag effect="plain">{{ data.total || 0 }} 条记录</el-tag></div>
  <section class="panel records-panel">
    <div class="toolbar records-toolbar">
      <el-input v-model="q" clearable aria-label="搜索记录" placeholder="搜索知识点、说明或文件名" class="records-search"/>
      <el-select v-model="status" clearable placeholder="全部审核状态" aria-label="审核状态" class="records-filter"><el-option label="待复核" value="pending"/><el-option label="已通过" value="approved"/><el-option label="已拒绝" value="rejected"/></el-select>
      <el-select v-if="!qualityOnly" v-model="visionFilter" clearable placeholder="全部 AI 状态" aria-label="AI 处理状态" class="records-filter">
        <el-option label="待处理或失败" value="retryable"/>
        <el-option label="所有 AI 失败" value="failed"/>
        <el-option v-for="(label, key) in visionLabels" :key="key" :label="label" :value="key"/>
      </el-select>
    </div>
    <div v-if="!qualityOnly" class="records-bulk">
      <el-button type="primary" :icon="MagicStick" :disabled="!selected.length || loading || jobRunning || !!jobError" :loading="submitting" @click="submitVision(false)">处理勾选 ({{ selected.length }})</el-button>
      <el-button :disabled="!data.vision_eligible || loading || jobRunning || submitting || !!jobError" @click="submitVision(true)">处理全部筛选结果 ({{ data.vision_eligible }})</el-button>
    </div>
    <el-alert v-if="!qualityOnly && jobError" title="暂时无法获取 AI 批量任务状态" type="warning" :closable="false" />
    <section v-if="!qualityOnly && job" class="records-job" aria-label="批量 AI 进度" aria-live="polite">
      <div class="records-job-summary"><b>{{ jobRunning ? '批量 AI 处理中' : job.status === 'failed' ? '批量 AI 已中断' : job.status === 'cancelled' ? '识别已停止' : '批量 AI 已结束' }}</b><span>{{ job.processed }} / {{ job.total }}</span>
        <el-button v-if="jobRunning" type="danger" plain :loading="stopping" @click="stopVision">停止识别</el-button>
        <span class="muted">已生成 {{ job.generated }} · 不相关 {{ job.unrelated }} · 不确定 {{ job.uncertain }} · 失败 {{ job.failed }} · 跳过 {{ job.skipped }}</span>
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
        <el-table-column label="复核状态" width="106"><template #default="{ row }"><el-tag :type="statusType[row.status]">{{ statusText[row.status] || row.status }}</el-tag></template></el-table-column>
        <template #empty><el-empty description="没有符合条件的记录" /></template>
      </el-table>
    </div>
    <el-pagination v-if="data.total > pageSize" v-model:current-page="page" :page-size="pageSize" :total="data.total" :pager-count="5" layout="prev, pager, next" class="records-pagination"/>
  </section>
  <el-dialog v-model="detailOpen" :title="record ? `${record.id} · ${record.file}` : '记录详情'" width="min(980px, calc(100vw - 32px))" align-center class="workspace-dialog">
    <template v-if="record"><div class="review-layout"><div class="review-image-wrap"><img class="review-image" :src="`/api/v1/images/${encodeURIComponent(record.id)}`" :alt="record.file"/><div class="quality-card"><b>图片质量检查</b><el-tag :type="statusType[record.quality]">{{ statusText[record.quality] || record.quality }}</el-tag><p>{{ record.quality_note || "—" }}</p></div><div class="quality-card"><b>导出许可门槛</b><el-tag :type="record.license_verified && record.license ? 'success' : 'warning'">{{ record.license_verified && record.license ? "许可已核验" : "待补全许可" }}</el-tag><p>只有审核通过且许可已核验的记录才能导出。</p></div></div>
      <div class="review-form"><div class="section-heading"><div><h2>图文标注</h2><p>固定 7 列导出格式；文本用中文。</p></div><div class="review-heading-actions"><el-button v-if="jobRunning" type="danger" plain :loading="stopping" @click="stopVision">停止识别</el-button><el-button :icon="MagicStick" :loading="generating" :disabled="record.quality === 'reject' || ['unrelated','uncertain'].includes(record.vision_state)" @click="generate()">AI 生成建议</el-button></div></div>
        <div v-if="record.vision_state && record.vision_state !== 'not_applicable'" class="vision-status" aria-live="polite">
          <b>AI 处理：{{ visionLabels[record.vision_state as VisionState] }}</b><p v-if="record.vision_note">识别依据：{{ record.vision_note }}</p>
          <el-alert v-if="record.vision_error" :title="record.vision_error" type="error" :closable="false" />
        </div>
        <section v-if="suggestion" class="vision-preview" aria-label="AI 建议预览">
          <div class="section-heading"><h3>AI 建议</h3><el-button size="small" @click="useSuggestion">填入标注</el-button></div>
          <p class="muted">{{ suggestion.discipline }} / {{ suggestion.subfield }} · {{ suggestion.image_type }}</p>
          <p><b>{{ suggestion.knowledge_point }}</b></p><p>{{ suggestion.description }}</p>
        </section>
        <el-form label-position="top"><el-form-item label="大类"><el-input v-model="form.discipline"/></el-form-item><el-form-item label="学科"><el-input v-model="form.subfield"/></el-form-item><el-form-item label="图像类型"><el-input v-model="form.image_type"/></el-form-item><el-form-item label="单一主知识点"><el-input v-model="form.knowledge_point"/></el-form-item><el-form-item label="图像依据与知识解析"><el-input v-model="form.description" type="textarea" :rows="8" maxlength="10000" show-word-limit/></el-form-item></el-form><el-button :loading="saving" @click="saveText">保存标注</el-button>
        <el-divider/><div class="section-heading"><div><h2>来源与许可（内部追溯）</h2><p>这些元数据不会写入主 CSV。</p></div></div><el-form label-position="top"><el-form-item label="来源名称"><el-input v-model="license.source_name"/></el-form-item><el-form-item label="来源 URL"><el-input v-model="license.source_url"/></el-form-item><el-form-item label="许可"><el-input v-model="license.license" placeholder="例如 CC BY 4.0；未核实请明确填写待核"/></el-form-item><el-form-item label="署名要求"><el-input v-model="license.attribution"/></el-form-item><el-form-item label="用途范围"><el-select v-model="license.usage_scope"><el-option label="内部研究" value="internal_research"/><el-option label="可商用" value="commercial"/><el-option label="仅测试样例" value="sample_only"/></el-select></el-form-item><el-checkbox v-model="license.license_verified">我已核验该来源许可与用途范围</el-checkbox><el-checkbox v-if="record.quality !== 'pass'" v-model="license.quality_override_confirmed" class="quality-override">图像检查提示需确认；我已核对原图，内容清晰、相关且无重复</el-checkbox><el-form-item label="复核人"><el-input v-model="license.reviewer"/></el-form-item><el-form-item label="复核备注"><el-input v-model="license.note" type="textarea" :rows="2"/></el-form-item></el-form>
        <div class="review-actions"><el-button type="danger" plain :loading="saving" @click="review('rejected')">拒绝</el-button><el-button @click="review('pending')">退回待复核</el-button><el-button type="primary" :loading="saving" @click="review('approved')">通过并允许导出</el-button></div>
      </div></div></template>
  </el-dialog>
</template>

<style scoped>
.records-panel { display: flex; flex-direction: column; flex: 1; min-height: 0; margin-bottom: 0; padding-bottom: 14px; }
.records-toolbar { flex-shrink: 0; }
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
.review-heading-actions { display: flex; gap: 8px; }
.vision-status, .vision-preview { border-top: 1px solid var(--el-border-color-light); padding: 12px 0; overflow-wrap: anywhere; }
.vision-status p, .vision-preview p { margin: 6px 0; }
</style>
