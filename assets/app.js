// ign-daily / app.js

// ====== 暗黑模式（全局，所有页面必须在加载时调用） ======
function initDarkMode() {
  localStorage.setItem('theme', 'dark');
  applyTheme('dark');
}
function getThemePreference() {
  return 'dark';
}
function applyTheme(theme) {
  const html = document.documentElement;
  html.classList.add('dark');
}
function toggleTheme() {
  // Compatibility no-op: the product now has one canonical dark theme.
  localStorage.setItem('theme', 'dark');
  applyTheme('dark');
  return 'dark';
}
(function(){ try { initDarkMode(); } catch(_){} })();
window.appTheme = { initDarkMode, getThemePreference, applyTheme, toggleTheme };

// Authentication now uses a same-origin HttpOnly cookie. Purge credentials
// left by older browser builds so JavaScript can no longer read them.
['gh_token', 'gh_token_type', 'github_oauth_client_id', 'ign_api_token', 'ign_api_enabled']
  .forEach(key => localStorage.removeItem(key));

const DICT_CATEGORIES = ['games','movies_tv','companies','people','media','terms'];
const DICT_SOURCES = ['user','ign_cn','bilibili','consensus','ai_guess'];

function normalizeDictCandidate(candidate, defaults = {}) {
  const legacyEnglish = typeof candidate === 'string' ? candidate.trim() : '';
  const item = candidate && typeof candidate === 'object' ? candidate : {};
  const requestedCat = item.cat || item.category || defaults.cat || 'terms';
  const requestedSource = item.source || defaults.source || 'ai_guess';
  return {
    ...defaults,
    ...item,
    en: String(item.en || legacyEnglish || defaults.en || '').trim(),
    cn: String(item.cn || defaults.cn || '').trim(),
    cat: DICT_CATEGORIES.includes(requestedCat) ? requestedCat : 'terms',
    source: DICT_SOURCES.includes(requestedSource) ? requestedSource : 'ai_guess',
  };
}

function normalizeApprovedDictCandidate(candidate) {
  const item = normalizeDictCandidate(candidate);
  if (item.source === 'ai_guess') item.source = 'user';
  return item;
}

window.normalizeDictCandidate = normalizeDictCandidate;
window.normalizeApprovedDictCandidate = normalizeApprovedDictCandidate;

function normalizeChineseQuotes(text) {
  return String(text || '')
    .replace(/「/g, '“').replace(/」/g, '”')
    .replace(/["＂]([^"＂\n]+)["＂]/g, '“$1”')
    .replace(/“[^”]*”/g, quote => quote.replace(/『/g, '‘').replace(/』/g, '’'))
    .replace(/『/g, '“').replace(/』/g, '”');
}

// ---- GitHub API helper (用于写回) ----
const GH = {
  owner: 'ZenoTzz',
  repo: 'ign-daily',
  branch: 'main',
  apiBase: 'https://api.github.com',
  revisions: new Map(),
  canUseServer() {
    // Production also supports an HttpOnly session cookie.
    return typeof ServerAPI !== 'undefined' && ServerAPI.enabledByHost();
  },
  serverPath(path) {
    return String(path || '').split('/').map(encodeURIComponent).join('/');
  },
  authHeader() {
    return '';
  },

  async getFile(path) {
    if (this.canUseServer()) {
      try {
        const data = await ServerAPI.request(`/files/${this.serverPath(path)}`);
        this.revisions.set(path, data.sha || null);
        return {
          sha: data.sha || '',
          content: data.content || ''
        };
      } catch (e) {
        if (e.status === 404) { this.revisions.set(path, null); return null; }
        throw e;
      }
    }
    const url = `${this.apiBase}/repos/${this.owner}/${this.repo}/contents/${path}?ref=${this.branch}&t=${Date.now()}`;
    const headers = {};
    const auth = this.authHeader();
    if (auth) headers.Authorization = auth;
    const res = await fetch(url, { headers, cache: 'no-store' });
    if (res.status === 404) return null;
    if (!res.ok) throw new Error(`GET ${path} failed: ${res.status}`);
    const data = await res.json();
    return {
      sha: data.sha,
      content: decodeURIComponent(escape(atob(data.content)))
    };
  },

  async getRequiredFile(path, label = '文件') {
    const file = await this.getFile(path);
    if (!file || typeof file.content !== 'string' || !file.content.trim()) {
      throw new Error(`${label}不存在或暂时不可读取，请刷新并确认服务器登录状态：${path}`);
    }
    return file;
  },

  async writeDictTerms(terms, message = 'dict: update terms') {
    const normalized = (terms || []).map(item => normalizeApprovedDictCandidate(item)).filter(item => item.en && item.cn);
    if (!normalized.length) throw new Error('没有可保存的有效词条');
    if (this.canUseServer()) {
      for (const item of normalized) {
        await ServerAPI.request('/dict/terms', {
          method: 'POST',
          body: JSON.stringify({ en: item.en, cn: item.cn, category: item.cat, source: item.source, note: item.note || '' })
        });
      }
      return null;
    }
    const fresh = await this.getRequiredFile('data/dict.json', '词库');
    const dict = JSON.parse(fresh.content);
    for (const item of normalized) {
      for (const cat of DICT_CATEGORIES) {
        if (cat !== item.cat && dict[cat]?.[item.en]) delete dict[cat][item.en];
      }
      if (!dict[item.cat]) dict[item.cat] = {};
      dict[item.cat][item.en] = { cn: item.cn, source: item.source };
    }
    dict._meta = dict._meta || {};
    dict._meta.last_updated = new Date().toISOString().slice(0, 10);
    await this.putFile('data/dict.json', JSON.stringify(dict, null, 2), message);
    return dict;
  },

  async putFile(path, content, message, options = {}) {
    if (!this.canUseServer()) throw new Error('请先登录服务器账号后再操作');
    const explicit = Object.prototype.hasOwnProperty.call(options, 'expectedSha');
    if (!explicit && !this.revisions.has(path)) {
      throw new Error('未读取编辑版本，请重新打开内容后保存。草稿已保留。');
    }
    const sha = explicit ? options.expectedSha : this.revisions.get(path);
    const result = await ServerAPI.request(`/files/${this.serverPath(path)}`, {
      method: 'PUT',
      body: JSON.stringify({ content, message, sha, expected_absent: sha === null })
    });
    // Use the submitted snapshot's revision, never fetch a newer version here.
    const digest = result?.sha || Array.from(new Uint8Array(await crypto.subtle.digest('SHA-1', new TextEncoder().encode(content))), b => b.toString(16).padStart(2, '0')).join('');
    this.revisions.set(path, digest);
    return { ...result, sha: digest };
  },

  async deleteFile(path, sha, message) {
    if (this.canUseServer()) {
      return ServerAPI.request(`/files/${this.serverPath(path)}`, {
        method: 'DELETE',
        body: JSON.stringify({ sha, message })
      });
    }
    throw new Error('请先登录服务器账号后再操作');
  },

  async dispatchWorkflow(workflowFile, inputs = {}) {
    if (this.canUseServer()) {
      return ServerAPI.request('/workflows/dispatch', {
        method: 'POST',
        body: JSON.stringify({ workflow: workflowFile, inputs })
      });
    }
    throw new Error('请先登录服务器账号后再操作');
  }
};

// ---- Private server API helper ----
const ServerAPI = {
  base() {
    return localStorage.getItem('ign_api_base') || '/api';
  },
  token() {
    return '';
  },
  enabledByHost() {
    const staticHosts = ['zenotzz.github.io', 'localhost', '127.0.0.1'];
    return !staticHosts.includes(location.hostname);
  },
  async request(path, options = {}) {
    const isRead = ['GET', 'HEAD'].includes(String(options.method || 'GET').toUpperCase());
    const attempts = isRead ? Math.min(3, Math.max(1, Number(options.retryAttempts || 3))) : 1;
    let lastError = null;
    for (let attempt = 0; attempt < attempts; attempt++) {
      const headers = {
        ...(options.headers || {})
      };
      const token = this.token();
      if (token) headers.Authorization = `Bearer ${token}`;
      if (options.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
      try {
        const res = await fetch(`${this.base()}${path}`, {
          ...options,
          headers,
          credentials: 'include',
          cache: 'no-store'
        });
        const text = await res.text();
        let data = null;
        try { data = text ? JSON.parse(text) : null; } catch (_) { data = { detail: text }; }
        if (!res.ok) {
          const detail = res.status === 401 ? '请登录服务器账号后继续' : res.status === 409 ? '内容已在另一处更新，请重新读取并比较后保存；当前草稿已保留。' : data?.detail || data?.message || `${res.status} ${res.statusText}`;
          const err = new Error(detail);
          err.status = res.status;
          err.data = data;
          throw err;
        }
        return data;
      } catch (e) {
        lastError = e;
        if (e?.status || attempt >= attempts - 1) break;
        await new Promise(r => setTimeout(r, 450 + attempt * 650));
      }
    }
    if (lastError && !lastError.status) {
      const error = new Error(isRead ? '服务器连接失败，请检查网络后重试。' : '连接中断，操作结果待确认。请先刷新任务或读取服务器内容，确认后再重试。');
      error.uncertain = !isRead;
      throw error;
    }
    throw lastError;
  },
  async login(username, password) {
    return this.request('/auth/browser/login', {
      method: 'POST',
      body: JSON.stringify({ username, password })
    });
  },
  async me() {
    return this.request('/auth/me');
  },
  async logout() {
    return this.request('/auth/logout', { method: 'POST' });
  },
  async updateAccount(payload) {
    return this.request('/auth/account', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  },
  async articles(date) {
    return this.request(`/articles?date=${encodeURIComponent(date)}`);
  },
  async getJob(jobId) {
    return this.request(`/jobs/${encodeURIComponent(jobId)}`);
  },
  async listJobs(kind = 'translation', limit = 5) {
    return this.request(`/jobs?kind=${encodeURIComponent(kind)}&limit=${encodeURIComponent(limit)}`);
  }
};
window.ServerAPI = ServerAPI;

// ---- News-day helpers ----
function todayBeijingDate() {
  // 新闻日按北京时间 08:00 分界：08:00 后归入下一天的数据目录。
  const now = new Date();
  const utc = now.getTime() + now.getTimezoneOffset() * 60000;
  const beijing = new Date(utc + 8 * 3600 * 1000);
  if (beijing.getHours() >= 8) {
    beijing.setDate(beijing.getDate() + 1);
  }
  const y = beijing.getFullYear();
  const m = String(beijing.getMonth() + 1).padStart(2, '0');
  const d = String(beijing.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function nextTranslationWindowLabel(now = new Date()) {
  const beijing = new Date(now.getTime() + 8 * 3600 * 1000);
  const minutes = beijing.getUTCHours() * 60 + beijing.getUTCMinutes();
  const nextMinutes = (Math.floor(minutes / 120) + 1) * 120;
  const nextDay = nextMinutes >= 1440;
  const hour = Math.floor((nextMinutes % 1440) / 60);
  return `${nextDay ? '明天' : '今天'} ${String(hour).padStart(2, '0')}:00`;
}

function formatTranslatorModel(model) {
  const raw = String(model || '').trim();
  if (!raw) return '';
  const lower = raw.toLowerCase();
  if (lower.includes('gemini-4-neon')) return 'Gemini 4 Neon';
  if (lower.includes('gemini-4-carbon')) return 'Gemini 4 Carbon';
  if (lower.includes('claude-sonnet-5-5')) return 'Claude Sonnet 5.5';
  if (lower.includes('claude-haiku-5-5')) return 'Claude Haiku 5.5';
  if (lower.includes('claude-opus-5-5')) return 'Claude Opus 5.5';
  if (lower.includes('claude')) return raw.replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  if (lower.includes('gpt-6.3-astra')) return 'GPT-6.3 Astra';
  if (lower.includes('gpt-6.2-astra')) return 'GPT-6.2 Astra';
  if (lower.includes('gpt-6.2-sol')) return 'GPT-6.2 Sol';
  if (lower.includes('gpt-6.1-terra')) return 'GPT-6.1 Terra';
  if (lower.includes('gpt-6.1-sol')) return 'GPT-6.1 Sol';
  if (lower.includes('gpt-6-sol')) return 'GPT-6 Sol';
  if (lower.includes('gpt-5.6-terra')) return 'GPT-5.6 Terra';
  if (lower.includes('deepseek-flash')) return 'DeepSeek V4.1 Flash';
  if (lower.includes('deepseek') && lower.includes('v4') && lower.includes('pro')) return 'DeepSeek V4 Pro';
  if (lower.includes('deepseek') && lower.includes('v4') && lower.includes('flash')) return 'DeepSeek V4 Flash';
  if (lower.includes('deepseek')) return raw.replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  if (lower.includes('gemini') && lower.includes('pro')) return 'Gemini Pro';
  if (lower.includes('gemini') && lower.includes('flash')) return 'Gemini Flash';
  return raw;
}
if (typeof window !== 'undefined') {
  window.formatTranslatorModel = formatTranslatorModel;
}

// ---- Main app state (Alpine) ----
function appData() {
  return {
    loading: true,
    error: '',
    data: null,
    currentDate: '',
    availableDates: [],
    availableDateMeta: {},
    datePickerMonth: '',
    showDatePicker: false,
    showMobileMenu: false,
    fabOpen: false,
    selected: [],
    selectedUrls: [],
    initialized: false,
    exportBasket: [],
    copyBtnText: '📋 复制摘要',
    sourceCopyingId: null,
    sourceCopiedId: null,
    imageGalleryOpen: false,
    imageGalleryLoadingId: null,
    imageGalleryArticle: null,
    imageGalleryImages: [],
    filterCat: 'all',
    queueSearch: '',
    queueSort: 'latest',
    showSettings: false,
    apiUsername: localStorage.getItem('ign_api_username') || 'admin',
    apiPassword: '',
    apiUser: '',
    apiStatus: '',
    apiLoggingIn: false,
    accountNewUsername: localStorage.getItem('ign_api_username') || 'admin',
    accountCurrentPassword: '',
    accountNewPassword: '',
    accountConfirmPassword: '',
    accountSaving: false,
    accountStatus: '',
    automationConfig: {
      title_translator: 'api',
      fulltext_translator: 'api',
      nightly_learner: 'codex',
      api_provider: 'openai-compatible',
      api_model: 'gemini-4-neon',
      api_title_preset: 'gemini-4-neon',
      api_title_model: 'gemini-4-neon',
      api_title_base_url: 'https://api.apikey.fan/v1',
      api_title_key_env: 'APIKEY_FAN_GEMINI_KEY',
      api_fulltext_preset: 'gemini-4-neon',
      api_fulltext_model: 'gemini-4-neon',
      api_fulltext_base_url: 'https://api.apikey.fan/v1',
      api_fulltext_key_env: 'APIKEY_FAN_GEMINI_KEY',
      api_nightly_preset: 'deepseek-flash',
      api_nightly_model: 'deepseek-flash',
      api_nightly_base_url: 'https://api.apikey.fan/v1',
      api_nightly_key_env: 'APIKEY_FAN_DEEPSEEK_KEY',
      api_title_thinking: 'medium',
      api_fulltext_thinking: 'medium',
      api_nightly_thinking: 'disabled',
      api_compare_thinking: 'disabled',
      api_base_url: 'https://api.apikey.fan/v1',
      api_fulltext_batch: 'all',
      api_fulltext_concurrency: 3,
      compare_models: ['deepseek-v4-pro', 'deepseek-flash'],
      api_models: [
        {
          id: 'gemini-4-neon',
          label: 'Gemini 4 Neon（特价 1x · 主力旗舰）',
          model: 'gemini-4-neon',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_GEMINI_KEY',
          default_thinking: 'medium',
          input_cache_hit_usd_per_million: 0.0211,
          input_cache_miss_usd_per_million: 0.4225,
          output_usd_per_million: 2.1127
        },
        {
          id: 'gemini-4-carbon',
          label: 'Gemini 4 Carbon（特价 1x · 高速轻量）',
          model: 'gemini-4-carbon',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_GEMINI_KEY',
          default_thinking: 'low',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'claude-sonnet-5-5',
          label: 'Claude Sonnet 5.5（外接 2.5x · 文风自然）',
          model: 'claude-sonnet-5-5',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'anthropic',
          api_key_env: 'APIKEY_FAN_CLAUDE_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.0704,
          input_cache_miss_usd_per_million: 0.7042,
          output_usd_per_million: 3.5211
        },
        {
          id: 'claude-haiku-5-5',
          label: 'Claude Haiku 5.5（外接 2.5x · 极速便宜）',
          model: 'claude-haiku-5-5',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'anthropic',
          api_key_env: 'APIKEY_FAN_CLAUDE_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'gpt-6.3-astra',
          label: 'GPT-6.3 Astra（Codex Lite 0.5x · 高缓存）',
          model: 'gpt-6.3-astra',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_OPENAI_KEY',
          default_thinking: 'low',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'gpt-6.1-terra',
          label: 'GPT-6.1 Terra（Codex Lite 0.5x · 稳定经典）',
          model: 'gpt-6.1-terra',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_OPENAI_KEY',
          default_thinking: 'medium',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'deepseek-v4-pro',
          label: 'DeepSeek V4 Pro（大厂直供 0.5x · 高性价比）',
          model: 'deepseek-v4-pro',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_DEEPSEEK_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.0211,
          input_cache_miss_usd_per_million: 0.6338,
          output_usd_per_million: 1.9014
        },
        {
          id: 'deepseek-flash',
          label: 'DeepSeek V4.1 Flash（大厂直供 0.5x · 极速便宜）',
          model: 'deepseek-flash',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_DEEPSEEK_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.007,
          input_cache_miss_usd_per_million: 0.0704,
          output_usd_per_million: 0.2817
        }
      ]
    },
    modelKeySlots: [],
    modelReadyMap: {},
    modelTesting: false,
    modelTestOk: null,
    modelTestMessage: '',
    quickModelPreset: 'gemini-4-neon',
    quickModelThinking: 'medium',
    savedQuickModelPreset: 'gemini-4-neon',
    savedQuickModelThinking: 'medium',
    automationSaving: false,
    automationTriggering: false,
    comparisonTriggeringId: null,
    rssTriggering: false,
    automationExpanded: false,
    filteredRss: [],
    showFilteredPanel: false,
    filteredRestoringUrl: '',
    translationFailures: {},
    activeJobId: localStorage.getItem('ign_active_job_id') || '',
    activeJob: null,
    activeJobs: [],
    jobPollingTimer: null,
    translationSubmitting: false,
    toast: '',

    // 全局待确认词库
    globalPending: [],
    showPendingPanel: false,
    pendingQueue: [],
    pendingProcessing: false,

    // 全局搜索
    showGlobalSearch: false,
    searchQuery: '',
    searchResults: [],
    searchLoading: false,
    searchTimer: null,
    searchCache: null,  // 历史文章总表，加载一次

    // 润色过的文章 ID 集合
    polishedIds: new Set(),
    usageSummary: {
      loaded: false,
      costCny: 0,
      tokens: 0,
      cacheHitRate: null
    },
    learningRules: [],

    async init() {
      this.loadExportBasket();
      const loadingGuard = setTimeout(() => {
        if (this.loading) {
          this.error = this.error || '加载超时，请点刷新重试；如果刚切换过网络/VPN，请再刷新一次。';
          this.loading = false;
        }
      }, 15000);
      // Register once; refreshData reuses init without accumulating handlers.
      if (!this.initialized) {
      this.initialized = true;
      window.addEventListener('pagehide', () => this.saveState());
      window.addEventListener('beforeunload', (e) => {
        if (this.pendingProcessing || this.pendingQueue.length > 0) {
          e.preventDefault();
          e.returnValue = '后台还有未保存的词库修改，确定要离开吗？';
          return e.returnValue;
        }
      });
      }
      try {
        this.error = '';
        await this.checkServerSession();
        await this.restoreActiveJob();
        await this.loadAutomationConfig();
        // Loading and refreshing the workbench are read-only.
        const requestedDate = new URLSearchParams(location.search).get('date');
        let date = requestedDate || todayBeijingDate();
        // 加载可用日期列表
        try {
          const ilRes = await fetch('data/index-list.json?t=' + Date.now(), { cache: 'no-store' });
          if (ilRes.ok) {
            const il = await ilRes.json();
            const rows = Array.isArray(il) ? il : (il.dates || []).map(date => ({ date }));
            this.availableDates = rows.map(x => x.date || x).filter(Boolean).sort().reverse();
            this.availableDateMeta = {};
            rows.forEach(x => {
              const d = x.date || x;
              if (d) this.availableDateMeta[d] = x;
            });
            if (!requestedDate && this.availableDates.length && !this.availableDates.includes(date)) {
              date = this.availableDates[0];
            }
          }
        } catch (_) {}
        this.currentDate = date;
        this.datePickerMonth = date.slice(0, 7);
        let apiData = null;
        if (this.shouldUseServerApi()) {
          try {
            apiData = await ServerAPI.articles(date);
          } catch (e) {
            if (e.status === 401) localStorage.removeItem('ign_api_token');
            else throw e;
          }
        }
        if (apiData) {
          this.data = apiData;
        } else {
          const res = await fetch(`data/${date}/index.json?t=${Date.now()}`, { cache: 'no-store' });
          if (!res.ok) {
            // 找不到今日，回退尝试最近一天
            this.error = `${date} 暂无新闻数据。请稍后刷新，或选择其他新闻日。`;
            this.loading = false;
            return;
          }
          this.data = await res.json();
        }
        // 按发布时间从新到旧排序
        if (this.data && this.data.articles) {
          this.data.articles.sort((a, b) => (b.publish_time_cn || b.pub_date || b.pubDate_cst || '').localeCompare(a.publish_time_cn || a.pub_date || a.pubDate_cst || ''));
        }
        await this.loadFilteredRss(date);

        // 同步 requests.json：把已请求但还没翻译/复核的标记为 requested
        try {
          const reqRes = await fetch(`data/${date}/requests.json?t=${Date.now()}`, { cache: 'no-store' });
          if (reqRes.ok) {
            const reqData = await reqRes.json();
            const requested = new Set(reqData.requested_ids || []);
            const requestedUrls = new Set((reqData.requested_articles || []).map(x => x.url).filter(Boolean));
            for (const a of this.data.articles) {
              if ((requestedUrls.has(a.url) || (!requestedUrls.size && requested.has(a.id))) && !['done', 'needs_review'].includes(a.translation_status)) {
                a.translation_status = 'requested';
              }
            }
          }
        } catch (_) { /* 没有 requests.json 是正常的 */ }

        // 同步 API 质检失败记录：显示为“需复核”，避免用户只看到“翻译中”
        this.translationFailures = {};
        try {
          const failRes = await fetch(`data/${date}/translation_failures.json?t=${Date.now()}`, { cache: 'no-store' });
          if (failRes.ok) {
            const failData = await failRes.json();
            this.translationFailures = failData.items || {};
            for (const a of this.data.articles) {
              const f = this.translationFailures[String(a.id)];
              if (f && a.translation_status !== 'done') {
                a.translation_status = 'needs_review';
                a.translation_error = f.reason || a.translation_error || 'API 质检未通过';
                a.translation_path = f.translation_path || a.translation_path;
                a.review_missing_draft = !a.translation_path;
                if (f.model) a.translator_model = f.model;
              }
            }
          }
        } catch (_) { /* 没有失败记录是正常的 */ }

        // 加载润色索引
        this.polishedIds = new Set();
        try {
          const polRes = await fetch(`data/${date}/polished/_index.json?t=${Date.now()}`, { cache: 'no-store' });
          if (polRes.ok) {
            const polIdx = await polRes.json();
            this.polishedIds = new Set(Object.keys(polIdx).map(k => parseInt(k)));
          }
        } catch (_) { /* 没有润色索引是正常的 */ }

        await this.loadHomeInsights(date);

        this.loading = false;

        // 恢复之前的筛选/滚动状态
        this.restoreState();

        // 加载全局待确认词库
        this.loadGlobalPending();
      } catch (e) {
        console.error(e);
        this.error = '加载失败：' + e.message;
        this.loading = false;
      } finally {
        clearTimeout(loadingGuard);
      }
    },

    async loadHomeInsights(date) {
      const cacheBust = Date.now();
      this.usageSummary = { loaded: false, costCny: 0, tokens: 0, cacheHitRate: null };
      this.learningRules = [];

      const [usageResult, ratesResult, learningResult] = await Promise.allSettled([
        GH.getFile(`data/usage/deepseek/${date}.json`).then(file => file?.content ? JSON.parse(file.content) : null),
        fetch(`exchange_rates.json?t=${cacheBust}`, { cache: 'no-store' }),
        GH.getFile('data/learning/weekly/latest.json').then(file => file?.content ? JSON.parse(file.content) : null)
      ]);

      let usdToCny = 0;
      if (ratesResult.status === 'fulfilled' && ratesResult.value.ok) {
        try {
          const rates = await ratesResult.value.json();
          usdToCny = Number(rates?.rates_to_cny?.USD || 0);
        } catch (_) {}
      }

      if (usageResult.status === 'fulfilled' && usageResult.value) {
        try {
          const usage = usageResult.value;
          const records = Array.isArray(usage?.records) ? usage.records : [];
          const totals = records.reduce((sum, record) => {
            sum.costUsd += Number(record.estimated_cost_usd || 0);
            sum.tokens += Number(record.total_tokens_including_reasoning || record.total_tokens || 0);
            sum.hit += Number(record.prompt_cache_hit_tokens || 0);
            sum.miss += Number(record.prompt_cache_miss_tokens || 0);
            return sum;
          }, { costUsd: 0, tokens: 0, hit: 0, miss: 0 });
          const cacheTotal = totals.hit + totals.miss;
          this.usageSummary = {
            loaded: true,
            costCny: totals.costUsd * usdToCny,
            tokens: totals.tokens,
            cacheHitRate: cacheTotal ? Math.round((totals.hit / cacheTotal) * 100) : null
          };
        } catch (_) {}
      }

      if (learningResult.status === 'fulfilled' && learningResult.value) {
        try {
          const weekly = learningResult.value;
          const confirmedStatuses = new Set(['confirmed', 'adopted', 'accepted']);
          this.learningRules = (Array.isArray(weekly?.candidates) ? weekly.candidates : [])
            .filter(rule => confirmedStatuses.has(String(rule?.status || '').toLowerCase()))
            .sort((a, b) => String(b.last_seen || b.updated_at || '').localeCompare(String(a.last_seen || a.updated_at || '')))
            .slice(0, 3);
        } catch (_) {}
      }
    },


    // ==== 日期导航 ====
    navigateDate(direction) {
      const idx = this.availableDates.indexOf(this.currentDate);
      if (idx < 0) {
        if (this.availableDates.length) window.location.href = `?date=${this.availableDates[0]}`;
        return;
      }
      let newIdx;
      if (direction === 'prev') {
        // 上一天 = 日期列表中当前位置的下一个（因为是倒序）
        newIdx = idx + 1;
      } else {
        newIdx = idx - 1;
      }
      if (newIdx >= 0 && newIdx < this.availableDates.length) {
        window.location.href = `?date=${this.availableDates[newIdx]}`;
      }
    },
    canGoPrev() {
      const idx = this.availableDates.indexOf(this.currentDate);
      return idx >= 0 && idx < this.availableDates.length - 1;
    },
    canGoNext() {
      const idx = this.availableDates.indexOf(this.currentDate);
      return idx > 0;
    },
    goToDate(d) {
      window.location.href = `?date=${d}`;
    },
    datePickerMonthLabel() {
      const [y, m] = String(this.datePickerMonth || this.currentDate.slice(0, 7)).split('-');
      return `${y}年${Number(m)}月`;
    },
    shiftDatePickerMonth(delta) {
      const base = this.datePickerMonth || this.currentDate.slice(0, 7);
      const [y, m] = base.split('-').map(Number);
      const d = new Date(y, m - 1 + delta, 1);
      this.datePickerMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
    },
    dateCalendarCells() {
      const month = this.datePickerMonth || this.currentDate.slice(0, 7);
      const [year, mon] = month.split('-').map(Number);
      const first = new Date(year, mon - 1, 1);
      const days = new Date(year, mon, 0).getDate();
      const leading = (first.getDay() + 6) % 7;
      const cells = [];
      for (let i = 0; i < leading; i++) cells.push({ key: `e-${month}-${i}` });
      const available = new Set(this.availableDates || []);
      for (let day = 1; day <= days; day++) {
        const date = `${year}-${String(mon).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
        const meta = this.availableDateMeta?.[date] || {};
        cells.push({
          key: date,
          date,
          day,
          available: available.has(date),
          total: meta.total || ''
        });
      }
      while (cells.length % 7) cells.push({ key: `t-${month}-${cells.length}` });
      return cells;
    },
    isToday() {
      return this.currentDate === todayBeijingDate();
    },

    async refreshAll() {
      // 使用 location.reload 硬刷，避免状态吐不干净问题
      // 追加 cache-bust 参数并跳到不带 query的纯净 url
      this.saveState();
      const url = new URL(location.href);
      url.searchParams.set('_t', Date.now());
      location.href = url.toString();
    },

    saveState() {
      try {
        sessionStorage.setItem(`ign_index_state_${this.data?.date}`, JSON.stringify({
          filterCat: this.filterCat,
          queueSearch: this.queueSearch,
          queueSort: this.queueSort,
          selectedUrls: this.selectedUrls,
          scrollY: window.scrollY,
          date: this.data?.date,
          ts: Date.now()
        }));
      } catch (_) {}
    },

    restoreState() {
      try {
        const raw = sessionStorage.getItem(`ign_index_state_${this.data?.date}`);
        if (!raw) return;
        const s = JSON.parse(raw);
        // 超过一天过期
        if (Date.now() - s.ts > 24 * 3600 * 1000) return;
        if (s.date !== this.data?.date) return;
        if (s.filterCat) this.filterCat = s.filterCat;
        this.queueSearch = s.queueSearch || '';
        this.queueSort = s.queueSort || 'latest';
        this.selectedUrls = Array.isArray(s.selectedUrls) ? s.selectedUrls : [];
        this.reconcileSelection();
        // 等 DOM 渲染完再滚到原位置
        this.$nextTick(() => {
          setTimeout(() => {
            window.scrollTo({ top: s.scrollY, behavior: 'instant' });
          }, 50);
        });
      } catch (_) {}
    },

    get categories() {
      if (!this.data) return [];
      const counts = { all: this.data.articles.length };
      for (const a of this.data.articles) {
        counts[a.category] = (counts[a.category] || 0) + 1;
      }
      const order = ['游戏新闻','评测评分','影视资讯','人物新闻','行业动态','科技新闻','盘点推荐'];
      const list = [{ key: 'all', label: '全部', count: counts.all }];
      for (const c of order) {
        if (counts[c]) list.push({ key: c, label: c, count: counts[c] });
      }
      return list;
    },

    get titleReadyCount() {
      return (this.data?.articles || []).filter(a => a.cn_title?.trim() && a.summary?.trim()).length;
    },

    get allArticleCount() {
      return this.data?.articles?.length || 0;
    },

    get pendingSelectionCount() {
      if (!this.data) return 0;
      return this.data.articles.filter(a => !['done', 'requested', 'needs_review'].includes(a.translation_status)).length;
    },

    get todayCostDisplay() {
      return this.usageSummary.loaded ? `¥${this.usageSummary.costCny.toFixed(2)}` : (this.apiUser ? '暂无可用数据' : '登录后查看');
    },

    get todayTokensDisplay() {
      if (!this.usageSummary.loaded) return '—';
      const tokens = Number(this.usageSummary.tokens || 0);
      if (tokens >= 1000) return `${Math.round(tokens / 1000)}K`;
      return String(tokens);
    },

    get todayCacheHitDisplay() {
      return this.usageSummary.cacheHitRate === null
        ? '—'
        : `${this.usageSummary.cacheHitRate}%`;
    },

    get filteredArticles() {
      if (!this.data) return [];
      let articles = this.data.articles;
      if (this.filterCat === '__pending__') {
        articles = articles.filter(a => !['done', 'requested', 'needs_review'].includes(a.translation_status));
      } else if (this.filterCat === '__requested__') {
        articles = articles.filter(a => a.translation_status === 'requested');
      } else if (this.filterCat === '__review__') {
        articles = articles.filter(a => a.translation_status === 'needs_review');
      } else if (this.filterCat === '__translated__') {
        articles = articles.filter(a => a.translation_status === 'done');
      } else if (this.filterCat === '__polished__') {
        articles = articles.filter(a => this.polishedIds.has(a.id));
      } else if (this.filterCat !== 'all') {
        articles = articles.filter(a => a.category === this.filterCat);
      }

      const query = String(this.queueSearch || '').trim().toLowerCase();
      if (query) {
        articles = articles.filter(a => [a.cn_title, a.en_title, a.summary, a.category, a.id]
          .some(value => String(value || '').toLowerCase().includes(query)));
      }

      const result = [...articles];
      if (this.queueSort === 'oldest') {
        result.sort((a, b) => this.articlePublishTime(a).localeCompare(this.articlePublishTime(b)));
      } else if (this.queueSort === 'id') {
        result.sort((a, b) => Number(a.id || 0) - Number(b.id || 0));
      } else {
        result.sort((a, b) => this.articlePublishTime(b).localeCompare(this.articlePublishTime(a)));
      }
      return result;
    },

    articlePublishTime(article) {
      return String(article?.publish_time_cn || article?.pub_date || article?.pubDate_cst || '');
    },

    reconcileSelection() {
      const byUrl = new Map((this.data?.articles || []).map(a => [a.url, a]));
      this.selectedUrls = this.selectedUrls.filter(url => byUrl.has(url));
      this.selected = this.selectedUrls.map(url => Number(byUrl.get(url).id));
    },

    clearArticleSelection() {
      this.selectedUrls = [];
      this.reconcileSelection();
      this.saveState();
    },

    toggleArticleSelection(article) {
      if (!article?.url) return;
      this.selectedUrls = this.selectedUrls.includes(article.url)
        ? this.selectedUrls.filter(url => url !== article.url)
        : [...this.selectedUrls, article.url];
      this.reconcileSelection();
      this.saveState();
    },

    queuePercent(value, total) {
      const t = Number(total) || 0;
      if (!t) return 0;
      return Math.max(0, Math.min(100, Math.round((Number(value || 0) / t) * 100)));
    },

    get translatedCount() {
      if (!this.data) return 0;
      return this.data.articles.filter(a => a.translation_status === 'done').length;
    },

    getCatIcon(category) {
      const map = {
        '游戏新闻': 'gamepad',
        '评测评分': 'star',
        '影视资讯': 'film',
        '人物新闻': 'sparkle',
        '行业动态': 'briefcase',
        '科技新闻': 'microscope',
        '盘点推荐': 'list'
      };
      return map[category] || 'gamepad';
    },

    getCatColor(catKey) {
      if (catKey === 'all') return 'var(--accent)';
      const map = {
        '游戏新闻': '#e50914',
        '评测评分': '#f59e0b',
        '影视资讯': '#8b5cf6',
        '人物新闻': '#ec4899',
        '行业动态': '#3b82f6',
        '科技新闻': '#06b6d4',
        '盘点推荐': '#22c55e'
      };
      return map[catKey] || '#6b7280';
    },

    get requestedCount() {
      if (!this.data) return 0;
      return this.data.articles.filter(a => a.translation_status === 'requested').length;
    },

    nextTranslationWindow() {
      return '提交即翻，多任务自动排队，可随时离开页面';
    },

    get requestedArticles() {
      if (!this.data) return [];
      return this.data.articles.filter(a => a.translation_status === 'requested');
    },

    get needsReviewCount() {
      if (!this.data) return 0;
      return this.data.articles.filter(a => a.translation_status === 'needs_review').length;
    },

    reviewReason(art) {
      const issueList = this.reviewIssueList(art);
      const raw = art?.translation_error || this.translationFailures?.[String(art?.id)]?.reason || '';
      const cleaned = this.cleanReviewReason(raw);
      if (cleaned) return cleaned;
      if (issueList.length) return issueList[0];
      return 'API 质检未通过，请人工复核';
    },

    reviewIssueList(art) {
      const failure = this.translationFailures?.[String(art?.id)] || {};
      const issues = failure.audit_issues || art?.audit_issues || [];
      if (!Array.isArray(issues)) return [];
      return issues
        .map(issue => {
          if (!issue) return '';
          if (typeof issue === 'string') return issue;
          return issue.detail || issue.message || issue.reason || issue.type || '';
        })
        .map(text => this.cleanReviewReason(text))
        .filter(Boolean)
        .slice(0, 5);
    },

    cleanReviewReason(reason) {
      const text = String(reason || '').trim();
      if (!text) return '';
      const remaining = text.match(/Remaining issues:\s*(.+)$/i);
      if (remaining?.[1]) return remaining[1].trim();
      if (/returned non-zero exit status/i.test(text)) {
        return '后处理校验未通过，需打开复核页查看草稿并修正。';
      }
      return text;
    },

    hasReviewDraft(art) {
      const failurePath = this.translationFailures?.[String(art?.id)]?.translation_path;
      return Boolean(art?.translation_path || failurePath);
    },

    isArticleReadable(art) {
      return Boolean(
        this.polishedIds.has(art?.id) ||
        art?.translation_status === 'done' ||
        (art?.translation_status === 'needs_review' && this.hasReviewDraft(art))
      );
    },

    statusLabel(art) {
      if (this.polishedIds.has(art?.id)) return '已润色';
      if (art?.translation_status === 'done') return '已翻译';
      if (art?.translation_status === 'requested') return this.requestedQueueText();
      if (art?.translation_status === 'needs_review') return '需复核';
      if (art?.comparison_status === 'requested') return '对比中';
      if (art?.comparison_status === 'done') return '已对比';
      return '待选择';
    },

    statusClass(art) {
      if (this.polishedIds.has(art?.id)) return 'status-polished';
      if (art?.translation_status === 'done') return 'status-done';
      if (art?.translation_status === 'requested') return 'status-requested';
      if (art?.translation_status === 'needs_review') return 'status-review';
      if (art?.comparison_status === 'requested') return 'status-requested';
      if (art?.comparison_status === 'done') return 'status-done';
      return 'status-pending';
    },

    preferredModelLabel(art) {
      if (art?.translation_status === 'requested') {
        return this.isApiMode('fulltext_translator')
          ? this.formatTranslatorModel(this.automationConfig.api_fulltext_model || 'gemini-4-neon')
          : `${this.fulltextQueueOwner()} 待处理`;
      }
      if (art?.translation_status === 'done') {
        return this.translatorLabel(art) || '已完成';
      }
      return this.formatTranslatorModel(this.automationConfig.api_title_model || this.automationConfig.api_model || 'gemini-4-neon');
    },

    async retryTranslation(art) {
      if (!art?.id) return;
      this.selectedUrls = [art.url];
      this.reconcileSelection();
      await this.submitRequest();
    },

    get visibleFilteredRss() {
      return (this.filteredRss || []).filter(a => (a.status || 'filtered') !== 'ignored');
    },

    get filteredRssCount() {
      return this.visibleFilteredRss.length;
    },

    async loadFilteredRss(date = this.currentDate) {
      try {
        if (this.apiUser && GH.canUseServer()) {
          const file = await GH.getFile(`data/${date}/filtered_rss.json`);
          this.filteredRss = file?.content ? JSON.parse(file.content) : [];
          return;
        }
        const res = await fetch(`data/${date}/filtered_rss.json?t=${Date.now()}`, { cache: 'no-store' });
        if (!res.ok) {
          this.filteredRss = [];
          return;
        }
        const rows = await res.json();
        this.filteredRss = Array.isArray(rows) ? rows : [];
      } catch (_) {
        this.filteredRss = [];
      }
    },

    async readGithubJson(path, fallback) {
      const file = await GH.getFile(path);
      if (!file) return { value: fallback, sha: null };
      try {
        return { value: JSON.parse(file.content), sha: file.sha };
      } catch (_) {
        return { value: fallback, sha: file.sha };
      }
    },

    buildRestoredArticle(item, nextId) {
      return {
        id: nextId,
        category: '游戏新闻',
        emoji: '🎮',
        en_title: item.title || '',
        cn_title: item.title || '',
        summary: '',
        url: item.url,
        publish_time_cn: item.pubDate_cst || '',
        pub_date: item.pubDate_cst || '',
        cover_image: '',
        translation_status: 'none'
      };
    },

    userErrorMessage(error) {
      const raw = String(error?.message || error || '').trim();
      if (!raw) return '操作失败，请稍后重试';
      if (/<!doctype|<html|nginx/i.test(raw)) {
        return error?.status ? `服务器接口返回 ${error.status}，请稍后重试` : '服务器接口返回异常页面，请稍后重试';
      }
      return raw.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 240) || '操作失败，请稍后重试';
    },

    async restoreFilteredArticle(item) {
      if (!item || !item.url || !this.data?.date) return;
      try {
        this.filteredRestoringUrl = item.url;
        const date = this.data.date;
        const indexPath = `data/${date}/index.json`;
        const filteredPath = `data/${date}/filtered_rss.json`;
        const needPath = `data/${date}/need_titles.json`;

        if (GH.canUseServer()) {
          const restored = await ServerAPI.request('/filtered/restore', {
            method: 'POST',
            body: JSON.stringify({
              date,
              url: item.url,
              trigger_workflow: this.isApiMode('title_translator')
            })
          });
          this.filteredRss = Array.isArray(restored.filtered)
            ? restored.filtered
            : (this.filteredRss || []).filter(a => a.url !== item.url);
          if (restored.index && Array.isArray(restored.index.articles)) {
            this.data = restored.index;
          } else if (restored.article && !this.data.articles.some(a => a.url === restored.article.url)) {
            this.data.articles.push(restored.article);
            this.data.articles.sort((a, b) => (b.publish_time_cn || b.pub_date || '').localeCompare(a.publish_time_cn || a.pub_date || ''));
            this.data.total = this.data.articles.length;
          }
          if (restored.duplicate) {
            this.flash('这篇已经在新闻列表里，已从过滤区移除', 4200);
          } else if (restored.triggered) {
            this.flash('已恢复入库，并已触发 API 标题/摘要翻译', 4500);
          } else {
            this.flash('已恢复入库，OpenClaw 会处理标题/摘要', 4500);
          }
          return;
        }

        const indexRead = await this.readGithubJson(indexPath, { date, articles: [], total: 0 });
        const idx = indexRead.value && Array.isArray(indexRead.value.articles)
          ? indexRead.value
          : { date, articles: [], total: 0 };
        if (idx.articles.some(a => a.url === item.url)) {
          this.flash('这篇已经在新闻列表里');
          this.filteredRss = this.filteredRss.filter(a => a.url !== item.url);
          await GH.putFile(filteredPath, JSON.stringify(this.filteredRss, null, 2) + '\n', `rss filter: remove restored duplicate for ${date}`);
          return;
        }

        const maxId = idx.articles.reduce((m, a) => Math.max(m, Number(a.id) || 0), 0);
        const article = this.buildRestoredArticle(item, maxId + 1);
        idx.articles.push(article);
        idx.articles.sort((a, b) => (b.publish_time_cn || b.pub_date || b.pubDate_cst || '').localeCompare(a.publish_time_cn || a.pub_date || a.pubDate_cst || ''));
        idx.total = idx.articles.length;

        const filteredAll = (this.filteredRss || []).filter(a => a.url !== item.url);
        const needRead = await this.readGithubJson(needPath, []);
        const need = Array.isArray(needRead.value) ? needRead.value : [];
        if (!need.some(q => q.url === item.url)) {
          need.push({
            id: article.id,
            url: article.url,
            en_title: article.en_title,
            pub_date: article.pub_date
          });
        }

        const histRead = await this.readGithubJson('data/index-list.json', []);
        const hist = Array.isArray(histRead.value) ? histRead.value : [];
        const row = hist.find(x => x.date === date);
        if (row) row.total = idx.total;
        else hist.push({ date, total: idx.total, translated: 0, translatedTitles: [] });
        hist.sort((a, b) => String(b.date || '').localeCompare(String(a.date || '')));

        await GH.putFile(indexPath, JSON.stringify(idx, null, 2) + '\n', `rss filter: restore article #${article.id} for ${date}`);
        await GH.putFile(needPath, JSON.stringify(need, null, 2) + '\n', `rss filter: queue restored title #${article.id}`);
        await GH.putFile(filteredPath, JSON.stringify(filteredAll, null, 2) + '\n', `rss filter: remove restored article for ${date}`);
        await GH.putFile('data/index-list.json', JSON.stringify(hist, null, 2) + '\n', `rss filter: update index-list for ${date}`);

        this.filteredRss = filteredAll;
        this.data = idx;
        if (this.isApiMode('title_translator')) {
          await GH.dispatchWorkflow('api-translation.yml', this.apiTranslationInputs());
          this.flash('已恢复入库，并触发 API 标题/摘要翻译', 4500);
        } else {
          this.flash('已恢复入库，OpenClaw 会处理标题/摘要', 4500);
        }
      } catch (e) {
        this.flash('恢复失败：' + this.userErrorMessage(e), 6000);
      } finally {
        this.filteredRestoringUrl = '';
      }
    },

    async ignoreFilteredArticle(item) {
      if (!item || !item.url || !this.data?.date) return;
      try {
        const filteredPath = `data/${this.data.date}/filtered_rss.json`;
        const updated = (this.filteredRss || []).map(a => (
          a.url === item.url ? { ...a, status: 'ignored', ignored_at_cn: new Date().toLocaleString('zh-CN', { hour12: false }) } : a
        ));
        await GH.putFile(filteredPath, JSON.stringify(updated, null, 2) + '\n', `rss filter: ignore article for ${this.data.date}`);
        this.filteredRss = updated;
        this.flash('已忽略，保留期后会自动清理');
      } catch (e) {
        this.flash('忽略失败：' + e.message, 5000);
      }
    },

    async refreshData(options = {}) {
      const silent = Boolean(options?.silent);
      this.saveState();
      this.loading = true;
      await this.init();
      if (!silent) this.flash('🔄 已刷新');
    },

    // ---- 一键复制今日摘要（中文标点 + 去 markdown）----
    shouldUseServerApi() {
      return ServerAPI.enabledByHost();
    },

    async checkServerSession() {
      if (!this.shouldUseServerApi()) return;
      try {
        const data = await ServerAPI.me();
        this.apiUser = data?.user?.username || '';
        if (this.apiUser) this.accountNewUsername = this.apiUser;
        this.apiStatus = this.apiUser ? `已登录：${this.apiUser}` : '';
      } catch (e) {
        this.apiUser = '';
        this.apiStatus = e.status === 401 ? '未登录服务器账号' : `服务器 API 不可用：${e.message}`;
      }
    },

    async loginServerApi() {
      if (!this.apiUsername || !this.apiPassword) {
        this.flash('请输入服务器账号和密码', 3000);
        return;
      }
      this.apiLoggingIn = true;
      this.apiStatus = '登录中...';
      try {
        const data = await ServerAPI.login(this.apiUsername.trim(), this.apiPassword);
        localStorage.removeItem('ign_api_token');
        localStorage.setItem('ign_api_username', this.apiUsername.trim());
        localStorage.setItem('ign_api_enabled', '1');
        this.apiUser = data?.user?.username || this.apiUsername.trim();
        this.accountNewUsername = this.apiUser;
        this.apiPassword = '';
        this.apiStatus = `已登录：${this.apiUser}`;
        this.flash('服务器账号已登录');
        await this.loadAutomationConfig();
        await this.loadHomeInsights(this.data?.date || this.currentDate);
        await this.loadFilteredRss(this.data?.date || this.currentDate);
        window.dispatchEvent(new Event('ign-auth-changed'));
      } catch (e) {
        this.apiStatus = `登录失败：${e.message}`;
        this.flash(this.apiStatus, 5000);
      } finally {
        this.apiLoggingIn = false;
      }
    },

    async logoutServerApi() {
      try {
        await ServerAPI.logout();
      } catch (error) { this.flash(error.message, 5000); return; }
      localStorage.removeItem('ign_api_enabled');
      this.apiUser = '';
      this.accountCurrentPassword = '';
      this.accountNewPassword = '';
      this.accountConfirmPassword = '';
      this.accountStatus = '';
      this.apiStatus = '已退出服务器账号';
      GH.revisions.clear();
      this.usageSummary = { loaded: false, costCny: 0, tokens: 0, cacheHitRate: null };
      this.globalPending = [];
      this.learningRules = [];
      window.dispatchEvent(new Event('ign-auth-changed'));
      this.flash('已退出服务器账号');
    },

    async updateServerAccount() {
      const newUsername = String(this.accountNewUsername || '').trim();
      const currentPassword = String(this.accountCurrentPassword || '');
      const newPassword = String(this.accountNewPassword || '');
      const confirmPassword = String(this.accountConfirmPassword || '');
      if (!this.apiUser) {
        this.accountStatus = '请先登录服务器账号';
        this.flash(this.accountStatus, 3000);
        return;
      }
      if (!currentPassword) {
        this.accountStatus = '请输入当前密码';
        this.flash(this.accountStatus, 3000);
        return;
      }
      if (!newUsername) {
        this.accountStatus = '请输入用户名';
        this.flash(this.accountStatus, 3000);
        return;
      }
      if (newPassword && newPassword.length < 12) {
        this.accountStatus = '新密码至少 12 位';
        this.flash(this.accountStatus, 3000);
        return;
      }
      if (newPassword !== confirmPassword) {
        this.accountStatus = '两次输入的新密码不一致';
        this.flash(this.accountStatus, 3000);
        return;
      }
      this.accountSaving = true;
      this.accountStatus = '保存中...';
      try {
        const payload = {
          current_password: currentPassword,
          new_username: newUsername
        };
        if (newPassword) payload.new_password = newPassword;
        const data = await ServerAPI.updateAccount(payload);
        const username = data?.user?.username || newUsername;
        localStorage.removeItem('ign_api_token');
        localStorage.removeItem('ign_api_enabled');
        localStorage.setItem('ign_api_username', username);
        this.apiUsername = username;
        this.apiUser = '';
        this.apiPassword = '';
        this.accountCurrentPassword = '';
        this.accountNewPassword = '';
        this.accountConfirmPassword = '';
        this.accountStatus = '账号已保存，请重新登录';
        this.apiStatus = '账号已更新，请重新登录';
        this.flash('账号已保存，请重新登录', 5000);
      } catch (e) {
        this.accountStatus = `保存失败：${e.message}`;
        this.flash(this.accountStatus, 5000);
      } finally {
        this.accountSaving = false;
      }
    },

    defaultApiModels() {
      return [
        {
          id: 'gemini-4-neon',
          label: 'Gemini 4 Neon（特价 1x · 主力旗舰）',
          model: 'gemini-4-neon',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_GEMINI_KEY',
          default_thinking: 'medium',
          input_cache_hit_usd_per_million: 0.0211,
          input_cache_miss_usd_per_million: 0.4225,
          output_usd_per_million: 2.1127
        },
        {
          id: 'gemini-4-carbon',
          label: 'Gemini 4 Carbon（特价 1x · 高速轻量）',
          model: 'gemini-4-carbon',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_GEMINI_KEY',
          default_thinking: 'low',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'claude-sonnet-5-5',
          label: 'Claude Sonnet 5.5（外接 2.5x · 文风自然）',
          model: 'claude-sonnet-5-5',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'anthropic',
          api_key_env: 'APIKEY_FAN_CLAUDE_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.0704,
          input_cache_miss_usd_per_million: 0.7042,
          output_usd_per_million: 3.5211
        },
        {
          id: 'claude-haiku-5-5',
          label: 'Claude Haiku 5.5（外接 2.5x · 极速便宜）',
          model: 'claude-haiku-5-5',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'anthropic',
          api_key_env: 'APIKEY_FAN_CLAUDE_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'gpt-6.3-astra',
          label: 'GPT-6.3 Astra（Codex Lite 0.5x · 高缓存）',
          model: 'gpt-6.3-astra',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_OPENAI_KEY',
          default_thinking: 'low',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'gpt-6.1-terra',
          label: 'GPT-6.1 Terra（Codex Lite 0.5x · 稳定经典）',
          model: 'gpt-6.1-terra',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_OPENAI_KEY',
          default_thinking: 'medium',
          input_cache_hit_usd_per_million: '',
          input_cache_miss_usd_per_million: '',
          output_usd_per_million: ''
        },
        {
          id: 'deepseek-v4-pro',
          label: 'DeepSeek V4 Pro（大厂直供 0.5x · 高性价比）',
          model: 'deepseek-v4-pro',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_DEEPSEEK_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.0211,
          input_cache_miss_usd_per_million: 0.6338,
          output_usd_per_million: 1.9014
        },
        {
          id: 'deepseek-flash',
          label: 'DeepSeek V4.1 Flash（大厂直供 0.5x · 极速便宜）',
          model: 'deepseek-flash',
          base_url: 'https://api.apikey.fan/v1',
          provider: 'openai-compatible',
          api_key_env: 'APIKEY_FAN_DEEPSEEK_KEY',
          default_thinking: 'disabled',
          input_cache_hit_usd_per_million: 0.007,
          input_cache_miss_usd_per_million: 0.0704,
          output_usd_per_million: 0.2817
        }
      ];
    },

    normalizeApiModels(models) {
      const defaults = this.defaultApiModels();
      const raw = Array.isArray(models) ? models : defaults;
      const seen = new Set();
      const normalized = [];
      for (const item of raw) {
        const model = String(item?.model || '').trim();
        const id = String(item?.id || model).trim();
        if (!model || !id || seen.has(id)) continue;
        seen.add(id);
        const provider = String(item?.provider || (model.toLowerCase().startsWith('claude') ? 'anthropic' : 'openai-compatible')).trim();
        normalized.push({
          id,
          label: String(item?.label || this.formatTranslatorModel(model) || model).trim(),
          model,
          base_url: String(item?.base_url || item?.baseUrl || this.automationConfig?.api_base_url || 'https://api.apikey.fan/v1').trim(),
          provider,
          api_key_env: String(item?.api_key_env || '').trim(),
          default_thinking: String(item?.default_thinking || 'disabled').trim(),
          input_cache_hit_usd_per_million: item?.input_cache_hit_usd_per_million ?? item?.pricing_usd_per_million?.prompt_cache_hit_tokens ?? '',
          input_cache_miss_usd_per_million: item?.input_cache_miss_usd_per_million ?? item?.pricing_usd_per_million?.prompt_cache_miss_tokens ?? '',
          output_usd_per_million: item?.output_usd_per_million ?? item?.pricing_usd_per_million?.completion_tokens ?? ''
        });
      }
      for (const item of defaults) {
        if (!seen.has(item.id)) normalized.push({ ...item });
      }
      return normalized;
    },

    apiModelByPreset(presetOrModel) {
      const key = String(presetOrModel || '').trim();
      const models = this.normalizeApiModels(this.automationConfig.api_models);
      return models.find(m => m.id === key) || models.find(m => m.model === key) || models[0];
    },

    apiModelById(model) {
      return this.apiModelByPreset(model);
    },

    isPresetReady(presetId) {
      if (!Object.keys(this.modelReadyMap || {}).length) return true;
      return this.modelReadyMap[presetId] !== false;
    },

    presetOptionLabel(m) {
      const hasMap = Object.keys(this.modelReadyMap || {}).length > 0;
      const prefix = !hasMap ? '' : (this.modelReadyMap[m.id] ? '✓ ' : '⚠ ');
      return prefix + (m.label || m.model);
    },

    async loadModelStatus() {
      if (!this.canUseServer()) return;
      try {
        const res = await ServerAPI.request('/models/status');
        if (!res?.ok) return;
        this.modelKeySlots = Array.isArray(res.key_slots) ? res.key_slots : [];
        const map = {};
        for (const p of (res.presets || [])) {
          if (p && p.id) map[p.id] = !!p.ready;
        }
        this.modelReadyMap = map;
      } catch (_) {}
    },

    get quickModelDirty() {
      return this.quickModelPreset !== this.savedQuickModelPreset
        || this.quickModelThinking !== this.savedQuickModelThinking;
    },

    thinkingOptionsForPreset(presetId) {
      const preset = this.apiModelByPreset(presetId || this.quickModelPreset);
      const id = String(preset?.model || preset?.id || presetId || '').toLowerCase();
      if (id.includes('claude')) {
        return [
          { value: 'disabled', label: '关闭' },
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'max', label: 'max' },
        ];
      }
      if (id.includes('gpt')) {
        return [
          { value: 'disabled', label: '关闭' },
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'xhigh', label: 'xhigh' },
        ];
      }
      return [
        { value: 'disabled', label: '关闭' },
        { value: 'low', label: 'low' },
        { value: 'medium', label: 'medium' },
        { value: 'high', label: 'high' },
      ];
    },

    applyQuickModelPreset(presetId, { applyDefaultThinking = true } = {}) {
      const preset = this.apiModelByPreset(presetId);
      if (!preset) return;
      this.quickModelPreset = preset.id;
      this.automationConfig.api_model = preset.model;
      this.automationConfig.api_base_url = preset.base_url || this.automationConfig.api_base_url;
      this.automationConfig.api_title_preset = preset.id;
      this.automationConfig.api_title_model = preset.model;
      this.automationConfig.api_title_base_url = preset.base_url;
      this.automationConfig.api_title_key_env = preset.api_key_env || '';
      this.automationConfig.api_fulltext_preset = preset.id;
      this.automationConfig.api_fulltext_model = preset.model;
      this.automationConfig.api_fulltext_base_url = preset.base_url;
      this.automationConfig.api_fulltext_key_env = preset.api_key_env || '';
      const opts = this.thinkingOptionsForPreset(preset.id).map(o => o.value);
      const currentSupported = opts.includes(this.quickModelThinking);
      if (applyDefaultThinking || !currentSupported) {
        const preferred = preset.default_thinking || 'disabled';
        const nextThinking = opts.includes(preferred) ? preferred : (opts[0] || 'disabled');
        this.quickModelThinking = nextThinking;
        this.automationConfig.api_title_thinking = nextThinking;
        this.automationConfig.api_fulltext_thinking = nextThinking;
      }
      this.modelTestOk = null;
      this.modelTestMessage = '';
    },

    applyQuickModelThinking(effort) {
      const value = String(effort || 'disabled').trim();
      this.quickModelThinking = value;
      this.automationConfig.api_title_thinking = value;
      this.automationConfig.api_fulltext_thinking = value;
    },

    async saveQuickModelSwitch() {
      this.applyQuickModelPreset(this.quickModelPreset, { applyDefaultThinking: false });
      this.applyQuickModelThinking(this.quickModelThinking);
      const ok = await this.saveAutomationConfig();
      if (ok) {
        this.modelTestOk = true;
        this.modelTestMessage = `已切换并保存：${this.formatTranslatorModel(this.automationConfig.api_fulltext_model)}（${this.quickModelThinking === 'disabled' ? '关闭思考' : this.quickModelThinking}）`;
        await this.loadModelStatus();
      }
    },

    async testModelConnection(presetId = '') {
      if (!this.canUseServer()) {
        this.flash('请先登录服务器账号', 3000);
        return;
      }
      const targetId = presetId || this.quickModelPreset || this.automationConfig.api_fulltext_preset || this.automationConfig.api_fulltext_model;
      const preset = this.apiModelByPreset(targetId);
      const thinking = this.quickModelThinking || this.automationConfig.api_fulltext_thinking || preset?.default_thinking || 'disabled';
      this.modelTesting = true;
      this.modelTestOk = null;
      this.modelTestMessage = `正在测通 ${preset?.label || targetId}...`;
      try {
        const res = await ServerAPI.request('/models/test', {
          method: 'POST',
          body: JSON.stringify({
            preset_id: preset?.id || '',
            model: preset?.model || '',
            base_url: preset?.base_url || '',
            api_key_env: preset?.api_key_env || '',
            thinking
          })
        });
        const sec = ((res?.latency_ms || 0) / 1000).toFixed(2);
        if (res?.ok) {
          this.modelTestOk = true;
          this.modelTestMessage = `✅ 连通正常 · ${res.model} (${res.thinking === 'disabled' ? '关闭思考' : res.thinking}) · ${sec}s`;
        } else {
          this.modelTestOk = false;
          this.modelTestMessage = `❌ 测通失败：${res?.error || '未知错误'}`;
        }
      } catch (e) {
        this.modelTestOk = false;
        this.modelTestMessage = `❌ 测通失败：${e.message}`;
      } finally {
        this.modelTesting = false;
      }
    },

    addApiModel() {
      const models = this.normalizeApiModels(this.automationConfig.api_models);
      models.push({
        id: '',
        label: '新模型',
        model: '',
        base_url: this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
        provider: 'openai-compatible',
        api_key_env: 'APIKEY_FAN_GEMINI_KEY',
        default_thinking: 'disabled',
        input_cache_hit_usd_per_million: '',
        input_cache_miss_usd_per_million: '',
        output_usd_per_million: ''
      });
      this.automationConfig.api_models = models;
    },

    removeApiModel(index) {
      const models = Array.isArray(this.automationConfig.api_models) ? [...this.automationConfig.api_models] : this.defaultApiModels();
      if (models.length <= 1) {
        this.flash('至少保留一个模型', 2500);
        return;
      }
      models.splice(index, 1);
      this.automationConfig.api_models = models;
    },

    async loadAutomationConfig() {
      try {
        const file = await GH.getFile('data/automation-config.json');
        if (!file?.content) return;
        const cfg = JSON.parse(file.content);
        const apiModels = this.normalizeApiModels(cfg.api_models);
        const findPreset = (presetId, modelId) => {
          return apiModels.find(m => m.id === presetId) || apiModels.find(m => m.model === modelId) || apiModels[0];
        };
        const titlePreset = findPreset(cfg.api_title_preset, cfg.api_title_model || cfg.api_model || 'gemini-4-neon');
        const fullPreset = findPreset(cfg.api_fulltext_preset, cfg.api_fulltext_model || cfg.api_model || 'gemini-4-neon');
        const nightlyPreset = findPreset(cfg.api_nightly_preset, cfg.api_nightly_model || 'deepseek-flash');
        this.automationConfig = {
          title_translator: cfg.title_translator || 'api',
          fulltext_translator: cfg.fulltext_translator || 'api',
          nightly_learner: cfg.nightly_learner || 'codex',
          api_provider: cfg.api_provider || 'openai-compatible',
          api_model: fullPreset.model,
          api_title_preset: titlePreset.id,
          api_title_model: cfg.api_title_model || titlePreset.model,
          api_title_base_url: cfg.api_title_base_url || titlePreset.base_url,
          api_title_key_env: cfg.api_title_key_env || titlePreset.api_key_env || '',
          api_fulltext_preset: fullPreset.id,
          api_fulltext_model: cfg.api_fulltext_model || fullPreset.model,
          api_fulltext_base_url: cfg.api_fulltext_base_url || fullPreset.base_url,
          api_fulltext_key_env: cfg.api_fulltext_key_env || fullPreset.api_key_env || '',
          api_nightly_preset: nightlyPreset.id,
          api_nightly_model: cfg.api_nightly_model || nightlyPreset.model,
          api_nightly_base_url: cfg.api_nightly_base_url || nightlyPreset.base_url,
          api_nightly_key_env: cfg.api_nightly_key_env || nightlyPreset.api_key_env || '',
          api_title_thinking: cfg.api_title_thinking || titlePreset.default_thinking || 'medium',
          api_fulltext_thinking: cfg.api_fulltext_thinking || fullPreset.default_thinking || 'medium',
          api_nightly_thinking: cfg.api_nightly_thinking || nightlyPreset.default_thinking || 'disabled',
          api_compare_thinking: cfg.api_compare_thinking || 'disabled',
          api_base_url: cfg.api_base_url || fullPreset.base_url || 'https://api.apikey.fan/v1',
          api_fulltext_batch: cfg.api_fulltext_batch || 'all',
          api_fulltext_concurrency: Math.max(1, Math.min(6, Number(cfg.api_fulltext_concurrency) || 3)),
          compare_models: Array.isArray(cfg.compare_models)
            ? cfg.compare_models
            : [cfg.compare_model_a || 'deepseek-v4-pro', cfg.compare_model_b || 'deepseek-flash'],
          api_models: apiModels,
          updated_at: cfg.updated_at || ''
        };
        this.quickModelPreset = fullPreset.id;
        this.quickModelThinking = this.automationConfig.api_fulltext_thinking || 'medium';
        this.savedQuickModelPreset = this.quickModelPreset;
        this.savedQuickModelThinking = this.quickModelThinking;
        await this.loadModelStatus();
      } catch (_) {}
    },

    async saveAutomationConfig() {
      try {
        this.automationSaving = true;
        const apiModels = this.normalizeApiModels(this.automationConfig.api_models);
        const findPreset = (presetId, modelId) => {
          return apiModels.find(m => m.id === presetId) || apiModels.find(m => m.model === modelId) || apiModels[0];
        };
        const titlePreset = findPreset(this.automationConfig.api_title_preset, this.automationConfig.api_title_model || this.automationConfig.api_model);
        const fullPreset = findPreset(this.automationConfig.api_fulltext_preset, this.automationConfig.api_fulltext_model);
        const nightlyPreset = findPreset(this.automationConfig.api_nightly_preset, this.automationConfig.api_nightly_model);
        const cfg = {
          title_translator: this.automationConfig.title_translator || 'api',
          fulltext_translator: this.automationConfig.fulltext_translator || 'api',
          nightly_learner: this.automationConfig.nightly_learner || 'codex',
          api_provider: fullPreset.provider || 'openai-compatible',
          api_model: fullPreset.model,
          api_title_preset: titlePreset.id,
          api_title_model: titlePreset.model,
          api_title_base_url: titlePreset.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
          api_title_key_env: titlePreset.api_key_env || '',
          api_fulltext_preset: fullPreset.id,
          api_fulltext_model: fullPreset.model,
          api_fulltext_base_url: fullPreset.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
          api_fulltext_key_env: fullPreset.api_key_env || '',
          api_nightly_preset: nightlyPreset.id,
          api_nightly_model: nightlyPreset.model,
          api_nightly_base_url: nightlyPreset.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
          api_nightly_key_env: nightlyPreset.api_key_env || '',
          api_title_thinking: this.automationConfig.api_title_thinking || titlePreset.default_thinking || 'medium',
          api_fulltext_thinking: this.automationConfig.api_fulltext_thinking || fullPreset.default_thinking || 'medium',
          api_nightly_thinking: this.automationConfig.api_nightly_thinking || nightlyPreset.default_thinking || 'disabled',
          api_compare_thinking: this.automationConfig.api_compare_thinking || 'disabled',
          api_base_url: fullPreset.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
          api_fulltext_batch: this.automationConfig.api_fulltext_batch || 'all',
          api_fulltext_concurrency: Math.max(1, Math.min(6, Number(this.automationConfig.api_fulltext_concurrency) || 3)),
          compare_models: this.selectedCompareModels().map(m => m.model),
          api_models: apiModels,
          updated_at: new Date().toISOString(),
          notes: 'Self-service multi-key model switcher via APIKEY.FAN. Keys stay in server /srv/ign-daily/.env.'
        };
        await GH.putFile(
          'data/automation-config.json',
          JSON.stringify(cfg, null, 2) + '\n',
          'chore: update automation translator switches'
        );
        this.automationConfig = cfg;
        this.quickModelPreset = fullPreset.id;
        this.quickModelThinking = cfg.api_fulltext_thinking;
        this.savedQuickModelPreset = this.quickModelPreset;
        this.savedQuickModelThinking = this.quickModelThinking;
        this.flash('模型与自动化配置已保存并立即生效');
        return true;
      } catch (e) {
        this.flash('保存自动化开关失败：' + e.message, 5000);
        return false;
      } finally {
        this.automationSaving = false;
      }
    },

    apiTranslationInputs() {
      const mode = String(this.automationConfig.api_fulltext_batch || 'all');
      const titleModel = this.apiModelById(this.automationConfig.api_title_model || this.automationConfig.api_model || 'gemini-4-neon');
      const fulltextModel = this.apiModelById(this.automationConfig.api_fulltext_model || 'gemini-4-neon');
      const inputs = {
        fulltext_limit: '5',
        time_budget_seconds: '1200',
        title_translator: this.automationConfig.title_translator || 'api',
        fulltext_translator: this.automationConfig.fulltext_translator || 'api',
        api_title_model: titleModel.model,
        api_fulltext_model: fulltextModel.model,
        api_base_url: this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
        api_title_thinking: this.automationConfig.api_title_thinking || 'disabled',
        api_fulltext_thinking: this.automationConfig.api_fulltext_thinking || 'disabled',
        api_compare_thinking: this.automationConfig.api_compare_thinking || 'disabled',
        manual_payload: JSON.stringify({
          api_title_base_url: titleModel.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
          api_fulltext_base_url: fulltextModel.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1'
        })
      };
      if (mode === '10') inputs.fulltext_limit = '10';
      if (mode === 'all') {
        inputs.fulltext_limit = '999';
        inputs.time_budget_seconds = '1320';
      }
      return inputs;
    },

    apiTranslationSummary() {
      const titleApi = this.automationConfig.title_translator === 'api' || this.automationConfig.title_translator === 'deepseek';
      const fulltextApi = this.automationConfig.fulltext_translator === 'api' || this.automationConfig.fulltext_translator === 'deepseek';
      const parts = [];
      if (titleApi) parts.push(`标题/摘要：${this.formatTranslatorModel(this.automationConfig.api_title_model || this.automationConfig.api_model)}`);
      if (fulltextApi) parts.push(`正文：${this.formatTranslatorModel(this.automationConfig.api_fulltext_model)}`);
      return parts.join('，');
    },

    fulltextQueueOwner() {
      const mode = this.automationConfig?.fulltext_translator || 'codex';
      if (mode === 'api' || mode === 'deepseek') return 'API';
      if (mode === 'openclaw') return 'OpenClaw';
      return 'Codex';
    },

    requestedQueueText() {
      return this.isApiMode('fulltext_translator') ? '翻译中' : `等待${this.fulltextQueueOwner()}`;
    },

    apiComparisonInputs(article) {
      const models = this.selectedCompareModels();
      return {
        title_translator: 'openclaw',
        fulltext_translator: 'openclaw',
        api_base_url: this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
        manual_payload: JSON.stringify({
          compare_date: this.data?.date || this.currentDate,
          compare_article_id: String(article.id),
          compare_models: models.map(m => ({
            label: m.label || this.formatTranslatorModel(m.model),
            model: m.model,
            base_url: m.base_url || this.automationConfig.api_base_url || 'https://api.apikey.fan/v1',
            provider: m.provider || 'openai-compatible',
            api_key_env: m.api_key_env || ''
          })),
          api_compare_thinking: this.automationConfig.api_compare_thinking || 'disabled'
        }),
        fulltext_limit: '5',
        time_budget_seconds: '1200'
      };
    },

    async runComparison(article) {
      if (!article || !article.id || !this.data?.date) return;
      const models = this.selectedCompareModels();
      if (models.length === 0) {
        this.flash('请先在设置里勾选参与对比的模型', 3500);
        return;
      }
      try {
        this.comparisonTriggeringId = article.id;
        await this.markComparisonRequested(article, models);
        await GH.dispatchWorkflow('api-translation.yml', this.apiComparisonInputs(article));
        this.flash(`#${article.id} 已请求多模型翻译：${models.map(m => m.label).join(' / ')}，稍后刷新查看对比`, 6500);
      } catch (e) {
        this.flash('对比翻译失败：' + e.message, 6000);
      } finally {
        this.comparisonTriggeringId = null;
      }
    },

    async markComparisonRequested(article, models) {
      const date = this.data?.date || this.currentDate;
      const indexPath = `data/${date}/index.json`;
      const fresh = await GH.getFile(indexPath);
      if (!fresh) throw new Error(`无法读取 ${indexPath}`);
      const index = JSON.parse(fresh.content);
      const target = (index.articles || []).find(a => Number(a.id) === Number(article.id) && a.url === article.url);
      if (!target) throw new Error(`找不到文章 #${article.id}`);
      const now = new Date().toLocaleString('zh-CN', { hour12: false });
      target.comparison_status = 'requested';
      target.comparison_requested_at_cn = now;
      target.comparison_models = models.map(m => m.model);
      await GH.putFile(indexPath, JSON.stringify(index, null, 2) + '\n', `comparison: request #${article.id}`);
      Object.assign(article, target);
      this.data = index;
    },

    async runApiTranslationNow() {
      const titleApi = this.automationConfig.title_translator === 'api' || this.automationConfig.title_translator === 'deepseek';
      const fulltextApi = this.automationConfig.fulltext_translator === 'api' || this.automationConfig.fulltext_translator === 'deepseek';
      if (!titleApi && !fulltextApi) {
        this.flash('请先把标题/摘要或正文翻译切到 API', 3500);
        return;
      }
      try {
        this.automationTriggering = true;
        const saved = await this.saveAutomationConfig();
        if (!saved) return;
        await GH.dispatchWorkflow('api-translation.yml', this.apiTranslationInputs());
        const summary = this.apiTranslationSummary();
        this.flash(`已触发 API 翻译${summary ? '，本次使用 ' + summary : ''}，稍后刷新查看结果`, 5200);
      } catch (e) {
        this.flash('触发 API 翻译失败：' + e.message, 6000);
      } finally {
        this.automationTriggering = false;
      }
    },

    isApiMode(kind) {
      const value = this.automationConfig?.[kind];
      return value === 'api' || value === 'deepseek';
    },

    formatTranslatorModel(model) {
      return formatTranslatorModel(model);
    },

    selectedCompareModels() {
      const selected = new Set(Array.isArray(this.automationConfig.compare_models) ? this.automationConfig.compare_models : []);
      return this.normalizeApiModels(this.automationConfig.api_models).filter(m => selected.has(m.model));
    },

    toggleCompareModel(model) {
      const current = new Set(Array.isArray(this.automationConfig.compare_models) ? this.automationConfig.compare_models : []);
      if (current.has(model)) current.delete(model);
      else current.add(model);
      this.automationConfig.compare_models = [...current];
    },

    translatorLabel(article) {
      const model = this.formatTranslatorModel(article?.translator_model);
      return model ? `由 ${model} 翻译` : '';
    },

    async triggerRssOnRefresh(force = false) {
      if (!GH.canUseServer() || this.rssTriggering) return false;
      const key = 'ign_daily_last_rss_dispatch_at';
      const now = Date.now();
      const last = Number(localStorage.getItem(key) || 0);
      const cooldownMs = 10 * 60 * 1000;
      if (!force && now - last < cooldownMs) return false;
      try {
        this.rssTriggering = true;
        await GH.dispatchWorkflow('hourly-rss.yml');
        localStorage.setItem(key, String(now));
        return true;
      } catch (_) {
        return false;
      } finally {
        this.rssTriggering = false;
      }
    },

    normalizePunctuation(text) {
      if (!text) return '';
      let s = String(text);
      // 1. 去 HTML/markdown 标记
      s = s.replace(/<[^>]+>/g, '');
      s = s.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');         // [text](url)
      s = s.replace(/\*\*([^*]+)\*\*/g, '$1');                 // **bold**
      s = s.replace(/__([^_]+)__/g, '$1');                     // __bold__
      s = s.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '$1');     // *italic*
      s = s.replace(/(?<!_)_([^_\n]+)_(?!_)/g, '$1');          // _italic_
      s = s.replace(/`([^`]+)`/g, '$1');                       // `code`
      s = s.replace(/^\s{0,3}#{1,6}\s+/gm, '');                // # heading
      s = s.replace(/^\s{0,3}>\s+/gm, '');                     // > quote
      s = s.replace(/^\s{0,3}[-*+]\s+/gm, '');                 // - list
      s = s.replace(/^\s{0,3}\d+\.\s+/gm, '');                 // 1. list
      // 2. 上下文感知 ASCII → 全角
      const CJK = '[\u4e00-\u9fff]';
      s = s.replace(new RegExp(`(${CJK})\\s*,\\s*(${CJK}|$|\\n)`, 'g'), '$1，$2');
      s = s.replace(new RegExp(`(${CJK}|^|\\n)\\s*,\\s*(${CJK})`, 'g'), '$1，$2');
      s = s.replace(new RegExp(`(${CJK})\\s*\\.\\s*(${CJK}|$|\\n)`, 'g'), '$1。$2');
      s = s.replace(new RegExp(`(${CJK})\\.(\\s|$)`, 'g'), '$1。$2');
      s = s.replace(new RegExp(`(${CJK})\\s*\\?\\s*`, 'g'), '$1？');
      s = s.replace(new RegExp(`(${CJK})\\s*!\\s*`, 'g'), '$1！');
      s = s.replace(new RegExp(`(${CJK})\\s*:\\s*(${CJK}|$|\\n|\\s)`, 'g'), '$1：$2');
      s = s.replace(new RegExp(`(${CJK})\\s*;\\s*`, 'g'), '$1；');
      // 含 CJK 的括号 → 全角
      s = s.replace(/\(([^()]*[\u4e00-\u9fff][^()]*)\)/g, '（$1）');
      s = normalizeChineseQuotes(s);
      // 3. 多余空格
      const protectedSpacingTerms = ['007 初露锋芒'];
      const protectedSpacing = [];
      for (const term of protectedSpacingTerms) {
        if (!s.includes(term)) continue;
        const key = `__IGN_SPACE_TERM_${protectedSpacing.length}__`;
        protectedSpacing.push([key, term]);
        s = s.split(term).join(key);
      }
      s = s.replace(/[ \t]+\n/g, '\n');
      s = s.replace(/\n{3,}/g, '\n\n');
      let prev;
      do {
        prev = s;
        s = s.replace(/([\u4e00-\u9fff])\s+([\u4e00-\u9fff])/g, '$1$2');
      } while (s !== prev);
      s = s.replace(/\s+([\u3000-\u303f\uff00-\uffef“”‘’])/g, '$1');
      s = s.replace(/([\u3000-\u303f\uff00-\uffef“”‘’])\s+/g, '$1');
      for (const [key, term] of protectedSpacing) {
        s = s.split(key).join(term);
      }
      return s.trim();
    },

    exportBasketStorageKey() {
      return 'ign_daily_export_basket_v1';
    },

    loadExportBasket() {
      try {
        const raw = localStorage.getItem(this.exportBasketStorageKey());
        const items = raw ? JSON.parse(raw) : [];
        this.exportBasket = Array.isArray(items) ? items : [];
      } catch (_) {
        this.exportBasket = [];
      }
    },

    saveExportBasket() {
      localStorage.setItem(this.exportBasketStorageKey(), JSON.stringify(this.exportBasket));
    },

    selectedArticleObjects() {
      if (!this.data?.articles?.length || !this.selected.length) return [];
      const ids = new Set(this.selected.map(x => Number(x)));
      return this.data.articles.filter(a => ids.has(Number(a.id)));
    },

    normalizeExportArticle(article, date = this.data?.date || this.currentDate) {
      const enTitle = (article.en_title || article.title || '').trim();
      const rawCnTitle = (article.cn_title || '').trim();
      const cnTitle = rawCnTitle && rawCnTitle !== enTitle ? this.normalizePunctuation(rawCnTitle) : '';
      return {
        key: `${date}#${article.id}`,
        date,
        id: Number(article.id),
        en_title: enTitle,
        cn_title: cnTitle,
        category: (article.category || '未分类').trim(),
        publish_time_cn: article.publish_time_cn || article.pub_date || article.pubDate_cst || '',
        summary: this.normalizePunctuation(article.summary || ''),
        url: article.url || ''
      };
    },

    addSelectedToExportBasket() {
      const articles = this.selectedArticleObjects().map(a => this.normalizeExportArticle(a));
      if (!articles.length) {
        this.flash('请先勾选要导出的文章', 2500);
        return;
      }
      const merged = new Map(this.exportBasket.map(a => [a.key, a]));
      for (const article of articles) merged.set(article.key, article);
      this.exportBasket = Array.from(merged.values()).sort((a, b) => this.compareExportArticles(a, b));
      this.saveExportBasket();
      this.flash(`已加入导出篮：${articles.length} 篇`);
    },

    clearExportBasket() {
      this.exportBasket = [];
      this.saveExportBasket();
      this.flash('导出篮已清空');
    },

    compareExportArticles(a, b) {
      const ad = `${a.date || ''} ${a.publish_time_cn || ''}`;
      const bd = `${b.date || ''} ${b.publish_time_cn || ''}`;
      return bd.localeCompare(ad) || Number(a.id || 0) - Number(b.id || 0);
    },

    exportExcelDateLabel(date) {
      const m = String(date || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
      return m ? `${m[1]}年${m[2]}月${m[3]}日` : String(date || '多日期');
    },

    exportExcelFilename(articles) {
      const dates = Array.from(new Set(articles.map(a => a.date).filter(Boolean))).sort();
      if (dates.length === 1) return `${this.exportExcelDateLabel(dates[0])}IGN翻译精选.xlsx`;
      const first = dates[0] || this.currentDate;
      const last = dates[dates.length - 1] || this.currentDate;
      return `IGN翻译精选_${first}_至_${last}.xlsx`;
    },

    exportExcelSheetName(articles) {
      const dates = Array.from(new Set(articles.map(a => a.date).filter(Boolean)));
      const name = dates.length === 1
        ? `IGN翻译精选${this.exportExcelDateLabel(dates[0])}`
        : 'IGN翻译精选多日期';
      return name.replace(/[*?:\\/[\]]/g, '').slice(0, 31) || 'IGN Daily';
    },

    async exportSelectedExcel() {
      const merged = new Map(this.exportBasket.map(a => [a.key, a]));
      for (const article of this.selectedArticleObjects().map(a => this.normalizeExportArticle(a))) {
        merged.set(article.key, article);
      }
      const articles = Array.from(merged.values()).sort((a, b) => this.compareExportArticles(a, b));
      if (!articles.length) {
        this.flash('请先勾选文章，或先加入导出篮', 3000);
        return;
      }
      if (!window.ExcelJS) {
        this.flash('Excel 导出库未加载，请刷新页面后重试', 4000);
        return;
      }

      try {
        const workbook = new ExcelJS.Workbook();
        workbook.creator = 'IGN Daily';
        workbook.created = new Date();
        const sheet = workbook.addWorksheet(this.exportExcelSheetName(articles));
        sheet.columns = [
          { header: '#', key: 'no', width: 6 },
          { header: '英文标题', key: 'en_title', width: 50 },
          { header: '中文标题', key: 'cn_title', width: 30 },
          { header: '分类', key: 'category', width: 12 },
          { header: '发布时间(北京)', key: 'publish_time_cn', width: 18 },
          { header: '摘要', key: 'summary', width: 60 },
          { header: '链接', key: 'url', width: 60 }
        ];
        sheet.views = [{ state: 'frozen', ySplit: 1 }];
        sheet.autoFilter = 'A1:G1';

        const header = sheet.getRow(1);
        header.height = 24;
        header.font = { bold: true, color: { argb: 'FFFFFFFF' } };
        header.fill = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FF1F2937' } };
        header.alignment = { vertical: 'middle', horizontal: 'center', wrapText: true };

        articles.forEach((article, index) => {
          const row = sheet.addRow({
            no: index + 1,
            en_title: article.en_title,
            cn_title: article.cn_title,
            category: article.category,
            publish_time_cn: article.publish_time_cn,
            summary: article.summary,
            url: article.url
          });
          row.height = 35;
          row.alignment = { vertical: 'top', wrapText: true };
          row.getCell(1).alignment = { vertical: 'middle', horizontal: 'center' };
          const linkCell = row.getCell(7);
          if (article.url) {
            linkCell.value = { text: article.url, hyperlink: article.url };
            linkCell.font = { color: { argb: 'FF2563EB' }, underline: true };
          }
        });

        sheet.eachRow(row => {
          row.eachCell(cell => {
            cell.border = {
              top: { style: 'thin', color: { argb: 'FFE5E7EB' } },
              left: { style: 'thin', color: { argb: 'FFE5E7EB' } },
              bottom: { style: 'thin', color: { argb: 'FFE5E7EB' } },
              right: { style: 'thin', color: { argb: 'FFE5E7EB' } }
            };
          });
        });

        const buffer = await workbook.xlsx.writeBuffer();
        const blob = new Blob([buffer], {
          type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        });
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = this.exportExcelFilename(articles);
        document.body.appendChild(link);
        link.click();
        URL.revokeObjectURL(link.href);
        document.body.removeChild(link);
        this.flash(`已导出 ${articles.length} 篇文章`);
      } catch (e) {
        this.flash('Excel 导出失败：' + e.message, 5000);
      }
    },

    async copyDigest() {
      if (!this.data || !this.data.articles?.length) {
        this.flash('⚠️ 今日暂无文章', 2000);
        return;
      }
      // 如果选中了部分则只复制选中的，否则复制全部
      const sel = this.selected && this.selected.length > 0
        ? new Set(this.selected.map(x => Number(x)))
        : null;
      const articles = this.data.articles.filter(a => !sel || sel.has(a.id));

      const lines = [];
      lines.push(`📰 IGN Daily News | ${this.data.date}`);
      lines.push(`共 ${articles.length} 条${sel ? '（已选）' : ''}`);
      lines.push('');
      articles.forEach((a, i) => {
        const idx = i + 1;
        const emoji = a.emoji || '📰';
        const enT = (a.en_title || '').trim();
        const cnT = this.normalizePunctuation(a.cn_title || '');
        const sumT = this.normalizePunctuation(a.summary || '');
        lines.push(`${idx}. ${emoji} ${enT}（${cnT}）`);
        if (sumT) lines.push(sumT);
        lines.push('');
      });
      const out = lines.join('\n').trim();

      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(out);
        } else {
          const ta = document.createElement('textarea');
          ta.value = out;
          ta.style.position = 'fixed'; ta.style.left = '-9999px';
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          document.body.removeChild(ta);
        }
        this.copyBtnText = '✅ 已复制';
        setTimeout(() => { this.copyBtnText = '📋 复制摘要'; }, 2000);
      } catch (e) {
        this.flash('❌ 复制失败：' + e.message, 3000);
      }
    },

    sourceCopyButtonLabel(article) {
      const id = Number(article?.id);
      if (this.sourceCopyingId === id) return '\u590d\u5236\u4e2d\u2026';
      if (this.sourceCopiedId === id) return '\u5df2\u590d\u5236';
      return '\u590d\u5236\u539f\u6587';
    },

    sourceParagraphs(source) {
      if (Array.isArray(source?.paragraphs_en) && source.paragraphs_en.length) {
        return source.paragraphs_en.map(value => String(value || '').trim()).filter(Boolean);
      }
      if (source?.body_en) {
        return String(source.body_en).split(/\n+/).map(value => value.trim()).filter(Boolean);
      }
      return [];
    },

    sourceSubtitle(source, article) {
      const candidates = [
        source?.subtitle_en,
        source?.subheadline_en,
        source?.dek_en,
        source?.summary_en,
        source?.description_en,
        source?.subtitle,
        source?.subheadline,
        source?.dek,
        article?.en_subtitle,
        article?.subtitle_en,
        article?.en_summary,
        article?.summary_en,
        article?.en_description,
        article?.description_en,
      ];
      const value = candidates.find(candidate => String(candidate || '').trim());
      return String(value || '').trim();
    },

    async writeClipboardText(text) {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return;
      }
      const textarea = document.createElement('textarea');
      textarea.value = text;
      textarea.style.position = 'fixed';
      textarea.style.left = '-9999px';
      document.body.appendChild(textarea);
      textarea.select();
      const copied = document.execCommand('copy');
      document.body.removeChild(textarea);
      if (!copied) throw new Error('\u6d4f\u89c8\u5668\u672a\u5141\u8bb8\u5199\u5165\u526a\u8d34\u677f');
    },

    async copyArticleSource(article) {
      const id = Number(article?.id);
      const date = this.data?.date || this.currentDate;
      if (!Number.isFinite(id) || !date || this.sourceCopyingId !== null) return;

      this.sourceCopyingId = id;
      this.sourceCopiedId = null;
      try {
        const padded = String(id).padStart(2, '0');
        const response = await fetch(`data/${encodeURIComponent(date)}/sources/${padded}.json?t=${Date.now()}`);
        if (!response.ok) {
          throw new Error(response.status === 404
            ? '\u670d\u52a1\u5668\u5c1a\u672a\u7f13\u5b58\u8fd9\u7bc7\u6587\u7ae0\u7684\u82f1\u6587\u539f\u6587'
            : `\u8bfb\u53d6\u539f\u6587\u5931\u8d25\uff08HTTP ${response.status}\uff09`);
        }
        const source = await response.json();
        const title = String(source?.title_en || source?.en_title || source?.title || article?.en_title || '').trim();
        const subtitle = this.sourceSubtitle(source, article);
        const paragraphs = this.sourceParagraphs(source);
        const text = [title, subtitle, ...paragraphs].filter(Boolean).join('\n\n');
        if (!text) throw new Error('\u7f13\u5b58\u6587\u4ef6\u4e2d\u6ca1\u6709\u53ef\u590d\u5236\u7684\u82f1\u6587\u6b63\u6587');

        await this.writeClipboardText(text);
        this.sourceCopiedId = id;
        this.flash(`\u2705 \u5df2\u590d\u5236 #${id} \u82f1\u6587\u539f\u6587\uff08${paragraphs.length} \u6bb5\uff09`, 2600);
        setTimeout(() => {
          if (this.sourceCopiedId === id) this.sourceCopiedId = null;
        }, 2200);
      } catch (error) {
        this.flash(`\u274c \u590d\u5236\u539f\u6587\u5931\u8d25\uff1a${error?.message || error}`, 4500);
      } finally {
        this.sourceCopyingId = null;
      }
    },

    imageGalleryButtonLabel(article) {
      const id = Number(article?.id);
      if (this.imageGalleryLoadingId === id) return '\u8bfb\u53d6\u4e2d\u2026';
      return '\u67e5\u770b\u914d\u56fe';
    },

    sourceImages(source) {
      const images = Array.isArray(source?.images) ? source.images : [];
      const cover = source?.cover_image ? [source.cover_image] : [];
      return [...new Set([...cover, ...images]
        .map(image => typeof image === 'string' ? image : (image?.url || image?.src || ''))
        .map(value => String(value || '').trim())
        .filter(Boolean))];
    },

    async openArticleImages(article) {
      const id = Number(article?.id);
      const date = this.data?.date || this.currentDate;
      if (!Number.isFinite(id) || !date || this.imageGalleryLoadingId !== null) return;
      this.imageGalleryLoadingId = id;
      this.imageGalleryArticle = article;
      this.imageGalleryImages = [];
      this.imageGalleryOpen = true;
      try {
        const padded = String(id).padStart(2, '0');
        const response = await fetch(`data/${encodeURIComponent(date)}/sources/${padded}.json?t=${Date.now()}`);
        if (!response.ok) {
          throw new Error(response.status === 404
            ? '\u670d\u52a1\u5668\u5c1a\u672a\u7f13\u5b58\u8fd9\u7bc7\u6587\u7ae0\u7684\u914d\u56fe'
            : `\u8bfb\u53d6\u914d\u56fe\u5931\u8d25\uff08HTTP ${response.status}\uff09`);
        }
        const source = await response.json();
        const images = this.sourceImages(source);
        this.imageGalleryImages = images;
      } catch (error) {
        this.imageGalleryOpen = false;
        this.flash(`\u274c \u8bfb\u53d6\u914d\u56fe\u5931\u8d25\uff1a${error?.message || error}`, 4500);
      } finally {
        this.imageGalleryLoadingId = null;
      }
    },

    closeArticleImages() {
      this.imageGalleryOpen = false;
      this.imageGalleryLoadingId = null;
      this.imageGalleryArticle = null;
      this.imageGalleryImages = [];
    },

    async submitRequestWithServerApi(date, selIds) {
      let data = null;
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          data = await ServerAPI.request('/translations/request', {
            method: 'POST',
            body: JSON.stringify({
              date,
              ids: selIds,
              expected_urls: Object.fromEntries(selIds.map(id => {
                const article = this.data.articles.find(a => Number(a.id) === id && this.selectedUrls.includes(a.url));
                if (!article?.url) throw new Error('所选文章已变化，请刷新后重新选择。');
                return [String(id), article.url];
              }))
            })
          });
          break;
        } catch (error) {
          if (error?.status !== 503 || attempt > 0) throw error;
          this.flash('服务器正在写入，正在自动重试…', 2500);
          await new Promise(resolve => setTimeout(resolve, 900));
        }
      }
      for (const id of selIds) {
        const a = this.data.articles.find(x => Number(x.id) === id);
        if (a && a.translation_status !== 'done') a.translation_status = 'requested';
      }
      this.selected = [];
      this.selectedUrls = [];
      this.saveState();
      // Server updates failure state atomically with the request.
      if (data?.job_id) {
        this.activeJobId = data.job_id;
        localStorage.setItem('ign_active_job_id', data.job_id);
        await this.pollTranslationJobs(true);
      }
      const suffix = data?.triggered ? '，服务器已开始处理' : '，服务器会继续处理';
      const prefix = data?.deduplicated ? '任务已在队列中' : `已进入翻译池 ${selIds.length} 篇`;
      this.flash(`${prefix}${suffix}`);
      return data;
    },

    activeJobsHeadline() {
      const jobs = Array.isArray(this.activeJobs) ? this.activeJobs : [];
      if (jobs.length <= 1) return this.jobStatusLabel(this.activeJob);
      const running = jobs.filter(j => j.status === 'running').length;
      const queued = jobs.filter(j => j.status === 'queued').length;
      if (running && queued) return `${running} 个运行中 · ${queued} 个排队中`;
      if (running) return `${running} 个翻译任务运行中`;
      return `${queued} 个翻译任务排队中`;
    },

    jobStatusLabel(job = this.activeJob) {
      if (!job) return '';
      if (job.status === 'done') return '翻译完成';
      if (job.status === 'failed') return '翻译失败';
      if (job.status === 'queued') return '等待处理';
      if (job.current_step_label) {
        return job.current_article_id ? `#${job.current_article_id} ${job.current_step_label}` : job.current_step_label;
      }
      return job.message || '正在翻译';
    },

    jobToneClass(job = this.activeJob) {
      if (job?.status === 'done') return 'job-success';
      if (job?.status === 'failed') return 'job-failed';
      if (job?.status === 'running') return 'job-running';
      return 'job-queued';
    },

    jobProgress(job = this.activeJob) {
      return Math.max(0, Math.min(100, Number(job?.progress || 0)));
    },

    formatEtaRange(minSeconds, maxSeconds) {
      const minValue = Number(minSeconds);
      const maxValue = Number(maxSeconds);
      if (!Number.isFinite(minValue) || !Number.isFinite(maxValue) || maxValue <= 0) return '';
      const minMinutes = Math.max(1, Math.floor(minValue / 60));
      const maxMinutes = Math.max(minMinutes, Math.ceil(maxValue / 60));
      if (maxMinutes < 60) return `${minMinutes}–${maxMinutes} 分钟`;
      const minHours = Math.max(1, Math.floor(minMinutes / 60));
      const maxHours = Math.max(minHours, Math.ceil(maxMinutes / 60));
      return minHours === maxHours ? `约 ${minHours} 小时` : `${minHours}–${maxHours} 小时`;
    },

    estimateLabel(item) {
      if (!item || ['done', 'failed'].includes(item.status)) return '';
      if (item.status === 'queued') return '排队等待前序任务完成';
      if (item.estimate_kind === 'scheduled') return '等待下一翻译窗口';
      const range = this.formatEtaRange(item.eta_min_seconds, item.eta_max_seconds);
      if (item.estimate_kind === 'uncertain') {
        return range ? `正在修复，通常还需 ${range}，可能延长` : '正在修复，耗时可能延长';
      }
      return range ? `通常还需 ${range}` : '正在估算时间';
    },

    jobEtaLabel(job = this.activeJob) {
      return this.estimateLabel(job);
    },

    jobProgressSummary(job = this.activeJob) {
      if (!job) return '';
      const total = Number(job.total_count || (job.ids || []).length || 0);
      const done = Number(job.done_count || 0);
      const failed = Number(job.failed_count || 0);
      const parts = [];
      if (total) parts.push(`完成 ${done + failed}/${total} 篇`);
      if (job.current_article_id && job.current_step_label) parts.push(`当前 #${job.current_article_id} ${job.current_step_label}`);
      const eta = this.jobEtaLabel(job);
      if (eta) parts.push(eta);
      return parts.join(' · ');
    },

    jobSteps(job = this.activeJob) {
      const items = [...(job?.results || []), ...(job?.errors || [])];
      const order = ['queued', 'source', 'extract', 'model', 'parse', 'audit', 'repair', 'write', 'done', 'failed'];
      const map = new Map();
      for (const item of items) {
        const key = item.step || item.status || 'running';
        const label = item.step_label || item.message || key;
        const prev = map.get(key) || { key, label, count: 0, status: item.status || 'running', progress: 0 };
        prev.count += 1;
        prev.progress += Number(item.progress || 0);
        if (item.status === 'failed') prev.status = 'failed';
        else if (item.status === 'done' && prev.status !== 'failed') prev.status = 'done';
        map.set(key, prev);
      }
      return [...map.values()]
        .map(item => ({ ...item, progress: item.count ? Math.round(item.progress / item.count) : 0 }))
        .sort((a, b) => {
          const ai = order.includes(a.key) ? order.indexOf(a.key) : order.length;
          const bi = order.includes(b.key) ? order.indexOf(b.key) : order.length;
          return ai - bi;
        });
    },

    jobStepClass(step) {
      if (step?.status === 'failed' || step?.key === 'failed') return 'failed';
      if (step?.status === 'done' || step?.key === 'done') return 'done';
      if (step?.key === this.activeJob?.current_step) return 'active';
      return '';
    },

    jobArticleTitle(item) {
      const id = Number(item?.id);
      const art = (this.data?.articles || []).find(a => Number(a.id) === id);
      return art?.cn_title || art?.en_title || `#${id}`;
    },

    articleJob(art) {
      const id = Number(art?.id);
      if (!id) return null;
      return (this.activeJobs || []).find(job => (job.ids || []).map(Number).includes(id)) || null;
    },

    articleJobResult(art) {
      const id = Number(art?.id);
      const job = this.articleJob(art);
      if (!job) return null;
      return (job.errors || []).find(item => Number(item.id) === id)
        || (job.results || []).find(item => Number(item.id) === id)
        || null;
    },

    articleJobProgress(art) {
      const job = this.articleJob(art);
      if (!job) return 0;
      const result = this.articleJobResult(art);
      if (Number.isFinite(Number(result?.progress))) return Math.max(0, Math.min(100, Number(result.progress)));
      if (result?.status === 'done') return 100;
      if (result?.status === 'failed') return 100;
      if (job.status === 'queued') return 5;
      if ((job.ids || []).length === 1) return Math.max(10, Math.min(95, Number(job.progress || 10)));
      return Math.max(10, Math.min(95, Number(job.progress || 10)));
    },

    articleJobStatus(art) {
      const job = this.articleJob(art);
      if (!job) return '';
      const result = this.articleJobResult(art);
      if (result?.step_label) return result.step_label;
      if (result?.message) return result.message;
      if (result?.status === 'done') return '已写入译文';
      if (result?.status === 'failed') return result.reason || '翻译失败';
      if (job.status === 'queued') return '排队等待';
      if (job.progress <= 10) return '准备翻译';
      if (job.progress >= 90) return '写入与刷新';
      return '模型翻译/质检中';
    },

    articleJobDetail(art) {
      const result = this.articleJobResult(art);
      if (!result) return '';
      const step = String(result.step || '');
      const message = String(result.message || '').trim();
      const label = String(result.step_label || '').trim();
      const generic = new Set(['正在翻译', '服务器正在翻译', '翻译完成', '已写入译文']);
      if (message && message !== label && !generic.has(message)) return message;
      const detailByStep = {
        queued: '等待服务器领取任务',
        source: '正在抓取原文和正文缓存',
        extract: '正在解析正文段落',
        model: '正在调用翻译模型',
        parse: '正在整理模型输出',
        audit: '正在检查译名、格式和质量',
        repair: '正在按质检结果修复',
        write: '正在保存译文文件',
        done: '已保存，可进入文章页复查',
        failed: result.reason || '需要人工复核'
      };
      const detail = detailByStep[step] || '';
      const estimate = this.estimateLabel(result);
      if (estimate && !['done', 'failed'].includes(result.status)) {
        return detail ? `${detail} · ${estimate}` : estimate;
      }
      return detail;
    },

    async pollActiveJob(startTimer = false) {
      if (!this.activeJobId || !this.shouldUseServerApi()) return;
      try {
        const data = await ServerAPI.getJob(this.activeJobId);
        this.activeJob = data?.job || null;
        if (this.activeJob?.status === 'done' || this.activeJob?.status === 'failed') {
          clearInterval(this.jobPollingTimer);
          this.jobPollingTimer = null;
          localStorage.removeItem('ign_active_job_id');
          this.activeJobId = '';
          if (this.activeJob.status === 'done') {
            localStorage.setItem('ign_last_refreshed_done_job_id', this.activeJob.id || '');
            await this.refreshData({ silent: true });
          }
          return;
        }
      } catch (e) {
        if (e.status === 404 || e.status === 401) {
          clearInterval(this.jobPollingTimer);
          this.jobPollingTimer = null;
          if (e.status === 401) return;
        }
      }
      if (startTimer && !this.jobPollingTimer) {
        this.jobPollingTimer = setInterval(() => this.pollActiveJob(false), 5000);
      }
    },

    async pollTranslationJobs(startTimer = false) {
      if (!this.shouldUseServerApi()) return;
      if (!startTimer && typeof window !== 'undefined' && window.__ignJobsSseConnected) return;
      try {
        const data = await ServerAPI.listJobs('translation', 10);
        const jobs = data?.jobs || [];
        this.activeJobs = jobs.filter(job => ['queued', 'running'].includes(job.status));
        // 首页横幅只代表当前仍需关注的任务。历史完成/失败任务留在任务中心，
        // 不能回填到 activeJob，否则它会跨新闻日永久显示“翻译完成”。
        this.activeJob = this.activeJobs[0] || null;
        if (this.activeJobs[0]?.id) {
          this.activeJobId = this.activeJobs[0].id;
          localStorage.setItem('ign_active_job_id', this.activeJobId);
        } else {
          this.activeJobId = '';
          localStorage.removeItem('ign_active_job_id');
          clearInterval(this.jobPollingTimer);
          this.jobPollingTimer = null;
          const latestJob = jobs[0];
          if (latestJob?.status === 'done') {
            const doneJobId = latestJob.id || '';
            if (doneJobId && localStorage.getItem('ign_last_refreshed_done_job_id') !== doneJobId) {
              localStorage.setItem('ign_last_refreshed_done_job_id', doneJobId);
              await this.refreshData({ silent: true });
            }
          }
        }
      } catch (e) {
        if (e.status === 401) {
          clearInterval(this.jobPollingTimer);
          this.jobPollingTimer = null;
          this.activeJob = null;
          this.activeJobs = [];
          this.activeJobId = '';
          localStorage.removeItem('ign_active_job_id');
          return;
        }
      }
      if (startTimer && !this.jobPollingTimer) {
        this.jobPollingTimer = setInterval(() => this.pollTranslationJobs(false), 5000);
      }
    },

    async restoreActiveJob() {
      if (!this.shouldUseServerApi()) return;
      await this.pollTranslationJobs(true);
    },

    async submitRequest() {
      if (this.selected.length === 0 || this.translationSubmitting) return;
      this.translationSubmitting = true;
      try {
        const date = this.data.date;
        const selIds = [...this.selected].map(x => Number(x)).sort((a,b) => a-b);
        if (ServerAPI.enabledByHost()) {
          try {
            await this.submitRequestWithServerApi(date, selIds);
            return;
          } catch (apiError) {
            if (apiError.status === 401) {
              localStorage.removeItem('ign_api_token');
              this.showSettings = true;
              this.flash('请先登录服务器账号，再提交翻译', 5000);
              return;
            }
            throw apiError;
          }
        }
        // Build URL map so heartbeat can match by URL even if IDs shift
        const requested_articles = selIds.map(id => {
          const art = this.data.articles.find(a => a.id === id);
          return art ? {
            id,
            url: art.url,
            en_title: art.en_title,
            cn_title: art.cn_title,
            publish_time_cn: art.publish_time_cn || art.pub_date || art.pubDate_cst || ''
          } : { id };
        });
        const path = `data/${date}/requests.json`;
        let existing = { requested_ids: [], requested_articles: [] };
        try {
          const fresh = await GH.getFile(path);
          if (fresh?.content) existing = JSON.parse(fresh.content);
        } catch (_) {
          // First request for a date may not have a file yet.
        }

        const mergedArticles = new Map();
        for (const item of existing.requested_articles || []) {
          const key = item.url || `id:${Number(item.id)}`;
          if (key) mergedArticles.set(key, item);
        }
        for (const item of requested_articles) {
          const key = item.url || `id:${Number(item.id)}`;
          if (key) mergedArticles.set(key, item);
        }
        const mergedIds = [...new Set([
          ...(existing.requested_ids || []).map(Number),
          ...selIds
        ])].filter(Number.isFinite).sort((a, b) => a - b);
        const payload = {
          date,
          requested_ids: mergedIds,
          requested_articles: [...mergedArticles.values()],
          requested_at: new Date().toISOString()
        };
        await GH.putFile(path, JSON.stringify(payload, null, 2),
          `request translation for ${date}: ${selIds.join(',')}`);

        // The request is already durable at this point. Reflect that locally
        // before triggering optional automation so the pool appears at once.
        for (const id of selIds) {
          const a = this.data.articles.find(x => Number(x.id) === id);
          if (a && a.translation_status !== 'done') a.translation_status = 'requested';
        }
        this.selected = [];
      this.selectedUrls = [];
      this.saveState();
        // Server updates failure state atomically with the request.
        const apiFulltext = this.isApiMode('fulltext_translator');
        if (apiFulltext) {
          const saved = await this.saveAutomationConfig();
          try {
            if (!saved) throw new Error('自动化配置保存失败');
            await GH.dispatchWorkflow('api-translation.yml', this.apiTranslationInputs());
            const summary = this.apiTranslationSummary();
            this.flash(`✅ 已进入翻译池 ${selIds.length} 篇，API Actions 已开始处理${summary ? '，本次使用 ' + summary : ''}`);
          } catch (dispatchError) {
            this.flash(`⚠️ 已进入翻译池 ${selIds.length} 篇，但立即触发失败，将由定时任务继续处理：${dispatchError.message}`, 6500);
          }
        } else {
          this.flash(`✅ 已进入翻译池 ${selIds.length} 篇，等待${this.fulltextQueueOwner()}处理`);
        }
      } catch (e) {
        this.flash('提交失败：' + (e?.message || '服务器连接失败，请重试'), 6500);
      } finally {
        this.translationSubmitting = false;
      }
    },

    async clearSelectedTranslationFailures(date, ids) {
      if (!ids?.length) return;
      const failPath = `data/${date}/translation_failures.json`;
      try {
        const fresh = await GH.getFile(failPath);
        if (!fresh) return;
        const data = JSON.parse(fresh.content);
        const items = data.items || {};
        let changed = false;
        for (const id of ids) {
          if (items[String(id)]) {
            delete items[String(id)];
            changed = true;
          }
        }
        if (!changed) return;
        data.items = items;
        data.updated_at = new Date().toISOString();
        await GH.putFile(failPath, JSON.stringify(data, null, 2), `translation failures: retry ${ids.join(',')}`);
      } catch (_) {
        // 失败记录只是显示层，不能阻断提交翻译。
      }
    },

    flash(msg, ms = 2500) {
      this.toast = msg;
      setTimeout(() => { this.toast = ''; }, ms);
    },

    // ---- 全局搜索 ----
    runGlobalSearch() {
      clearTimeout(this.searchTimer);
      const q = this.searchQuery.trim().toLowerCase();
      if (!q) { this.searchResults = []; return; }
      this.searchLoading = true;
      this.searchTimer = setTimeout(async () => {
        try {
          // 首次加载历史总索引
          if (!this.searchCache) {
            const histRes = await fetch('data/index-list.json?t=' + Date.now());
            const hist = histRes.ok ? await histRes.json() : [];
            // 只扫近 14 天
            const recent = hist.slice(0, 14);
            const pages = await Promise.all(recent.map(async (d) => {
              try {
                const r = await fetch(`data/${d.date}/index.json?t=${Date.now()}`);
                if (!r.ok) return [];
                const j = await r.json();
                return j.articles.map(a => ({ ...a, date: d.date }));
              } catch (_) { return []; }
            }));
            this.searchCache = pages.flat();
          }
          // 在总索引里模糊q查 cn_title/en_title/summary/category
          const results = [];
          for (const a of this.searchCache) {
            const fields = [a.cn_title, a.en_title, a.summary || '', a.category || ''].join(' ・ ').toLowerCase();
            if (fields.includes(q)) {
              results.push({
                date: a.date, id: a.id, cn_title: a.cn_title, en_title: a.en_title,
                category: a.category, matchedSnippet: ''
              });
            }
          }
          this.searchResults = results.slice(0, 50);
        } catch (e) {
          console.error(e);
        } finally {
          this.searchLoading = false;
        }
      }, 200);
    },

    highlightMatch(text) {
      if (!text) return '';
      const q = this.searchQuery.trim();
      if (!q) return this.escapeHtml(text);
      const safe = this.escapeHtml(text);
      const re = new RegExp('(' + q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'gi');
      return safe.replace(re, '<mark class="bg-amber-200">$1</mark>');
    },
    escapeHtml(s) {
      return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    },

    // ---- 全局待确认词库 ----
    async loadGlobalPending() {
      if (!this.data) return;
      const pending = [];
      const seen = new Set();
      const translated = this.data.articles.filter(a => a.translation_status === 'done');
      // 并发拉取所有译文
      await Promise.all(translated.map(async (a) => {
        const padded = String(a.id).padStart(2, '0');
        try {
          const res = await fetch(`data/${this.data.date}/translations/${padded}.json?t=${Date.now()}`);
          if (!res.ok) return;
          const tr = await res.json();
          if (Array.isArray(tr.pending_dict) && tr.pending_dict.length > 0) {
            const articleCandidates = Array.isArray(a.pending_dict)
              ? a.pending_dict.map(item => normalizeDictCandidate(item)).filter(item => item.en)
              : [];
            for (const rawCandidate of tr.pending_dict) {
              const rawEnglish = typeof rawCandidate === 'string'
                ? rawCandidate.trim()
                : String(rawCandidate?.en || '').trim();
              const indexed = articleCandidates.find(item => item.en.toLowerCase() === rawEnglish.toLowerCase());
              const c = normalizeDictCandidate(rawCandidate, indexed || {});
              if (!c.en) continue;
              const candidateKey = `${a.id}|${c.en.toLowerCase()}|${c.cat}`;
              if (seen.has(candidateKey)) continue;
              seen.add(candidateKey);
              const articleTitle = String(a.cn_title || a.en_title || `文章 #${a.id}`);
              pending.push({
                ...c,
                _articleId: a.id,
                _articleTitle: articleTitle.length > 16 ? articleTitle.slice(0,16)+'…' : articleTitle
              });
            }
          }
        } catch (_) {}
      }));
      this.globalPending = pending;
    },

    approveGlobalPending(idx) {
      const c = this.globalPending[idx];
      if (!c.en || !c.cn) {
        this.flash('❌ 译名不能为空', 3000);
        return;
      }
      if (!GH.canUseServer()) {
        this.flash('请先登录服务器账号', 4000);
        return;
      }
      const candidate = normalizeApprovedDictCandidate(c);
      this.globalPending.splice(idx, 1);
      this.flash(`入库中: ${candidate.en} → ${candidate.cn}`);
      this.pendingQueue.push({ type: 'approve', candidate });
      this.processGlobalQueue();
    },

    ignoreGlobalPending(idx) {
      const c = this.globalPending[idx];
      this.globalPending.splice(idx, 1);
      if (!GH.canUseServer()) return;
      this.pendingQueue.push({ type: 'ignore', candidate: c });
      this.processGlobalQueue();
    },

    approveAllGlobal() {
      if (!GH.canUseServer()) {
        this.flash('请先登录服务器账号', 4000);
        return;
      }
      const candidates = this.globalPending
        .filter(c => c.en && c.cn)
        .map(c => normalizeApprovedDictCandidate(c));
      this.globalPending = this.globalPending.filter(c => !c.en || !c.cn);
      if (!candidates.length) {
        this.flash('请先填写至少一个候选译名', 3500);
        return;
      }
      this.flash(`入库中: ${candidates.length} 条...`);
      for (const c of candidates) this.pendingQueue.push({ type: 'approve', candidate: c });
      this.processGlobalQueue();
    },

    ignoreAllGlobal() {
      const all = [...this.globalPending];
      this.globalPending = [];
      if (!GH.canUseServer()) return;
      for (const c of all) this.pendingQueue.push({ type: 'ignore', candidate: c });
      this.processGlobalQueue();
    },

    async processGlobalQueue() {
      if (this.pendingProcessing) return;
      this.pendingProcessing = true;
      let activeBatch = [];
      try {
        while (this.pendingQueue.length > 0) {
          // 批量拿出队列里全部任务
          const batch = this.pendingQueue.splice(0, this.pendingQueue.length);
          activeBatch = batch;
          const approves = batch.filter(x => x.type === 'approve').map(x => x.candidate);
          // 1. 批量入库
          if (approves.length > 0) {
            await this.batchApproveDict(approves);
          }
          // 2. 按文章分组更新各自的 pending_dict
          const byArticle = {};
          for (const item of batch) {
            const aid = item.candidate._articleId;
            if (!byArticle[aid]) byArticle[aid] = [];
            byArticle[aid].push(item.candidate);
          }
          for (const [aid, removed] of Object.entries(byArticle)) {
            await this.removeFromArticlePending(parseInt(aid), removed);
          }
          activeBatch = [];
        }
        if (this.globalPending.length === 0) {
          this.flash('✅ 全部处理完成');
        }
      } catch (e) {
        const existing = new Set(this.globalPending.map(c => [c._articleId, c.en, c.cat || c.category || 'terms'].join('|')));
        for (const item of activeBatch) {
          const c = item.candidate;
          const key = [c._articleId, c.en, c.cat || c.category || 'terms'].join('|');
          if (!existing.has(key)) { this.globalPending.push(c); existing.add(key); }
        }
        this.flash('❌ 后台保存失败：' + e.message, 5000);
      } finally {
        this.pendingProcessing = false;
      }
    },

    async batchApproveDict(approves) {
      const msg = approves.length === 1
        ? `dict: approve ${approves[0].en} → ${approves[0].cn}`
        : `dict: approve ${approves.length} entries (global panel)`;
      await GH.writeDictTerms(approves, msg);
    },

    async removeFromArticlePending(articleId, removedCandidates) {
      const padded = String(articleId).padStart(2, '0');
      const path = `data/${this.data.date}/translations/${padded}.json`;
      const fresh = await GH.getFile(path);
      if (!fresh || typeof fresh.content !== 'string' || !fresh.content.trim()) {
        throw new Error(`无法读取文章 #${articleId} 的译文，词库已保存但候选尚未移除`);
      }
      const data = JSON.parse(fresh.content);
      // 从 pending_dict 里移除这些候选（按 en+cat 匹配）
      const removeSet = new Set(removedCandidates.map(c => {
        const item = normalizeDictCandidate(c);
        return `${item.en}|${item.cat}`;
      }));
      data.pending_dict = (data.pending_dict || []).filter(
        c => {
          const item = normalizeDictCandidate(c);
          return !removeSet.has(`${item.en}|${item.cat}`);
        }
      );

      // ✨ 新：即时替换段落里的译文
      let replacedCount = 0;
      const replacements = [];
      for (const c of removedCandidates) {
        // 只处理被批准的（有 cn 且 en !== cn）
        if (!c.cn || c.cn === c.en) continue;
        replacements.push({ en: c.en, cn: c.cn });
      }
      // 按长度降序，避免短名覆盖长名的一部分
      replacements.sort((a, b) => b.en.length - a.en.length);

      if (replacements.length > 0 && Array.isArray(data.paragraphs)) {
        for (const para of data.paragraphs) {
          if (!para.cn) continue;
          const before = para.cn;
          for (const r of replacements) {
            // 只替换 cn 里还是原英文的地方，避免中文已绑定的文本被重复覆写
            // 用不能是单词边界（中文没有 \b），用 split-join 避免 regex 转义
            para.cn = para.cn.split(r.en).join(r.cn);
          }
          if (para.cn !== before) replacedCount++;
        }
        // 同时替换标题和摘要
        if (data.cn_title) {
          for (const r of replacements) data.cn_title = data.cn_title.split(r.en).join(r.cn);
        }
        if (data.summary) {
          for (const r of replacements) data.summary = data.summary.split(r.en).join(r.cn);
        }
      }

      const msg = replacedCount > 0
        ? `pending_dict: applied ${replacements.length} terms in #${articleId} (${replacedCount} paragraphs)`
        : `pending_dict: clear processed for #${articleId}`;
      await GH.putFile(path, JSON.stringify(data, null, 2), msg);
    },
  };
}

window.appData = appData;

// ---- Disable stale PWA cache on the private server build ----
// The app is data-heavy and server-backed now. A stale Service Worker can make
// iOS home-screen/Safari sessions show old shells or null fetch responses.
if ('serviceWorker' in navigator) {
  window.addEventListener('load', async () => {
    try {
      const registrations = await navigator.serviceWorker.getRegistrations();
      await Promise.all(registrations.map((registration) => registration.unregister()));
      if (window.caches) {
        const keys = await caches.keys();
        await Promise.all(keys.filter((key) => key.startsWith('ign-daily-')).map((key) => caches.delete(key)));
      }
      console.log('SW disabled and old IGN Daily caches cleared');
    } catch (err) {
      console.warn('SW cleanup failed:', err);
    }
  });
}
