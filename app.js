'use strict';

const EXAMPLE = {
  body: 'Transformer 完全依赖注意力机制，不使用循环和卷积 [1]。量子注意力在低资源机器翻译上表现优异 [2]。BERT 使用卷积网络提取局部特征 [3]。',
  references: [
    '[1] Vaswani, A., Shazeer, N., Parmar, N., Uszkoreit, J., Jones, L., Gomez, A. N., Kaiser, L., & Polosukhin, I. (2017). Attention is all you need. Advances in Neural Information Processing Systems, 30.',
    '[2] Quantum-Enhanced Attention for Low-Resource Neural Machine Translation. (2021). Journal of Imaginary AI, 12(3), 45-67.',
    '[3] Devlin, J., Chang, M.-W., Lee, K., & Toutanova, K. (2019). BERT: Pre-training of deep bidirectional transformers for language understanding. In Proceedings of NAACL-HLT 2019 (pp. 4171-4186). https://doi.org/10.18653/v1/N19-1423',
  ].join('\n'),
};

const VERDICT = {
  verified: '已核实', metadata_mismatch: '元数据不符', not_found: '未找到',
  retracted: '已撤稿', manual_review: '需人工核对', error: '核验失败',
};
const CLAIM = {
  supported: '摘要支持', partially_supported: '摘要部分支持', not_supported: '摘要不支持',
  uncertain: '摘要证据不足', not_checked: '摘要未检查',
};
const CLAIM_SCOPE = '启用摘要核验时，每条文献取正文中最先匹配的至多两句，合并判断。';
const BROWSER_SCOPE = '正文留在当前页面。每条文献最多关联正文中最先匹配的两句，可展开摘要人工核对。';
const REFERENCE_PREFIX = /^\s*(?:[\[［【]\p{Nd}{1,6}[\]］】]|[（(]\p{Nd}{1,6}[）)]|\p{Nd}{1,6}[.．、)）](?!\p{Nd}))\s*/u;
const SOURCE = {
  crossref: 'Crossref', openalex: 'OpenAlex', arxiv: 'arXiv', datacite: 'DataCite',
  semantic_scholar: 'Semantic Scholar', acl: 'ACL Anthology', europe_pmc: 'Europe PMC',
  doaj: 'DOAJ', openaire: 'OpenAIRE', ml_anthology: 'ML Anthology',
};
const byId = (id) => document.getElementById(id);
const form = byId('verify-form');
const references = byId('references');
const body = byId('body-text');
const checkClaim = byId('check-claim');
const resultContent = byId('result-content');
const reportGuide = byId('report-guide');
const reportIndex = byId('report-index');
const indexHeading = reportIndex.querySelector('summary');
const indexList = byId('report-index-list');
const readingContext = byId('report-context-content');
const compactReport = window.matchMedia('(max-width: 820px)');
const initialResults = resultContent.firstElementChild.cloneNode(true);
const exportActions = byId('export-actions');
const screenStatus = byId('screen-status');
let report = null;
let reportMode = null;
let submitted = '';
let busy = false;
let failed = false;
let modelEnabled = null;
let processingMode = null;
let readingItems = [];
let readingPosition = -1;
let selectedScrollTop = null;
let readingFrame = 0;

function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function values() {
  const request = {
    references_text: references.value,
    check_claim: checkClaim.checked && Boolean(body.value.trim()),
  };
  if (request.check_claim) request.body_text = body.value;
  return request;
}

function updateReferenceCount(knownCount) {
  const text = references.value.trim();
  const lines = text.split(/\r?\n/).filter(line => line.trim());
  // A wrapped or exported reference may occupy many lines. Only show unambiguous counts while typing.
  let count = knownCount;
  if (count === undefined && (!lines.length || lines.every(line => REFERENCE_PREFIX.test(line)))) {
    count = lines.filter(line => line.replace(REFERENCE_PREFIX, '').trim()).length;
  } else if (count === undefined && lines.length === 1 && !/^[@{\[]/.test(text)) {
    count = 1;
  }
  byId('reference-count').textContent = count === undefined ? '每次最多 20 条'
    : count > 20 ? `${count} 条 · 取前 20 条` : `${count} / 20 条`;
  byId('reference-count').dataset.over = String(count > 20);
}

function sourceName(value) {
  const key = String(value).toLowerCase();
  return Object.hasOwn(SOURCE, key) ? SOURCE[key] : String(value);
}

function modelLabel(enabled, mode) {
  if (mode === 'browser') return '浏览器核验 · 无云端语义模型';
  return enabled ? '语义模型已配置' : '语义模型未配置';
}

function setServiceState(enabled, mode) {
  modelEnabled = enabled;
  processingMode = mode;
  byId('service').dataset.state = 'online';
  byId('service-label').textContent = mode === 'browser' ? '浏览器核验就绪' : '核验服务就绪';
  byId('llm-label').textContent = mode === 'browser' ? '书目与撤稿记录' : modelLabel(enabled, mode);
  updateClaimHint();
}

function updateClaimHint() {
  const lookup = '引文检索信息发往公开学术索引。';
  let hint = '勾选后，已配置的模型服务可接收引文、相关原句和候选摘要。';
  if (processingMode === 'browser') {
    hint = checkClaim.checked
      ? '正文留在当前页面。浏览器定位引用原句，可展开公开摘要人工核对。'
      : '正文留在当前页面。当前关闭原句定位。';
  } else if (!checkClaim.checked) hint = '关闭摘要检查时，正文不会提交。';
  else if (modelEnabled === false) hint = '当前未配置语义模型。可查看公开摘要并人工核对。';
  byId('claim-setting').textContent = lookup + hint;
}

async function checkHealth() {
  const service = byId('service');
  try {
    const response = await window.citationApi.health();
    if (!response.ok) throw new Error();
    const health = await response.json();
    setServiceState(Boolean(health.llm_enabled), health.processing_mode || 'server');
    if (Array.isArray(health.sources) && health.sources.length) {
      byId('source-names').textContent = health.sources.map(sourceName).join(' · ');
    }
  } catch {
    service.dataset.state = 'offline';
    byId('service-label').textContent = '暂时无法连接核验服务';
  }
}

function updateInput() {
  updateReferenceCount();
  byId('example-note').hidden = !references.value.includes('Quantum-Enhanced Attention for Low-Resource Neural Machine Translation');
  updateReportNote();
  updateClaimHint();
  setError('');
}

function loadExample() {
  if (busy) return false;
  const hasDraft = references.value.trim() || body.value.trim();
  const isExample = references.value === EXAMPLE.references && body.value === EXAMPLE.body;
  if (hasDraft && !isExample && !window.confirm('加载示例会替换当前填写的参考文献和正文。继续加载示例？')) return false;
  references.value = EXAMPLE.references;
  body.value = EXAMPLE.body;
  updateInput();
  return true;
}

function updateReportNote() {
  const note = byId('report-dirty');
  if (!note) return;
  let message = '';
  if (busy) message = '正在核验新提交的材料。下方仍是上一次成功的报告，当前可导出。';
  else if (failed) message = '刚才的核验未完成。下方保留上一次成功的报告，当前可导出。';
  else if (submitted !== JSON.stringify(values())) message = '材料已修改。下方报告对应上一次成功提交。';
  note.textContent = message;
  note.hidden = !message;
}

function setError(message, invalid = false) {
  const box = byId('form-error');
  box.textContent = message;
  box.hidden = !message;
  if (invalid) references.setAttribute('aria-invalid', 'true');
  else references.removeAttribute('aria-invalid');
}

function setBusy(value) {
  busy = value;
  resultContent.setAttribute('aria-busy', String(value && !report));
  for (const id of ['load-example', 'clear-button', 'submit-button', 'check-claim']) byId(id).disabled = value;
  references.readOnly = value;
  body.readOnly = value;
  byId('submit-label').textContent = value ? '核验中…' : '开始核验';
  byId('submit-icon').className = value ? 'spinner' : 'search-icon';
  updateReportNote();
}

function messageState(title, message, loading = false) {
  const section = element('div', 'empty-state');
  if (loading) {
    section.append(byId('loading-orbit').content.cloneNode(true));
    const firstFrame = section.querySelector('.loading-lens');
    const movingLens = firstFrame.cloneNode(false);
    movingLens.src = byId('lens-motion-source').href;
    movingLens.decode().then(() => {
      if (firstFrame.isConnected) firstFrame.replaceWith(movingLens);
    }).catch(() => { /* The inline first frame stays visible when the animation is unavailable. */ });
  }
  section.append(element('h3', '', title), element('p', '', message));
  resultContent.replaceChildren(section);
}

async function verify() {
  if (busy) return;
  const request = values();
  if (!references.value.split(/\r?\n/).some(line => line.replace(REFERENCE_PREFIX, '').trim())) {
    setError('请至少提供一条参考文献。', true);
    references.focus();
    return;
  }
  setError('');
  setBusy(true);
  screenStatus.textContent = '正在核验参考文献。';
  if (!report) messageState('正在查询学术索引', '查询完成后会显示逐条核验结果。', true);
  try {
    const response = await window.citationApi.verify(request);
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = typeof data?.detail === 'string' ? data.detail : `核验服务返回错误（HTTP ${response.status}）。`;
      showVerifyError(detail, response.status === 400);
      return;
    }
    if (!Array.isArray(data?.items) || !data.items.length || !data.summary) throw new Error('Invalid report');
    const mode = data.processing_mode || processingMode || 'server';
    renderReport(data, mode);
    updateReferenceCount(data.input_count ?? (data.note ? undefined : data.items.length));
    setServiceState(Boolean(data.llm_enabled), mode);
    submitted = JSON.stringify(request);
    report = data;
    reportMode = mode;
    failed = false;
    exportActions.hidden = false;
    screenStatus.textContent = `核验完成，共处理 ${data.items.length} 条参考文献。`;
    if (compactReport.matches) {
      indexHeading.focus({ preventScroll: true });
      reportIndex.scrollIntoView({ block: 'start' });
    }
  } catch (error) {
    const timeout = error.name === 'TimeoutError' || error.name === 'AbortError';
    showVerifyError(timeout ? '查询超时。可减少条数后重试。' : '暂时无法获取核验报告。请检查网络连接后重试。');
  } finally {
    setBusy(false);
  }
}

function showVerifyError(message, invalid) {
  failed = true;
  setError(message, invalid);
  screenStatus.textContent = report ? '核验未完成。上一次成功的报告仍可导出。' : '核验未完成。';
  if (!report) messageState('核验未完成', '输入内容已保留，可查看材料区的提示后重试。');
}

function statusChip(status, labels) {
  const known = Object.hasOwn(labels, status);
  return element('span', `chip ${known ? status : ''}`, known ? labels[status] : '状态未知');
}

function safeUrl(value) {
  try {
    const url = new URL(value);
    if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) return url;
  } catch {
    // Ignore malformed or relative provider URLs.
  }
  return null;
}

function doiUrl(doi) {
  return typeof doi === 'string' && /^10\.\d{4,9}\//i.test(doi)
    ? `https://doi.org/${doi.split('/').map(encodeURIComponent).join('/')}`
    : '';
}

function urlLink(value, title) {
  const url = safeUrl(value);
  if (!url) return null;
  const link = element('a', '', title || url.hostname);
  link.href = url.href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

function percentage(number) {
  return Number.isFinite(number) ? `${Math.round(number * 100)}%` : '';
}

function summaryCount(data, key) {
  return data.summary[key] ?? (key === 'total' ? data.items.length : data.items.filter((item) => item.verification_status === key).length);
}

function claimStatus(item, enabled) {
  const status = item.claim?.status;
  return enabled && Object.hasOwn(CLAIM, status) ? status : 'not_checked';
}

function reportMetrics(data) {
  let assessed = 0;
  let insufficient = 0;
  let unchecked = 0;
  let attention = 0;
  let review = 0;
  for (const item of data.items) {
    const status = claimStatus(item, data.llm_enabled);
    const flagged = needsClaimReview(status);
    if (status === 'not_checked') unchecked++;
    else if (status === 'uncertain') insufficient++;
    else assessed++;
    if (flagged) attention++;
    if (item.verification_status !== 'verified' || flagged) review++;
  }
  return {
    review,
    main: [['文献总数', summaryCount(data, 'total')], ['需复核', review], ['摘要已判定', assessed]],
    bibliography: Object.entries(VERDICT).map(([key, label]) => `${label} ${summaryCount(data, key)}`),
    coverage: [
      `摘要证据不足 ${insufficient} 条`,
      `摘要未检查 ${unchecked} 条`,
      ...(assessed ? [`摘要需关注 ${attention} 条`] : []),
    ],
  };
}

function verificationTime(value) {
  const date = value && new Date(value);
  if (!date || !Number.isFinite(date.getTime())) return '未记录';
  return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

function renderReportSources(items) {
  const counts = new Map();
  for (const item of items) {
    const names = [item.best_match?.source].flat().filter(Boolean).map(sourceName);
    for (const name of new Set(names)) counts.set(name, (counts.get(name) || 0) + 1);
  }
  const list = byId('report-source-list');
  list.replaceChildren();
  for (const [name, count] of [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))) {
    const row = element('li');
    const track = element('span', 'source-track');
    track.setAttribute('aria-hidden', 'true');
    track.style.setProperty('--coverage', `${100 * count / items.length}%`);
    row.append(element('span', '', name), track, element('span', 'source-count', `${count} 条`));
    list.append(row);
  }
  byId('report-source-note').textContent = `共 ${items.length} 条引文，同一条可由多个索引收录。`;
  byId('report-sources').hidden = !counts.size;
}

function renderReport(data, mode) {
  const stats = reportMetrics(data);
  const overview = element('section', 'report-overview');
  const metrics = element('dl', 'metrics');
  for (const [label, value] of stats.main) {
    const cell = element('div', 'metric');
    cell.append(element('dt', '', label), element('dd', '', value));
    metrics.append(cell);
  }
  const elapsed = Number.isFinite(data.elapsed_ms) ? ` · 耗时 ${(data.elapsed_ms / 1000).toFixed(1)} 秒` : '';
  const dirty = element('p', 'notice report-note');
  dirty.id = 'report-dirty';
  dirty.hidden = true;
  const time = element('time', '', verificationTime(data.checked_at));
  if (data.checked_at) time.dateTime = data.checked_at;
  const provenance = element('p', 'report-meta', `${modelLabel(data.llm_enabled, mode)} · 核验时间 `);
  provenance.append(time, elapsed);
  overview.append(dirty, metrics, element('p', 'report-meta', stats.bibliography.join(' · ')),
    element('p', 'report-meta', stats.coverage.join(' · ')), provenance);
  overview.append(element('p', 'report-meta', mode === 'browser' ? BROWSER_SCOPE : CLAIM_SCOPE));
  if (data.note) overview.append(element('p', 'notice report-note', data.note));
  const list = element('ol', 'item-list');
  list.setAttribute('aria-label', '逐条核验结果');
  const links = [];
  readingItems = [];
  for (const [position, item] of data.items.entries()) {
    const claim = claimStatus(item, data.llm_enabled);
    const row = renderItem(item, claim);
    row.id = `citation-result-${position + 1}`;
    row.tabIndex = -1;
    list.append(row);
    const entry = renderIndexEntry(item, claim, row.id);
    links.push(entry);
    readingItems.push({ item, claim, row, button: entry.firstElementChild });
  }
  resultContent.replaceChildren(overview, list);
  indexList.replaceChildren(...links);
  reportGuide.classList.toggle('short-directory', data.items.length <= 3);
  renderReportSources(data.items);
  indexList.scrollTop = 0;
  byId('report-index-count').textContent = `${data.items.length} 条 · ${stats.review} 条需复核`;
  if (reportIndex.hidden) reportIndex.open = !compactReport.matches;
  reportIndex.hidden = false;
  reportGuide.hidden = false;
  readingPosition = -1;
  selectedScrollTop = null;
  updateReadingPosition();
}

function referenceTitle(item) {
  return item.best_match?.title || item.parsed?.title
    || item.raw.replace(REFERENCE_PREFIX, '').trim() || '参考文献';
}

function needsClaimReview(status) {
  return status === 'partially_supported' || status === 'not_supported';
}

function renderIndexEntry(item, claim, target) {
  const entry = element('li');
  const button = element('button', 'report-index-link');
  button.type = 'button';
  button.setAttribute('aria-controls', target);
  const title = referenceTitle(item);
  const label = element('span', 'report-index-title', title);
  label.title = title;
  const claimNeedsReview = item.verification_status === 'verified' && needsClaimReview(claim);
  const chip = claimNeedsReview ? statusChip(claim, CLAIM) : statusChip(item.verification_status, VERDICT);
  button.append(element('span', 'report-index-number', `[${item.index}]`), label, chip);
  entry.append(button);
  return entry;
}

function renderReadingContext({ item, claim, row }) {
  const match = item.best_match;
  const verdict = item.verification_status;
  const current = element('div', 'report-context-current');
  current.dataset.status = verdict === 'verified' && needsClaimReview(claim) ? claim : verdict;
  const info = element('div');
  const statuses = element('div', 'item-status');
  statuses.append(statusChip(verdict, VERDICT));
  if (needsClaimReview(claim)) statuses.append(statusChip(claim, CLAIM));
  const title = referenceTitle(item);
  const name = element('p', 'report-context-title', title);
  name.title = title;
  info.append(statuses, name);
  current.append(element('span', 'report-context-number', `[${item.index}]`), info);
  readingContext.replaceChildren(current);

  const authors = match?.authors || [];
  const author = authors.length > 1 ? `${authors[0]} 等` : authors[0];
  const sources = [match?.source].flat().filter(Boolean).map(sourceName).join('、');
  const facts = [author, match?.year, sources].filter(Boolean);
  if (facts.length) readingContext.append(element('p', 'report-context-meta', facts.join(' · ')));
  const note = {
    not_found: '公开索引未找到可靠匹配，可用原题名和作者向出版方核对。',
    metadata_mismatch: '对照原始引文与索引记录，核对报告列出的差异。',
    manual_review: '核对原始引文的题名、作者或 DOI，再确认候选记录。',
    retracted: '来源记录标记该文献已撤稿，可查阅撤稿公告。',
    error: '索引核验未完成，可稍后重试或用 DOI 查询。',
  }[verdict];
  if (note) readingContext.append(element('p', 'report-context-note', note));

  const actions = element('div', 'report-context-actions');
  const retractionLink = (match?.retraction_links || []).map((value) => urlLink(value, '查看撤稿记录')).find(Boolean);
  const doi = doiUrl(match?.doi);
  const sourceLinks = match ? [
    [match.url, '打开来源'],
    ...[...(item.source_links || []), ...(match.source_links || [])].map((value) => [value, '打开来源']),
    [doi, '打开 DOI'],
  ] : [];
  const sourceLink = retractionLink || sourceLinks.map(([value, label]) => urlLink(value, label)).find(Boolean);
  if (sourceLink) actions.append(sourceLink);
  if (doi) {
    const copy = element('button', 'text-button', '复制 DOI');
    copy.type = 'button';
    copy.addEventListener('click', () => void copyText(match.doi, copy));
    actions.append(copy);
  }
  const candidates = row.querySelector('.report-context-candidates');
  if (candidates && verdict !== 'verified') {
    const review = element('button', 'text-button', candidates.firstElementChild.textContent);
    review.type = 'button';
    review.addEventListener('click', () => {
      candidates.open = true;
      candidates.firstElementChild.focus({ preventScroll: true });
      candidates.scrollIntoView({ block: 'start' });
      selectedScrollTop = window.scrollY;
    });
    actions.append(review);
  }
  if (actions.childElementCount) readingContext.append(actions);
  if (item.claim?.context) {
    const excerpt = element('div', 'report-context-excerpt');
    excerpt.append(element('span', '', '正文原句'), element('p', '', item.claim.context));
    readingContext.append(excerpt);
  }
}

function revealCurrentIndex() {
  const button = readingItems[readingPosition]?.button;
  if (!button || !reportIndex.open) return;
  const bounds = button.getBoundingClientRect();
  const listBounds = indexList.getBoundingClientRect();
  if (bounds.top < listBounds.top) indexList.scrollTop += bounds.top - listBounds.top - 5;
  else if (bounds.bottom > listBounds.bottom) indexList.scrollTop += bounds.bottom - listBounds.bottom + 5;
}

function setReadingPosition(position) {
  if (position === readingPosition || !readingItems[position]) return;
  readingItems[readingPosition]?.button.removeAttribute('aria-current');
  readingPosition = position;
  const entry = readingItems[position];
  entry.button.setAttribute('aria-current', 'true');
  if (!compactReport.matches) renderReadingContext(entry);
  revealCurrentIndex();
}

function updateReadingPosition() {
  if (!readingItems.length) return;
  const scrollTop = window.scrollY;
  if (selectedScrollTop !== null && Math.abs(scrollTop - selectedScrollTop) <= 1) return;
  selectedScrollTop = null;
  const viewport = document.documentElement.clientHeight;
  const readingLine = Math.min(245, viewport * .27);
  const atBottom = scrollTop > 0 && scrollTop + viewport >= document.documentElement.scrollHeight - 2;
  const position = atBottom ? readingItems.length - 1
    : readingItems.findLastIndex(({ row }) => row.getBoundingClientRect().top <= readingLine);
  setReadingPosition(Math.max(0, position));
}

function scheduleReadingPosition() {
  if (!readingItems.length || readingFrame) return;
  readingFrame = window.requestAnimationFrame(() => {
    readingFrame = 0;
    updateReadingPosition();
  });
}

function renderItem(item, assessedStatus) {
  const row = element('li', 'result-item');
  const status = element('div', 'item-status');
  const claim = item.claim;
  const match = item.best_match;
  status.append(element('span', 'item-index', `[${item.index}]`), statusChip(item.verification_status, VERDICT));
  if (assessedStatus !== 'not_checked') status.append(statusChip(assessedStatus, CLAIM));
  row.append(status);
  if (match) row.append(renderMatch(match, item.source_links));
  else row.append(element('p', 'raw-reference', item.raw));
  if (item.verification_status === 'retracted') row.append(element('p', 'warning', '来源记录标记该文献已撤稿。请查阅来源记录及关联公告。'));
  else if (match?.is_retracted) row.append(element('p', 'warning', '候选记录带有撤稿标记。请核对引用是否指向这篇作品。'));
  if (match?.metadata_issues?.length) {
    const issues = element('ul', 'metadata-issues');
    for (const issue of match.metadata_issues) issues.append(element('li', '', issue));
    row.append(issues);
  }
  if (claim) row.append(renderClaim(claim, assessedStatus, match?.abstract));
  if (item.suggested_reference) row.append(renderSuggestion(item.suggested_reference));
  if (item.note) row.append(element('p', 'notice', item.note));
  if (item.doi_registry_url) {
    const registry = urlLink(item.doi_registry_url, '通过已登记的 DOI 查看原文记录 ↗');
    if (registry) row.append(registry);
  }
  if (['not_found', 'manual_review', 'error'].includes(item.verification_status) && item.parsed?.title) {
    const title = item.parsed.title;
    const links = element('div', 'links');
    links.append(element('span', 'small', '按题名继续查找'));
    const catalogs = [['Google 学术', 'https://scholar.google.com/scholar', 'q'],
      ['Semantic Scholar', 'https://www.semanticscholar.org/search', 'q']];
    if (/\p{Script=Han}/u.test(title)) catalogs.unshift(['百度学术', 'https://xueshu.baidu.com/s', 'wd']);
    for (const [name, path, key] of catalogs) {
      const query = new URL(path);
      query.searchParams.set(key, title);
      links.append(urlLink(query.href, name));
    }
    row.append(links);
  }
  for (const warning of item.source_warnings || item.warnings || []) row.append(element('p', 'warning', warning));
  const alternatives = (item.candidates || []).filter((candidate) => !sameMatch(candidate, match));
  const detailLinks = element('div', 'reference-details');
  if (match) detailLinks.append(details('原始引文', element('p', 'raw-reference', item.raw)));
  if (alternatives.length) {
    const candidates = renderCandidates(alternatives);
    candidates.classList.add('report-context-candidates');
    detailLinks.append(candidates);
  }
  if (item.parsed) detailLinks.append(renderParsed(item.parsed));
  if (match?.abstract && !claim?.context) detailLinks.append(renderAbstract(match.abstract));
  if (detailLinks.childElementCount) row.append(detailLinks);
  return row;
}

function sameMatch(candidate, match) {
  if (!match) return false;
  if (candidate.doi && match.doi) return candidate.doi.toLowerCase() === match.doi.toLowerCase();
  return candidate.title === match.title && candidate.year === match.year && candidate.url === match.url;
}

function renderMatch(match, sourceLinks) {
  const section = element('section', 'match');
  const heading = element('h3', '', match.title || '候选记录');
  const authors = match.authors || [];
  const authorLine = authors.slice(0, 3).join('、') + (authors.length > 3 ? ' 等' : '');
  const fields = [authorLine, match.year, match.venue].filter(Boolean);
  const source = (Array.isArray(match.source) ? match.source : [match.source]).filter(Boolean).map(sourceName).join('、');
  const matchDetails = [source, matchEvidence(match)].filter(Boolean);
  section.append(heading);
  if (fields.length) section.append(element('p', 'metadata', fields.join(' · ')));
  if (matchDetails.length) section.append(element('p', 'metadata', matchDetails.join(' · ')));
  const links = element('div', 'links');
  const seen = new Set();
  function add(value, title) {
    const link = urlLink(value, title);
    if (link && !seen.has(link.href.toLowerCase())) {
      seen.add(link.href.toLowerCase());
      links.append(link);
    }
  }
  add(doiUrl(match.doi), match.doi ? `DOI ${match.doi}` : '');
  add(match.url);
  for (const path of [...(sourceLinks || []), ...(match.source_links || [])]) add(path);
  for (const path of match.retraction_links || []) {
    const url = safeUrl(path);
    if (url) add(path, `撤稿相关记录 · ${url.hostname}`);
  }
  if (links.childElementCount) section.append(links);
  return section;
}

function matchEvidence(match) {
  if (!match) return '';
  const ids = { doi: 'DOI', arxiv: 'arXiv', pmid: 'PMID', pmcid: 'PMCID', acl: 'ACL Anthology 编号' };
  const fields = (match.matched_identifiers || []).map(id => ids[id]).filter(Boolean);
  if (match.exact_title) fields.push('题名');
  if (match.first_author_match === 2) fields.push('第一作者');
  else if (match.first_author_match === 1) fields.push('第一作者姓氏');
  if (match.exact_year) fields.push('年份');
  if (match.venue_match) fields.push('刊会');
  return fields.length ? `${fields.join('、')}一致` : '';
}

function renderClaim(claim, status, abstract) {
  const box = element('div', 'claim-box');
  const confidence = percentage(claim.confidence);
  if (claim.context) box.append(labeledText('正文原句', claim.context));
  if (status === 'not_checked') {
    box.append(element('p', 'small', claim.reason || CLAIM.not_checked));
  } else {
    if (claim.evidence_quote) box.append(labeledText('摘要引文', claim.evidence_quote, 'blockquote'));
    if (claim.reason) box.append(labeledText('判断依据', claim.reason));
    if (claim.missing) box.append(labeledText('待补充', claim.missing));
    if (confidence) box.append(element('p', 'small', `模型置信度 ${confidence}`));
  }
  if (claim.context && abstract) box.append(renderAbstract(abstract));
  return box;
}

function renderAbstract(abstract) {
  return details('查看候选摘要原文', element('p', 'abstract', abstract));
}

function labeledText(label, value, tag = 'p') {
  const line = element(tag);
  line.append(element('span', 'quote-label', `${label}　`), document.createTextNode(value));
  return line;
}

function renderSuggestion(value) {
  const suggestion = element('div', 'suggestion');
  const button = element('button', 'text-button', '复制');
  button.type = 'button';
  button.addEventListener('click', () => copyText(value, button));
  suggestion.append(element('strong', '', '建议参考文献'), button, element('code', '', value));
  return suggestion;
}

function details(label, content) {
  const detail = element('details');
  const box = element('div', 'details-content');
  box.append(content);
  detail.append(element('summary', '', label), box);
  return detail;
}

function renderCandidates(alternatives) {
  const list = element('ul', 'candidate-list');
  for (const option of alternatives) {
    const title = [option.title || '未提供题名', option.year, matchEvidence(option)].filter(Boolean).join(' · ');
    const entry = element('li', '', title);
    const link = urlLink(doiUrl(option.doi) || option.url, option.doi || '查看记录');
    if (link) entry.append(' · ', link);
    list.append(entry);
  }
  return details(`其他候选（${alternatives.length}）`, list);
}

function renderParsed(parsed) {
  const table = element('dl');
  for (const [label, value] of [
    ['题名', parsed.title], ['作者', parsed.authors?.join('、')], ['年份', parsed.year],
    ['期刊或会议', parsed.venue], ['DOI', parsed.doi], ['arXiv ID', parsed.arxiv_id],
    ...[['PMID', parsed.pmid], ['PMCID', parsed.pmcid], ['ACL Anthology', parsed.acl_id]].filter(([, id]) => id),
    ['网址', parsed.url],
  ]) {
    table.append(element('dt', '', label), element('dd', '', value || '—'));
  }
  return details('查看引文解析', table);
}

function markdownText(value) {
  return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/[\\`*_{}\[\]()#+.!|]/g, '\\$&').replace(/\s*\r?\n\s*/g, ' ');
}

function markdownReport(data, mode) {
  const stats = reportMetrics(data);
  const lines = [
    '# 引文核验报告', '',
    `- 核验时间 ${markdownText(data.checked_at || '未记录')}`,
    `- ${modelLabel(data.llm_enabled, mode)}`,
    ...stats.main.map(([label, value]) => `- ${label} ${value}`),
    `- ${stats.bibliography.join(' · ')}`,
    `- ${stats.coverage.join(' · ')}`,
    '',
    mode === 'browser' ? BROWSER_SCOPE : CLAIM_SCOPE,
  ];
  if (data.note) lines.push('', markdownText(data.note));
  function field(label, value) {
    if (value) lines.push(`- **${label}** ${markdownText(value)}`);
  }
  for (const item of data.items) {
    const { claim, best_match: match } = item;
    const status = VERDICT[item.verification_status] || '状态未知';
    lines.push('', `## [${item.index}] ${status}${match?.title ? ` · ${markdownText(match.title)}` : ''}`, '');
    field('原始引文', item.raw);
    field('最佳匹配', [match?.title, match?.year, match?.venue].filter(Boolean).join(' · '));
    if (match?.is_retracted) field('撤稿提示', '索引标记所列候选记录已撤稿。');
    const urls = new Set([doiUrl(match?.doi), match?.url, ...(item.source_links || []), ...(match?.source_links || [])]);
    for (const value of urls) {
      const url = safeUrl(value);
      if (url) lines.push(`- **来源** <${url.href}>`);
    }
    for (const value of match?.retraction_links || []) {
      const url = safeUrl(value);
      if (url) lines.push(`- **撤稿相关记录** <${url.href}>`);
    }
    field('匹配依据', matchEvidence(match));
    for (const issue of match?.metadata_issues || []) field('书目差异', issue);
    field('语义核验', CLAIM[claimStatus(item, data.llm_enabled)]);
    field('正文原句', claim?.context);
    field('摘要引文', claim?.evidence_quote);
    field('判断依据', claim?.reason);
    field('待补充', claim?.missing);
    field('建议引文', item.suggested_reference);
    field('核验说明', item.note);
    if (safeUrl(item.doi_registry_url)) field('DOI 登记链接', item.doi_registry_url);
    for (const warning of item.source_warnings || item.warnings || []) field('来源提示', warning);
  }
  return `${lines.join('\n')}\n`;
}

async function copyText(value, button) {
  const original = button.textContent;
  let copied = false;
  button.disabled = true;
  try {
    await navigator.clipboard.writeText(value);
    copied = true;
  } catch {
    const textarea = element('textarea', 'sr-only');
    textarea.value = value;
    textarea.readOnly = true;
    document.body.append(textarea);
    textarea.select();
    try {
      copied = document.execCommand('copy');
    } catch {
      copied = false;
    } finally {
      textarea.remove();
    }
  }
  screenStatus.textContent = copied ? '已复制。' : '复制失败。';
  button.textContent = copied ? '已复制' : '复制失败';
  window.setTimeout(() => {
    button.textContent = original;
    button.disabled = false;
  }, 1600);
}

form.addEventListener('submit', (event) => {
  event.preventDefault();
  void verify();
});
form.addEventListener('input', updateInput);
byId('load-example').addEventListener('click', loadExample);
byId('clear-button').addEventListener('click', () => {
  form.reset();
  report = null;
  reportMode = null;
  submitted = '';
  failed = false;
  exportActions.hidden = true;
  reportGuide.hidden = true;
  reportIndex.hidden = true;
  indexList.replaceChildren();
  readingContext.replaceChildren();
  readingItems = [];
  readingPosition = -1;
  selectedScrollTop = null;
  resultContent.replaceChildren(initialResults.cloneNode(true));
  screenStatus.textContent = '已清空核验材料和报告。';
  updateInput();
  references.focus();
});
resultContent.addEventListener('click', (event) => {
  if (event.target.closest('#try-example') && loadExample()) void verify();
});
indexList.addEventListener('click', (event) => {
  const button = event.target.closest('.report-index-link');
  const position = readingItems.findIndex((entry) => entry.button === button);
  if (position < 0) return;
  const { row } = readingItems[position];
  if (compactReport.matches) reportIndex.open = false;
  row.focus({ preventScroll: true });
  row.scrollIntoView({ block: 'start' });
  selectedScrollTop = window.scrollY;
  setReadingPosition(position);
});
reportIndex.addEventListener('toggle', revealCurrentIndex);
window.addEventListener('scroll', scheduleReadingPosition, { passive: true });
window.addEventListener('resize', scheduleReadingPosition);
compactReport.addEventListener('change', ({ matches }) => {
  if (reportIndex.hidden) return;
  reportIndex.open = !matches;
  if (!matches && readingItems[readingPosition]) renderReadingContext(readingItems[readingPosition]);
});
byId('copy-report').addEventListener('click', (event) => {
  if (report) void copyText(markdownReport(report, reportMode), event.currentTarget);
});
byId('download-json').addEventListener('click', () => {
  if (!report) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: 'application/json;charset=utf-8' }));
  const link = element('a');
  link.href = url;
  link.download = 'citation-checker-report.json';
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
});

updateInput();
void checkHealth();
