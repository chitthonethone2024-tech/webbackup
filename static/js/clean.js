(() => {
  const $ = id => document.getElementById(id), cards = [...document.querySelectorAll('.clean-card')];
  let job = JSON.parse($('cleanInitialJob').textContent), busy = false;
  const money = cents => `$${(cents / 100).toFixed(2)}`;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function quantity(input, commit = false) {
    const text = input.value.trim();
    if (!text && !commit) return 0; // Allow clearing the field before typing.
    const value = Math.max(1, Math.min(Number(input.max), Math.floor(Number(text) || 1)));
    if (commit) input.value = String(value);
    return value;
  }
  function selected() {
    return cards.flatMap(card => {
      if (!card.querySelector('.clean-select').checked) return [];
      const count = quantity(card.querySelector('.clean-count'));
      return Array.from({length: Math.min(count, 101)}, () => ({id: card.dataset.id, refund: Number(card.dataset.refund)}));
    });
  }
  function capSelection(card) {
    const checkbox = card.querySelector('.clean-select'), input = card.querySelector('.clean-count');
    if (!checkbox.checked) return;
    const others = cards.filter(other => other !== card && other.querySelector('.clean-select').checked)
      .reduce((sum, other) => sum + quantity(other.querySelector('.clean-count')), 0);
    const remaining = Math.max(0, 100 - others);
    if (!remaining) checkbox.checked = false;
    else if (quantity(input) > remaining) input.value = String(remaining);
  }
  function summarize() {
    const items = selected();
    const incomplete = cards.some(card => card.querySelector('.clean-select').checked && !quantity(card.querySelector('.clean-count')));
    $('cleanSummary').textContent = `${items.length} cards · ${money(items.reduce((sum, c) => sum + c.refund, 0))}`;
    $('cleanSubmit').disabled = busy || incomplete || !items.length || items.length > 100;
  }
  function filter() {
    const q = $('cleanSearch').value.trim().toLowerCase(), rarity = $('cleanRarity').value;
    cards.forEach(card => { card.hidden = !card.dataset.name.includes(q) || !!rarity && card.dataset.rarity !== rarity; });
  }
  $('cleanSearch').addEventListener('input', filter);
  $('cleanRarity').addEventListener('change', filter);
  cards.forEach(card => {
    const input = card.querySelector('.clean-count');
    input.addEventListener('input', () => {
      if (input.value.trim()) quantity(input, true);
      capSelection(card); summarize();
    });
    input.addEventListener('blur', () => { quantity(input, true); capSelection(card); summarize(); });
    card.querySelector('.clean-select').addEventListener('change', () => { capSelection(card); summarize(); });
  });
  $('cleanProgress').addEventListener('cancel', event => event.preventDefault());
  window.addEventListener('beforeunload', event => { if (busy) { event.preventDefault(); event.returnValue = ''; } });
  function overlay() {
    busy = true;
    document.activeElement?.blur();
    if (!$('cleanProgress').open) $('cleanProgress').showModal();
    $('cleanNotice').textContent = '';
    $('cleanProgressTitle').textContent = 'Wait a moment';
    $('cleanError').textContent = '';
    summarize();
  }
  function progress() {
    $('cleanProgressTitle').textContent = job.status === 'waiting' ? 'Wait a moment' : 'Processing…';
    const percent = Math.floor(job.done / job.items.length * 100);
    $('cleanPercent').textContent = `${percent}%`;
    $('cleanBar').value = percent;
    $('cleanQueue').textContent = (job.status === 'waiting' ? `${job.position} ahead · ` : '') + `${job.done} / ${job.items.length} · ${money(job.total_refund)} refunded`;
  }
  async function requestJob(body) {
    let attempts = 0;
    for (;;) {
      const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 15000);
      try {
        const response = await fetch('/api/clean', body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal:controller.signal} : {signal:controller.signal});
        const data = await response.json();
        if (!response.ok || !data.ok) {
          const error = new Error(data.error || 'Unable to process this card');
          error.status = response.status;
          throw error;
        }
        $('cleanError').textContent = '';
        return data.job;
      } catch (error) {
        if (error.status && error.status < 500 && error.status !== 429) throw error;
        // Reuse the identical batch/step after a lost response; the server is idempotent.
        $('cleanError').textContent = 'Connection interrupted. Reconnecting automatically…';
      } finally { clearTimeout(timer); }
      await sleep(Math.min(5000, 1000 * ++attempts));
    }
  }
  function failed(error) {
    busy = false;
    $('cleanProgress').close();
    $('cleanNotice').textContent = error.message || 'Unable to finish. Reopen Clean to resume saved progress.';
    summarize();
  }
  async function run() {
    overlay(); progress();
    try {
      while (job.done < job.items.length) {
        // Advance immediately after each response; the server serializes the queue.
        try {
          job = await requestJob({action:'step', job_id:job.id, index:job.done});
        } catch (error) {
          if (error.status !== 409) throw error;
          // Another tab may have advanced this batch. Continue its saved checkpoint.
          const saved = await requestJob();
          if (!saved) throw error;
          job = saved;
          await sleep(1000);
        }
        progress();
      }
      $('cleanProgressTitle').textContent = 'Complete ✓';
      const skipped = job.results.filter(result => result.status !== 'cleaned').length;
      if (skipped) $('cleanError').textContent = `${skipped} unavailable cards skipped; no refund for those cards.`;
      await sleep(skipped ? 2000 : 700);
      busy = false; $('cleanProgress').close(); location.reload();
    } catch (error) { failed(error); }
  }
  $('cleanSubmit').onclick = () => {
    const items = selected();
    if (busy || !items.length || items.length > 100) return;
    if (!confirm(`Permanently clean ${items.length} card(s) for ${money(items.reduce((sum, c) => sum + c.refund, 0))}?`)) return;
    const body = {action:'start', job_id:crypto.randomUUID(), previous_id:job?.id || null, selected:items.map(c => c.id)};
    const start = async () => {
      overlay();
      try { job = await requestJob(body); await run(); }
      catch (error) { failed(error); }
    };
    start();
  };
  if (job && job.done < job.items.length) run();
})();
