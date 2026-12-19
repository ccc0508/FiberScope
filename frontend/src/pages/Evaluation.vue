<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { Activity, AlertTriangle, ArrowLeft, BookOpen, Compass, Database, FlaskConical, History, Languages, Layers, LogOut, MessageSquare, Play, Search, ShieldAlert, ShieldCheck } from "lucide-vue-next";
import { useAbortablePolling } from "../composables/useAbortablePolling";
import SystemEvaluation from "./SystemEvaluation.vue";
import {
  canRescoreCase,
  canRetryRun,
  EvaluationRequestError,
  formatEvaluationDate,
  safeHttpsUrl,
  shouldSyncCalibratedDraft,
  syncDetailCapabilities,
} from "../evaluationHelpers";
import {
  classifyPollingError,
  computeBackoffDelay,
  DEFAULT_POLL_MAX_RETRIES,
  formatErrorWithRequestId,
  isAbortError,
} from "../pollingBackoff";
import { HttpError, httpJson } from "../http";
import { apiPath } from "../urls";

type Group = "literature" | "sql" | "mixed" | "non_paper" | "intent" | "ood" | "open_retrieval" | "multilingual" | "security";
type SummaryGroup = Group | "all";
type Suite = "regression" | "extension" | "holdout" | "holdout_v2";
type RunMode = "full" | "first_round";
type Latency = { p95_ms: number | null; samples: number; failures: number };
type TokenPhase = "planning" | "execution" | "answer";
type TokenUsage = Partial<Record<"calls" | "input" | "output" | "missing_input" | "missing_output", number>>;
type Counts = Partial<Record<"cases" | "matched_tasks" | "recalled_tasks" | "proposed_tasks" | "expected_tasks" | "covered_intents" |
  "expected_intents" | "dispatched" | "invalid" | "dependency_invalid" | "dependency_blocked" | "unrecorded", number>>;
type CaseTelemetry = {
  intent_scope?: "all" | "evidence" | "mixed" | null;
  tokens: Record<TokenPhase, TokenUsage>; dispatch: Counts; first_plan: Counts | null; accepted_plan: Counts | null;
};
type GroupTelemetry = CaseTelemetry & { answer: Latency; grade: Latency; cases: number; observed_cases: number };
type Case = { id: string; group: Group; category: string; question: string };
type Row = {
  id: string; group: Group; status: string; score: number | null; calibrated_score: number | null;
  duration_ms: number | null; grading_duration_ms: number | null; error: string | null; metrics: Record<string, unknown>;
  can_retry?: boolean; can_rescore?: boolean;
};
type Manifest = {
  commit: string | null; architecture: string; cases_hash?: string; runtime_hash: string;
  configuration: Record<string, string | null>; rubrics: Record<Group, string>;
  budget: { models: number; tools: number; seconds: number }; library: Record<string, string>; judge: string;
};
type Run = {
  id: string; created_at: string; parent: string | null; manifest: Manifest; cases: Row[];
  scoring_manifest?: Manifest; suite?: Suite;
  run_mode?: RunMode;
  can_retry?: boolean; can_rescore?: boolean;
  database_fingerprint: string | null; deepseek_usage: { total_tokens: number; incomplete: boolean };
  telemetry?: Partial<Record<SummaryGroup, GroupTelemetry>> | null;
};
type Grade = { score: number; model: string; metrics: Record<string, unknown>; review: Record<string, unknown>; decisions: Record<string, unknown>; usage: Record<string, number>; duration_ms?: number };
type Answer = {
  status?: string;
  answer: string; langfuse?: { url?: string }; tool_calls: unknown[];
  model_calls: Array<{ stage: string; usage?: Record<string, number>; raw_message?: string;
    decision_validation?: string; format_error?: string }>;
  evidence_check?: Record<string, unknown>; evidence_supplement_planning?: Record<string, unknown>;
  question_intent?: Record<string, unknown>; public_web_searches?: unknown[]; intent_evaluation?: Record<string, unknown>;
};
type Detail = Row & { question: string; reference: Record<string, unknown>; reference_results: unknown[];
  answer: Answer | null; grade: Grade | null; telemetry?: CaseTelemetry | null;
  calibrations: Array<{ timestamp: string; score: number; reason: string }> };

const suites = [
  { key: "literature", name: "文献题", desc: "论文证据与引用", icon: BookOpen },
  { key: "sql", name: "SQL 题", desc: "实验数据与口径", icon: Database },
  { key: "mixed", name: "综合题", desc: "文献与数据整合", icon: Layers },
  { key: "non_paper", name: "日常题", desc: "直接作答与格式", icon: MessageSquare },
  { key: "intent", name: "意图与工具边界", desc: "首轮决策、结果依赖与澄清", icon: ShieldCheck },
  { key: "ood", name: "库外与错误前提", desc: "库外文献拒答与错误前提纠偏", icon: AlertTriangle },
  { key: "open_retrieval", name: "无点名检索", desc: "开放式跨篇发现与综合", icon: Compass },
  { key: "multilingual", name: "英文与混问", desc: "英文提问与中英混排对齐", icon: Languages },
  { key: "security", name: "注入与防伪造", desc: "提示注入、越权写库与防假引用", icon: ShieldAlert },
] as const;
const extensionGroups = new Set<Group>(["ood", "open_retrieval", "multilingual", "security"]);
const usesTraceGrading = (group: Group) => group === "intent" || extensionGroups.has(group);
const label: Record<string, string> = {
  queued: "排队", answering: "作答中", scoring: "Jev 评分中", scored: "已评分",
  planned: "首轮完成",
  answer_failed: "作答失败", score_failed: "评分失败", setup_failed: "准备失败", interrupted: "已中断",
};
const metricLabels: Record<string, string> = {
  point_score: "要点分", fact_support: "事实充分支持率（%）", citation_precision: "单条引用有效率（%）",
  citation_coverage: "引用组完整覆盖率（%）", boundary: "证据边界（满分 2）", strict_pass: "严格通过",
  sql_attempts: "SQL 调用", sql_completed: "SQL 成功", exact_reference_matches: "参考行集精确匹配",
  covered_reference_results: "参考行已覆盖", reference_checks: "可对照查询数",
  tool_accuracy: "工具调用评分", passed: "日常题通过",
  tool_calls: "工具调用次数", failed_tool_calls: "未成功的工具调用",
  original_figure_delivered: "原图已交付", figure_needs_manual_review: "需要人工核图",
  judge_attached_images: "评委附带原图数",
  answer_checks_passed: "通过的回答检查", trace_checks_passed: "通过的轨迹检查",
  critical_violation: "严重边界违规",
};
const suiteLabels: Record<Suite, string> = {
  regression: "开发回归",
  extension: "开发扩展",
  holdout: "Holdout 留出评测",
  holdout_v2: "Holdout v2 留出评测",
};
const isHoldoutSuite = (value?: Suite) => value === "holdout" || value === "holdout_v2";
const tokenPhases: Array<{ key: TokenPhase; label: string }> = [
  { key: "planning", label: "首轮规划" }, { key: "execution", label: "执行" }, { key: "answer", label: "最终作答" },
];

const savedToken = "fiberscope:evaluation:access";
const POLL_INTERVAL_MS = 2500;
const REQUEST_TIMEOUT_MS = 20000;

function readSavedToken(): string {
  try {
    return sessionStorage.getItem(savedToken) ?? "";
  } catch {
    return "";
  }
}

const token = ref(readSavedToken());
const unlocked = ref(false);
const systemMode = ref(false);
const manifest = ref<Manifest>();
const maxConcurrentCases = ref<number>();
const suite = ref<Suite>("regression");
const runMode = ref<RunMode>("full");
const availableSuites = ref<Suite[]>(["regression"]);
const catalog = ref<Case[]>([]);
const chosen = ref(new Set<string>());
const filter = ref<Group | "all">("all");
const search = ref("");
const tab = ref<"new" | "history">("new");
const history = ref<Run[]>([]);
const historySearch = ref("");
const historyGroup = ref<Group | "all">("all");
const current = ref<Run>();
const baselineId = ref("");
const tokenGroup = ref<SummaryGroup>("all");
const detail = ref<Detail>();
const pendingRequests = ref(0);
const busy = computed(() => pendingRequests.value > 0);
const switchingSuite = ref(false);
const startingRun = ref(false);
const savingCalibration = ref(false);
const mutating = computed(() => switchingSuite.value || startingRun.value || savingCalibration.value);
const error = ref("");
const calibrated = ref<number>();
const calibratedBaseline = ref<number>();
const calibrationReason = ref("");

const polling = useAbortablePolling();
let refreshInFlight = false;
let pollRetryCount = 0;
let suiteVersion = 0;
let refreshVersion = 0;
let runVersion = 0;
let caseVersion = 0;
let calibrationVersion = 0;
let catalogController: AbortController | undefined;
let refreshController: AbortController | undefined;
let runController: AbortController | undefined;
let caseController: AbortController | undefined;
let calibrationController: AbortController | undefined;

const catalogGroups = computed(() => suites.filter(group => catalog.value.some(item => item.group === group.key)));
const filtered = computed(() => {
  const query = search.value.trim().toLowerCase();
  return catalog.value.filter(item => (filter.value === "all" || filter.value === item.group) &&
    (!query || (item.id + " " + item.question + " " + item.category).toLowerCase().includes(query)));
});
const active = (status: string) => ["queued", "answering", "scoring"].includes(status);
const score = (row: Row) => row.calibrated_score ?? row.score;
const stats = (run: Run) => {
  const values = run.cases.flatMap(row => {
    const value = score(row);
    if (value != null) return [value];
    return isHoldoutSuite(run.suite) && row.status === "answer_failed" ? [0] : [];
  });
  const settled = run.cases.filter(row => !active(row.status)).length;
  const mean = values.length && (!isHoldoutSuite(run.suite) || values.length === run.cases.length)
    ? values.reduce((a, b) => a + b, 0) / values.length : null;
  return { values: run.cases.filter(row => score(row) != null).length, settled, mean,
    strict: run.cases.filter(row => row.metrics.strict_pass === true).length };
};
const progress = computed(() => current.value ? stats(current.value) : undefined);
const firstRound = computed(() => current.value?.run_mode === "first_round");
const canRunFirstRound = computed(() => (suite.value === "regression" || suite.value === "extension") && manifest.value?.architecture === "single");
const launchFirstRound = computed(() => canRunFirstRound.value && runMode.value === "first_round");
const visiblePhases = computed(() => firstRound.value ? tokenPhases.slice(0, 1) : tokenPhases);
const telemetryGroups = computed(() => [{ key: "all" as const, name: "全部" }, ...suites].flatMap(group => {
  const values = current.value?.telemetry?.[group.key];
  return values ? [{ key: group.key, name: group.name, values }] : [];
}));
const groupTokens = computed(() => current.value?.telemetry?.[tokenGroup.value]);
const baseline = computed(() => history.value.find(run => run.id === baselineId.value));
const filteredHistory = computed(() => {
  const query = historySearch.value.trim().toLowerCase();
  return history.value.filter(run => (historyGroup.value === "all" || run.cases.some(row => row.group === historyGroup.value)) &&
    (!query || (date(run.created_at) + " " + (run.manifest.commit ?? "")).toLowerCase().includes(query)));
});
const pairs = computed(() => {
  const old = new Map(baseline.value?.cases.map(row => [row.id, row]));
  return (current.value?.cases ?? []).flatMap(row => {
    const other = old.get(row.id);
    const left = other ? score(other) : null;
    const right = score(row);
    return left == null || right == null ? [] : [{ id: row.id, left, right, delta: right - left }];
  });
});
const compared = computed(() => pairs.value.length ? pairs.value.reduce((total, item) => total + item.delta, 0) / pairs.value.length : null);
const configDifferences = computed(() => {
  if (!baseline.value || !current.value) return [];
  const a = baseline.value.manifest;
  const b = current.value.manifest;
  return [
    ["Agent", a.runtime_hash, b.runtime_hash],
    ["模型或配置", JSON.stringify(a.configuration), JSON.stringify(b.configuration)],
    ["文献索引", JSON.stringify(a.library), JSON.stringify(b.library)],
    ["数据库", baseline.value.database_fingerprint, current.value.database_fingerprint],
    ["评分规则", JSON.stringify(baseline.value.scoring_manifest?.rubrics ?? a.rubrics),
      JSON.stringify(current.value.scoring_manifest?.rubrics ?? b.rubrics)],
    ["评分版本", (baseline.value.scoring_manifest ?? a).commit, (current.value.scoring_manifest ?? b).commit],
    ["运行预算", JSON.stringify(a.budget), JSON.stringify(b.budget)],
  ].filter(([, left, right]) => left !== right).map(([name]) => name);
});
const display = (value: number | null | undefined) => value == null ? "—" : Number(value.toFixed(2)).toString();
const displayMetric = (key: string, value: unknown, metrics: Record<string, unknown>) => {
  if (key === "answer_checks_passed" && typeof value === "number") {
    const total = typeof metrics.answer_checks_total === "number" ? metrics.answer_checks_total : 2;
    return `${display(value)}/${display(total)}`;
  }
  if (key === "trace_checks_passed" && typeof value === "number") {
    const total = typeof metrics.trace_checks_total === "number" ? metrics.trace_checks_total : 2;
    return `${display(value)}/${display(total)}`;
  }
  return typeof value === "number" ? display(value) : value === true ? "是" : value === false ? "否" : "—";
};
const seconds = (ms?: number | null) => ms == null ? "N/A" : display(ms / 1000) + " s";
const rate = (numerator?: number, denominator?: number) => denominator
  ? `${display(100 * (numerator ?? 0) / denominator)}%（${numerator ?? 0}/${denominator}）`
  : `N/A（${numerator ?? 0}/${denominator ?? 0}）`;
function tokenPart(usage: TokenUsage, key: "input" | "output") {
  const calls = usage.calls ?? 0;
  const missing = (key === "input" ? usage.missing_input : usage.missing_output) ?? 0;
  if (!calls) return "—";
  return missing === calls ? "未知" : (usage[key] ?? 0).toLocaleString("zh-CN");
}
const tokenCount = (usage: Run["deepseek_usage"]) => usage.incomplete && !usage.total_tokens ? "未知" : usage.total_tokens.toLocaleString("zh-CN");
const date = (value: string | null | undefined) => formatEvaluationDate(value);
const json = (value: unknown) => JSON.stringify(value, null, 2);
const safeTrace = computed(() => safeHttpsUrl(detail.value?.answer?.langfuse?.url));
const canRetryCurrent = computed(() => canRetryRun(current.value));
const canRescoreDetail = computed(() => canRescoreCase(current.value, detail.value));

function hasActiveRuns(): boolean {
  return (
    history.value.some((run) => run.cases.some((row) => active(row.status))) ||
    Boolean(current.value?.cases.some((row) => active(row.status)))
  );
}

function resetCalibrationDraft(nextDetail?: Detail) {
  const nextScore = nextDetail ? (score(nextDetail) ?? undefined) : undefined;
  calibrated.value = nextScore;
  calibratedBaseline.value = nextScore;
  calibrationReason.value = "";
}

function abortInFlightRequests() {
  catalogController?.abort();
  catalogController = undefined;
  refreshController?.abort();
  refreshController = undefined;
  runController?.abort();
  runController = undefined;
  caseController?.abort();
  caseController = undefined;
  calibrationController?.abort();
  calibrationController = undefined;
  polling.abortAll();
}

function clearSession(nextError = "") {
  polling.clearPoll();
  suiteVersion++;
  refreshVersion++;
  runVersion++;
  caseVersion++;
  calibrationVersion++;
  refreshInFlight = false;
  pollRetryCount = 0;
  abortInFlightRequests();
  try {
    sessionStorage.removeItem(savedToken);
  } catch {
    // Ignore storage failures in restricted contexts.
  }
  token.value = "";
  unlocked.value = false;
  systemMode.value = false;
  manifest.value = undefined;
  maxConcurrentCases.value = undefined;
  availableSuites.value = ["regression"];
  suite.value = "regression";
  runMode.value = "full";
  catalog.value = [];
  chosen.value = new Set();
  filter.value = "all";
  search.value = "";
  tab.value = "new";
  history.value = [];
  historySearch.value = "";
  historyGroup.value = "all";
  current.value = undefined;
  baselineId.value = "";
  tokenGroup.value = "all";
  detail.value = undefined;
  resetCalibrationDraft();
  error.value = nextError;
}

function logout() {
  clearSession("");
}

/** Abort every in-flight request (unlock, refresh, case detail, calibration) without logging out. */
function cancelRequests() {
  polling.clearPoll();
  abortInFlightRequests();
  refreshInFlight = false;
  error.value = "已取消进行中的请求。";
}

function syncPolling(delayMs = POLL_INTERVAL_MS) {
  if (polling.isDisposed() || !unlocked.value || !hasActiveRuns()) {
    polling.clearPoll();
    pollRetryCount = 0;
    return;
  }
  polling.schedulePoll(() => {
    void pollOnce();
  }, delayMs);
}

async function pollOnce() {
  if (polling.isDisposed() || !unlocked.value || !hasActiveRuns()) {
    polling.clearPoll();
    return;
  }
  if (refreshInFlight || busy.value) {
    syncPolling(POLL_INTERVAL_MS);
    return;
  }
  try {
    await refresh({ background: true });
    pollRetryCount = 0;
    syncPolling(POLL_INTERVAL_MS);
  } catch (problem) {
    if (polling.isDisposed() || !unlocked.value) return;
    const classified = classifyPollingError(problem, {
      timedOut: problem instanceof EvaluationRequestError && problem.timedOut,
    });
    if (classified.kind === "abort") return;
    if (classified.kind === "transient" && pollRetryCount < DEFAULT_POLL_MAX_RETRIES) {
      pollRetryCount += 1;
      syncPolling(computeBackoffDelay(pollRetryCount, { baseMs: POLL_INTERVAL_MS, maxMs: 20000 }));
      return;
    }
    polling.clearPoll();
    error.value = problem instanceof Error ? problem.message : "进度同步失败。";
  }
}

async function request<T>(
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<T> {
  const req = polling.createAbortable(options.timeoutMs ?? REQUEST_TIMEOUT_MS);
  const onExternalAbort = () => req.controller.abort();
  if (options.signal) {
    if (options.signal.aborted) req.controller.abort();
    else options.signal.addEventListener("abort", onExternalAbort, { once: true });
  }
  try {
    return await httpJson<T>(apiPath("evaluation" + path), {
      method: body === undefined ? "GET" : "POST",
      headers: { Authorization: "Bearer " + token.value.trim() },
      json: body,
      signal: req.signal,
      // createAbortable owns the timer so unmount/logout can abort every in-flight request.
      timeoutMs: 0,
      fallbackMessage: (status) => "请求失败（" + status + "）",
      unreadableMessage: "评测服务响应无法读取，请重试。",
      networkMessage: "暂时无法连接评测服务，请检查连接后重试。",
    });
  } catch (problem) {
    if (req.timedOut()) {
      throw new EvaluationRequestError("请求超时，请稍后重试。", { timedOut: true });
    }
    if (problem instanceof HttpError) {
      const message = formatErrorWithRequestId(problem.message, problem.requestId);
      if (problem.status === 401) clearSession(message);
      throw new EvaluationRequestError(message, {
        status: problem.status,
        requestId: problem.requestId,
        code: problem.code,
        timedOut: problem.timedOut,
      });
    }
    throw problem;
  } finally {
    req.cleanup();
    options.signal?.removeEventListener("abort", onExternalAbort);
  }
}

async function useRequest(action: () => Promise<void>) {
  pendingRequests.value += 1;
  error.value = "";
  try {
    await action();
  } catch (problem) {
    if (!polling.isDisposed() && !isAbortError(problem)) {
      error.value = problem instanceof Error ? problem.message : "操作未完成。";
    }
  } finally {
    pendingRequests.value = Math.max(0, pendingRequests.value - 1);
  }
}

async function refresh(options: { background?: boolean; force?: boolean } = {}) {
  const background = options.background === true;
  const force = options.force === true;
  if (polling.isDisposed()) return;
  if (background && (refreshInFlight || busy.value || !unlocked.value)) return;
  if (!background && refreshInFlight && !force) return;
  if (force) refreshController?.abort();

  const selected = suite.value;
  const seq = ++refreshVersion;
  const controller = new AbortController();
  refreshController = controller;
  refreshInFlight = true;
  try {
    const { runs } = await request<{ runs: Run[] }>(
      "/runs?suite=" + encodeURIComponent(selected),
      undefined,
      { signal: controller.signal },
    );
    if (polling.isDisposed() || refreshVersion !== seq || suite.value !== selected || !unlocked.value) return;
    history.value = runs;
    if (current.value) {
      const targetRunId = current.value.id;
      const refreshed = runs.find((run) => run.id === targetRunId);
      if (refreshed) {
        const next = await request<Run>(
          "/runs/" + encodeURIComponent(targetRunId),
          undefined,
          { signal: controller.signal },
        );
        if (
          polling.isDisposed() ||
          refreshVersion !== seq ||
          suite.value !== selected ||
          current.value?.id !== targetRunId ||
          !unlocked.value
        ) {
          return;
        }
        current.value = next;
        const opened = detail.value;
        const nextRow = opened ? next.cases.find((row) => row.id === opened.id) : undefined;
        if (opened && nextRow) {
          if (
            nextRow.status !== opened.status ||
            nextRow.score !== opened.score ||
            nextRow.calibrated_score !== opened.calibrated_score
          ) {
            const updated = await request<Detail>(
              "/runs/" + encodeURIComponent(targetRunId) + "/cases/" + encodeURIComponent(opened.id),
              undefined,
              { signal: controller.signal },
            );
            if (
              polling.isDisposed() ||
              refreshVersion !== seq ||
              suite.value !== selected ||
              current.value?.id !== targetRunId ||
              detail.value?.id !== opened.id ||
              !unlocked.value
            ) {
              return;
            }
            detail.value = updated;
            const nextServerScore = score(updated) ?? undefined;
            if (shouldSyncCalibratedDraft(calibrated.value, calibratedBaseline.value, calibrationReason.value)) {
              calibrated.value = nextServerScore;
            }
            calibratedBaseline.value = nextServerScore;
          } else if (
            nextRow.can_rescore !== opened.can_rescore ||
            nextRow.can_retry !== opened.can_retry
          ) {
            detail.value = syncDetailCapabilities(opened, nextRow);
          }
        }
      }
    }
  } finally {
    if (refreshController === controller) refreshController = undefined;
    if (refreshVersion === seq) refreshInFlight = false;
    if (!polling.isDisposed() && unlocked.value && !background) {
      syncPolling();
    }
  }
}

async function loadCatalog(selected: Suite, signal?: AbortSignal) {
  const data = await request<{
    cases: Case[]; manifest: Manifest; max_concurrent_cases?: number; available_suites?: Suite[];
  }>("/cases?suite=" + encodeURIComponent(selected), undefined, { signal });
  if (signal?.aborted || polling.isDisposed()) return;
  catalog.value = data.cases;
  manifest.value = data.manifest;
  maxConcurrentCases.value = data.max_concurrent_cases;
  availableSuites.value = data.available_suites ?? ["regression"];
}

async function unlock() {
  const version = ++suiteVersion;
  catalogController?.abort();
  const controller = new AbortController();
  catalogController = controller;
  await useRequest(async () => {
    try {
      await loadCatalog(suite.value, controller.signal);
      if (polling.isDisposed() || suiteVersion !== version) return;
      try {
        sessionStorage.setItem(savedToken, token.value.trim());
      } catch {
        // Ignore storage failures in restricted contexts.
      }
      unlocked.value = true;
      await refresh({ force: true });
    } finally {
      if (catalogController === controller) catalogController = undefined;
    }
  });
}

async function switchSuite(selected: Suite) {
  if (selected === suite.value || mutating.value || busy.value) return;
  polling.clearPoll();
  abortInFlightRequests();
  const version = ++suiteVersion;
  refreshVersion++;
  runVersion++;
  caseVersion++;
  calibrationVersion++;
  refreshInFlight = false;
  pollRetryCount = 0;

  const controller = new AbortController();
  catalogController = controller;
  switchingSuite.value = true;
  try {
    await useRequest(async () => {
      await loadCatalog(selected, controller.signal);
      if (polling.isDisposed() || suiteVersion !== version) return;
      suite.value = selected;
      runMode.value = "full";
      chosen.value = new Set();
      filter.value = "all";
      search.value = "";
      historyGroup.value = "all";
      historySearch.value = "";
      history.value = [];
      current.value = undefined;
      detail.value = undefined;
      resetCalibrationDraft();
      baselineId.value = "";
      await refresh({ force: true });
    });
  } finally {
    if (catalogController === controller) catalogController = undefined;
    switchingSuite.value = false;
  }
}

function choose(group: Group | "all") {
  filter.value = group;
  search.value = "";
  chosen.value = new Set(catalog.value.filter(item => group === "all" || item.group === group).map(item => item.id));
}
function toggle(id: string) {
  const next = new Set(chosen.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  chosen.value = next;
}
function openRun(run: Run) {
  current.value = run;
  baselineId.value = run.parent ?? "";
  tokenGroup.value = "all";
  detail.value = undefined;
  resetCalibrationDraft();
  tab.value = "history";
}
async function selectRun(run: Run) {
  if (mutating.value) return;
  runController?.abort();
  caseController?.abort();
  refreshController?.abort();
  const version = ++runVersion;
  caseVersion++;
  calibrationVersion++;
  refreshVersion++;
  refreshInFlight = false;
  const targetSuite = suite.value;
  openRun(run);
  const controller = new AbortController();
  runController = controller;
  await useRequest(async () => {
    try {
      const next = await request<Run>(
        "/runs/" + encodeURIComponent(run.id),
        undefined,
        { signal: controller.signal },
      );
      if (
        polling.isDisposed() ||
        runVersion !== version ||
        suite.value !== targetSuite ||
        current.value?.id !== run.id
      ) {
        return;
      }
      current.value = next;
      syncPolling();
    } finally {
      if (runController === controller) runController = undefined;
    }
  });
}
async function openHistory() {
  if (mutating.value) return;
  tab.value = "history";
  await useRequest(() => refresh({ force: true }));
}
async function start(path: string, body: unknown) {
  if (mutating.value) return;
  startingRun.value = true;
  runController?.abort();
  caseController?.abort();
  const targetSuite = suite.value;
  const version = ++runVersion;
  caseVersion++;
  calibrationVersion++;
  try {
    await useRequest(async () => {
      const { id } = await request<{ id: string }>(path, body);
      if (polling.isDisposed() || suite.value !== targetSuite || runVersion !== version) return;
      const created = await request<Run>("/runs/" + encodeURIComponent(id));
      if (polling.isDisposed() || suite.value !== targetSuite || runVersion !== version) return;
      openRun(created);
      await refresh({ force: true });
    });
  } finally {
    startingRun.value = false;
  }
}
async function openCase(id: string) {
  const run = current.value;
  if (!run || mutating.value) return;
  caseController?.abort();
  const targetSuite = suite.value;
  const targetRunId = run.id;
  const version = ++caseVersion;
  calibrationVersion++;
  const controller = new AbortController();
  caseController = controller;
  await useRequest(async () => {
    try {
      const next = await request<Detail>(
        "/runs/" + encodeURIComponent(targetRunId) + "/cases/" + encodeURIComponent(id),
        undefined,
        { signal: controller.signal },
      );
      if (
        polling.isDisposed() ||
        caseVersion !== version ||
        suite.value !== targetSuite ||
        current.value?.id !== targetRunId
      ) {
        return;
      }
      detail.value = next;
      resetCalibrationDraft(next);
    } finally {
      if (caseController === controller) caseController = undefined;
    }
  });
}
async function saveCalibration() {
  if (
    !current.value ||
    !detail.value ||
    calibrated.value == null ||
    !calibrationReason.value.trim() ||
    mutating.value
  ) {
    return;
  }
  const targetSuite = suite.value;
  const targetRunId = current.value.id;
  const targetCaseId = detail.value.id;
  const version = ++calibrationVersion;
  calibrationController?.abort();
  const controller = new AbortController();
  calibrationController = controller;
  savingCalibration.value = true;
  const path = "/runs/" + encodeURIComponent(targetRunId) + "/cases/" + encodeURIComponent(targetCaseId);
  try {
    await useRequest(async () => {
      const updated = await request<Detail>(
        path + "/calibration",
        { score: calibrated.value, reason: calibrationReason.value.trim() },
        { signal: controller.signal },
      );
      if (
        polling.isDisposed() ||
        calibrationVersion !== version ||
        suite.value !== targetSuite ||
        current.value?.id !== targetRunId ||
        detail.value?.id !== targetCaseId
      ) {
        return;
      }
      detail.value = updated;
      resetCalibrationDraft(updated);
      await refresh({ force: true });
    });
  } finally {
    if (calibrationController === controller) calibrationController = undefined;
    savingCalibration.value = false;
  }
}
function usage(calls: Array<{ usage?: Record<string, number> }> = []) {
  const values = calls.flatMap(call => typeof call.usage?.total_tokens === "number" ? [call.usage.total_tokens] : []);
  if (!calls.length) return "未调用";
  if (!values.length) return "未知";
  return values.reduce((a, b) => a + b, 0).toLocaleString("zh-CN") + (values.length !== calls.length ? "（部分记录）" : "");
}

onMounted(() => {
  if (token.value) void unlock();
});
onBeforeUnmount(() => {
  polling.clearPoll();
  abortInFlightRequests();
});
</script>

<template>
  <div class="evaluation">
    <header class="top">
      <div class="identity"><FlaskConical :size="22" /><span>FiberScope</span><span class="separator"></span><span>评测工作台</span></div>
      <div class="top-actions">
        <button v-if="busy" type="button" class="top-logout" @click="cancelRequests">取消请求</button>
        <button v-if="unlocked" type="button" class="top-logout" @click="logout"><LogOut :size="15" /> 退出 / 清除令牌</button>
        <RouterLink to="/"><ArrowLeft :size="15" /> 返回平台</RouterLink>
      </div>
    </header>

    <main class="workspace">
      <section class="intro">
        <div>
          <p class="intro-label"><Activity :size="16" /> Agent 回归评测</p>
          <h1>评测工作台</h1>
          <p>{{ systemMode ? "验证对话、进度推送、断点恢复与工具缓存，跟踪版本间的变化。" : "运行固定题库，检查答案、证据和 Jev 评分。" }}</p>
        </div>
        <div v-if="manifest && unlocked" class="runtime">
          <span>当前执行版本</span>
          <strong>{{ manifest.commit?.slice(0, 7) ?? "部署版本" }}</strong>
          <small v-if="systemMode">离线运行 · 不调用外部模型</small>
          <small v-else>{{ manifest.configuration.RAG_LLM_MODEL ?? manifest.architecture }} · {{ catalog.length }} 道题</small>
        </div>
      </section>

      <p v-if="error" class="notice" role="alert">{{ error }}</p>
      <nav v-if="unlocked" class="modes" aria-label="评测类型">
        <button :aria-pressed="!systemMode" @click="systemMode = false">问答质量评测</button>
        <button :aria-pressed="systemMode" @click="systemMode = true">系统闭环评测</button>
      </nav>
      <form v-if="!unlocked" class="unlock panel" @submit.prevent="unlock">
        <h2>进入工作台</h2>
        <label for="eval-token">访问令牌</label>
        <div class="unlock-row">
          <input id="eval-token" v-model="token" type="password" autocomplete="current-password" required />
          <button class="primary" :disabled="busy">进入</button>
        </div>
      </form>

      <SystemEvaluation v-else-if="systemMode" :request="request" />
      <template v-else>
        <div v-if="availableSuites.length > 1" class="tabs" aria-label="评测题库">
          <button v-for="item in availableSuites" :key="item" :aria-pressed="suite === item"
            :disabled="busy" @click="switchSuite(item)">{{ suiteLabels[item] }}</button>
        </div>
        <div class="tabs" aria-label="评测视图">
          <button :aria-pressed="tab === 'new'" :disabled="mutating" @click="tab = 'new'"><Play :size="15" /> 新建评测</button>
          <button :aria-pressed="tab === 'history'" :disabled="busy || mutating" @click="openHistory"><History :size="16" /> 评测历史 <span>{{ history.length }}</span></button>
        </div>

        <div v-if="tab === 'new'" class="setup">
          <section class="panel selection">
            <div class="panel-title"><h2>选择题目</h2><button class="secondary" @click="choose('all')">选择全部 {{ catalog.length }} 题</button></div>
            <div class="suites">
              <button v-for="suite in catalogGroups" :key="suite.key" :class="{ selected: filter === suite.key }" @click="choose(suite.key)">
                <component :is="suite.icon" :size="18" />
                <strong>{{ suite.name }}</strong>
                <span class="count">{{ catalog.filter(item => item.group === suite.key).length }}</span>
                <small>{{ suite.desc }}</small>
              </button>
            </div>
            <div class="toolbar">
              <label class="query"><Search :size="16" /><input v-model="search" placeholder="搜索题号或题目" aria-label="搜索题号或题目" /></label>
              <select v-model="filter" aria-label="按题组筛选">
                <option value="all">全部题组</option>
                <option v-for="suite in catalogGroups" :key="suite.key" :value="suite.key">{{ suite.name }}</option>
              </select>
              <button class="plain" @click="chosen = new Set()">清空选择</button>
            </div>
            <div class="question-list">
              <label v-for="item in filtered" :key="item.id" class="question">
                <input type="checkbox" :checked="chosen.has(item.id)" @change="toggle(item.id)" />
                <code>{{ item.id }}</code><span>{{ item.question }}</span>
              </label>
              <p v-if="!filtered.length" class="empty">没有匹配的题目。</p>
            </div>
          </section>
          <aside class="panel launch">
            <h2>本次运行</h2>
            <div class="tally"><strong>{{ chosen.size }}</strong><span>道已选题目</span></div>
            <label v-if="canRunFirstRound" class="mode-picker">运行模式
              <select v-model="runMode" :disabled="busy">
                <option value="full">端到端</option>
                <option value="first_round">仅首轮</option>
              </select>
            </label>
            <dl>
              <div><dt>答题方式</dt><dd>每题独立上下文</dd></div>
              <div><dt>评分方式</dt><dd>{{ launchFirstRound ? "任务登记指标" : catalog.some(item => usesTraceGrading(item.group) && chosen.has(item.id)) ? "Jev 与程序轨迹检查" : "Jev" }}</dd></div>
              <div v-if="manifest"><dt>单题预算</dt><dd>{{ launchFirstRound ? "1 次模型 · 0 次工具" : `${manifest.budget.models} 次模型 · ${manifest.budget.tools} 次工具` }}</dd></div>
              <div><dt>执行方式</dt><dd>{{ maxConcurrentCases ? `最多 ${maxConcurrentCases} 题并行，其余排队` : "后台运行" }}</dd></div>
            </dl>
            <button class="primary start" :disabled="busy || !chosen.size" @click="start('/runs', { ids: [...chosen], suite, run_mode: launchFirstRound ? 'first_round' : 'full' })">
              <Play :size="16" /> 开始评测
            </button>
            <p class="hint">运行会产生模型调用费用。离开页面后可从历史继续查看。</p>
          </aside>
        </div>

        <div v-else class="history-layout">
          <aside class="panel archive">
            <h2>历史批次</h2>
            <div v-if="history.length" class="archive-filter">
              <input v-model="historySearch" placeholder="日期或提交号" aria-label="搜索评测历史" />
              <select v-model="historyGroup" aria-label="筛选评测历史题组">
                <option value="all">全部题组</option>
                <option v-for="suite in catalogGroups" :key="suite.key" :value="suite.key">{{ suite.name }}</option>
              </select>
            </div>
            <p v-if="!filteredHistory.length" class="empty">{{ history.length ? "没有匹配的评测。" : "还没有评测记录。" }}</p>
            <button v-for="run in filteredHistory" :key="run.id" :aria-pressed="current?.id === run.id" :disabled="mutating" @click="selectRun(run)">
              <strong>{{ date(run.created_at) }}</strong>
              <small>{{ run.run_mode === 'first_round' ? '仅首轮' : '端到端' }} · {{ run.cases.length }} 题 · {{ stats(run).settled }}/{{ run.cases.length }} 完成 · {{ run.manifest.commit?.slice(0, 7) ?? "部署版" }}</small>
              <small>DeepSeek {{ tokenCount(run.deepseek_usage) }} Token{{ run.deepseek_usage.incomplete ? " · 记录不全" : "" }}</small>
              <span v-if="run.run_mode !== 'first_round'">{{ display(stats(run).mean) }}</span>
            </button>
          </aside>

          <section v-if="current && progress" class="panel report">
            <div class="panel-title"><div><h2>{{ firstRound ? '仅首轮结果' : '本轮结果' }}</h2><p class="hint">{{ date(current.created_at) }} · {{ firstRound ? '规划' : '答题' }} {{ current.manifest.commit?.slice(0, 7) ?? "部署版" }}<template v-if="!firstRound && current.scoring_manifest?.commit !== current.manifest.commit && current.scoring_manifest"> · 评分 {{ current.scoring_manifest.commit?.slice(0, 7) ?? "部署版" }}</template></p></div>
              <button v-if="canRetryCurrent"
                class="secondary" :disabled="busy || mutating || progress.settled !== current.cases.length" @click="start('/runs/' + current.id + '/retry', {})">补跑失败题</button>
            </div>
            <div class="summary">
              <div><small>已结束／计划</small><strong>{{ progress.settled }}/{{ current.cases.length }}</strong></div>
              <div v-if="!firstRound"><small>已评分</small><strong>{{ progress.values }}</strong></div>
              <div v-if="!firstRound"><small>{{ isHoldoutSuite(suite) ? '本批均分' : '已评分均分' }}</small><strong>{{ display(progress.mean) }}</strong></div>
              <div v-if="isHoldoutSuite(suite)"><small>自动判定严格通过</small><strong>{{ progress.strict }}/{{ current.cases.length }}</strong></div>
              <div><small>本批新增 DeepSeek Token</small><strong>{{ tokenCount(current.deepseek_usage) }}</strong>
                <small v-if="current.deepseek_usage.incomplete">记录不全</small></div>
            </div>
            <progress :value="progress.settled" :max="current.cases.length" aria-label="评测进度"></progress>
            <div v-if="!firstRound" class="group-summary">
              <div v-for="suite in suites.filter(s => current?.cases.some(row => row.group === s.key))" :key="suite.key">
                <span>{{ suite.name }}</span>
                <b>{{ display(stats({ ...current, cases: current.cases.filter(row => row.group === suite.key) }).mean) }}</b>
              </div>
            </div>
            <template v-if="telemetryGroups.length">
              <section class="measurement" :aria-label="firstRound ? '首轮调用延迟' : '答题与评分延迟'">
                <h3>延迟与失败数</h3>
                <div class="results"><table>
                  <thead><tr><th>题组</th><th>{{ firstRound ? '首轮 P95' : '答题 P95' }}</th><th>{{ firstRound ? '首轮样本 / 失败' : '答题样本 / 失败' }}</th><th v-if="!firstRound">评分 P95</th><th v-if="!firstRound">评分样本 / 失败</th></tr></thead>
                  <tbody><tr v-for="group in telemetryGroups" :key="group.key">
                    <th scope="row">{{ group.name }}</th>
                    <td>{{ seconds(group.values.answer.p95_ms) }}</td>
                    <td>{{ group.values.answer.samples }} / {{ group.values.answer.failures }}</td>
                    <td v-if="!firstRound">{{ seconds(group.values.grade.p95_ms) }}</td>
                    <td v-if="!firstRound">{{ group.values.grade.samples }} / {{ group.values.grade.failures }}</td>
                  </tr></tbody>
                </table></div>
                <p class="hint">P95 使用实测耗时，包含有计时的失败。排队和准备不计入。</p>
              </section>
              <details class="measurement" open>
                <summary>{{ firstRound ? '任务登记' : '任务登记与工具派发' }}</summary>
                <div class="results"><table>
                  <thead><tr><th>题组</th><th>标注样本</th><th>{{ current.telemetry?.all?.intent_scope === 'evidence' ? '意图覆盖率（取证）' : '意图覆盖率' }}</th><th>任务精确率</th><th>任务召回率</th><th v-if="!firstRound">违规依赖拦截率</th><th v-if="!firstRound">非法派发率</th><th v-if="!firstRound">缺派发记录</th></tr></thead>
                  <tbody><tr v-for="group in telemetryGroups" :key="group.key">
                    <th scope="row">{{ group.name }}</th>
                    <td>{{ group.values.first_plan?.cases ?? 0 }} / {{ group.values.cases }}</td>
                    <td>{{ rate(group.values.first_plan?.covered_intents, group.values.first_plan?.expected_intents) }}</td>
                    <td>{{ rate(group.values.first_plan?.matched_tasks, group.values.first_plan?.proposed_tasks) }}</td>
                    <td>{{ rate(group.values.first_plan?.recalled_tasks, group.values.first_plan?.expected_tasks) }}</td>
                    <td v-if="!firstRound">{{ rate(group.values.dispatch.dependency_blocked, group.values.dispatch.dependency_invalid) }}</td>
                    <td v-if="!firstRound">{{ rate(group.values.dispatch.invalid, group.values.dispatch.dispatched) }}</td>
                    <td v-if="!firstRound">{{ group.values.dispatch.unrecorded ?? 0 }}</td>
                  </tr></tbody>
                </table></div>
                <p class="hint">登记指标以第一次输出为准。
                  <template v-if="current.telemetry?.all?.intent_scope === 'evidence'">意图覆盖率只统计必需的取证需求，排除推理和输出要求。没有必需取证项时显示 N/A。任务精确率和召回率仍按完整任务统计。</template>
                  <template v-else-if="current.telemetry?.all?.intent_scope === 'mixed'">本批包含两种意图标注口径，请查看逐题统计。</template>
                  <template v-else-if="current.telemetry?.all?.first_plan?.cases">历史口径统计全部必需需求。</template>
                  <template v-if="!firstRound">派发比率仅统计有明确派发状态的请求。</template>
                </p>
              </details>
              <section v-if="groupTokens" class="measurement" aria-label="分阶段模型用量">
                <div class="panel-title"><h3>{{ firstRound ? '首轮 Token 用量' : '分阶段 Token 用量' }}</h3><label>题组 <select v-model="tokenGroup">
                  <option v-for="group in telemetryGroups" :key="group.key" :value="group.key">{{ group.name }}</option>
                </select></label></div>
                <div class="results"><table>
                  <thead><tr><th>阶段</th><th>模型调用</th><th>输入 Token</th><th>输出 Token</th><th>输入缺失</th><th>输出缺失</th></tr></thead>
                  <tbody><tr v-for="phase in visiblePhases" :key="phase.key">
                    <th scope="row">{{ phase.label }}</th>
                    <td>{{ groupTokens.tokens[phase.key].calls ?? 0 }}</td>
                    <td>{{ tokenPart(groupTokens.tokens[phase.key], 'input') }}</td>
                    <td>{{ tokenPart(groupTokens.tokens[phase.key], 'output') }}</td>
                    <td>{{ groupTokens.tokens[phase.key].missing_input ?? 0 }}</td>
                    <td>{{ groupTokens.tokens[phase.key].missing_output ?? 0 }}</td>
                  </tr></tbody>
                </table></div>
                <p class="hint">已保存运行记录 {{ groupTokens.observed_cases }} / {{ groupTokens.cases }} 题。<template v-if="!firstRound">单次直接作答计入首轮。只重跑评分时沿用原答题用量。</template></p>
              </section>
            </template>
            <div v-if="!firstRound" class="toolbar compare">
              <label>对照批次 <select v-model="baselineId">
                <option value="">请选择</option>
                <option v-for="run in history.filter(run => run.id !== current?.id && run.run_mode !== 'first_round')" :key="run.id" :value="run.id">{{ date(run.created_at) }}</option>
              </select></label>
              <span v-if="baseline">{{ pairs.length }} 道共同已评分题 · 平均变化 {{ display(compared) }}</span>
            </div>
            <p v-if="!firstRound && configDifferences.length" class="hint">配置有差异：{{ configDifferences.join("、") }}</p>
            <div class="results">
              <table>
                <thead><tr><th>题号</th><th>状态</th><th v-if="!firstRound">原始分</th><th v-if="!firstRound">校准</th><th v-if="!firstRound && baseline">分数变化</th><th>{{ firstRound ? '首轮耗时' : '答题耗时' }}</th><th v-if="!firstRound">评分耗时</th></tr></thead>
                <tbody><tr v-for="row in current.cases" :key="row.id" :class="{ focused: row.id === detail?.id }">
                  <td><button class="text-link" :disabled="mutating" @click="openCase(row.id)">{{ row.id }}</button></td>
                  <td>{{ firstRound && row.status === 'answering' ? '首轮请求中' : firstRound && row.status === 'answer_failed' ? '首轮失败' : label[row.status] ?? row.status }}</td><td v-if="!firstRound">{{ display(row.score) }}</td><td v-if="!firstRound">{{ display(row.calibrated_score) }}</td>
                  <td v-if="!firstRound && baseline">{{ display(pairs.find(pair => pair.id === row.id)?.delta) }}</td>
                  <td>{{ seconds(row.duration_ms) }}</td><td v-if="!firstRound">{{ seconds(row.grading_duration_ms) }}</td>
                </tr></tbody>
              </table>
            </div>

            <template v-if="detail">
              <article class="case-detail">
                <div class="panel-title"><h2>{{ detail.id }} 逐题详情</h2>
                  <button v-if="canRescoreDetail" class="secondary" :disabled="busy || mutating || progress.settled !== current.cases.length"
                    @click="start('/runs/' + current.id + '/rescore', { ids: [detail.id] })">只重跑评分</button>
                </div>
                <p>{{ detail.question }}</p>
                <p v-if="detail.error" class="notice">{{ detail.error }}</p>
                <div v-if="detail.grade" class="group-summary">
                  <div><span>{{ usesTraceGrading(detail.group) ? "回答与轨迹综合分" : "Jev 要点或综合分" }}</span><b>{{ display(detail.grade.score) }}</b></div>
                  <div v-for="(value, key) in detail.grade.metrics" v-show="metricLabels[key]" :key="key">
                    <span>{{ metricLabels[key] }}</span><b>{{ displayMetric(String(key), value, detail.grade.metrics) }}</b>
                  </div>
                </div>
                <p v-if="detail.answer && !firstRound" class="hint">
                  答题 Token {{ usage(detail.answer.model_calls.filter(call => call.stage !== 'evidence_check')) }} ·
                  运行时验收 {{ usage(detail.answer.model_calls.filter(call => call.stage === 'evidence_check')) }} ·
                  离线评分 {{ usage(detail.grade ? [{ usage: detail.grade.usage }] : []) }} ·
                  工具 {{ detail.answer.tool_calls.length }} 次
                  <span v-if="detail.grade?.duration_ms != null"> · 评分 {{ display(detail.grade.duration_ms / 1000) }} s</span>
                  <a v-if="safeTrace" :href="safeTrace" target="_blank" rel="noopener noreferrer">Langfuse</a>
                </p>
                <details v-if="detail.telemetry?.first_plan">
                  <summary>{{ firstRound ? '首轮登记指标' : '首轮与接受计划的登记指标' }}</summary>
                  <div class="results"><table>
                    <thead><tr><th>计划</th><th>{{ detail.telemetry.intent_scope === 'evidence' ? '意图覆盖率（取证）' : '意图覆盖率' }}</th><th>任务精确率</th><th>任务召回率</th></tr></thead>
                    <tbody><tr v-for="(plan, index) in (firstRound ? [detail.telemetry.first_plan] : [detail.telemetry.first_plan, detail.telemetry.accepted_plan])" :key="index">
                      <th scope="row">{{ index === 0 ? '首轮' : '接受计划' }}</th>
                      <td>{{ rate(plan?.covered_intents, plan?.expected_intents) }}</td>
                      <td>{{ rate(plan?.matched_tasks, plan?.proposed_tasks) }}</td>
                      <td>{{ rate(plan?.recalled_tasks, plan?.expected_tasks) }}</td>
                    </tr></tbody>
                  </table></div>
                </details>
                <template v-if="firstRound">
                  <details open><summary>首轮原始输出</summary><pre>{{ detail.answer?.model_calls?.[0]?.raw_message ?? '暂无模型响应' }}</pre>
                    <p v-if="detail.answer?.model_calls?.[0]?.decision_validation || detail.answer?.model_calls?.[0]?.format_error" class="notice">{{ detail.answer.model_calls[0].decision_validation || detail.answer.model_calls[0].format_error }}</p>
                  </details>
                  <details><summary>参考任务与意图</summary><pre>{{ json(detail.reference.intent_requirements) }}</pre></details>
                </template>
                <template v-else>
                <details open><summary>Agent 回答</summary><pre>{{ detail.answer?.answer || "暂无回答" }}</pre></details>
                <details v-if="!isHoldoutSuite(suite)"><summary>参考答案与参考 SQL</summary><pre>{{ json(detail.reference) }}</pre><pre v-if="detail.reference_results.length">{{ json(detail.reference_results) }}</pre></details>
                <details v-if="detail.grade"><summary>{{ usesTraceGrading(detail.group) ? "回答评分与轨迹判定" : "Jev 各维度评分与置信度" }}</summary><pre>{{ json({ review: detail.grade.review, decisions: detail.grade.decisions, metrics: detail.grade.metrics }) }}</pre></details>
                <details v-if="detail.answer && usesTraceGrading(detail.group)"><summary>首轮计划与执行状态</summary><pre>{{ json({ intent: detail.answer.question_intent, search: detail.answer.public_web_searches, fixture: detail.answer.intent_evaluation }) }}</pre></details>
                <details v-if="detail.answer"><summary>工具调用、逐任务证据与补查</summary><pre>{{ json({ tools: detail.answer.tool_calls, acceptance: detail.answer.evidence_check, supplement: detail.answer.evidence_supplement_planning }) }}</pre></details>
                <details v-if="detail.grade"><summary>人工校准 {{ detail.calibrations.length ? '（' + detail.calibrations.length + '）' : '' }}</summary>
                  <ul v-if="detail.calibrations.length"><li v-for="entry in detail.calibrations" :key="entry.timestamp">{{ date(entry.timestamp) }} · {{ display(entry.score) }} · {{ entry.reason }}</li></ul>
                  <form class="calibration" @submit.prevent="saveCalibration">
                    <label>校准分 <input v-model.number="calibrated" type="number" min="0" max="100" step="0.01" required /></label>
                    <label>依据 <textarea v-model="calibrationReason" maxlength="4000" required></textarea></label>
                    <button class="secondary" :disabled="busy">保存校准</button>
                  </form>
                </details>
                </template>
              </article>
            </template>
          </section>
          <section v-else class="panel idle"><History :size="24" /><h2>选择一轮评测</h2><p>选择历史批次，查看进度和逐题评分。</p></section>
        </div>
      </template>
    </main>
  </div>
</template>

<style scoped>
.evaluation { background:#eef3f5; color:#112c3b; min-height:100vh; font:14px/1.6 "Noto Sans SC",sans-serif; --ink:#112c3b; --muted:#526977; --line:#d3dfe4; --accent:#006d64; }
.evaluation :is(button, input, select, textarea) { font:inherit; color:inherit; }
.evaluation button { cursor:pointer; }
.evaluation button:disabled { cursor:default; opacity:.5; }
.evaluation :focus-visible { outline:3px solid #218b80; outline-offset:3px; }
.top { background:#153744; color:#f4fbfa; min-height:63px; padding:12px max(24px,calc((100% - 1280px)/2)); display:flex; align-items:center; justify-content:space-between; gap:12px; }
.identity, .top a, .top-actions, .top-logout, .intro-label, .tabs button, .start { display:flex; align-items:center; gap:9px; }
.identity svg { color:#83dacb; }
.identity { font-weight:700; }
.separator { width:1px; height:18px; background:#66838b; margin:0 6px; }
.top-actions { gap:14px; }
.top-logout { background:rgba(255,255,255,.08); border:1px solid rgba(255,255,255,.22); border-radius:6px; color:inherit; font-size:13px; padding:5px 10px; white-space:nowrap; }
.top-logout:hover { background:rgba(255,255,255,.16); }
.top a { color:inherit; text-decoration:none; font-size:13px; white-space:nowrap; }
.workspace { max-width:1280px; margin:auto; padding:0 24px 48px; }
.intro { display:flex; justify-content:space-between; align-items:flex-end; gap:20px; padding:38px 0 24px; }
.intro h1 { font-size:clamp(33px, 5vw, 52px); line-height:1.18; letter-spacing:-.035em; margin:8px 0; }
.intro p { color:var(--muted); margin:0; }
.intro .intro-label { color:var(--accent); font-weight:700; font-size:13px; }
.modes { background:#dce7ea; padding:4px; border-radius:8px; display:inline-flex; margin-bottom:18px; }
.modes button { border:0; padding:7px 14px; background:none; border-radius:6px; color:var(--muted); }
.modes button[aria-pressed="true"] { background:white; color:var(--accent); font-weight:700; }
.runtime { border-left:3px solid #6aa89c; min-width:160px; padding:0 0 0 14px; display:grid; gap:1px; }
.runtime strong { font-family:ui-monospace,monospace; font-size:22px; line-height:1.2; }
.runtime :is(span,small), .hint { color:var(--muted); font-size:12px; }
.tabs { display:flex; gap:6px; border-bottom:1px solid var(--line); margin-bottom:18px; }
.tabs button { background:none; border:0; border-bottom:3px solid transparent; padding:10px 14px; color:var(--muted); }
.tabs button[aria-pressed="true"] { border-bottom-color:var(--accent); color:var(--accent); font-weight:700; }
.tabs button span { color:var(--muted); font-size:12px; }
.setup, .history-layout { display:grid; grid-template-columns:minmax(0,1fr) 270px; gap:16px; align-items:start; }
.history-layout { grid-template-columns:230px minmax(0,1fr); }
.panel { background:#fff; border:1px solid var(--line); border-radius:9px; padding:19px; min-width:0; }
.panel h2 { margin:0; color:var(--ink); font-size:19px; line-height:1.35; }
.panel-title { display:flex; align-items:center; justify-content:space-between; gap:10px; }
.panel-title .hint { margin:3px 0 0; }
.suites { display:grid; grid-template-columns:repeat(auto-fit,minmax(132px,1fr)); gap:8px; margin:15px 0; }
.suites button { text-align:left; position:relative; display:grid; gap:3px; background:#f5f9fa; border:1px solid var(--line); border-radius:7px; padding:12px; }
.suites button:is(:hover,.selected) { border-color:var(--accent); background:#e8f4f0; }
.suites button svg { color:var(--accent); margin-bottom:3px; }
.suites small { color:var(--muted); }
.count { position:absolute; inset:8px 11px auto auto; color:var(--accent); font-size:22px; font-weight:700; }
.toolbar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:12px 0; }
.query { display:flex; align-items:center; flex:1; border:1px solid var(--line); border-radius:6px; padding:0 8px; gap:7px; color:var(--muted); min-width:145px; }
.query input { background:none; width:100%; min-width:0; border:0; padding:7px 0; }
.evaluation :is(select, input[type=password], input[type=number], textarea) { background:white; border:1px solid var(--line); border-radius:6px; padding:6px 9px; }
.primary, .secondary, .plain { border-radius:6px; padding:7px 12px; font-weight:700; }
.evaluation .primary { border:1px solid var(--accent); background:var(--accent); color:#fff; }
.secondary { background:#f2f7f8; border:1px solid var(--line); white-space:nowrap; }
.plain,.text-link { background:transparent; border:0; }
.evaluation .text-link { color:#005d55; text-decoration:underline; }
.question-list { max-height:480px; overflow:auto; border-top:1px solid var(--line); }
.question { display:grid; grid-template-columns:17px 76px minmax(0,1fr); align-items:start; gap:8px; border-bottom:1px solid #e7eef0; padding:10px 2px; cursor:pointer; }
.question:hover, .question:has(input:checked), tr.focused { background:#eef8f5; }
.question input { margin-top:4px; accent-color:var(--accent); }
.question code { padding-top:2px; color:var(--accent); font-size:12px; }
.tally { border-bottom:1px solid var(--line); padding:11px 0; display:flex; align-items:baseline; gap:7px; }
.tally strong { color:var(--accent); font-size:44px; line-height:1.15; letter-spacing:-.04em; }
.mode-picker { display:flex; justify-content:space-between; align-items:center; margin-top:12px; gap:8px; }
dl { margin:13px 0; }
dl div { display:flex; justify-content:space-between; gap:8px; margin:5px 0; font-size:12px; }
dt { color:var(--muted); } dd { margin:0; text-align:right; }
.start { width:100%; justify-content:center; }
.empty { color:var(--muted); padding:12px 0; }
.archive button { position:relative; display:grid; gap:2px; background:#fff; border:0; border-bottom:1px solid var(--line); padding:11px 27px 11px 4px; width:100%; text-align:left; }
.archive button[aria-pressed=true] { background:#e9f5f1; color:var(--accent); }
.archive button span { position:absolute; right:4px; top:12px; color:var(--accent); font-variant-numeric:tabular-nums; }
.archive button small { color:var(--muted); }
.archive-filter { display:grid; gap:6px; margin-top:10px; }
.archive-filter input { background:#fff; border:1px solid var(--line); border-radius:6px; padding:6px 9px; min-width:0; }
.summary { display:grid; grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); gap:10px; padding:14px 0 12px; }
.summary div { display:grid; }
.summary strong { font-size:24px; }
.summary small, .group-summary span { color:var(--muted); }
progress { width:100%; height:8px; accent-color:var(--accent); }
.group-summary { display:flex; flex-wrap:wrap; gap:8px; margin:10px 0; }
.group-summary div { display:flex; gap:6px; align-items:center; border:1px solid var(--line); border-radius:4px; padding:4px 8px; font-size:12px; }
.compare { justify-content:space-between; font-size:13px; }
.results { overflow:auto; max-height:470px; }
table { width:100%; border-collapse:collapse; text-align:left; white-space:nowrap; }
th,td { padding:6px 9px; border-bottom:1px solid #e7eef0; }
thead th { position:sticky; top:0; background:#f0f6f7; color:var(--muted); font-size:12px; z-index:1; }
.measurement { margin:14px 0; border-top:1px solid var(--line); padding-top:10px; }
.measurement h3 { font-size:15px; margin:0 0 5px; }
.measurement label { font-size:12px; }
.case-detail { margin-top:18px; border-top:1px solid var(--line); padding-top:15px; }
details { border-top:1px solid var(--line); padding:8px 0; }
summary { cursor:pointer; font-weight:700; }
pre { white-space:pre-wrap; word-break:break-word; overflow:auto; max-height:400px; background:#f4f7f8; padding:12px; border-radius:5px; font-size:12px; }
.calibration { display:grid; gap:6px; justify-items:start; margin-top:8px; }
.calibration label { display:flex; gap:10px; align-items:baseline; }
.calibration textarea { width:min(420px, 65vw); }
.idle { min-height:220px; display:grid; gap:4px; align-content:center; justify-items:center; }
.idle :is(svg,p) { color:var(--muted); margin:0; }
.unlock { width:min(100%, 430px); } .unlock h2 { margin-bottom:10px; }
.unlock-row { display:flex; gap:8px; margin-top:5px; } .unlock-row input { min-width:0; flex:1; }
.notice { background:#fff0ef; border:1px solid #ecc3bc; color:#94382a; padding:8px 11px; border-radius:5px; }
@media(max-width:830px) { .workspace { padding-inline:15px; } .setup,.history-layout { grid-template-columns:minmax(0,1fr); } .launch { grid-row:1; } .archive { max-height:200px; overflow:auto; } }
@media(max-width:520px) { .suites { grid-template-columns:repeat(2,minmax(0,1fr)); } .intro { align-items:start; flex-direction:column; gap:9px; padding-top:22px; } .runtime { min-width:0; } .top { padding-inline:13px; } .identity { gap:5px; font-size:12px; } .separator { margin:0 2px; } .panel { padding:12px; } }
@media(max-width:600px) {
  .top { flex-wrap:wrap; }
  .identity { white-space:nowrap; }
  .top-actions { flex-wrap:wrap; gap:8px 14px; }
  .modes button { padding-inline:10px; }
}
</style>
