<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { httpJson } from "../../http";
import { apiPath } from "../../urls";

const props = defineProps<{ papers: { id: string; filename: string; title?: string }[] }>();
const labels = {
  ok: "正常", degraded: "需检查", pending: "待生成", disabled: "未启用", empty: "暂无文献",
};
type Health = {
  status: keyof typeof labels;
  version: string;
  active_papers: number;
  indexed_papers: number;
  missing_count: number;
  missing_document_ids: string[];
  fts5_available: boolean;
  stale: boolean;
  index_exists: boolean;
  unverified_count: number;
  missing_abstract_count: number;
  paper_vector_status: "ok" | "missing" | "stale" | "invalid" | "unavailable";
  paper_vector_count: number;
  paper_vector_manifest_count: number;
  paper_vector_stale: boolean;
};

const controller = new AbortController();
const health = ref<Health>();
const failed = ref(false);
const missing = computed(() => {
  const ids = health.value?.missing_document_ids ?? [];
  if (!ids.length) return [];
  const names = new Map(props.papers.map(paper => [paper.id, paper.title || paper.filename]));
  return ids.map(id => ({ id, name: names.get(id) || id }));
});

async function check() {
  failed.value = false;
  try {
    const result = await httpJson<Health>(apiPath("literature/discovery/health"), { signal: controller.signal });
    if (!Object.hasOwn(labels, result.status)) throw new Error();
    health.value = result;
  } catch {
    if (!controller.signal.aborted) failed.value = true;
  }
}
onMounted(check);
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <div class="health" role="group" aria-label="文献目录索引">
    <div class="overview" role="status">
      <strong>文献目录索引</strong>
      <template v-if="health">
        <strong :class="health.status">{{ labels[health.status] }}</strong>
        <span v-if="health.status === 'ok' || (health.status === 'degraded' && health.index_exists && health.fts5_available)">
          已索引 {{ health.indexed_papers }} / {{ health.active_papers }} 篇
        </span>
        <span v-else-if="health.active_papers">共 {{ health.active_papers }} 篇</span>
        <span v-if="health.unverified_count">{{ health.unverified_count }} 篇书目信息待核实</span>
        <span v-if="health.missing_abstract_count">{{ health.missing_abstract_count }} 篇无摘要</span>
        <span v-if="health.active_papers && health.paper_vector_status">
          论文向量 {{ health.paper_vector_status === "ok" ? `${health.paper_vector_count} 篇` : health.paper_vector_status === "missing" ? "未生成" : "需检查" }}
        </span>
      </template>
      <span v-else-if="failed">暂时无法读取索引状态。</span>
      <span v-else>正在检查…</span>
    </div>
    <button v-if="failed" class="text-button" @click="check">重试检查</button>
    <template v-if="health">
      <p v-if="health.status === 'pending'">首次按关键词检索时会自动生成索引。</p>
      <p v-else-if="health.status === 'empty'">发布论文后即可在目录中检索。</p>
      <template v-else-if="health.status === 'degraded'">
        <p v-if="!health.fts5_available">全文检索组件 FTS5 不可用，关键词检索可能较慢。</p>
        <p v-else-if="health.stale">索引与当前文献库不同步，部分结果可能遗漏。</p>
        <p v-else>暂时无法验证索引，请稍后刷新。</p>
        <details v-if="health.fts5_available && health.missing_count && missing.length">
          <summary>
            未收录 {{ health.missing_count }} 篇<span v-if="health.missing_count > missing.length">（仅列出前 {{ missing.length }} 篇）</span>
          </summary>
          <ul>
            <li v-for="paper in missing" :key="paper.id">{{ paper.name }}</li>
          </ul>
        </details>
        <p v-else-if="health.fts5_available && health.missing_count">未收录 {{ health.missing_count }} 篇</p>
      </template>
    </template>
  </div>
</template>

<style scoped>
.health {
  display: flex; flex-wrap: wrap; gap: 4px 12px; padding: 10px 22px;
  border-bottom: 1px solid var(--line); color: var(--text-2);
  font-size: 13px; line-height: 1.6; font-variant-numeric: tabular-nums;
}
.overview { display: flex; flex-wrap: wrap; gap: 2px 12px; align-items: center; }
.overview > strong:first-child { color: var(--text); }
.ok { color: var(--ok); }
.degraded { color: var(--review); }
p, details { margin: 0; flex-basis: 100%; }
summary { color: var(--bl-ink); cursor: pointer; width: fit-content; }
ul { margin: 4px 0 0; padding-left: 20px; max-height: 15dvh; overflow: auto; }
@media (max-width: 700px) {
  .health { padding-inline: 16px; }
}
</style>
