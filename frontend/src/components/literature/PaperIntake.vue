<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { BookOpen, Download, FilePlus2, X } from "lucide-vue-next";
import { apiPath } from "../../urls";
import { intakeRetryDelay } from "../../pollingBackoff";
import { downloadBlob, httpJson, type HttpRequestOptions } from "../../http";
import DiscoveryHealth from "./DiscoveryHealth.vue";

const props = defineProps<{ indexedCount: number }>();
const emit = defineEmits<{ published: [] }>();
const labels = {
  parsing: "解析中", review: "待确认", confirmed: "待建索引", failed: "解析失败",
  indexing: "建索引中", indexed: "已发布", index_failed: "建索引失败",
};
const stages: Record<string, string> = {
  config: "检查向量服务配置", copy: "检查原索引", organize: "组织章节与图表", text: "生成文本向量",
  rows: "生成表格行向量", images: "生成图片向量", verify: "校验并发布索引",
};
type Item = { id: string; filename: string; pages: number; status: keyof typeof labels; error: string | null;
  progress?: { stage?: string; done?: number; total?: number };
  summary?: { chunks: number; rows: number; images: number; warnings: number };
};
type Paper = { title: string; authors: string[]; year: number | null };
type Catalog = {
  parser_ready: boolean;
  indexed: (Partial<Paper> & { id: string; filename: string })[];
  items: Item[];
  version?: string;
};
type Review = Paper & {
  doi: string; abstract: string; preview: string; text_blocks: number; images: number; tables: number;
};

const dialog = ref<HTMLDialogElement>();
const picker = ref<HTMLInputElement>();
const catalog = ref<Catalog>();
const healthRevision = ref(0);
const selected = ref("");
const review = ref<Review>();
const authorLines = ref("");
const error = ref("");
const busy = ref(false);
const item = computed(() => catalog.value?.items.find(row => row.id === selected.value));
const parsing = computed(() => catalog.value?.items.some(row => row.status === "parsing"));
const indexing = computed(() => catalog.value?.items.some(row => row.status === "indexing"));
const pending = computed(() => parsing.value || indexing.value);
const root = apiPath("literature/intake");
const postConfirmStatuses = new Set<Item["status"]>(["confirmed", "indexing", "indexed", "index_failed"]);
let timer: number | undefined;
let session = new AbortController();
let lastVersion: string | undefined;

function openManager() {
  session = new AbortController();
  dialog.value?.showModal();
  void run(refresh);
}

function reset() {
  session.abort();
  window.clearTimeout(timer);
  selected.value = error.value = authorLines.value = "";
  catalog.value = review.value = undefined;
  busy.value = false;
}
onBeforeUnmount(reset);

function request<T>(path: string, options: HttpRequestOptions = {}) {
  return httpJson<T>(root + path, {
    ...options, signal: session.signal,
  });
}

async function run(action: () => Promise<void | "refresh">, retries = 0) {
  if (busy.value) return;
  const current = session;
  const wasPending = pending.value;
  let failed = false;
  let needsRefresh = false;
  busy.value = true;
  error.value = "";
  window.clearTimeout(timer);
  try {
    needsRefresh = (await action()) === "refresh";
    if (needsRefresh && !current.signal.aborted) await refresh();
  } catch (e) {
    failed = true;
    if (current.signal.aborted) return;
    error.value = e instanceof Error ? e.message : "请刷新后再试。";
    if (needsRefresh || wasPending || pending.value || retries > 0) {
      const delay = intakeRetryDelay(e, retries + 1);
      if (delay !== undefined) {
        error.value += " 将自动刷新导入状态。";
        timer = window.setTimeout(() => run(refresh, retries + 1), delay);
      }
    }
  } finally {
    if (!current.signal.aborted) {
      busy.value = false;
      if (pending.value && !failed) timer = window.setTimeout(() => run(refresh), 3000);
    }
  }
}

async function select(id: string) {
  const same = selected.value === id;
  selected.value = id;
  if (!item.value || ["parsing", "failed"].includes(item.value.status)) {
    review.value = undefined;
    return;
  }
  if (!same) review.value = undefined;
  const loaded = await request<Review>("/" + id);
  if (selected.value !== id) return;
  review.value = loaded;
  authorLines.value = loaded.authors.join("\n");
}

async function refresh(manual = false) {
  const initial = !catalog.value;
  const previous = item.value?.status;
  catalog.value = await request<Catalog>("");
  const nextVersion = catalog.value.version ?? "";
  if (manual || nextVersion !== lastVersion) healthRevision.value++;
  if (
    (lastVersion !== undefined && nextVersion !== lastVersion) ||
    catalog.value.indexed.length !== props.indexedCount
  ) {
    emit("published");
  }
  lastVersion = nextVersion;
  if (initial) await select(catalog.value.items[0]?.id ?? "");
  else if (
    selected.value &&
    (!review.value ||
      (previous !== item.value?.status &&
        !(previous && item.value?.status && postConfirmStatuses.has(previous) && postConfirmStatuses.has(item.value.status))))
  ) {
    await select(selected.value);
  }
}

async function upload() {
  const file = picker.value?.files?.[0];
  if (!file || !picker.value) return;
  picker.value.value = "";
  if (file.size > 25 * 1024 * 1024) {
    error.value = "PDF 不能超过 25 MB。";
    return;
  }
  await run(async () => {
    const result = await request<{ id: string }>("?filename=" + encodeURIComponent(file.name), {
      method: "POST", body: file, headers: { "Content-Type": "application/pdf" }, timeoutMs: 60000,
    });
    selected.value = result.id;
    review.value = undefined;
    return "refresh" as const;
  });
}

async function confirm() {
  if (!review.value) return;
  const { title, year, doi, abstract } = review.value;
  const authors = authorLines.value.split("\n").map(s => s.trim()).filter(Boolean);
  if (!title.trim() || !authors.length || !year) throw new Error("请填写论文标题、作者和出版年份。");
  await request("/" + selected.value + "/confirm", { json: { title, authors, year, doi, abstract } });
  return "refresh" as const;
}

async function retry() {
  await request("/" + selected.value + "/retry", { method: "POST" });
  return "refresh" as const;
}

async function publish() {
  await request("/" + selected.value + "/index", { method: "POST" });
  return "refresh" as const;
}

async function download() {
  await downloadBlob(root + "/" + selected.value + "/pdf", { signal: session.signal });
}
</script>

<template>
  <button class="button" @click="openManager">
    <BookOpen :size="15" />管理文献
  </button>
  <Teleport to="body">
    <dialog ref="dialog" class="intake" aria-labelledby="intake-title" @close="reset">
      <header>
        <h2 id="intake-title">管理文献</h2>
        <button class="button" :disabled="busy" @click="run(() => refresh(true))">刷新</button>
        <button class="button" aria-label="关闭文献管理" @click="dialog?.close()"><X :size="16" /></button>
      </header>
      <DiscoveryHealth v-if="catalog" :key="healthRevision" :papers="catalog.indexed" />
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="!catalog && busy" class="loading" role="status">正在加载文献和导入记录…</p>
      <div v-if="catalog" class="workspace">
        <aside>
          <input ref="picker" type="file" accept="application/pdf,.pdf" hidden @change="upload" />
          <button class="button primary" :disabled="busy || parsing || !catalog.parser_ready" @click="picker?.click()">
            <FilePlus2 :size="16" />上传 PDF
          </button>
          <p v-if="catalog.parser_ready">PDF 会发送至 MinerU 解析，所有访客均可下载、确认和发布。限 25 MB、200 页。</p>
          <p v-else>管理端尚未配置 MinerU，暂时无法上传。</p>
          <h3>导入记录 · {{ catalog.items.length }}</h3>
          <button v-for="row in catalog.items" :key="row.id" class="record" :aria-pressed="selected === row.id"
                  :disabled="busy" @click="run(() => select(row.id))">
            <span :class="row.status">{{ labels[row.status] }}</span>{{ row.filename }}
          </button>
          <button class="record" :aria-pressed="!selected" :disabled="busy" @click="run(() => select(''))">
            <span class="indexed">可检索</span>问答库 · {{ catalog.indexed.length }} 篇
          </button>
        </aside>
        <section v-if="item" :key="item.id">
          <div class="heading">
            <h3>{{ item.filename }} · {{ item.pages }} 页</h3>
            <button class="button" :disabled="busy" @click="run(download)"><Download :size="14" />下载原文</button>
          </div>
          <p v-if="item.status === 'parsing'" role="status">正在解析正文、表格与图片。关闭窗口后仍会继续。</p>
          <template v-else-if="item.status === 'failed'">
            <p class="failed">{{ item.error }}</p>
            <button class="button" :disabled="busy || parsing || !catalog.parser_ready" @click="run(retry)">重试解析</button>
          </template>
          <template v-else-if="review">
            <p>{{ review.text_blocks }} 个文本块 · {{ review.tables }} 张表 · {{ review.images }} 幅图</p>
            <div v-if="item.status === 'confirmed' || item.status === 'index_failed'" class="publish">
              <p v-if="item.error" class="failed" role="alert">{{ item.error }}</p>
              <p>论文文本、表格行和图片将发送至千问生成向量，可能产生费用。校验通过后，所有访客均可在新提问中检索这篇论文。</p>
              <button class="button primary" :disabled="busy || indexing" @click="run(publish)">
                {{ indexing ? "等待其他论文发布" : item.status === "index_failed" ? "重试建索引" : "建索引并发布" }}
              </button>
            </div>
            <div v-else-if="item.status === 'indexing'" class="publish" role="status">
              <strong>{{ stages[item.progress?.stage ?? ""] || "正在准备索引" }}</strong>
              <span v-if="item.progress?.total"> · {{ item.progress.done }} / {{ item.progress.total }}</span>
              <p>关闭窗口后仍会继续。发布前，问答库保持原样。</p>
            </div>
            <div v-else-if="item.status === 'indexed'" class="publish" role="status">
              <strong class="notice">已发布到问答库</strong>
              <p v-if="item.summary">已索引 {{ item.summary.chunks }} 个文献块、{{ item.summary.rows }} 行表格和 {{ item.summary.images }} 张图片。</p>
              <p v-if="item.summary?.warnings">有 {{ item.summary.warnings }} 项图表未生成独立的行或图片索引，可下载原文核对。</p>
            </div>
            <details v-if="review.preview">
              <summary>核对前两页文字</summary>
              <p>{{ review.preview }}</p>
            </details>
            <form @submit.prevent="run(confirm)">
              <fieldset :disabled="busy || item.status !== 'review'">
                <label>论文标题<textarea v-model="review.title" rows="2" required maxlength="1000" /></label>
                <label>作者（每行一位，按原文顺序）<textarea v-model="authorLines" rows="3" required /></label>
                <div class="pair">
                  <label>出版年份<input v-model.number="review.year" type="number" min="1500" :max="new Date().getFullYear()+1" required /></label>
                  <label>DOI（选填）<input v-model.trim="review.doi" maxlength="255" placeholder="10.xxxx/…" pattern="10\.\d{4,9}/\S+" /></label>
                </div>
                <label>摘要（选填）<textarea v-model="review.abstract" rows="4" maxlength="8000" /></label>
                <template v-if="item.status === 'review'">
                  <p>请核对预填内容。确认后将保存元数据，暂不发布到问答库。</p>
                  <button class="button primary">确认文献信息</button>
                </template>
              </fieldset>
            </form>
          </template>
        </section>
        <section v-else>
          <h3>当前问答库</h3>
          <p>这里仅列出已有索引的论文。新上传的文件请在导入记录中确认信息并发布。</p>
          <article v-for="doc in catalog.indexed" :key="doc.id">
            <a :href="apiPath('literature/documents/' + encodeURIComponent(doc.id) + '/pdf')" target="_blank" rel="noopener">{{ doc.title || doc.filename }}</a>
            <p>{{ doc.authors?.join(' · ') }} {{ doc.year }}</p>
          </article>
        </section>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.intake {
  margin: auto; width: min(980px, 94vw); max-height: 90dvh; padding: 0;
  background: var(--surface); border: 1px solid var(--line); color: var(--text);
  border-radius: var(--radius); font-size: 14px; overflow-wrap: anywhere;
}
.intake::backdrop { background: rgb(16 10 31 / 45%); }
header, .heading { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
header { padding: 16px 22px; border-bottom: 1px solid var(--line); }
h2, h3 { margin: 0 auto 0 0; font-size: 17px; line-height: 1.5; }
h3 { font-size: 15px; }
p { margin: 7px 0 14px; color: var(--text-2); font-size: 13px; line-height: 1.6; }
.error, .failed, .index_failed { color: var(--bad); }
.error, .loading { margin: 12px 22px; }
.workspace { display: grid; grid-template-columns: 270px minmax(0, 1fr); }
aside, section { padding: 22px; max-height: 73dvh; overflow: auto; }
aside { background: var(--surface-2); }
aside > .primary { width: 100%; }
aside h3 { margin: 24px 0 10px; }
.record {
  display: block; text-align: left; width: 100%; padding: 12px; border: 0; border-radius: 8px;
  background: transparent; color: var(--text); font: inherit; line-height: 1.6; cursor: pointer;
}
.record:hover { background: var(--surface-hover); }
.record[aria-pressed="true"] { background: var(--bl-tint); box-shadow: inset 3px 0 var(--bl-ink); }
.record span { display: block; margin-bottom: 4px; font-size: 12px; font-weight: 600; }
.review { color: var(--review); }
.publish { margin: 12px 0; padding: 14px; background: var(--surface-2); border-radius: 8px; }
.publish > :first-child { margin-top: 0; }
.publish > :last-child { margin-bottom: 0; }
.indexing, .confirmed { color: var(--bl-ink); }
.indexed, .notice { color: var(--ok); }
article { border-top: 1px solid var(--line); padding-top: 14px; line-height: 1.5; }
article a, summary { color: var(--bl-ink); cursor: pointer; }
details { margin-bottom: 16px; }
details p { max-height: 220px; overflow: auto; white-space: pre-line; background: var(--surface-2); padding: 12px; }
fieldset { display: grid; gap: 14px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
fieldset p { margin: 0; }
label { display: grid; gap: 6px; font-size: 13px; }
input:not([hidden]), textarea {
  min-width: 0; width: 100%; padding: 10px; background: var(--surface-2); color: inherit;
  border: 1px solid var(--line-strong); border-radius: 8px; font: inherit; line-height: 1.5; resize: vertical;
}
.pair { display: grid; grid-template-columns: 1fr 2fr; gap: 12px; }
@media (max-width: 700px) {
  .workspace { display: block; }
  aside, section { padding: 16px; max-height: none; }
  aside { max-height: 28dvh; }
  aside h3 { margin-top: 8px; }
}
</style>
