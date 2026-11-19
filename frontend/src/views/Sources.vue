<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { api, type Data } from "../api";
const q = ref(""), category = ref(""), data = ref<Data>({ items: [], total: 0, categories: [] }), input = ref<HTMLInputElement>(), loading = ref(false), importing = ref(false);
const editOpen = ref(false), editing = ref<Data | null>(null), editForm = ref({ extra_hosts: "", access_policy: "auto" }), savingEdit = ref(false);
const panelRef = ref<HTMLElement | null>(null), toolbarRef = ref<HTMLElement | null>(null), tableHeight = ref(420);
function measureTable() {
  const panel = panelRef.value, toolbar = toolbarRef.value;
  if (!panel || !toolbar) return;
  const panelRect = panel.getBoundingClientRect(), toolbarRect = toolbar.getBoundingClientRect();
  const toolbarGap = 20, panelPadding = 14, slack = 6;
  tableHeight.value = Math.max(240, Math.floor(panelRect.bottom - toolbarRect.bottom - toolbarGap - panelPadding - slack));
}
const query = computed(() => `/sources?q=${encodeURIComponent(q.value)}&category=${encodeURIComponent(category.value)}&limit=1000`);
async function load() { loading.value = true; try { data.value = await api(query.value); } catch (e) { ElMessage.error((e as Error).message); } finally { loading.value = false; await nextTick(); measureTable(); } }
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
watch([q, category], load);
onMounted(() => { load(); window.addEventListener("resize", measureTable); });
onBeforeUnmount(() => window.removeEventListener("resize", measureTable));
</script>
<template><div class="page-heading"><div><h1>来源目录</h1><p>从来源表导入候选来源，逐条查看学科覆盖、图像类型、获取方式与许可提示。</p></div><div><input ref="input" type="file" accept=".xlsx" hidden @change="importWorkbook"/><el-button type="primary" :loading="importing" @click="choose">＋ 导入来源 XLSX</el-button></div></div><el-alert title="任意来源都会尝试采集：批次的子 Agent 会为每个来源现场生成适配策略（HTML / JSON 列表 / sitemap）。需登录、验证码或付费的来源会记录真实硬失败原因，许可核验在复核与导出阶段把关，不执行模型生成的任意代码。" type="info" :closable="false" class="import-hint"/><section ref="panelRef" class="panel catalog-panel"><div ref="toolbarRef" class="toolbar catalog-toolbar"><el-input v-model="q" clearable placeholder="搜索来源、学科、类型或许可" style="max-width:360px"/><el-select v-model="category" clearable placeholder="全部来源类别" style="width:220px"><el-option v-for="item in data.categories" :key="item" :label="item" :value="item"/></el-select><span class="muted">{{ data.total || 0 }} 个来源</span></div><el-table v-loading="loading" :data="data.items || []" :height="tableHeight" class="catalog-table"><el-table-column prop="category" label="类别" min-width="130"/><el-table-column prop="name" label="来源名称" min-width="230"/><el-table-column prop="disciplines" label="学科覆盖" min-width="220" show-overflow-tooltip/><el-table-column prop="image_types" label="图像类型" min-width="170" show-overflow-tooltip/><el-table-column prop="license" label="许可提示" min-width="180" show-overflow-tooltip/>
<el-table-column label="采集策略" min-width="170"><template #default="{ row }"><el-tag :type="policyType(row.access_policy)" size="small">{{ policyText(row.access_policy) }}</el-tag><div v-if="row.extra_hosts" class="muted" :title="row.extra_hosts">媒体域 {{ row.extra_hosts }}</div><el-button link type="primary" size="small" @click="openEdit(row)">调整</el-button></template></el-table-column>
<el-table-column label="采集历史" min-width="190"><template #default="{ row }"><el-tag :type="row.has_been_collected ? 'success' : 'info'" size="small">{{ row.has_been_collected ? '已采集' : '未采集' }}</el-tag><span class="history-count">{{ row.collected_count }} 张</span><span v-if="row.duplicate_count" class="muted">· 重复跳过 {{ row.duplicate_count }}</span><div v-if="row.last_collected_at" class="muted">最近 {{ new Date(row.last_collected_at).toLocaleDateString() }}</div></template></el-table-column><el-table-column prop="priority" label="优先级" width="110"/><el-table-column label="入口" min-width="140"><template #default="{ row }"><template v-if="entryLinks(row.url).length"><a v-for="(url, index) in entryLinks(row.url)" :key="url" :href="url" target="_blank" rel="noopener noreferrer" class="text-link">{{ entryLinks(row.url).length > 1 ? `入口 ${index + 1} ↗` : '打开 ↗' }}</a></template><span v-else class="muted" :title="row.url || '未提供网址'">{{ row.url || '未提供网址' }}</span></template></el-table-column><el-table-column prop="acquisition" label="获取方式" min-width="220" show-overflow-tooltip/><template #empty><el-empty :image-size="70" description="导入 docs 中的图片来源 XLSX 开始建立候选来源目录"/></template></el-table></section>
<el-dialog v-model="editOpen" title="采集策略" width="min(480px, calc(100vw - 32px))" align-center class="workspace-dialog"><p class="muted">{{ editing?.name }}</p><el-form label-position="top"><el-form-item label="采集方式"><el-select v-model="editForm.access_policy" style="width:100%"><el-option label="自动尝试（默认）" value="auto"/><el-option label="带凭据采集（已配置会话时使用）" value="credentials"/><el-option label="仅人工接入" value="manual"/></el-select><div class="field-help">仅人工会把该来源标记为不自动采集；其余两项都会进入采集尝试。</div></el-form-item><el-form-item label="额外媒体域"><el-input v-model="editForm.extra_hosts" placeholder="cdn.example.com,img.example.com"/><div class="field-help">用于图片托管在独立 CDN 域名的来源，逗号分隔，仅允许公网地址。</div></el-form-item></el-form><template #footer><el-button @click="editOpen=false">取消</el-button><el-button type="primary" :loading="savingEdit" @click="saveEdit">保存</el-button></template></el-dialog>
</template>

<style scoped>.history-count{margin-left:8px;font-weight:600}.muted{font-size:12px}.field-help{font-size:12px;color:var(--el-text-color-secondary);margin-top:4px}</style>
