<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { DataAnalysis, Picture, CircleCheck, Files, Setting, Connection, Moon, Sunny, Link } from "@element-plus/icons-vue";
const route = useRoute();
const pageClass = computed(() => {
  const key = route.path.replace(/^\//, "").replace(/\//g, "-") || "home";
  return `page-${key}${/^\/(records|quality|batches)\//.test(route.path) ? " page-record-detail" : ""}`;
});
const theme = ref<"light" | "dark">("light");
try { if (localStorage.getItem("visual-factory-theme") === "dark") theme.value = "dark"; } catch {}
watch(theme, (value) => { document.documentElement.classList.toggle("dark", value === "dark"); try { localStorage.setItem("visual-factory-theme", value); } catch {} }, { immediate: true });
onMounted(() => document.documentElement.classList.toggle("dark", theme.value === "dark"));
const nav = [
  { path: "/", label: "生产总览", icon: DataAnalysis },
  { path: "/records", label: "图文审核", icon: Picture },
  { path: "/quality", label: "质量门禁", icon: CircleCheck },
  { path: "/batches", label: "批次管理", icon: Files },
  { path: "/sources", label: "来源台账", icon: Link },
];
</script>
<template>
  <div class="app-shell">
    <aside class="sidebar">
      <router-link to="/" class="brand"><span class="brand-icon"><el-icon><Connection /></el-icon></span><span>知图工坊<span class="brand-en">VISUAL KNOWLEDGE</span></span></router-link>
      <div class="nav-label">数据生产</div>
      <nav><router-link v-for="item in nav" :key="item.path" :to="item.path" :class="{ selected: item.path === '/' ? route.path === '/' : route.path.startsWith(item.path) }"><el-icon><component :is="item.icon" /></el-icon>{{ item.label }}</router-link></nav>
      <div class="sidebar-footer"><router-link to="/settings" class="settings-link" aria-label="设置"><el-icon><Setting /></el-icon> 设置</router-link></div>
    </aside>
    <main class="main">
      <header class="topbar"><div class="breadcrumb">工作空间 <span>/</span> <strong>{{ route.meta.title }}</strong></div><div class="top-meta"><el-button class="theme-toggle" circle :aria-label="theme === 'light' ? '切换深色主题' : '切换浅色主题'" @click="theme = theme === 'light' ? 'dark' : 'light'"><el-icon><Moon v-if="theme === 'light'" /><Sunny v-else /></el-icon></el-button><span>v0.1</span></div></header>
      <div class="page" :class="pageClass"><router-view /></div>
    </main>
  </div>
</template>
