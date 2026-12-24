/* Shared by TRES and DeskSerialHub. No transport, keyboard injection or device commands. */
(() => {
  'use strict';
  const BLOCK = 16384, LIMIT = 8 * 1024 * 1024;
  // Bounded blocks avoid retaining one object per byte or copying the entire log on append.
  class BufferQueue {
    constructor(limit = LIMIT) { this.limit = limit; this.clear(); }
    clear() { this.blocks = []; this.size = this.lost = 0; }
    push(text) {
      let at = 0;
      while (at < text.length) {
        let i = this.blocks.length - 1;
        if (i < 0 || this.blocks[i].length >= BLOCK) {
          i = this.blocks.push('') - 1;
        }
        const part = text.slice(at, at + BLOCK - this.blocks[i].length);
        this.blocks[i] += part;
        at += part.length;
        this.size += part.length;
        if (this.size > this.limit) this.lost += this.shift().length;
      }
    }
    shift() {
      const block = this.blocks.shift() || '';
      this.size -= block.length;
      return block;
    }
  }
  // Search runs on a snapshot. User regexes must never block the UI or the receive loop.
  function matchLines({data: {lines, query, regex, sensitive}}) {
    try {
      const pattern = regex ? query : query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const re = new RegExp(pattern, sensitive ? 'gu' : 'giu');
      const hits = [];
      for (const [i, line] of lines.entries()) {
        for (const m of line.matchAll(re)) {
          if (!m[0]) continue;
          hits.push([i, m.index, m[0].length]);
          if (hits.length >= 20000) return postMessage({hits, capped:true});
        }
      }
      postMessage({hits});
    } catch { postMessage({error:'表达式无效'}); }
  }

  function attach(term, host, options = {}) {
    if (!document.getElementById('sr-style')) {
      const css = document.createElement('style');
      css.id = 'sr-style';
      css.textContent = `
        .sr-bar{display:flex;align-items:center;gap:6px;padding:4px 8px;background:#131c29;
          border-bottom:1px solid #293748;color:#b2c2d6;font:12px/20px system-ui;flex:none;
          overflow-x:auto;white-space:nowrap;box-sizing:border-box}
        .sr-bar :is(button,input,select){border-radius:4px;border:1px solid #39475d;
          padding:2px 7px;color:#e1ebff;background:#1c293b;font:inherit;cursor:pointer}
        .sr-bar input{cursor:text;min-width:100px;width:clamp(110px,18vw,300px)}
        .sr-bar button:hover,.sr-bar button[aria-pressed=true]{background:#194b76;border-color:#458bd3}
        .sr-bar .sr-live{color:#62e1b4}
        .sr-bar .sr-held{color:#ffcb71;border-color:#ac7930}
        .sr-bar .sr-warn{color:#ffd078}
        .sr-bar [hidden]{display:none}
        .sr-layer{position:absolute;inset:0;pointer-events:none;overflow:hidden;z-index:6}
        .sr-layer i{position:absolute;background:#ffd24055;box-shadow:inset 0 -2px #ffdb4a}
        .sr-layer .sr-active{background:#44d5ff66;box-shadow:inset 0 -2px #5ce1ff}
        .sr-layer .sr-alert{background:#ff525226;box-shadow:inset 3px 0 #ff796c}
        .sr-layer .sr-warning{background:#ffc24b20;box-shadow:inset 3px 0 #efae39}`;
      document.head.append(css);
    }
    const bar = document.createElement('div');
    bar.className = 'sr-bar';
    bar.innerHTML = `<button class="sr-live" title="暂停画面，不中断接收">实时跟随</button>
      <button title="手动锁定，发送命令也保持暂停">锁定</button>
      <button title="Ctrl+F">搜索</button>
      <span hidden><input aria-label="搜索终端历史" maxlength="256" placeholder="搜索当前缓冲">
        <button title="区分大小写">Aa</button> <button title="正则表达式">.*</button>
        <button title="上一个">↑</button> <button title="下一个">↓</button>
        <output>0/0</output> <button title="关闭搜索">×</button></span>
      <button title="高亮错误和警告行">高亮</button>
      <button title="为后续接收的文本行显示毫秒时间">时间戳</button>
      <select aria-label="历史行数" title="每个终端的历史行数"><option value="5000">5千行</option>
        <option selected value="20000">2万行</option><option value="50000">5万行</option>
        <option value="100000">10万行</option></select>
      <button title="导出接收文本，含暂停期间数据">保存日志</button>
      <small class="sr-warn"></small>`;
    host.before(bar);
    const [follow, lock, find, cases, regex, prev, next, close, color, stamp, save] = bar.querySelectorAll('button');
    const field = bar.querySelector('input'), output = bar.querySelector('output');
    const panel = field.parentElement, warn = bar.querySelector('small'), limit = bar.querySelector('select');
    const layer = document.createElement('div');
    layer.className = 'sr-layer';
    host.querySelector('.xterm-screen').append(layer);
    const queue = new BufferQueue(), log = new BufferQueue(options.logLimit);
    const subs = [], events = new AbortController();
    let held = false, locked = false, pending = 0, lines = 0, busy = false, disposed = false;
    let atStart = true, overflow = false, frame = 0, timer = 0, pumpTimer = 0, statusTimer = 0;
    let worker, timeout, hits = [], index = 0, scanning = 0;
    const pressed = el => el.getAttribute('aria-pressed') === 'true';
    const set = (el, on) => el.setAttribute('aria-pressed', String(on));
    const bottom = () => term.buffer.active.viewportY === term.buffer.active.baseY;
    const selection = () => term.hasSelection();
    const listen = (obj, type, fn, capture=false) => obj.addEventListener(type, fn, {capture, signal:events.signal});
    set(color, true);
    set(stamp, !!options.timestamp);
    term.options.scrollOnUserInput = false;
    function status() {
      clearTimeout(statusTimer); statusTimer = 0;
      follow.className = held ? 'sr-held' : 'sr-live';
      follow.textContent = held ? '↓ 恢复 · +' + (lines ? lines+' 行' : pending+' 字符') : '实时跟随';
      set(lock, locked);
      lock.textContent = locked ? '已锁定' : '锁定';
      warn.textContent = [overflow && '较早历史已覆盖', queue.lost && '显示积压截断 '+queue.lost+' 字符',
        log.lost && '日志仅保留最近 '+(log.limit/1048576)+'M 字符'].filter(Boolean).join(' · ');
    }
    function pause(manual=false) {
      held = true; locked ||= manual; status();
    }
    function stopScan() {
      scanning++; clearTimeout(timer); clearTimeout(timeout); worker?.terminate(); worker = null;
    }
    function hideSearch() {
      stopScan(); panel.hidden = true; hits = []; paint();
    }
    function resume() {
      hideSearch(); held = locked = false; pending = lines = 0;
      term.clearSelection(); term.scrollToBottom(); status(); pump();
    }
    function pump() {
      if (held || disposed || busy || !queue.size) return;
      busy = true;
      const chunk = queue.shift();
      term.write(chunk, () => {
        busy = false;
        if (disposed) return;
        if (term.buffer.active.baseY >= Number(limit.value)) overflow = true;
        if (queue.size && !held) pumpTimer = setTimeout(() => { pumpTimer = 0; pump(); }, 0);
        if (!statusTimer) statusTimer = setTimeout(status, 150);
      });
    }
    function write(text, system=false) {
      if (!text || disposed) return;
      if (!system) {
        log.push(text);
        if (pressed(stamp) && !options.externalStamp) {
          const now = new Date();
          const prefix = '['+now.toTimeString().slice(0,8)+'.'+String(now.getMilliseconds()).padStart(3,'0')+'] ';
          text = text.replace(/(?:^|\n)(?=[^\r\n])/g, (s, i) => s + (s || (i === 0 && atStart) ? prefix : ''));
        }
        atStart = text.endsWith('\n');
      }
      if (held) { pending += text.length; lines += (text.match(/\n/g) || []).length; }
      queue.push(text);
      if (!statusTimer) statusTimer = setTimeout(status, 150);
      if (!pumpTimer && !busy && !held) pumpTimer = setTimeout(() => { pumpTimer = 0; pump(); }, 0);
    }
    function paint() {
      if (frame || disposed) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const b = term.buffer.active, frag = document.createDocumentFragment();
        const mark = (row, start, width, cls) => {
          const el = document.createElement('i'); el.className = cls;
          el.style.cssText = 'top:'+row*100/term.rows+'%;height:'+100/term.rows+'%;left:'+start*100/term.cols+'%;width:'+width*100/term.cols+'%';
          frag.append(el);
        };
        for (let row=0; row<term.rows; row++) {
          const line = b.getLine(b.viewportY+row);
          if (!line || !pressed(color)) continue;
          const s = line.translateToString(true);
          if (/\b(error|fail(?:ed|ure)?|panic|fatal|exception|oops)\b/i.test(s)) mark(row,0,term.cols,'sr-alert');
          else if (/\bwarn(?:ing)?\b/i.test(s)) mark(row,0,term.cols,'sr-warning');
        }
        for (let i=0; i<hits.length; i++) {
          const [y, at, length] = hits[i], row = y-b.viewportY;
          if (row < 0) continue;
          if (row >= term.rows) break;
          const line = b.getLine(y);
          if (!line) continue;
          let pos=0, start=0, end=0;
          for (let x=0; x<term.cols && pos<at+length; x++) {
            const cell=line.getCell(x);
            if (!cell?.getWidth()) continue;
            pos += cell.getChars().length || 1;
            end=x+cell.getWidth();
            if (pos<=at) start=end;
          }
          mark(row,start,end-start,i===index?'sr-active':'');
        }
        layer.replaceChildren(frag);
      });
    }
    function move(delta) {
      if (!hits.length) return;
      index = (index+delta+hits.length)%hits.length;
      output.textContent = (index+1)+'/'+hits.length+(hits.length===20000?'+':'');
      term.scrollToLine(Math.max(0,hits[index][0]-Math.floor(term.rows/3))); paint();
    }
    function search() {
      stopScan(); hits=[]; index=0; paint(); output.textContent='0/0';
      if (!field.value) return;
      const ticket=scanning;
      output.textContent='查找中';
      async function scan() {
        const b=term.buffer.active, snapshot=[];
        for (let i=0; i<b.length; i++) {
          if (ticket!==scanning) return;
          snapshot.push(b.getLine(i)?.translateToString(true) || '');
          if (i%1000===999) await new Promise(resolve => setTimeout(resolve,0));
        }
        if (ticket!==scanning) return;
        const url=URL.createObjectURL(new Blob(['onmessage='+matchLines.toString()],{type:'text/javascript'}));
        try { worker=new Worker(url); } finally { URL.revokeObjectURL(url); }
        worker.onmessage=({data})=>{
          stopScan(); hits=data.hits||[];
          output.textContent=data.error || '0/0'; move(0);
        };
        worker.onerror=()=>{ stopScan(); output.textContent='查找失败'; };
        timeout=setTimeout(()=>{ stopScan(); output.textContent='超时，请简化表达式'; },2000);
        worker.postMessage({lines:snapshot, query:field.value, regex:pressed(regex), sensitive:pressed(cases)});
      }
      timer=setTimeout(()=>scan().catch(()=>{stopScan();output.textContent='查找失败';}),150);
    }
    function openSearch() { pause(); panel.hidden=false; field.focus(); field.select(); search(); }
    follow.onclick=()=>held?resume():pause(true);
    lock.onclick=()=>locked?resume():pause(true);
    find.onclick=openSearch;
    field.oninput=search;
    field.onkeydown=e=>{
      if (e.key==='Enter') move(e.shiftKey?-1:1);
      if (e.key==='Escape') close.click();
    };
    close.onclick=()=>{ hideSearch(); if (!locked && bottom() && !selection()) resume(); term.focus(); };
    prev.onclick=()=>move(-1); next.onclick=()=>move(1);
    for(const el of [cases,regex]) el.onclick=()=>{ set(el,!pressed(el)); search(); };
    color.onclick=()=>{set(color,!pressed(color)); paint();};
    stamp.onclick=()=>{set(stamp,!pressed(stamp)); options.setTimestamp?.(pressed(stamp));};
    limit.onchange=()=>{
      if(term.buffer.active.baseY>Number(limit.value)) overflow=true;
      term.options.scrollback=Number(limit.value); status(); if(!panel.hidden) search();
    };
    save.onclick=()=>{
      if (options.saveLog) return options.saveLog();
      const a=document.createElement('a');
      a.href=URL.createObjectURL(new Blob([log.blocks.join('')],{type:'text/plain;charset=utf-8'}));
      a.download=(options.name||'serial')+'-'+Date.now()+'.log'; a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),1000);
    };
    listen(document,'keydown',e=>{
      if (host.getClientRects().length && (e.ctrlKey||e.metaKey) && e.key.toLowerCase()==='f') {
        e.preventDefault(); e.stopPropagation(); openSearch();
      }
    },true);
    // Older xterm builds suppress onScroll for native scrollbar/wheel events.
    function syncPosition() {
        if (!bottom() && !held) pause();
        else if (bottom() && held && !locked && panel.hidden && !selection()) resume();
        paint();
    }
    listen(host.querySelector('.xterm-viewport'), 'scroll', syncPosition);
    subs.push(term.onRender(paint), term.onResize(()=>{paint(); if(!panel.hidden) search();}),
      term.onScroll(syncPosition),
      term.onSelectionChange(()=>{ if(selection()&&!held) pause(); }));
    status();
    return {write, save:()=>save.click(), logText:()=>log.blocks.join(''), openSearch, resume, setStamp:on=>set(stamp,on),
      sent(){ if(held&&!locked) resume(); },
      clear(){ queue.clear(); overflow=false; resume(); },
      dispose(){
        disposed=true; stopScan(); clearTimeout(statusTimer); clearTimeout(pumpTimer);
        cancelAnimationFrame(frame); events.abort(); subs.forEach(s=>s.dispose());
        queue.clear(); log.clear(); bar.remove(); layer.remove();
      }
    };
  }
  window.SerialReview={attach};
})();
