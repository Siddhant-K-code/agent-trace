import * as crypto from "crypto";

/** Return a webview CSP script nonce: 128 bits from the OS random source, as hex. */
export function makeNonce(): string {
  return crypto.randomBytes(16).toString("hex");
}
