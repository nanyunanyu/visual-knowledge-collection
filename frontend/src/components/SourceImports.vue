<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { Document, RefreshRight, Upload, UploadFilled } from "@element-plus/icons-vue";
import { ElMessage } from "element-plus";
import { api, date, statusText, statusType } from "../api";
import { parsePastedUrls } from "../pastedUrls";

const props = defineProps<{ visible: boolean }>();
const emit = defineEmits<{ changed: []; uploaded: []; active: [count: number] }>();
const labels = { inserted: "新增", filled: "补全", duplicate: "重复", needs_review: "待修正" } as const;
type Status = keyof typeof labels;
type Values = Record<"name" | "url" | "category" | "disciplines" | "image_types" | "estimated_scale" | "license" | "acquisition" | "priority" | "notes", string>;
type ImportTask = { id: string; filename: string; format: string; status: string; error: string; created_at: string; counts: Record<Status, number> };
type ImportRow = { ordinal: number; location: string; raw: string; values: Values; status: Status; reason: string };
type ImportDetail = ImportTask & { items: ImportRow[]; total: number };
type UploadResult = { items: ImportTask[]; rejected: { filename: string; reason: string }[] };
const statuses = Object.keys(labels) as Status[];
const tasks = ref<ImportTask[]>([]), total = ref(0), active = ref(0), page = ref(1), pageSize = 25;
const listBusy = ref(false), listError = ref("");
const uploadOpen = ref(false), input = ref<HTMLInputElement>(), files = ref<File[]>([]), uploading = ref(false), drag = ref(false);
const pasted = ref("");
const pasteLines = computed(() => parsePastedUrls(pasted.value));
const validPaste = computed(() => pasteLines.value.filter(line => line.url));
const invalidPaste = computed(() => pasteLines.value.filter(line => !line.url));
const uploadErrors = ref<UploadResult["rejected"]>([]);
const detailOpen = ref(false), detailId = ref(""), detail = ref<ImportDetail>(), detailBusy = ref(false), detailError = ref("");
const detailPage = ref(1), detailStatus = ref<Status | "">(""), detailSize = 50, retrying = ref("");
const correction = ref<ImportRow>(), correctionOpen = ref(false), saving = ref(false), correctionError = ref("");
const form = ref<Values>({ name: "", url: "", category: "", disciplines: "", image_types: "", estimated_scale: "",
  license: "", acquisition: "", priority: "", notes: "" });
const canSubmit = computed(() => !!form.value.name.trim() && /^https?:\/\/\S+$/i.test(form.value.url.trim()));
const knownStatus = new Map<string, string>();
let timer: number | undefined, listRequest = 0, detailRequest = 0, mounted = false;

function choose() {
  files.value = [];
  pasted.value = "";
  uploadErrors.value = [];
  uploadOpen.value = true;
}
defineExpose({ choose });

function addFiles(incoming: FileList | null) {
  if (!incoming || uploading.value) return;
  const rejected: UploadResult["rejected"] = [];
  for (const file of Array.from(incoming)) {
    if (files.value.some(item => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) continue;
    const reason = !/\.(xlsx|csv|md|txt)$/i.test(file.name) ? "不支持的文件格式" :
      file.size > 20 * 1024 * 1024 ? "文件超过 20 MiB" : !file.size ? "文件为空" : files.value.length >= 5 ? "一次最多上传 5 个文件" : "";
    if (reason) rejected.push({ filename: file.name, reason });
    else files.value = [...files.value, file];
  }
  uploadErrors.value = rejected;
}

function selectFiles(event: Event) {
  const target = event.target as HTMLInputElement;
  addFiles(target.files);
  target.value = "";
}

function drop(event: DragEvent) {
  drag.value = false;
  addFiles(event.dataTransfer?.files || null);
}

async function upload() {
  if (uploading.value || (!files.value.length && !validPaste.value.length) || validPaste.value.length > 500) return;
  uploading.value = true;
  try {
    let pastedSubmitted = false;
    let fileCount = 0;
    if (validPaste.value.length) {
      const item = await api<{ id: string }>("/sources/imports/text", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: pasted.value }),
      });
      knownStatus.set(item.id, "queued");
      pasted.value = "";
      pastedSubmitted = true;
    }
    if (files.value.length) {
      const body = new FormData();
      for (const file of files.value) body.append("files", file);
      const result = await api<UploadResult>("/sources/imports", { method: "POST", body });
      uploadErrors.value = result.rejected;
      for (const item of result.items) knownStatus.set(item.id, "queued");
      fileCount = result.items.length;
      for (const item of result.rejected) ElMessage.warning(`${item.filename}：${item.reason}`);
      if (!fileCount && !pastedSubmitted) return;
      files.value = [];
    }
    if (!pastedSubmitted && !fileCount) return;
    uploadOpen.value = false;
    page.value = 1;
    ElMessage.success(pastedSubmitted && fileCount ? `已提交粘贴的来源地址和 ${fileCount} 个文件` : pastedSubmitted ? "已提交粘贴的来源地址" : `已提交 ${fileCount} 个文件`);
    emit("uploaded");
    await loadTasks();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { uploading.value = false; }
}

async function loadTasks(background = false) {
  const request = ++listRequest;
  if (!background) listBusy.value = true;
  try {
    const result = await api<{ items: ImportTask[]; total: number; active: number }>(`/sources/imports?limit=${pageSize}&offset=${(page.value - 1) * pageSize}`);
    if (request !== listRequest) return;
    const completed = result.items.some(item => item.status === "completed" && knownStatus.has(item.id) && knownStatus.get(item.id) !== "completed");
    for (const task of result.items) knownStatus.set(task.id, task.status);
    if (completed || result.active < active.value) emit("changed");
    tasks.value = result.items; total.value = result.total; active.value = result.active;
    emit("active", result.active);
    listError.value = "";
  } catch (e) { if (request === listRequest) listError.value = (e as Error).message; }
  finally { if (request === listRequest) listBusy.value = false; }
}

async function loadDetail(background = false) {
  if (!detailOpen.value || !detailId.value) return;
  const request = ++detailRequest;
  if (!background) detailBusy.value = true;
  try {
    const result = await api<ImportDetail>(`/sources/imports/${encodeURIComponent(detailId.value)}?limit=${detailSize}&offset=${(detailPage.value - 1) * detailSize}&status=${detailStatus.value}`);
    if (request !== detailRequest || !detailOpen.value) return;
    const lastPage = Math.max(1, Math.ceil(result.total / detailSize));
    if (detailPage.value > lastPage) { detailPage.value = lastPage; await loadDetail(); return; }
    detail.value = result;
    detailError.value = "";
  } catch (e) { if (request === detailRequest) detailError.value = (e as Error).message; }
  finally { if (request === detailRequest) detailBusy.value = false; }
}

function openTask(task: ImportTask) {
  detailId.value = task.id;
  detail.value = undefined;
  detailError.value = "";
  detailPage.value = 1;
  detailStatus.value = task.counts.needs_review ? "needs_review" : "";
  detailOpen.value = true;
  void loadDetail();
}

async function retry(task: ImportTask) {
  if (retrying.value) return;
  retrying.value = task.id;
  try {
    await api(`/sources/imports/${encodeURIComponent(task.id)}/retry`, { method: "POST" });
    ElMessage.success("文件已重新排队");
    await Promise.all([loadTasks(), loadDetail()]);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { retrying.value = ""; }
}

function edit(row: ImportRow) {
  correction.value = row;
  form.value = { ...row.values };
  correctionError.value = "";
  correctionOpen.value = true;
}

async function save() {
  if (!correction.value || !canSubmit.value || saving.value) return;
  saving.value = true;
  correctionError.value = "";
  try {
    const result = await api<ImportRow>(`/sources/imports/${encodeURIComponent(detailId.value)}/rows/${correction.value.ordinal}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(form.value),
    });
    if (result.status === "needs_review") correctionError.value = result.reason;
    else {
      ElMessage.success(`条目已处理：${labels[result.status]}`);
      correctionOpen.value = false;
      emit("changed");
    }
    await Promise.all([loadTasks(true), loadDetail()]);
  } catch (e) { correctionError.value = (e as Error).message; }
  finally { saving.value = false; }
}

onMounted(() => {
  mounted = true;
  void loadTasks();
  timer = window.setInterval(() => {
    if (!listBusy.value && (active.value || props.visible)) void loadTasks(true);
    if (detail.value && ["queued", "running"].includes(detail.value.status) && !detailBusy.value) void loadDetail(true);
  }, 2500);
});
watch(() => props.visible, visible => { if (mounted && visible) void loadTasks(); });
onUnmounted(() => { window.clearInterval(timer); ++listRequest; ++detailRequest; });
</script>

<template>
  <section v-show="visible" class="panel catalog-panel import-panel" aria-label="导入任务">
    <div class="import-toolbar">
      <span class="muted">{{ total }} 个文件<span v-if="active"> · {{ active }} 个处理中</span></span>
      <el-tooltip content="刷新导入任务"><el-button :icon="RefreshRight" aria-label="刷新导入任务" :loading="listBusy" @click="loadTasks()" /></el-tooltip>
    </div>
    <el-alert v-if="listError" :title="listError" type="error" :closable="false" />
    <div class="import-table">
      <el-table v-loading="listBusy" :data="tasks" height="100%" row-key="id">
        <el-table-column label="文件" min-width="210">
          <template #default="{ row }"><span class="import-file"><el-icon><Document /></el-icon><b>{{ row.filename }}</b></span></template>
        </el-table-column>
        <el-table-column label="状态" width="126">
          <template #default="{ row }"><el-tag :type="statusType[row.status] || 'info'" size="small">{{ row.status === 'running' ? '解析入库中' : statusText[row.status] || row.status }}</el-tag></template>
        </el-table-column>
        <el-table-column label="处理结果" min-width="235">
          <template #default="{ row }">
            <span v-if="row.error" class="import-error" :title="row.error">{{ row.error }}</span>
            <span v-else-if="row.status === 'completed'" class="import-counts"><span v-for="key in statuses" :key="key" :class="{ attention: key === 'needs_review' && row.counts[key] }">{{ labels[key] }} {{ row.counts[key] }}</span></span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="提交时间" width="168"><template #default="{ row }">{{ date(row.created_at) }}</template></el-table-column>
        <el-table-column label="操作" width="134">
          <template #default="{ row }"><el-button link type="primary" @click="openTask(row)">{{ row.counts.needs_review ? '待修正' : '详情' }}</el-button><el-button v-if="row.status === 'failed'" link :loading="retrying === row.id" @click="retry(row)">重试</el-button></template>
        </el-table-column>
        <template #empty><el-empty :image-size="68" description="暂无导入任务"><el-button type="primary" plain :icon="Upload" @click="choose">导入来源</el-button></el-empty></template>
      </el-table>
    </div>
    <el-pagination v-if="total > pageSize" v-model:current-page="page" :page-size="pageSize" :total="total" layout="prev, pager, next" @current-change="loadTasks()" />
  </section>

  <el-dialog v-model="uploadOpen" title="导入来源" width="min(560px, calc(100vw - 24px))" class="workspace-dialog" :close-on-click-modal="!uploading">
    <input ref="input" type="file" accept=".xlsx,.csv,.md,.txt" multiple hidden @change="selectFiles" />
    <button type="button" class="import-drop" :class="{ dragging: drag }" :disabled="uploading" @click="input?.click()"
      @dragover.prevent="drag = true" @dragleave.prevent="drag = false" @drop.prevent="drop">
      <el-icon :size="29"><UploadFilled /></el-icon><b>拖放文件，或点击选择</b><span>XLSX、CSV、MD、TXT · 每个 ≤ 20 MiB · 最多 5 个</span>
    </button>
    <ul v-if="files.length" class="import-file-list">
      <li v-for="(file, index) in files" :key="`${file.name}-${index}`"><span class="import-file"><el-icon><Document /></el-icon>{{ file.name }}</span><el-button link :disabled="uploading" :aria-label="`移除 ${file.name}`" @click="files.splice(index, 1)">移除</el-button></li>
    </ul>
    <el-input v-model="pasted" class="paste-input" type="textarea" :rows="5" maxlength="200000" :disabled="uploading" placeholder="或粘贴来源地址，每行一个" />
    <p v-if="validPaste.length" class="import-notes muted">将导入 {{ validPaste.length }} 个地址{{ validPaste.length > 500 ? "，一次最多 500 个" : "" }}。重复地址记为重复，无法识别的行进入待修正。</p>
    <p v-if="invalidPaste.length" class="import-notes import-error">第 {{ invalidPaste.map(line => line.line).join("、") }} 行不是一个来源地址。</p>
    <ul v-if="uploadErrors.length" class="import-notes import-error"><li v-for="(item, index) in uploadErrors" :key="index">{{ item.filename }}：{{ item.reason }}</li></ul>
    <p class="import-notes muted">文件中的非标准格式会发送文本片段给已配置的 Agent 服务。直接粘贴的地址不会调用 Agent。请勿上传凭据或敏感信息。</p>
    <template #footer><el-button :disabled="uploading" @click="uploadOpen = false">取消</el-button><el-button type="primary" :icon="Upload" :loading="uploading" :disabled="(!files.length && !validPaste.length) || validPaste.length > 500" @click="upload">提交导入</el-button></template>
  </el-dialog>

  <el-dialog v-model="detailOpen" :title="detail?.filename || '导入详情'" width="min(900px, calc(100vw - 24px))" class="workspace-dialog">
    <div v-loading="detailBusy" class="import-detail">
      <el-alert v-if="detailError || detail?.error" :title="detailError || detail?.error" type="error" :closable="false" />
      <template v-if="detail">
        <div class="import-detail-head">
          <el-tag :type="statusType[detail.status] || 'info'">{{ detail.status === 'running' ? '解析入库中' : statusText[detail.status] || detail.status }}</el-tag>
          <span class="import-counts"><span v-for="key in statuses" :key="key" :class="{ attention: key === 'needs_review' && detail.counts[key] }">{{ labels[key] }} {{ detail.counts[key] }}</span></span>
          <el-select v-if="detail.status === 'completed'" v-model="detailStatus" aria-label="结果筛选" style="width:130px" @change="detailPage = 1; loadDetail()">
            <el-option label="全部结果" value="" /><el-option v-for="key in statuses" :key="key" :label="labels[key]" :value="key" />
          </el-select>
        </div>
        <el-table v-if="detail.status === 'completed'" :data="detail.items" row-key="ordinal" max-height="390">
          <el-table-column type="expand"><template #default="{ row }"><pre class="import-raw">{{ row.raw }}</pre></template></el-table-column>
          <el-table-column label="原文位置" prop="location" min-width="140" />
          <el-table-column label="来源名称" min-width="145" show-overflow-tooltip><template #default="{ row }">{{ row.values.name || '—' }}</template></el-table-column>
          <el-table-column label="结果" width="90"><template #default="{ row }"><el-tag :type="row.status === 'needs_review' ? 'warning' : row.status === 'duplicate' ? 'info' : 'success'" size="small">{{ labels[row.status as Status] }}</el-tag></template></el-table-column>
          <el-table-column prop="reason" label="原因" min-width="190" show-overflow-tooltip />
          <el-table-column label="操作" width="84"><template #default="{ row }"><el-button v-if="row.status === 'needs_review'" type="primary" link @click="edit(row)">修正</el-button></template></el-table-column>
          <template #empty><el-empty :image-size="55" description="没有符合条件的条目" /></template>
        </el-table>
        <el-pagination v-if="detail.total > detailSize" v-model:current-page="detailPage" :page-size="detailSize" :total="detail.total" layout="prev, pager, next" @current-change="loadDetail()" />
      </template>
    </div>
    <template #footer><el-button @click="detailOpen = false">关闭</el-button><el-button v-if="detail?.status === 'failed'" type="primary" :icon="RefreshRight" :loading="retrying === detail.id" @click="retry(detail)">重试文件</el-button></template>
  </el-dialog>

  <el-dialog v-model="correctionOpen" :title="`修正来源 · ${correction?.location || ''}`" width="min(690px, calc(100vw - 24px))" class="workspace-dialog" append-to-body>
    <el-alert v-if="correctionError || correction?.reason" :title="correctionError || correction?.reason" :type="correctionError ? 'error' : 'warning'" :closable="false" />
    <pre v-if="correction" class="import-raw">{{ correction.raw }}</pre>
    <el-form class="import-form" label-position="top" @submit.prevent="save">
      <el-form-item label="来源名称" required><el-input v-model="form.name" maxlength="1000" /></el-form-item>
      <el-form-item label="入口网址" required><el-input v-model="form.url" maxlength="4000" placeholder="https://…" /></el-form-item>
      <el-form-item label="类别"><el-input v-model="form.category" maxlength="1000" /></el-form-item>
      <el-form-item label="主要学科"><el-input v-model="form.disciplines" maxlength="1000" /></el-form-item>
      <el-form-item label="图像类型"><el-input v-model="form.image_types" maxlength="1000" /></el-form-item>
      <el-form-item label="预估规模"><el-input v-model="form.estimated_scale" maxlength="1000" /></el-form-item>
      <el-form-item label="许可说明"><el-input v-model="form.license" maxlength="1000" /></el-form-item>
      <el-form-item label="获取方式"><el-input v-model="form.acquisition" maxlength="1000" /></el-form-item>
      <el-form-item label="优先级"><el-input v-model="form.priority" maxlength="1000" /></el-form-item>
      <el-form-item label="备注" class="wide"><el-input v-model="form.notes" type="textarea" maxlength="4000" /></el-form-item>
    </el-form>
    <template #footer><el-button :disabled="saving" @click="correctionOpen = false">取消</el-button><el-button type="primary" :loading="saving" :disabled="!canSubmit" @click="save">保存并入库</el-button></template>
  </el-dialog>
</template>

<style scoped>
.import-toolbar,.import-detail-head { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:12px; }
.import-toolbar { justify-content:space-between; }
.import-panel { min-height:310px; }
.import-table { flex:1; min-height:0; }
.import-panel .el-pagination,.import-detail .el-pagination { margin-top:10px; }
.import-file,.import-counts { display:flex; align-items:center; gap:8px; }
.import-file { min-width:0; overflow-wrap:anywhere; }
.import-counts { gap:5px 12px; flex-wrap:wrap; }
.import-file .el-icon { flex-shrink:0; color:var(--el-color-primary); }
.attention { color:var(--el-color-warning); font-weight:600; }
.import-error { color:var(--el-color-danger); overflow-wrap:anywhere; }
.import-drop { width:100%; display:grid; justify-items:center; gap:9px; border:1px dashed var(--el-border-color); border-radius:8px; padding:24px 10px; background:var(--el-bg-color-page); color:var(--el-text-color-primary); cursor:pointer; }
.import-drop:is(:hover,.dragging) { border-color:var(--el-color-primary); background:var(--el-color-primary-light-9); }
.import-drop .el-icon { color:var(--el-color-primary); pointer-events:none; }
.import-drop span { color:var(--el-text-color-secondary); font-size:12px; pointer-events:none; }
.import-drop b { pointer-events:none; }
.import-file-list,.import-notes,.paste-input { margin:12px 0 0; }
.import-file-list { padding:0; list-style:none; }
.import-file-list li { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:6px 0; border-bottom:1px solid var(--el-border-color-light); }
.import-detail { min-height:42px; }
.import-detail .el-alert { margin-bottom:12px; }
.import-raw { max-height:155px; margin:12px; overflow:auto; }
.import-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0 14px; }
.import-form .wide { grid-column:1/-1; }
@media(max-width:520px) { .import-form { grid-template-columns:1fr; } }
</style>
