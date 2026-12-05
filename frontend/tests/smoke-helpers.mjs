/**
 * Shared URL helpers for Playwright smoke suites so root (`/`) and subpath
 * (`/fiberscope/`) deployments run through the exact same assertions.
 */

export function normalizeBasePath(raw = process.env.BASE_PATH ?? "/") {
  const trimmed = String(raw ?? "/").trim();
  if (!trimmed || trimmed === "/") return "/";
  const inner = trimmed.replace(/^\/+|\/+$/g, "");
  return inner ? `/${inner}/` : "/";
}

export function normalizeBaseUrl(raw = process.env.SMOKE_BASE_URL ?? "http://127.0.0.1:4173") {
  return String(raw ?? "http://127.0.0.1:4173").trim().replace(/\/+$/, "");
}

/**
 * Safely join origin, deployment base path (`/` or `/fiberscope/`), and an app
 * route (e.g. `/`, `/?mode=polarized`, `/beating`, `/literature/read/r1/1`).
 */
export function routeUrl(
  routePath,
  baseUrl = normalizeBaseUrl(),
  basePath = normalizeBasePath(),
) {
  const origin = normalizeBaseUrl(baseUrl);
  const prefix = normalizeBasePath(basePath);
  const match = /^([^?#]*)(.*)$/.exec(routePath);
  const rawPath = (match?.[1] ?? "").replace(/^\/+/, "");
  const suffix = match?.[2] ?? "";
  return `${origin}${prefix}${rawPath}${suffix}`;
}

/** Return the mounted API prefix (`/api/v1/` or `/fiberscope/api/v1/`). */
export function apiPrefix(basePath = normalizeBasePath()) {
  return `${normalizeBasePath(basePath)}api/v1/`;
}
