import { createApp, nextTick, watch } from "vue";
import {
  createRouter,
  createWebHistory,
  type LocationQuery,
  type RouterScrollBehavior,
} from "vue-router";
import App from "./App.vue";
import { isMode, mode, setMode } from "./mode";
// Fonts are bundled (@fontsource, no CDN) and split by unicode-range: a face is only
// downloaded when text is rendered in it. The shared body faces load with the app; each
// mode's display / mono faces load on demand (src/fonts/*.ts), which keeps the CJK
// @font-face tables of the other mode out of the render-blocking stylesheet.
import "@fontsource/noto-sans-sc/400.css";
import "@fontsource/noto-sans-sc/500.css";
import "@fontsource/noto-sans-sc/700.css";
import "./style.css";
import "./styles/polarized.css";
import "./styles/garden.css";

/*
 * Scroll on navigation:
 *  - back / forward (and a reload): the saved position, once the page is tall enough to hold
 *    it (pages fill in after their data arrives; give up waiting after ~1.5 s);
 *  - a #hash: that element, clear of the fixed chrome (html scroll-padding-top);
 *  - another path: the top;
 *  - query-only changes (filters, pagination, ?mode=): stay where the reader is.
 * A mode switch is not a navigation: setMode keeps the position itself.
 */
function settledHeight(top: number, isCurrent: () => boolean): Promise<void> {
  return new Promise((resolve) => {
    const deadline = performance.now() + 1500;
    const check = () => {
      const room = document.documentElement.scrollHeight - window.innerHeight;
      if (!isCurrent() || room >= top || performance.now() > deadline) resolve();
      else requestAnimationFrame(check);
    };
    check();
  });
}
const scrollBehavior: RouterScrollBehavior = async (to, from, savedPosition) => {
  const current = router.currentRoute.value;
  if (current.fullPath !== to.fullPath) return false;
  const isCurrent = () => router.currentRoute.value === current;

  if (savedPosition) {
    await settledHeight(savedPosition.top, isCurrent);
    return isCurrent() ? savedPosition : false;
  }
  if (to.hash) {
    if (to.path === "/intro") {
      try {
        const { loadIntro } = await import("./pages/Intro.vue");
        await loadIntro(mode.value);
        await nextTick();
      } catch {
        return false;
      }
      if (!isCurrent()) return false;
    }
    const target = document.getElementById(to.hash.slice(1));
    if (!target) return false;
    const padding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop);
    return { el: target, top: Number.isFinite(padding) ? padding : 0 };
  }
  if (to.path !== from.path) return { top: 0, left: 0 };
  return false;
};

// Pages are code-split: a page is only downloaded when visited, and one failing chunk
// cannot take the others down.
const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  scrollBehavior,
  routes: [
    { path: "/", component: () => import("./pages/Overview.vue") },
    { path: "/beating", component: () => import("./pages/Beating.vue") },
    { path: "/blends", component: () => import("./pages/Blends.vue") },
    { path: "/association", component: () => import("./pages/Association.vue") },
    { path: "/recycled", component: () => import("./pages/Recycled.vue") },
    { path: "/sources", component: () => import("./pages/Sources.vue") },
    { path: "/literature", component: () => import("./pages/Literature.vue") },
    { path: "/evaluation", component: () => import("./pages/Evaluation.vue"), meta: { bare: true, title: "评测工作台" } },
    { path: "/literature/read/:recordId/:reference", component: () => import("./pages/LiteratureReader.vue"), meta: { bare: true, title: "阅读论文原文" } },
    { path: "/literature-data", component: () => import("./pages/LiteratureData.vue") },
    { path: "/prediction", component: () => import("./pages/Prediction.vue") },
    { path: "/glossary", component: () => import("./pages/Glossary.vue") },
    { path: "/intro", component: () => import("./pages/Intro.vue"), meta: { bare: true } },
    // dev-only showcase of the shared building blocks in both modes (dropped from builds)
    ...(import.meta.env.DEV
      ? [{ path: "/__foundation", component: () => import("./dev/FoundationPreview.vue") }]
      : []),
    { path: "/:pathMatch(.*)*", redirect: "/" },
  ],
});

// ?mode=polarized|garden switches (and remembers) the mode, then leaves the URL so the
// page's own query state stays clean.
router.beforeEach((to) => {
  const requested = to.query.mode;
  if (typeof requested !== "string" || !isMode(requested)) return;
  setMode(requested, { animate: false });
  const query: LocationQuery = { ...to.query };
  delete query.mode;
  return { path: to.path, query, hash: to.hash, replace: true };
});

const modeFonts = {
  polarized: () => import("./fonts/polarized"),
  garden: () => import("./fonts/garden"),
};
watch(
  mode,
  (value) => {
    // fonts are decorative here: a failed chunk only means the fallback face is used
    modeFonts[value]().catch(() => undefined);
  },
  { immediate: true },
);

// Prevent clicking or rapid collapse/expand clicks on <summary> from initiating
// browser text selection that spills across the newly expanded <details> body.
document.addEventListener("mousedown", (event) => {
  if (event.button !== 0 || !(event.target instanceof Element)) return;
  if (event.target.closest("summary") && !event.target.closest("input, textarea, select, a, button")) {
    event.preventDefault();
  }
});

const app = createApp(App).use(router);
void router.isReady().finally(() => app.mount("#app"));
