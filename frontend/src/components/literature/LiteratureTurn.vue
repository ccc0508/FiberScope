<script setup lang="ts">
import { computed, ref } from "vue";
import { RotateCcw, Sparkles } from "lucide-vue-next";
import LiteratureCitations from "./LiteratureCitations.vue";
import LiteratureProgress from "./LiteratureProgress.vue";
import {
  answerBlocks,
  failureReasonMessage,
  secondsLabel,
  timeLabel,
  type HistoryRecord,
  type LiveProgress,
} from "../../literature";

const props = defineProps<{
  turn: HistoryRecord;
  liveProgress?: LiveProgress | null;
  asking: boolean;
  showTurnNumber?: boolean;
  isLatest?: boolean;
}>();

const emit = defineEmits<{
  reask: [turn: HistoryRecord];
}>();

const citationsPanel = ref<InstanceType<typeof LiteratureCitations>>();

const answer = computed(() =>
  props.turn.status === "answered" || props.turn.status === "refused" ? props.turn.result : null,
);
const blocks = computed(() => (answer.value ? answerBlocks(answer.value.answer) : []));
const citation = (token: string) => answer.value?.citations.find((c) => c.ref === token);
const reviewTone = computed(() => {
  const status = answer.value?.review_summary?.status;
  return status === "completed" ? "ok" : status === "unresolved" || status === "incomplete" ? "warn" : "plain";
});
const effectiveProgress = computed(() => props.liveProgress ?? props.turn.progress ?? null);
const isFailure = computed(() => props.turn.status === "failed" || props.turn.status === "interrupted");
</script>

<template>
  <div :id="`lit-turn-${turn.id}`" class="chat-turn">
    <!-- User message (right-aligned bubble) -->
    <div class="chat-row-user">
      <div class="chat-user-col">
        <div class="chat-user-bubble">{{ turn.question }}</div>
        <div class="chat-user-meta">
          <span v-if="showTurnNumber" class="chat-turn-tag">第 {{ turn.turn_index ?? 1 }} 轮</span>
          <span>{{ timeLabel(turn.created_at) }}</span>
        </div>
      </div>
    </div>

    <!-- Assistant message (full-width scientific reading area) -->
    <div class="chat-row-assistant" :class="{ 'is-failed': isFailure }">
      <div class="chat-asst-head">
        <div class="chat-asst-id">
          <span class="chat-asst-avatar" aria-hidden="true"><Sparkles :size="13" /></span>
          <span class="chat-asst-name">FiberScope 科研助手</span>
          <span
            v-if="turn.status === 'processing'"
            class="chat-status-pill running"
          >正在查阅</span>
          <span
            v-else-if="isFailure"
            class="chat-status-pill bad"
          >处理未完成</span>
          <span
            v-else-if="answer && (answer.status !== 'answered' || answer.citations.length)"
            class="chat-status-pill"
            :class="{ warn: answer.status !== 'answered' }"
          >
            {{
              answer.status === "answered"
                ? `${answer.citations.length} 条引用`
                : "证据不足或未通过校验"
            }}
          </span>
        </div>
        <div v-if="turn.status !== 'processing'" class="chat-asst-actions">
          <span v-if="turn.latency_ms != null" class="chat-asst-time">用时 {{ secondsLabel(turn.latency_ms) }}</span>
          <button
            type="button"
            class="chat-reask-btn"
            :disabled="asking"
            title="重新提问本轮"
            @click="emit('reask', turn)"
          >
            <RotateCcw :size="12" aria-hidden="true" />重试
          </button>
        </div>
      </div>

      <LiteratureProgress
        v-if="turn.status === 'processing'"
        class="chat-turn-progress"
        :progress="effectiveProgress"
      />

      <div v-else-if="isFailure" class="chat-turn-error" role="alert">
        <p>{{ failureReasonMessage(turn.reason_code) }}</p>
        <button type="button" class="button" :disabled="asking" @click="emit('reask', turn)">
          重新提问
        </button>
      </div>

      <div v-else-if="answer" class="chat-asst-content" aria-live="polite">
        <div v-if="answer.review_summary" class="lit-review" :class="`tone-${reviewTone}`" role="status">
          <p><i aria-hidden="true"></i>{{ answer.review_summary.notice }}</p>
          <details v-if="answer.review_summary.unresolved.length">
            <summary>查看尚未解决的问题（{{ answer.review_summary.unresolved.length }}）</summary>
            <ul>
              <li v-for="item in answer.review_summary.unresolved" :key="item.id">
                <strong>{{ item.requirement }}</strong>：{{ item.reason }}
              </li>
            </ul>
          </details>
        </div>

        <div class="lit-body">
          <p v-for="(block, index) in blocks" :key="index" :class="{ 'lit-lead': block.lead }">
            <template v-for="(part, j) in block.parts" :key="j"
              ><span v-if="part.cite && citation(part.text)" class="nw"
                ><button
                  type="button"
                  class="lit-ref"
                  :aria-label="`查看引用 ${part.text}`"
                  @click="citationsPanel?.focusCitation(part.text)"
                ><span class="lit-ref-br">[</span>{{ part.text.slice(1, -1) }}<span class="lit-ref-br">]</span></button
                ><component :is="part.strong ? 'strong' : 'span'" v-if="part.after">{{ part.after }}</component></span
              ><code v-else-if="part.code">{{ part.text }}</code
              ><strong v-else-if="part.strong">{{ part.text }}{{ part.after }}</strong
              ><template v-else>{{ part.text }}{{ part.after }}</template></template
            >
          </p>
        </div>

        <p v-if="answer.citations.length" class="caveat lit-note">
          回答依据本轮取得的文献或实验数据；引用仅对应本轮证据来源，不替代对研究结论和适用条件的判断。
        </p>

        <LiteratureCitations
          ref="citationsPanel"
          :citations="answer.citations"
          :selected="turn"
          :collapsible="true"
          :default-open="Boolean(isLatest)"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.chat-turn {
  display: grid;
  gap: 14px;
}
.chat-turn + .chat-turn {
  padding-top: 18px;
  border-top: 1px dashed var(--line-soft, var(--line));
}

/* ------------------------------------------------ user bubble */
.chat-row-user {
  display: flex;
  justify-content: flex-end;
}
.chat-user-col {
  max-width: min(84%, 640px);
  display: grid;
  justify-items: end;
  gap: 5px;
}
.chat-user-bubble {
  padding: 11px 16px;
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--text);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}
:root[data-mode="polarized"] .chat-user-bubble {
  border-radius: 16px 16px 4px 16px;
  border: 1px solid color-mix(in srgb, var(--accent) 42%, var(--line));
  background: color-mix(in srgb, var(--accent) 14%, var(--surface-2));
}
:root[data-mode="garden"] .chat-user-bubble {
  border-radius: 20px 20px 6px 20px;
  background: var(--accent-tint);
  color: var(--text);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--accent) 14%, var(--surface));
}
.chat-user-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-3);
  padding-right: 4px;
}
.chat-turn-tag {
  color: var(--accent-ink, var(--accent));
}

/* ------------------------------------------------ assistant full-width reply */
.chat-row-assistant {
  min-width: 0;
  display: grid;
  gap: 10px;
}
.chat-asst-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}
.chat-asst-id {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.chat-asst-avatar {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--accent-ink, var(--accent));
  background: color-mix(in srgb, var(--accent) 14%, transparent);
}
.chat-asst-name {
  font-size: 13.5px;
  font-weight: 700;
  color: var(--text);
}
.chat-status-pill {
  font-family: var(--font-mono);
  font-size: 11.5px;
  padding: 1px 8px;
  border-radius: 999px;
  color: var(--text-2);
  border: 1px solid var(--line);
  white-space: nowrap;
}
:root[data-mode="garden"] .chat-status-pill {
  border-color: transparent;
  background: var(--surface-2);
}
.chat-status-pill.running {
  color: var(--accent-ink, var(--accent));
  border-color: color-mix(in srgb, var(--accent) 40%, transparent);
  background: color-mix(in srgb, var(--accent) 10%, transparent);
}
.chat-status-pill.warn {
  color: var(--warn);
  border-color: color-mix(in srgb, var(--warn) 42%, transparent);
  background: color-mix(in srgb, var(--warn) 10%, transparent);
}
.chat-status-pill.bad {
  color: var(--bad);
  border-color: color-mix(in srgb, var(--bad) 42%, transparent);
  background: color-mix(in srgb, var(--bad) 10%, transparent);
}
.chat-asst-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}
.chat-asst-time {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-3);
}
.chat-reask-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--line);
  font-size: 12px;
  color: var(--text-2);
  transition: color 0.16s, border-color 0.16s, background 0.16s;
}
.chat-reask-btn:hover:not(:disabled) {
  color: var(--text);
  border-color: var(--line-strong, var(--line));
  background: color-mix(in srgb, var(--text) 4%, transparent);
}

.chat-turn-progress {
  box-shadow: none;
  border: 1px solid var(--line-soft, var(--line));
}
.chat-turn-error {
  padding: 14px 16px;
  border-radius: 12px;
  font-size: 13.5px;
  line-height: 1.7;
  color: var(--text);
  border: 1px solid color-mix(in srgb, var(--bad) 35%, transparent);
  background: color-mix(in srgb, var(--bad) 7%, transparent);
}
.chat-turn-error .button {
  margin-top: 10px;
}
.chat-asst-content {
  padding-left: 2px;
  min-width: 0;
}

.nw {
  white-space: nowrap;
}
.lit-review {
  --st: var(--text-3);
  --st-tint: var(--surface-2);
  --st-ink: var(--text-2);
  margin-bottom: 12px;
  font-size: 12.5px;
  line-height: 1.7;
}
.lit-review.tone-ok {
  --st: var(--ok);
  --st-tint: var(--ok-tint);
  --st-ink: var(--ok);
}
.lit-review.tone-warn {
  --st: var(--warn);
  --st-tint: var(--warn-tint);
  --st-ink: var(--warn);
}
.lit-review > p {
  display: flex;
  align-items: baseline;
  gap: 8px;
  color: var(--text-2);
}
.lit-review > p > i {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--st);
  translate: 0 -1px;
}
:root[data-mode="garden"] .lit-review > p {
  display: inline-flex;
  padding: 4px 12px;
  border-radius: 14px;
  background: var(--st-tint);
  color: var(--st-ink);
  font-weight: 500;
}
:root[data-mode="garden"] .lit-review.tone-plain > p {
  background: var(--surface-2);
}
.lit-review details {
  margin-top: 6px;
  color: var(--text-2);
}
.lit-review summary {
  cursor: pointer;
  width: fit-content;
  border-radius: var(--radius-xs);
}
.lit-review ul {
  margin: 6px 0 0;
  padding-left: 20px;
}
.lit-review li strong {
  color: var(--text);
  font-weight: 500;
}

.lit-body {
  font-size: 14.8px;
  line-height: 1.9;
  color: var(--text);
  overflow-wrap: anywhere;
}
:root[data-mode="polarized"] .lit-body {
  color: color-mix(in oklab, var(--text) 88%, var(--text-2));
}
.lit-body p {
  margin: 0 0 11px;
}
.lit-body p:last-child {
  margin-bottom: 0;
}
.lit-body .lit-lead {
  margin: 16px 0 6px;
  font-size: 15.5px;
  font-weight: 700;
  line-height: 1.55;
  color: var(--text);
}
:root[data-mode="garden"] .lit-body .lit-lead {
  font-weight: 600;
  font-size: 16px;
}
.lit-body .lit-lead:first-child {
  margin-top: 2px;
}
.lit-body strong {
  font-weight: 700;
  color: var(--text);
}
.lit-body code {
  font-family: var(--font-mono);
  font-size: 0.84em;
  padding: 1px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text);
  overflow-wrap: anywhere;
}
:root[data-mode="polarized"] .lit-body code {
  background: color-mix(in srgb, var(--text) 8%, transparent);
}
:root[data-mode="garden"] .lit-body code {
  background: var(--bl-tint);
}
.lit-ref {
  display: inline-grid;
  grid-auto-flow: column;
  place-items: center;
  min-width: 22px;
  height: 20px;
  margin: 0 2px;
  padding: 0 5px;
  vertical-align: 2px;
  border-radius: 6px;
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 1;
  transition: background 0.2s, color 0.2s, transform 0.3s var(--spring);
}
:root[data-mode="polarized"] .lit-ref {
  border: 1px solid color-mix(in srgb, var(--accent) 55%, transparent);
  background: var(--accent-tint);
  color: var(--accent-ink);
}
:root[data-mode="polarized"] .lit-ref:hover {
  background: color-mix(in srgb, var(--accent) 26%, transparent);
  color: var(--text);
}
:root[data-mode="polarized"] .lit-ref-br {
  display: none;
}
:root[data-mode="garden"] .lit-ref {
  padding: 0 6px;
  border-radius: 7px;
  font-size: 11.5px;
  font-weight: 500;
  background: var(--bl-tint);
  color: var(--bl-ink);
}
:root[data-mode="garden"] .lit-ref:hover {
  background: color-mix(in oklab, var(--bl) 30%, var(--surface));
  color: var(--text);
  transform: translateY(-1px);
}
.lit-note {
  margin-top: 10px;
  font-size: 12px;
}

@media (max-width: 720px) {
  .chat-user-col {
    max-width: 92%;
  }
  .lit-body {
    font-size: 14.3px;
    line-height: 1.85;
  }
}
</style>
