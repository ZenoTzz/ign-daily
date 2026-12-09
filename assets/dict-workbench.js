const DICT_CATEGORY_LABELS = { games:'游戏', movies_tv:'影视', companies:'公司', people:'人物', media:'媒体', terms:'术语' };
const DICT_SOURCE_LABELS = { user:'人工确认', ign_cn:'IGN 中国', bilibili:'IGN B站', consensus:'通行译名', ai_guess:'AI 待核实' };

function dictWorkbench() {
  return {
    dictionary:null, entries:[], pending:[], query:'', category:'all', quickFilter:'all', view:'official', page:0, pageSize:40,
    selectedIds:[],
    drawer:'', form:{}, duplicate:null, selectedCandidate:null, loading:true, error:'', saving:false, toast:'', saveState:'',
    categoryKeys:Object.keys(DICT_CATEGORY_LABELS),
    async init() {
      document.addEventListener('keydown', e => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase()==='k') { e.preventDefault(); this.$refs.search.focus(); } });
      await this.reload();
    },
    async reload() {
      this.loading=true; this.error='';
      try {
        const [dictionary, candidates] = await Promise.all([
          ServerAPI.request('/dict'), ServerAPI.request('/dict/candidates?status=pending')
        ]);
        this.dictionary=dictionary; this.entries=this.flatten(dictionary); this.pending=candidates.candidates||[];
        const validIds = new Set(this.pending.map(x=>x.id));
        this.selectedIds = this.selectedIds.filter(id=>validIds.has(id));
      } catch (error) { this.error=error.message || '词库加载失败'; this.notify(this.error); }
      finally { this.loading=false; }
    },
    flatten(dictionary) {
      const rows=[];
      this.categoryKeys.forEach(category => Object.entries(dictionary?.[category]||{}).forEach(([en, raw]) => {
        const value=typeof raw==='string'?{cn:raw}:raw||{};
        rows.push({key:`${category}::${en}`,en,cn:value.cn||'',category,source:value.source||'',note:value.note||''});
      }));
      return rows.sort((a,b)=>a.en.localeCompare(b.en));
    },
    get categories() {
      const counts={all:this.entries.length}; this.categoryKeys.forEach(key=>counts[key]=this.entries.filter(x=>x.category===key).length);
      return [{key:'all',label:'全部',count:counts.all},...this.categoryKeys.map(key=>({key,label:this.categoryLabel(key),count:counts[key]}))];
    },
    get duplicateKeySet() {
      const counts = {};
      this.entries.forEach(item => { const k = item.en.trim().toLocaleLowerCase(); counts[k] = (counts[k] || 0) + 1; });
      return new Set(Object.keys(counts).filter(k => counts[k] > 1));
    },
    get aiGuessCount() { return this.entries.filter(x => x.source === 'ai_guess').length; },
    get duplicateEntriesCount() { const dup = this.duplicateKeySet; return this.entries.filter(x => dup.has(x.en.trim().toLocaleLowerCase())).length; },
    get filteredEntries() {
      const q=this.query.trim().toLocaleLowerCase();
      const dup = this.quickFilter==='duplicates' ? this.duplicateKeySet : null;
      return this.entries.filter(item =>
        (this.category==='all'||item.category===this.category) &&
        (this.quickFilter==='all' || (this.quickFilter==='ai_guess' && item.source==='ai_guess') || (this.quickFilter==='duplicates' && dup.has(item.en.trim().toLocaleLowerCase()))) &&
        (!q||`${item.en} ${item.cn} ${item.note}`.toLocaleLowerCase().includes(q))
      );
    },
    get pagedEntries(){ return this.filteredEntries.slice(this.page*this.pageSize,(this.page+1)*this.pageSize); },
    get pageCount(){ return Math.max(1,Math.ceil(this.filteredEntries.length/this.pageSize)); },
    get pageStart(){ return this.filteredEntries.length?this.page*this.pageSize+1:0; },
    get pageEnd(){ return Math.min((this.page+1)*this.pageSize,this.filteredEntries.length); },
    get filteredCandidates(){ const q=this.query.trim().toLocaleLowerCase(); return this.pending.filter(x=>!q||`${x.en} ${x.cn} ${x.note||''}`.toLocaleLowerCase().includes(q)); },
    get allVisibleSelected(){ return this.filteredCandidates.length > 0 && this.filteredCandidates.every(x => this.selectedIds.includes(x.id)); },
    toggleSelect(id){ this.selectedIds = this.selectedIds.includes(id) ? this.selectedIds.filter(x=>x!==id) : [...this.selectedIds, id]; },
    toggleSelectAllVisible(checked){
      const vis = this.filteredCandidates.map(x=>x.id);
      if (checked) this.selectedIds = Array.from(new Set([...this.selectedIds, ...vis]));
      else this.selectedIds = this.selectedIds.filter(id => !vis.includes(id));
    },
    get conflicts(){ return this.filteredCandidates.filter(x=>x.has_conflict); },
    get sourceCounts(){ return this.entries.reduce((acc,x)=>(acc[x.source]=(acc[x.source]||0)+1,acc),{}); },
    categoryLabel(key){ return DICT_CATEGORY_LABELS[key]||key; }, sourceLabel(key){ return DICT_SOURCE_LABELS[key]||key||'未标注'; },
    cloudSize(count){ const max=Math.max(...this.categories.map(x=>x.count),1); return Math.round(18+24*Math.sqrt(count/max)); },
    selectEntry(entry){ this.form={...entry,originalCategory:entry.category,originalEn:entry.en,expectedEntry:JSON.parse(JSON.stringify(this.dictionary[entry.category][entry.en]))}; this.drawer='entry'; },
    openCandidate(){ this.form={en:this.query.trim(),cn:'',category:'games',note:''}; this.duplicate=null; this.checkDuplicate(); this.drawer='candidate'; },
    reviewCandidate(item){ this.selectedCandidate=item; this.form={en:item.en,cn:item.cn,category:item.category||'terms',note:item.note||''}; this.drawer='review'; },
    closeDrawer(){ if(this.saving)return; this.drawer=''; this.selectedCandidate=null; },
    checkDuplicate(){ const q=(this.form.en||'').trim().toLocaleLowerCase(); this.duplicate=q?this.entries.find(x=>x.en.toLocaleLowerCase()===q)||null:null; },
    async saveEntry(){
      this.saving=true; this.saveState='保存中…';
      try {
        await ServerAPI.request('/dict/terms', {method:'PUT', body:JSON.stringify({
          original_category:this.form.originalCategory, original_en:this.form.originalEn,
          expected_entry:this.form.expectedEntry, category:this.form.category, en:this.form.en,
          cn:this.form.cn.trim(), source:this.form.source || 'user', note:this.form.note?.trim() || ''
        })});
        this.saving=false; this.closeDrawer(); this.saveState='已保存';
        await this.reload(); this.notify(this.error ? '词条已保存，但列表刷新失败，请重试刷新。' : '词条已保存');
      } catch(error){ this.saveState='保存失败'; this.notify(error.message||'保存失败'); }
      finally{ this.saving=false; setTimeout(()=>this.saveState='',1800); }
    },
    async submitCandidate(){
      this.saving=true;
      try { const result=await ServerAPI.request('/dict/candidates',{method:'POST',body:JSON.stringify({en:this.form.en.trim(),cn:this.form.cn.trim(),category:this.form.category,note:this.form.note.trim()})}); this.saving=false; this.closeDrawer(); await this.reload(); this.view='pending'; this.notify(result.duplicate?'该候选已存在':'候选已提交'); }
      catch(error){ this.notify(error.message||'提交失败'); } finally{ this.saving=false; }
    },
    async approveCandidate(){
      this.saving=true;
      try { await ServerAPI.request(`/dict/candidates/${encodeURIComponent(this.selectedCandidate.id)}/approve`,{method:'POST',body:JSON.stringify({cn:this.form.cn.trim(),category:this.form.category,note:this.form.note.trim()})}); this.saving=false; this.closeDrawer(); await this.reload(); this.notify('已采纳并写入正式词库'); }
      catch(error){ this.notify(error.message||'采纳失败'); } finally{ this.saving=false; }
    },
    async deleteEntry(){
      if (!confirm(`确定从正式词库永久删除“${this.form.originalEn} → ${this.form.cn}”？`)) return;
      this.saving=true; this.saveState='删除中…';
      try {
        await ServerAPI.request('/dict/terms', {method:'DELETE', body:JSON.stringify({category:this.form.originalCategory, en:this.form.originalEn})});
        this.saving=false; this.closeDrawer(); this.saveState='已删除';
        await this.reload(); this.notify('词条已从正式词库删除');
      } catch(error){ this.saveState='删除失败'; this.notify(error.message||'删除失败'); }
      finally{ this.saving=false; setTimeout(()=>this.saveState='',1800); }
    },
    async batchReview(action){
      if (!this.selectedIds.length) return;
      const label = action === 'approve' ? '采纳并写入正式词库' : '驳回';
      if (!confirm(`确定批量${label}选中的 ${this.selectedIds.length} 条候选词？`)) return;
      this.saving=true;
      try {
        const res = await ServerAPI.request('/dict/candidates/batch', {method:'POST', body:JSON.stringify({action, ids:this.selectedIds})});
        this.selectedIds = [];
        await this.reload();
        this.notify(`已批量${action==='approve'?'采纳':'驳回'} ${res.processed || 0} 条候选词`);
      } catch(error){ this.notify(error.message||'批量操作失败'); }
      finally{ this.saving=false; }
    },
    async rejectCandidate(item){
      if(!confirm(`驳回候选“${item.en} → ${item.cn}”？`))return;
      try { await ServerAPI.request(`/dict/candidates/${encodeURIComponent(item.id)}/reject`,{method:'POST'}); await this.reload(); this.notify('候选已驳回'); }
      catch(error){ this.notify(error.message||'驳回失败'); }
    },
    notify(message){ this.toast=message; clearTimeout(this._toastTimer); this._toastTimer=setTimeout(()=>this.toast='',2600); }
  };
}
