<script setup lang="ts">
import type { AnswerPart } from "../../answerMarkdown";

defineProps<{
  parts: AnswerPart[];
  hasCitation: (token: string) => boolean;
}>();

const emit = defineEmits<{
  focus: [token: string];
}>();
</script>

<template>
  <template v-for="(part, j) in parts" :key="j"
    ><span v-if="part.cite && hasCitation(part.text)" class="nw"
      ><button
        type="button"
        class="lit-ref"
        :aria-label="`查看引用 ${part.text}`"
        @click="emit('focus', part.text)"
      ><span class="lit-ref-br">[</span>{{ part.text.slice(1, -1) }}<span class="lit-ref-br">]</span></button
      ><component :is="part.strong ? 'strong' : part.em ? 'em' : 'span'" v-if="part.after">{{ part.after }}</component></span
    ><code v-else-if="part.code">{{ part.text }}</code
    ><strong v-else-if="part.strong" :class="{ italic: part.em }">{{ part.text }}{{ part.after }}</strong
    ><em v-else-if="part.em">{{ part.text }}{{ part.after }}</em
    ><template v-else>{{ part.text }}{{ part.after }}</template></template
  >
</template>

<style scoped>
.nw {
  white-space: nowrap;
}
strong {
  font-weight: 700;
  color: var(--text);
}
em, .italic {
  font-style: italic;
}
code {
  font-family: var(--font-mono);
  font-size: 0.84em;
  padding: 1px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text);
  overflow-wrap: anywhere;
}
:root[data-mode="polarized"] code {
  background: color-mix(in srgb, var(--text) 8%, transparent);
}
:root[data-mode="garden"] code {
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
</style>
