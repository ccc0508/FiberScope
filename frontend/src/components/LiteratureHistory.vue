<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from "vue";
import { ChevronDown, Download, Ellipsis, History, Pin, RefreshCw, Search } from "lucide-vue-next";
import { downloadTurns } from "../qaExport";
import { type ConversationThread, literatureRequest, secondsLabel, stateNames, timeLabel, type HistoryItem } from "../literature";
import { describeHttpError, downloadBlob, isAbortError } from "../http";
import { apiPath } from "../urls";

const props = defineProps<{ selectedConversation?: string | null; submitting?: boolean }>();
const emit = defineEmits<{ select: [conversationId: string]; ready: [resumeId?: string]; managed: [id: string, action: string, title?: string] }>();
const items = ref<HistoryItem[]>([]), search = ref(""), page = ref(1), total = ref(0), pages = ref(0);
const loading = ref(false), error = ref(""), exporting = ref(false), exportError = ref(""), exportNotice = ref("");
const trash = ref(false);
const menu = ref("");
const saving = ref(false);
const dialog = ref<HTMLDialogElement>();
const draft = ref("");
const target = ref<HistoryItem>();
const operation = ref<"rename" | "delete">("rename");
const manageError = ref("");
type Action = "rename" | "pin" | "unpin" | "delete" | "restore" | "md" | "csv";

function switchList() {
  trash.value = !trash.value;
  items.value = [];
  total.value = 0;
  pages.value = 0;
  search.value = "";
  menu.value = "";
  manageError.value = "";
  exportError.value = "";
  exportNotice.value = "";
  find();
}

async function confirmChange(item: HistoryItem, action: "rename" | "delete") {
  target.value = item;
  operation.value = action;
  draft.value = (item.title || item.question).slice(0, 100);
  manageError.value = "";
  await nextTick();
  dialog.value?.showModal();
  dialog.value?.querySelector("input")?.select();
}

async function manage(item: HistoryItem, action: Action) {
  if (saving.value) return;
  const id = item.conversation_id || item.id;
  const url = `conversations/${encodeURIComponent(id)}`;
  saving.value = true;
  manageError.value = "";
  try {
    if (action === "csv" || action === "md") {
      const thread = await literatureRequest<ConversationThread>(url);
      downloadTurns(thread.turns, thread.title || item.question, action);
    } else {
      const result = await literatureRequest<{ title?: string }>(url + "/manage", {
        action, ...(action === "rename" ? { title: draft.value.trim() } : {}),
      });
      emit("managed", id, action, result.title);
      if (items.value.length === 1 && page.value > 1 && (action === "delete" || action === "restore")) page.value--;
      await refresh();
    }
    menu.value = "";
    dialog.value?.close();
  } catch (e) {
    manageError.value = describeHttpError(e, "对话操作失败，请重试。");
  } finally {
    saving.value = false;
  }
}

let controller: AbortController | undefined;
let exportController: AbortController | undefined;
let disposed = false;
let readySent = false;
async function refresh() {
  controller?.abort();
  const current = new AbortController();
  controller = current;
  loading.value = true;
  error.value = "";
  const timer = window.setTimeout(() => current.abort(), 15000);
  try {
    const canResume = !trash.value && !search.value && page.value === 1;
    const query = new URLSearchParams({
      page: String(page.value),
      page_size: "6",
      q: search.value,
      grouped: "true",
      deleted: String(trash.value),
    });
    const result = await literatureRequest<{
      data: HistoryItem[];
      resume_conversation_id?: string | null;
      pagination: { total: number; total_pages: number };
    }>(`history?${query}`, undefined, current.signal, { timeoutMs: 0 });
    if (current.signal.aborted || disposed) return;
    items.value = result.data;
    total.value = result.pagination.total;
    pages.value = result.pagination.total_pages;
    // A list switch may abort the initial request. Signal readiness on the first successful load.
    if (!readySent) {
      readySent = true;
      const fallback = items.value.find(item => item.status === "processing") ?? items.value[0];
      emit("ready", canResume ? result.resume_conversation_id ?? fallback?.conversation_id ?? fallback?.id : undefined);
    }
  } catch (e) {
    if (disposed || controller !== current) return;
    error.value = current.signal.aborted ? "历史读取超时，请重试。" : describeHttpError(e, "历史读取失败。");
  } finally {
    clearTimeout(timer);
    if (controller === current) loading.value = false;
  }
}
function find() { page.value = 1; refresh(); }
function move(offset: number) { page.value += offset; refresh(); }
/** fetch -> Blob -> <a download>; 404/503 stay in the panel with their request_id. */
async function download() {
  if (exporting.value) return;
  exportController?.abort();
  const current = new AbortController();
  exportController = current;
  exporting.value = true;
  exportError.value = "";
  exportNotice.value = "";
  try {
    const result = await downloadBlob(apiPath("literature/history/export"), {
      signal: current.signal,
      timeoutMs: 60000,
      filename: "literature-qa.jsonl",
      fallbackMessage: (status) => `导出失败（HTTP ${status}），请稍后重试。`,
    });
    if (!disposed) exportNotice.value = `已导出 ${result.filename}。`;
  } catch (e) {
    if (disposed || isAbortError(e)) return;
    exportError.value = describeHttpError(e, "导出失败。");
  } finally {
    if (exportController === current) exportController = undefined;
    if (!disposed) exporting.value = false;
  }
}
defineExpose({ refresh });
onBeforeUnmount(() => { disposed = true; controller?.abort(); exportController?.abort(); });
refresh();
</script>

<template>
  <details class="card history-panel" open>
    <summary>
      <History class="lh-icon" :size="17" aria-hidden="true" />
      <span class="lh-title">对话历史</span>
      <span class="lh-count">{{ total }} 段对话</span>
      <ChevronDown class="lh-chevron" :size="17" aria-hidden="true" />
    </summary>
    <div class="history-mode">
      <p class="history-note">{{ trash ? "已删除的对话可在这里恢复。" : "公开共享，所有访问者均可管理对话和停止生成。" }}</p>
      <button type="button" :disabled="saving" @click="switchList">{{ trash ? "返回历史" : "回收站" }}</button>
    </div>
    <div class="history-tools">
      <form class="lh-search" role="search" @submit.prevent="find">
        <Search :size="15" aria-hidden="true" />
        <input v-model="search" aria-label="搜索历史问题" placeholder="搜索标题或问题" maxlength="200" />
        <button class="lh-go" :disabled="loading">搜索</button>
      </form>
      <button v-if="!trash" class="button lh-export" :disabled="loading || exporting" @click="download"><Download :size="14" />{{ exporting ? "正在导出…" : "导出全部记录" }}</button>
    </div>
    <div v-if="exportError" class="history-error history-export-error" role="alert"><p>{{ exportError }}</p> <button class="button" :disabled="exporting" @click="download">重新导出</button></div>
    <p v-else-if="exportNotice" class="history-state history-export-notice" role="status">{{ exportNotice }}</p>
    <p v-if="manageError && !dialog?.open" role="alert" class="history-error">{{ manageError }}</p>
    <div v-if="error" class="history-error" role="alert"><p>{{ error }}</p> <button class="button" :disabled="loading" @click="refresh()">重试</button></div>
    <p v-else-if="loading && !items.length" class="history-state" role="status">正在读取历史…</p>
    <p v-else-if="!items.length" class="history-state">{{ search ? "没有匹配的问题。" : trash ? "回收站为空。" : "暂无记录，开始提问后会自动保存。" }}</p>
    <ol v-else class="history-list" :class="{ refreshing: loading }" :aria-busy="loading">
      <li v-for="item in items" :key="item.conversation_id || item.id">
        <div class="lh-item">
          <button
            type="button"
            :class="[
              'history-row',
              {
                selected: Boolean(props.selectedConversation && (item.conversation_id || item.id) === props.selectedConversation),
              },
            ]"
            :aria-current="props.selectedConversation && (item.conversation_id || item.id) === props.selectedConversation ? 'true' : undefined"
            :disabled="props.submitting || trash"
            @click="emit('select', item.conversation_id || item.id)"
          >
            <span class="lh-q"><Pin v-if="item.pinned_at && !trash" :size="12" aria-label="已置顶" /> {{ item.title || item.question }}</span>
            <span
              v-if="(item.turn_count ?? 1) > 1 && item.latest_question && item.latest_question !== item.question"
              class="lh-follow"
            >最新：{{ item.latest_question }}</span>
            <span class="lh-meta"
              ><span class="lh-state" :class="`s-${item.status}`"><i aria-hidden="true"></i>{{ stateNames[item.status] }}</span
              ><span v-if="(item.turn_count ?? 1) > 1" class="lh-turn nw">共 {{ item.turn_count }} 轮</span
              ><span class="nw"><span class="lh-sep">· </span>{{ timeLabel(item.created_at) }}</span
              ><span v-if="(item.turn_count ?? 1) <= 1 && item.latency_ms != null" class="nw"><span class="lh-sep">· </span>用时 {{ secondsLabel(item.latency_ms) }}</span></span
            >
          </button>
          <button v-if="trash" class="lh-more" :disabled="saving || props.submitting" @click="manage(item, 'restore')">恢复</button>
          <button v-else type="button" class="lh-more" :disabled="saving || props.submitting"
            :aria-label="'管理对话 ' + (item.title || item.question)" :aria-expanded="menu === item.id"
            @click="menu = menu === item.id ? '' : item.id">
            <Ellipsis :size="17" />
          </button>
        </div>
        <div v-if="!trash && menu === item.id" class="lh-actions" @keydown.esc="menu = ''">
          <button :disabled="saving || props.submitting" @click="confirmChange(item, 'rename')">重命名</button>
          <button :disabled="saving" @click="manage(item, item.pinned_at ? 'unpin' : 'pin')">
            {{ item.pinned_at ? "取消置顶" : "置顶" }}
          </button>
          <button :disabled="saving" @click="manage(item, 'md')">导出科研笔记</button>
          <button :disabled="saving" @click="manage(item, 'csv')">导出 CSV</button>
          <button class="lh-danger" :disabled="saving || props.submitting || item.status === 'processing'"
            :title="item.status === 'processing' ? '请先停止生成' : undefined" @click="confirmChange(item, 'delete')">删除</button>
        </div>
      </li>
    </ol>
    <div class="history-pagination">
      <button class="button" :disabled="loading || page <= 1" @click="move(-1)">上一页</button
      ><span class="lh-page">{{ page }} / {{ Math.max(1, pages) }}</span
      ><button class="button" :disabled="loading || page >= pages" @click="move(1)">下一页</button
      ><button class="button lh-refresh" :disabled="loading" @click="refresh()">
        <RefreshCw :size="13" :class="{ spinning: loading }" aria-hidden="true" />刷新历史
      </button>
    </div>
    <dialog ref="dialog" class="lh-dialog" aria-labelledby="lh-dialog-title"
      @cancel="saving && $event.preventDefault()" @close="manageError = ''">
      <form v-if="target" @submit.prevent="manage(target, operation)">
        <h3 id="lh-dialog-title">{{ operation === "rename" ? "重命名对话" : "删除这段对话？" }}</h3>
        <input v-if="operation === 'rename'" v-model="draft" required maxlength="100" aria-label="对话名称" />
        <p v-else>「{{ target.title || target.question.slice(0, 60) }}」的全部问答将移入回收站，所有访问者的历史列表都会同步移除。可在回收站恢复。</p>
        <p v-if="manageError" role="alert">{{ manageError }}</p>
        <footer>
          <button type="button" class="button" :disabled="saving" @click="dialog?.close()">取消</button>
          <button class="button primary" :disabled="saving || (operation === 'rename' && !draft.trim())">
            {{ operation === "rename" ? "保存名称" : "移入回收站" }}
          </button>
        </footer>
      </form>
    </dialog>
  </details>
</template>

<style scoped>
.history-mode, .lh-item, .lh-actions, .lh-dialog footer {
  display: flex;
  align-items: center;
  gap: 6px;
  justify-content: space-between;
}
.lh-item { min-width: 0; }
.history-mode button, .lh-more, .lh-actions button {
  color: var(--text-2);
  padding: 6px;
  font-size: 12px;
  flex-shrink: 0;
  white-space: nowrap;
  border-radius: 6px;
}
.lh-more { min-width: 32px; min-height: 32px; display: grid; place-items: center; }
.lh-actions { flex-wrap: wrap; justify-content: flex-start; gap: 2px; padding: 4px 6px; }
.lh-actions .lh-danger { color: var(--danger, #ba4530); }
.lh-more:hover, .lh-actions button:hover, .history-mode button:hover { background: var(--accent-tint); }
.lh-dialog {
  width: min(400px, 92vw);
  color: var(--text);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 14px;
  padding: 24px;
  margin: auto;
  box-shadow: var(--shadow-sm);
}
.lh-dialog::backdrop { background: rgb(14 28 34 / 38%); }
.lh-dialog form { display: grid; gap: 18px; min-width: 0; }
.lh-dialog p { font-size: 14px; line-height: 1.7; overflow-wrap: anywhere; }
.lh-dialog footer { justify-content: flex-end; }
.lh-dialog input { border: 1px solid var(--line); border-radius: 6px; color: inherit; width: 100%; padding: 10px; }

/* v1 side card (dark HUD list) / v4 glass history tile with pill rows */
.history-panel {
  padding: 22px;
  min-width: 0;
}
:root[data-mode="garden"] .history-panel {
  padding: 22px 24px;
}
summary {
  position: relative;
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 10px;
  padding-right: 30px;
  cursor: pointer;
  list-style: none;
  border-radius: var(--radius-xs);
}
summary::-webkit-details-marker {
  display: none;
}
.lh-icon {
  align-self: center;
  color: var(--text-3);
}
.lh-title {
  font-size: 17px;
  font-weight: 700;
  letter-spacing: 0.02em;
  color: var(--text);
}
:root[data-mode="garden"] .lh-icon {
  display: none;
}
:root[data-mode="garden"] .lh-title {
  font-size: 19px;
  font-weight: 500;
  letter-spacing: 0.03em;
}
.lh-count {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
}
:root[data-mode="polarized"] .lh-count {
  padding: 2px 8px;
  border: 1px solid var(--line);
  border-radius: 999px;
}
:root[data-mode="garden"] .lh-count {
  font-size: 14px;
}
.lh-chevron {
  position: absolute;
  right: 0;
  top: 2px;
  color: var(--text-2);
  transition: transform 0.25s var(--ease);
}
.history-panel:not([open]) .lh-chevron {
  transform: rotate(-90deg);
}
.history-note,
.history-state {
  margin-top: 8px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--text-2);
}
.history-state {
  margin: 16px 0 4px;
  color: var(--text-3);
}

/* ------------------------------------------------ search + export */
.history-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 14px 0 12px;
}
.lh-search {
  flex: 1 1 200px;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  min-height: 38px;
  padding: 0 4px 0 12px;
  color: var(--text-3);
  transition:
    border-color 0.2s,
    box-shadow 0.2s;
}
.lh-search input {
  flex: 1;
  min-width: 0;
  padding: 8px 0;
  border: 0;
  background: transparent;
  color: var(--text);
  font-size: 13px;
}
.lh-search input::placeholder {
  color: var(--text-3);
}
.lh-search input:focus-visible {
  outline: none;
}
.lh-search:has(input:focus-visible) {
  border-color: var(--focus);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--focus) 28%, transparent);
}
.lh-go {
  flex-shrink: 0;
  min-height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  font-size: 12.5px;
  color: var(--text);
  white-space: nowrap;
  transition: background 0.2s;
}
.lh-go:focus-visible {
  outline-offset: 1px;
}
.lh-export {
  flex-shrink: 0;
}
:root[data-mode="polarized"] .lh-search {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
}
:root[data-mode="polarized"] .lh-search:hover {
  border-color: var(--line-strong);
}
:root[data-mode="polarized"] .lh-go {
  border-radius: var(--radius-xs);
  background: color-mix(in srgb, var(--text) 7%, transparent);
}
:root[data-mode="polarized"] .lh-go:hover:not(:disabled) {
  background: color-mix(in srgb, var(--text) 13%, transparent);
}
:root[data-mode="polarized"] .lh-export {
  min-height: 38px;
  padding: 0 12px;
  font-size: 13px;
}
:root[data-mode="garden"] .lh-search {
  border: 1px solid transparent;
  border-radius: 999px;
  background: color-mix(in srgb, var(--surface) 72%, transparent);
  box-shadow: inset 0 0 0 1px var(--surface), var(--shadow-sm);
}
:root[data-mode="garden"] .lh-go {
  background: var(--accent-tint);
}
:root[data-mode="garden"] .lh-go:hover:not(:disabled) {
  background: color-mix(in oklab, var(--accent) 16%, var(--surface));
}
:root[data-mode="garden"] .lh-export {
  min-height: 34px;
  font-size: 13px;
}

/* ------------------------------------------------ rows */
.history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
  transition: opacity 0.2s;
}
.history-list.refreshing {
  opacity: 0.6;
}
.history-row {
  width: 100%;
  min-width: 0;
  display: grid;
  gap: 5px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid transparent;
  text-align: left;
  color: var(--text);
  transition:
    background 0.2s,
    border-color 0.2s,
    box-shadow 0.25s;
}
.lh-q {
  font-size: 13px;
  line-height: 1.55;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
}
.lh-follow {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lh-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px 6px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-2);
}
.nw {
  white-space: nowrap;
}
.lh-turn {
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10.5px;
  color: var(--accent-ink, var(--accent));
  background: color-mix(in srgb, var(--accent) 12%, transparent);
}
.history-row.in-conv {
  border-color: color-mix(in srgb, var(--accent) 30%, transparent);
  background: color-mix(in srgb, var(--accent) 5%, transparent);
}
.lh-state {
  --st: var(--text-3);
  --st-tint: var(--surface-2);
  --st-ink: var(--text-2);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-body);
  white-space: nowrap;
}
.lh-state i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--st);
}
.lh-state.s-answered {
  --st: var(--ok);
  --st-tint: var(--ok-tint);
  --st-ink: var(--ok);
}
.lh-state.s-refused {
  --st: var(--warn);
  --st-tint: var(--warn-tint);
  --st-ink: var(--warn);
}
.lh-state.s-failed,
.lh-state.s-interrupted {
  --st: var(--bad);
  --st-tint: var(--bad-tint);
  --st-ink: var(--bad);
}
.lh-state.s-processing {
  --st: var(--accent);
  --st-tint: var(--accent-tint);
  --st-ink: var(--accent-ink);
}
.lh-state.s-processing i {
  animation: lh-pulse 1s ease-in-out infinite alternate;
}
@keyframes lh-pulse {
  to {
    opacity: 0.3;
  }
}
/* v1 .hist-i: transparent rows, a hairline frame on the open record */
:root[data-mode="polarized"] .history-row:hover {
  background: color-mix(in srgb, var(--text) 4%, transparent);
}
:root[data-mode="polarized"] .history-row.selected {
  border-color: var(--line-strong);
  background: color-mix(in srgb, var(--text) 5%, transparent);
  box-shadow: inset 2px 0 0 var(--accent);
}
/* v4 .hist: glass pills, the open record white with a lilac ring, status as a badge */
:root[data-mode="garden"] .history-list {
  gap: 8px;
}
:root[data-mode="garden"] .history-row {
  padding: 12px 14px;
  border: 0;
  border-radius: 18px;
  background: color-mix(in srgb, var(--surface-2) 70%, transparent);
  box-shadow: inset 0 0 0 1px var(--surface);
}
:root[data-mode="garden"] .history-row:hover {
  background: var(--surface);
}
:root[data-mode="garden"] .history-row.selected {
  background: var(--surface);
  box-shadow:
    inset 0 0 0 2px var(--bl),
    var(--shadow-sm);
}
:root[data-mode="garden"] .lh-q {
  font-size: 13.5px;
}
:root[data-mode="garden"] .lh-meta {
  font-size: 12px;
  gap: 4px 8px;
}
:root[data-mode="garden"] .lh-sep {
  display: none;
}
:root[data-mode="garden"] .lh-state {
  padding: 1px 9px;
  border-radius: 999px;
  background: var(--st-tint);
  color: var(--st-ink);
}
:root[data-mode="garden"] .lh-state i {
  width: 6px;
  height: 6px;
  background: currentColor;
}

/* ------------------------------------------------ footer */
.history-pagination {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--line-soft);
  font-size: 12px;
  color: var(--text-2);
}
.history-pagination .button {
  min-height: 32px;
  padding: 0 12px;
  font-size: 12.5px;
}
.lh-page {
  min-width: 40px;
  text-align: center;
  font-family: var(--font-mono);
  color: var(--text);
}
.lh-refresh {
  margin-left: auto;
}
:root[data-mode="garden"] .history-pagination {
  border-top: 0;
  padding-top: 0;
}
.history-error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin: 4px 0 10px;
  padding: 10px 12px;
  border-radius: var(--radius-xs);
  background: var(--bad-tint);
  color: var(--bad);
  font-size: 13px;
  line-height: 1.7;
}
.history-error p {
  flex: 1 1 160px;
}
@media (max-width: 720px) {
  .history-panel,
  :root[data-mode="garden"] .history-panel {
    padding: 18px 16px;
  }
  :root[data-mode="garden"] .history-panel {
    border-radius: 24px;
  }
}
</style>
