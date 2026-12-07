<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { api, type CollectorConfig, type Data, type PromptItem, type PromptPlaceholder, type PromptsConfig } from "../api";
type Kind = "agent" | "vision" | "audit";
type Model = { id: string };
type Action = "models" | "test" | "save";
const state=ref<Data|null>(null),error=ref(""),loading=ref(false);
const agent=ref({base_url:"https://api.openai.com/v1",api_key:"",clear_api_key:false,main_agent_model:"",sub_agent_model:"",reasoning_effort:"high"});
const vision=ref({base_url:"https://api.openai.com/v1",api_key:"",clear_api_key:false,model:"",reasoning_effort:"high"});
const audit=ref({base_url:"",api_key:"",clear_api_key:false,model:"",reasoning_effort:"",using_vision_fallback:true,effective_model:"",effective_base_url:"",effective_reasoning_effort:"high"});
const models = ref<Record<Kind, Model[]>>({agent: [], vision: [], audit: []});
const connectionErrors = ref<Record<Kind, string>>({agent: "", vision: "", audit: ""});
const fetched = ref<Record<Kind, boolean>>({agent: false, vision: false, audit: false});
const pending = ref<Record<Kind, Action | null>>({agent: null, vision: null, audit: null});
const busy = computed(() => !!(pending.value.agent || pending.value.vision || pending.value.audit));
const collector = ref<CollectorConfig>({
  policy: "open", allow_private_hosts: false,
  max_image_mib: 20, resolution_mode: "any",
  custom_long_edge: 1280, custom_short_edge: 720,
});
const collectorSaving = ref(false);
const promptItems = ref<PromptItem[]>([]);
const promptDrafts = ref<Record<string, string>>({});
const promptMaxLength = ref(20000);
const promptGroup = ref<"vision" | "agent">("vision");
const promptsSaving = ref(false);
const promptError = ref("");
const discovery = ref<Data | null>(null);
const checkingSearch = ref(false);
const savingSchedule = ref(false);
const searchError = ref("");
async function checkSearch() {
  checkingSearch.value = true;
  searchError.value = "";
  try {
    const result = await api<{ sources: number }>("/settings/discovery/search-check", { method: "POST" });
    if (discovery.value) discovery.value.search_verified = true;
    ElMessage.success(`网页搜索检查通过，返回 ${result.sources} 个出处`);
  } catch (e) {
    searchError.value = (e as Error).message;
    discovery.value = await api("/settings/discovery").catch(() => discovery.value);
  } finally { checkingSearch.value = false; }
}
async function saveSchedule() {
  if (!discovery.value) return;
  savingSchedule.value = true;
  try {
    discovery.value = await api("/settings/discovery", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ weekly_enabled: discovery.value.weekly_enabled }),
    });
    ElMessage.success("续采设置已保存");
  } catch (e) { ElMessage.error((e as Error).message); }
  finally { savingSchedule.value = false; }
}
const forms = { agent, vision, audit };
function applyProfile(kind: Kind, profile: Data) {
  if (state.value) state.value[kind] = profile;
  Object.assign(forms[kind].value, profile, {api_key: "", clear_api_key: false});
}
function applyPrompts(config?: PromptsConfig) {
  if (!config) return;
  promptItems.value = config.items;
  promptMaxLength.value = config.max_length || 20000;
  const nextDrafts: Record<string, string> = {};
  for (const item of config.items) nextDrafts[item.key] = item.value;
  promptDrafts.value = nextDrafts;
  if (state.value) state.value.prompts = config;
}
const visiblePrompts = computed(() => promptItems.value.filter(item => item.group === promptGroup.value));
const promptSavedCustomCount = computed(() => promptItems.value.filter(item => item.is_custom).length);
const promptDirty = computed(() => promptItems.value.some(item => (promptDrafts.value[item.key] ?? "") !== item.value));
const promptHasNonDefault = computed(() =>
  promptItems.value.some(item => item.is_custom || (promptDrafts.value[item.key] ?? "").trim() !== item.default.trim()),
);
function promptDirtyItem(item: PromptItem) {
  return (promptDrafts.value[item.key] ?? "") !== item.value;
}
function promptChangedFromDefault(item: PromptItem) {
  return item.is_custom || (promptDrafts.value[item.key] ?? "").trim() !== item.default.trim();
}
function missingPlaceholders(item: PromptItem): PromptPlaceholder[] {
  const text = promptDrafts.value[item.key] ?? "";
  return item.placeholders.filter(placeholder => placeholder.suggested && !text.includes(placeholder.token));
}
function insertPlaceholder(key: string, token: string) {
  promptDrafts.value[key] = `${promptDrafts.value[key] ?? ""}${token}`;
}
async function load() {
  loading.value = true;
  try {
    const loaded = await api<Data>("/settings");
    state.value = loaded;
    discovery.value = loaded.discovery;
    applyProfile("agent", loaded.agent);
    applyProfile("vision", loaded.vision);
    if (loaded.audit) applyProfile("audit", loaded.audit);
    Object.assign(collector.value, loaded.collector || {});
    applyPrompts(loaded.prompts);
    promptError.value = "";
    error.value = "";
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    loading.value = false;
  }
}
function suggestModels(kind: Kind) {
  return (query: string) => models.value[kind].filter(({id}) => id.toLowerCase().includes(query.trim().toLowerCase()));
}
const agentSuggestions = suggestModels("agent"), visionSuggestions = suggestModels("vision"), auditSuggestions = suggestModels("audit");
for (const kind of ["agent", "vision", "audit"] as const) {
  watch(() => [forms[kind].value.base_url, forms[kind].value.api_key, forms[kind].value.clear_api_key], () => {
    models.value[kind] = [];
    fetched.value[kind] = false;
    connectionErrors.value[kind] = "";
  });
}

async function configure(kind: Kind, action: Action) {
  const form = forms[kind].value;
  connectionErrors.value[kind] = "";
  const effectiveBase = form.base_url.trim() || (kind === "audit" ? vision.value.base_url.trim() : "");
  if (!effectiveBase) {
    connectionErrors.value[kind] = "请先填写 Base URL";
    return;
  }
  if (action !== "save" && form.clear_api_key) return;
  const connection = {base_url: form.base_url.trim(), api_key: form.api_key.trim(), clear_api_key: form.clear_api_key};
  const model = kind === "agent" ? agent.value.main_agent_model.trim() : (kind === "vision" ? vision.value.model.trim() : audit.value.model.trim());
  const subModel = agent.value.sub_agent_model.trim();
  if (action !== "models" && kind !== "audit" && !model) {
    ElMessage.error(kind === "agent" ? "请填写主 Agent 模型 ID" : "请填写视觉模型 ID");
    return;
  }
  if (action === "test" && kind === "audit" && !model && !vision.value.model.trim()) {
    ElMessage.error("请填写审核模型 ID 或先配置视觉模型");
    return;
  }
  if (action === "save" && kind === "agent" && !subModel) {
    ElMessage.error("请填写子 Agent 模型 ID");
    return;
  }
  const savePayload = kind === "agent"
    ? {main_agent_model: model, sub_agent_model: subModel, reasoning_effort: agent.value.reasoning_effort}
    : kind === "vision"
      ? {model, reasoning_effort: vision.value.reasoning_effort}
      : {model, reasoning_effort: audit.value.reasoning_effort};
  const testPayload = kind === "agent"
    ? {model, sub_agent_model: subModel, reasoning_effort: agent.value.reasoning_effort}
    : kind === "vision"
      ? {model, reasoning_effort: vision.value.reasoning_effort}
      : {model, ...(audit.value.reasoning_effort ? {reasoning_effort: audit.value.reasoning_effort} : {})};
  const fields = action === "save" ? savePayload : action === "test" ? testPayload : {};
  const suffix = action === "save" ? "" : `/${action}`;
  pending.value[kind] = action;
  try {
    const result = await api<Data>(`/settings/${kind}${suffix}`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...connection, ...fields}),
    });
    if (action === "models") {
      models.value[kind] = result.models;
      fetched.value[kind] = true;
      if (models.value[kind].length) ElMessage.success(`获取到 ${models.value[kind].length} 个模型`);
      else ElMessage.warning("服务未列出模型，可手动输入模型 ID 检查连接");
    } else if (action === "test") {
      ElMessage.success(result.message);
    } else {
      applyProfile(kind, result);
      if (kind === "agent") discovery.value = await api("/settings/discovery");
      if (kind === "vision") {
        const refreshed = await api<Data>("/settings");
        if (refreshed.audit) applyProfile("audit", refreshed.audit);
      }
      ElMessage.success("配置已保存，密钥不会回显");
    }
  } catch (e) {
    connectionErrors.value[kind] = (e as Error).message;
  } finally {
    pending.value[kind] = null;
  }
}
async function saveCollector() {
  const fields = collector.value;
  const validEdges = Number.isInteger(fields.custom_long_edge) && Number.isInteger(fields.custom_short_edge)
    && fields.custom_long_edge >= fields.custom_short_edge;
  const payload = fields.resolution_mode === "custom" || validEdges
    ? fields : {...fields, custom_long_edge: 1280, custom_short_edge: 720};
  if (![payload.max_image_mib, payload.custom_long_edge, payload.custom_short_edge].every(Number.isInteger)) {
    ElMessage.error("请填写采集策略中的数值项");
    return;
  }
  if (payload.custom_short_edge > payload.custom_long_edge) {
    ElMessage.error("自定义分辨率的短边不能大于长边");
    return;
  }
  collectorSaving.value = true;
  try {
    collector.value = await api<CollectorConfig>("/settings/collector", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
    });
    ElMessage.success("采集策略已保存");
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    collectorSaving.value = false;
  }
}
async function savePrompts() {
  promptError.value = "";
  const payload: Record<string, string> = {};
  for (const item of promptItems.value) {
    const text = (promptDrafts.value[item.key] ?? "").trim();
    if (!text) {
      promptGroup.value = item.group;
      promptError.value = `「${item.title}」不能为空`;
      return;
    }
    if (text.length > promptMaxLength.value) {
      promptGroup.value = item.group;
      promptError.value = `「${item.title}」不能超过 ${promptMaxLength.value} 个字符`;
      return;
    }
    payload[item.key] = text;
  }
  promptsSaving.value = true;
  try {
    const updated = await api<PromptsConfig>("/settings/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompts: payload }),
    });
    applyPrompts(updated);
    ElMessage.success("提示词配置已保存");
  } catch (e) {
    promptError.value = (e as Error).message;
  } finally {
    promptsSaving.value = false;
  }
}
async function resetSinglePrompt(item: PromptItem) {
  promptError.value = "";
  if (!item.is_custom) {
    promptDrafts.value[item.key] = item.default;
    return;
  }
  promptsSaving.value = true;
  try {
    const updated = await api<PromptsConfig>("/settings/prompts/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: item.key }),
    });
    const preserved = { ...promptDrafts.value, [item.key]: item.default };
    applyPrompts(updated);
    for (const entry of updated.items) {
      if (entry.key !== item.key && preserved[entry.key] !== undefined) promptDrafts.value[entry.key] = preserved[entry.key];
    }
    ElMessage.success(`「${item.title}」已恢复默认`);
  } catch (e) {
    promptError.value = (e as Error).message;
  } finally {
    promptsSaving.value = false;
  }
}
async function resetAllPrompts() {
  try {
    await ElMessageBox.confirm("确定将全部提示词恢复为系统默认模板吗？未保存的编辑也会被重置。", "恢复默认提示词", {
      type: "warning",
      confirmButtonText: "恢复默认",
      cancelButtonText: "取消",
    });
  } catch {
    return;
  }
  promptError.value = "";
  promptsSaving.value = true;
  try {
    const updated = await api<PromptsConfig>("/settings/prompts/reset", { method: "POST" });
    applyPrompts(updated);
    ElMessage.success("已恢复全部默认提示词");
  } catch (e) {
    promptError.value = (e as Error).message;
  } finally {
    promptsSaving.value = false;
  }
}
onMounted(load);
</script>
<template>
  <div class="page-heading"><div><h1>设置</h1><p>分别配置 Codex 主/子 Agent 与低成本视觉模型，密钥加密保存在本机。</p></div><el-button :loading="loading" :disabled="busy || collectorSaving || promptsSaving" @click="load">重新加载</el-button></div>
  <el-alert v-if="error" :title="error" type="error" :closable="false" />
  <el-alert v-if="state&&!state.codex_cli_available" title="当前未检测到 Codex CLI。如网关不支持直连函数调用兜底，请安装 Codex CLI 并重启后端。" type="warning" :closable="false" class="import-hint" />
  <el-alert v-if="state&&state.sandbox_configured&&!state.sandbox_available" title="脚本隔离沙箱服务当前不可用，请检查 script-sandbox 与 egress-proxy 容器状态。" type="warning" :closable="false" class="import-hint" />
  <section class="panel provider-form"><div class="section-heading"><div><h2>Agent 模型连接 · Codex Responses</h2><p>主 Agent 调度批次；每个子 Agent 只负责一个采集源。</p></div><el-tag :type="state?.agent?.configured?'success':'warning'">{{state?.agent?.configured?'已配置':'未配置'}}</el-tag></div>
    <el-form label-position="top" :disabled="loading || !!pending.agent" @submit.prevent>
      <el-form-item label="Base URL"><el-input v-model="agent.base_url" placeholder="https://api.openai.com/v1" /></el-form-item>
      <el-form-item label="API Key"><el-input v-model="agent.api_key" :disabled="agent.clear_api_key" type="password" show-password autocomplete="new-password" :placeholder="state?.agent?.api_key_configured?'留空保留现有密钥':'输入 Agent API Key'"/><div class="field-help">已保存的密钥不会回显。</div><el-checkbox v-if="state?.agent?.api_key_configured" v-model="agent.clear_api_key" @change="agent.api_key = ''">清除已保存的密钥</el-checkbox></el-form-item>
      <el-form-item label="主 Agent 模型"><div class="model-picker"><el-autocomplete v-model="agent.main_agent_model" :fetch-suggestions="agentSuggestions" value-key="id" placeholder="输入或选择模型 ID"/><el-button :loading="pending.agent==='models'" :disabled="agent.clear_api_key" @click="configure('agent', 'models')">获取模型</el-button></div></el-form-item>
      <el-form-item label="子 Agent 模型"><el-autocomplete class="model-input" v-model="agent.sub_agent_model" :fetch-suggestions="agentSuggestions" value-key="id" placeholder="可与主 Agent 使用相同模型"/></el-form-item>
      <el-form-item label="Agent 思考强度"><el-select v-model="agent.reasoning_effort" style="width:100%"><el-option label="Minimal · 最低" value="minimal"/><el-option label="Low · 较低" value="low"/><el-option label="Medium · 中等" value="medium"/><el-option label="High · 较高（默认）" value="high"/><el-option label="XHigh · 最高" value="xhigh"/></el-select><div class="field-help">同时用于主 Agent 和采集源子 Agent。部分网关或模型只支持部分档位。保存后请重新检查网页搜索。</div></el-form-item>
      <p class="field-help">获取模型使用当前填写的连接，无需先保存。模型 ID 可直接输入。检查连接会实际调用模型，可能计费。</p>
      <p v-if="fetched.agent" class="field-help">{{ models.agent.length ? `已获取 ${models.agent.length} 个可选模型` : '接口未返回可用模型，请手动输入模型 ID' }}</p>
      <el-alert v-if="connectionErrors.agent" :title="connectionErrors.agent" type="error" :closable="false" show-icon class="connection-error" />
      <div class="toolbar"><el-button :loading="pending.agent==='test'" :disabled="agent.clear_api_key" @click="configure('agent', 'test')">检查连接</el-button><el-button type="primary" :loading="pending.agent==='save'" @click="configure('agent', 'save')">保存 Agent 配置</el-button></div>
    </el-form>
  </section>
  <section class="panel provider-form"><div class="section-heading"><div><h2>视觉模型连接</h2><p>用于图片审核与中文知识点生成，可选低成本或免费视觉模型服务。</p></div><el-tag :type="state?.vision?.configured?'success':'warning'">{{state?.vision?.configured?'已配置':'未配置'}}</el-tag></div>
    <el-form label-position="top" :disabled="loading || !!pending.vision" @submit.prevent>
      <el-form-item label="Base URL"><el-input v-model="vision.base_url" placeholder="https://api.openai.com/v1"/></el-form-item>
      <el-form-item label="API Key"><el-input v-model="vision.api_key" :disabled="vision.clear_api_key" type="password" show-password autocomplete="new-password" :placeholder="state?.vision?.api_key_configured?'留空保留现有密钥':'输入视觉模型 API Key'"/><div class="field-help">图片内容将发送至此服务进行审核和标注。</div><el-checkbox v-if="state?.vision?.api_key_configured" v-model="vision.clear_api_key" @change="vision.api_key = ''">清除已保存的密钥</el-checkbox></el-form-item>
      <el-form-item label="视觉模型"><div class="model-picker"><el-autocomplete v-model="vision.model" :fetch-suggestions="visionSuggestions" value-key="id" placeholder="输入或选择支持图片输入的模型 ID"/><el-button :loading="pending.vision==='models'" :disabled="vision.clear_api_key" @click="configure('vision', 'models')">获取模型</el-button></div></el-form-item>
      <el-form-item label="视觉思考强度"><el-select v-model="vision.reasoning_effort" style="width:100%"><el-option label="Minimal · 最低" value="minimal"/><el-option label="Low · 较低" value="low"/><el-option label="Medium · 中等" value="medium"/><el-option label="High · 较高（默认）" value="high"/><el-option label="XHigh · 最高" value="xhigh"/></el-select><div class="field-help">用于图片审核和知识点生成。部分网关或模型只支持部分档位。</div></el-form-item>
      <p class="field-help">获取模型失败时仍可手动输入模型 ID。检查连接会发送一张生成的测试图片。检查连接会实际调用模型，可能计费。</p>
      <p v-if="fetched.vision" class="field-help">{{ models.vision.length ? `已获取 ${models.vision.length} 个可选模型` : '接口未返回可用模型，请手动输入模型 ID' }}</p>
      <el-alert v-if="connectionErrors.vision" :title="connectionErrors.vision" type="error" :closable="false" show-icon class="connection-error" />
      <div class="toolbar"><el-button :loading="pending.vision==='test'" :disabled="vision.clear_api_key" @click="configure('vision', 'test')">检查连接</el-button><el-button type="primary" :loading="pending.vision==='save'" @click="configure('vision', 'save')">保存视觉配置</el-button></div>
    </el-form>
  </section>
  <section class="panel provider-form"><div class="section-heading"><div><h2>审核模型连接 · 可选独立配置</h2><p>用于结合原图对生成的知识点进行阻断项核查；模型留空时默认复用上方视觉模型。</p></div><el-tag :type="audit.using_vision_fallback ? (state?.audit?.configured ? 'info' : 'warning') : (state?.audit?.configured ? 'success' : 'warning')">{{audit.using_vision_fallback ? (state?.audit?.configured ? '默认复用视觉模型' : '未配置视觉模型') : (state?.audit?.configured ? '独立审核模型' : '待完善密钥')}}</el-tag></div>
    <el-form label-position="top" :disabled="loading || !!pending.audit" @submit.prevent>
      <el-form-item label="Base URL（选填）"><el-input v-model="audit.base_url" :placeholder="vision.base_url ? `留空复用视觉模型地址：${vision.base_url}` : 'https://api.openai.com/v1'"/></el-form-item>
      <el-form-item label="API Key（选填）"><el-input v-model="audit.api_key" :disabled="audit.clear_api_key" type="password" show-password autocomplete="new-password" :placeholder="state?.audit?.api_key_configured ? '留空保留现有审核密钥' : '留空且地址相同时复用视觉模型密钥'"/><div class="field-help">支持填写真实独立网关密钥；留空且 Base URL 与视觉模型一致时自动复用视觉模型密钥。</div><el-checkbox v-if="state?.audit?.api_key_configured" v-model="audit.clear_api_key" @change="audit.api_key = ''">清除已保存的审核密钥</el-checkbox></el-form-item>
      <el-form-item label="审核模型（选填）"><div class="model-picker"><el-autocomplete v-model="audit.model" :fetch-suggestions="auditSuggestions" value-key="id" :placeholder="vision.model ? `留空默认复用视觉模型：${vision.model}` : '输入或选择审核模型 ID'"/><el-button :loading="pending.audit==='models'" :disabled="audit.clear_api_key" @click="configure('audit', 'models')">获取模型</el-button></div></el-form-item>
      <el-form-item label="审核思考强度"><el-select v-model="audit.reasoning_effort" style="width:100%"><el-option :label="`跟随视觉模型（当前：${state?.vision?.reasoning_effort || 'high'}）`" value=""/><el-option label="Minimal · 最低" value="minimal"/><el-option label="Low · 较低" value="low"/><el-option label="Medium · 中等" value="medium"/><el-option label="High · 较高" value="high"/><el-option label="XHigh · 最高" value="xhigh"/></el-select></el-form-item>
      <p v-if="fetched.audit" class="field-help">{{ models.audit.length ? `已获取 ${models.audit.length} 个可选模型` : '接口未返回可用模型，请手动输入模型 ID' }}</p>
      <el-alert v-if="connectionErrors.audit" :title="connectionErrors.audit" type="error" :closable="false" show-icon class="connection-error" />
      <div class="toolbar"><el-button :loading="pending.audit==='test'" :disabled="audit.clear_api_key" @click="configure('audit', 'test')">检查连接</el-button><el-button type="primary" :loading="pending.audit==='save'" @click="configure('audit', 'save')">保存审核配置</el-button></div>
    </el-form>
  </section>
  <section v-if="discovery" class="panel provider-form">
    <div class="section-heading"><h2>自主探索与续采</h2></div>
    <el-form label-position="top">
      <el-form-item label="主 Agent 网页搜索">
        <div class="discovery-actions">
          <el-tag :type="discovery.search_verified ? 'success' : 'info'">{{ discovery.search_verified ? '检查通过' : '待检查' }}</el-tag>
          <el-button :loading="checkingSearch" :disabled="busy || loading" @click="checkSearch">检查网页搜索</el-button>
        </div>
        <div class="field-help">使用已保存的主 Agent 配置实际搜索一次，可能计费。</div>
      </el-form-item>
      <el-alert v-if="searchError" :title="searchError" type="error" :closable="false" />
      <el-form-item label="每周增量采集">
        <el-switch v-model="discovery.weekly_enabled" :disabled="savingSchedule" />
        <div class="field-help">后端运行时每 7 天更新已验证图库。重启后补跑到期任务，可从来源台账单独暂停。</div>
      </el-form-item>
      <el-button type="primary" :loading="savingSchedule" @click="saveSchedule">保存续采设置</el-button>
    </el-form>
  </section>
  <section class="panel provider-form"><div class="section-heading"><div><h2>采集策略</h2><p>决定采集入口是否按许可/授权状态拦截；默认放开。许可和署名为可选的内部追溯，不作为导出条件。</p></div><el-tag :type="collector.policy==='open'?'success':'warning'">{{collector.policy==='open'?'开放尝试':'严格拦截'}}</el-tag></div>
    <el-form label-position="top" :disabled="loading || collectorSaving" @submit.prevent><el-form-item label="授权判断模式"><el-select v-model="collector.policy" style="width:100%"><el-option label="开放尝试：任意来源都进入采集，失败只记真实硬原因" value="open"/><el-option label="严格拦截：保留旧的申请/采购/授权关键词拦截" value="strict"/></el-select><div class="field-help">此开关只影响采集入口。已通过审核且图片检查通过的记录可以导出，不要求填写许可或署名。</div></el-form-item>
    <div class="collector-grid">
      <el-form-item label="单张图片下载上限 (MiB)"><el-input-number v-model="collector.max_image_mib" :min="1" :max="100" :precision="0" controls-position="right" /></el-form-item>
    </div>
    <el-form-item label="原图最低分辨率">
      <el-select v-model="collector.resolution_mode" class="resolution-select">
        <el-option label="不限分辨率" value="any" />
        <el-option label="720p · 1280 × 720" value="720p" />
        <el-option label="1080p · 1920 × 1080" value="1080p" />
        <el-option label="自定义" value="custom" />
      </el-select>
    </el-form-item>
    <div v-if="collector.resolution_mode === 'custom'" class="collector-grid">
      <el-form-item label="最小长边 (像素)"><el-input-number v-model="collector.custom_long_edge" :min="1" :max="16384" :precision="0" controls-position="right" /></el-form-item>
      <el-form-item label="最小短边 (像素)"><el-input-number v-model="collector.custom_short_edge" :min="1" :max="16384" :precision="0" controls-position="right" /></el-form-item>
    </div>
    <el-form-item label="允许私网 / 本地镜像地址"><el-switch v-model="collector.allow_private_hosts"/><div class="field-help">默认关闭。仅在内网镜像或本地试点需要时开启。</div></el-form-item>
    <div class="toolbar"><el-button type="primary" :loading="collectorSaving" @click="saveCollector">保存采集策略</el-button></div></el-form>
  </section>
  <section v-if="promptItems.length" class="panel provider-form">
    <div class="section-heading">
      <div>
        <h2>提示词配置</h2>
        <p>自定义视觉识图、知识点生成、自动扩写与采集探索提示词；保存后对后续新建任务与重新生成立即生效。</p>
      </div>
      <el-tag :type="promptSavedCustomCount ? 'primary' : 'info'">
        {{ promptSavedCustomCount ? `已自定义 ${promptSavedCustomCount} 项` : "全部默认" }}
      </el-tag>
    </div>
    <el-tabs v-model="promptGroup" class="prompt-tabs">
      <el-tab-pane label="视觉识图与知识点" name="vision" />
      <el-tab-pane label="探索与采集 Agent" name="agent" />
    </el-tabs>
    <el-alert v-if="promptError" :title="promptError" type="error" :closable="false" show-icon class="connection-error" />
    <div v-for="item in visiblePrompts" :key="item.key" class="prompt-card">
      <div class="prompt-card-head">
        <div>
          <div class="prompt-title-row">
            <strong>{{ item.title }}</strong>
            <el-tag v-if="item.is_custom" size="small" type="primary">已自定义</el-tag>
            <el-tag v-if="promptDirtyItem(item)" size="small" type="warning">未保存</el-tag>
          </div>
          <p class="prompt-desc">{{ item.description }}</p>
        </div>
        <el-button size="small" :disabled="loading || promptsSaving || !promptChangedFromDefault(item)" @click="resetSinglePrompt(item)">
          恢复默认
        </el-button>
      </div>
      <div v-if="item.placeholders.length" class="placeholder-bar">
        <span class="muted">点击插入变量：</span>
        <el-tooltip v-for="placeholder in item.placeholders" :key="placeholder.token" :content="placeholder.label" placement="top">
          <el-button size="small" plain :disabled="loading || promptsSaving" @click="insertPlaceholder(item.key, placeholder.token)">
            {{ placeholder.token }}
          </el-button>
        </el-tooltip>
      </div>
      <el-input
        v-model="promptDrafts[item.key]"
        type="textarea"
        :autosize="{ minRows: 4, maxRows: 12 }"
        :maxlength="promptMaxLength"
        show-word-limit
        :disabled="loading || promptsSaving"
      />
      <el-alert
        v-if="missingPlaceholders(item).length"
        type="warning"
        :closable="false"
        show-icon
        class="prompt-warning"
        :title="`建议保留变量 ${missingPlaceholders(item).map(p => p.token).join('、')}，避免影响上下文注入或学科匹配。`"
      />
      <div v-if="item.system_suffix" class="field-help prompt-suffix">{{ item.system_suffix }}</div>
    </div>
    <div class="toolbar">
      <el-button type="primary" :loading="promptsSaving" :disabled="loading || !promptDirty" @click="savePrompts">
        保存提示词
      </el-button>
      <el-button :disabled="loading || promptsSaving || !promptHasNonDefault" @click="resetAllPrompts">
        全部恢复默认
      </el-button>
    </div>
  </section>
  <el-alert title="模型生成的审核与知识点仅作为建议，记录仍保持待复核状态。许可和署名为可选的内部追溯，不作为导出条件。子 Agent 会在无密钥、隔离内网的沙箱中嗅探页面结构并生成采集脚本，试采通过后自动生效，不绕过登录、验证码或付费墙。" type="info" :closable="false" />
</template>

<style scoped>
.discovery-actions { display: flex; gap: 12px; align-items: center; }
.model-picker { display: flex; gap: 8px; width: 100%; }
.model-picker .el-autocomplete { flex: 1; min-width: 0; }
.model-input { width: 100%; }
.connection-error { margin-bottom: 16px; }
.collector-grid { display: flex; flex-wrap: wrap; column-gap: 24px; }
.collector-grid .el-input-number { width: 144px; max-width: 100%; }
.resolution-select { width: min(100%, 300px); }
.prompt-tabs { margin-bottom: 8px; }
.prompt-card { border: 1px solid var(--el-border-color-light); border-radius: 9px; padding: 16px; margin-bottom: 14px; }
.prompt-card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 10px; }
.prompt-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.prompt-desc { margin: 4px 0 0; font-size: 12px; }
.placeholder-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.prompt-warning { margin-top: 10px; }
.prompt-suffix { margin-top: 8px; }
</style>
