<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import { Copy, Download, FileCode2, RotateCcw, Sparkles } from "lucide-vue-next";
import { copyText, downloadResearchNote } from "../../qaExport";
import AnswerBlocks from "./AnswerBlocks.vue";
import { answerBlocks } from "../../answerMarkdown";
import LiteratureCitations from "./LiteratureCitations.vue";
import LiteratureProgress from "./LiteratureProgress.vue";
import {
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
  edit: [question: string];
}>();

const body = ref<HTMLElement>();
const manual = ref<HTMLTextAreaElement>();
const manualText = ref("");
const copyNotice = ref("");
async function copyAnswer(markdown: boolean) {
  const plain = body.value?.querySelector<HTMLElement>(".lit-body")?.innerText;
  const text = copyText(props.turn, markdown ? undefined : plain);
  manualText.value = "";
  try {
    await navigator.clipboard.writeText(text);
    copyNotice.value = markdown ? "已复制 Markdown" : "已复制回答";
  } catch {
    manualText.value = text;
    copyNotice.value = "浏览器未允许自动复制，请手动复制选中的内容。";
    await nextTick();
    manual.value?.select();
  }
}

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
          >{{ effectiveProgress?.recovering ? "已自动恢复，继续生成中" : "正在查阅" }}</span>
          <span v-else-if="turn.status === 'paused'" class="chat-status-pill">已暂停</span>
          <span v-else-if="turn.status === 'cancelled'" class="chat-status-pill">已停止生成</span>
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
        <div v-if="turn.status !== 'processing' && turn.status !== 'paused'" class="chat-asst-actions">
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

      <div v-else-if="turn.status === 'paused'" class="turn-actions" role="status">
        <span v-if="turn.reason_code === 'resume_incompatible'">运行配置或证据已变化，无法继续。请结束任务后重新提问。</span>
        <span v-else-if="turn.reason_code === 'recovery_limit'">自动恢复后再次中断，已保留进度。请手动继续或结束任务。</span>
        <span v-else-if="turn.reason_code === 'resume_start_failed'">恢复启动失败，原进度已保留。请稍后重试继续生成。</span>
        <span v-else>进度已保存{{ turn.progress?.evidence_count ? `，已收集 ${turn.progress.evidence_count} 条证据` : "" }}。可稍后从历史记录继续，结束任务后无法恢复。</span>
      </div>
      <div v-else-if="turn.status === 'cancelled'" class="turn-actions" role="status">
        <span>已保留问题，本轮不会用于后续追问。</span>
        <button type="button" :disabled="asking" @click="emit('edit', turn.question)">编辑问题</button>
      </div>
      <div v-else-if="isFailure" class="chat-turn-error" role="alert">
        <p>{{ failureReasonMessage(turn.reason_code) }}</p>
        <button type="button" class="button" :disabled="asking" @click="emit('reask', turn)">
          重新提问
        </button>
      </div>

      <div v-else-if="answer" ref="body" class="chat-asst-content" aria-live="polite">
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

        <AnswerBlocks :blocks="blocks" :has-citation="hasCitation" @focus="focusCitation" />

        <div class="turn-actions">
          <button type="button" @click="copyAnswer(false)"><Copy :size="13" />复制回答</button>
          <button type="button" @click="copyAnswer(true)"><FileCode2 :size="13" />复制 Markdown</button>
          <button type="button" @click="downloadResearchNote([turn], turn.question)"><Download :size="13" />导出本轮笔记</button>
          <span role="status">{{ copyNotice }}</span>
        </div>
        <textarea v-if="manualText" ref="manual" class="manual-copy" :value="manualText" readonly aria-label="手动复制回答" />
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
.turn-actions, .turn-actions button {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 16px;
  color: var(--text-2);
  font-size: 12px;
}
.turn-actions { margin-top: 10px; }
.turn-actions button { gap: 5px; min-height: 30px; }
.turn-actions button:hover { color: var(--accent-ink, var(--accent)); }
.manual-copy { width: 100%; min-height: 100px; }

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

@media (max-width: 720px) {
  .chat-user-col {
    max-width: 92%;
  }
}
</style>
