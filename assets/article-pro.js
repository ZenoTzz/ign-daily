/**
 * IGN Daily Article Studio Pro
 * - Zero-CORS server-side high-res media ZIP download (/api/articles/{date}/{id}/media.zip)
 * - Automatic media proxy acceleration for article cover & inline images
 * - One-Click Publishing Studio (WeChat Official Account Rich HTML, Markdown, Social Flash Post)
 * - True Row-Aligned Bilingual Studio (strict 1:1 EN/CN grid, AI per-paragraph style rewrite,
 *   revision-safe save, and one-click Finalize & Style Learning Flywheel)
 */
(function () {
  if (typeof window === 'undefined') return;

  function mediaProxyUrl(rawUrl) {
    const u = String(rawUrl || '').trim();
    if (!u || u.startsWith('/api/media/proxy')) return u;
    if (/^https:\/\/(?:[a-z0-9-]+\.)?ignimgs\.com\//i.test(u)) {
      return '/api/media/proxy?url=' + encodeURIComponent(u);
    }
    return u;
  }

  function escapeHtml(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function getArticleState() {
    const root = document.querySelector('[x-data="articleData()"]');
    if (!root) return null;
    if (window.Alpine && typeof window.Alpine.$data === 'function') {
      try { return window.Alpine.$data(root); } catch (_) {}
    }
    return root._x_dataStack ? root._x_dataStack[0] : null;
  }

  function notify(msg, ms = 2600) {
    const st = getArticleState();
    if (st && typeof st.flash === 'function') {
      st.flash(msg, ms);
      return;
    }
    alert(msg);
  }

  function currentDraftContent(st) {
    const art = st?.article || {};
    const usePolish = Boolean(st?.polishExists && st?.polishData?.body);
    const title = (usePolish ? st.polishData.title : art.cn_title) || art.cn_title || '';
    const subtitle = (usePolish ? st.polishData.subtitle : art.subtitle) || art.subtitle || '';
    const paras = usePolish
      ? String(st.polishData.body || '').split(/\n+/).map(s => s.trim()).filter(Boolean)
      : (art.paragraphs || []).map(p => String(p.cn || '').trim()).filter(Boolean);
    const cover = art.cover || art.cover_image || (Array.isArray(art.images) && art.images[0] ? (typeof art.images[0] === 'string' ? art.images[0] : art.images[0].url) : '');
    return { title, subtitle, paras, cover, url: art.url || '', summary: art.opus_summary || art.summary || '' };
  }

  async function copyRichHtml(html, plain) {
    if (navigator.clipboard?.write && window.ClipboardItem) {
      await navigator.clipboard.write([
        new ClipboardItem({
          'text/html': new Blob([html], { type: 'text/html' }),
          'text/plain': new Blob([plain], { type: 'text/plain' }),
        }),
      ]);
      return;
    }
    await navigator.clipboard.writeText(plain);
  }

  async function copyWeChatRichText() {
    const st = getArticleState();
    const { title, subtitle, paras, cover } = currentDraftContent(st);
    if (!paras.length) return notify('⚠️ 暂无可复制的译文段落');
    const absCover = cover ? (location.origin + mediaProxyUrl(cover)) : '';
    const html = [
      `<section style="font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;color:#1f2937;line-height:1.85;font-size:16px;">`,
      `<h1 style="font-size:22px;font-weight:700;line-height:1.4;margin:0 0 12px;color:#111827;">${escapeHtml(title)}</h1>`,
      subtitle ? `<p style="font-size:14px;color:#6b7280;margin:0 0 16px;padding-left:10px;border-left:3px solid #c81e2b;">${escapeHtml(subtitle)}</p>` : '',
      absCover ? `<p style="margin:0 0 18px;text-align:center;"><img src="${escapeHtml(absCover)}" style="max-width:100%;border-radius:8px;" /></p>` : '',
      ...paras.map(p => `<p style="margin:0 0 16px;text-align:justify;">${escapeHtml(p)}</p>`),
      `<p style="margin-top:20px;font-size:12px;color:#9ca3af;">原文编译自 IGN</p>`,
      `</section>`,
    ].join('');
    const plain = [title, subtitle, ...paras].filter(Boolean).join('\n\n');
    await copyRichHtml(html, plain);
    notify('✅ 已复制微信公众号富文本（含样式与头图），可直接粘贴到公众号后台！');
  }

  async function copyMarkdown() {
    const st = getArticleState();
    const { title, subtitle, paras, cover, url } = currentDraftContent(st);
    if (!paras.length) return notify('⚠️ 暂无可复制的译文段落');
    const md = [
      `# ${title}`,
      subtitle ? `> ${subtitle}` : '',
      cover ? `![封面图](${location.origin + mediaProxyUrl(cover)})` : '',
      ...paras,
      url ? `---\n原文来源：[IGN](${url})` : '',
    ].filter(Boolean).join('\n\n');
    await navigator.clipboard.writeText(md);
    notify('✅ 已复制 Markdown 全文！');
  }

  async function copySocialFlash() {
    const st = getArticleState();
    const { title, subtitle, paras, summary } = currentDraftContent(st);
    const lead = summary || subtitle || (paras[0] || '').slice(0, 140);
    const post = `【${title}】\n${lead}\n\n#游戏资讯 #IGN`;
    await navigator.clipboard.writeText(post);
    notify('⚡ 已复制 B站/微博 快讯短文案！');
  }

  async function downloadServerMediaZip() {
    const params = new URLSearchParams(location.search);
    const date = params.get('date');
    const id = params.get('id');
    if (!date || !id) return notify('⚠️ 缺少日期或文章编号');
    notify('📦 正在服务端打包高清去重配图（免 CORS）…', 3500);
    try {
      const res = await fetch(`/api/articles/${encodeURIComponent(date)}/${encodeURIComponent(id)}/media.zip`, {
        credentials: 'include',
        headers: window.ServerAPI?.getToken?.() ? { Authorization: `Bearer ${window.ServerAPI.getToken()}` } : {},
      });
      if (res.status === 401) return notify('请先登录账号后再下载配图包');
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      const blob = await res.blob();
      const cd = res.headers.get('Content-Disposition') || '';
      const m = cd.match(/filename="([^"]+)"/);
      const name = m ? m[1] : `${date}_${id}_images.zip`;
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      notify('✅ 高清配图 ZIP 已开始下载！');
    } catch (err) {
      notify('❌ 打包失败：' + (err.message || err), 4000);
    }
  }

  async function finalizeAndLearn(st, title, subtitle, body) {
    const params = new URLSearchParams(location.search);
    const date = params.get('date');
    const id = params.get('id');
    if (!date || !id || !st?.article?.url) return;
    try {
      const res = await window.ServerAPI.request(`/articles/${encodeURIComponent(date)}/${encodeURIComponent(id)}/finalize`, {
        method: 'POST',
        body: JSON.stringify({
          url: st.article.url,
          expected_revision: st.polishRevision,
          title: title || '',
          subtitle: subtitle || '',
          summary: st.polishData?.summary || '',
          body: body || '',
        }),
      });
      if (res.polish) {
        st.polishRevision = res.polish.revision;
        st.polishExists = true;
        st.polishStatus = '已润色';
        st.polishDirty = false;
        st.polishData = { ...res.polish.draft };
        st.polishSavedAt = st.fmtTime ? st.fmtTime(res.polish.draft.updated_at || new Date().toISOString()) : '刚刚';
        try { localStorage.removeItem(st.polishDraftKey()); } catch (_) {}
      }
      const chg = res.learning?.changed_count || 0;
      notify(`✅ 已定稿保存，并自动沉淀 ${chg} 处润色差异到学习周报（${res.learning?.week_id || ''}）！`, 4500);
      return res;
    } catch (err) {
      notify('❌ 定稿失败：' + (err.message || err), 4500);
      throw err;
    }
  }

  async function openAlignedStudio() {
    const st = getArticleState();
    if (!st?.article) return;
    if (!st.polishReady && typeof st.loadPolish === 'function') {
      await st.loadPolish();
    }
    const art = st.article;
    const paras = art.paragraphs || [];
    const existingBody = (st.polishData?.body || '').trim();
    const draftLines = existingBody
      ? existingBody.split(/\n+/).map(s => s.trim()).filter(Boolean)
      : paras.map(p => String(p.cn || '').trim());

    const rowData = paras.map((p, idx) => ({
      en: String(p.en || ''),
      origCn: String(p.cn || ''),
      cn: draftLines[idx] !== undefined ? draftLines[idx] : String(p.cn || ''),
    }));

    document.getElementById('artAlignedModal')?.remove();
    const modal = document.createElement('div');
    modal.id = 'artAlignedModal';
    modal.className = 'art-aligned-modal';

    const params = new URLSearchParams(location.search);
    const date = params.get('date');
    const id = params.get('id');

    modal.innerHTML = `
      <div class="art-aligned-head">
        <div>
          <strong style="font-size:15px">✨ 逐段对齐双语精校台</strong>
          <span style="margin-left:10px;font-size:12px;color:#94a3b8" id="alignedSyncState">${st.polishRevision ? '已载入润色版本' : '基于 AI 首译'} · 共 ${rowData.length} 段</span>
        </div>
        <div class="art-pro-group">
          <button type="button" class="art-pro-btn" id="alignedWeChatBtn">📱 复制公众号</button>
          <button type="button" class="art-pro-btn" id="alignedSaveBtn">💾 保存润色</button>
          <button type="button" class="art-pro-btn success" id="alignedFinalizeBtn">✅ 定稿并沉淀风格</button>
          <button type="button" class="art-pro-btn" id="alignedCloseBtn">✕ 返回</button>
        </div>
      </div>
      <div class="art-aligned-body">
        <div class="art-aligned-meta">
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
              <label style="font-size:11px;color:#94a3b8">中文标题</label>
              <button type="button" class="art-pro-btn" id="alignedSuggestTitleBtn" style="padding:2px 8px;font-size:11px">🎯 AI 拟标题与灵魂副标题</button>
            </div>
            <input type="text" class="art-aligned-input" id="alignedTitle" value="${escapeHtml(st.polishData?.title || art.cn_title || '')}">
          </div>
          <div>
            <label style="display:block;font-size:11px;color:#94a3b8;margin-bottom:4px">副标题 / 导语</label>
            <input type="text" class="art-aligned-input" id="alignedSubtitle" value="${escapeHtml(st.polishData?.subtitle || art.subtitle || '')}">
          </div>
        </div>
        <div id="alignedTitleSlot" style="margin-bottom:10px"></div>
        <div id="alignedRowsContainer" style="display:flex;flex-direction:column;gap:14px"></div>
      </div>
    `;
    document.body.appendChild(modal);

    const container = document.getElementById('alignedRowsContainer');

    function syncBackToAlpine() {
      st.polishData.title = document.getElementById('alignedTitle').value;
      st.polishData.subtitle = document.getElementById('alignedSubtitle').value;
      st.polishData.body = rowData.map(r => r.cn.trim()).filter(Boolean).join('\n\n');
      if (typeof st.onPolishInput === 'function') st.onPolishInput();
      const stateEl = document.getElementById('alignedSyncState');
      if (stateEl) stateEl.textContent = '草稿已本地保护（自动同步中）…';
    }

    document.getElementById('alignedTitle').addEventListener('input', syncBackToAlpine);
    document.getElementById('alignedSubtitle').addEventListener('input', syncBackToAlpine);

    document.getElementById('alignedSuggestTitleBtn')?.addEventListener('click', async () => {
      const slot = document.getElementById('alignedTitleSlot');
      if (!slot) return;
      slot.innerHTML = '<div class="art-ai-candidates" style="font-size:12px;color:#c7d2fe">🎯 正在按你的历史标题与副标题示范生成 3 组方案…</div>';
      try {
        const res = await window.ServerAPI.request(`/articles/${encodeURIComponent(date)}/${encodeURIComponent(id)}/suggest-title`, {
          method: 'POST',
          body: JSON.stringify({
            en_title: art.en_title || '',
            cn_title: document.getElementById('alignedTitle').value || art.cn_title || '',
            summary: art.opus_summary || art.summary || '',
            category: art.category || '游戏新闻',
          }),
        });
        const opts = res.options || [];
        if (!opts.length) {
          slot.innerHTML = '<div style="font-size:12px;color:#fca5a5">未返回方案，请重试。</div>';
          return;
        }
        slot.innerHTML = `<div class="art-ai-candidates">
          <div style="display:flex;justify-content:space-between;align-items:center;font-size:11px;color:#a5b4fc">
            <span>🎯 标题与灵魂副标题建议（参考了 ${Number(res.exemplars_used || 0)} 条真实历史示范）</span>
            <button type="button" class="art-pro-btn" id="closeTitleSuggestBtn" style="padding:2px 6px">收起</button>
          </div>
          ${opts.map((o, oi) => `
            <div class="art-ai-cand">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                <strong style="font-size:13px;color:#e0e7ff">${escapeHtml(o.title)}</strong>
                <button type="button" class="art-pro-btn success" data-pick-title="${oi}" style="padding:3px 8px">采纳这组</button>
              </div>
              ${o.subtitle ? `<p style="color:#fbbf24;margin:4px 0">副标题：${escapeHtml(o.subtitle)}</p>` : ''}
              ${o.note ? `<small style="color:#94a3b8">${escapeHtml(o.note)}</small>` : ''}
            </div>
          `).join('')}
        </div>`;
        document.getElementById('closeTitleSuggestBtn')?.addEventListener('click', () => { slot.innerHTML = ''; });
        slot.querySelectorAll('[data-pick-title]').forEach(btn => {
          btn.addEventListener('click', () => {
            const picked = opts[Number(btn.dataset.pickTitle)];
            if (picked) {
              document.getElementById('alignedTitle').value = picked.title || '';
              document.getElementById('alignedSubtitle').value = picked.subtitle || '';
              syncBackToAlpine();
              slot.innerHTML = '';
              notify('✅ 已采纳标题与灵魂副标题！');
            }
          });
        });
      } catch (err) {
        slot.innerHTML = `<div style="font-size:12px;color:#fca5a5">❌ 生成失败：${escapeHtml(err.message || err)}</div>`;
      }
    });

    rowData.forEach((row, idx) => {
      const el = document.createElement('div');
      el.className = 'art-aligned-row' + (row.cn !== row.origCn ? ' edited' : '');
      const enWords = (row.en.match(/\S+/g) || []).length;
      el.innerHTML = `
        <div class="art-aligned-en">
          <div class="art-row-tools">
            <strong>第 ${idx + 1} 段 · 原文</strong>
            <span>${enWords} words</span>
          </div>
          <div>${escapeHtml(row.en)}</div>
        </div>
        <div class="art-aligned-cn">
          <div class="art-row-tools">
            <span class="cn-count">${row.cn.length} 字</span>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <button type="button" class="art-pro-btn" data-ai="natural">✨ 更自然</button>
              <button type="button" class="art-pro-btn" data-ai="concise">✂️ 更紧凑</button>
              <button type="button" class="art-pro-btn" data-ai="faithful">🎯 核对原意</button>
              <button type="button" class="art-pro-btn" data-reset="1" title="恢复此段首译">↺</button>
            </div>
          </div>
          <textarea class="art-aligned-textarea">${escapeHtml(row.cn)}</textarea>
          <div class="art-ai-slot"></div>
        </div>
      `;
      const ta = el.querySelector('textarea');
      const countEl = el.querySelector('.cn-count');
      const slot = el.querySelector('.art-ai-slot');

      ta.addEventListener('input', () => {
        row.cn = ta.value;
        countEl.textContent = `${row.cn.length} 字`;
        el.classList.toggle('edited', row.cn.trim() !== row.origCn.trim());
        syncBackToAlpine();
      });

      el.querySelector('[data-reset]')?.addEventListener('click', () => {
        ta.value = row.origCn;
        row.cn = row.origCn;
        countEl.textContent = `${row.cn.length} 字`;
        el.classList.remove('edited');
        syncBackToAlpine();
      });

      el.querySelectorAll('[data-ai]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const style = btn.dataset.ai;
          slot.innerHTML = '<div class="art-ai-candidates" style="font-size:12px;color:#c7d2fe">✨ 正在检索你的历史润色示范（Few-Shot）与词库生成 3 个方案…</div>';
          try {
            const res = await window.ServerAPI.request(`/articles/${encodeURIComponent(date)}/${encodeURIComponent(id)}/rewrite-paragraph`, {
              method: 'POST',
              body: JSON.stringify({ paragraph_index: idx, en: row.en, cn: row.cn, style }),
            });
            const cands = res.candidates || [];
            if (!cands.length) {
              slot.innerHTML = '<div style="font-size:12px;color:#fca5a5">未返回候选，请重试。</div>';
              return;
            }
            slot.innerHTML = `<div class="art-ai-candidates">
              <div style="display:flex;justify-content:space-between;align-items:center;font-size:11px;color:#a5b4fc">
                <span>AI 润色建议（${escapeHtml(res.model || '')}）</span>
                <button type="button" class="art-pro-btn" data-close-ai="1" style="padding:2px 6px">收起</button>
              </div>
              ${cands.map((c, ci) => `
                <div class="art-ai-cand">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                    <strong style="font-size:12px;color:#e0e7ff">${escapeHtml(c.label || `方案 ${ci + 1}`)}</strong>
                    <button type="button" class="art-pro-btn success" data-pick="${ci}" style="padding:3px 8px">采纳此版</button>
                  </div>
                  <p>${escapeHtml(c.cn)}</p>
                  ${c.note ? `<small style="color:#94a3b8">${escapeHtml(c.note)}</small>` : ''}
                </div>
              `).join('')}
            </div>`;
            slot.querySelector('[data-close-ai]')?.addEventListener('click', () => { slot.innerHTML = ''; });
            slot.querySelectorAll('[data-pick]').forEach(pickBtn => {
              pickBtn.addEventListener('click', () => {
                const chosen = cands[Number(pickBtn.dataset.pick)];
                if (chosen?.cn) {
                  ta.value = chosen.cn;
                  row.cn = chosen.cn;
                  countEl.textContent = `${row.cn.length} 字`;
                  el.classList.add('edited');
                  syncBackToAlpine();
                  slot.innerHTML = '';
                  notify(`✅ 已采纳第 ${idx + 1} 段润色方案`);
                }
              });
            });
          } catch (err) {
            slot.innerHTML = `<div style="font-size:12px;color:#fca5a5">❌ AI 润色失败：${escapeHtml(err.message || err)}</div>`;
          }
        });
      });

      container.appendChild(el);
    });

    document.getElementById('alignedCloseBtn')?.addEventListener('click', () => modal.remove());
    document.getElementById('alignedWeChatBtn')?.addEventListener('click', async () => {
      syncBackToAlpine();
      await copyWeChatRichText();
    });
    document.getElementById('alignedSaveBtn')?.addEventListener('click', async () => {
      syncBackToAlpine();
      if (typeof st.savePolish === 'function') await st.savePolish(true);
      const stateEl = document.getElementById('alignedSyncState');
      if (stateEl) stateEl.textContent = '✅ 已同步到服务器';
    });
    document.getElementById('alignedFinalizeBtn')?.addEventListener('click', async () => {
      syncBackToAlpine();
      await finalizeAndLearn(st, st.polishData.title, st.polishData.subtitle, st.polishData.body);
      const stateEl = document.getElementById('alignedSyncState');
      if (stateEl) stateEl.textContent = '✅ 已定稿并写入学习飞轮';
    });
  }

  function proxyArticleImages() {
    document.querySelectorAll('img[src*="ignimgs.com"]').forEach(img => {
      const orig = img.getAttribute('src');
      if (!orig || orig.startsWith('/api/media/proxy')) return;
      img.dataset.origSrc = orig;
      img.onerror = function () {
        if (this.dataset.origSrc && this.src.includes('/api/media/proxy')) {
          this.src = this.dataset.origSrc;
          this.onerror = null;
        }
      };
      img.src = mediaProxyUrl(orig);
    });
  }

  function mountStudioBar() {
    const intro = document.querySelector('.article-intro');
    const st = getArticleState();
    if (!intro || !st?.article || document.getElementById('artProStudioBar')) return;
    const bar = document.createElement('div');
    bar.id = 'artProStudioBar';
    bar.className = 'art-pro-studio-bar';
    bar.innerHTML = `
      <div class="art-pro-group">
        <button type="button" class="art-pro-btn primary" id="artOpenAlignedBtn">✨ 逐段精校 + AI 润色</button>
        <button type="button" class="art-pro-btn success" id="artQuickFinalizeBtn">✅ 定稿并沉淀风格</button>
      </div>
      <div class="art-pro-group">
        <button type="button" class="art-pro-btn" id="artCopyWeChatBtn">📱 复制公众号</button>
        <button type="button" class="art-pro-btn" id="artCopyMdBtn">📝 Markdown</button>
        <button type="button" class="art-pro-btn" id="artCopyFlashBtn">⚡ 快讯短文案</button>
        <button type="button" class="art-pro-btn" id="artZipImagesBtn">🖼️ 打包配图 ZIP</button>
      </div>
    `;
    intro.appendChild(bar);

    document.getElementById('artOpenAlignedBtn')?.addEventListener('click', openAlignedStudio);
    document.getElementById('artCopyWeChatBtn')?.addEventListener('click', copyWeChatRichText);
    document.getElementById('artCopyMdBtn')?.addEventListener('click', copyMarkdown);
    document.getElementById('artCopyFlashBtn')?.addEventListener('click', copySocialFlash);
    document.getElementById('artZipImagesBtn')?.addEventListener('click', downloadServerMediaZip);
    document.getElementById('artQuickFinalizeBtn')?.addEventListener('click', async () => {
      if (!st.polishReady && typeof st.loadPolish === 'function') await st.loadPolish();
      const { title, subtitle, paras } = currentDraftContent(st);
      await finalizeAndLearn(st, title, subtitle, paras.join('\n\n'));
    });
  }

  function boot() {
    const tick = () => {
      mountStudioBar();
      proxyArticleImages();
    };
    setInterval(tick, 1000);
    setTimeout(tick, 400);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
