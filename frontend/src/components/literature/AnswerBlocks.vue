<script setup lang="ts">
import type { AnswerBlock } from "../../answerMarkdown";
import AnswerInline from "./AnswerInline.vue";

defineProps<{
  blocks: AnswerBlock[];
  hasCitation: (token: string) => boolean;
}>();
const emit = defineEmits<{ focus: [token: string] }>();
const focusCitation = (token: string) => emit("focus", token);
</script>

<template>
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
        <li v-for="(item, li) in block.items" :key="li">
          <AnswerBlocks :blocks="item" :has-citation="hasCitation" @focus="focusCitation" />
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
                :colspan="row.length === 1 ? block.headers.length : 1"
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
        <AnswerBlocks :blocks="block.blocks" :has-citation="hasCitation" @focus="focusCitation" />
      </blockquote>

      <pre v-else-if="block.type === 'code'" class="lit-code-block"><code>{{ block.text }}</code></pre>

      <hr v-else-if="block.type === 'hr'" class="lit-hr" />
    </template>
  </div>
</template>

<style scoped>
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
  min-width: 0;
}
.lit-list li::marker {
  color: var(--accent-ink, var(--accent));
}
.lit-list .lit-body,
.lit-quote .lit-body {
  font-size: inherit;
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
  .lit-body {
    font-size: 14.3px;
    line-height: 1.8;
  }
}
</style>
