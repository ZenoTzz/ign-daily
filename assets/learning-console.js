function learningConsole() {
  return {
    tab: 'week',
    loading: true,
    error: '',
    toast: '',
    query: '',
    weekly: null,
    activeRules: [],
    observations: { active: [], archived: [] },
    history: [],
    feedback: {},
    latestWeekId: '',
    refreshing: false,
    exemplarKind: 'all',
    exemplarQuery: '',
    exemplarCounts: { title: 0, paragraph: 0 },
    titleExemplars: [],
    paragraphExemplars: [],

    async fetchJson(path, fallback = null) {
      const file = await GH.getFile(path);
      if (!file?.content) return fallback;
      return JSON.parse(file.content);
    },

    async init() {
      this.loading = true;
      this.error = '';
      try {
        if (GH.canUseServer()) {
          await ServerAPI.me();
        }
        const [weekly, active, observations, index] = await Promise.all([
          this.fetchJson('data/learning/weekly/latest.json'),
          this.fetchJson('data/learning/active-rules.json', { rules: [] }),
          this.fetchJson('data/learning/observations.json', { active: [], archived: [] }),
          this.fetchJson('data/learning/weekly/_index.json', { weeks: [] }),
        ]);
        this.weekly = weekly;
        this.activeRules = active?.rules || [];
        this.observations = observations || { active: [], archived: [] };
        const summaries = index?.summaries || {};
        this.latestWeekId = index?.latest || weekly?.week_id || '';
        this.history = (index?.weeks || []).slice().reverse().map(weekId => summaries[weekId] || { week_id: weekId, summary: {} });
        if (weekly?.week_id) {
          this.feedback = await this.fetchJson(`data/learning/weekly/${weekly.week_id}_feedback.json`, {}) || {};
        }
        await this.loadExemplars();
        if (!weekly) this.error = '服务器上尚未生成学习周报。';
      } catch (error) {
        this.weekly = null;
        this.activeRules = [];
        this.observations = { active: [], archived: [] };
        this.history = [];
        if (error?.status === 401) {
          this.error = '请点击本页的“登录账号”，登录后即可读取学习数据。';
        } else if (error?.status === 403) {
          this.error = '当前账号无权读取学习数据。';
        } else {
          this.error = `学习数据读取失败：${error?.message || '未知错误'}`;
        }
      } finally {
        this.loading = false;
      }
    },

    get decisions() { return this.weekly?.decisions || this.weekly?.candidates || []; },
    get conflicts() { return this.weekly?.conflicts || []; },
    get dictionaryCandidates() { return this.weekly?.dictionary_candidates || []; },
    get weekSummary() { return this.weekly?.summary || {}; },
    get readOnlyHistory() { return Boolean(this.weekly?.week_id && this.latestWeekId && this.weekly.week_id !== this.latestWeekId); },
    get weekRange() {
      const range = this.weekly?.range || {};
      return range.start && range.end ? `${range.start.replaceAll('-', '.')} — ${range.end.replaceAll('-', '.')}` : '日期范围待生成';
    },

    filtered(items) {
      const q = this.query.trim().toLowerCase();
      if (!q) return items || [];
      return (items || []).filter(item => [item.title, item.rule, item.scope, item.category].join(' ').toLowerCase().includes(q));
    },

    async selectWeek(weekId) {
      const report = await this.fetchJson(`data/learning/weekly/${weekId}.json`);
      if (!report) return this.flash('无法读取这份历史周报。');
      this.weekly = report;
      this.feedback = await this.fetchJson(`data/learning/weekly/${weekId}_feedback.json`, {}) || {};
      this.tab = 'week';
      window.scrollTo({ top: 0, behavior: 'smooth' });
    },

    async loadExemplars() {
      if (!GH.canUseServer()) return;
      try {
        const qs = new URLSearchParams({
          kind: this.exemplarKind || 'all',
          q: (this.exemplarQuery || '').trim(),
          limit: '40',
        });
        const res = await ServerAPI.request(`/learning/exemplars?${qs.toString()}`);
        this.exemplarCounts = res.counts || { title: 0, paragraph: 0 };
        this.titleExemplars = res.title_exemplars || [];
        this.paragraphExemplars = res.paragraph_exemplars || [];
      } catch (_) {}
    },

    async refreshLearning() {
      if (!GH.canUseServer()) return this.flash('需要登录后才能刷新服务器学习状态。');
      this.refreshing = true;
      try {
        const res = await ServerAPI.request('/learning/run', { method: 'POST' });
        await this.init();
        this.flash(`已刷新：标题示范 ${res.title_exemplars} 条、段落示范 ${res.paragraph_exemplars} 条、待审词条 ${res.pending_dict_candidates} 条。`);
      } catch (error) {
        this.flash(`刷新失败：${error.message}`);
      } finally {
        this.refreshing = false;
      }
    },

    async reviewDictCandidate(cand, action) {
      if (!cand?.id) return;
      try {
        await ServerAPI.request('/dict/candidates/batch', {
          method: 'POST',
          body: JSON.stringify({ action, ids: [cand.id] }),
        });
        await ServerAPI.request('/learning/run', { method: 'POST' });
        await this.init();
        this.flash(action === 'approve' ? `已采纳“${cand.en} → ${cand.cn}”入正式词库` : `已驳回候选“${cand.en}”`);
      } catch (error) {
        this.flash(`操作失败：${error.message}`);
      }
    },

    async saveDecision(rule, decision) {
      if (this.readOnlyHistory && decision !== 'archive') return this.flash('历史周报是只读快照。');
      if (!rule?.id) return;
      if (decision === 'archive' && !window.confirm(`确定停用并归档规则“${rule.title || rule.id}”？`)) return;
      const messages = {
        accept: '采纳，进入长期规则。',
        reject: '否定，这不是我的长期偏好。',
        observe: '暂缓，继续观察。',
        archive: '人工停用归档。',
      };
      let text = messages[decision] || '';
      if (decision === 'limit') {
        text = window.prompt('请写明这条规则适用的文章类型或语境：', this.feedback[rule.id] || '限定：仅适用于');
        if (!text?.trim()) return;
      }
      try {
        if (GH.canUseServer()) {
          await ServerAPI.request('/learning/decisions', {
            method: 'POST',
            body: JSON.stringify({
              rule_id: rule.id,
              decision,
              note: text,
              week_id: this.weekly?.week_id || '',
            }),
          });
          await this.init();
          this.flash(decision === 'archive' ? '规则已停用并归档。' : '决定已立即生效并同步到活跃规则。');
        } else {
          this.feedback[rule.id] = text;
          await GH.putFile(
            `data/learning/weekly/${this.weekly.week_id}_feedback.json`,
            JSON.stringify(this.feedback, null, 2),
            `weekly learning feedback ${this.weekly.week_id}: ${rule.id}`,
          );
          this.flash('决定已保存。');
        }
      } catch (error) {
        this.flash(`保存失败：${error.message}`);
      }
    },

    flash(message) {
      this.toast = message;
      window.clearTimeout(this._toastTimer);
      this._toastTimer = window.setTimeout(() => { this.toast = ''; }, 2600);
    },
  };
}
