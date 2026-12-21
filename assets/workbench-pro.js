/**
 * IGN Daily Workbench Pro — 300x Editorial Velocity Layer
 * - Local media proxy acceleration for *.ignimgs.com thumbnails
 * - Automatic hot-topic clustering & Hermes triage badges
 * - Keyboard-first navigation (J/K/X/P/T/Enter/Cmd+K/?)
 * - Slide-over quick source preview drawer
 * - One-click Source Rescue modal (retry fetch or manual paste)
 * - Real-time SSE job stream + Live Ops Health / Hermes MCP status
 */
(function () {
  if (typeof window === 'undefined') return;

  function mediaProxyUrl(rawUrl) {
    const u = String(rawUrl || '').trim();
    if (!u) return '';
    if (u.startsWith('/api/media/proxy')) return u;
    if (/^https:\/\/(?:[a-z0-9-]+\.)?ignimgs\.com\//i.test(u)) {
      return '/api/media/proxy?url=' + encodeURIComponent(u);
    }
    return u;
  }
  window.ignMediaProxyUrl = mediaProxyUrl;

  const TOPIC_RULES = [
    { key: 'GTA 6', re: /\bgta\s*(?:6|vi)\b|grand theft auto\s*(?:6|vi)|侠盗猎车手\s*6/i },
    { key: 'PlayStation', re: /\b(?:playstation|ps5|ps6|sony|索尼|psn)\b/i },
    { key: 'Nintendo', re: /\b(?:nintendo|switch\s*2?|zelda|mario|pokemon|任天堂|宝可梦)\b/i },
    { key: 'Xbox', re: /\b(?:xbox|game pass|microsoft gaming|微软)\b/i },
    { key: 'Marvel / DC', re: /\b(?:marvel|avengers|spider-man|batman|superman|dc\b|漫威|复仇者|蝙蝠侠)\b/i },
    { key: '评测', re: /评测|\breview\b/i },
    { key: '影视剧', re: /电影|剧集|\bmovie\b|\btrailer\b|\bseason\b|\bhbo\b|\bnetflix\b/i },
  ];

  function detectCluster(art) {
    if (art && art.topic_cluster) return String(art.topic_cluster).trim();
    const hay = `${art?.en_title || ''} ${art?.cn_title || ''} ${art?.category || ''}`;
    for (const rule of TOPIC_RULES) {
      if (rule.re.test(hay)) return rule.key;
    }
    return '';
  }

  function showToast(msg, ms = 2600) {
    let el = document.querySelector('.wb-toast');
    if (!el) {
      el = document.createElement('div');
      el.className = 'wb-toast';
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.style.display = 'block';
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.style.display = 'none'; }, ms);
  }

  function getAlpineState() {
    const root = document.querySelector('[x-data="appData()"]');
    if (!root) return null;
    if (window.Alpine && typeof window.Alpine.$data === 'function') {
      try { return window.Alpine.$data(root); } catch (_) {}
    }
    return root._x_dataStack ? root._x_dataStack[0] : null;
  }

  let activeCluster = '';
  let focusedIndex = -1;
  let sseSource = null;
  let cachedHealth = null;

  function isEditableTarget(el) {
    if (!el) return false;
    const tag = (el.tagName || '').toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
  }

  function proxyVisibleThumbnails() {
    document.querySelectorAll('.queue-thumb img[src*="ignimgs.com"]').forEach(img => {
      const orig = img.getAttribute('src');
      if (!orig || orig.startsWith('/api/media/proxy')) return;
      img.dataset.origSrc = orig;
      img.onerror = function () {
        if (this.dataset.origSrc && this.src.includes('/api/media/proxy')) {
          this.src = this.dataset.origSrc;
          this.onerror = () => { this.parentElement?.classList.add('empty'); this.style.display = 'none'; };
        } else {
          this.parentElement?.classList.add('empty');
          this.style.display = 'none';
        }
      };
      img.src = mediaProxyUrl(orig);
    });
  }

  function applyClusterFilter() {
    const state = getAlpineState();
    const rows = Array.from(document.querySelectorAll('.queue-row[data-article-id]'));
    const byId = new Map((state?.data?.articles || []).map(a => [Number(a.id), a]));
    rows.forEach(row => {
      const id = Number(row.dataset.articleId);
      const art = byId.get(id);
      if (!art) return;
      const cluster = detectCluster(art);
      const hidden = activeCluster && cluster !== activeCluster;
      row.style.display = hidden ? 'none' : '';

      // Inject priority & source-rescue badges cleanly once
      const kicker = row.querySelector('.queue-kicker');
      if (kicker) {
        if (art.triage_priority && !kicker.querySelector('.wb-priority-badge')) {
          const b = document.createElement('span');
          b.className = `wb-priority-badge wb-priority-${art.triage_priority}`;
          b.textContent = `${art.triage_priority}级`;
          kicker.appendChild(b);
        }
        const needsRescue = art.source_status === 'failed';
        const existingChip = kicker.querySelector('.wb-rescue-chip');
        if (needsRescue && !existingChip) {
          const chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'wb-rescue-chip';
          chip.textContent = '🚑 急救抓源';
          chip.title = '一键重试抓取或粘贴英文原文入库';
          chip.addEventListener('click', ev => {
            ev.stopPropagation();
            openRescueModal(art);
          });
          kicker.appendChild(chip);
        } else if (!needsRescue && existingChip) {
          existingChip.remove();
        }
      }
    });
    proxyVisibleThumbnails();
  }

  function renderProBar() {
    const toolbar = document.querySelector('.queue-toolbar');
    const state = getAlpineState();
    if (!toolbar || !state?.data?.articles) return;
    let bar = document.getElementById('wbProBar');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'wbProBar';
      bar.className = 'wb-pro-bar';
      toolbar.parentNode.insertBefore(bar, toolbar);
    }

    const arts = state.data.articles || [];
    const counts = new Map();
    let failedCount = 0;
    for (const a of arts) {
      const c = detectCluster(a);
      if (c) counts.set(c, (counts.get(c) || 0) + 1);
      if (a.source_status === 'failed') failedCount++;
    }
    const sorted = Array.from(counts.entries()).sort((a, b) => b[1] - a[1]).slice(0, 7);

    const clusterHtml = [
      `<button type="button" class="wb-cluster-pill ${activeCluster === '' ? 'active' : ''}" data-cluster="">全部话题 <small>${arts.length}</small></button>`,
      ...sorted.map(([k, n]) => `<button type="button" class="wb-cluster-pill ${activeCluster === k ? 'active' : ''}" data-cluster="${k}">${k} <small>${n}</small></button>`),
    ].join('');

    const healthLabel = cachedHealth
      ? `🟢 源 ${cachedHealth.today.sources_cached}/${cachedHealth.today.total} · 余 ${cachedHealth.disk.free_gb}G`
      : '🛰️ 系统与 Hermes';

    bar.innerHTML = `
      <div class="wb-pro-clusters">${clusterHtml}</div>
      <div class="wb-pro-actions">
        ${failedCount > 0 ? `<button type="button" class="wb-pro-btn warn" id="wbRescueAllBtn">🚑 ${failedCount} 篇抓源失败</button>` : ''}
        <button type="button" class="wb-pro-btn ok" id="wbHealthBtn">${healthLabel}</button>
        <button type="button" class="wb-pro-btn" id="wbCmdBtn">命令面板 <span class="wb-pro-kbd">⌘K</span></button>
        <button type="button" class="wb-pro-btn" id="wbHelpBtn" title="键盘快捷键"><span class="wb-pro-kbd">?</span></button>
      </div>
    `;

    bar.querySelectorAll('.wb-cluster-pill').forEach(btn => {
      btn.addEventListener('click', () => {
        activeCluster = btn.dataset.cluster || '';
        renderProBar();
        applyClusterFilter();
      });
    });
    const rescueBtn = document.getElementById('wbRescueAllBtn');
    if (rescueBtn) {
      rescueBtn.addEventListener('click', () => {
        const firstBad = arts.find(a => a.source_status === 'failed');
        if (firstBad) openRescueModal(firstBad);
      });
    }
    document.getElementById('wbHealthBtn')?.addEventListener('click', openHealthModal);
    document.getElementById('wbCmdBtn')?.addEventListener('click', openCommandPalette);
    document.getElementById('wbHelpBtn')?.addEventListener('click', openShortcutModal);
    applyClusterFilter();
  }

  function closeOverlays() {
    document.querySelectorAll('.wb-overlay').forEach(n => n.remove());
  }

  async function openQuickPreview(art) {
    closeOverlays();
    const state = getAlpineState();
    const date = state?.data?.date || state?.currentDate;
    const overlay = document.createElement('div');
    overlay.className = 'wb-overlay';
    overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });

    const cover = art.cover_image ? mediaProxyUrl(art.cover_image) : '';
    overlay.innerHTML = `
      <div class="wb-drawer" role="dialog" aria-label="文章速览">
        <div class="wb-drawer-head">
          <div>
            <small style="color:#94a3b8">#${String(art.id).padStart(2, '0')} · ${art.category || 'IGN'} · ${art.publish_time_cn || ''}</small>
            <h3 style="margin:4px 0 0;font-size:16px">${escapeHtml(art.cn_title || art.en_title)}</h3>
          </div>
          <button type="button" class="wb-pro-btn" id="wbCloseDrawer">✕</button>
        </div>
        <div class="wb-drawer-body" id="wbPreviewBody">
          ${cover ? `<img class="wb-drawer-cover" src="${cover}" alt="">` : '<div style="padding:18px;border-radius:10px;background:rgba(245,158,11,.12);color:#fde68a;font-size:12px">⚠️ 暂无头图，可点击下方「急救抓源」补齐。</div>'}
          <div style="font-size:13px;color:#cbd5e1;line-height:1.65">${escapeHtml(art.summary || art.en_title || '')}</div>
          <div style="font-size:12px;color:#94a3b8;border-top:1px solid rgba(255,255,255,.08);padding-top:10px" id="wbSourceBox">正在读取缓存英文原文…</div>
        </div>
        <div class="wb-drawer-foot">
          <button type="button" class="wb-pro-btn warn" id="wbPrevRescue">🚑 急救抓源</button>
          <a class="wb-pro-btn" href="${art.url}" target="_blank" rel="noopener">IGN 原文 ↗</a>
          ${art.translation_status === 'done' || art.translation_status === 'needs_review' ? `<a class="wb-pro-btn ok" href="article.html?date=${encodeURIComponent(date)}&id=${art.id}">打开双语校对台 →</a>` : ''}
          <button type="button" class="wb-pro-btn" style="background:#c81e2b;border-color:#ef4444;color:#fff" id="wbPrevSelect">勾选/取消选中</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    document.getElementById('wbCloseDrawer')?.addEventListener('click', () => overlay.remove());
    document.getElementById('wbPrevRescue')?.addEventListener('click', () => openRescueModal(art));
    document.getElementById('wbPrevSelect')?.addEventListener('click', () => {
      state?.toggleArticleSelection?.(art);
      showToast(state?.selected?.includes(Number(art.id)) ? `已勾选 #${art.id}` : `已取消勾选 #${art.id}`);
    });

    try {
      const pid = String(art.id).padStart(2, '0');
      const res = await fetch(`data/${date}/sources/${pid}.json?t=${Date.now()}`, { cache: 'no-store' });
      const box = document.getElementById('wbSourceBox');
      if (!box) return;
      if (res.ok) {
        const src = await res.json();
        const paras = (src.paragraphs_en || []).slice(0, 8);
        box.innerHTML = `<strong style="color:#fff;display:block;margin-bottom:6px">英文原文缓存（共 ${(src.paragraphs_en || []).length} 段 · ${escapeHtml(src.extractor_version || '')}）</strong>` +
          paras.map(p => `<p style="margin:0 0 8px;color:#cbd5e1;line-height:1.6">${escapeHtml(p)}</p>`).join('');
      } else {
        box.innerHTML = '<span style="color:#fca5a5">尚未缓存英文原文（HTTP ' + res.status + '），点击下方「急救抓源」一键补回。</span>';
      }
    } catch (err) {
      const box = document.getElementById('wbSourceBox');
      if (box) box.textContent = '原文加载失败：' + err.message;
    }
  }

  function openRescueModal(art) {
    closeOverlays();
    const state = getAlpineState();
    const date = state?.data?.date || state?.currentDate;
    const overlay = document.createElement('div');
    overlay.className = 'wb-overlay center';
    overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });
    overlay.innerHTML = `
      <div class="wb-modal" role="dialog" aria-label="抓源急救">
        <div class="wb-modal-head">
          <div>
            <h3 style="margin:0;font-size:15px">🚑 抓源与头图急救 · #${String(art.id).padStart(2, '0')}</h3>
            <small style="color:#94a3b8">${escapeHtml(art.en_title || art.cn_title || '')}</small>
          </div>
          <button type="button" class="wb-pro-btn" id="wbCloseModal">✕</button>
        </div>
        <div class="wb-modal-body">
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <button type="button" class="wb-pro-btn ok" id="wbRetryFetchBtn">🔄 立即用海外多源 FeedBurner 重抓</button>
            <a class="wb-pro-btn" href="${art.url}" target="_blank" rel="noopener">打开 IGN 原文复制 ↗</a>
          </div>
          <div style="border-top:1px solid rgba(255,255,255,.1);padding-top:12px">
            <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:6px">如果文章已滚出 RSS 窗口，可直接粘贴英文正文（支持自动分段入库）：</label>
            <textarea class="wb-textarea" id="wbManualBody" placeholder="把 IGN 英文正文粘贴到这里…"></textarea>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:6px">可选：头图链接（https://...）</label>
            <input type="url" class="wb-input" id="wbManualCover" value="${escapeHtml(art.cover_image || '')}" placeholder="https://assets-prd.ignimgs.com/...">
          </div>
          <div id="wbRescueMsg" style="font-size:12px;color:#fde68a"></div>
        </div>
        <div class="wb-drawer-foot">
          <button type="button" class="wb-pro-btn" id="wbCancelRescue">取消</button>
          <button type="button" class="wb-pro-btn" style="background:#c81e2b;border-color:#ef4444;color:#fff" id="wbSaveManualBtn">💾 保存原文并恢复头图</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    document.getElementById('wbCloseModal')?.addEventListener('click', () => overlay.remove());
    document.getElementById('wbCancelRescue')?.addEventListener('click', () => overlay.remove());

    document.getElementById('wbRetryFetchBtn')?.addEventListener('click', async () => {
      const msg = document.getElementById('wbRescueMsg');
      msg.textContent = '正在从海外多源 FeedBurner 重抓…';
      try {
        await window.ServerAPI.request(`/articles/${encodeURIComponent(date)}/${art.id}/source`, {
          method: 'POST',
          body: JSON.stringify({ mode: 'retry' }),
        });
        showToast(`✅ #${art.id} 原文与头图重抓成功！`);
        overlay.remove();
        state?.refreshData?.();
      } catch (err) {
        msg.textContent = '⚠️ ' + (err.message || err);
      }
    });

    document.getElementById('wbSaveManualBtn')?.addEventListener('click', async () => {
      const body = document.getElementById('wbManualBody').value.trim();
      const cover = document.getElementById('wbManualCover').value.trim();
      const msg = document.getElementById('wbRescueMsg');
      if (body.length < 80) {
        msg.textContent = '请粘贴至少 80 个字符的英文正文。';
        return;
      }
      msg.textContent = '正在写入源码缓存与索引…';
      try {
        await window.ServerAPI.request(`/articles/${encodeURIComponent(date)}/${art.id}/source`, {
          method: 'POST',
          body: JSON.stringify({ mode: 'manual', body_en: body, cover_image: cover }),
        });
        showToast(`✅ #${art.id} 已手工入库，现在可以直接勾选翻译！`);
        overlay.remove();
        state?.refreshData?.();
      } catch (err) {
        msg.textContent = '❌ 保存失败：' + (err.message || err);
      }
    });
  }

  async function openHealthModal() {
    closeOverlays();
    const overlay = document.createElement('div');
    overlay.className = 'wb-overlay center';
    overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });
    overlay.innerHTML = `
      <div class="wb-modal" role="dialog" aria-label="系统运维与 Hermes 接入状态">
        <div class="wb-modal-head">
          <h3 style="margin:0;font-size:15px">🛰️ 生产健康总览 & Hermes Agent MCP v2</h3>
          <button type="button" class="wb-pro-btn" id="wbCloseHealth">✕</button>
        </div>
        <div class="wb-modal-body" id="wbHealthBody">正在查询服务器实时健康数据…</div>
      </div>
    `;
    document.body.appendChild(overlay);
    document.getElementById('wbCloseHealth')?.addEventListener('click', () => overlay.remove());
    try {
      const h = await window.ServerAPI.request('/ops/health');
      cachedHealth = h;
      const b = h.latest_backup;
      document.getElementById('wbHealthBody').innerHTML = `
        <div class="wb-health-grid">
          <div class="wb-health-card"><small>当前新闻日</small><strong>${escapeHtml(h.news_date)}</strong></div>
          <div class="wb-health-card"><small>原文缓存 / 总数</small><strong>${h.today.sources_cached} / ${h.today.total}</strong></div>
          <div class="wb-health-card"><small>头图就绪</small><strong>${h.today.covers_ready} / ${h.today.total}</strong></div>
          <div class="wb-health-card"><small>已翻译全文</small><strong>${h.today.translated}</strong></div>
          <div class="wb-health-card"><small>磁盘可用</small><strong>${h.disk.free_gb} GB</strong></div>
          <div class="wb-health-card"><small>图片缓存文件</small><strong>${h.media_cache_files} 张</strong></div>
        </div>
        <div class="wb-health-card" style="font-size:12px;line-height:1.7">
          <small>每日同机备份</small>
          ${b ? `✅ 最新备份：<code>${escapeHtml(b.name)}</code>（${b.size_mb} MB，${b.age_hours} 小时前，${escapeHtml(b.mtime_cn)}）` : '⚠️ 尚未检测到备份归档'}
        </div>
        <div class="wb-health-card" style="font-size:12px;line-height:1.7">
          <small>Hermes Agent 原生 MCP 端点</small>
          <div><code>https://${location.host}/api/mcp</code>（支持 Streamable HTTP JSON-RPC 2.0 + 读写分离 Scope + 审计日志）</div>
          <div style="color:#94a3b8;margin-top:4px">配套 Skills 位于仓库 <code>hermes/skills/</code>（晨间选题 / 忠实翻译 / 风格学习 / 运维巡检）。</div>
        </div>
      `;
      renderProBar();
    } catch (err) {
      document.getElementById('wbHealthBody').innerHTML = `<div style="color:#fca5a5">${err.status === 401 ? '请先登录管理员账号后查看运维健康状态。' : escapeHtml(err.message)}</div>`;
    }
  }

  function openCommandPalette() {
    closeOverlays();
    const state = getAlpineState();
    const arts = state?.data?.articles || [];
    const overlay = document.createElement('div');
    overlay.className = 'wb-overlay center';
    overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });
    overlay.innerHTML = `
      <div class="wb-modal" role="dialog" aria-label="全局命令面板">
        <div class="wb-modal-head">
          <input type="search" class="wb-input" id="wbCmdInput" placeholder="搜索今日文章、跳转页面或执行动作（Esc 关闭）…" autofocus>
        </div>
        <div class="wb-modal-body" style="padding-top:8px">
          <div class="wb-cmd-list" id="wbCmdList"></div>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    const input = document.getElementById('wbCmdInput');
    const list = document.getElementById('wbCmdList');

    const staticActions = [
      { label: '🔄 刷新当前新闻日数据', hint: '动作', run: () => { overlay.remove(); state?.refreshData?.(); } },
      { label: '🛰️ 查看服务器运维健康 & Hermes MCP 状态', hint: '运维', run: () => openHealthModal() },
      { label: '📖 打开词库管理', hint: '页面', run: () => { location.href = 'dict.html'; } },
      { label: '🧠 打开风格学习周报', hint: '页面', run: () => { location.href = 'learning.html'; } },
      { label: '📊 打开 API 用量看板', hint: '页面', run: () => { location.href = 'usage.html'; } },
      { label: '📅 打开游戏发售日历', hint: '页面', run: () => { location.href = 'calendar.html'; } },
      { label: '⌨️ 查看键盘快捷键说明', hint: '帮助', run: () => openShortcutModal() },
    ];

    function render(q) {
      const kw = (q || '').trim().toLowerCase();
      const items = [];
      for (const act of staticActions) {
        if (!kw || act.label.toLowerCase().includes(kw)) items.push(act);
      }
      for (const a of arts) {
        const title = a.cn_title || a.en_title || '';
        if (!kw || title.toLowerCase().includes(kw) || (a.en_title || '').toLowerCase().includes(kw) || String(a.id) === kw) {
          items.push({
            label: `#${String(a.id).padStart(2, '0')} ${title}`,
            hint: a.translation_status === 'done' ? '已译 · 打开校对' : '速览',
            run: () => {
              if (a.translation_status === 'done' || a.translation_status === 'needs_review') {
                location.href = `article.html?date=${encodeURIComponent(state.data.date)}&id=${a.id}`;
              } else {
                openQuickPreview(a);
              }
            },
          });
        }
      }
      list.innerHTML = '';
      items.slice(0, 18).forEach((it, idx) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'wb-cmd-item' + (idx === 0 ? ' active' : '');
        b.innerHTML = `<span>${escapeHtml(it.label)}</span><small style="color:#94a3b8">${escapeHtml(it.hint)}</small>`;
        b.addEventListener('click', it.run);
        list.appendChild(b);
      });
    }
    input.addEventListener('input', () => render(input.value));
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter') {
        e.preventDefault();
        list.querySelector('.wb-cmd-item')?.click();
      }
    });
    render('');
    setTimeout(() => input.focus(), 20);
  }

  function openShortcutModal() {
    closeOverlays();
    const overlay = document.createElement('div');
    overlay.className = 'wb-overlay center';
    overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });
    overlay.innerHTML = `
      <div class="wb-modal" role="dialog" aria-label="快捷键指南">
        <div class="wb-modal-head">
          <h3 style="margin:0;font-size:15px">⌨️ 工作台极速快捷键</h3>
          <button type="button" class="wb-pro-btn" id="wbCloseHelp">✕</button>
        </div>
        <div class="wb-modal-body" style="font-size:13px;line-height:2">
          <div><span class="wb-pro-kbd">J</span> / <span class="wb-pro-kbd">K</span> — 上下切换焦点文章</div>
          <div><span class="wb-pro-kbd">X</span> — 勾选 / 取消勾选当前焦点文章</div>
          <div><span class="wb-pro-kbd">P</span> — 侧滑速览头图与英文原文缓存</div>
          <div><span class="wb-pro-kbd">Enter</span> — 打开当前焦点文章的双语校对台</div>
          <div><span class="wb-pro-kbd">T</span> — 立即提交已选文章进行全文翻译</div>
          <div><span class="wb-pro-kbd">⌘K</span> / <span class="wb-pro-kbd">Ctrl+K</span> — 打开全局命令与搜索面板</div>
          <div><span class="wb-pro-kbd">Esc</span> — 关闭弹窗或抽屉</div>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    document.getElementById('wbCloseHelp')?.addEventListener('click', () => overlay.remove());
  }

  function escapeHtml(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function visibleRows() {
    return Array.from(document.querySelectorAll('.queue-row[data-article-id]')).filter(r => r.style.display !== 'none');
  }

  function moveFocus(delta) {
    const rows = visibleRows();
    if (!rows.length) return;
    rows.forEach(r => r.classList.remove('wb-kbd-focus'));
    focusedIndex = Math.max(0, Math.min(rows.length - 1, focusedIndex + delta));
    const cur = rows[focusedIndex];
    cur.classList.add('wb-kbd-focus');
    cur.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  function focusedArticle() {
    const rows = visibleRows();
    if (focusedIndex < 0 || focusedIndex >= rows.length) return null;
    const id = Number(rows[focusedIndex].dataset.articleId);
    const state = getAlpineState();
    return (state?.data?.articles || []).find(a => Number(a.id) === id) || null;
  }

  function startSseStream() {
    if (sseSource || typeof EventSource === 'undefined') return;
    const state = getAlpineState();
    if (!state?.apiUser) return;
    try {
      sseSource = new EventSource('/api/jobs/stream?kind=translation&limit=10');
      sseSource.onopen = () => {
        window.__ignJobsSseConnected = true;
      };
      sseSource.addEventListener('jobs', ev => {
        window.__ignJobsSseConnected = true;
        try {
          const payload = JSON.parse(ev.data);
          if (Array.isArray(payload.jobs) && state) {
            const hadActive = (state.activeJobs || []).length > 0;
            const running = payload.jobs.filter(j => j.status === 'queued' || j.status === 'running');
            state.activeJobs = running;
            state.activeJob = running[0] || null;
            if (hadActive && running.length === 0) {
              state.refreshData?.();
            }
          }
        } catch (_) {}
      });
      sseSource.onerror = () => {
        window.__ignJobsSseConnected = false;
        sseSource?.close();
        sseSource = null;
      };
    } catch (_) {}
  }

  async function refreshHealthPill() {
    const state = getAlpineState();
    if (!state?.apiUser || !window.ServerAPI) return;
    try {
      cachedHealth = await window.ServerAPI.request('/ops/health');
      renderProBar();
    } catch (_) {}
  }

  document.addEventListener('keydown', e => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openCommandPalette();
      return;
    }
    if (e.key === 'Escape') {
      closeOverlays();
      return;
    }
    if (isEditableTarget(e.target) || document.querySelector('.wb-overlay')) return;
    const key = e.key.toLowerCase();
    if (key === 'j') { e.preventDefault(); moveFocus(1); }
    else if (key === 'k') { e.preventDefault(); moveFocus(-1); }
    else if (key === 'x') {
      const art = focusedArticle();
      if (art) { e.preventDefault(); getAlpineState()?.toggleArticleSelection?.(art); }
    } else if (key === 'p') {
      const art = focusedArticle();
      if (art) { e.preventDefault(); openQuickPreview(art); }
    } else if (key === 'enter') {
      const art = focusedArticle();
      const state = getAlpineState();
      if (art && state?.data?.date) {
        e.preventDefault();
        if (art.translation_status === 'done' || art.translation_status === 'needs_review') {
          location.href = `article.html?date=${encodeURIComponent(state.data.date)}&id=${art.id}`;
        } else {
          openQuickPreview(art);
        }
      }
    } else if (key === 't') {
      const state = getAlpineState();
      if (state?.selected?.length) {
        e.preventDefault();
        state.submitRequest?.();
      }
    } else if (e.key === '?') {
      e.preventDefault();
      openShortcutModal();
    }
  });

  function boot() {
    let lastCount = -1;
    let lastDate = '';
    const tick = () => {
      const state = getAlpineState();
      const date = state?.data?.date || '';
      const count = state?.data?.articles?.length || 0;
      if (date && (date !== lastDate || count !== lastCount || !document.getElementById('wbProBar'))) {
        lastDate = date;
        lastCount = count;
        activeCluster = '';
        renderProBar();
      } else {
        applyClusterFilter();
      }
      if (state?.apiUser && !sseSource) {
        startSseStream();
        refreshHealthPill();
      }
    };
    setInterval(tick, 1200);
    setTimeout(tick, 450);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
