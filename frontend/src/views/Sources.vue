<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { Search, Upload } from "@element-plus/icons-vue";
import { api, date, type Data } from "../api";
import SourceImports from "../components/SourceImports.vue";
import SourceBulk from "../components/SourceBulk.vue";
const q = ref(""), category = ref(""), gallery = ref(""), collected = ref(""), data = ref<Data>({ items: [], total: 0, categories: [] }), loading = ref(false), resuming = ref(false);
const tab = ref("catalog"), imports = ref<InstanceType<typeof SourceImports>>(), activeImports = ref(0);
const page = ref(1), pageSize = 50;
let loadRequest = 0;
const listError = ref("");
const filters = computed(() => ({ q: q.value.trim(), category: category.value || "", gallery: gallery.value || "", collected: collected.value || "" }));
const query = computed(() => new URLSearchParams({ ...filters.value, limit: String(pageSize), offset: String((page.value - 1) * pageSize) }).toString());
const allMatching = ref(false), selected = ref(new Set<string>()), excluded = ref(new Set<string>());
const selectedCount = computed(() => allMatching.value ? Math.max(0, data.value.total - excluded.value.size) : selected.value.size);
const selection = computed(() => allMatching.value ? { filters: { ...filters.value }, excluded: [...excluded.value] } : { ids: [...selected.value] });
const isSelected = (id: string) => allMatching.value ? !excluded.value.has(id) : selected.value.has(id);
const pageCount = computed(() => (data.value.items as Data[]).filter(row => isSelected(row.id)).length);
const allPage = computed(() => pageCount.value > 0 && pageCount.value === data.value.items.length);
function setSelected(ids: string[], checked: boolean) {
  const set = allMatching.value ? excluded.value : selected.value;
  for (const id of ids) {
    if (checked !== allMatching.value) set.add(id);
    else set.delete(id);
  }
}
function clearSelection() { allMatching.value = false; selected.value.clear(); excluded.value.clear(); }
function selectAll() { clearSelection(); allMatching.value = true; }
const editOpen = ref(false), editing = ref<Data | null>(null), editForm = ref({ extra_hosts: "", access_policy: "auto" }), savingEdit = ref(false);
const router = useRouter();
const galleryOpen = ref(false), galleryRow = ref<Data | null>(null), galleryBusy = ref(false);
const gallerySubjects = ref<string[]>([]), gallerySubject = ref("");
const adapterData = ref<Data | null>(null), adapterLoading = ref(false), selectedVersion = ref<number | null>(null);
const galleryLabels: Record<string, string> = { legacy: "待验证", testing: "验证中", validated: "已验证", ready: "可续采", failed: "需检查", alias: "已合并" };
const resultLabels: Record<string, string> = { succeeded: "已入库", partial: "可从断点继续", failed: "失败", no_images: "无新增" };
const canResume = computed(() => ["ready", "validated"].includes(galleryRow.value?.gallery?.state));
const activeAdapter = computed(() => {
  const versions = (adapterData.value?.versions || []) as Data[];
  return versions.find(v => v.version === selectedVersion.value) || adapterData.value?.current || null;
});
function canResumeRow(row: Data) { return ["ready", "validated"].includes(row.gallery?.state); }
async function loadAdapter(sourceId: string) {
  adapterLoading.value = true;
  adapterData.value = null;
  selectedVersion.value = null;
  try {
    const res = await api<Data>(`/sources/${encodeURIComponent(sourceId)}/adapter`);
    adapterData.value = res;
    selectedVersion.value = res.current?.version || null;
  } catch {
    adapterData.value = null;
  } finally {
    adapterLoading.value = false;
  }
}
async function openGallery(row: Data) {
  galleryRow.value = row;
  gallerySubject.value = row.gallery?.subject || "";
  galleryOpen.value = true;
  if (row.gallery?.adapter_version) void loadAdapter(row.id);
  else { adapterData.value = null; selectedVersion.value = null; }
  if (!row.gallery || gallerySubjects.value.length) return;
  try { gallerySubjects.value = (await api("/settings/discovery")).subjects; }
  catch (e) { ElMessage.error((e as Error).message); }
}
async function toggleAdapterEnabled() {
  if (!galleryRow.value || !adapterData.value?.current || galleryBusy.value) return;
  const next = !adapterData.value.current.enabled;
  galleryBusy.value = true;
  try {
    await api(`/sources/${encodeURIComponent(galleryRow.value.id)}/adapter`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: next, reason: next ? "" : "人工在来源台账停用" }),
    });
    ElMessage.success(next ? "已启用当前采集脚本" : "已停用当前采集脚本");
    await Promise.all([loadAdapter(galleryRow.value.id), load()]);
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { galleryBusy.value = false; }
}
async function copyScript(code: string) {
  try {
    await navigator.clipboard.writeText(code);
    ElMessage.success("脚本代码已复制");
  } catch {
    ElMessage.error("无法复制到剪贴板");
  }
}
async function queueGallery(revalidate: boolean) {
  if (!galleryRow.value || galleryBusy.value) return;
  galleryBusy.value = true;
  try {
    const result = await api<{ id: string }>(`/sources/${encodeURIComponent(galleryRow.value.id)}/run`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ revalidate, discipline: gallerySubject.value }),
    });
    galleryOpen.value = false;
    ElMessage.success(revalidate ? "图库验证已排队" : "增量采集已排队");
    await router.push({ path: "/batches", query: { batch: result.id } });
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { galleryBusy.value = false; }
}
async function resumeRow(row: Data) {
  if (!canResumeRow(row) || row.gallery?.active || galleryBusy.value) return;
  galleryRow.value = row;
  gallerySubject.value = row.gallery?.subject || "";
  await queueGallery(false);
}
async function resumeReady() {
  if (resuming.value) return;
  try {
    await ElMessageBox.confirm("会为每一个可续采、且当前没有任务的图库各开一条增量采集。已经在采集的来源会跳过，已入库的图片也不会重复下载。", "续采可续采来源", { type: "warning", confirmButtonText: "开始续采", cancelButtonText: "取消" });
  } catch { return; }
  resuming.value = true;
  try {
    const result = await api<{ count: number }>("/sources/resume-ready", { method: "POST" });
    if (!result.count) { ElMessage.info("没有可以续采的图库"); return; }
    ElMessage.success(`已为 ${result.count} 个图库排队续采`);
    await router.push("/batches");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { resuming.value = false; }
}
async function toggleGallery() {
  if (!galleryRow.value || galleryBusy.value) return;
  galleryBusy.value = true;
  try {
    const gallery = galleryRow.value.gallery;
    const result = await api<{ paused: boolean }>(`/sources/${encodeURIComponent(galleryRow.value.id)}/schedule`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused: !gallery.paused }),
    });
    gallery.paused = result.paused;
    ElMessage.success(result.paused ? "已暂停该图库的定期续采" : "已恢复该图库的定期续采");
    await load();
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { galleryBusy.value = false; }
}
async function load() {
  const request = ++loadRequest;
  loading.value = true;
  try {
    const result = await api(`/sources?${query.value}`);
    if (request !== loadRequest) return;
    const lastPage = Math.max(1, Math.ceil(result.total / pageSize));
    if (page.value > lastPage) { page.value = lastPage; return; }
    data.value = result;
    listError.value = "";
  } catch (e) {
    if (request === loadRequest) listError.value = (e as Error).message;
  } finally { if (request === loadRequest) loading.value = false; }
}
function entryLinks(value: unknown): string[] {
  const raw = String(value || "").trim();
  if (!raw) return [];
  const matches = [...raw.matchAll(/https?:\/\/[^\s，,、；;）)】]+/gi)]
    .map((match) => match[0].replace(/[.,，、；;。)）】]+$/g, ""));
  if (matches.length) return [...new Set(matches)];
  if (/^(?:[a-z0-9-]+\.)+[a-z]{2,}(?:\/[^\s]*)?$/i.test(raw)) return [`https://${raw}`];
  return [];
}
function policyText(value: unknown) { const policy = String(value || "auto"); return policy === "manual" ? "仅人工" : policy === "credentials" ? "带凭据" : "自动尝试"; }
function policyType(value: unknown) { const policy = String(value || "auto"); return policy === "manual" ? "info" : policy === "credentials" ? "warning" : "success"; }
function openEdit(row: Data) { editing.value = row; editForm.value = { extra_hosts: row.extra_hosts || "", access_policy: row.access_policy || "auto" }; editOpen.value = true; }
async function saveEdit() {
  if (!editing.value) return;
  savingEdit.value = true;
  try {
    await api(`/sources/${encodeURIComponent(editing.value.id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(editForm.value) });
    ElMessage.success("采集策略已保存"); editOpen.value = false; await load();
  } catch (e) { ElMessage.error((e as Error).message); } finally { savingEdit.value = false; }
}
watch(filters, () => { page.value = 1; clearSelection(); }, { flush: "sync" });
watch(query, () => void load());
watch(tab, value => { if (value === "catalog") void load(); });
onMounted(() => void load());
onBeforeUnmount(() => { ++loadRequest; });
</script>
<template>
<div class="page-heading source-heading"><h1>来源台账</h1><el-button type="primary" :icon="Upload" @click="imports?.choose()">导入来源</el-button></div>
<el-tabs v-model="tab" class="source-tabs" aria-label="来源视图">
  <el-tab-pane label="来源台账" name="catalog" />
  <el-tab-pane name="imports"><template #label>导入任务<span v-if="activeImports" class="active-imports">{{ activeImports }}</span></template></el-tab-pane>
</el-tabs>
<SourceImports ref="imports" :visible="tab === 'imports'" @uploaded="tab = 'imports'" @changed="load" @active="activeImports = $event" />
<section v-show="tab === 'catalog'" class="panel catalog-panel" aria-label="来源列表">
  <div class="toolbar catalog-toolbar">
    <el-input v-model="q" :prefix-icon="Search" clearable maxlength="500" placeholder="搜索来源、学科、类型、许可或入口链接" aria-label="搜索来源" class="catalog-search" />
    <el-select v-model="category" clearable placeholder="全部类别" aria-label="来源类别" class="catalog-filter"><el-option v-for="item in data.categories" :key="item" :label="item" :value="item"/></el-select>
    <el-select v-model="gallery" clearable placeholder="图库状态" aria-label="图库状态" class="catalog-filter"><el-option v-for="(label, state) in galleryLabels" :key="state" :label="label" :value="state"/><el-option label="目录候选" value="none"/></el-select>
    <el-select v-model="collected" clearable placeholder="采集情况" aria-label="采集情况" class="catalog-filter"><el-option label="已采集" value="yes"/><el-option label="未采集" value="no"/></el-select>
  </div>
  <div class="catalog-bulk">
    <span class="catalog-count" aria-live="polite">{{ data.total || 0 }} 个来源<span v-if="allMatching || selectedCount"> · 已选 {{ selectedCount }} 个</span><span v-if="allMatching && excluded.size"> · 排除 {{ excluded.size }} 个</span></span>
    <el-button v-if="!allMatching && data.total" link type="primary" :disabled="loading || !!listError" @click="selectAll">全选筛选结果</el-button>
    <el-button v-if="allMatching || selectedCount" link @click="clearSelection">清除选择</el-button>
    <div class="catalog-actions"><el-button plain :loading="resuming" @click="resumeReady">续采所有可续采图库</el-button><SourceBulk :disabled="!selectedCount || loading || !!listError" :selection="selection" @changed="load" /></div>
  </div>
  <el-alert v-if="listError" :title="listError" type="error" :closable="false" />
  <div class="catalog-table-wrap">
  <el-table v-loading="loading" :data="data.items || []" row-key="id" height="100%" class="catalog-table">
    <el-table-column width="48" align="center" fixed>
      <template #header><el-checkbox aria-label="全选本页" :model-value="allPage" :indeterminate="pageCount > 0 && !allPage" :disabled="loading || !data.items.length || !!listError" @change="setSelected(data.items.map((row: Data) => row.id), Boolean($event))" /></template>
      <template #default="{ row }"><el-checkbox :aria-label="`选择 ${row.name}`" :model-value="isSelected(row.id)" :disabled="loading || !!listError" @change="setSelected([row.id], Boolean($event))" /></template>
    </el-table-column>
    <el-table-column prop="name" label="来源名称" min-width="188" show-overflow-tooltip/><el-table-column prop="category" label="类别" min-width="112" show-overflow-tooltip/><el-table-column label="图库与续采" min-width="210">
  <template #default="{ row }">
    <div class="gallery-entry" @click="openGallery(row)">
      <div class="gallery-cell">
        <button type="button" class="gallery-status">{{ row.gallery ? (galleryLabels[row.gallery.state] || row.gallery.state) : '目录候选' }}</button>
        <el-tag v-if="row.gallery?.adapter_kind === 'python_script'" size="small" :type="row.gallery.adapter_enabled === false ? 'danger' : 'info'">{{ row.gallery.adapter_enabled === false ? '脚本已停用' : `脚本 v${row.gallery.adapter_version}` }}</el-tag>
        <el-button v-if="canResumeRow(row)" size="small" type="primary" :disabled="!!row.gallery.active || row.gallery.adapter_enabled === false" @click.stop="resumeRow(row)">续采</el-button>
      </div>
      <div class="muted" v-if="row.gallery?.active">任务运行中或排队中</div>
      <div class="muted" v-else-if="row.gallery?.paused">定期续采已暂停</div>
      <div class="muted" v-else-if="row.gallery?.next_at">到期 {{ date(row.gallery.next_at) }}</div>
    </div>
  </template>
</el-table-column><el-table-column prop="disciplines" label="学科覆盖" min-width="220" show-overflow-tooltip/><el-table-column prop="image_types" label="图像类型" min-width="170" show-overflow-tooltip/><el-table-column prop="license" label="许可提示" min-width="180" show-overflow-tooltip/>
<el-table-column label="采集策略" min-width="170"><template #default="{ row }"><el-tag :type="policyType(row.access_policy)" size="small">{{ policyText(row.access_policy) }}</el-tag><div v-if="row.extra_hosts" class="muted" :title="row.extra_hosts">媒体域 {{ row.extra_hosts }}</div><el-button link type="primary" size="small" @click="openEdit(row)">调整</el-button></template></el-table-column>
<el-table-column label="采集历史" min-width="190"><template #default="{ row }"><el-tag :type="row.has_been_collected ? 'success' : 'info'" size="small">{{ row.has_been_collected ? '已采集' : '未采集' }}</el-tag><span class="history-count">{{ row.collected_count }} 张</span><span v-if="row.duplicate_count" class="muted">· 重复跳过 {{ row.duplicate_count }}</span><div v-if="row.last_collected_at" class="muted">最近 {{ new Date(row.last_collected_at).toLocaleDateString() }}</div></template></el-table-column><el-table-column prop="priority" label="优先级" width="110"/><el-table-column label="入口" min-width="140"><template #default="{ row }"><template v-if="entryLinks(row.url).length"><a v-for="(url, index) in entryLinks(row.url)" :key="url" :href="url" target="_blank" rel="noopener noreferrer" class="text-link">{{ entryLinks(row.url).length > 1 ? `入口 ${index + 1} ↗` : '打开 ↗' }}</a></template><span v-else class="muted" :title="row.url || '未提供网址'">{{ row.url || '未提供网址' }}</span></template></el-table-column><el-table-column prop="acquisition" label="获取方式" min-width="220" show-overflow-tooltip/><template #empty><el-empty :image-size="70" description="自主探索发现的图库和导入的候选来源会显示在这里"/></template></el-table>
  </div>
  <el-pagination v-if="data.total > pageSize" class="catalog-pagination" v-model:current-page="page"
    :page-size="pageSize" :total="data.total" :pager-count="5" layout="prev, pager, next" />
</section>
<el-dialog v-model="editOpen" title="采集策略" width="min(480px, calc(100vw - 32px))" align-center class="workspace-dialog"><p class="muted">{{ editing?.name }}</p><el-form label-position="top"><el-form-item label="采集方式"><el-select v-model="editForm.access_policy" style="width:100%"><el-option label="自动尝试（默认）" value="auto"/><el-option label="带凭据采集（已配置会话时使用）" value="credentials"/><el-option label="仅人工接入" value="manual"/></el-select><div class="field-help">仅人工会把该来源标记为不自动采集；其余两项都会进入采集尝试。</div></el-form-item><el-form-item label="额外媒体域"><el-input v-model="editForm.extra_hosts" placeholder="cdn.example.com,img.example.com"/><div class="field-help">用于图片托管在独立 CDN 域名的来源，逗号分隔，仅允许公网地址。</div></el-form-item></el-form><template #footer><el-button @click="editOpen=false">取消</el-button><el-button type="primary" :loading="savingEdit" @click="saveEdit">保存</el-button></template></el-dialog>
<el-dialog v-model="galleryOpen" title="图库详情" width="min(680px, calc(100vw - 32px))" class="workspace-dialog">
  <template v-if="galleryRow && !galleryRow.gallery">
    <h3>{{ galleryRow.name }}</h3>
    <p>这个来源还没有验证成图库，不能从这里续采。可以在批次管理里手选它开始采集。</p>
  </template>
  <template v-else-if="galleryRow?.gallery">
    <h3>{{ galleryRow.name }}</h3>
    <div class="gallery-meta">
      <a :href="galleryRow.gallery.canonical_url" target="_blank" rel="noopener noreferrer">规范入口 ↗</a>
      <a v-if="galleryRow.gallery.origin_url" :href="galleryRow.gallery.origin_url" target="_blank" rel="noopener noreferrer">搜索出处 ↗</a>
      <a v-if="galleryRow.gallery.license_url" :href="galleryRow.gallery.license_url" target="_blank" rel="noopener noreferrer">许可线索 ↗</a>
    </div>
    <el-descriptions :column="2" border>
      <el-descriptions-item label="验证状态">{{ galleryLabels[galleryRow.gallery.state] }}</el-descriptions-item>
      <el-descriptions-item label="适配器">{{ galleryRow.gallery.adapter_version ? `v${galleryRow.gallery.adapter_version}` : '待验证' }}</el-descriptions-item>
      <el-descriptions-item label="上次运行">{{ date(galleryRow.gallery.last_at) }} {{ resultLabels[galleryRow.gallery.last_result] || '' }}</el-descriptions-item>
      <el-descriptions-item label="下次到期">{{ galleryRow.gallery.paused ? '已暂停' : date(galleryRow.gallery.next_at) }}</el-descriptions-item>
    </el-descriptions>
    <p v-if="galleryRow.gallery.detail" class="muted">{{ galleryRow.gallery.detail }}</p>
    <el-table v-if="galleryRow.gallery.validation.length" :data="galleryRow.gallery.validation" class="gallery-validation">
      <el-table-column label="样本" width="95"><template #default="{ row, $index }"><a :href="row.url" target="_blank" rel="noopener noreferrer">原图 {{ $index + 1 }} ↗</a></template></el-table-column>
      <el-table-column label="判定" width="100"><template #default="{ row }">{{ row.status === 'pass' ? '通过' : '未通过' }}</template></el-table-column>
      <el-table-column prop="reason" label="验证依据" min-width="180" />
    </el-table>
    <div v-if="galleryRow.gallery.adapter_version" v-loading="adapterLoading" class="adapter-box">
      <div class="adapter-head">
        <strong>采集脚本与策略</strong>
        <div class="adapter-actions">
          <el-select v-if="(adapterData?.versions?.length || 0) > 1" v-model="selectedVersion" size="small" style="width:110px">
            <el-option v-for="ver in (adapterData?.versions || [])" :key="ver.version" :label="`v${ver.version}`" :value="ver.version" />
          </el-select>
          <el-tag v-if="adapterData?.current" size="small" :type="adapterData.current.enabled ? 'success' : 'danger'">{{ adapterData.current.enabled ? '已启用' : '已停用' }}</el-tag>
          <el-button v-if="adapterData?.current" size="small" :type="adapterData.current.enabled ? 'danger' : 'primary'" plain :loading="galleryBusy" @click="toggleAdapterEnabled">{{ adapterData.current.enabled ? '停用脚本' : '启用脚本' }}</el-button>
        </div>
      </div>
      <p v-if="activeAdapter?.strategy_summary" class="muted">{{ activeAdapter.strategy_summary }}</p>
      <p v-if="activeAdapter?.disabled_reason" class="muted">停用说明：{{ activeAdapter.disabled_reason }}</p>
      <div v-if="activeAdapter?.script_code" class="script-wrap">
        <div class="script-bar"><span class="muted">Python/Playwright 脚本（v{{ activeAdapter.version }}）</span><el-button link type="primary" size="small" @click="copyScript(activeAdapter.script_code)">复制脚本</el-button></div>
        <pre class="script-code"><code>{{ activeAdapter.script_code }}</code></pre>
      </div>
    </div>
    <el-form v-if="galleryRow.gallery.state !== 'alias'" label-position="top" class="gallery-validation">
      <el-form-item label="重新验证使用的学科">
        <el-select v-model="gallerySubject" filterable placeholder="选择学科（可选）" clearable>
          <el-option v-for="subject in gallerySubjects" :key="subject" :value="subject" :label="subject" />
        </el-select>
      </el-form-item>
    </el-form>
  </template>
  <template #footer>
    <el-button @click="galleryOpen = false">关闭</el-button>
    <el-button v-if="canResume" :loading="galleryBusy" @click="toggleGallery">{{ galleryRow?.gallery.paused ? '恢复定期续采' : '暂停定期续采' }}</el-button>
    <el-button v-if="galleryRow?.gallery && galleryRow.gallery.state !== 'alias'" :disabled="galleryRow.gallery.active" :loading="galleryBusy" @click="queueGallery(true)">重新验证</el-button>
    <el-button v-if="canResume" type="primary" :disabled="galleryRow?.gallery.active || adapterData?.current?.enabled === false" :loading="galleryBusy" @click="queueGallery(false)">立即续采</el-button>
  </template>
</el-dialog>
</template>

<style scoped>
.source-heading { flex-direction:row; align-items:center; margin-bottom:12px; }
.source-heading h1 { margin:0; letter-spacing:0; }
.source-tabs { flex-shrink:0; }
.source-tabs :deep(.el-tabs__header) { margin:0 0 14px; }
.source-tabs :deep(.el-tabs__content) { display:none; }
.active-imports { margin-left:8px; font-size:11px; color:var(--el-color-primary); }
.catalog-toolbar { margin-bottom:10px; gap:8px; }
.catalog-search { width:min(100%, 270px); }
.catalog-filter { width:136px; }
.catalog-bulk { display:flex; flex-shrink:0; align-items:center; flex-wrap:wrap; gap:8px; min-height:43px; margin-bottom:8px; }
.catalog-count { font-size:13px; color:var(--el-text-color-regular); }
.catalog-actions { display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin-left:auto; }
.catalog-bulk .el-button { margin-left:0; }
.catalog-table-wrap { flex:1; min-height:150px; }
.catalog-panel { min-height:310px; }
.catalog-pagination { margin-top: 10px; }
.gallery-meta { display: flex; gap: 16px; margin: 12px 0; }
.gallery-validation { margin-top: 12px; }
.history-count{margin-left:8px;font-weight:600}.muted{font-size:12px}.field-help{font-size:12px;color:var(--el-text-color-secondary);margin-top:4px}
.gallery-entry{cursor:pointer}.gallery-cell{display:flex;align-items:center;gap:8px}.gallery-status{border:0;background:transparent;padding:4px 0;color:var(--el-color-primary);cursor:pointer;font:inherit;text-align:left}.gallery-status:hover{text-decoration:underline}
.adapter-box{margin-top:14px;padding:12px;border:1px solid var(--el-border-color-light);border-radius:8px;background:var(--el-fill-color-lighter)}
.adapter-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;flex-wrap:wrap}
.adapter-actions{display:flex;align-items:center;gap:8px}
.script-wrap{margin-top:8px}
.script-bar{display:flex;align-items:center;justify-content:space-between;margin-bottom:4px}
.script-code{margin:0;padding:10px;max-height:260px;overflow:auto;border-radius:6px;background:#101824;color:#e4edf7;font-size:12px;line-height:1.5;white-space:pre-wrap;word-break:break-word}
@media(max-width:800px) { .catalog-search { width:100%; } .catalog-filter { flex:1 1 105px; } .catalog-actions { margin-left:0; } }
</style>
