<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { api, date, type Data } from "../api";
const q = ref(""), category = ref(""), gallery = ref(""), collected = ref(""), data = ref<Data>({ items: [], total: 0, categories: [] }), input = ref<HTMLInputElement>(), loading = ref(false), importing = ref(false), resuming = ref(false);
const page = ref(1), pageSize = 50;
let loadRequest = 0;
const editOpen = ref(false), editing = ref<Data | null>(null), editForm = ref({ extra_hosts: "", access_policy: "auto" }), savingEdit = ref(false);
const router = useRouter();
const galleryOpen = ref(false), galleryRow = ref<Data | null>(null), galleryBusy = ref(false);
const gallerySubjects = ref<string[]>([]), gallerySubject = ref("");
const galleryLabels: Record<string, string> = { legacy: "待验证", testing: "验证中", validated: "已验证", ready: "可续采", failed: "需检查", alias: "已合并" };
const resultLabels: Record<string, string> = { succeeded: "已入库", partial: "可从断点继续", failed: "失败", no_images: "无新增" };
const canResume = computed(() => ["ready", "validated"].includes(galleryRow.value?.gallery?.state));
function canResumeRow(row: Data) { return ["ready", "validated"].includes(row.gallery?.state); }
async function openGallery(row: Data) {
  galleryRow.value = row;
  gallerySubject.value = row.gallery?.subject || "";
  galleryOpen.value = true;
  if (!row.gallery || gallerySubjects.value.length) return;
  try { gallerySubjects.value = (await api("/settings/discovery")).subjects; }
  catch (e) { ElMessage.error((e as Error).message); }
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
const panelRef = ref<HTMLElement | null>(null), toolbarRef = ref<HTMLElement | null>(null), tableHeight = ref(420);
function measureTable() {
  const panel = panelRef.value, toolbar = toolbarRef.value;
  if (!panel || !toolbar) return;
  const panelRect = panel.getBoundingClientRect(), toolbarRect = toolbar.getBoundingClientRect();
  const toolbarGap = 20, panelPadding = 14, slack = data.value.total > pageSize ? 50 : 6;
  tableHeight.value = Math.max(240, Math.floor(panelRect.bottom - toolbarRect.bottom - toolbarGap - panelPadding - slack));
}
async function load() {
  const request = ++loadRequest;
  const params = new URLSearchParams({ q: q.value, category: category.value, gallery: gallery.value, collected: collected.value,
    limit: String(pageSize), offset: String((page.value - 1) * pageSize) });
  loading.value = true;
  try {
    const result = await api(`/sources?${params}`);
    if (request === loadRequest) data.value = result;
  } catch (e) {
    if (request === loadRequest) ElMessage.error((e as Error).message);
  } finally {
    if (request === loadRequest) { loading.value = false; await nextTick(); measureTable(); }
  }
}
function choose() { input.value?.click(); }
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
async function importWorkbook(event: Event) { const target = event.target as HTMLInputElement, file = target.files?.[0]; if (!file) return; const body = new FormData(); body.append("file", file); importing.value = true; try { const result = await api<Data>("/sources/import", { method: "POST", body }); ElMessage.success(`已导入/更新 ${result.imported} 条来源`); await load(); } catch (e) { ElMessage.error((e as Error).message); } finally { importing.value = false; target.value = ""; } }
watch([q, category, gallery, collected], () => { page.value = 1; void load(); });
onMounted(() => { load(); window.addEventListener("resize", measureTable); });
onBeforeUnmount(() => window.removeEventListener("resize", measureTable));
</script>
<template><div class="page-heading"><div><h1>来源台账</h1><p>查看 Agent 发现的图库、验证证据和下一次续采，也可导入手选来源。</p></div><div><input ref="input" type="file" accept=".xlsx" hidden @change="importWorkbook"/><el-button type="primary" :loading="importing" @click="choose">＋ 导入来源 XLSX</el-button></div></div><section ref="panelRef" class="panel catalog-panel"><div ref="toolbarRef" class="toolbar catalog-toolbar"><el-input v-model="q" clearable placeholder="搜索来源、学科、类型或许可" style="max-width:280px"/><el-select v-model="category" clearable placeholder="全部来源类别" style="width:180px"><el-option v-for="item in data.categories" :key="item" :label="item" :value="item"/></el-select><el-select v-model="gallery" clearable placeholder="全部图库状态" style="width:150px"><el-option label="可续采" value="ready"/><el-option label="已验证" value="validated"/><el-option label="验证中" value="testing"/><el-option label="需检查" value="failed"/><el-option label="待验证" value="legacy"/><el-option label="已合并" value="alias"/><el-option label="目录候选" value="none"/></el-select><el-select v-model="collected" clearable placeholder="全部采集情况" style="width:140px"><el-option label="已采集" value="yes"/><el-option label="未采集" value="no"/></el-select><el-button type="primary" plain :loading="resuming" @click="resumeReady">续采可续采来源</el-button><span class="muted">{{ data.total || 0 }} 个来源</span></div><el-table v-loading="loading" :data="data.items || []" :height="tableHeight" class="catalog-table"><el-table-column prop="category" label="类别" min-width="130"/><el-table-column prop="name" label="来源名称" min-width="230"/><el-table-column label="图库与续采" min-width="220">
  <template #default="{ row }">
    <div class="gallery-entry" @click="openGallery(row)">
      <div class="gallery-cell">
        <button type="button" class="gallery-status">{{ row.gallery ? (galleryLabels[row.gallery.state] || row.gallery.state) : '目录候选' }}</button>
        <el-button v-if="canResumeRow(row)" size="small" type="primary" :disabled="!!row.gallery.active" @click.stop="resumeRow(row)">续采</el-button>
      </div>
      <div class="muted" v-if="row.gallery?.active">任务运行中或排队中</div>
      <div class="muted" v-else-if="row.gallery?.paused">定期续采已暂停</div>
      <div class="muted" v-else-if="row.gallery?.next_at">到期 {{ date(row.gallery.next_at) }}</div>
    </div>
  </template>
</el-table-column><el-table-column prop="disciplines" label="学科覆盖" min-width="220" show-overflow-tooltip/><el-table-column prop="image_types" label="图像类型" min-width="170" show-overflow-tooltip/><el-table-column prop="license" label="许可提示" min-width="180" show-overflow-tooltip/>
<el-table-column label="采集策略" min-width="170"><template #default="{ row }"><el-tag :type="policyType(row.access_policy)" size="small">{{ policyText(row.access_policy) }}</el-tag><div v-if="row.extra_hosts" class="muted" :title="row.extra_hosts">媒体域 {{ row.extra_hosts }}</div><el-button link type="primary" size="small" @click="openEdit(row)">调整</el-button></template></el-table-column>
<el-table-column label="采集历史" min-width="190"><template #default="{ row }"><el-tag :type="row.has_been_collected ? 'success' : 'info'" size="small">{{ row.has_been_collected ? '已采集' : '未采集' }}</el-tag><span class="history-count">{{ row.collected_count }} 张</span><span v-if="row.duplicate_count" class="muted">· 重复跳过 {{ row.duplicate_count }}</span><div v-if="row.last_collected_at" class="muted">最近 {{ new Date(row.last_collected_at).toLocaleDateString() }}</div></template></el-table-column><el-table-column prop="priority" label="优先级" width="110"/><el-table-column label="入口" min-width="140"><template #default="{ row }"><template v-if="entryLinks(row.url).length"><a v-for="(url, index) in entryLinks(row.url)" :key="url" :href="url" target="_blank" rel="noopener noreferrer" class="text-link">{{ entryLinks(row.url).length > 1 ? `入口 ${index + 1} ↗` : '打开 ↗' }}</a></template><span v-else class="muted" :title="row.url || '未提供网址'">{{ row.url || '未提供网址' }}</span></template></el-table-column><el-table-column prop="acquisition" label="获取方式" min-width="220" show-overflow-tooltip/><template #empty><el-empty :image-size="70" description="自主探索发现的图库和导入的候选来源会显示在这里"/></template></el-table>
  <el-pagination v-if="data.total > pageSize" class="catalog-pagination" v-model:current-page="page"
    :page-size="pageSize" :total="data.total" layout="total, prev, pager, next, jumper" @change="load" />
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
    <el-form v-if="galleryRow.gallery.state !== 'alias'" label-position="top" class="gallery-validation">
      <el-form-item label="重新验证使用的学科">
        <el-select v-model="gallerySubject" filterable placeholder="选择学科">
          <el-option v-for="subject in gallerySubjects" :key="subject" :value="subject" :label="subject" />
        </el-select>
      </el-form-item>
    </el-form>
  </template>
  <template #footer>
    <el-button @click="galleryOpen = false">关闭</el-button>
    <el-button v-if="canResume" :loading="galleryBusy" @click="toggleGallery">{{ galleryRow?.gallery.paused ? '恢复定期续采' : '暂停定期续采' }}</el-button>
    <el-button v-if="galleryRow?.gallery && galleryRow.gallery.state !== 'alias'" :disabled="!gallerySubject || galleryRow.gallery.active" :loading="galleryBusy" @click="queueGallery(true)">重新验证</el-button>
    <el-button v-if="canResume" type="primary" :disabled="galleryRow?.gallery.active" :loading="galleryBusy" @click="queueGallery(false)">立即续采</el-button>
  </template>
</el-dialog>
</template>

<style scoped>
.catalog-pagination { margin-top: 10px; }
.gallery-meta { display: flex; gap: 16px; margin: 12px 0; }
.gallery-validation { margin-top: 12px; }
.history-count{margin-left:8px;font-weight:600}.muted{font-size:12px}.field-help{font-size:12px;color:var(--el-text-color-secondary);margin-top:4px}
.gallery-entry{cursor:pointer}.gallery-cell{display:flex;align-items:center;gap:8px}.gallery-status{border:0;background:transparent;padding:4px 0;color:#438fe1;cursor:pointer;font:inherit;text-align:left}.gallery-status:hover{text-decoration:underline}</style>
