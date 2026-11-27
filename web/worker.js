/* global loadPyodide */

const site = new URL("../", self.location.href);
const runtime = new URL("runtime/", site);
const sources = [
  "backend/__init__.py",
  "backend/acl_catalog.py",
  "backend/doi_registry.py",
  "backend/ml_catalog.py",
  "backend/analysis.py",
  "backend/llm.py",
  "backend/sources.py",
  "backend/verify.py",
  "web/browser_engine.py",
];
const packages = ["httpx", "httpcore", "anyio", "certifi", "idna", "sniffio", "h11", "typing-extensions"];
let engine;
let queue = Promise.resolve();

async function initialize() {
  if (typeof loadPyodide !== "function") importScripts(new URL("pyodide.js", runtime).href);
  const pyodide = await loadPyodide({ indexURL: runtime.href });
  await Promise.all([
    pyodide.loadPackage(packages),
    fetch(new URL('rispy-0.10.0-py3-none-any.whl', runtime)).then(async (response) => {
      if (!response.ok) throw new Error(`Unable to load RIS parser: HTTP ${response.status}`);
      pyodide.unpackArchive(await response.arrayBuffer(), 'zip', { extractDir: pyodide.FS.cwd() });
    }),
    Promise.all(sources.map(async (path) => {
      const url = new URL(path, site);
      url.search = self.location.search;
      const response = await fetch(url);
      if (!response.ok) throw new Error(`Unable to load ${path}: HTTP ${response.status}`);
      return [path, new Uint8Array(await response.arrayBuffer())];
    })).then((files) => {
      const cwd = pyodide.FS.cwd();
      pyodide.FS.mkdirTree(`${cwd}/backend`);
      pyodide.FS.mkdirTree(`${cwd}/web`);
      for (const [path, bytes] of files) {
        pyodide.FS.writeFile(`${cwd}/${path}`, bytes);
      }
    }),
  ]);
  return pyodide.runPython("from web.browser_engine import verify_json\nverify_json");
}

async function verify(id, payload) {
  if (!engine) engine = initialize();
  let run;
  try {
    run = await engine;
  } catch (error) {
    console.error("Could not initialize verification", error);
    engine = undefined;
    self.postMessage({ id, error: "未能加载核验引擎，请检查网络连接后重试。" });
    return;
  }
  try {
    const result = await run(JSON.stringify(payload));
    self.postMessage({ id, ...JSON.parse(result) });
  } catch (error) {
    console.error("Verification failed", error);
    self.postMessage({ id, error: "核验时发生错误，请重试。" });
  }
}

self.addEventListener("message", ({ data }) => {
  const { id, payload } = data ?? {};
  if (id == null || !payload || typeof payload !== "object" || Array.isArray(payload)) return;
  queue = queue.then(() => verify(id, payload));
});
