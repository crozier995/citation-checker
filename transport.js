'use strict';

// The static release marks this script at build time. The API server uses the same UI.
(() => {
  const script = document.currentScript;
  const browserMode = script.dataset.engine === 'browser';
  const workerUrl = new URL("web/worker.js?v=313505f84eee", script.src);
  let worker = null;
  let nextId = 0;
  const pending = new Map();
  const json = (value, status = 200) => new Response(JSON.stringify(value), {
    status, headers: { 'Content-Type': 'application/json' },
  });

  function resetWorker(message) {
    worker?.terminate();
    worker = null;
    for (const { resolve, timer } of pending.values()) {
      clearTimeout(timer);
      resolve(json({ detail: message }, 503));
    }
    pending.clear();
  }

  function runInBrowser(payload) {
    if (!worker) {
      worker = new Worker(workerUrl);
      worker.onmessage = ({ data }) => {
        const request = pending.get(data.id);
        if (!request) return;
        clearTimeout(request.timer);
        pending.delete(data.id);
        request.resolve(data.error ? json({ detail: data.error }, 400) : json(data.result));
      };
      worker.onerror = () => resetWorker('核验引擎加载失败，请检查网络连接后重试。');
      worker.onmessageerror = () => resetWorker('浏览器未能读取此份报告，请重试。');
    }
    return new Promise((resolve) => {
      const id = ++nextId;
      const timer = setTimeout(() => resetWorker('引擎加载或索引查询超时，请重试或减少文献条数。'), 120000);
      pending.set(id, { resolve, timer });
      worker.postMessage({ id, payload });
    });
  }

  window.citationApi = {
    health: async () => browserMode
      ? json({ processing_mode: 'browser', ok: true, llm_enabled: false, sources: ['crossref', 'openalex', 'datacite', 'europe_pmc', 'doaj', 'openaire', 'acl', 'ml_anthology'] })
      : fetch('./api/health', { signal: AbortSignal.timeout(5000) }),
    verify: async (payload) => browserMode
      ? runInBrowser(payload)
      : fetch('./api/verify', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload), signal: AbortSignal.timeout(90000),
      }),
  };
})();
