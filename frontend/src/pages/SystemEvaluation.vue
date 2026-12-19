<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { CheckCircle2, CircleAlert, Clock3, Play, RefreshCw } from "lucide-vue-next";
import { useAbortablePolling } from "../composables/useAbortablePolling";
import { formatEvaluationDate } from "../evaluationHelpers";

const names = { all: "全部场景", multi_turn: "多轮对话", streaming: "流式进度", pause_recovery: "暂停恢复", cache_performance: "缓存性能" };
type Scope = keyof typeof names;
type Category = Exclude<Scope, "all">;
const categories = Object.keys(names).filter((k): k is Category => k !== "all");
const statuses = { queued: "排队中", running: "运行中", passed: "通过", failed: "失败", interrupted: "已中断" };
interface Scenario { id: string; title: string; category: Category }
interface Result {
  scenario_id: string; category: Category; title: string; status: "passed" | "failed";
  duration_ms: number; test_count: number; failures: string[]; metrics: Record<string, Record<string, unknown>>;
}
interface Run {
  id: string; category: Scope; status: keyof typeof statuses; source: "cli" | "ci" | "workbench";
  created_at: string; error: string | null; results: Result[];
  metadata: { commit?: string; environment?: { runner: string; os: string; arch: string; python: string } };
}
interface Dashboard { runs: Run[]; scenarios: Scenario[]; ignored: number }
const props = defineProps<{ request: <T>(path: string, body?: unknown, options?: {signal?: AbortSignal}) => Promise<T> }>();
const polling = useAbortablePolling();
const scope = ref<Scope>("all");
const selectedId = ref("");
const compareId = ref("");
const view = ref<Dashboard>({ runs: [], scenarios: [], ignored: 0 });
const error = ref("");
const loading = ref(false);
const active = (r: Run) => r.status === "queued" || r.status === "running";
const pending = computed(() => view.value.runs.find(active));
const selected = computed(() => view.value.runs.find(r => r.id === selectedId.value));
const scenarios = (cat: Scope) => view.value.scenarios.filter(c => cat === "all" || cat === c.category);
const candidates = computed(() => view.value.runs.filter(r => r.id !== selectedId.value &&
  r.results.some(s => selected.value?.results.some(c => s.scenario_id === c.scenario_id))));
const baseline = computed(() => candidates.value.find(r => r.id === compareId.value));
const prior = (r: Result) => baseline.value?.results.find(s => s.scenario_id === r.scenario_id);
const passed = (rows: Result[]) => rows.filter(r => r.status === "passed").length;
const groups = computed(() => categories.map(key => ({
  key, rows: selected.value?.results.filter(r => r.category === key) ?? [],
})).filter(g => g.rows.length));
const tests = computed(() => selected.value?.results.reduce((n, r) => n + r.test_count, 0) ?? 0);
const commit = (r: Run) => r.metadata.commit?.slice(0, 7) || "版本未知";
const source = (r: Run) => r.source === "ci" || r.metadata.environment?.runner === "CI" ? "CI" : r.source === "cli" ? "命令行" : "工作台";
function environment(r: Run) {
  const env = r.metadata.environment;
  return env ? [env.os, env.arch, "Python " + env.python].join(" · ") : "环境未知";
}
const comparable = computed(() => {
  const a = selected.value, b = baseline.value;
  return !!a?.metadata.environment && !!b?.metadata.environment && environment(a) === environment(b)
    && (source(a) === "CI") === (source(b) === "CI");
});
const changes = computed(() => {
  const pairs = selected.value?.results.filter(r => prior(r)) ?? [];
  return {
    count: pairs.length,
    regressed: pairs.filter(r => r.status === "failed" && prior(r)?.status === "passed").length,
    fixed: pairs.filter(r => r.status === "passed" && prior(r)?.status === "failed").length,
  };
});

function choose(id: string) {
  selectedId.value = id;
  compareId.value = "";
}
async function refresh(start = false) {
  if (loading.value) return;
  loading.value = true;
  error.value = "";
  polling.clearPoll();
  const req = polling.createAbortable(30000);
  const options = { signal: req.signal };
  try {
    if (start) {
      const result = await props.request<{id:string}>("/system-runs", { category: scope.value }, options);
      choose(result.id);
    }
    view.value = await props.request<Dashboard>("/system-runs", undefined, options);
    if (!selected.value) choose(view.value.runs[0]?.id ?? "");
  } catch (err) {
    if (!polling.isDisposed()) error.value = req.timedOut() ? "读取超时，请刷新批次列表。" :
      err instanceof Error ? err.message : "读取失败，请刷新批次列表。";
  } finally {
    req.cleanup();
    loading.value = false;
    if (pending.value || (start && error.value)) polling.schedulePoll(() => void refresh(), error.value ? 5000 : 2000);
  }
}
onMounted(() => void refresh());

const metricLabels: Record<string, string> = {
  context_matches: "历史正确传递轮数", context_checks: "追问检查轮数", isolated_sessions: "正确隔离会话数",
  session_checks: "新会话检查数", repeated_tools: "已完成工具重放次数",
  first_progress_ms: "首个进度", complete_ms: "流结束", worker_runs: "任务启动次数", connections: "连接次数",
  terminal_status: "终态", phases: "进度阶段", saved_turns: "保留轮次", history_turns: "各轮收到的历史轮数",
  before: "暂停前工具", after: "恢复后工具", model_calls: "模型调用次数", citations: "保留引用数", stage: "恢复阶段",
  cold_median_ms: "冷启动中位耗时", warm_median_ms: "热调用中位耗时", warm_p95_ms: "热调用 P95",
  median_speedup: "冷 / 热耗时比", matching_reads: "结果一致的读取次数", cold_n: "冷样本数", warm_n: "热样本数",
  one_shot_ms: "独立进程耗时", loader_calls: "资源加载次数",
};
function measurement(value: unknown, key: string): string {
  if (value == null) return "—";
  if (Array.isArray(value)) return value.join(" → ") || "无";
  if (typeof value === "object") return Object.entries(value).map(([k, v]) => k + " × " + v).join("、");
  return String(value) + (key.endsWith("_ms") ? " ms" : key === "median_speedup" ? " 倍" : "");
}
function delta(a: number, b: number) {
  const diff = Number((a - b).toFixed(3));
  return (diff > 0 ? "+" : "") + diff + " ms";
}
const indicators = [
  ["SC-STREAM-001", "first_progress_ms"], ["SC-CACHE-001", "cold_median_ms"],
  ["SC-CACHE-001", "warm_median_ms"], ["SC-CACHE-001", "warm_p95_ms"],
];
function metric(run: Run | undefined, id: string, key: string) {
  const row = run?.results.find(s => s.scenario_id === id);
  if (!row || row.status !== "passed") return;
  const value = Object.values(row.metrics).find(m => key in m)?.[key];
  if (typeof value === "number") return value;
}
const timings = computed(() => indicators.flatMap(([id, key]) => {
  const value = metric(selected.value, id, key);
  if (value == null) return [];
  const base = metric(baseline.value, id, key);
  return [{ key, value, base }];
}));
function ratio(n: unknown, d: unknown) {
  return typeof n === "number" && typeof d === "number" && d > 0
    ? Math.round(100 * n / d) + "%（" + n + "/" + d + "）" : "—";
}
function checks(rows: Result[], key: Category) {
  const data = (suffix: string) => {
    const row = rows.find(r => r.scenario_id.endsWith(suffix));
    return row && Object.values(row.metrics)[0];
  };
  const m = data("001");
  if (key === "multi_turn" && m?.context_checks)
    return ["上下文传递 " + ratio(m.context_matches, m.context_checks), "新会话隔离 " + ratio(m.isolated_sessions, m.session_checks)];
  if (key === "streaming") {
    const s = data("002");
    return [m?.phases && "阶段顺序 " + measurement(m.phases, "phases"),
      s?.connections === 2 && "断线重连后任务启动 " + s.worker_runs + " 次"].filter(Boolean);
  }
  if (key === "pause_recovery" && m)
    return [m.repeated_tools != null && "已完成工具重放 " + m.repeated_tools + " 次",
      m.citations != null && "恢复后保留 " + m.citations + " 条引用"].filter(Boolean);
  if (key === "cache_performance" && m && typeof m.cold_n === "number" && typeof m.warm_n === "number")
    return ["读表结果一致率 " + ratio(m.matching_reads, m.cold_n + m.warm_n), "冷 / 热耗时比 " + measurement(m.median_speedup, "median_speedup")];
  return [];
}
</script>

<template>
  <section class="system" aria-label="系统闭环评测">
    <div class="launch">
      <div><h2>运行系统评测</h2><p>使用临时数据和固定模型响应。离开页面后评测继续运行。</p></div>
      <div class="controls">
        <select v-model="scope" aria-label="场景范围" :disabled="loading">
          <option v-for="(name, key) in names" :key="key" :value="key">{{ name }}（{{ scenarios(key).length }}）</option>
        </select>
        <button class="start" :disabled="loading || !!pending || !scenarios(scope).length" @click="refresh(true)">
          <Play :size="15" />{{ pending ? statuses[pending.status] : "开始运行" }}
        </button>
      </div>
    </div>
    <p v-if="error" class="warning" role="alert">{{ error }}</p>
    <p v-if="view.ignored" class="warning">已跳过 {{ view.ignored }} 份无法完整读取的报告，请检查 JSONL 文件。</p>
    <div class="layout">
      <aside>
        <div class="heading">
          <h2>历史批次</h2>
          <button class="refresh" :disabled="loading" @click="refresh()"><RefreshCw :size="14" /> 刷新</button>
        </div>
        <p v-if="!view.runs.length" class="empty">{{ loading ? "正在读取…" : "还没有运行记录。" }}</p>
        <div class="history">
          <button v-for="r in view.runs" :key="r.id" :aria-pressed="r.id === selectedId" @click="choose(r.id)">
            <span><b>{{ names[r.category] }}</b><strong :class="r.status">{{ statuses[r.status] }} {{ r.results.length ? passed(r.results) + "/" + r.results.length : "" }}</strong></span>
            <span>{{ formatEvaluationDate(r.created_at) }} · {{ source(r) }}</span>
            <span>{{ commit(r) }} · {{ r.id.slice(0, 6) }}</span>
          </button>
        </div>
      </aside>
      <section v-if="selected" :key="selected.id" class="report" aria-label="系统评测结果">
        <div class="heading">
          <h2>{{ names[selected.category] }} <strong :class="selected.status">{{ statuses[selected.status] }}</strong></h2>
          <label v-if="candidates.length && selected.results.length">对比批次
            <select v-model="compareId">
              <option value="">不对比</option>
              <option v-for="r in candidates" :key="r.id" :value="r.id">{{ names[r.category] }} · {{ formatEvaluationDate(r.created_at) }} · {{ source(r) }} · {{ r.id.slice(0, 6) }}</option>
            </select>
          </label>
        </div>
        <p v-if="active(selected)" class="pending" role="status"><Clock3 :size="17" />{{ selected.status === "queued" ? "正在等待空闲执行资源。" : "正在执行测试，结束后自动显示结果。" }}</p>
        <p v-else class="meta" :title="selected.metadata.commit">{{ source(selected) }} · {{ commit(selected) }} · {{ environment(selected) }}</p>
        <p v-if="selected.error" class="warning" role="alert">{{ selected.error }}</p>
        <template v-if="selected.results.length">
          <div class="summary">
            <div><small>通过场景</small><b>{{ passed(selected.results) }} / {{ selected.results.length }}</b><small>{{ tests }} 个测试用例</small></div>
            <div v-for="item in timings" :key="item.key">
              <small>{{ metricLabels[item.key] }}</small><b>{{ item.value }} <small>ms</small></b>
              <small v-if="item.base != null">{{ comparable ? delta(item.value, item.base) : "对照 " + item.base + " ms" }}</small>
            </div>
          </div>
          <div v-if="baseline" class="comparison">
            <p>共同场景 {{ changes.count }} 项，修复 {{ changes.fixed }} 项，退步 {{ changes.regressed }} 项。</p>
            <p>对照组 · {{ source(baseline) }} · {{ commit(baseline) }} · {{ environment(baseline) }}</p>
            <p v-if="!comparable">运行环境不同或信息缺失，仅展示原始耗时。</p>
            <p v-else>耗时变化为本批次减去对照组。请在相同机器和负载下比较。</p>
          </div>
          <div v-for="group in groups" :key="group.key" class="group">
            <h3>{{ names[group.key] }} <small>{{ passed(group.rows) }} / {{ group.rows.length }} 通过</small></h3>
            <p class="checks">{{ checks(group.rows, group.key).join("　") }}</p>
            <details v-for="row in group.rows" :key="row.scenario_id" :open="row.status === 'failed'">
              <summary>
                <component :is="row.status === 'passed' ? CheckCircle2 : CircleAlert" :class="row.status" :size="16" />
                <span><span class="sr">{{ statuses[row.status] }}</span>{{ row.title }}</span>
                <small v-if="baseline" class="prior">对照 {{ prior(row) ? statuses[prior(row)!.status] : "—" }}</small>
                <span class="duration">{{ row.duration_ms }} ms</span>
              </summary>
              <section class="evidence">
                <p>{{ row.scenario_id }} · {{ row.test_count }} 个用例
                  <template v-if="prior(row)"> · 对照耗时 {{ prior(row)!.duration_ms }} ms</template>
                </p>
                <p v-for="reason in row.failures" :key="reason" class="failed">{{ reason }}</p>
                <div v-for="(data, node) in row.metrics" :key="node">
                  <code>{{ node }}</code>
                  <dl v-if="Object.keys(data).length">
                    <div v-for="(value, key) in data" :key="key">
                      <dt>{{ metricLabels[key] ?? key }}</dt><dd>{{ measurement(value, String(key)) }}</dd>
                      <dd v-if="baseline">对照 {{ measurement(prior(row)?.metrics[node]?.[key], String(key)) }}</dd>
                    </div>
                  </dl>
                </div>
              </section>
            </details>
          </div>
          <p class="note">场景耗时包含准备和清理。缓存耗时只统计读表调用，首个进度从提交问题开始计时。</p>
        </template>
        <ul v-else><li v-for="item in scenarios(selected.category)" :key="item.id">{{ item.title }}</li></ul>
      </section>
      <section v-else class="report">
        <h2>待测场景</h2>
        <div v-for="category in categories.filter(key => scope === 'all' || scope === key)" :key="category" class="group">
          <h3>{{ names[category] }}</h3>
          <ul><li v-for="s in scenarios(category)" :key="s.id">{{ s.title }}</li></ul>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.system { font:14px/1.55 "Noto Sans SC",sans-serif; color:var(--ink); font-variant-numeric:tabular-nums; }
.system :is(button,select) { font:inherit; color:inherit; cursor:pointer; }
.system :disabled { cursor:default; opacity:.6; }
.system :focus-visible { outline:3px solid #218b80; outline-offset:2px; }
h2,h3,p,dl,dd { margin:0; }
h2 { font-size:18px; line-height:1.5; }
h2 strong { font-size:14px; margin-left:6px; }
p,small,dt,label { color:var(--muted); font-size:13px; }
.launch,aside,.report { background:white; border:1px solid var(--line); border-radius:9px; min-width:0; }
.launch,.heading,.controls,button,label,.pending { display:flex; align-items:center; gap:10px; }
.launch,.heading { justify-content:space-between; flex-wrap:wrap; }
.launch { padding:16px 20px; margin-bottom:18px; }
.launch p,.meta { margin-top:5px; }
button { background:transparent; border:none; }
.system .start { font-weight:600; color:white; background:var(--accent); padding:9px 17px; border-radius:6px; white-space:nowrap; }
.start:hover { background:#00574f; }
select { background:white; border:1px solid #bbccd3; border-radius:6px; padding:8px 10px; height:40px; min-width:0; max-width:290px; }
.layout { display:grid; grid-template-columns:268px minmax(0,1fr); gap:18px; align-items:start; }
aside { overflow:hidden; }
aside .heading,.empty { padding:14px 16px; }
.system .refresh { color:var(--accent); gap:6px; padding:3px; font-size:13px; }
.history { max-height:74vh; overflow:auto; }
.system .history button { width:100%; display:grid; gap:5px; text-align:left; padding:14px 16px; border-top:1px solid var(--line); font-size:12px; color:var(--muted); }
.history button:hover,summary:hover { background:#f4f9fa; }
.history button[aria-pressed=true] { background:#e3f3ef; box-shadow:inset 4px 0 var(--accent); }
.history span:first-child { display:flex; justify-content:space-between; align-items:center; }
.history b { font-size:14px; color:var(--ink); }
.passed { color:var(--accent); }
.failed,.interrupted,.warning { color:#a52f28; }
.warning,.pending,.comparison { padding:10px 14px; margin:12px 0; border-radius:5px; background:#fff2ef; overflow-wrap:anywhere; }
.pending,.comparison { background:#f0f6f7; }
.report { padding:19px; }
.summary { display:flex; flex-wrap:wrap; gap:16px 28px; margin:18px 0; padding:16px 0; border-block:1px solid var(--line); }
.summary div { display:grid; align-content:start; flex:1 0 auto; }
.summary b { font-size:22px; font-weight:600; color:#153744; }
.summary b small { font-weight:400; }
h3 { font-size:15px; margin:20px 0 6px; display:flex; justify-content:space-between; align-items:baseline; }
h3 small { font-weight:400; }
details { border-bottom:1px solid #e4ecef; }
summary { display:flex; gap:10px; align-items:center; cursor:pointer; padding:10px 4px; list-style:none; }
summary::-webkit-details-marker { display:none; }
summary svg,.prior,.duration { flex-shrink:0; }
summary::after { content:""; border-right:1.5px solid var(--muted); border-bottom:1.5px solid var(--muted); width:6px; height:6px; transform:rotate(45deg); flex-shrink:0; }
details[open] summary::after { transform:rotate(225deg); }
summary > span:nth-child(2) { flex:1; }
.duration { font-size:13px; color:var(--muted); min-width:82px; text-align:right; }
.sr { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
.evidence { padding:12px 15px; background:#f3f8fa; overflow-wrap:anywhere; }
code { display:block; margin:6px 0; font-size:12px; color:var(--muted); }
dl div { display:flex; gap:8px 18px; flex-wrap:wrap; padding-block:3px; }
dt { width:150px; }
dd { min-width:90px; }
dd + dd { color:var(--muted); }
.note { margin-top:18px; }
.checks:not(:empty) { margin-bottom:6px; }
li { margin:6px 0; }
@media(max-width:880px) {
  .layout { grid-template-columns:1fr; }
  .history { max-height:216px; }
  .report { padding:14px; }
  .controls,label { width:100%; }
  select { flex:1; max-width:100%; }
}
@media(max-width:540px) {
  .launch { padding:14px; }
  .summary div { flex-basis:40%; }
  .summary b { font-size:18px; }
  summary { display:grid; grid-template-columns:auto 1fr auto; gap:5px 8px; }
  summary::after { grid-area:1/3; }
  .duration,.prior { grid-column:2; text-align:left; }
}
</style>
