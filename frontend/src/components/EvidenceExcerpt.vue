<script setup lang="ts">
import { computed } from "vue";
import EvidenceMath from "./EvidenceMath.vue";
import {
  cellText,
  parseCalculationExcerpt,
  parseQueryExcerpt,
  viewLabel,
  type QueryField,
} from "../literature";

const props = defineProps<{
  text: string;
  /** an experiment-database citation: show its SQL snapshot as a clean table */
  query?: boolean;
  /** a derived calculation citation: show structured parameters & formula */
  calc?: boolean;
  /** citation token, e.g. "[1]", for the accessible names of the query regions */
  label?: string;
}>();

const snapshot = computed(() => (props.query ? parseQueryExcerpt(props.text) : null));
const calcData = computed(() => (props.calc ? parseCalculationExcerpt(props.text) : null));

function unitLabel(field: QueryField) {
  if (field.unitStatus === "tentative") return field.unit ? `${field.unit}，单位暂定` : "单位暂定";
  if (field.unitStatus === "unconfirmed") return field.unit ? `${field.unit}，单位未确认` : "单位未确认";
  return field.unit;
}

const headings = computed(() => {
  if (!snapshot.value) return [];
  const { columns, fields } = snapshot.value;
  return columns.map((rawName, position) => {
    const field =
      fields.find((f) => f.position === position) ??
      (columns.indexOf(rawName) === columns.lastIndexOf(rawName)
        ? fields.find((f) => f.position === null && f.name === rawName)
        : undefined);
    const shortDesc =
      field?.description && field.description.length <= 24 ? field.description : "";
    return {
      rawName,
      displayName: shortDesc || rawName,
      unit: field ? unitLabel(field) : null,
    };
  });
});

const caveats = computed(() => {
  if (!snapshot.value) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const field of snapshot.value.fields) {
    const hasStatusWarn = field.unitStatus === "tentative" || field.unitStatus === "unconfirmed";
    if (!hasStatusWarn && !field.unitNote) continue;
    const label = field.description || field.name;
    const u = unitLabel(field);
    const note = [label, u, field.unitNote].filter(Boolean).join(" · ");
    if (note && !seen.has(note)) {
      seen.add(note);
      out.push(note);
    }
  }
  return out;
});

const hasTechDetails = computed(() =>
  Boolean(snapshot.value && (snapshot.value.sql || snapshot.value.fields.length || snapshot.value.views.length)),
);

// Parse table structure only. Never insert source HTML into the live document:
// cells are rendered through Vue text interpolation, without source attributes.
const parts = computed(() =>
  props.text
    .split(/(<table\b[^>]*>[\s\S]*?<\/table\s*>)/gi)
    .filter(Boolean)
    .map((text) => {
      if (!/^<table\b/i.test(text)) return { text, rows: null };
      const template = document.createElement("template");
      template.innerHTML = text;
      const table = template.content.querySelector("table");
      if (!table) return { text, rows: null };
      const span = (value: string | null) =>
        Math.min(100, Math.max(1, Number.parseInt(value ?? "1", 10) || 1));
      const rows = Array.from(table.rows).map((row) =>
        Array.from(row.cells).map((cell) => ({
          text: cell.textContent ?? "",
          colspan: span(cell.getAttribute("colspan")),
          rowspan: span(cell.getAttribute("rowspan")),
          header: cell.tagName === "TH",
        })),
      );
      return rows.length ? { text: "", rows } : { text, rows: null };
    }),
);
</script>

<template>
  <!-- 1. Experiment database query snapshot -->
  <div v-if="snapshot" class="evidence-excerpt evidence-query">
    <p class="eq-meta">
      <span class="nw">共 {{ snapshot.rowCount ?? snapshot.rows.length }} 行</span>
      <span v-if="snapshot.truncated" class="nw eq-warn">· 结果已截断</span>
    </p>

    <div
      class="table-scroll eq-table"
      tabindex="0"
      role="region"
      :aria-label="`${label ?? ''} 查询结果，可横向滚动`.trim()"
    >
      <table>
        <thead>
          <tr>
            <th
              v-for="(heading, position) in headings"
              :key="position"
              scope="col"
              :title="heading.rawName"
            >
              {{ heading.displayName }}<small v-if="heading.unit">（{{ heading.unit }}）</small>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, r) in snapshot.rows" :key="r">
            <td
              v-for="(cell, k) in row"
              :key="k"
              :class="{ numeric: typeof cell === 'number' }"
            >
              {{ cellText(cell) }}
            </td>
          </tr>
          <tr v-if="!snapshot.rows.length">
            <td :colspan="Math.max(1, snapshot.columns.length)">查询未返回数据行</td>
          </tr>
        </tbody>
      </table>
    </div>

    <p v-if="caveats.length" class="eq-caveat">
      单位与口径提示：{{ caveats.join("；") }}
    </p>

    <details v-if="hasTechDetails" class="eq-tech">
      <summary>查看查询 SQL 与口径说明</summary>
      <div class="eq-tech-body">
        <p v-if="snapshot.views.length" class="eq-tech-views">
          数据视图：<code>{{ snapshot.views.join(", ") }}</code>
          <span>（{{ snapshot.views.map(viewLabel).join(" · ") }}）</span>
        </p>
        <pre v-if="snapshot.sql" class="eq-sql"><code>{{ snapshot.sql }}</code></pre>
        <dl v-if="snapshot.fields.length" class="eq-fields">
          <div v-for="(field, f) in snapshot.fields" :key="f">
            <dt>{{ field.name || "—" }}</dt>
            <dd>
              {{ field.description || "—" }}<span v-if="unitLabel(field)" class="eq-unit">{{ unitLabel(field) }}</span>
              <span v-if="field.unitNote" class="eq-unit">{{ field.unitNote }}</span>
            </dd>
          </div>
        </dl>
      </div>
    </details>
  </div>

  <!-- 2. Derived calculation snapshot -->
  <div v-else-if="calcData" class="evidence-excerpt evidence-calc">
    <dl class="calc-grid">
      <div v-for="item in calcData.items" :key="item.label">
        <dt>{{ item.label }}</dt>
        <dd>{{ item.value }}</dd>
      </div>
    </dl>
    <p v-if="calcData.formula" class="calc-formula">
      <span>公式</span><code>{{ calcData.formula }}</code>
    </p>
  </div>

  <!-- 3. Paper text / HTML table excerpt -->
  <div v-else class="evidence-excerpt">
    <template v-for="(part, index) in parts" :key="index">
      <div v-if="part.rows" class="table-scroll" tabindex="0" role="region" aria-label="论文原文表格，可横向滚动">
        <table>
          <tbody>
            <tr v-for="(row, rowIndex) in part.rows" :key="rowIndex">
              <component
                :is="cell.header ? 'th' : 'td'"
                v-for="(cell, cellIndex) in row"
                :key="cellIndex"
                :colspan="cell.colspan"
                :rowspan="cell.rowspan"
                ><EvidenceMath :text="cell.text"
              /></component>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="source-text"><EvidenceMath :text="part.text" /></div>
    </template>
  </div>
</template>

<style scoped>
.evidence-excerpt { min-width: 0; font-size: 13px; line-height: 1.75; color: var(--text-2); }
.source-text { white-space: pre-wrap; overflow-wrap: anywhere; }
.table-scroll {
  max-width: 100%;
  overflow-x: auto;
  margin: 12px 0;
  border: 1px solid var(--line);
  border-radius: var(--radius-xs);
}
table { border-collapse: collapse; width: 100%; text-align: left; background: var(--surface); font-size: 12.5px; }
th, td {
  height: auto;
  padding: 8px 12px;
  border: 1px solid var(--line-soft);
  min-width: 80px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--text);
  vertical-align: top;
}
/* paper tables come as plain <td>; a spanning cell is a section label (e.g. "Dependent Variables") */
th, td[colspan]:not([colspan="1"]) {
  position: static;
  font-weight: 600;
  color: var(--text);
  background: var(--surface-2);
}
:root[data-mode="polarized"] th,
:root[data-mode="polarized"] td[colspan]:not([colspan="1"]) {
  font-family: var(--font-body);
  font-size: 12.5px;
  letter-spacing: 0;
  background: color-mix(in srgb, var(--text) 5%, var(--surface));
}

/* ------------------------------------------------ experiment database snapshot */
.evidence-query { display: grid; gap: 8px; }
.nw { white-space: nowrap; }
.eq-meta {
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 0 6px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-3);
}
.eq-warn {
  color: var(--warn);
}
.eq-table { max-height: 280px; margin: 0; overflow: auto; }
.eq-table th,
.eq-table td {
  min-width: 0;
  white-space: nowrap;
  border-width: 0 0 1px;
  border-color: var(--line-soft);
}
.eq-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  font-family: var(--font-body);
  font-weight: 600;
  font-size: 12px;
  color: var(--text-2);
  background: var(--surface);
  border-bottom-color: var(--line);
}
:root[data-mode="polarized"] .eq-table th {
  background: var(--surface);
}
.eq-table th small {
  margin-left: 2px;
  font-family: var(--font-body);
  font-size: 11px;
  font-weight: 400;
  color: var(--text-3);
}
.eq-table td.numeric { text-align: right; font-family: var(--font-mono); }
.eq-caveat {
  margin: 0;
  font-size: 12px;
  color: var(--warn);
}
.eq-tech summary {
  width: fit-content;
  cursor: pointer;
  font-size: 12px;
  color: var(--text-3);
  border-radius: var(--radius-xs);
}
.eq-tech summary:hover { color: var(--text); }
.eq-tech-body {
  margin-top: 8px;
  display: grid;
  gap: 8px;
}
.eq-tech-views {
  margin: 0;
  font-size: 12px;
  color: var(--text-2);
}
.eq-tech-views code {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text);
}
.eq-sql {
  margin: 0;
  padding: 10px 12px;
  border-radius: var(--radius-xs);
  background: var(--surface-2);
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
:root[data-mode="polarized"] .eq-sql {
  background: color-mix(in srgb, var(--bg) 60%, transparent);
  border: 1px solid var(--line-soft);
}
.eq-fields { display: grid; gap: 5px; margin: 0; }
.eq-fields > div {
  display: grid;
  grid-template-columns: minmax(96px, auto) minmax(0, 1fr);
  gap: 2px 12px;
  padding: 6px 10px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--text) 3%, transparent);
}
.eq-fields dt {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--k-ink, var(--text));
  overflow-wrap: anywhere;
}
.eq-fields dd { margin: 0; font-size: 12px; line-height: 1.55; color: var(--text-2); }
.eq-unit { display: inline-block; margin-left: 8px; font-size: 11px; color: var(--text-3); }

/* ------------------------------------------------ calculation snapshot */
.evidence-calc {
  display: grid;
  gap: 8px;
}
.calc-grid {
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.calc-grid > div {
  display: flex;
  align-items: baseline;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--text) 3.5%, transparent);
}
.calc-grid dt {
  font-size: 11.5px;
  color: var(--text-3);
}
.calc-grid dd {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text);
}
.calc-formula {
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-3);
}
.calc-formula code {
  font-family: var(--font-mono);
  font-size: 11.5px;
  padding: 2px 7px;
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text);
}

@media (max-width: 720px) {
  .eq-fields > div { grid-template-columns: minmax(0, 1fr); }
}
</style>
