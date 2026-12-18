<script setup lang="ts">
import { computed, ref } from "vue";
import { RotateCcw, Sparkles } from "lucide-vue-next";
import AnswerInline from "./AnswerInline.vue";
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
const hasCitation = (token: string) => Boolean(answer.value?.citations.some((c) => c.ref === token));
const focusCitation = (token: string) => citationsPanel.value?.focusCitation(token);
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
          <template v-for="(block, index) in blocks" :key="index">
            <component
              :is="block.level === 1 ? 'h3' : block.level === 2 ? 'h4' : 'h5'"
              v-if="block.type === 'heading'"
              class="lit-h"
              :class="`h-${block.level}`"
            >
              <AnswerInline :parts="block.parts" :has-citation="hasCitation" @focus="focusCitation" />
            </component>

            <p v-else-if="block.type === 'paragraph'">
              <template v-for="(line, li) in block.lines" :key="li">
                <br v-if="li > 0" />
                <AnswerInline :parts="line" :has-citation="hasCitation" @focus="focusCitation" />
              </template>
            </p>

            <component
              :is="block.ordered ? 'ol' : 'ul'"
              v-else-if="block.type === 'list'"
              class="lit-list"
              :start="block.ordered && block.start !== 1 ? block.start : undefined"
            >
              <li
                v-for="(item, li) in block.items"
                :key="li"
                :class="item.indent ? `indent-${item.indent}` : undefined"
              >
                <AnswerInline :parts="item.parts" :has-citation="hasCitation" @focus="focusCitation" />
              </li>
            </component>

            <div
              v-else-if="block.type === 'table'"
              class="lit-md-table-wrap"
              tabindex="0"
              role="region"
              aria-label="回答数据表，可横向滚动"
            >
              <table class="lit-md-table">
                <thead>
                  <tr>
                    <th
                      v-for="(cell, ci) in block.headers"
                      :key="ci"
                      scope="col"
                      :style="{ textAlign: block.alignments[ci] ?? 'left' }"
                    >
                      <AnswerInline :parts="cell" :has-citation="hasCitation" @focus="focusCitation" />
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, ri) in block.rows" :key="ri">
                    <td
                      v-for="(cell, ci) in row"
                      :key="ci"
                      :style="{ textAlign: block.alignments[ci] ?? 'left' }"
                    >
                      <AnswerInline :parts="cell" :has-citation="hasCitation" @focus="focusCitation" />
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <blockquote v-else-if="block.type === 'quote'" class="lit-quote">
              <p v-for="(line, li) in block.lines" :key="li">
                <AnswerInline :parts="line" :has-citation="hasCitation" @focus="focusCitation" />
              </p>
            </blockquote>

            <pre v-else-if="block.type === 'code'" class="lit-code-block"><code>{{ block.text }}</code></pre>

            <hr v-else-if="block.type === 'hr'" class="lit-hr" />
          </template>
        </div>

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

/* ------------------------------------------------ structured Markdown body */
.lit-body {
  font-size: 14.8px;
  line-height: 1.85;
  color: var(--text);
  overflow-wrap: anywhere;
}
:root[data-mode="polarized"] .lit-body {
  color: color-mix(in oklab, var(--text) 88%, var(--text-2));
}
.lit-body > :first-child {
  margin-top: 0;
}
.lit-body > :last-child {
  margin-bottom: 0;
}
.lit-body p {
  margin: 0 0 10px;
}
.lit-h {
  margin: 16px 0 7px;
  line-height: 1.45;
  color: var(--text);
  font-weight: 700;
}
.lit-h.h-1 {
  font-size: 17px;
  padding-bottom: 5px;
  border-bottom: 1px solid var(--line-soft, var(--line));
}
.lit-h.h-2 {
  font-size: 15.5px;
}
.lit-h.h-3,
.lit-h.h-4 {
  font-size: 14.8px;
}
:root[data-mode="garden"] .lit-h {
  font-weight: 600;
}

.lit-list {
  margin: 4px 0 12px;
  padding-left: 20px;
  display: grid;
  gap: 5px;
}
.lit-list li {
  padding-left: 2px;
}
.lit-list li::marker {
  color: var(--accent-ink, var(--accent));
}
.lit-list li.indent-1 {
  margin-left: 16px;
}
.lit-list li.indent-2 {
  margin-left: 32px;
}

.lit-md-table-wrap {
  margin: 10px 0 14px;
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--line);
  border-radius: var(--radius-xs);
}
.lit-md-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  line-height: 1.6;
  background: var(--surface);
}
.lit-md-table th,
.lit-md-table td {
  padding: 7px 11px;
  border-bottom: 1px solid var(--line-soft);
  vertical-align: top;
}
.lit-md-table th {
  font-weight: 600;
  color: var(--text);
  background: var(--surface-2);
  border-bottom-color: var(--line);
  white-space: nowrap;
}
.lit-md-table tbody tr:last-child td {
  border-bottom: 0;
}

.lit-quote {
  margin: 10px 0 12px;
  padding: 8px 14px;
  border-left: 3px solid var(--accent);
  border-radius: 0 8px 8px 0;
  background: color-mix(in srgb, var(--text) 3%, transparent);
  color: var(--text-2);
}
.lit-quote p {
  margin: 0 0 4px;
}
.lit-quote p:last-child {
  margin-bottom: 0;
}

.lit-code-block {
  margin: 10px 0 12px;
  padding: 11px 13px;
  border-radius: var(--radius-xs);
  background: var(--surface-2);
  border: 1px solid var(--line-soft, var(--line));
  font-family: var(--font-mono);
  font-size: 12.5px;
  line-height: 1.6;
  overflow-x: auto;
  color: var(--text);
}
:root[data-mode="polarized"] .lit-code-block {
  background: color-mix(in srgb, var(--bg) 62%, transparent);
}
.lit-hr {
  margin: 14px 0;
  border: 0;
  border-top: 1px solid var(--line-soft, var(--line));
}

@media (max-width: 720px) {
  .chat-user-col {
    max-width: 92%;
  }
  .lit-body {
    font-size: 14.3px;
    line-height: 1.8;
  }
}
</style>
