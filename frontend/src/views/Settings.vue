<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { api, type Data } from "../api";
type Kind = "agent" | "vision";
type Model = { id: string };
type Action = "models" | "test" | "save";
const state=ref<Data|null>(null),error=ref(""),loading=ref(false);
const agent=ref({base_url:"https://api.openai.com/v1",api_key:"",clear_api_key:false,main_agent_model:"",sub_agent_model:""});
const vision=ref({base_url:"https://api.openai.com/v1",api_key:"",clear_api_key:false,model:""});
const models = ref<Record<Kind, Model[]>>({agent: [], vision: []});
const connectionErrors = ref<Record<Kind, string>>({agent: "", vision: ""});
const fetched = ref<Record<Kind, boolean>>({agent: false, vision: false});
const pending = ref<Record<Kind, Action | null>>({agent: null, vision: null});
const busy = computed(() => !!(pending.value.agent || pending.value.vision));
const collector=ref({policy:"open",allow_private_hosts:false,max_pages:3}),collectorSaving=ref(false);
const forms = { agent, vision };
function applyProfile(kind: Kind, profile: Data) {
  if (state.value) state.value[kind] = profile;
  Object.assign(forms[kind].value, profile, {api_key: "", clear_api_key: false});
}
async function load() {
  loading.value = true;
  try {
    const loaded = await api<Data>("/config");
    state.value = loaded;
    applyProfile("agent", loaded.agent);
    applyProfile("vision", loaded.vision);
    Object.assign(collector.value, loaded.collector || {});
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
const agentSuggestions = suggestModels("agent"), visionSuggestions = suggestModels("vision");
for (const kind of ["agent", "vision"] as const) {
  watch(() => [forms[kind].value.base_url, forms[kind].value.api_key, forms[kind].value.clear_api_key], () => {
    models.value[kind] = [];
    fetched.value[kind] = false;
    connectionErrors.value[kind] = "";
  });
}

async function configure(kind: Kind, action: Action) {
  const form = forms[kind].value;
  connectionErrors.value[kind] = "";
  if (!form.base_url.trim()) {
    connectionErrors.value[kind] = "请先填写 Base URL";
    return;
  }
  if (action !== "save" && form.clear_api_key) return;
  const connection = {base_url: form.base_url.trim(), api_key: form.api_key.trim(), clear_api_key: form.clear_api_key};
  const model = kind === "agent" ? agent.value.main_agent_model.trim() : vision.value.model.trim();
  const subModel = agent.value.sub_agent_model.trim();
  if (action !== "models" && !model) {
    ElMessage.error(kind === "agent" ? "请填写主 Agent 模型 ID" : "请填写视觉模型 ID");
    return;
  }
  if (action === "save" && kind === "agent" && !subModel) {
    ElMessage.error("请填写子 Agent 模型 ID");
    return;
  }
  const savePayload = kind === "agent" ? {main_agent_model: model, sub_agent_model: subModel} : {model};
  const testPayload = kind === "agent" ? {model, sub_agent_model: subModel} : {model};
  const fields = action === "save" ? savePayload : action === "test" ? testPayload : {};
  const suffix = action === "save" ? "" : `/${action}`;
  pending.value[kind] = action;
  try {
    const result = await api<Data>(`/config/${kind}${suffix}`, {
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
      ElMessage.success("配置已保存，密钥不会回显");
    }
  } catch (e) {
    connectionErrors.value[kind] = (e as Error).message;
  } finally {
    pending.value[kind] = null;
  }
}
async function saveCollector(){collectorSaving.value=true;try{const saved=await api<Data>("/config/collector",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(collector.value)});Object.assign(collector.value,saved);ElMessage.success("采集策略已保存");}catch(e){ElMessage.error((e as Error).message);}finally{collectorSaving.value=false;}}
onMounted(load);
</script>
<template>
  <div class="page-heading"><div><h1>设置</h1><p>分别配置 Codex 主/子 Agent 与低成本视觉模型，密钥加密保存在本机。</p></div><el-button :loading="loading" :disabled="busy || collectorSaving" @click="load">重新加载</el-button></div>
  <el-alert v-if="error" :title="error" type="error" :closable="false" />
  <el-alert v-if="state&&!state.codex_cli_available" title="当前未检测到 Codex CLI。请安装 Codex CLI 并重启后端后再运行 Agent 批次。" type="warning" :closable="false" class="import-hint" />
  <section class="panel provider-form"><div class="section-heading"><div><h2>Agent 模型连接 · Codex Responses</h2><p>主 Agent 调度批次；每个子 Agent 只负责一个采集源。</p></div><el-tag :type="state?.agent?.configured?'success':'warning'">{{state?.agent?.configured?'已配置':'未配置'}}</el-tag></div>
    <el-form label-position="top" :disabled="loading || !!pending.agent" @submit.prevent>
      <el-form-item label="Base URL"><el-input v-model="agent.base_url" placeholder="https://api.openai.com/v1" /></el-form-item>
      <el-form-item label="API Key"><el-input v-model="agent.api_key" :disabled="agent.clear_api_key" type="password" show-password autocomplete="new-password" :placeholder="state?.agent?.api_key_configured?'留空保留现有密钥':'输入 Agent API Key'"/><div class="field-help">已保存的密钥不会回显。</div><el-checkbox v-if="state?.agent?.api_key_configured" v-model="agent.clear_api_key" @change="agent.api_key = ''">清除已保存的密钥</el-checkbox></el-form-item>
      <el-form-item label="主 Agent 模型"><div class="model-picker"><el-autocomplete v-model="agent.main_agent_model" :fetch-suggestions="agentSuggestions" value-key="id" placeholder="输入或选择模型 ID"/><el-button :loading="pending.agent==='models'" :disabled="agent.clear_api_key" @click="configure('agent', 'models')">获取模型</el-button></div></el-form-item>
      <el-form-item label="子 Agent 模型"><el-autocomplete class="model-input" v-model="agent.sub_agent_model" :fetch-suggestions="agentSuggestions" value-key="id" placeholder="可与主 Agent 使用相同模型"/></el-form-item>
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
      <p class="field-help">获取模型失败时仍可手动输入模型 ID。检查连接会发送一张生成的测试图片。检查连接会实际调用模型，可能计费。</p>
      <p v-if="fetched.vision" class="field-help">{{ models.vision.length ? `已获取 ${models.vision.length} 个可选模型` : '接口未返回可用模型，请手动输入模型 ID' }}</p>
      <el-alert v-if="connectionErrors.vision" :title="connectionErrors.vision" type="error" :closable="false" show-icon class="connection-error" />
      <div class="toolbar"><el-button :loading="pending.vision==='test'" :disabled="vision.clear_api_key" @click="configure('vision', 'test')">检查连接</el-button><el-button type="primary" :loading="pending.vision==='save'" @click="configure('vision', 'save')">保存视觉配置</el-button></div>
    </el-form>
  </section>
  <section class="panel provider-form"><div class="section-heading"><div><h2>采集策略</h2><p>决定采集入口是否按许可/授权状态拦截；默认放开，许可核验在复核与导出阶段把关。</p></div><el-tag :type="collector.policy==='open'?'success':'warning'">{{collector.policy==='open'?'开放尝试':'严格拦截'}}</el-tag></div>
    <el-form label-position="top"><el-form-item label="授权判断模式"><el-select v-model="collector.policy" style="width:100%"><el-option label="开放尝试：任意来源都进入采集，失败只记真实硬原因" value="open"/><el-option label="严格拦截：保留旧的申请/采购/授权关键词拦截" value="strict"/></el-select><div class="field-help">导出闸门不受此开关影响：未核验许可的记录始终不能进入正式 CSV。</div></el-form-item>
    <el-form-item label="JSON 列表适配最多翻页数"><el-input-number v-model="collector.max_pages" :min="1" :max="10"/><div class="field-help">仅用于 json_list 适配器的分页上限，控制单来源请求量。</div></el-form-item>
    <el-form-item label="允许私网 / 本地镜像地址"><el-switch v-model="collector.allow_private_hosts"/><div class="field-help">默认关闭。仅在内网镜像或本地试点需要时开启。</div></el-form-item>
    <div class="toolbar"><el-button type="primary" :loading="collectorSaving" @click="saveCollector">保存采集策略</el-button></div></el-form>
  </section>
  <el-alert title="模型生成的审核与知识点仅作为建议，记录仍保持待复核状态；需人工核验许可后才能正式导出。采集阶段访问所选来源的公网页面、JSON 与 sitemap，不执行模型生成的代码，也不绕过登录、验证码或付费墙。" type="info" :closable="false" />
</template>

<style scoped>
.model-picker { display: flex; gap: 8px; width: 100%; }
.model-picker .el-autocomplete { flex: 1; min-width: 0; }
.model-input { width: 100%; }
.connection-error { margin-bottom: 16px; }
</style>
