(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const dom = {
    app: $('pvpApp'), balance: $('pvpBalance'), connection: $('connectionText'), live: document.querySelector('.pvp-live'),
    wheel: $('pvpWheel'), wheelFace: $('pvpWheelFace'), pot: $('pvpPot'), potStat: $('pvpPotStat'), wheelCount: $('pvpWheelCount'), centerLabel: $('pvpCenterLabel'),
    phase: $('pvpPhase'), countdown: $('pvpCountdown'), status: document.querySelector('.pvp-round-status'),
    count: $('pvpPlayerCount'), rosterCount: $('pvpRosterCount'), odds: $('pvpOdds'), players: $('pvpPlayers'),
    form: $('pvpBetForm'), amount: $('pvpAmount'), bet: $('pvpBetButton'), betText: $('pvpBetButtonText'),
    message: $('pvpMessage'), retryBet: $('pvpRetryBet'), hint: $('pvpBetHint'), commitment: $('pvpCommitment'),
    verify: $('pvpVerifyNote'), history: $('pvpHistory'), leaders: $('pvpLeaders'), network: $('pvpNetworkState'),
    networkText: $('pvpNetworkText'), refresh: $('pvpRefresh')
  };
  const palette = ['#c5f45d', '#62c8ee', '#b29bf7', '#f6ba72', '#ef8daf', '#7bd7b5', '#fbdf77', '#88a5fa'];
  const state = { roundId: '', phase: '', spinEndsAt: null, spinUpTimer: 0, visualSpinRoundId: '', balance: null, serverOffset: 0, pollTimer: 0, polling: false, action: null, actionBusy: false, lastSnapshot: null, lastSpinRoundId: '', wheelAngleRoundId: '', retryDelay: 1200, tickAt: 0, metaFetchedAt: 0, history: [], leaders: [] };

  const formatMoney = cents => cents == null || cents === '' || !Number.isFinite(Number(cents)) ? '—' : `$${(Number(cents) / 100).toFixed(2)}`;
  const text = (node, value) => { if (node) node.textContent = value == null ? '' : String(value); };
  const list = value => Array.isArray(value) ? value : [];
  const initials = name => Array.from(String(name || '?').trim()).slice(0, 1).join('').toUpperCase() || '?';
  const escapeColor = value => /^#[0-9a-f]{6}$/i.test(String(value || '')) ? value : '';
  const safeNumber = value => Number.isFinite(Number(value)) ? Number(value) : 0;
  function network(message, status = '') {
    text(dom.networkText, message);
    dom.network.dataset.state = status;
    dom.live.dataset.state = status === 'error' ? 'error' : status === 'online' ? 'online' : '';
    text(dom.connection, status === 'error' ? 'OFFLINE' : status === 'online' ? 'LIVE' : 'CONNECTING');
  }
  function phaseLabel(phase, players, endsAt) {
    if (phase === 'WAITING' || phase === 'WAITING_FOR_PLAYERS') return players.length === 1 ? 'Waiting for another player' : 'Waiting for the first bet';
    if (phase === 'BETTING_OPEN' || phase === 'COUNTDOWN' || phase === 'OPEN') return 'Round is live — bets are open';
    if (phase === 'DRAWING' || phase === 'SPINNING' || phase === 'RESOLVING') return 'Round is being resolved';
    if (phase === 'SETTLED' || phase === 'COMPLETE' || phase === 'COMPLETED') return 'Round complete';
    if (phase === 'REFUNDED' || phase === 'CANCELLED') return 'Round refunded';
    if (!phase && endsAt) return 'Round in progress';
    return 'Waiting for the next round';
  }
  function normalizedSnapshot(raw) {
    // Keep backend coupling here: accept the proposed nested round payload and flat variants.
    const data = raw && typeof raw === 'object' ? raw : {};
    const source = data.round && typeof data.round === 'object' ? data.round : data;
    const players = list(source.players || data.players || data.participants).map(p => ({
      userId: p.user_id ?? p.userId ?? null,
      playerRef: String(p.player_ref ?? p.playerRef ?? ''),
      name: String(p.first_name ?? p.name ?? p.username ?? 'Player'),
      amount: p.amount_cents == null && p.amount == null ? null : safeNumber(p.amount_cents ?? p.amount),
      chance: safeNumber(p.chance ?? p.odds_percent ?? p.probability),
      color: escapeColor(p.color)
    }));
    const historyData = data.history ?? source.history;
    const leadersData = data.leaders ?? source.leaders;
    const history = Array.isArray(historyData) ? historyData : null;
    const leaders = Array.isArray(leadersData) ? leadersData : null;
    const balance = data.balance_cents ?? data.balance;
    const pot = source.pot_cents ?? source.pot;
    return {
      ok: data.ok !== false,
      error: data.error || '',
      balance: balance == null ? null : safeNumber(balance),
      serverNow: safeNumber(data.server_now ?? data.serverNow),
      round: {
        id: String(source.id ?? source.round_id ?? data.round_id ?? ''),
        phase: String(source.phase ?? data.phase ?? '').toUpperCase(),
        endsAt: source.ends_at == null ? (data.ends_at == null ? null : safeNumber(data.ends_at)) : safeNumber(source.ends_at),
        spinEndsAt: source.spin_ends_at == null ? null : safeNumber(source.spin_ends_at),
        pot: pot == null ? null : safeNumber(pot),
        players,
        commitment: source.commitment ?? source.server_commitment ?? data.commitment ?? data.server_commitment ?? null,
        myChance: source.my_chance ?? source.your_chance ?? data.my_chance ?? data.your_chance ?? null
      }, history, leaders,
      verification: data.verification || source.verification || null
    };
  }
  async function request(url, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8500);
    try {
      const mutation = options.method && options.method.toUpperCase() !== 'GET';
      const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
      const response = await fetch(url, { ...options, signal: controller.signal, headers: { ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(mutation && csrf ? { 'X-CSRF-Token': csrf } : {}), ...(options.headers || {}) }, credentials: 'same-origin', cache: 'no-store' });
      const body = await response.json().catch(() => ({}));
      if (response.status === 401 || response.status === 403) return { ok: false, auth: true, error: 'Your session expired. Sign in again, then return to Guess PvP.' };
      if (response.status === 404) return { ok: false, unavailable: true, error: body.error || 'Guess PvP is not available yet.' };
      if (!response.ok) return { ...body, ok: false, transient: response.status >= 500 || response.status === 429, error: body.error || `Request failed (${response.status}).` };
      return body;
    } catch (error) {
      return { ok: false, transient: true, error: error.name === 'AbortError' ? 'Connection timed out. Reconnecting…' : 'Unable to reach the game server. Reconnecting…' };
    } finally { clearTimeout(timeout); }
  }
  function renderWheel(players) {
    if (!players.length) {
      dom.wheelFace.style.background = 'conic-gradient(from -90deg,#213248 0deg 360deg)';
      dom.wheelFace.replaceChildren();
      dom.wheel.setAttribute('aria-label', 'Roulette waiting for server player entries');
      return;
    }
    const total = players.reduce((sum, p) => sum + Math.max(0, p.amount || 0), 0);
    if (!total) {
      dom.wheelFace.style.background = 'conic-gradient(from -90deg,#213248 0deg 360deg)';
      dom.wheelFace.replaceChildren();
      dom.wheel.setAttribute('aria-label', `${players.length} server-reported players; bet weights are not available.`);
      return;
    }
    let cursor = 0;
    const markers = [];
    const stops = players.map((p, index) => {
      const share = Math.max(0, p.amount || 0) / total * 360;
      const start = cursor;
      const midpoint = start + share / 2;
      cursor += share;
      const marker = document.createElement('span');
      marker.className = 'pvp-wheel-player-marker';
      marker.textContent = initials(p.name);
      marker.setAttribute('aria-hidden', 'true');
      marker.style.backgroundColor = p.color || palette[index % palette.length];
      const radians = midpoint * Math.PI / 180;
      marker.style.left = `${50 + Math.sin(radians) * 32}%`;
      marker.style.top = `${50 - Math.cos(radians) * 32}%`;
      markers.push(marker);
      return `${p.color || palette[index % palette.length]} ${start.toFixed(3)}deg ${cursor.toFixed(3)}deg`;
    });
    dom.wheelFace.style.background = `conic-gradient(from -90deg,${stops.join(',')})`;
    dom.wheelFace.replaceChildren(...markers);
    dom.wheel.setAttribute('aria-label', `Weighted roulette showing ${players.length} server-reported player ${players.length === 1 ? 'entry' : 'entries'}. No result is predicted.`);
  }
  function currentWheelAngle() {
    const transform = window.getComputedStyle(dom.wheelFace).transform;
    const match = transform && transform.match(/^matrix(3d)?\(([^)]+)\)$/);
    if (!match) return 0;
    const values = match[2].split(',').map(Number);
    const angle = Math.atan2(values[1], values[0]) * 180 / Math.PI;
    return ((angle % 360) + 360) % 360;
  }
  function startWheelSpin() {
    if (dom.wheelFace.classList.contains('is-spinning')) return;
    dom.wheelFace.classList.add('is-spinning', 'is-spin-up');
    state.spinUpTimer = window.setTimeout(() => {
      state.spinUpTimer = 0;
      if (!dom.wheelFace.classList.contains('is-spinning')) return;
      const angle = currentWheelAngle();
      dom.wheelFace.style.animation = 'none';
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${angle.toFixed(3)}deg`);
      void dom.wheelFace.offsetWidth;
      dom.wheelFace.classList.remove('is-spin-up');
      dom.wheelFace.style.removeProperty('animation');
    }, 320);
  }
  function stopWheelSpin() {
    if (state.spinUpTimer) window.clearTimeout(state.spinUpTimer);
    state.spinUpTimer = 0;
    if (dom.wheelFace.classList.contains('is-spinning')) {
      const angle = currentWheelAngle();
      dom.wheelFace.style.transition = 'none';
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${angle.toFixed(3)}deg`);
      void dom.wheelFace.offsetWidth;
    }
    dom.wheelFace.classList.remove('is-spinning', 'is-spin-up');
    dom.wheelFace.style.removeProperty('transition');
  }
  async function spinToServerSettlement(settlement) {
    if (!settlement || !settlement.round_id || state.lastSpinRoundId === String(settlement.round_id)) return;
    const roundId = String(settlement.round_id);
    if (settlement.status === 'REFUNDED') {
      state.lastSpinRoundId = roundId;
      text(dom.phase, 'Server confirmed a refund — no draw was made.');
      await new Promise(resolve => setTimeout(resolve, 900));
      return;
    }
    if (settlement.status !== 'SETTLED' || !/^[0-9a-f]{24}$/.test(String(settlement.winner_ref || ''))) return;
    const livePlayers = list(state.lastSnapshot?.round?.players);
    const players = list(settlement.players).map((player, index) => ({
      playerRef: String(player.player_ref || ''), amount: safeNumber(player.amount_cents),
      color: livePlayers[index]?.color || '', name: livePlayers[index]?.name || 'Player'
    })).filter(player => /^[0-9a-f]{24}$/.test(player.playerRef) && player.amount > 0);
    const total = players.reduce((sum, player) => sum + player.amount, 0);
    if (!total) return;
    let cursor = 0;
    let winnerMidpoint = null;
    for (const player of players) {
      const share = player.amount / total * 360;
      if (player.playerRef === settlement.winner_ref) {
        winnerMidpoint = cursor + share / 2;
        break;
      }
      cursor += share;
    }
    if (winnerMidpoint == null) return;

    state.lastSpinRoundId = roundId;
    renderWheel(players);
    text(dom.pot, formatMoney(settlement.pot_cents));
    text(dom.wheelCount, `${players.length} ${players.length === 1 ? 'player' : 'players'}`);
    text(dom.phase, 'Server draw confirmed — spinning to the result…');
    const winnerName = settlement.winner_name || 'Winner';
    dom.wheel.setAttribute('aria-label', `Weighted wheel spinning to the server-confirmed winner ${winnerName}.`);
    text(dom.centerLabel, 'GIFT FIGHT');
    const target = ((90 - winnerMidpoint) % 360 + 360) % 360;
    const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const startAngle = currentWheelAngle();
    stopWheelSpin();
    dom.wheelFace.style.transition = 'none';
    dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${startAngle.toFixed(3)}deg`);
    void dom.wheelFace.offsetWidth;
    dom.wheelFace.style.removeProperty('transition');
    const remainingAngle = (target - startAngle + 360) % 360;
    const endAngle = startAngle + 360 + remainingAngle;
    if (!reducedMotion && typeof dom.wheelFace.animate === 'function') {
      const animation = dom.wheelFace.animate(
        [{ transform: `rotate(${startAngle.toFixed(3)}deg)` }, { transform: `rotate(${endAngle.toFixed(3)}deg)` }],
        { duration: 1100, easing: 'cubic-bezier(.08,.74,.16,1)', fill: 'forwards' }
      );
      await animation.finished.catch(() => {});
      dom.wheelFace.style.transition = 'none';
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${target.toFixed(3)}deg`);
      void dom.wheelFace.offsetWidth;
      animation.cancel();
      dom.wheelFace.style.removeProperty('transition');
    } else if (!reducedMotion) {
      await new Promise(resolve => {
        let finished = false;
        const finish = () => {
          if (finished) return;
          finished = true;
          clearTimeout(fallback);
          dom.wheelFace.removeEventListener('transitionend', onTransitionEnd);
          resolve();
        };
        const onTransitionEnd = event => {
          if (event.target === dom.wheelFace && event.propertyName === 'transform') finish();
        };
        const fallback = setTimeout(finish, 1400);
        dom.wheelFace.addEventListener('transitionend', onTransitionEnd);
        dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${endAngle.toFixed(3)}deg`);
      });
      dom.wheelFace.style.transition = 'none';
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${target.toFixed(3)}deg`);
      void dom.wheelFace.offsetWidth;
      dom.wheelFace.style.removeProperty('transition');
    } else {
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', `${target.toFixed(3)}deg`);
    }
    state.wheelAngleRoundId = roundId;
    text(dom.phase, `Server result: ${winnerName} wins ${formatMoney(settlement.pot_cents)}.`);
    dom.wheel.setAttribute('aria-label', `Server-confirmed result: ${winnerName} wins ${formatMoney(settlement.pot_cents)}.`);
    await new Promise(resolve => setTimeout(resolve, reducedMotion ? 700 : 1100));
  }
  function renderPlayers(players) {
    text(dom.count, String(players.length)); text(dom.rosterCount, String(players.length));
    text(dom.wheelCount, players.length ? `${players.length} ${players.length === 1 ? 'player' : 'players'}` : 'Waiting for players');
    renderWheel(players);
    if (!players.length) {
      const box = document.createElement('div'); box.className = 'pvp-empty';
      const symbol = document.createElement('span'); symbol.setAttribute('aria-hidden', 'true'); symbol.textContent = '◌';
      const heading = document.createElement('strong'); heading.textContent = 'No players in this round yet';
      const note = document.createElement('small'); note.textContent = 'Entries shown here come from the game server.';
      box.append(symbol, heading, note); dom.players.replaceChildren(box); return;
    }
    const fragment = document.createDocumentFragment();
    players.forEach((player, index) => {
      const row = document.createElement('div'); row.className = 'pvp-player-row';
      const badge = document.createElement('span'); badge.className = 'pvp-player-chip'; badge.style.backgroundColor = player.color || palette[index % palette.length]; badge.textContent = initials(player.name);
      const copy = document.createElement('span'); copy.className = 'pvp-player-copy';
      const name = document.createElement('strong'); name.textContent = player.name;
      const bet = document.createElement('small'); bet.textContent = `Bet ${formatMoney(player.amount)}`;
      copy.append(name, bet);
      const odds = document.createElement('span'); odds.className = 'pvp-player-odds';
      const chance = document.createElement('strong'); chance.textContent = Number.isFinite(player.chance) && player.chance > 0 ? `${player.chance.toFixed(2)}%` : '—';
      const label = document.createElement('small'); label.textContent = 'chance'; odds.append(chance, label);
      row.append(badge, copy, odds); fragment.append(row);
    });
    dom.players.replaceChildren(fragment);
  }
  function renderCompact(entries, target, kind) {
    const items = list(entries).slice(0, 5);
    if (!items.length) {
      const empty = document.createElement('div'); empty.className = 'pvp-small-empty';
      empty.textContent = kind === 'history' ? 'No completed rounds yet.' : 'Leaderboard unavailable.';
      target.replaceChildren(empty); return;
    }
    const fragment = document.createDocumentFragment();
    items.forEach((item, index) => {
      const row = document.createElement('div'); row.className = kind === 'history' ? 'pvp-history-row' : 'pvp-leader-row';
      if (kind === 'history') {
        const round = document.createElement('span'); round.textContent = String(item.round_id ?? item.id ?? `Round ${index + 1}`);
        const result = document.createElement('span'); result.className = 'pvp-history-result';
        const winner = item.winner_name ?? item.first_name ?? item.winner ?? item.result ?? '';
        result.textContent = String(winner || (item.status ? item.status : 'Complete'));
        row.append(round, result);
      } else {
        const name = document.createElement('span'); name.className = 'pvp-leader-name'; name.textContent = `${index + 1}. ${String(item.first_name ?? item.name ?? item.username ?? 'Player')}`;
        const value = document.createElement('span'); value.className = 'pvp-leader-value';
        const amount = item.winnings_cents ?? item.winnings ?? item.total_won_cents ?? item.total_won;
        value.textContent = amount == null ? '—' : formatMoney(amount);
        row.append(name, value);
      }
      fragment.append(row);
    });
    target.replaceChildren(fragment);
  }
  function render(snapshot) {
    state.lastSnapshot = snapshot;
    if (snapshot.history) state.history = snapshot.history;
    if (snapshot.leaders) state.leaders = snapshot.leaders;
    if (snapshot.serverNow > 0) state.serverOffset = snapshot.serverNow * 1000 - Date.now();
    state.balance = snapshot.balance;
    if (snapshot.balance != null) text(dom.balance, formatMoney(snapshot.balance));
    const round = snapshot.round;
    if (state.visualSpinRoundId && state.visualSpinRoundId !== round.id) state.visualSpinRoundId = '';
    if (state.wheelAngleRoundId && state.wheelAngleRoundId !== round.id) {
      stopWheelSpin();
      dom.wheelFace.style.transition = 'none';
      dom.wheelFace.style.setProperty('--pvp-wheel-angle', '0deg');
      void dom.wheelFace.offsetWidth;
      dom.wheelFace.style.removeProperty('transition');
      state.wheelAngleRoundId = '';
    }
    const locallyDueSpin = state.visualSpinRoundId === round.id && round.endsAt != null
      && (Date.now() + state.serverOffset) / 1000 >= round.endsAt;
    if (round.phase === 'SPINNING' || locallyDueSpin) startWheelSpin();
    else stopWheelSpin();
    state.roundId = round.id; state.phase = round.phase; state.spinEndsAt = round.spinEndsAt;
    const players = round.players;
    text(dom.pot, formatMoney(round.pot)); text(dom.potStat, formatMoney(round.pot));
    text(dom.centerLabel, round.phase === 'SPINNING' ? 'GIFT FIGHT' : 'ROUND POT');
    text(dom.phase, phaseLabel(round.phase, players, round.endsAt));
    dom.status.dataset.phase = round.phase;
    if (round.myChance != null) text(dom.odds, `${safeNumber(round.myChance).toFixed(2)}%`);
    else {
      const ownId = dom.app.dataset.userId;
      const own = players.find(player => ownId && String(player.userId) === String(ownId));
      text(dom.odds, own && own.chance > 0 ? `${own.chance.toFixed(2)}%` : '—');
    }
    const endsAt = round.endsAt;
    text(dom.countdown, round.phase === 'SPINNING' ? 'SPIN' : endsAt ? `${Math.max(0, Math.ceil(endsAt - (Date.now() + state.serverOffset) / 1000))}s` : '—');
    renderPlayers(players);
    renderCompact(state.history, dom.history, 'history');
    renderCompact(state.leaders, dom.leaders, 'leaders');
    const commitment = snapshot.verification && typeof snapshot.verification === 'object'
      ? snapshot.verification.commitment ?? snapshot.verification.server_commitment ?? round.commitment
      : round.commitment;
    text(dom.commitment, commitment == null || commitment === '' ? 'Not available yet' : String(commitment));
    if (snapshot.verification && typeof snapshot.verification === 'object') {
      const verify = snapshot.verification;
      const parts = [verify.status, verify.result, verify.note].filter(Boolean).map(String);
      text(dom.verify, parts.length ? parts.join(' · ') : 'Commitment supplied by the server.');
    } else text(dom.verify, commitment ? 'Commitment supplied by the server; outcome verification pending.' : 'Verification details appear when supplied by the server.');
    network('Connected · round data is server supplied.', 'online');
    updateBetControls();
  }
  function canBet() { return ['WAITING', 'WAITING_FOR_PLAYERS', 'BETTING_OPEN', 'COUNTDOWN', 'OPEN'].includes(state.phase) && !!state.roundId && state.visualSpinRoundId !== state.roundId; }
  function updateBetControls() {
    const amount = Number(dom.amount.value);
    const entered = Number.isFinite(amount) && amount >= 0.01;
    const amountCents = Math.round(amount * 100);
    const enough = state.balance != null && amountCents <= state.balance;
    const enabled = !state.actionBusy && !state.action && canBet() && entered && enough;
    dom.amount.disabled = state.actionBusy || !!state.action || !canBet();
    dom.bet.disabled = !enabled;
    if (state.actionBusy) text(dom.betText, 'Confirming bet…');
    else if (state.action) text(dom.betText, 'Confirm pending bet');
    else if (!canBet()) text(dom.betText, 'Bets are closed');
    else text(dom.betText, 'Place bet');
    if (entered && state.balance != null && !enough) text(dom.hint, 'This amount exceeds your current bot balance.');
    else if (state.balance == null) text(dom.hint, 'Waiting for your server-reported bot balance.');
    else text(dom.hint, 'Enter an amount within your available bot balance.');
    dom.retryBet.hidden = !state.action || state.actionBusy;
  }
  async function fetchState() {
    const includeMeta = Date.now() - state.metaFetchedAt >= 30000;
    if (includeMeta) state.metaFetchedAt = Date.now();
    const response = await request(`/api/pvp/state${includeMeta ? '?include_meta=1' : ''}`);
    if (!response.ok) {
      const sessionMessage = response.auth ? response.error : response.unavailable ? `${response.error} You can refresh to try again.` : response.error || 'Unable to load the round.';
      network(sessionMessage, 'error');
      text(dom.phase, response.auth ? 'Sign in again to continue.' : response.unavailable ? 'Game temporarily unavailable' : 'Reconnecting to the round…');
      if (!state.lastSnapshot) {
        text(dom.balance, '—'); text(dom.pot, '—'); text(dom.potStat, '—'); text(dom.count, '—');
      }
      dom.amount.disabled = true; dom.bet.disabled = true; text(dom.betText, response.auth ? 'Session expired' : 'Try again');
      return { ok: false, auth: response.auth, unavailable: response.unavailable, transient: response.transient };
    }
    const normalized = normalizedSnapshot(response);
    if (normalized.ok !== false) {
      if (state.actionBusy) return { ok: true, ignored: true };
      render(normalized);
      return { ok: true };
    }
    network(normalized.error || 'Could not load the current round.', 'error');
    return { ok: false, transient: response.transient };
  }
  async function tickIfDue() {
    const now = Date.now();
    if (state.phase === 'SPINNING') {
      const spinEnd = state.spinEndsAt == null ? null : state.spinEndsAt * 1000 - state.serverOffset;
      if (spinEnd != null && now < spinEnd - 120) return true;
      if (now - state.tickAt < 350) return true;
    } else {
      const deadline = state.lastSnapshot?.round?.endsAt;
      const dueNow = deadline != null && now + state.serverOffset >= deadline * 1000;
      if (!dueNow && now - state.tickAt < 6000) return true;
    }
    state.tickAt = now;
    // Tick requests only advance server-authoritative lifecycle work; no client outcome is created.
    const result = await request('/api/pvp/tick', { method: 'POST', body: '{}' });
    if (result.auth) {
      network(result.error || 'Your session expired. Sign in again.', 'error');
      return false;
    }
    if (result.ok && result.settlement) await spinToServerSettlement(result.settlement);
    // Keep the adapter tolerant if the backend chooses to make tick implicit/unavailable.
    return true;
  }
  async function poll() {
    clearTimeout(state.pollTimer);
    if (document.hidden || state.polling) return;
    state.polling = true;
    try {
      await tickIfDue();
      const result = await fetchState();
      state.retryDelay = result.ok ? 2500 : Math.min(10000, Math.max(1600, state.retryDelay * 1.65));
    } finally {
      state.polling = false;
      const nextDelay = state.phase === 'SPINNING' ? Math.min(500, state.retryDelay) : state.retryDelay;
      if (!document.hidden) state.pollTimer = setTimeout(poll, nextDelay);
    }
  }
  function createRequestId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
    const bytes = new Uint8Array(16); window.crypto.getRandomValues(bytes);
    return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  }
  function createClientSeed() {
    const bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  }
  async function submitPendingBet() {
    if (!state.action || state.actionBusy) return;
    state.actionBusy = true; updateBetControls();
    text(dom.message, 'Confirming your bet with the server…'); dom.message.dataset.tone = '';
    const requestBody = JSON.stringify(state.action.payload);
    // Reuse the identical payload and request ID for ambiguous responses; never mint a second bet.
    for (let attempt = 0; attempt < 3; attempt++) {
      const result = await request('/api/pvp/join', { method: 'POST', body: requestBody });
      if (result.ok) {
        state.actionBusy = false; state.action = null; dom.retryBet.hidden = true;
        text(dom.message, result.message || 'Bet accepted by the server.'); dom.message.dataset.tone = 'success';
        if (result.balance_cents != null || result.balance != null) {
          const balance = safeNumber(result.balance_cents ?? result.balance); state.balance = balance; text(dom.balance, formatMoney(balance));
        }
        await fetchState(); updateBetControls(); return;
      }
      if (result.auth || result.unavailable) {
        state.actionBusy = false; updateBetControls(); text(dom.message, result.error || 'Unable to confirm bet.'); dom.message.dataset.tone = 'error'; return;
      }
      if (!result.transient) {
        state.actionBusy = false; state.action = null; updateBetControls();
        text(dom.message, result.error || 'Bet was not accepted. Check the current round and try again.'); dom.message.dataset.tone = 'error';
        await fetchState(); return;
      }
      text(dom.message, `Connection lost — confirming the same bet (${attempt + 1}/3)…`);
      await new Promise(resolve => setTimeout(resolve, 450 * (attempt + 1)));
    }
    state.actionBusy = false; dom.retryBet.hidden = false; updateBetControls();
    text(dom.message, 'Still waiting for the server. Retry will reuse the same request ID.'); dom.message.dataset.tone = 'error';
  }
  dom.form.addEventListener('submit', event => {
    event.preventDefault();
    if (state.actionBusy || state.action || !canBet()) return;
    const amount = Number(dom.amount.value);
    if (!Number.isFinite(amount) || amount < 0.01) {
      text(dom.message, 'Enter a bet of at least $0.01.'); dom.message.dataset.tone = 'error'; return;
    }
    const amountCents = Math.round(amount * 100);
    if (state.balance == null || amountCents > state.balance) {
      text(dom.message, 'Your bet cannot exceed your current server-reported balance.'); dom.message.dataset.tone = 'error'; return;
    }
    state.action = { payload: { amount: Number((amountCents / 100).toFixed(2)), request_id: createRequestId(), round_id: state.roundId, client_seed: createClientSeed() } };
    dom.amount.disabled = true; dom.bet.disabled = true;
    submitPendingBet();
  });
  dom.retryBet.addEventListener('click', submitPendingBet);
  dom.amount.addEventListener('input', updateBetControls);
  dom.refresh.addEventListener('click', () => { state.retryDelay = 800; state.tickAt = 0; poll(); });
  document.addEventListener('visibilitychange', () => {
    clearTimeout(state.pollTimer);
    if (!document.hidden) { state.tickAt = 0; poll(); }
  });
  window.addEventListener('pagehide', () => clearTimeout(state.pollTimer));
  setInterval(() => {
    if (document.hidden || !state.lastSnapshot) return;
    const end = state.lastSnapshot.round.endsAt;
    const now = Date.now();
    const players = state.lastSnapshot.round.players;
    const due = end != null && (now + state.serverOffset) / 1000 >= end;
    const openPhase = ['OPEN', 'WAITING', 'COUNTDOWN', 'BETTING_OPEN'].includes(state.phase);
    if (due && openPhase && players.length > 1) {
      const justStartedSpin = state.visualSpinRoundId !== state.roundId;
      if (justStartedSpin) {
        state.visualSpinRoundId = state.roundId;
        startWheelSpin();
        updateBetControls();
      }
      text(dom.centerLabel, 'GIFT FIGHT');
      text(dom.phase, 'Time is up — wheel spinning while the server confirms the result…');
      dom.status.dataset.phase = 'SPINNING';
      text(dom.countdown, 'SPIN');
      if (!state.polling && (justStartedSpin || now - state.tickAt >= 900)) poll();
      return;
    }
    text(dom.countdown, state.phase === 'SPINNING' ? 'SPIN' : end ? `${Math.max(0, Math.ceil(end - (now + state.serverOffset) / 1000))}s` : '—');
  }, 500);
  updateBetControls(); poll();
})();
