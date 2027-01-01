// ─── Session ID & Multi-Turn State ────────────────────────────────────────────
let sessionId = crypto.randomUUID();
let turnCount = 0;
window.jaaduSessionId = sessionId;

// ─── DOM refs ─────────────────────────────────────────────────────────────────
const chat         = document.getElementById('chat');
const form         = document.getElementById('chatForm');
const question     = document.getElementById('question');
const trace        = document.getElementById('trace');
const sourceUsed   = document.getElementById('sourceUsed');
const clearChatBtn = document.getElementById('clearChat');
const sessionBadge = document.getElementById('sessionBadge');

// A static page can load while the API is asleep. Share one readiness check
// across concurrent actions, and only retry the read-only health request.
let readyUntil = 0;
let pendingStartup = null;

async function waitForApi() {
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), Math.min(12000, deadline - Date.now()));
    try {
      const response = await fetch('/api/health', {
        cache: 'no-store',
        headers: { Accept: 'application/json' },
        signal: controller.signal
      });
      if (response.ok && (await response.json()).status === 'ok') {
        readyUntil = Date.now() + 10 * 60 * 1000;
        return;
      }
    } catch {
      // A starting instance may return a loading page or time out.
    } finally {
      clearTimeout(timeout);
    }
    await new Promise(resolve => setTimeout(resolve, 2500));
  }
  throw new Error('Jaadu could not connect. Please try again.');
}

function ensureApiReady() {
  if (Date.now() < readyUntil) return Promise.resolve();
  if (!pendingStartup) {
    pendingStartup = waitForApi().finally(() => { pendingStartup = null; });
  }
  return pendingStartup;
}

// Start on page load. A later action can retry if this background attempt fails.
ensureApiReady().catch(() => {});

async function apiFetch(url, options, onReady) {
  await ensureApiReady();
  if (options?.signal?.aborted) throw options.signal.reason;
  onReady?.();
  const response = await fetch(url, options);
  if (response.status >= 500 || response.headers.get('content-type')?.includes('text/html')) {
    readyUntil = 0;
  }
  return response;
}

function updateSessionBadge() {
  if (sessionBadge) {
    sessionBadge.textContent = `Turn ${turnCount} · Memory On`;
  }
}

const SPARKLE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.8a2 2 0 0 0 1.3 1.3L21 12l-5.8 1.9a2 2 0 0 0-1.3 1.3L12 21l-1.9-5.8a2 2 0 0 0-1.3-1.3L3 12l5.8-1.9a2 2 0 0 0 1.3-1.3L12 3z"/></svg>`;

// ─── Helpers ──────────────────────────────────────────────────────────────────
function escapeHtml(s = '') {
  return s.replace(/[&<>'"]/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
  }[c]));
}

function formatText(raw = '') {
  const lines = escapeHtml(raw).split('\n');
  const out = [];
  let inUl = false, inOl = false;

  const closeLists = () => {
    if (inUl) { out.push('</ul>'); inUl = false; }
    if (inOl) { out.push('</ol>'); inOl = false; }
  };

  const inlineFmt = s =>
    s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
     .replace(/`([^`]+)`/g, '<code>$1</code>');

  for (const line of lines) {
    const t = line.trim();
    const ulM = t.match(/^[-*]\s+(.+)/);
    const olM = t.match(/^\d+\.\s+(.+)/);
    if (ulM) {
      if (inOl) { out.push('</ol>'); inOl = false; }
      if (!inUl) { out.push('<ul>'); inUl = true; }
      out.push(`<li>${inlineFmt(ulM[1])}</li>`);
    } else if (olM) {
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (!inOl) { out.push('<ol>'); inOl = true; }
      out.push(`<li>${inlineFmt(olM[1])}</li>`);
    } else if (!t) {
      closeLists();
    } else {
      closeLists();
      out.push(`<p>${inlineFmt(t)}</p>`);
    }
  }
  closeLists();
  return out.join('');
}

function getSourceMeta(source = '') {
  const s = source.toLowerCase();
  if (s.includes('private_kb'))    return { label: 'Private KB',            cls: '' };
  if (s.includes('web'))           return { label: 'Web Search',            cls: 'src-web' };
  if (s.includes('direct'))        return { label: 'Direct Answer',         cls: 'src-direct' };
  if (s.includes('insufficient'))  return { label: 'Insufficient Evidence', cls: 'src-insufficient' };
  return { label: source, cls: '' };
}

// ─── Pipeline step highlighting ───────────────────────────────────────────────
function resetPipelineSteps() {
  document.querySelectorAll('.flow-step').forEach(el => {
    el.classList.remove('active', 'done');
  });
}

function activateStep(stepNum) {
  // stepNum: "01".."06"
  document.querySelectorAll('.flow-step').forEach(el => {
    const s = el.dataset.step;
    if (!s) return;
    if (s < stepNum) {
      el.classList.remove('active');
      el.classList.add('done');
    } else if (s === stepNum) {
      el.classList.remove('done');
      el.classList.add('active');
    } else {
      el.classList.remove('active', 'done');
    }
  });
}

function completeAllSteps() {
  document.querySelectorAll('.flow-step').forEach(el => {
    el.classList.remove('active');
    el.classList.add('done');
  });
}

// ─── Trace panel ──────────────────────────────────────────────────────────────
const tracePanel = document.getElementById('tracePanel');
const traceDialog = document.getElementById('traceDialog');
const tracePanelContainer = tracePanel.parentElement;
const compactTrace = window.matchMedia('(max-width: 1120px)');

document.getElementById('openTrace').addEventListener('click', () => {
  traceDialog.appendChild(tracePanel);
  traceDialog.showModal();
});

document.getElementById('closeTrace').addEventListener('click', () => traceDialog.close());

traceDialog.addEventListener('close', () => tracePanelContainer.appendChild(tracePanel));

compactTrace.addEventListener('change', ({ matches }) => {
  if (!matches && traceDialog.open) traceDialog.close();
});

function renderTrace(items = []) {
  trace.innerHTML = items.length
    ? items.map((x, idx) => `
        <div class="trace-item">
          <span class="trace-idx">${String(idx + 1).padStart(2, '0')}</span>
          <span>${escapeHtml(x)}</span>
        </div>`).join('')
    : '<div class="empty">Waiting for a question...</div>';
}

function appendTraceItem(text, idx) {
  const empty = trace.querySelector('.empty');
  if (empty) empty.remove();
  const item = document.createElement('div');
  item.className = 'trace-item';
  item.innerHTML = `<span class="trace-idx">${String(idx).padStart(2, '0')}</span><span>${escapeHtml(text)}</span>`;
  trace.appendChild(item);
  trace.scrollTop = trace.scrollHeight;
}

// ─── Message rendering ────────────────────────────────────────────────────────
function renderTicketCard(ticket) {
  const priority = String(ticket.priority || 'P3').toUpperCase();
  const pCls = ['p1', 'p2', 'p3', 'p4'].includes(priority.toLowerCase()) ? priority.toLowerCase() : 'p3';
  const slaText = [ticket.sla_response, ticket.sla_resolution].filter(Boolean).join(' / ') || 'Standard';

  const card = document.createElement('div');
  card.className = 'ticket-card';
  card.innerHTML = `
    <div class="ticket-card-head">
      <div class="ticket-badges">
        <span class="ticket-id">TICKET #${escapeHtml(String(ticket.id ?? 'NEW'))}</span>
        <span class="ticket-priority ${pCls}">${escapeHtml(priority)}</span>
      </div>
      <span class="ticket-status">${escapeHtml(String(ticket.status || 'open'))}</span>
    </div>
    <div class="ticket-title">${escapeHtml(ticket.title || 'IT Support Escalation')}</div>
    <div class="ticket-meta-grid">
      <div class="ticket-meta-item">
        <span>Assigned Team</span>
        <strong>${escapeHtml(ticket.assigned_team || 'Service Desk')}</strong>
      </div>
      <div class="ticket-meta-item">
        <span>Escalation Contact</span>
        <strong>${escapeHtml(ticket.contact || 'helpdesk@jaadu.com')}</strong>
      </div>
      <div class="ticket-meta-item">
        <span>SLA (Resp / Res)</span>
        <strong>${escapeHtml(slaText)}</strong>
      </div>
    </div>
    <div class="ticket-summary">${escapeHtml(ticket.summary || '')}</div>`;
  return card;
}

function addMessage(role, text, source = '', citations = [], auditId = null, userQuestion = '') {
  const wrap = document.createElement('div');
  wrap.className = `message ${role}`;
  if (auditId)   wrap.dataset.auditId   = auditId;
  wrap.dataset.sessionId = sessionId;

  const citeHtml = citations.length
    ? `<div class="citations">
         <div class="citations-title">Sources</div>
         <div class="cite-list">
           ${citations.map((c, idx) => {
             const title = escapeHtml(c.title || 'Source');
             const isWeb = (c.type || '').toLowerCase() === 'web' || Boolean(c.url);
             const typeTag = `<span class="cite-type-tag ${isWeb ? 'web' : ''}">${isWeb ? 'WEB' : 'KB'}</span>`;
             if (c.snippet) {
               return `<button type="button" class="cite-chip cite-expandable" data-cite-idx="${idx}" aria-expanded="false">${typeTag}<span>${title}</span><span class="cite-chevron">▾</span></button>`;
             }
             return c.url
               ? `<a class="cite-chip" href="${escapeHtml(c.url)}" target="_blank" rel="noopener">${typeTag}<span>${title} ↗</span></a>`
               : `<span class="cite-chip">${typeTag}<span>${title}</span></span>`;
           }).join('')}
         </div>
         <div class="cite-excerpt-box hidden">
           <div class="cite-excerpt-head">
             <span class="cite-excerpt-title"></span>
             <a class="cite-ext-link hidden" href="#" target="_blank" rel="noopener">Open source ↗</a>
           </div>
           <p class="cite-excerpt-text"></p>
         </div>
       </div>` : '';

  let footerHtml = '';
  if (role === 'assistant' && source) {
    const meta = getSourceMeta(source);
    const feedbackBtns = auditId
      ? `<button class="action-btn feedback-btn" data-feedback="up" type="button" aria-pressed="false" title="Helpful answer">👍 Helpful</button>
         <button class="action-btn feedback-btn" data-feedback="down" type="button" aria-pressed="false" title="Unhelpful answer">👎</button>`
      : '';
    const escalateHighlight = source.toLowerCase().includes('insufficient') ? ' highlight-escalate' : '';
    const escalateBtn = userQuestion
      ? `<button class="action-btn escalate-btn${escalateHighlight}" type="button" title="Draft and create an IT support ticket">🎫 Raise IT Ticket</button>`
      : '';

    footerHtml = `
      <div class="bubble-footer">
        <span class="answer-source ${meta.cls}">${escapeHtml(meta.label)}</span>
        <div class="bubble-actions">
          ${feedbackBtns}
          ${escalateBtn}
          <button class="copy-btn" type="button">Copy</button>
        </div>
      </div>`;
  }

  wrap.innerHTML = `
    <div class="avatar" aria-hidden="true">${SPARKLE_ICON}</div>
    <div class="bubble">
      <div class="bubble-content">${role === 'user' ? `<p>${escapeHtml(text)}</p>` : formatText(text)}</div>
      ${citeHtml}
      ${footerHtml}
    </div>`;

  const bubble = wrap.querySelector('.bubble');
  const copyBtn = wrap.querySelector('.copy-btn');
  if (copyBtn) {
    copyBtn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = 'Copied!';
        setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1500);
      } catch { copyBtn.textContent = 'Failed'; }
    });
  }

  // Feedback buttons (Step 4)
  const feedbackButtons = wrap.querySelectorAll('.feedback-btn');
  const escalateBtn = wrap.querySelector('.escalate-btn');
  if (auditId && feedbackButtons.length) {
    feedbackButtons.forEach(btn => {
      btn.addEventListener('click', async () => {
        const val = btn.dataset.feedback;
        feedbackButtons.forEach(b => { b.disabled = true; });
        try {
          const r = await apiFetch(`/api/audit/${auditId}/feedback`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ feedback: val })
          });
          if (!r.ok) {
            const err = await r.json().catch(() => ({}));
            throw new Error(err.detail || 'Feedback failed');
          }
          feedbackButtons.forEach(b => {
            b.classList.remove('selected-up', 'selected-down');
            b.setAttribute('aria-pressed', 'false');
          });
          btn.classList.add(val === 'up' ? 'selected-up' : 'selected-down');
          btn.setAttribute('aria-pressed', 'true');
          if (val === 'down' && escalateBtn && !escalateBtn.classList.contains('ticket-done')) {
            escalateBtn.classList.add('highlight-escalate');
          }
        } catch (err) {
          console.error('Feedback error:', err);
        } finally {
          feedbackButtons.forEach(b => { b.disabled = false; });
        }
      });
    });
  }

  // One-click IT Ticket Escalation (Step 4)
  if (escalateBtn && userQuestion) {
    escalateBtn.addEventListener('click', async () => {
      const existingErr = bubble.querySelector('.ticket-error');
      if (existingErr) existingErr.remove();

      escalateBtn.disabled = true;
      const origLabel = escalateBtn.textContent;
      escalateBtn.textContent = 'Drafting Ticket...';

      try {
        const r = await apiFetch('/api/tickets', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            question: userQuestion,
            answer: text || '',
            source_used: source || '',
            audit_id: auditId || null,
            session_id: sessionId || '',
            user_notes: ''
          })
        });
        const ticket = await r.json().catch(() => ({}));
        if (!r.ok) {
          throw new Error(ticket.detail || 'Failed to create ticket');
        }
        escalateBtn.textContent = `✓ Ticket #${ticket.id}`;
        escalateBtn.classList.remove('highlight-escalate');
        escalateBtn.classList.add('ticket-done');
        bubble.appendChild(renderTicketCard(ticket));
        chat.scrollTop = chat.scrollHeight;
      } catch (err) {
        escalateBtn.disabled = false;
        escalateBtn.textContent = origLabel;
        const errEl = document.createElement('div');
        errEl.className = 'ticket-error';
        errEl.textContent = `Ticket error: ${err.message}`;
        bubble.appendChild(errEl);
      }
    });
  }

  // Expandable citation excerpts (Step 3)
  const excerptBox = wrap.querySelector('.cite-excerpt-box');
  if (excerptBox && citations.length) {
    const excerptTitle = excerptBox.querySelector('.cite-excerpt-title');
    const excerptText  = excerptBox.querySelector('.cite-excerpt-text');
    const excerptLink  = excerptBox.querySelector('.cite-ext-link');
    const citeBtns     = wrap.querySelectorAll('.cite-expandable');

    citeBtns.forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.citeIdx);
        const cite = citations[idx];
        if (!cite) return;

        const wasExpanded = btn.getAttribute('aria-expanded') === 'true';
        citeBtns.forEach(b => b.setAttribute('aria-expanded', 'false'));

        if (wasExpanded) {
          excerptBox.classList.add('hidden');
          return;
        }

        btn.setAttribute('aria-expanded', 'true');
        excerptTitle.textContent = cite.title || 'Source excerpt';
        excerptText.textContent  = cite.snippet || '';
        if (cite.url) {
          excerptLink.href = cite.url;
          excerptLink.classList.remove('hidden');
        } else {
          excerptLink.removeAttribute('href');
          excerptLink.classList.add('hidden');
        }
        excerptBox.classList.remove('hidden');
        chat.scrollTop = chat.scrollHeight;
      });
    });
  }

  chat.appendChild(wrap);
  chat.scrollTop = chat.scrollHeight;
  return wrap;
}

function addThinkingMessage() {
  const wrap = document.createElement('div');
  wrap.className = 'message assistant thinking-message';
  wrap.innerHTML = `
    <div class="avatar" aria-hidden="true">${SPARKLE_ICON}</div>
    <div class="bubble">
      <div class="thinking-dots" aria-label="Jaadu is thinking">
        <span></span><span></span><span></span>
      </div>
    </div>`;
  chat.appendChild(wrap);
  chat.scrollTop = chat.scrollHeight;
  return wrap;
}

// ─── SSE-based askAgent ───────────────────────────────────────────────────────
let activeController = null;

async function askAgent(q) {
  if (activeController) activeController.abort();
  const controller = new AbortController();
  activeController = controller;

  addMessage('user', q);
  question.value = '';
  question.style.height = 'auto';

  // Reset trace + pipeline
  trace.innerHTML = '<div class="empty">Starting LangGraph workflow...</div>';
  sourceUsed.textContent = 'Running...';
  resetPipelineSteps();

  const thinkingEl = addThinkingMessage();
  const startupMessage = document.createElement('div');
  startupMessage.setAttribute('role', 'status');
  thinkingEl.querySelector('.bubble').appendChild(startupMessage);
  const startupTimer = setTimeout(() => {
    startupMessage.textContent = 'Jaadu is starting up. Your question will send automatically.';
    chat.scrollTop = chat.scrollHeight;
  }, 1500);
  controller.signal.addEventListener('abort', () => {
    clearTimeout(startupTimer);
    thinkingEl.remove();
  }, { once: true });
  const btn = form.querySelector('button[type="submit"]');
  btn.disabled = true;

  let traceCount = 0;

  try {
    const res = await apiFetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question: q, session_id: sessionId }),
      signal: controller.signal
    }, () => {
      clearTimeout(startupTimer);
      startupMessage.remove();
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: 'Stream request failed' }));
      throw new Error(err.detail || 'Stream request failed');
    }
    if (!res.headers.get('content-type')?.includes('text/event-stream')) {
      throw new Error('Jaadu is still starting. Please try again.');
    }

    // Parse SSE from fetch ReadableStream
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let eventType = 'message';

    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error('The connection closed before Jaadu finished. Please try again.');
      buffer += decoder.decode(value, { stream: true });

      // Process complete SSE lines
      const lines = buffer.split('\n');
      buffer = lines.pop(); // keep incomplete line

      for (const line of lines) {
        if (line.startsWith('event:')) {
          eventType = line.slice(6).trim();
        } else if (line.startsWith('data:')) {
          const raw = line.slice(5).trim();
          if (!raw || raw === '[DONE]') { eventType = 'message'; continue; }

          let payload;
          try { payload = JSON.parse(raw); } catch { eventType = 'message'; continue; }

          if (eventType === 'start') {
            // Stream started — sync sessionId & keep thinking dots
            if (payload.session_id) {
              sessionId = payload.session_id;
              window.jaaduSessionId = sessionId;
            }
            trace.innerHTML = '';
            traceCount = 0;

          } else if (eventType === 'step') {
            // A pipeline step is in progress
            const stepNum = payload.step;   // "01"–"06"
            const label   = payload.label || payload.node || '';
            const traceItem = payload.trace_item || label;

            activateStep(stepNum);
            traceCount++;
            appendTraceItem(traceItem, traceCount);

          } else if (eventType === 'done') {
            // Final answer received
            thinkingEl.remove();
            completeAllSteps();

            const { answer, source_used, citations, trace: traceItems, audit_id, session_id } = payload;
            if (session_id) {
              sessionId = session_id;
              window.jaaduSessionId = sessionId;
            }
            turnCount++;
            updateSessionBadge();

            // Re-render trace from full list if provided
            if (traceItems && traceItems.length) {
              trace.innerHTML = '';
              traceItems.forEach((item, i) => appendTraceItem(item, i + 1));
            }

            addMessage('assistant', answer || '', source_used || '', citations || [], audit_id || null, q);
            sourceUsed.textContent = getSourceMeta(source_used).label;
            return;

          } else if (eventType === 'error') {
            thinkingEl.remove();
            addMessage('assistant', `Error: ${payload.detail || payload.message || 'Unknown error'}`);
            renderTrace(['Request failed']);
            sourceUsed.textContent = 'Error';
            return;
          }

          eventType = 'message'; // reset after consuming data line
        }
        // blank line = event separator, no action needed
      }
    }

  } catch (e) {
    if (thinkingEl.parentNode) thinkingEl.remove();
    if (!controller.signal.aborted) {
      addMessage('assistant', `Error: ${e.message}`);
      renderTrace(['Request failed']);
      sourceUsed.textContent = 'Error';
    }
  } finally {
    clearTimeout(startupTimer);
    if (activeController === controller) {
      activeController = null;
      btn.disabled = false;
      question.focus();
    }
  }
}

// ─── Form submit & keyboard shortcuts ─────────────────────────────────────────
form.addEventListener('submit', e => {
  e.preventDefault();
  const q = question.value.trim();
  if (q) askAgent(q);
});

question.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    const q = question.value.trim();
    if (q) askAgent(q);
  }
});

question.addEventListener('input', () => {
  question.style.height = 'auto';
  question.style.height = `${Math.min(question.scrollHeight, 140)}px`;
});

document.querySelectorAll('.example').forEach(b =>
  b.addEventListener('click', () => askAgent(b.textContent.trim()))
);

// ─── New Chat / Clear ─────────────────────────────────────────────────────────
if (clearChatBtn) {
  clearChatBtn.addEventListener('click', () => {
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = false;

    // Clear the previous session in the background so New Chat works during startup.
    apiFetch('/api/session/reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId })
    }).catch(() => {});

    // Generate a fresh session ID & reset turn counter
    sessionId = crypto.randomUUID();
    turnCount = 0;
    window.jaaduSessionId = sessionId;
    updateSessionBadge();

    chat.innerHTML = `
      <div class="message assistant welcome-message">
        <div class="avatar" aria-hidden="true">${SPARKLE_ICON}</div>
        <div class="bubble">
          <div class="welcome-title">How can I help you today?</div>
          <p>Ask me anything about IT support &mdash; VPN, passwords, MFA, software, or device troubleshooting. I check your company's private knowledge base first, and fall back to the web only when needed.</p>
        </div>
      </div>`;

    question.value = '';
    question.style.height = 'auto';
    renderTrace([]);
    sourceUsed.textContent = '—';
    resetPipelineSteps();
    question.focus();

    const labelSpan = clearChatBtn.querySelector('span');
    if (labelSpan) {
      labelSpan.textContent = 'Cleared!';
      setTimeout(() => { labelSpan.textContent = 'New Chat'; }, 900);
    }
  });
}

// ─── Upload modal + Drag & Drop ───────────────────────────────────────────────
const modal        = document.getElementById('uploadModal');
const fileInput    = document.getElementById('fileInput');
const fileLabel    = document.getElementById('fileLabel');
const dropZone     = document.getElementById('dropZone');
const uploadStatus = document.getElementById('uploadStatus');

const closeModal = () => modal.classList.add('hidden');
function openUploadModal() {
  uploadStatus.textContent = '';
  uploadStatus.className = 'upload-status';
  modal.classList.remove('hidden');
}

document.querySelectorAll('[data-open-upload]').forEach(button => {
  button.addEventListener('click', openUploadModal);
});
document.getElementById('closeUpload').onclick = closeModal;
modal.addEventListener('click', e => { if (e.target === modal) closeModal(); });
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !modal.classList.contains('hidden')) closeModal();
});

const updateFileLabel = file => {
  if (file) {
    const kb = (file.size / 1024).toFixed(1);
    fileLabel.textContent = `${file.name} (${kb} KB)`;
  } else {
    fileLabel.textContent = 'Click to choose a file or drag & drop';
  }
};

fileInput.addEventListener('change', () => updateFileLabel(fileInput.files[0]));

['dragenter', 'dragover'].forEach(evt =>
  dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.add('dragover'); })
);
['dragleave', 'drop'].forEach(evt =>
  dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.remove('dragover'); })
);
dropZone.addEventListener('drop', e => {
  const files = e.dataTransfer.files;
  if (files.length) { fileInput.files = files; updateFileLabel(files[0]); }
});

const uploadButton = document.getElementById('uploadBtn');
uploadButton.onclick = async () => {
  const file = fileInput.files[0];
  const key  = document.getElementById('adminKey').value;
  if (!file) {
    uploadStatus.textContent = 'Please choose a file first.';
    uploadStatus.className = 'upload-status err';
    return;
  }
  uploadButton.disabled = true;
  uploadStatus.textContent = 'Connecting to Jaadu...';
  uploadStatus.className = 'upload-status';

  const fd = new FormData();
  fd.append('file', file);

  try {
    const r = await apiFetch('/api/ingest', {
      method: 'POST',
      headers: { 'X-Admin-Key': key },
      body: fd
    }, () => {
      uploadStatus.textContent = 'Chunking, embedding & indexing document...';
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || 'Upload failed');
    uploadStatus.textContent = `Indexed ${d.file} (${d.chunks} chunks added to Pinecone).`;
    uploadStatus.className = 'upload-status ok';
  } catch (e) {
    uploadStatus.textContent = `Error: ${e.message}`;
    uploadStatus.className = 'upload-status err';
  } finally {
    uploadButton.disabled = false;
  }
};

// ─── Analytics & KB Gap Dashboard Modal (Step 5) ──────────────────────────────
const analyticsModal   = document.getElementById('analyticsModal');
const analyticsBody    = document.getElementById('analyticsBody');
const openAnalyticsBtn = document.getElementById('openAnalytics');
const closeAnalyticsBtn = document.getElementById('closeAnalytics');
const refreshAnalyticsBtn = document.getElementById('refreshAnalytics');

let activeAnalyticsTab = 'all';

function formatShortTime(iso = '') {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19);
  return d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function renderAnalyticsDashboard(data) {
  const breakdown = data.source_breakdown || {};
  const gaps      = data.knowledge_gaps || [];
  const downvoted = data.downvoted_answers || [];
  const tickets   = data.recent_tickets || [];
  const logs      = data.recent_logs || [];
  const rate      = Number(data.kb_deflection_rate ?? 0).toFixed(1);

  const sourceLabels = {
    private_kb: 'Private KB',
    web_search: 'Web Search',
    direct: 'Direct',
    insufficient_evidence: 'Insufficient Evidence'
  };

  const sourcePills = Object.entries(breakdown).map(([k, v]) =>
    `<span class="source-mix-pill">${escapeHtml(sourceLabels[k] || k)}:<strong>${escapeHtml(String(v))}</strong></span>`
  ).join('');

  const gapsHtml = gaps.length
    ? `<div class="analytics-table-wrap"><table class="analytics-table">
         <thead><tr><th>Unanswered Query (KB Gap)</th><th>Count</th><th>Last Seen</th></tr></thead>
         <tbody>${gaps.map(g => `
           <tr>
             <td class="cell-primary">${escapeHtml(g.question || '')}</td>
             <td class="mono">${escapeHtml(String(g.count ?? 0))}</td>
             <td class="mono">${escapeHtml(formatShortTime(g.last_seen))}</td>
           </tr>`).join('')}</tbody>
       </table></div>`
    : '<div class="empty">No knowledge gaps recorded yet.</div>';

  const downvotedHtml = downvoted.length
    ? `<div class="analytics-table-wrap"><table class="analytics-table">
         <thead><tr><th>ID</th><th>Question</th><th>Source</th><th>Answer Excerpt</th></tr></thead>
         <tbody>${downvoted.map(d => {
           const snippet = (d.answer || '').length > 140 ? `${d.answer.slice(0, 140)}…` : (d.answer || '—');
           return `<tr>
             <td class="mono">#${escapeHtml(String(d.id))}</td>
             <td class="cell-primary">${escapeHtml(d.question || '')}</td>
             <td class="mono">${escapeHtml(getSourceMeta(d.source_used).label)}</td>
             <td>${escapeHtml(snippet)}</td>
           </tr>`;
         }).join('')}</tbody>
       </table></div>`
    : '<div class="empty">No downvoted answers yet.</div>';

  const ticketsHtml = tickets.length
    ? `<div class="analytics-table-wrap"><table class="analytics-table">
         <thead><tr><th>Ticket</th><th>Priority</th><th>Title</th><th>Assigned Team</th><th>SLA Resp</th><th>Status</th></tr></thead>
         <tbody>${tickets.map(t => {
           const pri = String(t.priority || 'P3').toUpperCase();
           const pCls = ['p1', 'p2', 'p3', 'p4'].includes(pri.toLowerCase()) ? pri.toLowerCase() : 'p3';
           return `<tr>
             <td class="mono">#${escapeHtml(String(t.id))}</td>
             <td><span class="ticket-priority ${pCls}">${escapeHtml(pri)}</span></td>
             <td class="cell-primary">${escapeHtml(t.title || t.user_question || '')}</td>
             <td>${escapeHtml(t.assigned_team || '')}</td>
             <td class="mono">${escapeHtml(t.sla_response || '')}</td>
             <td class="mono">${escapeHtml(t.status || 'open')}</td>
           </tr>`;
         }).join('')}</tbody>
       </table></div>`
    : '<div class="empty">No escalation tickets created yet.</div>';

  const logsHtml = logs.length
    ? `<div class="analytics-table-wrap"><table class="analytics-table">
         <thead><tr><th>ID</th><th>Question</th><th>Source</th><th>Feedback</th><th>Time</th></tr></thead>
         <tbody>${logs.map(l => {
           const fb = l.feedback === 'up' ? '👍' : l.feedback === 'down' ? '👎' : '—';
           return `<tr>
             <td class="mono">#${escapeHtml(String(l.id))}</td>
             <td class="cell-primary">${escapeHtml(l.question || '')}</td>
             <td class="mono">${escapeHtml(getSourceMeta(l.source_used).label)}</td>
             <td class="mono">${fb}</td>
             <td class="mono">${escapeHtml(formatShortTime(l.created_at))}</td>
           </tr>`;
         }).join('')}</tbody>
       </table></div>`
    : '<div class="empty">No queries logged yet.</div>';

  const show = tab => (activeAnalyticsTab === 'all' || activeAnalyticsTab === tab) ? '' : ' hidden';

  analyticsBody.innerHTML = `
    <div class="analytics-kpis">
      <div class="kpi-card">
        <div class="kpi-label">Total Queries</div>
        <div class="kpi-value">${escapeHtml(String(data.total_queries ?? 0))}</div>
        <div class="kpi-sub">Logged in SQLite audit</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">KB Deflection Rate</div>
        <div class="kpi-value accent">${escapeHtml(rate)}%</div>
        <div class="kpi-sub">${escapeHtml(String(data.kb_deflected_count ?? 0))} answered from Private KB</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Knowledge Gaps</div>
        <div class="kpi-value amber">${escapeHtml(String(gaps.length))}</div>
        <div class="kpi-sub">Distinct unanswered topics</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">IT Tickets</div>
        <div class="kpi-value cyan">${escapeHtml(String(tickets.length))}</div>
        <div class="kpi-sub">${escapeHtml(String(downvoted.length))} downvoted answers</div>
      </div>
    </div>

    <div class="source-mix">${sourcePills}</div>

    <div class="analytics-tabs" role="tablist">
      <button type="button" class="tab-btn ${activeAnalyticsTab === 'all' ? 'active' : ''}" data-tab="all">All Overview</button>
      <button type="button" class="tab-btn ${activeAnalyticsTab === 'gaps' ? 'active' : ''}" data-tab="gaps">Knowledge Gaps (${gaps.length})</button>
      <button type="button" class="tab-btn ${activeAnalyticsTab === 'downvoted' ? 'active' : ''}" data-tab="downvoted">Downvoted (${downvoted.length})</button>
      <button type="button" class="tab-btn ${activeAnalyticsTab === 'tickets' ? 'active' : ''}" data-tab="tickets">Tickets (${tickets.length})</button>
      <button type="button" class="tab-btn ${activeAnalyticsTab === 'logs' ? 'active' : ''}" data-tab="logs">Recent Log (${logs.length})</button>
    </div>

    <div class="analytics-section${show('gaps')}" data-section="gaps">
      <h3 class="analytics-section-title">Knowledge Gaps (Insufficient Evidence)</h3>
      ${gapsHtml}
    </div>
    <div class="analytics-section${show('downvoted')}" data-section="downvoted">
      <h3 class="analytics-section-title">Downvoted Answers</h3>
      ${downvotedHtml}
    </div>
    <div class="analytics-section${show('tickets')}" data-section="tickets">
      <h3 class="analytics-section-title">Recent Escalation Tickets</h3>
      ${ticketsHtml}
    </div>
    <div class="analytics-section${show('logs')}" data-section="logs">
      <h3 class="analytics-section-title">Recent Query Audit Log</h3>
      ${logsHtml}
    </div>`;

  analyticsBody.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      activeAnalyticsTab = btn.dataset.tab || 'all';
      analyticsBody.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b === btn));
      analyticsBody.querySelectorAll('.analytics-section').forEach(sec => {
        const match = activeAnalyticsTab === 'all' || sec.dataset.section === activeAnalyticsTab;
        sec.classList.toggle('hidden', !match);
      });
    });
  });
}

async function loadAnalytics() {
  if (!analyticsBody) return;
  analyticsBody.innerHTML = '<div class="empty">Loading analytics...</div>';
  try {
    const res = await apiFetch('/api/audit?limit=25');
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Failed to load analytics');
    renderAnalyticsDashboard(data);
  } catch (err) {
    analyticsBody.innerHTML = `<div class="upload-status err">Error loading analytics: ${escapeHtml(err.message)}</div>`;
  }
}

if (analyticsModal) {
  const closeAnalyticsModal = () => analyticsModal.classList.add('hidden');
  if (openAnalyticsBtn) {
    openAnalyticsBtn.addEventListener('click', () => {
      activeAnalyticsTab = 'all';
      analyticsModal.classList.remove('hidden');
      loadAnalytics();
    });
  }
  if (closeAnalyticsBtn) closeAnalyticsBtn.addEventListener('click', closeAnalyticsModal);
  if (refreshAnalyticsBtn) refreshAnalyticsBtn.addEventListener('click', loadAnalytics);
  analyticsModal.addEventListener('click', e => { if (e.target === analyticsModal) closeAnalyticsModal(); });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !analyticsModal.classList.contains('hidden')) closeAnalyticsModal();
  });
}
