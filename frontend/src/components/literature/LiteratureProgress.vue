<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { Check, ChevronDown, LoaderCircle } from "lucide-vue-next";
import type { LiveProgress } from "../../literature";

const props = defineProps<{
  progress: LiveProgress | null;
  question?: string;
}>();

const showDetails = ref(false);
const nowMs = ref(Date.now());
const syncedElapsedMs = ref<number>(0);
const syncedAtMs = ref<number>(Date.now());

watch(
  () => props.progress?.elapsed_ms,
  (val) => {
    if (typeof val === "number" && Number.isFinite(val) && val >= 0) {
      syncedElapsedMs.value = val;
      syncedAtMs.value = Date.now();
    }
  },
  { immediate: true },
);

watch(
  () => props.question,
  () => {
    showDetails.value = false;
    syncedElapsedMs.value = props.progress?.elapsed_ms ?? 0;
    syncedAtMs.value = Date.now();
  },
);

const timer = window.setInterval(() => {
  nowMs.value = Date.now();
}, 1000);

onBeforeUnmount(() => {
  window.clearInterval(timer);
});

const elapsedText = computed(() => {
  const totalMs = Math.max(0, syncedElapsedMs.value + Math.max(0, nowMs.value - syncedAtMs.value));
  const secs = Math.floor(totalMs / 1000);
  if (secs < 60) return `已用 ${secs} 秒`;
  const mins = Math.floor(secs / 60);
  const rem = secs % 60;
  return `已用 ${mins} 分 ${String(rem).padStart(2, "0")} 秒`;
});

const headline = computed(
  () => props.progress?.headline?.trim() || "正在分析问题并规划检索路径…",
);

const steps = computed(() => {
  if (props.progress?.steps?.length) return props.progress.steps;
  return [
    {
      id: "plan",
      kind: "plan",
      status: "running" as const,
      label: "分析问题并规划检索任务",
      detail: "正在识别所需实验数据视图与文献范围",
    },
  ];
});

const tasks = computed(() => props.progress?.tasks ?? []);
const evidenceCount = computed(() => props.progress?.evidence_count ?? 0);
const hasDetails = computed(
  () => tasks.value.length > 0 || steps.value.some((s) => Boolean(s.detail?.trim())),
);
</script>

<template>
  <section
    class="card lit-live-progress"
    role="status"
    aria-live="polite"
    aria-label="问答处理进度"
  >
    <div class="lit-progress-bar" aria-hidden="true"><i></i></div>

    <div class="lit-prog-head">
      <div class="lit-prog-title-row">
        <div class="lit-thinking" aria-hidden="true"><i></i><i></i><i></i></div>
        <LoaderCircle :size="18" class="lit-prog-spin spinning" aria-hidden="true" />
        <h2>{{ headline }}</h2>
      </div>
      <div class="lit-prog-meta">
        <span class="lit-prog-pill">{{ elapsedText }}</span>
        <span v-if="evidenceCount > 0" class="lit-prog-pill ok">已收集 {{ evidenceCount }} 条证据</span>
      </div>
    </div>

    <p v-if="question" class="lit-prog-q">{{ question }}</p>

    <ol class="lit-steps">
      <li
        v-for="step in steps"
        :key="step.id"
        class="lit-step"
        :class="`st-${step.status}`"
      >
        <span class="lit-step-icon" aria-hidden="true">
          <Check v-if="step.status === 'completed'" :size="12" :stroke-width="2.5" />
          <span v-else-if="step.status === 'running'" class="lit-step-dot"></span>
          <span v-else class="lit-step-adj"></span>
        </span>
        <div class="lit-step-body">
          <div class="lit-step-label">{{ step.label }}</div>
          <p v-if="showDetails && step.detail" class="lit-step-detail">{{ step.detail }}</p>
        </div>
      </li>
    </ol>

    <div v-if="showDetails && tasks.length" class="lit-prog-tasks">
      <div class="lit-prog-tasks-title">计划拆解（{{ tasks.length }} 项）</div>
      <ul>
        <li v-for="task in tasks" :key="task.id || task.summary">
          <span class="lit-task-kind">{{ task.kind_label }}</span>
          <span class="lit-task-summary">{{ task.summary }}</span>
        </li>
      </ul>
    </div>

    <div class="lit-prog-foot">
      <span class="lit-prog-hint">后台持续处理中，刷新后仍可从历史记录查看。</span>
      <button
        v-if="hasDetails"
        type="button"
        class="lit-prog-toggle"
        :aria-expanded="showDetails"
        @click="showDetails = !showDetails"
      >
        <span>{{ showDetails ? "收起查询摘要" : "展开查询摘要" }}</span>
        <ChevronDown :size="14" :class="{ open: showDetails }" aria-hidden="true" />
      </button>
    </div>
  </section>
</template>

<style scoped>
.lit-live-progress {
  position: relative;
  overflow: hidden;
  padding: 20px 22px;
  text-align: left;
}
:root[data-mode="garden"] .lit-live-progress {
  padding: 22px 24px;
}

.lit-progress-bar {
  display: none;
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 3px;
  background: var(--line-soft);
  overflow: hidden;
}
.lit-progress-bar i {
  display: block;
  width: 38%;
  height: 100%;
  background: var(--ifl, var(--accent));
  animation: lit-scan 1.6s var(--ease) infinite;
}
@keyframes lit-scan {
  from { translate: -100% 0; }
  to { translate: 270% 0; }
}
:root[data-mode="polarized"] .lit-progress-bar {
  display: block;
}

.lit-prog-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
}
.lit-prog-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.lit-prog-title-row h2 {
  margin: 0;
  font-size: 15.5px;
  font-weight: 700;
  color: var(--text);
  line-height: 1.45;
}
:root[data-mode="garden"] .lit-prog-title-row h2 {
  font-size: 16.5px;
  font-weight: 600;
}
.lit-prog-spin {
  flex: none;
  color: var(--accent-ink, var(--accent));
}
:root[data-mode="garden"] .lit-prog-spin {
  display: none;
}

.lit-thinking {
  display: none;
  align-items: center;
  gap: 6px;
  flex: none;
}
.lit-thinking i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--sw);
  animation: lit-pulse 1s ease-in-out infinite alternate;
}
.lit-thinking i:nth-child(2) {
  background: var(--hw);
  border-radius: 2px;
  animation-delay: 0.2s;
}
.lit-thinking i:nth-child(3) {
  background: var(--bl);
  border-radius: 0;
  clip-path: polygon(50% 0, 100% 100%, 0 100%);
  animation-delay: 0.4s;
}
@keyframes lit-pulse {
  to { opacity: 0.35; scale: 0.8; }
}
:root[data-mode="garden"] .lit-thinking {
  display: flex;
}

.lit-prog-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.lit-prog-pill {
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-2);
  padding: 2px 9px;
  border-radius: 999px;
  border: 1px solid var(--line);
  background: color-mix(in srgb, var(--text) 3%, transparent);
  white-space: nowrap;
}
.lit-prog-pill.ok {
  color: var(--ok);
  border-color: color-mix(in srgb, var(--ok) 38%, transparent);
  background: color-mix(in srgb, var(--ok) 8%, transparent);
}
:root[data-mode="garden"] .lit-prog-pill {
  border-color: transparent;
  background: var(--surface-2);
}
:root[data-mode="garden"] .lit-prog-pill.ok {
  background: var(--ok-tint);
}

.lit-prog-q {
  margin: 12px 0 0;
  padding: 10px 13px;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--text-2);
  border-radius: 10px;
  background: color-mix(in srgb, var(--text) 3%, transparent);
  overflow-wrap: anywhere;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
:root[data-mode="garden"] .lit-prog-q {
  background: var(--surface-2);
  border-radius: 14px;
}

.lit-steps {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: grid;
  gap: 9px;
}
.lit-step {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  font-size: 13.5px;
  line-height: 1.55;
}
.lit-step-icon {
  flex: none;
  width: 20px;
  height: 20px;
  margin-top: 1px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.lit-step.st-completed .lit-step-icon {
  color: var(--ok);
  background: color-mix(in srgb, var(--ok) 14%, transparent);
}
.lit-step.st-running .lit-step-icon {
  background: color-mix(in srgb, var(--accent) 16%, transparent);
}
.lit-step.st-blocked .lit-step-icon {
  background: color-mix(in srgb, var(--warn) 16%, transparent);
}
.lit-step-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--accent);
  animation: lit-dot-pulse 1.1s ease-in-out infinite alternate;
}
.lit-step-adj {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--warn);
}
@keyframes lit-dot-pulse {
  from { opacity: 0.45; scale: 0.8; }
  to { opacity: 1; scale: 1.1; }
}

.lit-step-body {
  min-width: 0;
  flex: 1;
}
.lit-step-label {
  color: var(--text);
}
.lit-step.st-running .lit-step-label {
  font-weight: 600;
}
.lit-step.st-completed .lit-step-label {
  color: var(--text-2);
}
.lit-step-detail {
  margin: 3px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-3);
  font-family: var(--font-mono);
  overflow-wrap: anywhere;
}

.lit-prog-tasks {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px dashed var(--line-soft, var(--line));
  font-size: 12.5px;
}
.lit-prog-tasks-title {
  color: var(--text-3);
  font-weight: 600;
  margin-bottom: 6px;
}
.lit-prog-tasks ul {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 5px;
}
.lit-prog-tasks li {
  display: flex;
  align-items: baseline;
  gap: 8px;
  color: var(--text-2);
  line-height: 1.55;
}
.lit-task-kind {
  flex: none;
  font-size: 11.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent) 12%, transparent);
  color: var(--accent-ink, var(--accent));
}
.lit-task-summary {
  min-width: 0;
  overflow-wrap: anywhere;
}

.lit-prog-foot {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--line-soft, var(--line));
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}
.lit-prog-hint {
  font-size: 12px;
  color: var(--text-3);
}
.lit-prog-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--line);
  background: transparent;
  color: var(--text-2);
  font-size: 12px;
  cursor: pointer;
  transition: color 0.16s, border-color 0.16s, background 0.16s;
}
.lit-prog-toggle:hover {
  color: var(--text);
  border-color: var(--line-strong, var(--line));
  background: color-mix(in srgb, var(--text) 4%, transparent);
}
.lit-prog-toggle svg {
  transition: transform 0.18s;
}
.lit-prog-toggle svg.open {
  transform: rotate(180deg);
}
</style>
