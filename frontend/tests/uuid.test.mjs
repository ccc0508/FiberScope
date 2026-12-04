import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const source = ts.transpile(
  readFileSync(new URL("../src/uuid.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);
const { createUuid } = await import(
  `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`
);

const UUID_V4_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

test("createUuid uses crypto.randomUUID when available and preserves receiver", () => {
  const fixed = "12345678-1234-4123-8123-123456789abc";
  const mockCrypto = {
    tag: "native",
    randomUUID() {
      assert.equal(this.tag, "native");
      return fixed;
    },
  };
  assert.equal(createUuid(mockCrypto), fixed);
});

test("createUuid falls back to crypto.getRandomValues in non-HTTPS contexts", () => {
  const fillWith = (byte) => ({
    tag: "csprng",
    getRandomValues(buf) {
      assert.equal(this.tag, "csprng");
      buf.fill(byte);
      return buf;
    },
  });

  const fromZeros = createUuid(fillWith(0x00));
  assert.match(fromZeros, UUID_V4_RE);
  assert.equal(fromZeros, "00000000-0000-4000-8000-000000000000");

  const fromOnes = createUuid(fillWith(0xff));
  assert.match(fromOnes, UUID_V4_RE);
  assert.equal(fromOnes, "ffffffff-ffff-4fff-bfff-ffffffffffff");
});

test("createUuid falls back when randomUUID throws", () => {
  const mockCrypto = {
    randomUUID() {
      throw new TypeError("not a secure context");
    },
    getRandomValues(buf) {
      for (let i = 0; i < buf.length; i++) buf[i] = i;
      return buf;
    },
  };
  const id = createUuid(mockCrypto);
  assert.match(id, UUID_V4_RE);
  assert.equal(id, "00010203-0405-4607-8809-0a0b0c0d0e0f");
});

test("createUuid falls back to Math.random when Web Crypto is unavailable or throws", () => {
  let step = 0;
  const deterministicRandom = () => ((step++ * 17) % 256) / 256;

  const noCryptoId = createUuid(null, deterministicRandom);
  assert.match(noCryptoId, UUID_V4_RE);

  const brokenCrypto = {
    getRandomValues() {
      throw new Error("quota exceeded");
    },
  };
  const fallbackId = createUuid(brokenCrypto, deterministicRandom);
  assert.match(fallbackId, UUID_V4_RE);
  assert.notEqual(fallbackId, noCryptoId);
});

test("pages use createUuid instead of raw crypto.randomUUID", () => {
  for (const rel of ["../src/pages/Literature.vue", "../src/pages/LiteratureData.vue"]) {
    const content = readFileSync(new URL(rel, import.meta.url), "utf8");
    assert.equal(content.includes("crypto.randomUUID"), false, `${rel} should not call crypto.randomUUID directly`);
    assert.equal(content.includes("createUuid()"), true, `${rel} should call createUuid()`);
  }
});
