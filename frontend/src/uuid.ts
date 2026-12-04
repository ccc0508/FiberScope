export type UuidCrypto = {
  randomUUID?: () => string;
  getRandomValues?: <T extends ArrayBufferView>(array: T) => T;
};

function formatUuidV4(bytes: Uint8Array): string {
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  let hex = "";
  for (let i = 0; i < 16; i++) {
    hex += bytes[i]!.toString(16).padStart(2, "0");
  }
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/**
 * Generate an RFC 4122 v4 UUID safely across both secure (HTTPS/localhost) and
 * non-secure (plain HTTP) browser contexts.
 */
export function createUuid(
  cryptoSource: UuidCrypto | null | undefined = globalThis.crypto,
  random: () => number = Math.random,
): string {
  if (typeof cryptoSource?.randomUUID === "function") {
    try {
      return cryptoSource.randomUUID();
    } catch {
      // Fall through when randomUUID is blocked in a restricted context.
    }
  }

  const bytes = new Uint8Array(16);
  if (typeof cryptoSource?.getRandomValues === "function") {
    try {
      cryptoSource.getRandomValues(bytes);
      return formatUuidV4(bytes);
    } catch {
      // Fall through to Math.random if CSPRNG is unavailable.
    }
  }

  for (let i = 0; i < 16; i++) {
    bytes[i] = Math.floor(random() * 256) & 0xff;
  }
  return formatUuidV4(bytes);
}
