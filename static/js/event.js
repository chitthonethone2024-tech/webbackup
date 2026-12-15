(() => {
  const shell = document.querySelector('.event-shell');
  if (!shell) return;
  const status = document.getElementById('eventStatus');
  const retryDrawButton = document.getElementById('retryEventDraw');
  const opening = document.getElementById('eventOpening');
  const openingText = document.getElementById('eventOpeningText');
  const openingKeys = document.getElementById('eventOpeningKeys');
  const panel = document.getElementById('eventResultsPanel');
  const results = document.getElementById('eventResults');
  const closeResults = document.getElementById('closeEventResults');
  const burst = document.getElementById('eventBurst');
  const music = document.getElementById('eventMusic');
  const sfx = document.getElementById('eventSfx');
  const musicToggle = document.getElementById('eventMusicToggle');
  const musicToggleIcon = document.getElementById('eventMusicToggleIcon');
  const musicToggleText = document.getElementById('eventMusicToggleText');
  const musicMute = document.getElementById('eventMusicMute');
  const musicVolume = document.getElementById('eventMusicVolume');
  const musicVolumeValue = document.getElementById('eventMusicVolumeValue');
  const balanceDisplay = document.getElementById('eventBalance');
  const keyCount = document.getElementById('eventKeyCount');
  const modalKeyCount = document.getElementById('eventModalKeyCount');
  const box = document.getElementById('eventCardsModal');
  const boxList = document.getElementById('eventCardList');
  const boxStatus = document.getElementById('eventBoxStatus');
  const mediaViewer = document.getElementById('eventMediaViewer');
  const mediaImage = document.getElementById('eventMediaImage');
  const mediaVideo = document.getElementById('eventMediaVideo');
  const closeMediaButton = document.getElementById('closeEventMedia');
  const openBox = document.getElementById('openEventBox');
  const closeBox = document.getElementById('closeEventBox');
  const buttons = [...document.querySelectorAll('.event-draw')];
  const rarityClass = value => String(value || 'common').toLowerCase().replace(/[^a-z0-9]+/g, '-');
  const formatUsd = cents => `$${(Number(cents || 0) / 100).toFixed(2)}`;
  const requiredEventKeys = value => {
    const keys = Number(value);
    return Number.isSafeInteger(keys) && keys > 0 && keys <= 1000000 ? keys : 6;
  };
  let balanceCents = Math.max(0, Number(shell.dataset.balanceCents || 0));
  let eventState;
  try { eventState = JSON.parse(shell.dataset.eventState || '{}'); } catch (_) { eventState = {}; }
  let eventConfig;
  try { eventConfig = JSON.parse(shell.dataset.eventConfig || '{}'); } catch (_) { eventConfig = {}; }
  const eventEnabled = eventConfig.enabled === true;
  eventState = {event_keys: Math.max(0, Number(eventState.event_keys) || 0), cards: Array.isArray(eventState.cards) ? eventState.cards : []};
  const DRAW_STORAGE_KEY = 'waifu-event-pending-draw-v1';
  function createDrawId() {
    if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, char => {
      const value = Math.random() * 16 | 0;
      return (char === 'x' ? value : (value & 3 | 8)).toString(16);
    });
  }
  function readPendingDraw() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(DRAW_STORAGE_KEY) || 'null');
      if (saved && /^[0-9a-f-]{36}$/i.test(saved.request_id) && [1, 10].includes(saved.count)
          && Number.isFinite(saved.cost) && saved.cost >= 0) return saved;
    } catch (_) {}
    return null;
  }
  let uncertainDraw = readPendingDraw();
  function savePendingDraw() {
    try {
      if (uncertainDraw) sessionStorage.setItem(DRAW_STORAGE_KEY, JSON.stringify(uncertainDraw));
      else sessionStorage.removeItem(DRAW_STORAGE_KEY);
    } catch (_) {}
  }
  let drawPending = false;
  let statePending = false;
  let mediaOpener = null;
  const pendingClaims = new Set();
  function updateDrawControls() {
    buttons.forEach(button => { button.disabled = !eventEnabled || drawPending || Boolean(uncertainDraw); });
    if (retryDrawButton) {
      retryDrawButton.hidden = !uncertainDraw || drawPending;
      retryDrawButton.disabled = drawPending;
    }
  }
  function updateBalance(cents) {
    balanceCents = Math.max(0, Math.trunc(Number(cents) || 0));
    shell.dataset.balanceCents = String(balanceCents);
    if (balanceDisplay) balanceDisplay.textContent = formatUsd(balanceCents);
  }
  function updateKeys(keys) {
    eventState.event_keys = Math.max(0, Math.trunc(Number(keys) || 0));
    if (keyCount) keyCount.textContent = String(eventState.event_keys);
    if (modalKeyCount) modalKeyCount.textContent = String(eventState.event_keys);
    renderEventCards();
  }
  const MUSIC_VOLUME_KEY = 'waifu-event-music-volume-v1';
  const MUSIC_MUTED_KEY = 'waifu-event-music-muted-v1';
  let lastMusicVolume = 35;
  let userPausedMusic = false;
  function saveMusicPreference(key, value) {
    try { localStorage.setItem(key, String(value)); } catch (_) {}
  }
  function syncMusicControls() {
    if (!music) return;
    const playing = !music.paused;
    const muted = music.muted || music.volume === 0;
    if (musicToggle) {
      musicToggle.setAttribute('aria-pressed', String(playing));
      musicToggle.setAttribute('aria-label', `${playing ? 'Pause' : 'Play'} event background music`);
    }
    if (musicToggleIcon) musicToggleIcon.textContent = playing ? 'Ⅱ' : '▶';
    if (musicToggleText) musicToggleText.textContent = playing ? 'Pause' : 'Play';
    if (musicMute) {
      musicMute.setAttribute('aria-pressed', String(muted));
      musicMute.setAttribute('aria-label', `${muted ? 'Unmute' : 'Mute'} event background music`);
      musicMute.textContent = muted ? 'Unmute' : 'Mute';
    }
  }
  if (music) {
    let savedVolume = 35;
    try {
      const parsed = Number(localStorage.getItem(MUSIC_VOLUME_KEY));
      if (Number.isFinite(parsed)) savedVolume = Math.max(0, Math.min(100, Math.round(parsed)));
    } catch (_) {}
    if (savedVolume > 0) lastMusicVolume = savedVolume;
    music.volume = savedVolume / 100;
    try { music.muted = localStorage.getItem(MUSIC_MUTED_KEY) === 'true' || savedVolume === 0; } catch (_) { music.muted = savedVolume === 0; }
    if (musicVolume) musicVolume.value = String(savedVolume);
    if (musicVolumeValue) musicVolumeValue.value = `${savedVolume}%`;
    musicVolume?.addEventListener('input', () => {
      const value = Math.max(0, Math.min(100, Number(musicVolume.value) || 0));
      music.volume = value / 100;
      if (value > 0) lastMusicVolume = value;
      music.muted = value === 0;
      if (musicVolumeValue) musicVolumeValue.value = `${Math.round(value)}%`;
      saveMusicPreference(MUSIC_VOLUME_KEY, Math.round(value));
      saveMusicPreference(MUSIC_MUTED_KEY, music.muted);
      syncMusicControls();
    });
    musicToggle?.addEventListener('click', async () => {
      if (music.paused) {
        userPausedMusic = false;
        try { await music.play(); } catch (_) {}
      } else {
        userPausedMusic = true;
        music.pause();
      }
      syncMusicControls();
    });
    musicMute?.addEventListener('click', () => {
      if (music.muted || music.volume === 0) {
        if (music.volume === 0) {
          music.volume = lastMusicVolume / 100;
          if (musicVolume) musicVolume.value = String(lastMusicVolume);
          if (musicVolumeValue) musicVolumeValue.value = `${Math.round(lastMusicVolume)}%`;
          saveMusicPreference(MUSIC_VOLUME_KEY, Math.round(lastMusicVolume));
        }
        music.muted = false;
      } else {
        music.muted = true;
      }
      saveMusicPreference(MUSIC_MUTED_KEY, music.muted);
      syncMusicControls();
    });
    music.addEventListener('play', syncMusicControls);
    music.addEventListener('pause', syncMusicControls);
    music.addEventListener('volumechange', syncMusicControls);
    syncMusicControls();
  }
  const play = audio => {
    if (!audio) return;
    if (audio === music && userPausedMusic) return;
    if (audio !== music) audio.currentTime = 0;
    audio.play().then(() => { if (audio === music) syncMusicControls(); }).catch(() => {});
  };

  function addReward(reward, index, count) {
    const type = reward.kind === 'money' ? 'money' : reward.kind === 'thanks' ? 'thanks' : 'card';
    const goldenEventCard = type === 'card' && reward.event_card === true && count === 10;
    const item = document.createElement('article');
    item.className = `event-card event-card--${type}${type === 'card' ? ` event-card--${rarityClass(reward.rarity)}` : ''}${goldenEventCard ? ' event-card--golden' : ''}`;
    item.setAttribute('role', 'listitem');
    item.style.animationDelay = `${Math.min(index * 55, 495)}ms`;

    const glow = document.createElement('div');
    glow.className = 'event-card-glow';
    item.appendChild(glow);

    const art = document.createElement('div');
    art.className = 'event-card-art';
    if (type === 'card' && reward.image_url) {
      const image = document.createElement('img');
      image.src = reward.image_url;
      image.alt = reward.name || 'Card reward';
      art.appendChild(image);
    } else {
      const icon = document.createElement('span');
      icon.textContent = type === 'money' ? '$' : type === 'thanks' ? '♥' : '✦';
      art.appendChild(icon);
    }
    item.appendChild(art);

    const title = document.createElement('strong');
    title.textContent = type === 'money' ? (reward.label || formatUsd(reward.amount)) : type === 'thanks' ? 'Thank You' : (reward.name || 'Card reward');
    item.appendChild(title);
    const detail = document.createElement('span');
    detail.textContent = type === 'card' ? (reward.rarity || 'Common') : type === 'thanks' ? 'Better luck next time' : 'Wallet reward';
    item.appendChild(detail);
    if (type === 'card' && reward.event_card) {
      const badge = document.createElement('em');
      badge.textContent = 'EVENT CARD';
      item.appendChild(badge);
    }
    results.appendChild(item);
    requestAnimationFrame(() => item.classList.add('is-revealed'));
    if (index === count - 1) play(sfx);
  }

  function renderEventCards() {
    if (!boxList) return;
    boxList.replaceChildren();
    if (!eventState.cards.length) {
      const empty = document.createElement('p');
      empty.className = 'event-box-empty';
      empty.textContent = 'No redeemable Event Cards are available right now.';
      boxList.appendChild(empty);
      return;
    }
    eventState.cards.forEach(card => {
      const article = document.createElement('article');
      article.className = `event-redeem-card${card.claimed ? ' is-claimed' : ''}`;
      let art;
      if (card.image_url || card.video_url) {
        art = document.createElement('button');
        art.type = 'button';
        art.className = `event-redeem-art event-media-open${card.video_url ? ' event-media-open--video' : ''}`;
        art.dataset.imageUrl = card.image_url || '';
        art.dataset.fullImageUrl = card.full_image_url || card.image_url || '';
        art.dataset.videoUrl = card.video_url || '';
        const image = document.createElement('img');
        image.src = card.image_url;
        image.alt = card.name || 'Event Card';
        image.decoding = 'async';
        art.appendChild(image);
        if (card.video_url) {
          const play = document.createElement('span');
          play.className = 'event-media-play';
          play.setAttribute('aria-hidden', 'true');
          play.textContent = '▶';
          art.appendChild(play);
          art.setAttribute('aria-label', `Play video for ${card.name || 'Event Card'}`);
        } else {
          art.setAttribute('aria-label', `View image for ${card.name || 'Event Card'}`);
        }
      } else {
        art = document.createElement('div');
        art.className = 'event-redeem-art';
        art.textContent = '✦';
      }
      const details = document.createElement('div');
      details.className = 'event-redeem-details';
      const name = document.createElement('strong');
      name.textContent = card.name || 'Event Card';
      const rarity = document.createElement('span');
      rarity.textContent = card.rarity || 'Common';
      const cost = document.createElement('span');
      cost.className = 'event-redeem-cost';
      const required = requiredEventKeys(card.keys_required);
      cost.textContent = `${required} Event Keys`;
      details.append(name, rarity, cost);
      const action = document.createElement('button');
      action.type = 'button';
      action.className = 'event-redeem-button';
      action.dataset.cardId = String(card.id);
      action.textContent = card.claimed ? 'Claimed' : eventState.event_keys >= required ? 'Redeem Card' : `Need ${required - eventState.event_keys} more`;
      action.disabled = Boolean(card.claimed || pendingClaims.has(String(card.id)) || eventState.event_keys < required);
      action.setAttribute('aria-label', `${action.textContent}: ${name.textContent}, costs ${required} keys`);
      article.append(art, details, action);
      boxList.appendChild(article);
    });
  }

  async function refreshEventState() {
    if (statePending) return;
    statePending = true;
    try {
      const response = await fetch('/api/event/state', {headers: {'Accept': 'application/json'}});
      const data = await response.json();
      if (!data.ok) throw new Error(data.error || 'Could not refresh Event Cards');
      eventState.cards = Array.isArray(data.cards) ? data.cards : [];
      updateKeys(data.event_keys);
    } catch (error) {
      if (boxStatus) boxStatus.textContent = error.message;
    } finally {
      statePending = false;
    }
  }

  function showBox() {
    if (!box) return;
    box.hidden = false;
    document.body.classList.add('event-modal-open');
    closeBox?.focus();
    refreshEventState();
  }
  function hideBox() {
    if (!box) return;
    box.hidden = true;
    document.body.classList.remove('event-modal-open');
    openBox?.focus();
  }

  function showEventMedia(button) {
    if (!mediaViewer) return;
    mediaOpener = button;
    mediaViewer.hidden = false;
    if (button.dataset.videoUrl) {
      mediaImage.hidden = true;
      mediaVideo.hidden = false;
      mediaVideo.poster = button.dataset.imageUrl || '';
      mediaVideo.src = button.dataset.videoUrl;
      mediaVideo.load();
      mediaVideo.play().catch(() => {});
    } else {
      mediaVideo.pause();
      mediaVideo.removeAttribute('src');
      mediaVideo.load();
      mediaVideo.hidden = true;
      mediaImage.hidden = false;
      mediaImage.alt = button.querySelector('img')?.alt || 'Event Card';
      mediaImage.src = button.dataset.fullImageUrl || button.dataset.imageUrl;
    }
    closeMediaButton?.focus();
  }

  function hideEventMedia() {
    if (!mediaViewer || mediaViewer.hidden) return;
    mediaViewer.hidden = true;
    mediaVideo?.pause();
    mediaVideo?.removeAttribute('src');
    mediaVideo?.removeAttribute('poster');
    mediaVideo?.load();
    mediaImage?.removeAttribute('src');
    if (mediaOpener?.isConnected) mediaOpener.focus();
    else closeBox?.focus();
    mediaOpener = null;
  }

  async function claimCard(cardId, button) {
    const id = String(cardId || '');
    if (!id || pendingClaims.has(id)) return;
    const selected = eventState.cards.find(card => String(card.id) === id);
    if (!selected || selected.claimed) return;
    const required = requiredEventKeys(selected.keys_required);
    if (eventState.event_keys < required) return;
    pendingClaims.add(id);
    button.disabled = true;
    button.textContent = 'Redeeming…';
    if (boxStatus) boxStatus.textContent = 'Redeeming your Event Card…';
    try {
      const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
      const response = await fetch('/api/event/claim', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify({card_id: id}),
      });
      const data = await response.json();
      if (Number.isFinite(Number(data.event_keys))) updateKeys(data.event_keys);
      if (!response.ok || !data.ok) throw new Error(data.error || 'Could not redeem this card');
      const card = eventState.cards.find(item => String(item.id) === id);
      if (card) card.claimed = true;
      if (boxStatus) boxStatus.textContent = `${data.card?.name || selected.name || 'Event Card'} redeemed and added to your collection.`;
      updateKeys(data.event_keys);
    } catch (error) {
      if (boxStatus) boxStatus.textContent = error.message;
      renderEventCards();
    } finally {
      pendingClaims.delete(id);
      renderEventCards();
    }
  }

  async function postEventDraw(drawRequest) {
    let lastError;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      let controller = null;
      let timeout = null;
      try {
        controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
        if (controller) timeout = setTimeout(() => controller.abort(), 15000);
        const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
        const response = await fetch('/api/event/draw', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
          body: JSON.stringify({count: drawRequest.count, request_id: drawRequest.request_id}),
          ...(controller ? {signal: controller.signal} : {}),
        });
        const data = await response.json().catch(() => ({}));
        if (response.ok && data.ok) return data;
        const error = new Error(data.error || 'The draw could not be confirmed.');
        error.data = data;
        error.definitive = response.status >= 400 && response.status < 500 && response.status !== 429;
        if (error.definitive) throw error;
        lastError = error;
      } catch (error) {
        if (error.definitive) throw error;
        lastError = error;
      } finally {
        if (timeout) clearTimeout(timeout);
      }
      if (attempt === 0) await new Promise(resolve => setTimeout(resolve, 1000));
    }
    const error = new Error(lastError?.data?.error || 'Connection is unstable. Retry the pending draw to safely confirm its result.');
    error.data = lastError?.data;
    error.definitive = false;
    throw error;
  }

  async function submitPendingDraw(optimistic = false) {
    if (drawPending || !uncertainDraw) return;
    const drawRequest = {...uncertainDraw};
    const startingBalance = balanceCents;
    drawPending = true;
    updateDrawControls();
    if (optimistic) updateBalance(startingBalance - drawRequest.cost);
    if (status) status.hidden = true;
    if (opening) opening.hidden = false;
    if (openingText) openingText.textContent = drawRequest.count === 10 ? 'Opening 10 draws' : 'Opening your draw';
    if (openingKeys) openingKeys.hidden = drawRequest.count !== 10;
    panel.hidden = true;
    results.replaceChildren();
    results.classList.toggle('event-results--single', drawRequest.count === 1);
    burst.classList.remove('is-active'); void burst.offsetWidth; burst.classList.add('is-active');
    play(music);
    try {
      const data = await postEventDraw(drawRequest);
      uncertainDraw = null;
      savePendingDraw();
      updateBalance(data.balance);
      if (Number.isFinite(Number(data.event_keys))) updateKeys(data.event_keys);
      const rewards = Array.isArray(data.rewards) ? data.rewards : [];
      panel.hidden = false;
      rewards.forEach((reward, index) => addReward(reward, index, rewards.length));
      if (status) status.textContent = `You received ${rewards.length} reward${rewards.length === 1 ? '' : 's'}!`;
    } catch (error) {
      if (Number.isFinite(Number(error.data?.balance))) updateBalance(error.data.balance);
      else updateBalance(startingBalance);
      if (error.definitive) {
        uncertainDraw = null;
        savePendingDraw();
        if (status) status.textContent = error.message;
      } else if (status) {
        status.textContent = `${error.message} Tap “Retry pending draw” to confirm; it will not charge twice.`;
      }
    } finally {
      drawPending = false;
      if (opening) opening.hidden = true;
      if (status) status.hidden = false;
      updateDrawControls();
    }
  }

  async function draw(count, cost) {
    if (drawPending) return;
    if (uncertainDraw) {
      if (uncertainDraw.count !== count) {
        if (status) status.textContent = 'Confirm the previous draw before starting another one.';
        return;
      }
      await submitPendingDraw(false);
      return;
    }
    if (cost > balanceCents) {
      status.textContent = 'Not enough wallet balance.';
      return;
    }
    uncertainDraw = {request_id: createDrawId(), count, cost};
    savePendingDraw();
    await submitPendingDraw(true);
  }

  buttons.forEach(button => button.addEventListener('click', () => draw(
    Number(button.dataset.count), Number(button.dataset.costCents || 0),
  )));
  retryDrawButton?.addEventListener('click', () => submitPendingDraw(false));
  closeResults?.addEventListener('click', () => {
    panel.hidden = true;
    status.textContent = 'Draw results hidden. Choose your next draw.';
  });
  openBox?.addEventListener('click', showBox);
  closeBox?.addEventListener('click', hideBox);
  box?.querySelectorAll('[data-close-event-box]').forEach(button => button.addEventListener('click', hideBox));
  boxList?.addEventListener('click', event => {
    const mediaButton = event.target.closest('.event-media-open');
    if (mediaButton) {
      showEventMedia(mediaButton);
      return;
    }
    const button = event.target.closest('.event-redeem-button');
    if (button && !button.disabled) claimCard(button.dataset.cardId, button);
  });
  closeMediaButton?.addEventListener('click', hideEventMedia);
  mediaViewer?.querySelectorAll('[data-close-event-media]').forEach(button => button.addEventListener('click', hideEventMedia));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && mediaViewer && !mediaViewer.hidden) hideEventMedia();
    else if (event.key === 'Escape' && box && !box.hidden) hideBox();
  });
  renderEventCards();
  if (uncertainDraw && status) status.textContent = 'A previous draw is awaiting confirmation. Retry it safely before starting another draw.';
  updateDrawControls();
})();
