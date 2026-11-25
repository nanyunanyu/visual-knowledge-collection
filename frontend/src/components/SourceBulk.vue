<script setup lang="ts">
import { computed, ref } from "vue";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { ArrowDown } from "@element-plus/icons-vue";
import { api } from "../api";

const actions = { create_batch: "新建采集批次", run_now: "立即续采", pause: "暂停定期续采", resume: "恢复定期续采", set_policy: "修改采集策略" } as const;
type Action = keyof typeof actions;
type Selection = { ids: string[] } | { filters: { q: string; category: string; gallery: string; collected: string }; excluded: string[] };
type Skipped = { id: string; name: string; reason: string };
type Preview = { id: string; selected: number; eligible: number; skipped: Skipped[] };
type Result = { selected: number; applied: number; skipped: Skipped[]; batch_ids: string[] };
defineProps<{ disabled: boolean; selection: Selection }>();
const emit = defineEmits<{ changed: [] }>();
const router = useRouter();
const open = ref(false), busy = ref(false), error = ref(""), action = ref<Action>("create_batch"), scope = ref<Selection>();
const name = ref(""), target = ref(0), project = ref("ungrouped"), projects = ref<{ id: string; name: string }[]>([]);
const creatingProject = ref(false), projectName = ref(""), savingProject = ref(false);
const policy = ref<"keep" | "auto" | "credentials" | "manual">("keep"), hostsMode = ref<"keep" | "replace" | "clear">("keep"), hosts = ref("");
const preview = ref<Preview>(), result = ref<Result>(), skipPage = ref(1), skipSize = 20;
const skipped = computed(() => result.value?.skipped || preview.value?.skipped || []);
const pageRows = computed(() => skipped.value.slice((skipPage.value - 1) * skipSize, skipPage.value * skipSize));
const canPreview = computed(() => action.value !== "set_policy" || (policy.value !== "keep" || hostsMode.value !== "keep") &&
  (hostsMode.value !== "replace" || !!hosts.value.trim()));

async function start(value: Action, selection: Selection) {
  action.value = value; scope.value = selection; error.value = ""; preview.value = undefined; result.value = undefined;
  name.value = ""; target.value = 0; project.value = "ungrouped"; policy.value = "keep"; hostsMode.value = "keep"; hosts.value = "";
  open.value = true;
  if (value === "create_batch") {
    try { projects.value = await api("/projects"); }
    catch (e) { error.value = (e as Error).message; }
  } else if (value !== "set_policy") await requestPreview();
}

async function requestPreview() {
  if (busy.value || !canPreview.value) return;
  busy.value = true; error.value = ""; skipPage.value = 1;
  try {
    preview.value = await api<Preview>("/sources/bulk/preview", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
        action: action.value, selection: scope.value, name: name.value, target_images: target.value || 0, project_id: project.value,
        access_policy: policy.value === "keep" ? null : policy.value, hosts_mode: hostsMode.value, extra_hosts: hosts.value,
      }),
    });
  } catch (e) { error.value = (e as Error).message; }
  finally { busy.value = false; }
}

async function apply() {
  if (!preview.value?.eligible || busy.value || result.value) return;
  busy.value = true; error.value = "";
  try {
    result.value = await api<Result>(`/sources/bulk/${encodeURIComponent(preview.value.id)}/execute`, { method: "POST" });
    skipPage.value = 1;
    if (result.value.applied) emit("changed");
  } catch (e) { error.value = (e as Error).message; }
  finally { busy.value = false; }
}

function openNewProject() {
  projectName.value = "";
  creatingProject.value = true;
}
async function saveNewProject() {
  const trimmed = projectName.value.trim();
  if (!trimmed || savingProject.value) return;
  savingProject.value = true;
  try {
    const saved = await api<{ id: string }>("/projects", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: trimmed }),
    });
    projects.value = await api("/projects");
    project.value = saved.id;
    creatingProject.value = false;
    ElMessage.success("项目已创建");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { savingProject.value = false; }
}

async function showBatches() {
  if (!result.value?.batch_ids.length) return;
  open.value = false;
  await router.push({ path: "/batches", query: result.value.batch_ids.length === 1 ? { batch: result.value.batch_ids[0] } : {} });
}
</script>

<template>
  <el-dropdown trigger="click" :disabled="disabled" @command="start($event, selection)">
    <el-button type="primary" :disabled="disabled">批量操作 <el-icon class="el-icon--right"><ArrowDown /></el-icon></el-button>
    <template #dropdown><el-dropdown-menu><el-dropdown-item v-for="(label, key) in actions" :key="key" :command="key">{{ label }}</el-dropdown-item></el-dropdown-menu></template>
  </el-dropdown>

  <el-dialog v-model="open" :title="actions[action]" width="min(620px, calc(100vw - 24px))" class="workspace-dialog" :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy">
    <div v-loading="busy" class="bulk-content">
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <el-form v-if="!preview && action === 'create_batch'" label-position="top" @submit.prevent="requestPreview">
        <el-form-item label="批次名称"><el-input v-model="name" maxlength="200" placeholder="留空自动命名" /></el-form-item>
        <div class="bulk-form-row">
          <el-form-item label="所属项目"><el-select v-model="project" filterable style="width:100%"><el-option v-for="item in projects" :key="item.id" :label="item.name" :value="item.id" /><template #footer><el-button link type="primary" @click="openNewProject">新建项目</el-button></template></el-select></el-form-item>
          <el-form-item label="目标图片数"><el-input-number v-model="target" :min="0" :max="1000000" :precision="0" /><span class="muted bulk-help">0 表示不限</span></el-form-item>
        </div>
      </el-form>
      <el-form v-if="!preview && action === 'set_policy'" label-position="top" @submit.prevent="requestPreview">
        <el-form-item label="采集方式"><el-select v-model="policy"><el-option label="保持各来源现值" value="keep"/><el-option label="自动尝试" value="auto"/><el-option label="带凭据采集" value="credentials"/><el-option label="仅人工接入" value="manual"/></el-select></el-form-item>
        <el-form-item label="额外媒体域"><el-radio-group v-model="hostsMode"><el-radio-button value="keep">保持不变</el-radio-button><el-radio-button value="replace">全部替换</el-radio-button><el-radio-button value="clear">清空</el-radio-button></el-radio-group></el-form-item>
        <el-form-item v-if="hostsMode === 'replace'" label="替换为"><el-input v-model="hosts" placeholder="cdn.example.com, img.example.com" maxlength="1000" /></el-form-item>
      </el-form>
      <template v-if="preview">
        <div class="bulk-summary" aria-live="polite"><span>选中 <b>{{ preview.selected }}</b></span><span>{{ result ? '已处理' : '符合条件' }} <b>{{ result ? result.applied : preview.eligible }}</b></span><span>{{ result ? '已跳过' : '将跳过' }} <b>{{ skipped.length }}</b></span></div>
        <el-table v-if="skipped.length" :data="pageRows" max-height="285" row-key="id">
          <el-table-column label="跳过的来源" prop="name" min-width="140" show-overflow-tooltip />
          <el-table-column label="原因" prop="reason" min-width="160" show-overflow-tooltip />
        </el-table>
        <el-pagination v-if="skipped.length > skipSize" v-model:current-page="skipPage" :page-size="skipSize" :total="skipped.length" layout="prev, pager, next" />
      </template>
    </div>
    <template #footer>
      <el-button :disabled="busy" @click="open = false">{{ result || preview?.eligible === 0 ? '关闭' : '取消' }}</el-button>
      <el-button v-if="result?.batch_ids.length" type="primary" @click="showBatches">查看采集批次</el-button>
      <el-button v-else-if="!preview" type="primary" :loading="busy" :disabled="!canPreview" @click="requestPreview">预览影响范围</el-button>
      <el-button v-else-if="!result && preview.eligible" type="primary" :loading="busy" @click="apply">确认{{ actions[action] }}</el-button>
      <el-button v-if="error && preview && !result" link :disabled="busy" @click="preview = undefined; requestPreview()">重新预览</el-button>
    </template>
  </el-dialog>
  <el-dialog v-model="creatingProject" title="新建项目" width="min(420px, calc(100vw - 32px))" append-to-body align-center>
    <el-form label-position="top" @submit.prevent="saveNewProject">
      <el-form-item label="项目名称"><el-input v-model="projectName" maxlength="120" /></el-form-item>
    </el-form>
    <template #footer><el-button :disabled="savingProject" @click="creatingProject = false">取消</el-button><el-button type="primary" :loading="savingProject" :disabled="!projectName.trim()" @click="saveNewProject">保存</el-button></template>
  </el-dialog>
</template>

<style scoped>
.bulk-content { min-height:32px; }
.bulk-content .el-alert { margin-bottom:12px; }
.bulk-form-row { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
.bulk-form-row :deep(.el-input-number) { max-width:100%; }
.bulk-help { margin-left:7px; }
.bulk-summary { display:flex; flex-wrap:wrap; gap:10px 18px; margin-bottom:10px; }
.bulk-summary b { color:var(--el-text-color-primary); }
.bulk-content .el-pagination { margin-top:10px; }
@media(max-width:420px) { .bulk-form-row { grid-template-columns:1fr; gap:0; } }
</style>
