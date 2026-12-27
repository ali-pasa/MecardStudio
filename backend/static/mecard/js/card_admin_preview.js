(() => {
  const dialog = document.getElementById('card-preview-dialog');
  const title = document.getElementById('card-preview-title');
  const status = document.getElementById('card-preview-status');
  const stage = document.getElementById('card-preview-stage');
  const frame = document.getElementById('card-preview-frame');
  const loadingOverlay = document.getElementById('card-preview-loading');
  const loadingText = document.getElementById('card-preview-loading-text');
  const promptForm = document.getElementById('card-prompt-form');
  const promptInput = document.getElementById('card-prompt-input');
  const promptSubmit = document.getElementById('card-prompt-submit');
  const promptError = document.getElementById('card-prompt-error');
  const undoButton = document.getElementById('card-prompt-undo');
  const metaLabel = document.getElementById('card-prompt-meta');
  const historyContainer = document.getElementById('card-prompt-history');
  const closeButton = dialog?.querySelector('[data-card-preview-close]');

  if (!dialog || !title || !status || !stage || !frame) return;

  const nativeWidth = 480;
  let aspectRatio = 1.6;
  let resizeObserver;
  let activeCard = null;
  let historyItems = [];
  let isBusy = false;
  let didMutate = false;

  function getCookie(name) {
    const value = `; ${document.cookie}`;
    const parts = value.split(`; ${name}=`);
    if (parts.length === 2) {
      return parts.pop().split(';').shift();
    }
    return '';
  }

  async function readJsonResponse(response, fallbackMessage) {
    const text = await response.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      if (response.redirected) {
        throw new Error('Your session may have expired. Refresh the page and sign in again.');
      }
      throw new Error(`${fallbackMessage} (HTTP ${response.status}).`);
    }
    if (!response.ok) {
      throw new Error(data.error || data.detail || fallbackMessage);
    }
    return data;
  }

  function showError(message) {
    if (!promptError) return;
    if (message) {
      promptError.textContent = message;
      promptError.hidden = false;
    } else {
      promptError.textContent = '';
      promptError.hidden = true;
    }
  }

  function setBusy(busy, overlayMessage = 'Applying changes…') {
    isBusy = busy;
    if (loadingOverlay) {
      if (loadingText) {
        loadingText.textContent = overlayMessage;
      } else {
        loadingOverlay.textContent = overlayMessage;
      }
      loadingOverlay.hidden = !busy;
    }
    if (promptInput) promptInput.disabled = busy;
    if (promptSubmit) {
      promptSubmit.disabled = busy;
      promptSubmit.textContent = busy ? 'Applying…' : 'Apply';
    }
    if (closeButton) closeButton.disabled = busy;
    dialog.querySelectorAll('[data-prompt-chip]').forEach((chip) => {
      chip.disabled = busy;
    });
    updateUndoState();
    if (historyContainer) {
      historyContainer.querySelectorAll('.card-prompt-history__restore').forEach((btn) => {
        btn.disabled = busy;
      });
    }
  }

  function findUndoTarget() {
    if (historyItems.length < 2) return null;
    const latest = historyItems[historyItems.length - 1];
    const skipSeq =
      latest && latest.action === 'revert' && latest.meta_data
        ? latest.meta_data.reverted_to_sequence
        : null;
    for (let i = historyItems.length - 2; i >= 0; i -= 1) {
      const item = historyItems[i];
      if (!item || !item.has_snapshot) continue;
      if (skipSeq !== null && item.sequence === skipSeq) continue;
      return item;
    }
    return null;
  }

  function updateUndoState() {
    if (!undoButton) return;
    const target = findUndoTarget();
    undoButton.disabled = isBusy || !target;
    undoButton.title = target ? `Revert to step #${target.sequence}` : 'Nothing to undo';
  }

  function updateMeta() {
    if (!metaLabel) return;
    if (!historyItems.length) {
      metaLabel.textContent = '';
      metaLabel.hidden = true;
      return;
    }
    const latest = historyItems[historyItems.length - 1];
    const parts = [`${historyItems.length} step${historyItems.length === 1 ? '' : 's'}`];
    if (latest.edit_mode) parts.push(latest.edit_mode.replace('_', ' '));
    if (typeof latest.latency_ms === 'number' && latest.latency_ms > 0) {
      parts.push(`${(latest.latency_ms / 1000).toFixed(1)}s`);
    }
    metaLabel.textContent = parts.join(' · ');
    metaLabel.hidden = false;
  }

  function renderHistory() {
    if (!historyContainer) return;
    historyContainer.innerHTML = '';

    if (!historyItems.length) {
      const empty = document.createElement('p');
      empty.className = 'card-prompt-history__empty';
      empty.textContent = 'No prompts recorded yet. Submit a refinement above.';
      historyContainer.appendChild(empty);
      updateUndoState();
      updateMeta();
      return;
    }

    const latestIndex = historyItems.length - 1;
    for (let i = latestIndex; i >= 0; i -= 1) {
      const item = historyItems[i];
      const isCurrent = i === latestIndex;

      const row = document.createElement('div');
      row.className = `card-prompt-history__item${isCurrent ? ' is-current' : ''}`;

      const info = document.createElement('div');
      info.className = 'card-prompt-history__info';

      const topLine = document.createElement('div');
      topLine.className = 'card-prompt-history__top';

      const seqBadge = document.createElement('span');
      seqBadge.className = 'card-prompt-history__seq';
      seqBadge.textContent = `#${item.sequence}`;
      topLine.appendChild(seqBadge);

      const promptText =
        item.prompt && item.prompt.trim()
          ? item.prompt.trim()
          : item.action === 'generate'
          ? 'Initial generated design'
          : item.action === 'regenerate'
          ? 'Regenerated design'
          : item.action || 'Design step';

      const labelEl = document.createElement('span');
      labelEl.className = 'card-prompt-history__label';
      labelEl.textContent = promptText;
      labelEl.title = promptText;
      topLine.appendChild(labelEl);

      const detailParts = [(item.edit_mode || item.action || 'generate').replace('_', ' ')];
      if (item.input_tokens != null && item.output_tokens != null) {
        detailParts.push(`${item.input_tokens}+${item.output_tokens} tok`);
      }
      if (typeof item.latency_ms === 'number' && item.latency_ms > 0) {
        detailParts.push(`${(item.latency_ms / 1000).toFixed(1)}s`);
      }
      if (item.created_at) {
        const parsed = new Date(item.created_at);
        if (!Number.isNaN(parsed.getTime())) {
          detailParts.push(parsed.toLocaleString([], {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
          }));
        }
      }

      const detailEl = document.createElement('div');
      detailEl.className = 'card-prompt-history__detail';
      detailEl.textContent = detailParts.join(' · ');

      info.appendChild(topLine);
      info.appendChild(detailEl);
      row.appendChild(info);

      if (isCurrent) {
        const badge = document.createElement('span');
        badge.className = 'card-prompt-history__current';
        badge.textContent = 'Current';
        row.appendChild(badge);
      } else if (item.has_snapshot) {
        const restoreBtn = document.createElement('button');
        restoreBtn.type = 'button';
        restoreBtn.className = 'card-prompt-history__restore';
        restoreBtn.textContent = 'Restore';
        restoreBtn.disabled = isBusy;
        restoreBtn.dataset.historyId = String(item.id);
        restoreBtn.dataset.sequence = String(item.sequence);
        row.appendChild(restoreBtn);
      }

      historyContainer.appendChild(row);
    }

    updateUndoState();
    updateMeta();
  }

  function fitPreview() {
    const previewCol = stage.parentElement;
    const availWidth = previewCol && previewCol.clientWidth > 60
      ? previewCol.clientWidth - 56
      : Math.min(720, window.innerWidth - 64);
    const availHeight = previewCol && previewCol.clientHeight > 120
      ? previewCol.clientHeight - 72
      : Math.max(280, window.innerHeight - 170);

    const maxDisplayWidth = Math.min(720, Math.max(220, availWidth));
    const heightLimitWidth = Math.round(Math.max(240, availHeight) * aspectRatio);
    const stageWidth = Math.max(180, Math.min(maxDisplayWidth, heightLimitWidth));
    const stageHeight = Math.round(stageWidth / aspectRatio);

    stage.style.width = `${stageWidth}px`;
    stage.style.height = `${stageHeight}px`;
    frame.style.width = `${nativeWidth}px`;
    frame.style.height = `${Math.round(nativeWidth / aspectRatio)}px`;
    frame.style.transform = `scale(${stageWidth / nativeWidth})`;
  }

  function applyPreviewHtml(previewHtml) {
    frame.removeAttribute('src');
    frame.srcdoc = previewHtml;
    status.textContent = '';
  }

  async function loadHistory() {
    if (!activeCard?.historyUrl || !historyContainer) return;
    historyContainer.innerHTML = '';
    const loading = document.createElement('p');
    loading.className = 'card-prompt-history__empty';
    loading.textContent = 'Loading history…';
    historyContainer.appendChild(loading);

    try {
      const response = await fetch(activeCard.historyUrl, {
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
      });
      const data = await readJsonResponse(response, 'Could not load prompt history.');
      if (!dialog.open || !activeCard) return;
      historyItems = Array.isArray(data.history) ? data.history : [];
      renderHistory();
    } catch (err) {
      if (!dialog.open) return;
      historyContainer.innerHTML = '';
      const errEl = document.createElement('p');
      errEl.className = 'card-prompt-history__empty';
      errEl.textContent = err.message || 'Could not load prompt history.';
      historyContainer.appendChild(errEl);
    }
  }

  async function submitPrompt() {
    if (!activeCard?.editUrl || isBusy) return;
    const instruction = (promptInput?.value || '').trim();
    if (!instruction) {
      promptInput?.focus();
      return;
    }

    showError('');
    setBusy(true, 'Applying changes…');
    try {
      const response = await fetch(activeCard.editUrl, {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        credentials: 'same-origin',
        body: JSON.stringify({ instruction }),
      });
      const data = await readJsonResponse(response, 'Could not apply this prompt.');
      if (data.preview_html) applyPreviewHtml(data.preview_html);
      if (promptInput) promptInput.value = '';
      if (Array.isArray(data.history)) {
        historyItems = data.history;
      } else if (data.history_entry) {
        historyItems = [...historyItems, data.history_entry];
      }
      didMutate = true;
      renderHistory();
    } catch (err) {
      showError(err.message || 'Could not apply this prompt.');
    } finally {
      setBusy(false);
      promptInput?.focus();
    }
  }

  async function revertTo({ historyId, sequence }) {
    if (!activeCard?.revertUrl || isBusy) return;
    showError('');
    setBusy(true, 'Restoring snapshot…');
    try {
      const payload = historyId != null ? { history_id: historyId } : { sequence };
      const response = await fetch(activeCard.revertUrl, {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        credentials: 'same-origin',
        body: JSON.stringify(payload),
      });
      const data = await readJsonResponse(response, 'Could not restore this version.');
      if (data.preview_html) applyPreviewHtml(data.preview_html);
      if (Array.isArray(data.history)) historyItems = data.history;
      didMutate = true;
      renderHistory();
    } catch (err) {
      showError(err.message || 'Could not restore this version.');
    } finally {
      setBusy(false);
    }
  }

  function closePreview() {
    if (isBusy) return;
    if (dialog.open) dialog.close();
    frame.removeAttribute('src');
    frame.removeAttribute('srcdoc');
    stage.hidden = true;
    status.textContent = '';
    showError('');
    if (promptInput) promptInput.value = '';
    resizeObserver?.disconnect();
    const shouldReload = didMutate && Boolean(document.getElementById('card_form'));
    activeCard = null;
    historyItems = [];
    didMutate = false;
    if (shouldReload) {
      window.location.reload();
    }
  }

  document.addEventListener('click', (event) => {
    const trigger = event.target.closest('.card-preview-trigger');
    if (!trigger) return;

    event.preventDefault();
    const cardId = trigger.dataset.cardId;
    activeCard = {
      cardId,
      previewUrl: trigger.dataset.previewUrl,
      editUrl: trigger.dataset.editUrl || (cardId ? `/api/cards/${cardId}/edit/` : ''),
      historyUrl: trigger.dataset.historyUrl || (cardId ? `/api/cards/${cardId}/history/` : ''),
      revertUrl: trigger.dataset.revertUrl || (cardId ? `/api/cards/${cardId}/revert/` : ''),
    };
    historyItems = [];
    didMutate = false;
    showError('');
    setBusy(false);
    if (promptInput) promptInput.value = '';
    updateMeta();

    title.textContent = trigger.dataset.cardName || 'Card preview';
    status.textContent = 'Preparing preview…';
    stage.hidden = true;
    frame.removeAttribute('srcdoc');
    frame.removeAttribute('src');
    dialog.showModal();

    const ratioParts = (trigger.dataset.aspectRatio || '1.6:1').split(':').map(Number);
    aspectRatio = ratioParts.length === 2 && ratioParts[0] > 0 && ratioParts[1] > 0
      ? ratioParts[0] / ratioParts[1]
      : 1.6;
    frame.onload = () => {
      if (dialog.open) status.textContent = '';
    };
    frame.onerror = () => {
      if (dialog.open) status.textContent = 'Could not load this card design. Please try again.';
    };
    stage.hidden = false;
    status.textContent = 'Loading card design…';
    requestAnimationFrame(() => {
      fitPreview();
      requestAnimationFrame(fitPreview);
    });
    resizeObserver?.disconnect();
    resizeObserver = new ResizeObserver(fitPreview);
    if (stage.parentElement) resizeObserver.observe(stage.parentElement);
    frame.src = activeCard.previewUrl;

    loadHistory();
  });

  if (promptForm) {
    promptForm.addEventListener('submit', (event) => {
      event.preventDefault();
      submitPrompt();
    });
  }

  if (promptSubmit) {
    promptSubmit.addEventListener('click', (event) => {
      event.preventDefault();
      submitPrompt();
    });
  }

  if (promptInput) {
    promptInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submitPrompt();
      }
    });
  }

  dialog.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-prompt-chip]');
    if (chip && !isBusy && promptInput) {
      promptInput.value = chip.dataset.promptChip || '';
      promptInput.focus();
      return;
    }
    if (isBusy) return;
    if (event.target === dialog || event.target.closest('[data-card-preview-close]')) {
      closePreview();
    }
  });

  if (undoButton) {
    undoButton.addEventListener('click', () => {
      const target = findUndoTarget();
      if (!target) return;
      revertTo({ historyId: target.id, sequence: target.sequence });
    });
  }

  if (historyContainer) {
    historyContainer.addEventListener('click', (event) => {
      const btn = event.target.closest('.card-prompt-history__restore');
      if (!btn || isBusy) return;
      revertTo({
        historyId: btn.dataset.historyId ? Number(btn.dataset.historyId) : null,
        sequence: btn.dataset.sequence ? Number(btn.dataset.sequence) : null,
      });
    });
  }

  dialog.addEventListener('cancel', (event) => {
    if (isBusy) {
      event.preventDefault();
    }
  });
  dialog.addEventListener('close', closePreview);
})();
