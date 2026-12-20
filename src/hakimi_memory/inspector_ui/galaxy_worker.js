/**
 * Hakimi Memory — Off-Main-Thread Semantic Galaxy Layout Web Worker.
 *
 * Pure ES-module worker (loaded via `new Worker(new URL("./galaxy_worker.js", import.meta.url), { type: "module" })`).
 * Satisfies strict CSP `worker-src 'self'` with zero DOM dependencies and transfers
 * the packed `Float32Array` coordinate buffer zero-copy back to the main thread.
 */

import { computeGalaxyLayoutSnapshot } from "./galaxy_worker_client.js";

if (typeof self !== "undefined") {
  self.onmessage = (ev) => {
    const data = ev?.data || {};
    const reqId = data.reqId;
    try {
      const snapshot = computeGalaxyLayoutSnapshot(data.params || {});
      const transfer =
        snapshot?.coords?.buffer instanceof ArrayBuffer ? [snapshot.coords.buffer] : [];
      self.postMessage({ reqId, ok: true, snapshot }, transfer);
    } catch (err) {
      self.postMessage({
        reqId,
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  };
}
