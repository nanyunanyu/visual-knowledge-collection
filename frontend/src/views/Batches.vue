<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { RefreshRight } from "@element-plus/icons-vue";
import { api, date, statusText, statusType, visionLabels, type Data, type VisionSummary, type VisionState } from "../api";
const rows=ref<Data[]>([]),sources=ref<Data[]>([]),loading=ref(false),open=ref(false),busy=ref(false),selected=ref<string[]>([]),batchName=ref(""),detailOpen=ref(false),detail=ref<Data|null>(null),events=ref<Data[]>([]),timer=ref<number>();
const route=useRoute(),router=useRouter(),zipInput=ref<HTMLInputElement>(),importing=ref(false);
const sourcesLoading = ref(false), sourcesError = ref(""), sourceQuery = ref(""), sourcePage = ref(1), sourceTotal = ref(0);
const sourcePageSize = 25;
const taskPage = ref(1), candidatePage = ref(1), detailPageSize = 100;
let sourceRequest = 0, detailRequest = 0;
const vision = ref<VisionSummary | null>(null), startingVision = ref(false), stoppingVision = ref(false), detailError = ref("");
const resumeRow = ref<Data | null>(null);
const visionStates = (Object.keys(visionLabels) as VisionState[]).filter(key => key !== "not_applicable");
const visionFailed = computed(() => (vision.value?.counts.recognition_failed || 0) + (vision.value?.counts.generation_failed || 0));
const visionPercent = computed(() => vision.value?.job?.total ? Math.floor(100 * vision.value.job.processed / vision.value.job.total) : 0);
const createMode = ref<"discovery" | "manual">("discovery");
const discoveryConfig = ref<Data | null>(null);
const discipline = ref("");
const topic = ref("");
const targetSources = ref<number>(3);
const targetImages = ref<number>(0);
type Project = { id: string; name: string; batch_count: number };
const ungrouped = "ungrouped";
const projects = ref<Project[]>([]), projectFilter = ref(""), batchQuery = ref(""), statusFilter = ref("");
const batchPage = ref(1), batchPageSize = 25;
const batchProject = ref(ungrouped);
const projectDialog = ref(false), manageProjects = ref(false), editingProject = ref<Project | null>(null), projectName = ref("");
const movingBatch = ref<Data | null>(null), destination = ref(ungrouped), savingProject = ref(false);
const filteredRows = computed(() => {
  const query = batchQuery.value.trim().toLowerCase();
  return rows.value.filter(row => (!projectFilter.value || row.project_id === projectFilter.value)
    && (!statusFilter.value || row.status === statusFilter.value)
    && (!query || [row.name, row.source_name].some(value => String(value || "").toLowerCase().includes(query))));
});
const pageRows = computed(() => filteredRows.value.slice((batchPage.value - 1) * batchPageSize, batchPage.value * batchPageSize));
watch([projectFilter, statusFilter, batchQuery], () => { batchPage.value = 1; });
watch(() => filteredRows.value.length, total => { batchPage.value = Math.min(batchPage.value, Math.max(1, Math.ceil(total / batchPageSize))); });
const batchKind: Record<string, string> = { discovery: "自主探索", incremental: "增量采集", revalidate: "重新验证" };
const candidateLabels: Record<string, string> = { duplicate: "跳过", testing: "验证中", collecting: "采集中", succeeded: "已采集", partial: "待继续", no_images: "无新增图片", failed: "未通过", cancelled: "已取消" };
const selectedIds = computed(() => new Set(selected.value));
const validTarget = computed(() => Number.isSafeInteger(targetSources.value) && targetSources.value > 0);
function sourceHref(value: unknown) {
  const match = String(value || "").trim().match(/https?:\/\/[^\s，,、；;）)】]+/i);
  return match ? match[0].replace(/[.,，、；;。)）】]+$/g, "") : "";
}
async function load() {
  loading.value = true;
  try {
    const [batches, groups] = await Promise.all([api<Data[]>("/batches"), api<Project[]>("/projects")]);
    rows.value = batches;
    projects.value = groups;
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { loading.value = false; }
}
function editProject(project: Project | null = null) {
  editingProject.value = project;
  projectName.value = project?.name || "";
  projectDialog.value = true;
}
async function saveProject() {
  const name = projectName.value.trim();
  if (!name || savingProject.value) return;
  const project = editingProject.value;
  savingProject.value = true;
  try {
    const saved = await api<Project>(project ? `/projects/${project.id}` : "/projects", {
      method: project ? "PATCH" : "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
    });
    projectDialog.value = false;
    projectFilter.value = saved.id;
    batchQuery.value = statusFilter.value = "";
    ElMessage.success(project ? "项目已重命名" : "项目已创建");
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { savingProject.value = false; }
}
async function removeProject(project: Project) {
  if (project.id === ungrouped || savingProject.value) return;
  const detail = project.batch_count
    ? `删除「${project.name}」后，其中 ${project.batch_count} 个批次会移到「未分组」。`
    : `删除空项目「${project.name}」。`;
  try {
    await ElMessageBox.confirm(detail, "删除项目", { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" });
  } catch { return; }
  savingProject.value = true;
  try {
    await api(`/projects/${encodeURIComponent(project.id)}`, { method: "DELETE" });
    if (projectFilter.value === project.id) projectFilter.value = "";
    ElMessage.success(project.batch_count ? "项目已删除，批次已移到未分组" : "项目已删除");
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { savingProject.value = false; }
}
async function moveBatch() {
  const row = movingBatch.value;
  if (!row || destination.value === row.project_id || savingProject.value) return;
  savingProject.value = true;
  try {
    const result = await api<{ project_id: string; project_name: string }>(`/batches/${row.id}/project`, {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ project_id: destination.value }),
    });
    Object.assign(row, result);
    movingBatch.value = null;
    if (detail.value && detail.value.id === row.id) Object.assign(detail.value, result);
    ElMessage.success(`已移至「${result.project_name}」`);
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { savingProject.value = false; }
}
async function openCreate() {
  createMode.value = "discovery";
  batchProject.value = projectFilter.value || ungrouped;
  open.value = true;
  discoveryConfig.value = null;
  targetSources.value = 3;
  targetImages.value = 0;
  try {
    discoveryConfig.value = await api("/settings/discovery");
  } catch (e) {
    ElMessage.error((e as Error).message);
  }
}
async function createDiscovery() {
  if (!discoveryConfig.value?.search_verified || !validTarget.value || busy.value) return;
  busy.value = true;
  try {
    const result = await api<{ id: string }>("/batches", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "discovery", name: batchName.value, discipline: discipline.value, topic: topic.value, target_sources: targetSources.value, target_images: targetImages.value || 0, project_id: batchProject.value }),
    });
    open.value = false;
    batchName.value = "";
    ElMessage.success("自主探索已排队");
    await load();
    const row = rows.value.find(item => item.id === result.id);
    if (row) await show(row);
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    busy.value = false;
  }
}
async function create() {
  if (sourcesLoading.value || !selected.value.length || busy.value) return;
  busy.value = true;
  try {
    const result = await api<{ id: string }>("/batches", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "manual", name: batchName.value, source_ids: selected.value, target_images: targetImages.value || 0, project_id: batchProject.value }),
    });
    open.value = false;
    selected.value = [];
    batchName.value = "";
    ElMessage.success("采集批次已启动");
    await load();
    const row = rows.value.find(item => item.id === result.id);
    if (row) await show(row);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { busy.value = false; }
}
async function show(row:Data){stopPolling();taskPage.value=1;candidatePage.value=1;detail.value=row;vision.value=null;events.value=[];detailError.value="";detailOpen.value=true;await refreshDetail();if(detailOpen.value && detail.value?.id === row.id)timer.value=window.setInterval(refreshDetail,2500);}
async function refreshDetail(){
  if (!detail.value || !detailOpen.value) return;
  const id = detail.value.id;
  const request = ++detailRequest;
  const params = new URLSearchParams({ source_offset: String((taskPage.value - 1) * detailPageSize),
    candidate_offset: String((candidatePage.value - 1) * detailPageSize) });
  try {
    const result = await api<{ status: string; events: Data[]; sources: Data[]; source_total: number; discovery: Data | null; vision: VisionSummary; target_images: number; collected_images: number }>(`/batches/${id}/sources?${params}`);
    if (request !== detailRequest || !detailOpen.value || detail.value?.id !== id) return;
    events.value = result.events;
    vision.value = result.vision;
    detail.value = { ...detail.value, status: result.status, source_tasks: result.sources, source_total: result.source_total, discovery: result.discovery, target_images: result.target_images, collected_images: result.collected_images };
    detailError.value = "";
    const row = rows.value.find(row => row.id === id);
    if (row) row.status = result.status;
  } catch (e) {
    if (request === detailRequest && detailOpen.value && detail.value?.id === id) detailError.value = (e as Error).message;
  }
}
async function stopVision() {
  if (!detail.value || vision.value?.job?.status !== "running" || stoppingVision.value) return;
  stoppingVision.value = true;
  try {
    await api(`/batches/${detail.value.id}/vision/cancel`, { method: "POST" });
    ElMessage.success("已停止识别，正在处理的这一张会完成");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refreshDetail(); stoppingVision.value = false; }
}
async function retryVision() {
  if (!detail.value || !vision.value?.can_retry || startingVision.value) return;
  startingVision.value = true;
  try {
    const result = await api<{ total: number }>(`/batches/${detail.value.id}/vision/retry`, { method: "POST" });
    ElMessage.success(`已提交 ${result.total} 张图片补跑`);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refreshDetail(); startingVision.value = false; }
}
async function recheckVision() {
  const id = detail.value?.id;
  if (!id || !vision.value?.can_recheck || startingVision.value) return;
  try {
    await ElMessageBox.confirm(`对 ${vision.value.legacy_recheck_count} 张旧批次图片重新判定相关性，并为合格图片生成解析。模型调用可能计费。`,
      "按新标准复核旧批次", { confirmButtonText: "开始复核", cancelButtonText: "取消" });
  } catch { return; }
  if (id !== detail.value?.id || !vision.value?.can_recheck || startingVision.value) return;
  startingVision.value = true;
  try {
    const result = await api<{ total: number }>(`/batches/${id}/vision/recheck`, { method: "POST" });
    ElMessage.success(`已提交 ${result.total} 张旧批次图片复核`);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { await refreshDetail(); startingVision.value = false; }
}
function stopPolling(){if(timer.value)window.clearInterval(timer.value);timer.value=undefined;}
async function retry(row:Data){try{await api(`/batches/${detail.value?.id}/sources/${row.source_id}/retry`,{method:"POST"});ElMessage.success("已在本批次重新排队");await load();await refreshDetail();}catch(e){ElMessage.error((e as Error).message);}}
async function deleteBatch(row: Data) {
  try {
    await ElMessageBox.confirm(`删除「${row.name}」后，这个批次里的采集记录和图片会一起删除。来源台账会保留。`, "删除批次", { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" });
  } catch { return; }
  try {
    await api(`/batches/${row.id}`, { method: "DELETE" });
    ElMessage.success("已删除批次");
    if (detail.value?.id === row.id) { detailOpen.value = false; detail.value = null; stopPolling(); }
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
}
async function cancelBatch(row:Data){try{await api(`/batches/${row.id}/cancel`,{method:"POST"});ElMessage.success("已请求取消批次");await load();if(detail.value?.id===row.id)await refreshDetail();}catch(e){ElMessage.error((e as Error).message);}}
function resumeBatch(row: Data) { resumeRow.value = row; }
async function confirmResume(retryFailed: boolean) {
  const row = resumeRow.value;
  if (!row) return;
  resumeRow.value = null;
  try {
    await api(`/batches/${row.id}/resume`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ retry_failed: retryFailed }),
    });
    ElMessage.success(retryFailed ? "已恢复，失败来源会重新尝试" : "已恢复未完成的部分");
    await load();
    if (detail.value?.id === row.id) await refreshDetail();
  } catch (e) { ElMessage.error((e as Error).message); }
}
function batchAction(command: string, row: Data) {
  if (command === "cancel") void cancelBatch(row);
  else if (command === "resume") void resumeBatch(row);
  else if (command === "records") void router.push("/records?batch_id=" + row.id);
  else if (command === "export") void exportBatch(row);
  else if (command === "project") {
    destination.value = row.project_id || ungrouped;
    movingBatch.value = row;
  }
  else if (command === "delete") void deleteBatch(row);
}
async function loadSources() {
  const request = ++sourceRequest;
  sourcesLoading.value = true;
  sourcesError.value = "";
  const params = new URLSearchParams({ manual_available: "true", q: sourceQuery.value,
    limit: String(sourcePageSize), offset: String((sourcePage.value - 1) * sourcePageSize) });
  try {
    const result = await api<{ items: Data[]; total: number }>(`/sources?${params}`);
    if (request !== sourceRequest) return;
    sources.value = result.items;
    sourceTotal.value = result.total;
  } catch (e) {
    if (request === sourceRequest) sourcesError.value = (e as Error).message;
  } finally {
    if (request === sourceRequest) sourcesLoading.value = false;
  }
}
function searchSources() { sourcePage.value = 1; void loadSources(); }
function selectSources(ids: string[], checked: boolean) {
  const next = new Set(selected.value);
  for (const id of ids) checked ? next.add(id) : next.delete(id);
  selected.value = [...next];
}
function chooseZip(){zipInput.value?.click();}
async function importZip(event:Event){const input=event.target as HTMLInputElement,file=input.files?.[0];if(!file)return;const form=new FormData();form.append("file",file);importing.value=true;try{const result=await api<Data>("/import",{method:"POST",body:form});ElMessage.success(`已导入 ${result.records} 条已有记录`);await load();router.push("/records?batch_id="+result.id);}catch(e){ElMessage.error((e as Error).message);}finally{importing.value=false;input.value="";}}
async function exportBatch(row:Data){try{const res=await fetch(`/api/v1/export/${encodeURIComponent(row.id)}`);if(!res.ok){const body=await res.json().catch(()=>({}));throw new Error(body.detail||`导出失败 (${res.status})`);}const blob=await res.blob(),url=URL.createObjectURL(blob),a=document.createElement("a");a.href=url;a.download=`dataset-${row.id.slice(0,8)}.zip`;a.click();URL.revokeObjectURL(url);}catch(e){ElMessage.error((e as Error).message);}}
onMounted(async () => {
  await load();
  if (route.query.create === "1") {
    await openCreate();
    router.replace("/batches");
  } else if (typeof route.query.batch === "string") {
    const row = rows.value.find(item => item.id === route.query.batch);
    if (row) await show(row);
    router.replace("/batches");
  }
});
onUnmounted(stopPolling);
</script>
<template><div class="page-heading"><div><h1>批次管理</h1><p>探索新图库，跟踪试采、适配器验证和增量采集进度。</p></div><div><input ref="zipInput" type="file" accept=".zip,application/zip" hidden @change="importZip"/><el-button :loading="importing" @click="chooseZip">导入已有数据 ZIP</el-button><el-button @click="load">刷新</el-button><el-button type="primary" @click="openCreate">＋ 新建采集批次</el-button></div></div>
<section class="panel">
  <div class="batch-filters">
    <el-select v-model="projectFilter" filterable aria-label="按项目筛选" class="project-filter">
      <el-option label="全部项目" value="" />
      <el-option v-for="project in projects" :key="project.id" :label="`${project.name}（${project.batch_count}）`" :value="project.id" />
    </el-select>
    <el-button @click="manageProjects = true">项目管理</el-button>
    <el-input v-model="batchQuery" clearable placeholder="搜索批次名称或来源" aria-label="搜索批次" class="batch-query" />
    <el-select v-model="statusFilter" aria-label="按状态筛选" class="status-filter">
      <el-option label="全部状态" value="" />
      <el-option v-for="status in ['queued', 'running', 'partial', 'completed_with_errors', 'no_images', 'completed', 'cancelled', 'imported']"
        :key="status" :label="statusText[status] || status" :value="status" />
    </el-select>
  </div>
  <el-table v-loading="loading" :data="pageRows" row-key="id" :empty-text="rows.length ? '没有符合筛选条件的批次' : '创建批次后可在此查看采集进度'">
    <el-table-column label="批次名称" min-width="180" show-overflow-tooltip>
      <template #default="{row}"><button type="button" class="batch-name" @click="show(row)">{{ row.name }}</button></template>
    </el-table-column>
    <el-table-column v-if="!projectFilter" prop="project_name" label="项目" min-width="120" show-overflow-tooltip />
    <el-table-column prop="source_name" label="学科或来源" min-width="150" show-overflow-tooltip />
    <el-table-column label="方式" width="100"><template #default="{row}">{{ batchKind[row.kind] || (row.status === 'imported' ? '导入' : '手选来源') }}</template></el-table-column>
    <el-table-column label="已入库" width="100"><template #default="{row}">{{ row.target_images ? `${row.total} / ${row.target_images}` : row.total }}</template></el-table-column>
    <el-table-column label="状态" width="106"><template #default="{row}"><el-tag :type="statusType[row.status] || 'info'">{{ statusText[row.status] || row.status }}</el-tag></template></el-table-column>
    <el-table-column label="创建时间" min-width="145"><template #default="{row}">{{ date(row.created_at) }}</template></el-table-column>
    <el-table-column label="操作" width="76" fixed="right">
      <template #default="{row}">
        <el-dropdown trigger="click" @command="(command: string) => batchAction(command, row)">
          <el-button link type="primary">操作</el-button>
          <template #dropdown><el-dropdown-menu>
            <el-dropdown-item v-if="['queued','running'].includes(row.status)" command="cancel">取消</el-dropdown-item>
            <el-dropdown-item v-if="row.status === 'cancelled'" command="resume">恢复</el-dropdown-item>
            <el-dropdown-item command="project">移至项目</el-dropdown-item>
            <el-dropdown-item command="records">审核记录</el-dropdown-item>
            <el-dropdown-item command="export">导出</el-dropdown-item>
            <el-dropdown-item command="delete" divided>删除</el-dropdown-item>
          </el-dropdown-menu></template>
        </el-dropdown>
      </template>
    </el-table-column>
  </el-table>
  <el-pagination v-if="filteredRows.length > batchPageSize" v-model:current-page="batchPage" :page-size="batchPageSize"
    :total="filteredRows.length" layout="total, prev, pager, next" class="batch-pagination" />
</section>
<el-dialog v-model="manageProjects" title="项目管理" width="min(640px, calc(100vw - 32px))" align-center class="workspace-dialog">
  <div class="project-manage-bar"><el-button type="primary" @click="editProject()">新建项目</el-button></div>
  <el-table :data="projects" empty-text="还没有项目">
    <el-table-column prop="name" label="项目名称" min-width="180" show-overflow-tooltip />
    <el-table-column prop="batch_count" label="批次数" width="90" />
    <el-table-column label="操作" width="150">
      <template #default="{ row }">
        <template v-if="row.id !== ungrouped">
          <el-button link type="primary" @click="editProject(row)">重命名</el-button>
          <el-button link type="danger" :disabled="savingProject" @click="removeProject(row)">删除</el-button>
        </template>
        <span v-else class="muted">系统项目</span>
      </template>
    </el-table-column>
  </el-table>
</el-dialog>
<el-dialog v-model="projectDialog" :title="editingProject ? '重命名项目' : '新建项目'" width="min(420px, calc(100vw - 32px))" align-center append-to-body>
  <el-form label-position="top" @submit.prevent="saveProject">
    <el-form-item label="项目名称"><el-input v-model="projectName" maxlength="120" /></el-form-item>
  </el-form>
  <template #footer><el-button @click="projectDialog = false">取消</el-button><el-button type="primary" :loading="savingProject" :disabled="!projectName.trim()" @click="saveProject">保存</el-button></template>
</el-dialog>
<el-dialog :model-value="movingBatch !== null" title="移至项目" width="min(420px, calc(100vw - 32px))" align-center @close="movingBatch = null">
  <el-form label-position="top">
    <el-form-item :label="movingBatch?.name || '目标项目'">
      <el-select v-model="destination" filterable aria-label="目标项目" style="width:100%">
        <el-option v-for="project in projects" :key="project.id" :label="project.name" :value="project.id" />
      </el-select>
    </el-form-item>
  </el-form>
  <template #footer><el-button @click="movingBatch = null">取消</el-button><el-button type="primary" :loading="savingProject" :disabled="destination === movingBatch?.project_id" @click="moveBatch">移动</el-button></template>
</el-dialog>
<el-dialog v-model="open" title="新建采集批次" width="min(680px, calc(100vw - 32px))" align-center class="workspace-dialog">
  <el-radio-group v-model="createMode" class="create-mode" @change="createMode === 'manual' && loadSources()">
    <el-radio-button value="discovery">自主探索</el-radio-button>
    <el-radio-button value="manual">手选来源</el-radio-button>
  </el-radio-group>
  <p class="muted">找到来源后直接采集。入口上的栏目和下一页会一直跟到没有新页面，或达到图片目标。搜索和视觉处理可能产生模型费用。</p>
  <el-form label-position="top">
    <el-form-item label="所属项目">
      <el-select v-model="batchProject" filterable style="width:100%">
        <el-option v-for="project in projects" :key="project.id" :label="project.name" :value="project.id" />
      </el-select>
    </el-form-item>
    <el-form-item label="批次名称"><el-input v-model="batchName" placeholder="可留空自动生成"/></el-form-item>
    <el-form-item label="目标图片数">
      <el-input-number v-model="targetImages" :min="0" :precision="0" :step="10" />
      <p class="muted target-help">合格入库的图片达到这个数量后停止本批次。填 0 表示不限制。</p>
    </el-form-item>
    <template v-if="createMode === 'discovery'">
      <el-form-item label="目标学科">
        <el-select v-model="discipline" filterable clearable placeholder="默认优先补齐重点学科" style="width:100%">
          <el-option v-for="subject in discoveryConfig?.subjects || []" :key="subject" :label="subject" :value="subject" />
        </el-select>
      </el-form-item>
      <el-form-item label="探索主题"><el-input v-model="topic" maxlength="200" placeholder="可选，例如工程制图中的剖视图" /></el-form-item>
      <el-form-item label="目标新图库数">
        <el-input-number v-model="targetSources" :min="1" :precision="0" />
        <p class="muted target-help">首次有合格图片入库的图库计入目标，含已登记后补做首采的图库。达到目标或连续三轮没有新候选时结束。</p>
      </el-form-item>
    </template>
    <el-form-item v-else label="选择来源">
      <div class="source-selection">
        <el-input v-model="sourceQuery" clearable placeholder="搜索来源名称、学科或图像类型" @input="searchSources" />
        <el-button size="small" :disabled="!sources.length || sourcesLoading || !!sourcesError" @click="selectSources(sources.map(s => s.id), true)">选中本页</el-button>
        <el-button size="small" :disabled="!sources.length || sourcesLoading || !!sourcesError" @click="selectSources(sources.map(s => s.id), false)">取消本页</el-button>
        <el-button size="small" :disabled="!selected.length" @click="selected = []">清空所有勾选</el-button>
        <span class="muted">已选 {{ selected.length }} 个，换页后保留</span>
      </div>
      <el-table v-loading="sourcesLoading" :data="sources" row-key="id" max-height="340" empty-text="没有匹配的可选来源">
        <el-table-column label="选择" width="68"><template #default="{row}">
          <el-checkbox :model-value="selectedIds.has(row.id)" :aria-label="`选择 ${row.name}`" :disabled="sourcesLoading || !!sourcesError"
            @change="(value: unknown) => selectSources([row.id], Boolean(value))" />
        </template></el-table-column>
        <el-table-column prop="name" label="来源名称" min-width="175" show-overflow-tooltip />
        <el-table-column prop="category" label="类别" min-width="110" show-overflow-tooltip />
        <el-table-column prop="collected_count" label="已采集" width="84" />
      </el-table>
      <el-pagination v-if="sourceTotal > sourcePageSize" v-model:current-page="sourcePage" :page-size="sourcePageSize"
        :total="sourceTotal" layout="total, prev, pager, next, jumper" @current-change="loadSources" />
    </el-form-item>
  </el-form>
  <el-alert v-if="createMode === 'discovery' && discoveryConfig && !discoveryConfig.search_verified" type="warning" :closable="false" show-icon>
    <template #title>自主探索需要通过网页搜索检查。<router-link to="/settings">打开设置</router-link></template>
  </el-alert>
  <template v-if="createMode === 'manual'">
  <el-alert v-if="sourcesError" :title="sourcesError" type="error" :closable="false" />
  <el-alert v-else-if="!sourceQuery && !sourcesLoading && !sources.length" title="目录中暂无可手选来源。可自主探索或导入来源 XLSX。" type="info" :closable="false"/>
  </template>
  <template #footer>
    <el-button @click="open=false">取消</el-button>
    <el-button v-if="createMode === 'discovery'" type="primary" :loading="busy" :disabled="!discoveryConfig?.search_verified || !validTarget" @click="createDiscovery">开始探索</el-button>
    <el-button v-if="createMode === 'manual' && sourcesError" @click="loadSources">重新加载</el-button>
    <el-button v-else-if="createMode === 'manual'" type="primary" :loading="busy" :disabled="sourcesLoading || !selected.length" @click="create">启动采集</el-button>
  </template>
</el-dialog>
<el-dialog v-model="detailOpen" title="批次运行详情" width="min(1080px, calc(100vw - 32px))" align-center class="workspace-dialog" @close="stopPolling">
  <template v-if="detail">
    <h3>{{detail.name}}</h3>
    <p class="muted">{{ detail.project_name || '未分组' }} · 已入库 {{ detail.collected_images ?? detail.total ?? 0 }} 张<span v-if="detail.target_images"> / 目标 {{ detail.target_images }} 张</span></p>
    <el-alert v-if="detailError" :title="detailError" type="error" :closable="false" />
    <el-alert v-if="detail.discovery?.detail" :title="detail.discovery.detail"
      :type="detail.discovery.accepted_sources >= detail.discovery.target_sources && detail.status === 'completed' ? 'success' : 'warning'" :closable="false" />
    <section v-if="detail.discovery?.kind === 'discovery'" class="discovery-results">
      <div class="section-heading">
        <h3>探索结果</h3>
        <span class="muted">{{ detail.discovery.discipline || '重点学科' }}{{ detail.discovery.topic ? ` · ${detail.discovery.topic}` : '' }} · 已采集 {{ detail.discovery.accepted_sources }} / {{ detail.discovery.target_sources }} 个图库 · 已搜索 {{ detail.discovery.search_rounds }} 轮</span>
      </div>
      <el-table :data="detail.discovery.candidates" empty-text="等待搜索结果">
        <el-table-column label="图库入口与搜索出处" min-width="240" show-overflow-tooltip>
          <template #default="{row}"><a :href="row.url" target="_blank" rel="noopener noreferrer">{{ row.url }}</a><br />
            <a :href="row.origin_url" target="_blank" rel="noopener noreferrer" class="muted">搜索出处 ↗</a></template>
        </el-table-column>
        <el-table-column label="结果" width="120"><template #default="{row}"><el-tag effect="plain">{{ candidateLabels[row.state] || row.state }}</el-tag></template></el-table-column>
        <el-table-column prop="detail" label="说明" min-width="200" show-overflow-tooltip />
      </el-table>
      <el-pagination v-if="detail.discovery.candidate_total > detailPageSize" v-model:current-page="candidatePage"
        :page-size="detailPageSize" :total="detail.discovery.candidate_total" layout="total, prev, pager, next" @change="refreshDetail" />
    </section>
    <el-table :data="detail.source_tasks||[]"><el-table-column label="来源" min-width="180" show-overflow-tooltip><template #default="{row}"><a v-if="sourceHref(row.url)" class="batch-name" :href="sourceHref(row.url)" target="_blank" rel="noopener noreferrer">{{ row.name }}</a><span v-else>{{ row.name }}</span></template></el-table-column><el-table-column prop="stage" label="阶段" width="120"/><el-table-column label="状态" width="120"><template #default="{row}"><el-tag :type="statusType[row.status]||'info'">{{statusText[row.status] || row.status}}</el-tag></template></el-table-column><el-table-column prop="progress" label="进度" width="150"><template #default="{row}"><el-progress :percentage="row.progress||0"/></template></el-table-column><el-table-column prop="collected_count" label="已入库" width="82"/><el-table-column prop="error" label="错误/说明" min-width="230" show-overflow-tooltip/><el-table-column label="操作" width="100"><template #default="{row}"><el-button v-if="['failed', 'partial'].includes(row.status)" link type="primary" :disabled="vision?.job?.status==='running'" @click="retry(row)">{{ row.status === 'partial' ? '继续采集' : '重试来源' }}</el-button></template></el-table-column></el-table>
    <el-pagination v-if="detail.source_total > detailPageSize" v-model:current-page="taskPage"
      :page-size="detailPageSize" :total="detail.source_total" layout="total, prev, pager, next" @change="refreshDetail" />
    <section v-if="vision && (Object.keys(vision.counts).length || vision.job || vision.legacy_recheck_count)" class="vision-section" aria-label="AI 处理">
      <div class="vision-heading"><h3>AI 处理</h3><div>
        <el-button v-if="vision.legacy_recheck_count" :loading="startingVision" :disabled="!vision.can_recheck || !!detailError" @click="recheckVision">按新标准复核旧批次（{{ vision.legacy_recheck_count }}）</el-button>
        <el-button v-if="vision.job?.status === 'running'" type="danger" plain :loading="stoppingVision" @click="stopVision">停止识别</el-button>
        <el-button type="primary" :icon="RefreshRight" :loading="startingVision" :disabled="!vision.can_retry || !!detailError" @click="retryVision">一键补跑 AI</el-button>
      </div></div>
      <el-alert v-if="vision.review_running" title="该批次有图片正在图文审核中批量处理" type="info" :closable="false" />
      <dl class="vision-counts"><div v-for="key in visionStates" v-show="!key.endsWith('_running') || vision.counts[key]" :key="key"><dt>{{ visionLabels[key] }}</dt><dd>{{ vision.counts[key] || 0 }}</dd></div></dl>
      <div v-if="vision.job" class="vision-progress" aria-live="polite">
        <span>{{ vision.job.kind === 'recheck' ? '旧批次复核' : '补跑' }}{{ vision.job.status === 'running' ? '中' : vision.job.status === 'completed' ? '结束' : vision.job.status === 'cancelled' ? '已停止' : '中断' }}：{{ vision.job.processed }} / {{ vision.job.total }}</span>
        <el-progress :percentage="visionPercent" :show-text="false" :status="vision.job.status === 'failed' ? 'exception' : undefined" />
      </div>
      <el-alert v-if="vision.job?.error" :title="vision.job.error" type="error" :closable="false" />
      <el-table v-if="vision.failures.length" :data="vision.failures" max-height="240" aria-label="AI 失败记录">
        <el-table-column prop="file" label="图片" min-width="160" show-overflow-tooltip />
        <el-table-column label="失败步骤" width="104"><template #default="{ row }">{{ visionLabels[row.state as VisionState] }}</template></el-table-column>
        <el-table-column prop="error" label="失败原因" min-width="240" />
      </el-table>
      <p v-if="visionFailed > vision.failures.length" class="muted">按文件名显示前 {{ vision.failures.length }} 条，共 {{ visionFailed }} 条失败记录。</p>
    </section>
    <h3 style="margin-top:28px">执行事件</h3><el-timeline><el-timeline-item v-for="e in events" :key="e.id" :timestamp="date(e.created_at)" :type="e.status==='failed'?'danger':e.status==='succeeded'?'success':'primary'"><b>{{e.stage}} · {{e.status}}</b><p>{{e.detail}}</p></el-timeline-item></el-timeline>
  </template>
</el-dialog>
<el-dialog :model-value="resumeRow !== null" title="恢复批次" width="min(480px, calc(100vw - 32px))" align-center @close="resumeRow = null">
  <p>被取消打断的搜索和来源会接着跑，已经入库的图片会保留。搜索和视觉模型可能继续计费。</p>
  <template #footer>
    <el-button @click="resumeRow = null">取消</el-button>
    <el-button @click="confirmResume(false)">只继续未完成</el-button>
    <el-button type="primary" @click="confirmResume(true)">清除失败并重试</el-button>
  </template>
</el-dialog></template>

<style scoped>
.batch-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 16px; }
.batch-filters .el-button + .el-button { margin-left: 0; }
.project-filter { width: 200px; }
.project-manage-bar { display: flex; justify-content: flex-end; margin-bottom: 12px; }
.batch-query { width: 220px; }
.status-filter { width: 128px; }
.batch-pagination { margin-top: 16px; }
.create-mode { margin-bottom: 4px; }
.batch-name { background: none; border: 0; padding: 0; color: #438fe1; font: inherit; cursor: pointer; text-align: left; }
.batch-name:hover { text-decoration: underline; }
.discovery-results { margin: 16px 0; }
.discovery-results .section-heading { margin-bottom: 4px; }
.source-selection { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:10px; }
.target-help { margin: 0 0 0 12px; }
.vision-section{margin-top:24px}
.vision-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.vision-counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(80px,1fr));gap:12px;margin:12px 0}
.vision-counts div{padding:8px 0;border-top:1px solid var(--el-border-color-light)}
.vision-counts dt{font-size:13px;color:var(--el-text-color-secondary)}
.vision-counts dd{font-size:20px;margin:4px 0 0;font-variant-numeric:tabular-nums}
.vision-progress{display:grid;gap:8px;margin-bottom:12px}
</style>
