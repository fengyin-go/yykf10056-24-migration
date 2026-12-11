<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">农田托管调度台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">农技员编排托管田块、分配农机与作业时序，各方签收农事后按统一作业计划执行。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "单位迁移核对", path: "/cutover" }, { label: "田块登记", path: "/field" }, { label: "农时编排", path: "/season" }, { label: "农机调度", path: "/machine" }, { label: "作业通知", path: "/task" }, { label: "耕耘记录", path: "/tillage" }, { label: "播种记录", path: "/seed" }, { label: "灌溉安排", path: "/irrigate" }, { label: "施肥记录", path: "/fertilize" }, { label: "植保记录", path: "/pesticide" }, { label: "收获安排", path: "/harvest" }, { label: "称重记录", path: "/weighing" }, { label: "烘干批次", path: "/drying" }, { label: "仓储记录", path: "/storage" }, { label: "品质检测", path: "/quality" }, { label: "变更签收", path: "/change" }, { label: "田管进度", path: "/progress" }, { label: "农事笔记", path: "/note" }, { label: "农技交接", path: "/handover" }, { label: "季末计划", path: "/seasonplan" }, { label: "产量记录", path: "/cropyield" }, { label: "测土配方", path: "/soil" }]
</script>
