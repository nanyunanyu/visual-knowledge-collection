<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { MagicStick } from "@element-plus/icons-vue";
import { api, JobFailed, waitForJob, statusText, statusType, visionLabels, type Annotation, type Data, type ReviewVisionJob, type VisionResult, type VisionState } from "../api";

const props = defineProps<{ qualityOnly?: boolean }>();
const route = useRoute();
const router = useRouter();
const record = ref<Data | null>(null);
const adjacent = ref<{ prev_id: string | null; next_id: string | null; index: number | null; total: number } | null>(null);
const loading = ref(false), saving = ref(false), generating = ref(false), error = ref("");
const suggestion = ref<Annotation | null>(null);
const form = reactive({ discipline: "", subfield: "", image_type: "", knowledge_point: "", description: "" });
const license = reactive({ source_url: "", source_name: "", license: "", attribution: "", license_verified: false, reviewer: "", note: "", quality_override_confirmed: false });
const job = ref<ReviewVisionJob | null>(null), stopping = ref(false);
const jobRunning = computed(() => job.value?.status === "running");
const recordId = computed(() => String(route.params.id || ""));
const listPath = computed(() => props.qualityOnly ? "/quality" : "/records");
const position = computed(() => {
  if (!adjacent.value) return "";
  if (adjacent.value.index == null) return `不在当前筛选 · 共 ${adjacent.value.total} 张`;
  return `${adjacent.value.index} / ${adjacent.value.total}`;
});
let requestId = 0, jobRequest = 0, timer: number | undefined;
const visionJobStorage = "workbench.record-vision";
const generationPolling = new AbortController();

function listQuery() {
  const query: Record<string, string> = {};
  for (const key of ["batch_id", "status", "q", "vision_state", "discipline", "subfield"] as const) {
    const value = String(route.query[key] || "");
    if (value && !(props.qualityOnly && key === "vision_state")) query[key] = value;
  }
  if (props.qualityOnly) query.quality = "review";
  return query;
}
function fill(detail: Data) {
  suggestion.value = null;
  for (const key of Object.keys(form) as (keyof typeof form)[]) form[key] = detail[key] || "";
  for (const key of Object.keys(license) as (keyof typeof license)[]) {
    const value = detail[key];
    (license as any)[key] = value ?? (["license_verified", "quality_override_confirmed"].includes(key) ? false : "");
  }
}
async function load() {
  const id = recordId.value;
  const request = ++requestId;
  loading.value = true;
  try {
    const params = new URLSearchParams(listQuery());
    const [detail, neighbors] = await Promise.all([
      api<Data>(`/records/${encodeURIComponent(id)}`),
      api<NonNullable<typeof adjacent.value>>(`/records/${encodeURIComponent(id)}/adjacent?${params}`),
    ]);
    if (request !== requestId) return;
    const sameRecord = record.value?.id === detail.id;
    record.value = sameRecord ? Object.assign(record.value!, detail) : detail;
    adjacent.value = neighbors;
    if (!sameRecord) fill(detail);
    error.value = "";
    resumeVision(id);
  } catch (e) {
    if (request === requestId) error.value = (e as Error).message;
  } finally { if (request === requestId) loading.value = false; }
}
function back() { router.push({ path: listPath.value, query: route.query }); }
function go(id: string | null | undefined) {
  if (!id || id === recordId.value) return;
  router.push({ path: `${listPath.value}/${encodeURIComponent(id)}`, query: route.query });
}
function onKey(event: KeyboardEvent) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const target = event.target as HTMLElement | null;
  if (target && (["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) || target.isContentEditable)) return;
  if (event.key === "ArrowLeft" && adjacent.value?.prev_id) { event.preventDefault(); go(adjacent.value.prev_id); }
  if (event.key === "ArrowRight" && adjacent.value?.next_id) { event.preventDefault(); go(adjacent.value.next_id); }
}
async function saveText() {
  if (!record.value || saving.value) return;
  saving.value = true;
  try {
    await api(`/records/${encodeURIComponent(record.value.id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(form) });
    ElMessage.success("标注已保存");
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { saving.value = false; }
}
async function review(next: "approved" | "rejected" | "pending") {
  if (!record.value || saving.value) return;
  saving.value = true;
  try {
    const reviewed = await api<Data>(`/records/${encodeURIComponent(record.value.id)}/review`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...license, status: next }) });
    record.value = reviewed;
    fill(reviewed);
    ElMessage.success(next === "approved" ? "记录已通过审核" : next === "rejected" ? "记录已拒绝" : "记录已退回待复核");
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { saving.value = false; }
}
async function generate(existing?: { id: string; recordId: string }) {
  if (!record.value || generating.value) return;
  const current = record.value;
  const previous = { ...form };
  generating.value = true;
  try {
    const id = existing?.id || (await api<{ job_id: string }>(`/records/${encodeURIComponent(current.id)}/generate`, { method: "POST" })).job_id;
    sessionStorage.setItem(visionJobStorage, JSON.stringify({ id, recordId: current.id }));
    const result = await waitForJob<VisionResult>(id, generationPolling.signal);
    sessionStorage.removeItem(visionJobStorage);
    if (record.value?.id === current.id) {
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
  } catch (e) {
    if (e instanceof JobFailed) sessionStorage.removeItem(visionJobStorage);
    if ((e as Error).name !== "AbortError") ElMessage.error((e as Error).message);
  } finally { generating.value = false; }
}
function useSuggestion() { if (suggestion.value) Object.assign(form, suggestion.value); suggestion.value = null; }
function resumeVision(id: string) {
  if (generating.value) return;
  const saved = sessionStorage.getItem(visionJobStorage);
  if (!saved) return;
  try {
    const task = JSON.parse(saved) as { id: string; recordId: string };
    if (task.recordId === id) void generate(task);
  } catch { sessionStorage.removeItem(visionJobStorage); }
}
async function refreshJob() {
  const request = ++jobRequest;
  try {
    const result = await api<{ job: ReviewVisionJob | null }>("/records/vision/job");
    if (request === jobRequest) job.value = result.job;
  } catch { if (request === jobRequest) job.value = null; }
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
watch(() => [recordId.value, route.query.batch_id, route.query.status, route.query.q, route.query.vision_state, route.query.discipline, route.query.subfield, props.qualityOnly], () => { void load(); }, { immediate: true });
onMounted(() => {
  window.addEventListener("keydown", onKey);
  if (!props.qualityOnly) {
    void refreshJob();
    timer = window.setInterval(refreshJob, 2500);
  }
});
onUnmounted(() => {
  window.removeEventListener("keydown", onKey);
  generationPolling.abort();
  if (timer !== undefined) window.clearInterval(timer);
  requestId++;
  jobRequest++;
});
</script>
<template>
  <div class="page-heading">
    <div>
      <button type="button" class="text-link back-link" @click="back">← 返回列表</button>
      <h1>{{ record?.file || "记录详情" }}</h1>
      <p>{{ record?.id || "打开一张图片后，可用上一张、下一张或左右方向键切换。" }}</p>
    </div>
    <div class="detail-nav">
      <el-button :disabled="!adjacent?.prev_id" @click="go(adjacent?.prev_id)">上一张</el-button>
      <span class="muted">{{ position }}</span>
      <el-button :disabled="!adjacent?.next_id" @click="go(adjacent?.next_id)">下一张</el-button>
    </div>
  </div>
  <el-alert v-if="error" :title="error" type="error" :closable="false" />
  <section v-loading="loading" class="panel">
    <template v-if="record">
      <div class="review-layout">
        <div class="review-image-wrap">
          <img class="review-image" :src="`/api/v1/images/${encodeURIComponent(record.id)}`" :alt="record.file" />
          <div class="quality-card"><b>图片质量检查</b><el-tag :type="statusType[record.quality]">{{ statusText[record.quality] || record.quality }}</el-tag><p>{{ record.quality_note || "—" }}</p></div>
        </div>
        <div class="review-form">
          <div class="section-heading">
            <div><h2>图文标注</h2><p>固定 7 列导出格式；文本用中文。</p></div>
            <div class="review-heading-actions">
              <el-button v-if="jobRunning" type="danger" plain :loading="stopping" @click="stopVision">停止识别</el-button>
              <el-button :icon="MagicStick" :loading="generating" :disabled="record.quality === 'reject' || ['unrelated','uncertain'].includes(record.vision_state)" @click="generate()">AI 生成建议</el-button>
            </div>
          </div>
          <div v-if="record.vision_state && record.vision_state !== 'not_applicable'" class="vision-status" aria-live="polite">
            <b>AI 处理：{{ visionLabels[record.vision_state as VisionState] }}</b>
            <p v-if="record.vision_note">识别依据：{{ record.vision_note }}</p>
            <el-alert v-if="record.vision_error" :title="record.vision_error" type="error" :closable="false" />
          </div>
          <section v-if="suggestion" class="vision-preview" aria-label="AI 建议预览">
            <div class="section-heading"><h3>AI 建议</h3><el-button size="small" @click="useSuggestion">填入标注</el-button></div>
            <p class="muted">{{ suggestion.discipline }} / {{ suggestion.subfield }} · {{ suggestion.image_type }}</p>
            <p><b>{{ suggestion.knowledge_point }}</b></p><p>{{ suggestion.description }}</p>
          </section>
          <el-form label-position="top">
            <el-form-item label="大类"><el-input v-model="form.discipline" /></el-form-item>
            <el-form-item label="学科"><el-input v-model="form.subfield" /></el-form-item>
            <el-form-item label="图像类型"><el-input v-model="form.image_type" /></el-form-item>
            <el-form-item label="单一主知识点"><el-input v-model="form.knowledge_point" /></el-form-item>
            <el-form-item label="图像依据与知识解析"><el-input v-model="form.description" type="textarea" :rows="8" maxlength="10000" show-word-limit /></el-form-item>
          </el-form>
          <el-button :loading="saving" @click="saveText">保存标注</el-button>
          <el-divider />
          <div class="section-heading"><div><h2>来源与许可（内部追溯）</h2><p>这些内容可选，不会写入主 CSV，也不影响导出。</p></div></div>
          <el-form label-position="top">
            <el-form-item label="来源名称"><el-input v-model="license.source_name" /></el-form-item>
            <el-form-item label="来源 URL"><el-input v-model="license.source_url" /></el-form-item>
            <el-form-item label="许可"><el-input v-model="license.license" placeholder="可选，例如 CC BY 4.0" /></el-form-item>
            <el-form-item label="署名要求"><el-input v-model="license.attribution" placeholder="可选" /></el-form-item>
            <el-checkbox v-model="license.license_verified">我已核验该来源许可</el-checkbox>
            <el-checkbox v-if="record.quality !== 'pass'" v-model="license.quality_override_confirmed" class="quality-override">图像检查提示需确认；我已核对原图，内容清晰、相关且无重复</el-checkbox>
            <el-form-item label="复核人"><el-input v-model="license.reviewer" /></el-form-item>
            <el-form-item label="复核备注"><el-input v-model="license.note" type="textarea" :rows="2" /></el-form-item>
          </el-form>
          <div class="review-actions">
            <el-button type="danger" plain :loading="saving" @click="review('rejected')">拒绝</el-button>
            <el-button :loading="saving" @click="review('pending')">退回待复核</el-button>
            <el-button type="primary" :loading="saving" @click="review('approved')">通过并允许导出</el-button>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.back-link { display: inline-block; margin-bottom: 8px; background: none; border: 0; padding: 0; cursor: pointer; }
.detail-nav { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
.review-heading-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.vision-status, .vision-preview { border-top: 1px solid var(--el-border-color-light); padding: 12px 0; overflow-wrap: anywhere; }
.vision-status p, .vision-preview p { margin: 6px 0; }
.quality-override { height: auto; white-space: normal; margin: 8px 0; }
.quality-override .el-checkbox__label { white-space: normal; }
</style>
