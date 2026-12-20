<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { Download, MessageSquarePlus, RefreshCw, Send, Sparkles, Square } from "lucide-vue-next";
import { downloadResearchNote } from "../qaExport";
import { get } from "../api";
import { isGarden, reducedMotion } from "../mode";
import PageHeader from "../components/PageHeader.vue";
import LiteratureHistory from "../components/LiteratureHistory.vue";
import PaperIntake from "../components/literature/PaperIntake.vue";
import LiteratureLibrary, { type LibraryDocument } from "../components/literature/LiteratureLibrary.vue";
import LiteratureProgress from "../components/literature/LiteratureProgress.vue";
import LiteratureTurn from "../components/literature/LiteratureTurn.vue";
import { useAbortablePolling } from "../composables/useAbortablePolling";
import {
  formatLiteratureError,
  LiteratureRequestError,
  literatureRequest,
  streamLiteratureRecord,
  type ConversationThread,
  type HistoryRecord,
  type LiveProgress,
} from "../literature";
import {
  classifyPollingError,
  computeBackoffDelay,
  DEFAULT_POLL_MAX_RETRIES,
  isAbortError,
} from "../pollingBackoff";
import { createUuid } from "../uuid";

const intakeEnabled = ref(false);
const documents = ref<LibraryDocument[]>([]);
const enabled = ref(false);
const generalQuestions = ref(false);
const loading = ref(true);
const loadError = ref("");
const question = ref("");
const submitting = ref(false);
const submittingQuestion = ref("");
const error = ref("");
const historyPanel = ref<InstanceType<typeof LiteratureHistory>>();
const questionInput = ref<HTMLTextAreaElement>();
const chatFeed = ref<HTMLElement>();
const historyReady = ref(false);

const conversationId = ref<string | null>(null);
const turns = ref<HistoryRecord[]>([]);
const customTitle = ref("");
const control = ref<"pause" | "resume" | "cancel" | null>(null);
const controlError = ref("");
const liveProgress = ref<LiveProgress | null>(null);

let pendingSubmission: { question: string; request_id: string; conversation_id?: string } | undefined;
let libraryController: AbortController | undefined;
let answerController: AbortController | undefined;
let streamController: AbortController | undefined;
const polling = useAbortablePolling();

const processingTurn = computed<HistoryRecord | null>(
  () => turns.value.find((t) => t.status === "processing") ?? null,
);
const pausedTurn = computed(() => turns.value.find((t) => t.status === "paused"));
const asking = computed(() => submitting.value || control.value !== null || processingTurn.value !== null);
const inConversation = computed(() => Boolean(conversationId.value && turns.value.length > 0));
const conversationTitle = computed(() => {
  if (customTitle.value) return customTitle.value;
  const first = turns.value[0]?.question?.trim();
  if (!first) return "新对话";
  return first.length > 36 ? `${first.slice(0, 35)}…` : first;
});
const canAsk = computed(
  () =>
    enabled.value &&
    (generalQuestions.value || documents.value.length > 0) &&
    !loading.value &&
    !asking.value && !pausedTurn.value &&
    historyReady.value &&
    question.value.trim().length >= 2,
);

const examples = [
  "PFI 打浆如何影响纤维素的聚集结构？",
  "这篇文献采用了哪些方法研究纤维素结构？",
  "本地实验数据库中不同打浆转数下的打浆度趋势如何？",
];

function stopStream() {
  streamController?.abort();
  streamController = undefined;
}

function isNearBottom(): boolean {
  const el = chatFeed.value;
  if (!el) return true;
  return el.scrollHeight - el.scrollTop - el.clientHeight < 150;
}

function scrollFeedToBottom(force = false) {
  if (!force && !isNearBottom()) return;
  void nextTick(() => {
    const el = chatFeed.value;
    if (!el) return;
    el.scrollTo({
      top: el.scrollHeight,
      behavior: reducedMotion.value ? "auto" : "smooth",
    });
  });
}

function resizeTextarea() {
  const el = questionInput.value;
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.min(el.scrollHeight, 152)}px`;
}

watch(question, () => {
  void nextTick(resizeTextarea);
});

watch(
  () => liveProgress.value?.steps?.length,
  () => {
    scrollFeedToBottom(false);
  },
);

function upsertTurn(record: HistoryRecord) {
  const idx = turns.value.findIndex((t) => t.id === record.id);
  if (idx >= 0) {
    turns.value.splice(idx, 1, record);
  } else {
    turns.value = [...turns.value, record];
  }
  if (record.conversation_id) {
    conversationId.value = record.conversation_id;
  }
  if (record.status === "processing") {
    if (record.progress) liveProgress.value = record.progress;
  } else if (processingTurn.value === null) {
    liveProgress.value = null;
  }
}

async function load() {
  libraryController?.abort();
  const current = new AbortController();
  libraryController = current;
  loading.value = true;
  loadError.value = "";
  try {
    const result = await get<{ enabled: boolean; documents: LibraryDocument[]; intake_enabled?: boolean; supports_general_questions?: boolean }>(
      "literature/documents",
      {},
      current.signal,
    );
    if (!current.signal.aborted) {
      intakeEnabled.value = !!result.intake_enabled;
      documents.value = result.documents;
      enabled.value = result.enabled;
      generalQuestions.value = result.supports_general_questions ?? false;
    }
  } catch (e) {
    if (!current.signal.aborted) {
      loadError.value = e instanceof Error ? e.message : "文献库读取失败。";
      enabled.value = false;
    }
  } finally {
    if (!current.signal.aborted) loading.value = false;
  }
}

async function pollProcessingTurn(id: string, version: number, retryCount = 0) {
  polling.clearPoll();
  answerController?.abort();
  const req = polling.createAbortable(15000);
  answerController = req.controller;
  try {
    const record = await literatureRequest<HistoryRecord>(`history/${encodeURIComponent(id)}`, undefined, req.signal);
    if (!polling.isCurrent(version)) return;
    upsertTurn(record);
    if (record.status === "processing") {
      polling.schedulePoll(() => void pollProcessingTurn(id, version, 0), 1500);
    } else {
      pendingSubmission = undefined;
      historyPanel.value?.refresh();
      scrollFeedToBottom(false);
    }
  } catch (e) {
    if (!polling.isCurrent(version)) return;
    const classified = classifyPollingError(e, { timedOut: req.timedOut() });
    if (classified.kind === "abort") return;
    if (classified.kind === "http") {
      polling.clearPoll();
      liveProgress.value = null;
      pendingSubmission = undefined;
      error.value = formatLiteratureError(e, "暂时无法读取回答，请点击历史记录重试。");
      return;
    }
    if (retryCount < DEFAULT_POLL_MAX_RETRIES) {
      const nextRetry = retryCount + 1;
      polling.schedulePoll(
        () => void pollProcessingTurn(id, version, nextRetry),
        computeBackoffDelay(nextRetry, { baseMs: 1500, maxMs: 15000 }),
      );
      return;
    }
    polling.clearPoll();
    error.value = "网络连接多次中断，暂时无法读取回答，请点击历史记录重试。已接收的问题会继续在后台处理。";
  } finally {
    req.cleanup();
    if (answerController === req.controller) answerController = undefined;
  }
}

async function attachProgressStream(id: string, version: number) {
  stopStream();
  const controller = new AbortController();
  streamController = controller;
  try {
    const outcome = await streamLiteratureRecord(id, {
      signal: controller.signal,
      onProgress(progress) {
        if (polling.isCurrent(version)) liveProgress.value = progress;
      },
      onComplete(record) {
        if (!polling.isCurrent(version)) return;
        upsertTurn(record);
        pendingSubmission = undefined;
        historyPanel.value?.refresh();
        scrollFeedToBottom(false);
      },
    });
    if (!polling.isCurrent(version) || controller.signal.aborted) return;
    if (outcome !== "completed" && processingTurn.value?.id === id) {
      polling.schedulePoll(() => void pollProcessingTurn(id, version, 0), 1000);
    }
  } catch (e) {
    if (!polling.isCurrent(version) || controller.signal.aborted || isAbortError(e)) return;
    const classified = classifyPollingError(e);
    if (classified.kind === "http") {
      polling.clearPoll();
      liveProgress.value = null;
      pendingSubmission = undefined;
      error.value = formatLiteratureError(e, "暂时无法读取回答，请点击历史记录重试。");
      return;
    }
    if (processingTurn.value?.id === id) {
      polling.schedulePoll(() => void pollProcessingTurn(id, version, 0), 1200);
    }
  } finally {
    if (streamController === controller) streamController = undefined;
  }
}

async function openConversation(convId: string) {
  if (submitting.value) return;
  polling.clearPoll();
  stopStream();
  answerController?.abort();
  const version = polling.nextVersion();
  const req = polling.createAbortable(15000);
  answerController = req.controller;
  error.value = "";
  try {
    const thread = await literatureRequest<ConversationThread>(
      `conversations/${encodeURIComponent(convId)}`,
      undefined,
      req.signal,
    );
    if (!polling.isCurrent(version)) return;
    conversationId.value = thread.conversation_id;
    customTitle.value = thread.title || "";
    controlError.value = "";
    turns.value = thread.turns;
    const activeProcessing = thread.turns.find((t) => t.status === "processing");
    if (activeProcessing) {
      liveProgress.value = activeProcessing.progress ?? null;
      void attachProgressStream(activeProcessing.id, version);
    } else {
      liveProgress.value = null;
      pendingSubmission = undefined;
    }
    scrollFeedToBottom(true);
  } catch (e) {
    if (!polling.isCurrent(version)) return;
    const classified = classifyPollingError(e, { timedOut: req.timedOut() });
    if (classified.kind === "abort") return;
    error.value =
      classified.kind === "http"
        ? formatLiteratureError(e, "暂时无法读取这段对话，请点击历史记录重试。")
        : req.timedOut()
          ? "读取对话超时，请点击历史记录重试。"
          : "暂时无法连接文献问答服务，请点击历史记录重试。";
  } finally {
    req.cleanup();
    if (answerController === req.controller) answerController = undefined;
  }
}

// Pausing ends the SSE subscription. Another visitor can still resume or cancel.
watch([pausedTurn, control], ([turn, action], _, onCleanup) => {
  if (!turn || action) return;
  const controller = new AbortController();
  let pending = false;
  async function sync(id: string) {
    if (pending || document.hidden || answerController || control.value) return;
    pending = true;
    try {
      const record = await literatureRequest<HistoryRecord>(
        `history/${encodeURIComponent(id)}`, undefined, controller.signal,
      );
      if (controller.signal.aborted || pausedTurn.value !== turn || control.value || answerController) return;
      if (record.status === "paused" && record.reason_code === turn?.reason_code &&
          record.latency_ms === turn?.latency_ms) return;
      controlError.value = "";
      upsertTurn(record);
      historyPanel.value?.refresh();
      if (record.status === "processing") void attachProgressStream(id, polling.nextVersion());
    } catch (e) {
      if (!controller.signal.aborted && e instanceof LiteratureRequestError && e.status === 404) {
        controlError.value = "这段对话已不可用，请刷新历史记录。";
      }
    } finally {
      pending = false;
    }
  }
  const refresh = () => void sync(turn.id);
  const timer = window.setInterval(refresh, 15000);
  window.addEventListener("focus", refresh);
  document.addEventListener("visibilitychange", refresh);
  onCleanup(() => {
    controller.abort();
    window.clearInterval(timer);
    window.removeEventListener("focus", refresh);
    document.removeEventListener("visibilitychange", refresh);
  });
});

async function controlTurn(action: "pause" | "resume" | "cancel") {
  const current = processingTurn.value ?? pausedTurn.value;
  if (!current || control.value) return;
  const { id } = current;
  control.value = action;
  controlError.value = "";
  try {
    const record = await literatureRequest<HistoryRecord>(`history/${encodeURIComponent(id)}/${action}`, {});
    // The old stream can finish while the control request is in flight.
    if ((processingTurn.value ?? pausedTurn.value) !== current) return;
    polling.clearPoll();
    const version = polling.nextVersion();
    answerController?.abort();
    stopStream();
    upsertTurn(record);
    pendingSubmission = undefined;
    error.value = "";
    historyPanel.value?.refresh();
    if (record.status === "processing") {
      if (action === "cancel") {
        controlError.value = "正在停止后台任务，稍后将更新进度。";
        void pollProcessingTurn(id, version);
      } else {
        void attachProgressStream(id, version);
      }
    }
  } catch (e) {
    if ((processingTurn.value ?? pausedTurn.value)?.id === id) {
      controlError.value = formatLiteratureError(e, "操作失败，请重试。");
    }
  } finally {
    control.value = null;
  }
}

function onManaged(id: string, action: string, title?: string) {
  if (conversationId.value !== id) return;
  if (action === "rename") customTitle.value = title ?? "";
  if (action === "delete") startNewConversation();
}

function historyLoaded(resumeId?: string) {
  historyReady.value = true;
  if (!turns.value.length && !pendingSubmission && resumeId) {
    void openConversation(resumeId);
  }
}

function startNewConversation() {
  if (asking.value) return;
  polling.clearPoll();
  stopStream();
  answerController?.abort();
  polling.nextVersion();
  conversationId.value = null;
  customTitle.value = "";
  controlError.value = "";
  turns.value = [];
  liveProgress.value = null;
  error.value = "";
  pendingSubmission = undefined;
  question.value = "";
  void nextTick(() => {
    resizeTextarea();
    questionInput.value?.focus();
  });
}

function pickExample(example: string) {
  if (asking.value) return;
  question.value = example;
  void nextTick(() => {
    resizeTextarea();
    questionInput.value?.focus();
  });
}

function onComposerKeydown(event: KeyboardEvent) {
  if (event.key !== "Enter" || event.shiftKey) return;
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  void ask();
}

async function ask(fresh = false) {
  if (!canAsk.value) return;
  polling.clearPoll();
  stopStream();
  answerController?.abort();
  const version = polling.nextVersion();
  const req = polling.createAbortable(15000);
  const text = question.value.trim();
  const targetConv = conversationId.value ?? undefined;
  try {
    answerController = req.controller;
    submitting.value = true;
    controlError.value = "";
    submittingQuestion.value = text;
    liveProgress.value = null;
    error.value = "";
    scrollFeedToBottom(true);
    if (
      fresh ||
      !pendingSubmission ||
      pendingSubmission.question !== text ||
      pendingSubmission.conversation_id !== targetConv
    ) {
      pendingSubmission = {
        question: text,
        request_id: createUuid(),
        ...(targetConv ? { conversation_id: targetConv } : {}),
      };
    }
    const record = await literatureRequest<HistoryRecord>("ask", pendingSubmission, req.signal);
    if (!polling.isCurrent(version)) return;
    submitting.value = false;
    submittingQuestion.value = "";
    question.value = "";
    upsertTurn(record);
    scrollFeedToBottom(true);
    historyPanel.value?.refresh();
    if (record.status === "processing") {
      void attachProgressStream(record.id, version);
    } else {
      pendingSubmission = undefined;
    }
  } catch (e) {
    if (!polling.isCurrent(version)) return;
    if (!req.timedOut() && isAbortError(e)) return;
    submitting.value = false;
    submittingQuestion.value = "";
    if (e instanceof LiteratureRequestError && typeof e.status === "number" && e.status >= 400) {
      if (e.status === 409 || e.status === 503 || e.status === 404) pendingSubmission = undefined;
      error.value = formatLiteratureError(e, "文献问答暂不可用，请稍后重试。");
    } else {
      error.value = req.timedOut()
        ? "提交响应超时，请先刷新历史确认是否已接收，重试会沿用本次提交编号。"
        : e instanceof TypeError || e instanceof SyntaxError
          ? "暂时无法连接文献问答服务，请检查连接后重试。"
          : formatLiteratureError(e, "文献问答暂不可用，请稍后重试。");
    }
  } finally {
    req.cleanup();
    if (answerController === req.controller) answerController = undefined;
  }
}

function reaskTurn(turn: HistoryRecord) {
  if (asking.value) return;
  if (turns.value.length <= 1) {
    conversationId.value = null;
    customTitle.value = "";
    turns.value = [];
  }
  question.value = turn.question;
  void ask(true);
}

const maxPages = computed(() => Math.max(1, ...documents.value.map((d) => d.page_count)));
const grouped = (n: number) => n.toLocaleString("zh-CN");
const sig = computed(() => {
  const docs = documents.value;
  if (!docs.length) return null;
  const slot = 300 / docs.length;
  const bw = Math.min(30, slot * 0.78);
  return {
    spines: docs.map((d, i) => {
      const h = 18 + (d.page_count / maxPages.value) * 92;
      return { id: d.id, x: i * slot, y: 116 - h, w: bw, h, pages: d.page_count, tone: `n${(i % 3) + 1}` };
    }),
    labels: slot >= 18,
    count: docs.length,
    pages: docs.reduce((sum, d) => sum + d.page_count, 0),
    chunks: docs.reduce((sum, d) => sum + d.chunk_count, 0),
  };
});

onBeforeUnmount(() => {
  libraryController?.abort();
  answerController?.abort();
  stopStream();
});

load();
</script>

<template>
  <div class="overview literature-page">
    <PageHeader description="带着问题阅读文献，支持多轮对话并让每一条回答都有可核查的依据。">
      <template #actions>
        <span class="connection" :class="{ offline: !!loadError || (!loading && !enabled) }"
          ><span></span
          >{{ loading ? "正在读取" : loadError ? "连接待检查" : enabled ? (documents.length ? "文献库已连接" : "问答已启用") : "问答未启用" }}</span
        ><button class="button" :disabled="loading || asking" @click="load">
          <RefreshCw :size="15" :class="{ spinning: loading }" />刷新文献库
        </button>
        <PaperIntake v-if="intakeEnabled" :indexed-count="documents.length" @published="load" />
      </template>
      <template v-if="isGarden && (loading || sig)" #visual>
        <figure class="lit-sig">
          <svg
            v-if="sig"
            viewBox="0 0 420 134"
            preserveAspectRatio="xMidYMid meet"
            aria-hidden="true"
            focusable="false"
          >
            <g v-for="s in sig.spines" :key="s.id" class="sig-spine" :class="s.tone">
              <rect :x="s.x.toFixed(1)" :y="s.y.toFixed(1)" :width="s.w.toFixed(1)" :height="s.h.toFixed(1)" rx="7" />
              <line
                :x1="(s.x + 7).toFixed(1)"
                :x2="(s.x + s.w - 7).toFixed(1)"
                :y1="(s.y + 10).toFixed(1)"
                :y2="(s.y + 10).toFixed(1)"
              />
              <text v-if="sig.labels" class="sig-m" :x="(s.x + s.w / 2).toFixed(1)" y="130" text-anchor="middle">{{ s.pages }}</text>
            </g>
            <text class="sig-n" x="420" y="62" text-anchor="end">{{ sig.count }}</text>
            <text class="sig-t" x="420" y="84" text-anchor="end">篇文献</text>
            <text class="sig-m" x="420" y="104" text-anchor="end">{{ grouped(sig.chunks) }} 个片段</text>
          </svg>
          <div v-else class="lit-sig-empty skeleton" aria-hidden="true"></div>
          <figcaption>
            柱高 = PDF 页数 ·
            <span class="nw">共 <b>{{ sig ? grouped(sig.pages) : "—" }}</b> 页</span><template v-if="enabled"> · <span class="nw">{{ generalQuestions ? "科研问答使用本地证据" : "不检索互联网" }}</span></template>
          </figcaption>
        </figure>
      </template>
    </PageHeader>

    <div class="lit-main">
      <p v-if="loading" class="card lit-state" role="status">
        <RefreshCw :size="18" class="spinning" aria-hidden="true" />正在读取文献库…
      </p>
      <div v-else-if="loadError" class="card lit-state" role="alert">
        <p>{{ loadError }}</p>
        <button class="button" @click="load">重新加载</button>
      </div>

      <section v-else class="card lit-chat" aria-label="科研问答对话区">
        <!-- Sticky chat header -->
        <header class="lit-chat-head">
          <div class="lit-chat-title-group">
            <h2>{{ conversationTitle }}</h2>
            <span v-if="inConversation" class="lit-badge">共 {{ turns.length }} 轮</span>
            <span class="lit-chat-hint">{{ inConversation ? "自动参考近 4 轮已完成问答" : "文献与实验数据联合问答" }}</span>
          </div>
          <div v-if="inConversation" class="thread-exports">
            <button type="button" title="导出整段对话为 Markdown" @click="downloadResearchNote(turns, conversationTitle)">
              <Download :size="14" />整段笔记
            </button>
          </div>
          <button
            type="button"
            class="button lit-new-btn"
            :disabled="asking || !inConversation"
            @click="startNewConversation"
          >
            <MessageSquarePlus :size="15" aria-hidden="true" />新建对话
          </button>
        </header>

        <!-- Scrollable message stream -->
        <div ref="chatFeed" class="lit-chat-feed" aria-label="对话消息列表">
          <div v-if="!turns.length && !submitting" class="lit-chat-empty">
            <div class="lit-empty-mark" aria-hidden="true"><Sparkles :size="20" /></div>
            <h3>开始一段新的科研对话</h3>
            <p>支持文献原文查证、图表读取、本地实验数据库只读查询与连续多轮追问；每条科研结论均附带可核查引用。</p>
            <div class="lit-try">
              <button
                v-for="example in examples"
                :key="example"
                type="button"
                :disabled="asking"
                @click="pickExample(example)"
              >
                {{ example }}
              </button>
            </div>
          </div>

          <div v-else class="lit-chat-messages">
            <LiteratureTurn
              v-for="(turn, idx) in turns"
              :key="turn.id"
              :turn="turn"
              :live-progress="turn.status === 'processing' ? liveProgress : null"
              :asking="asking || !!pausedTurn"
              :show-turn-number="turns.length > 1"
              :is-latest="idx === turns.length - 1"
              @reask="reaskTurn"
              @edit="pickExample"
            />

            <!-- Optimistic turn while POST /ask is in flight -->
            <div v-if="submitting" class="chat-optimistic">
              <div class="chat-opt-user">
                <div class="chat-opt-bubble">{{ submittingQuestion }}</div>
              </div>
              <LiteratureProgress :progress="liveProgress" />
            </div>
          </div>
        </div>

        <!-- Inline error banner -->
        <div v-if="error" class="lit-chat-error" role="alert">
          <p>{{ error }}</p>
          <button type="button" class="button" :disabled="!canAsk" @click="ask(false)">重试提交</button>
        </div>

        <!-- Docked bottom composer -->
        <form class="lit-composer" aria-label="提问输入框" @submit.prevent="ask()">
          <div class="lit-composer-box">
            <textarea
              id="literature-question"
              ref="questionInput"
              v-model="question"
              maxlength="2000"
              rows="2"
              :disabled="asking || !!pausedTurn"
              :placeholder="
                pausedTurn ? '请先继续或结束已暂停的任务，或新建对话。' : inConversation
                  ? '输入追问或补充条件（如：≥12000 转，查抗张指数）… Enter 发送，Shift+Enter 换行'
                  : '输入你的科研问题… Enter 发送，Shift+Enter 换行'
              "
              aria-label="输入科研问题"
              aria-describedby="literature-question-count"
              @keydown="onComposerKeydown"
            />
            <div class="lit-composer-bar">
              <span v-show="!processingTurn && !pausedTurn" class="lit-composer-hint">
                Enter 发送 · Shift+Enter 换行
                <span id="literature-question-count" class="lit-count">{{ question.length }} / 2000</span>
              </span>
              <div v-if="processingTurn || pausedTurn" class="lit-controls">
                <button v-if="pausedTurn" type="button" class="button primary lit-submit"
                  :disabled="!!control" @click="controlTurn('resume')">
                  {{ control === "resume" ? "正在恢复…" : "继续生成" }}
                </button>
                <button v-else-if="processingTurn?.can_pause" type="button" class="button lit-submit"
                  :disabled="!!control || processingTurn.pausing" @click="controlTurn('pause')">
                  {{ processingTurn.pausing || control === "pause" ? "正在暂停…" : "暂停生成" }}
                </button>
                <button type="button" class="button lit-submit lit-stop" :disabled="!!control"
                  @click="controlTurn('cancel')">
                  <Square :size="13" fill="currentColor" />{{ control === "cancel" ? "正在停止…" : pausedTurn ? "结束任务" : "停止生成" }}
                </button>
              </div>
              <button v-else class="button primary lit-submit" type="submit" :disabled="!canAsk">
                <Send :size="15" />{{ asking ? "查阅中…" : inConversation ? "发送追问" : "发送" }}
              </button>
            </div>
          </div>
          <p v-if="controlError && (processingTurn || pausedTurn)" role="status">{{ controlError }}</p>
          <p v-else-if="processingTurn?.pausing" role="status">当前模型请求或工具批次完成后将保存进度。停止生成会放弃进度。</p>
          <p class="lit-chat-disclaimer">回答依据本地文献与实验数据库，引用用于追溯来源，不替代研究结论与适用条件判断。</p>
        </form>
      </section>
    </div>

    <LiteratureHistory
      ref="historyPanel"
      class="lit-history"
      :selected-conversation="conversationId"
      :submitting="submitting || !!control"
      @ready="historyLoaded"
      @select="openConversation"
      @managed="onManaged"
    />

    <LiteratureLibrary v-if="!loading && !loadError" :documents="documents" :enabled="enabled" />
  </div>
</template>

<style scoped>
.literature-page {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}
.literature-page > * {
  grid-column: 1 / -1;
  min-width: 0;
}
.literature-page > .page-header {
  margin-bottom: 4px;
}
.lit-main {
  min-width: 0;
}

:root[data-mode="polarized"] .literature-page {
  grid-template-columns: minmax(0, 1fr) 360px;
  grid-template-rows: auto auto 1fr;
}
:root[data-mode="polarized"] .lit-main {
  grid-column: 1;
  grid-row: 2 / span 2;
}
:root[data-mode="polarized"] .lit-history {
  grid-column: 2;
  grid-row: 2;
}
:root[data-mode="polarized"] .lit-library {
  grid-column: 2;
  grid-row: 3;
}
:root[data-mode="garden"] .literature-page {
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
}
:root[data-mode="garden"] .lit-main {
  grid-column: 1;
  grid-row: 2;
}
:root[data-mode="garden"] .lit-history {
  grid-column: 2;
  grid-row: 2;
}
:root[data-mode="garden"] .lit-library {
  grid-column: 1 / -1;
  grid-row: 3;
}

/* ------------------------------------------------ docked chatbox shell */
.lit-chat {
  display: flex;
  flex-direction: column;
  height: clamp(560px, calc(100vh - 196px), 860px);
  overflow: hidden;
  padding: 0;
}
.lit-chat-head {
  flex: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  padding: 14px 20px;
  border-bottom: 1px solid var(--line-soft, var(--line));
}
:root[data-mode="garden"] .lit-chat-head {
  padding: 16px 22px;
}
.lit-chat-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  min-width: 0;
  flex: 1 1 210px;
}
.lit-chat-title-group h2 {
  margin: 0;
  font-size: 15.5px;
  font-weight: 700;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
:root[data-mode="garden"] .lit-chat-title-group h2 {
  font-size: 16.5px;
  font-weight: 600;
}
.lit-chat-hint {
  font-size: 12px;
  color: var(--text-3);
  white-space: nowrap;
}
.thread-exports, .thread-exports button {
  display: flex;
  gap: 10px;
  align-items: center;
  font-size: 12px;
  color: var(--text-2);
}
.thread-exports button { min-height: 32px; gap: 4px; }
.thread-exports button:hover { color: var(--accent-ink, var(--accent)); }
.lit-controls { margin-left: auto; display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
.lit-stop { color: var(--danger, #bd4b32); }
.lit-new-btn {
  flex: none;
}
:root[data-mode="polarized"] .lit-new-btn {
  min-height: 32px;
  padding: 0 12px;
  font-size: 13px;
}

/* ------------------------------------------------ scrollable feed */
.lit-chat-feed {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 20px 22px;
  scroll-behavior: smooth;
}
:root[data-mode="garden"] .lit-chat-feed {
  padding: 22px 24px;
}
.lit-chat-messages {
  display: grid;
  gap: 20px;
}

.lit-chat-empty {
  height: 100%;
  min-height: 280px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 16px 12px;
}
.lit-empty-mark {
  width: 44px;
  height: 44px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--accent-ink, var(--accent));
  background: color-mix(in srgb, var(--accent) 13%, transparent);
  margin-bottom: 12px;
}
.lit-chat-empty h3 {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  color: var(--text);
}
:root[data-mode="garden"] .lit-chat-empty h3 {
  font-size: 18.5px;
  font-weight: 600;
}
.lit-chat-empty p {
  margin: 8px 0 0;
  max-width: 500px;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--text-2);
}
.lit-try {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: 18px;
  max-width: 620px;
}
.lit-try button {
  min-height: 34px;
  padding: 6px 14px;
  border-radius: 999px;
  font-size: 13px;
  line-height: 1.5;
  text-align: left;
  color: var(--text-2);
  transition: color 0.18s, border-color 0.18s, background 0.2s, transform 0.3s var(--spring);
}
:root[data-mode="polarized"] .lit-try button {
  border: 1px solid var(--line);
  background: color-mix(in srgb, var(--text) 3%, transparent);
}
:root[data-mode="polarized"] .lit-try button:hover:not(:disabled) {
  color: var(--text);
  border-color: var(--line-strong);
}
:root[data-mode="garden"] .lit-try button {
  color: var(--text);
  background: var(--surface-2);
  box-shadow: inset 0 0 0 1px var(--surface), var(--shadow-sm);
}
:root[data-mode="garden"] .lit-try button:hover:not(:disabled) {
  background: var(--surface);
  transform: translateY(-2px);
}

.chat-optimistic {
  display: grid;
  gap: 14px;
  padding-top: 18px;
  border-top: 1px dashed var(--line-soft, var(--line));
}
.chat-opt-user {
  display: flex;
  justify-content: flex-end;
}
.chat-opt-bubble {
  max-width: min(84%, 640px);
  padding: 11px 16px;
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  border-radius: 16px 16px 4px 16px;
  background: color-mix(in srgb, var(--accent) 14%, var(--surface-2));
  border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
}
:root[data-mode="garden"] .chat-opt-bubble {
  border-radius: 20px 20px 6px 20px;
  background: var(--accent-tint);
  border-color: transparent;
}

/* ------------------------------------------------ inline error */
.lit-chat-error {
  flex: none;
  margin: 0 18px 10px;
  padding: 10px 14px;
  border-radius: 12px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  font-size: 13px;
  color: var(--text);
  border: 1px solid color-mix(in srgb, var(--bad) 38%, transparent);
  background: color-mix(in srgb, var(--bad) 8%, transparent);
}
.lit-chat-error p {
  margin: 0;
  flex: 1;
  min-width: 180px;
}

/* ------------------------------------------------ docked composer */
.lit-composer {
  flex: none;
  padding: 12px 18px 14px;
  border-top: 1px solid var(--line-soft, var(--line));
  background: color-mix(in srgb, var(--surface) 82%, transparent);
}
:root[data-mode="garden"] .lit-composer {
  padding: 14px 20px 16px;
}
.lit-composer-box {
  display: grid;
  gap: 6px;
  padding: 6px 8px 6px 12px;
  border-radius: 16px;
  transition: border-color 0.2s, box-shadow 0.2s;
}
:root[data-mode="polarized"] .lit-composer-box {
  border: 1px solid var(--line);
  background: color-mix(in srgb, var(--bg) 68%, transparent);
}
:root[data-mode="polarized"] .lit-composer-box:hover {
  border-color: var(--line-strong);
}
:root[data-mode="polarized"] .lit-composer-box:has(textarea:focus-visible) {
  border-color: var(--focus);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--focus) 26%, transparent);
}
:root[data-mode="garden"] .lit-composer-box {
  border-radius: 20px;
  background: var(--surface-2);
  box-shadow:
    inset 0 0 0 1px var(--surface),
    inset 0 2px 8px color-mix(in srgb, var(--accent) 6%, transparent);
}
:root[data-mode="garden"] .lit-composer-box:has(textarea:focus-visible) {
  box-shadow:
    inset 0 0 0 1.5px color-mix(in srgb, var(--focus) 55%, var(--surface)),
    0 0 0 3px color-mix(in srgb, var(--focus) 14%, transparent);
}
.lit-composer-box textarea {
  display: block;
  width: 100%;
  min-height: 44px;
  max-height: 152px;
  padding: 6px 4px 2px 0;
  border: 0;
  background: transparent;
  resize: none;
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--text);
}
.lit-composer-box textarea:focus-visible {
  outline: none;
}
.lit-composer-box textarea::placeholder {
  color: var(--text-3);
}
.lit-composer-box textarea:disabled {
  opacity: 0.6;
  cursor: progress;
}
.lit-composer-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-top: 2px;
}
.lit-composer-hint {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  font-size: 11.5px;
  color: var(--text-3);
}
.lit-count {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}
.lit-submit {
  flex-shrink: 0;
  min-height: 34px;
  padding: 0 14px;
}
.lit-chat-disclaimer {
  margin: 7px 2px 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-3);
  text-align: center;
}

.lit-badge {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
}
:root[data-mode="polarized"] .lit-badge {
  padding: 2px 8px;
  border: 1px solid var(--line);
  border-radius: 999px;
}
:root[data-mode="garden"] .lit-badge {
  font-size: 12.5px;
  padding: 2px 9px;
  border-radius: 999px;
  background: var(--surface-2);
}
.nw {
  white-space: nowrap;
}

.lit-state {
  padding: 26px 22px;
  text-align: center;
  color: var(--text-2);
  font-size: 13px;
  line-height: 1.8;
}
p.lit-state {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
}
.lit-state > svg {
  color: var(--accent-ink);
}
.lit-state .button {
  margin-top: 10px;
}

/* ------------------------------------------------ garden signature */
.lit-sig {
  position: relative;
  margin: 0;
  width: 420px;
  max-width: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.lit-sig svg {
  display: block;
  width: 100%;
  height: auto;
  max-height: 146px;
  overflow: visible;
}
.lit-sig-empty {
  width: 100%;
  aspect-ratio: 420 / 134;
}
.lit-sig figcaption {
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-2);
}
.lit-sig figcaption b {
  font-family: var(--font-mono);
  font-weight: 500;
  color: var(--text);
}
.sig-spine.n1 { --n: var(--accent); }
.sig-spine.n2 { --n: color-mix(in oklab, var(--accent) 78%, var(--surface)); }
.sig-spine.n3 { --n: color-mix(in oklab, var(--accent) 62%, var(--surface)); }
.sig-spine rect {
  fill: var(--n);
  transform-box: fill-box;
  transform-origin: 50% 100%;
  animation: lit-grow 0.9s var(--spring) backwards;
}
.sig-spine:nth-child(2) rect { animation-delay: 0.05s; }
.sig-spine:nth-child(3) rect { animation-delay: 0.1s; }
.sig-spine:nth-child(4) rect { animation-delay: 0.15s; }
.sig-spine:nth-child(n + 5) rect { animation-delay: 0.2s; }
@keyframes lit-grow {
  from { scale: 1 0.2; opacity: 0; }
}
.sig-spine line {
  stroke: var(--surface);
  stroke-opacity: 0.7;
  stroke-width: 1.4;
}
.sig-n {
  font-family: var(--font-display);
  font-variation-settings: "SOFT" 100, "WONK" 0, "opsz" 144;
  font-size: 46px;
  font-weight: 340;
  letter-spacing: -0.02em;
  fill: var(--text);
}
.sig-t {
  font-family: var(--font-body);
  font-size: 11.5px;
  fill: var(--text-2);
}
.sig-m {
  font-family: var(--font-mono);
  font-size: 10.5px;
  fill: var(--text-2);
}

@media (max-width: 1100px) {
  :root[data-mode="polarized"] .literature-page {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: none;
  }
  :root[data-mode="polarized"] .lit-main,
  :root[data-mode="polarized"] .lit-history,
  :root[data-mode="polarized"] .lit-library {
    grid-column: 1;
    grid-row: auto;
  }
}
@media (max-width: 980px) {
  :root[data-mode="garden"] .literature-page {
    grid-template-columns: minmax(0, 1fr);
  }
  :root[data-mode="garden"] .lit-main,
  :root[data-mode="garden"] .lit-history,
  :root[data-mode="garden"] .lit-library {
    grid-column: 1;
    grid-row: auto;
  }
}
@media (max-width: 720px) {
  .literature-page {
    gap: 14px;
  }
  .lit-chat {
    height: clamp(500px, calc(100vh - 150px), 780px);
  }
  .lit-chat-head {
    padding: 12px 14px;
    gap: 6px 12px;
  }
  .lit-chat-title-group {
    flex: 1 0 100%;
    flex-wrap: nowrap;
  }
  .lit-chat-title-group .lit-badge { flex-shrink: 0; }
  .lit-chat-feed {
    padding: 16px 14px;
  }
  .lit-composer {
    padding: 10px 12px 12px;
  }
  .lit-chat-hint {
    display: none;
  }
  .lit-sig {
    width: 100%;
  }
}
</style>
