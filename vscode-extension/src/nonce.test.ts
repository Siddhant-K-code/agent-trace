import * as assert from "node:assert/strict";
import crypto from "node:crypto";
import { mock, test } from "node:test";
import { makeNonce } from "./nonce";

test("makeNonce hex-encodes 16 bytes from crypto.randomBytes", (t) => {
  t.after(() => mock.restoreAll());
  const bytes = Buffer.from(Array.from({ length: 16 }, (_, i) => i * 17));
  const randomBytes = mock.method(crypto, "randomBytes", () => bytes);

  assert.equal(makeNonce(), "00112233445566778899aabbccddeeff");
  assert.equal(makeNonce(), "00112233445566778899aabbccddeeff");

  assert.equal(randomBytes.mock.callCount(), 2);
  for (const call of randomBytes.mock.calls) {
    assert.deepEqual(call.arguments, [16]);
  }
});

test("makeNonce returns a fresh 32-character hex value on each call", () => {
  const first = makeNonce();
  const second = makeNonce();
  assert.match(first, /^[0-9a-f]{32}$/);
  assert.match(second, /^[0-9a-f]{32}$/);
  assert.notEqual(first, second);
});
