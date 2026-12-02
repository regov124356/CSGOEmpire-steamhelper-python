/* SteamTrading dashboard frontend.
 * Vanilla JS, no build step. The only external resource is Steam CDN item images.
 * All untrusted strings go into the DOM via textContent / attributes only (never innerHTML).
 * ?mock=1 runs fully offline with generated data (&icon=<steam icon hash> to test images).
 */
'use strict';

(function () {
  // ===========================================================================
  // Constants
  // ===========================================================================
  const PARAMS = new URLSearchParams(location.search);
  const MOCK = PARAMS.get('mock') === '1';
  const FEED_DOM_CAP = 500;          // rows/cards rendered in the feed
  const FEED_MEM_CAP = 3000;         // rows kept in memory
  const COUNTER_WINDOW_S = 600;      // reason counters window
  const DISPUTE_WARN_S = 300;        // red when < 5 min to dispute window
  const PRICE_STALE_S = 3600;        // price older than this blocks bidding
  const CYCLE_WARN_MIN = 50;         // est. refresh cycle warning
  const ITEMS_DOM_CAP = 600;
  const PURCHASES_DOM_CAP = 300;
  const IMG_BASE = 'https://community.akamai.steamstatic.com/economy/image/';
  const IMG_SUFFIX = '/128fx96f';
  const FLEET_STALE_S = 30;          // fleet snapshot older than this => bot not responding
  const PHASES = {
    filling: ['kupuje', 'ok'], draining: ['drenaż', 'warn'], idle: ['bezczynny', 'muted'], restarting: ['restart…', 'info'],
  };
  const TABS = ['overview', 'feed', 'trades', 'items', 'purchases', 'stats'];

  const DECISIONS = ['bid', 'outbid', 'skip', 'fail', 'won', 'info'];
  const DECISION_LABELS = {
    bid: 'BID', outbid: 'PRZEBICIE', skip: 'POMINIĘTO', fail: 'BŁĄD', won: 'WYGRANA', info: 'INFO',
  };
  const REASON_LABELS = {
    bid_placed: 'postawiono bid',
    outbid_placed: 'ponowny bid po przebiciu',
    not_tracked: 'nie śledzimy',
    excluded: 'wykluczone regułą',
    disabled: 'wyłączony przedmiot',
    no_price: 'nie śledzimy / brak wyceny',
    stale_price: 'nieaktualna cena',
    over_max: 'rynek powyżej naszej wyceny',
    over_balance: 'za mało salda',
    in_flight: 'bid w toku',
    paused: 'licytowanie wstrzymane',
    blacklist: 'czarna lista',
    over_max_bid: 'powyżej limitu max bid',
    seller_backoff: 'sprzedawca zablokowany (seller cap)',
    inv_capped: 'limit ekwipunku',
    seller_cap: 'limit sprzedawcy (seller cap)',
    rate_limited: 'limit API',
    no_balance: 'brak salda',
    max_offer_cap: 'aukcja na suficie ceny (kara dla sprzedawcy)',
    auction_finished: 'aukcja już zakończona (kupiona/zdjęta)',
    outside_filter: 'poza filtrem bidera',
    outbid: 'przebici',
    not_auction: 'oferta kup-teraz (nie aukcja)',
    auto_tracked: 'dodano automatycznie do śledzonych',
    other: 'inne',
  };
  const PATTERN_PRESETS = [
    ['Skrzynki', 'category:Container'],
    ['Noże', 'type:Knife'],
    ['Rękawice', 'type:Gloves'],
    ['Naklejki', 'category:Sticker'],
    ['StatTrak', 'StatTrak™ *'],
    ['Souvenir', 'Souvenir *'],
  ];

  // ===========================================================================
  // State
  // ===========================================================================
  const state = {
    tab: 'overview',
    feedView: 'cards',

    fleet: null, fleetReceivedAt: 0,
    trades: {},
    my_auctions: {},
    prices: [],
    purchases: [],
    settings: null,
    config: null,
    items: null, itemsReceivedAt: 0, itemsFromApi: false, itemsVersion: 0,

    // feed: one row per item_id, newest (first seen) first
    feedRows: new Map(),
    feedOrder: [],
    feedSeen: new Set(),
    feedSeenQueue: [],
    counterEvents: [],          // {ts, reason}
    feedPending: 0,
    anonCounter: 0,
    day: null,                  // today's stats from feed events
    meta: new Map(),            // market_name -> {icon_url, name_color, wear_name, category, type, rarity}

    filters: { tracked: 'all', decisions: new Set(DECISIONS), search: '', pause: false, auctionsOnly: true },

    draft: null,
    settingsDirty: false,
    drawerOpen: false,

    itemsSort: { key: 'market_hash_name', dir: 1 },
    itemsSearch: '',
    itemsFilter: 'all',

    ws: null, wsBackoff: 1000, wsRetryAt: 0, wsStatus: 'connecting', wsEverOpened: false,
  };

  // Sections that changed since last render (rendered lazily for the visible tab).
  const dirty = new Set(['topbar']);
  function mark(...names) { for (const n of names) dirty.add(n); }

  // ===========================================================================
  // Small utilities
  // ===========================================================================
  const $ = (id) => document.getElementById(id);
  function store(key, val) {
    try { if (val === undefined) return localStorage.getItem(key); localStorage.setItem(key, val); } catch (e) { /* storage unavailable */ }
    return null;
  }

  /** Create element. props: class, text, title, dataset, style (object), on<event>, value/checked/disabled; other -> attributes. */
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === 'class') el.className = v;
        else if (k === 'text') el.textContent = String(v);
        else if (k === 'title') el.title = String(v);
        else if (k === 'dataset') Object.assign(el.dataset, v);
        else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
        else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
        else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'selected') el[k] = v;
        else el.setAttribute(k, v === true ? '' : String(v));
      }
    }
    for (const c of kids.flat(Infinity)) {
      if (c == null || c === false) continue;
      el.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  function clone(o) { return o == null ? o : JSON.parse(JSON.stringify(o)); }
  function nowS() { return Date.now() / 1000; }
  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function pad2(n) { return String(n).padStart(2, '0'); }

  /** Polish number format: 1 234,56 */
  function fmtPl(v, dec) {
    if (!isNum(v)) return '—';
    dec = dec == null ? 2 : dec;
    const neg = v < 0;
    const [i, f] = Math.abs(v).toFixed(dec).split('.');
    return (neg ? '-' : '') + i.replace(/\B(?=(\d{3})+(?!\d))/g, ' ') + (f ? ',' + f : '');
  }
  function fmtC(v) { return isNum(v) ? fmtPl(v) + ' C' : '—'; }
  function fmtUsd(v) { return isNum(v) ? '$' + fmtPl(v) : '—'; }
  function fmtPct(v, dec) { return isNum(v) ? fmtPl(v, dec == null ? 0 : dec) + '%' : '—'; }

  function toEpoch(v) {
    if (isNum(v)) return v;
    if (!v) return 0;
    const t = new Date(v).getTime();
    return isNaN(t) ? 0 : t / 1000;
  }
  function fmtClock(epochS) {
    if (!isNum(epochS) || !epochS) return '—';
    const d = new Date(epochS * 1000);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }
  function fmtDateTime(epochS) {
    if (!epochS) return '—';
    const d = new Date(epochS * 1000);
    return `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}.${d.getFullYear()} ${fmtClock(epochS)}`;
  }
  function dayKey(epochS) { const d = new Date(epochS * 1000); return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`; }
  function isToday(epochS) { return !!epochS && dayKey(epochS) === dayKey(nowS()); }
  function fmtDur(s) {
    s = Math.max(0, Math.floor(s));
    const d = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (d > 0) return `${d}d ${hh}h`;
    if (hh > 0) return `${hh}h ${pad2(m)}m`;
    if (m > 0) return `${m}m ${pad2(sec)}s`;
    return `${sec}s`;
  }
  function fmtCountdown(rem) { return rem < 0 ? 'minęło ' + fmtDur(-rem) : fmtDur(rem); }
  function fmtRel(sec) {
    if (sec < 5) return 'teraz';
    if (sec < 60) return `${Math.floor(sec)} s temu`;
    if (sec < 3600) return `${Math.floor(sec / 60)} min temu`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} h temu`;
    const d = Math.floor(sec / 86400);
    return d === 1 ? 'wczoraj' : `${d} dni temu`;
  }
  function reasonLabel(code) { return REASON_LABELS[code] || code || '—'; }

  // ---- live time elements (updated by tick) ----
  function countdown(untilEpoch, opts) {
    if (!isNum(untilEpoch)) return h('span', { class: 'cd faint', text: '—' });
    opts = opts || {};
    const ds = { until: String(untilEpoch) };
    if (opts.warn != null) ds.warn = String(opts.warn);
    if (opts.warnRow) ds.warnRow = opts.warnRow;
    const el = h('span', { class: 'cd', dataset: ds, title: fmtDateTime(untilEpoch) });
    updateCountdown(el, nowS());
    return el;
  }
  function updateCountdown(el, now) {
    const rem = +el.dataset.until - now;
    el.textContent = fmtCountdown(rem);
    const warn = el.dataset.warn != null ? +el.dataset.warn : null;
    const urgent = warn != null && rem < warn && rem >= 0;
    el.classList.toggle('urgent', urgent);
    el.classList.toggle('past', rem < 0);
    if (el.dataset.warnRow) {
      const host = el.closest(el.dataset.warnRow);
      if (host) host.classList.toggle(host.tagName === 'TR' ? 'row-urgent' : 'urgent', urgent || (warn != null && rem < 0));
    }
  }
  function ageSpan(sinceEpoch, staleS, cls) {
    if (!isNum(sinceEpoch)) return h('span', { class: (cls || '') + ' faint', text: 'brak ceny' });
    const el = h('span', { class: 'cd ' + (cls || ''), dataset: { since: String(sinceEpoch), stale: String(staleS) } });
    updateAge(el, nowS());
    return el;
  }
  function updateAge(el, now) {
    const age = now - +el.dataset.since;
    el.textContent = fmtRel(age);
    const stale = age > +el.dataset.stale;
    el.classList.toggle('stale', stale);
    if (el.classList.contains('pill')) { el.classList.toggle('pill-danger', stale); el.classList.toggle('pill-muted', !stale); }
  }
  function relSpan(epoch) {
    if (!epoch) return h('span', { class: 'faint', text: '—' });
    const el = h('span', { class: 'rel', dataset: { rel: String(epoch) }, title: fmtDateTime(epoch) });
    el.textContent = fmtRel(nowS() - epoch);
    return el;
  }

  // ---- visual atoms ----
  function pill(text, kind, title) { return h('span', { class: 'pill ' + (kind ? 'pill-' + kind : ''), text, title }); }
  function decPill(dec, n) {
    return h('span', { class: 'dec-pill d-' + dec, text: (DECISION_LABELS[dec] || dec) + (n > 1 ? ` ×${n}` : '') });
  }
  function emptyState(text, icon) {
    return h('div', { class: 'empty-state' }, h('span', { class: 'big', text: icon || '○' }), text);
  }
  function emptyRow(cols, text) { return h('tr', null, h('td', { colspan: cols }, emptyState(text))); }

  function showBanner(text) {
    const b = $('banner');
    if (!text) { b.classList.add('hidden'); b.textContent = ''; return; }
    b.textContent = text; b.classList.remove('hidden');
  }

  // ===========================================================================
  // Item metadata / images
  // ===========================================================================
  const WEAR_RX = /\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)\s*$/;
  const ICON_RX = /^[A-Za-z0-9_\-./=+]+$/;
  const COLOR_RX = /^[0-9a-fA-F]{6}$/;

  function itemName(rec) { return rec.market_name || rec.market_hash_name || ''; }
  /** Remember display metadata per name so places without icon_url can borrow it. */
  function rememberMeta(rec) {
    const name = itemName(rec);
    if (!name) return;
    let m = state.meta.get(name);
    if (!m) { m = {}; state.meta.set(name, m); }
    for (const f of ['icon_url', 'name_color', 'wear_name', 'category', 'type', 'rarity']) {
      if (rec[f] != null && rec[f] !== '') m[f] = rec[f];
    }
  }
  function metaOf(rec) {
    const m = state.meta.get(itemName(rec)) || {};
    const pickF = (f) => (rec[f] != null && rec[f] !== '' ? rec[f] : m[f]);
    let wear = pickF('wear_name');
    if (!wear) { const w = WEAR_RX.exec(itemName(rec)); if (w) wear = w[1]; }
    const color = pickF('name_color');
    return {
      icon_url: pickF('icon_url'), wear_name: wear,
      name_color: color && COLOR_RX.test(color) ? '#' + color : null,
      category: pickF('category'), type: pickF('type'), rarity: pickF('rarity'),
    };
  }
  function thumb(rec, size) {
    const m = metaOf(rec);
    const cls = 'thumb' + (size ? ' ' + size : '');
    const ph = () => h('span', { class: cls + ' thumb-ph', text: '◇', title: itemName(rec) });
    if (!m.icon_url || !ICON_RX.test(m.icon_url)) return ph();
    const img = h('img', { class: cls, loading: 'lazy', alt: '', src: IMG_BASE + m.icon_url + IMG_SUFFIX, title: itemName(rec) });
    img.addEventListener('error', () => img.replaceWith(ph()), { once: true });
    return img;
  }
  function itemTags(rec, opts) {
    const m = metaOf(rec);
    const tags = [];
    if (m.wear_name) tags.push(h('span', { class: 'tag tag-wear', text: m.wear_name }));
    if (m.category && !(opts && opts.noCategory)) tags.push(h('span', { class: 'tag', text: m.category, title: 'kategoria' + (m.type ? ' · typ: ' + m.type : '') }));
    if (m.rarity) {
      const t = h('span', { class: 'tag', text: m.rarity, title: 'rzadkość' });
      if (m.name_color) t.style.color = m.name_color;
      tags.push(t);
    }
    return tags;
  }
  function accent(el, rec, side) {
    const c = metaOf(rec).name_color;
    if (c) el.style[side === 'top' ? 'borderTopColor' : 'borderLeftColor'] = c;
    return el;
  }

  // ===========================================================================
  // Glob rules: plain glob over market_name, or "field:glob" (category/type/sub_type/rarity)
  // ===========================================================================
  const globCache = new Map();
  function globToRegex(p) {
    if (globCache.has(p)) return globCache.get(p);
    let re = '';
    for (let i = 0; i < p.length; i++) {
      const c = p[i];
      if (c === '*') re += '.*';
      else if (c === '?') re += '.';
      else if (c === '[') {
        const j = p.indexOf(']', i + 2);
        if (j > i) {
          let cls = p.slice(i + 1, j).replace(/\\/g, '\\\\');
          if (cls[0] === '!') cls = '^' + cls.slice(1);
          re += '[' + cls + ']';
          i = j;
        } else re += '\\[';
      } else re += c.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    }
    let rx;
    try { rx = new RegExp('^' + re + '$', 'i'); } catch (e) { rx = /$^/; }
    globCache.set(p, rx);
    return rx;
  }
  function parseRule(rule) {
    const m = /^(category|type|sub_type|rarity):(.*)$/i.exec(rule);
    if (m) return { field: m[1].toLowerCase(), rx: globToRegex(m[2].trim()) };
    return { field: 'market_name', rx: globToRegex(rule) };
  }
  function ruleMatches(rule, rec) {
    const { field, rx } = parseRule(rule);
    const v = rec[field];
    return v != null && v !== '' && rx.test(String(v));
  }

  // ===========================================================================
  // API (real or mock)
  // ===========================================================================
  async function readResponse(res) {
    const text = await res.text();
    if (!res.ok) throw new Error(`HTTP ${res.status}: ${text || res.statusText}`);
    return text ? JSON.parse(text) : null;
  }
  const api = {
    async get(path) {
      if (MOCK) return mock.get(path);
      return readResponse(await fetch(path, { cache: 'no-store' }));
    },
    async post(path, body) {
      if (MOCK) return mock.post(path, body);
      return readResponse(await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Dash': '1' },
        body: JSON.stringify(body),
      }));
    },
  };

  // ===========================================================================
  // Data ingestion
  // ===========================================================================
  function applySnapshot(s) {
    if (!s || typeof s !== 'object') return;
    for (const k of ['fleet', 'trades', 'my_auctions', 'prices', 'purchases', 'settings', 'config']) {
      if (k in s) setSection(k, s[k]);
    }
    if (s.items) setSection('items', s.items);
    if (Array.isArray(s.feed)) ingestFeed(s.feed);
  }

  function handleMessage(msg) {
    if (!msg || typeof msg !== 'object') return;
    const { type, data } = msg;
    if (type === 'feed') ingestFeed(Array.isArray(data) ? data : [data]);
    else setSection(type, data);
  }

  function eachNested(obj, fn) {
    for (const list of Object.values(obj || {})) if (Array.isArray(list)) list.forEach(fn);
  }

  function setSection(name, data) {
    switch (name) {
      case 'fleet': state.fleet = data; state.fleetReceivedAt = nowS(); mark('topbar', 'fleet', 'stats'); break;
      case 'trades': state.trades = data || {}; eachNested(state.trades, rememberMeta); mark('trades', 'topbar'); break;
      case 'my_auctions': state.my_auctions = data || {}; eachNested(state.my_auctions, rememberMeta); mark('auctions'); break;
      case 'prices':
        state.prices = Array.isArray(data) ? data : [];
        if (!state.itemsFromApi) setItemsFromPrices();
        break;
      case 'purchases':
        state.purchases = Array.isArray(data) ? data : [];
        state.purchases.forEach(rememberMeta);
        mark('purchases', 'stats');
        break;
      case 'settings': onSettings(data); break;
      case 'config': state.config = data; renderConfig(); break;
      case 'items':
        if (data && Array.isArray(data.items)) {
          state.items = data; state.itemsFromApi = true; state.itemsReceivedAt = nowS();
          onItemsChanged();
        }
        break;
      default: break;
    }
  }

  function setItemsFromPrices() {
    state.items = {
      items: state.prices.map((p, i) => ({
        id: i, market_hash_name: p.market_hash_name, enabled: true,
        price_empire: p.price_empire, price_float_usd: p.price_float_usd,
        updated_at: p.updated_at, age_s: p.age_s, auto: false, icon_url: p.icon_url,
      })),
      est_cycle_min: null, max_tracked: null,
    };
    state.itemsReceivedAt = nowS();
    onItemsChanged();
  }

  function onItemsChanged() {
    state.items.items.forEach(rememberMeta);
    state.itemsVersion++;
    mark('items', 'feed');
    refreshDatalists();
    refreshPatternCounts();
  }

  let _trackedCache = { v: -1, set: new Set() };
  function trackedNames() {
    if (_trackedCache.v !== state.itemsVersion) {
      const s = new Set();
      if (state.items) for (const it of state.items.items) s.add(it.market_hash_name);
      _trackedCache = { v: state.itemsVersion, set: s };
    }
    return _trackedCache.set;
  }

  // ===========================================================================
  // Feed store
  // ===========================================================================
  function eventSig(ev) { return [ev.ts, ev.source, ev.account, ev.item_id, ev.decision, ev.reason].join('|'); }

  function dayStats() {
    const k = dayKey(nowS());
    if (!state.day || state.day.key !== k) state.day = { key: k, bids: 0, outbids: 0, won: 0, buys: 0, buysSum: 0, fails: 0, skips: new Map() };
    return state.day;
  }
  function countDay(ev) {
    if (!isNum(ev.ts) || !isToday(ev.ts)) return;
    const d = dayStats();
    if (ev.decision === 'bid' && ev.reason === 'buynow_bought') { d.buys++; if (isNum(ev.market_value)) d.buysSum += ev.market_value; }
    else if (ev.decision === 'bid') d.bids++;
    else if (ev.decision === 'outbid') d.outbids++;
    else if (ev.decision === 'won') d.won++;
    else if (ev.decision === 'fail') d.fails++;
    else if (ev.decision === 'skip') d.skips.set(ev.reason || 'other', (d.skips.get(ev.reason || 'other') || 0) + 1);
  }

  const ROW_FIELDS = ['ts', 'source', 'account', 'item_id', 'market_name', 'decision', 'reason', 'detail', 'tracked', 'auction'];
  const ROW_KEEP_FIELDS = ['market_value', 'max', 'auction_ends_at', 'category', 'type', 'sub_type', 'rarity',
    'seller_delivery_rate', 'above_recommended', 'icon_url', 'name_color', 'wear_name'];

  function ingestFeed(events) {
    let added = 0;
    for (const ev of events) {
      if (!ev || typeof ev !== 'object') continue;
      const sig = eventSig(ev);
      if (state.feedSeen.has(sig)) continue;
      state.feedSeen.add(sig);
      state.feedSeenQueue.push(sig);
      if (state.feedSeenQueue.length > 10000) state.feedSeen.delete(state.feedSeenQueue.shift());

      state.counterEvents.push({ ts: isNum(ev.ts) ? ev.ts : nowS(), reason: ev.reason || 'other' });
      countDay(ev);
      rememberMeta(ev);

      const key = ev.item_id != null && ev.item_id !== '' ? 'i:' + ev.item_id : 'a:' + (++state.anonCounter);
      let row = state.feedRows.get(key);
      if (!row) {
        row = { key, history: [], v: 0 };
        state.feedRows.set(key, row);
        state.feedOrder.unshift(key);
      } else row.flash = true;
      // Merge in place: latest event wins; known values are not overwritten by null.
      for (const f of ROW_FIELDS) if (ev[f] !== undefined) row[f] = ev[f];
      for (const f of ROW_KEEP_FIELDS) if (ev[f] != null) row[f] = ev[f];
      row.history.push({ ts: ev.ts, decision: ev.decision, reason: ev.reason, detail: ev.detail });
      if (row.history.length > 20) row.history.shift();
      row.v++;
      added++;
    }
    while (state.feedOrder.length > FEED_MEM_CAP) {
      const k = state.feedOrder.pop();
      state.feedRows.delete(k);
      rowElCache.delete(k);
    }
    if (added) {
      mark('feed', 'stats');
      if (state.filters.pause) state.feedPending += added;
    }
  }

  function rowMatches(row) {
    const f = state.filters;
    if (f.tracked === 'tracked' && row.tracked !== true) return false;
    if (f.tracked === 'untracked' && row.tracked === true) return false;
    if (f.auctionsOnly && row.auction === false) return false;
    const dec = row.decision || 'info';
    if (DECISIONS.includes(dec) && !f.decisions.has(dec)) return false;
    if (f.search && !(row.market_name || '').toLowerCase().includes(f.search)) return false;
    return true;
  }

  function feedNames() {
    const out = [], seen = new Set();
    for (const k of state.feedOrder) {
      const r = state.feedRows.get(k);
      if (r && r.market_name && !seen.has(r.market_name)) { seen.add(r.market_name); out.push(r.market_name); }
    }
    return out;
  }

  // ===========================================================================
  // Feed rendering
  // ===========================================================================
  const rowElCache = new Map(); // key -> {v, iv, view, el}

  function histTitle(row) {
    return row.history.map((x) => `${fmtClock(x.ts)}  ${DECISION_LABELS[x.decision] || x.decision || ''}  ${reasonLabel(x.reason)}${x.detail ? ' – ' + x.detail : ''}`).join('\n');
  }
  function trackAction(row) {
    if (row.reason !== 'not_tracked' || !row.market_name) return null;
    if (trackedNames().has(row.market_name)) return h('span', { class: 'small ok', text: '✓ dodano' });
    return h('button', {
      class: 'small', type: 'button', text: '+ Śledź', title: 'Dodaj do śledzonych (wycena)',
      onclick: (e) => { e.stopPropagation(); trackNames([row.market_name], e.currentTarget); },
    });
  }
  function deliverySpan(rate) {
    if (!isNum(rate)) return h('span', { class: 'faint', text: '—' });
    const cls = rate < 0.7 ? 'err' : rate < 0.9 ? 'warn' : 'ok';
    return h('span', { class: cls, text: fmtPct(rate * 100), title: 'skuteczność dostaw sprzedawcy' });
  }
  function valueBar(mv, max, above) {
    if (!isNum(mv)) return h('div', { class: 'vbar' }, h('span', { class: 'faint', text: 'brak wartości rynkowej' }));
    const over = isNum(max) && mv > max;
    const fill = h('div', { class: 'vb-fill' });
    fill.style.width = (isNum(max) && max > 0 ? Math.min(1, mv / max) * 100 : 0).toFixed(1) + '%';
    return h('div', {
      class: 'vbar' + (over ? ' over' : ''),
      title: `rynek ${fmtC(mv)} / nasz max ${fmtC(max)}` + (isNum(above) ? `\n${above > 0 ? '+' : ''}${fmtPl(above, 1)}% względem rekomendowanej` : ''),
    },
      h('div', { class: 'vb-nums' }, h('span', null, 'rynek ', h('b', { text: fmtPl(mv) })), h('span', null, 'max ', h('b', { text: fmtPl(max) }))),
      h('div', { class: 'vb-track' }, fill),
      isNum(above) ? h('div', { class: 'vb-nums' }, h('span', { class: above > 0 ? 'warn' : '', text: `${above > 0 ? '+' : ''}${fmtPl(above, 1)}% vs rekomend.` })) : null);
  }

  function buildFeedCard(row) {
    const dec = row.decision || 'info';
    const card = h('div', { class: 'fcard d-' + dec, title: histTitle(row) },
      thumb(row),
      h('div', { class: 'f-main' },
        h('div', { class: 'f-name', title: row.market_name || '' }, row.market_name || '(brak nazwy)'),
        h('div', { class: 'f-tags' },
          itemTags(row),
          row.auction === false ? h('span', { class: 'tag', text: 'kup-teraz' }) : null,
          h('span', { class: 'tag ' + (row.tracked ? 'ok' : 'faint'), text: row.tracked ? '● śledzony' : '○ nieśledzony' })),
        h('div', { class: 'f-meta' }, relSpan(row.ts), ' · ', row.account || '—')),
      valueBar(row.market_value, row.max, row.above_recommended),
      h('div', { class: 'f-dec' },
        decPill(dec, row.history.length),
        h('span', { class: 'f-reason', text: reasonLabel(row.reason), title: row.reason || '' }),
        row.detail ? h('span', { class: 'f-reason f-detail faint', text: row.detail, title: row.detail }) : null),
      h('div', { class: 'f-side f-delivery' }, h('div', { text: 'dostawy' }), deliverySpan(row.seller_delivery_rate)),
      h('div', { class: 'f-side' }, h('div', { text: 'koniec za' }), countdown(row.auction_ends_at), h('div', null, trackAction(row))));
    return accent(card, row);
  }

  function buildFeedRow(row) {
    const dec = row.decision || 'info';
    const m = metaOf(row);
    return h('tr', { class: 'd-' + dec, title: histTitle(row) },
      h('td', null, thumb(row, 'sm')),
      h('td', { class: 'mono' }, fmtClock(row.ts)),
      h('td', { text: row.account || '—' }),
      h('td', { class: 'name', title: row.market_name || '' }, row.market_name || '(brak nazwy)'),
      h('td', { title: `typ: ${m.type || '—'} · sub_type: ${row.sub_type || '—'} · rzadkość: ${m.rarity || '—'}` }, m.category || '—',
        row.auction === false ? ' (kup-teraz)' : ''),
      h('td', { class: 'num', text: fmtPl(row.market_value) }),
      h('td', { class: 'num', text: fmtPl(row.max) }),
      h('td', { class: 'num' + (isNum(row.above_recommended) && row.above_recommended > 0 ? ' warn' : ''),
        text: isNum(row.above_recommended) ? (row.above_recommended > 0 ? '+' : '') + fmtPl(row.above_recommended, 1) + '%' : '—' }),
      h('td', { class: 'num' }, deliverySpan(row.seller_delivery_rate)),
      h('td', null, decPill(dec, row.history.length)),
      h('td', { text: reasonLabel(row.reason), title: row.reason || '' }),
      h('td', { class: 'detail', text: row.detail || '', title: row.detail || '' }),
      h('td', null, countdown(row.auction_ends_at)),
      h('td', null, trackAction(row)));
  }

  function renderFeed() {
    const els = [];
    let total = 0;
    const view = state.feedView;
    for (const key of state.feedOrder) {
      const row = state.feedRows.get(key);
      if (!row || !rowMatches(row)) continue;
      total++;
      if (els.length >= FEED_DOM_CAP) continue;
      let c = rowElCache.get(key);
      if (!c || c.v !== row.v || c.iv !== state.itemsVersion || c.view !== view) {
        c = { v: row.v, iv: state.itemsVersion, view, el: view === 'cards' ? buildFeedCard(row) : buildFeedRow(row) };
        rowElCache.set(key, c);
        if (row.flash) { c.el.classList.add('flash'); row.flash = false; }
      }
      els.push(c.el);
    }
    state.feedPending = 0;
    renderFeedPending();
    const empty = state.feedOrder.length ? 'Nic nie pasuje do filtrów – poluzuj je, aby zobaczyć aukcje.' : 'Czekamy na pierwsze aukcje…';
    if (view === 'cards') {
      $('feed-cards').replaceChildren(...(els.length ? els : [emptyState(empty, '⌛')]));
    } else {
      $('feed-body').replaceChildren(...(els.length ? els : [emptyRow(14, empty)]));
    }
    $('feed-count').textContent = `pokazano ${Math.min(total, FEED_DOM_CAP)} z ${total} · w pamięci ${state.feedOrder.length}`;
  }

  function renderFeedPending() {
    const p = $('f-pending');
    if (state.filters.pause && state.feedPending > 0) {
      p.textContent = `+${state.feedPending} nowych`;
      p.classList.remove('hidden');
    } else p.classList.add('hidden');
  }

  function reasonCounts() {
    const cutoff = nowS() - COUNTER_WINDOW_S;
    const ev = state.counterEvents;
    let i = 0;
    while (i < ev.length && ev[i].ts < cutoff) i++;
    if (i) ev.splice(0, i);
    const counts = new Map();
    for (const e of ev) if (e.ts >= cutoff) counts.set(e.reason, (counts.get(e.reason) || 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1]);
  }
  function renderReasonCounters() {
    const sorted = reasonCounts();
    const box = $('reason-counters');
    if (!sorted.length) { box.replaceChildren(h('span', { class: 'faint small', text: 'brak zdarzeń w ostatnich 10 min' })); return; }
    box.replaceChildren(...sorted.map(([code, n]) =>
      h('span', { class: 'chip', title: code }, reasonLabel(code), h('span', { class: 'cnt', text: String(n) }))));
  }

  function setFeedView(v) {
    state.feedView = v === 'table' ? 'table' : 'cards';
    store('dash.feedView', state.feedView);
    for (const b of $('f-view').children) b.classList.toggle('active', b.dataset.view === state.feedView);
    $('feed-cards').classList.toggle('hidden', state.feedView !== 'cards');
    $('feed-table-wrap').classList.toggle('hidden', state.feedView !== 'table');
    mark('feed');
  }

  function setupFeedControls() {
    const box = $('f-decisions');
    for (const d of DECISIONS) {
      const chip = h('span', {
        class: 'chip toggleable on dec-' + d, text: DECISION_LABELS[d], title: d,
        onclick: () => {
          const s = state.filters.decisions;
          if (s.has(d)) s.delete(d); else s.add(d);
          chip.classList.toggle('off', !s.has(d));
          chip.classList.toggle('on', s.has(d));
          mark('feed');
        },
      });
      box.append(chip);
    }
    for (const b of $('f-view').children) b.addEventListener('click', () => setFeedView(b.dataset.view));
    $('f-auctions').addEventListener('change', (e) => { state.filters.auctionsOnly = e.target.checked; mark('feed'); });
    $('f-tracked').addEventListener('change', (e) => { state.filters.tracked = e.target.value; mark('feed'); });
    let t = null;
    $('f-search').addEventListener('input', (e) => {
      clearTimeout(t);
      t = setTimeout(() => { state.filters.search = e.target.value.trim().toLowerCase(); mark('feed'); }, 150);
    });
    $('f-pause').addEventListener('change', (e) => {
      state.filters.pause = e.target.checked;
      mark('feed');
      renderFeedPending();
    });
  }

  // ===========================================================================
  // Top bar
  // ===========================================================================
  function renderWsStatus() {
    const dot = $('ws-status'), lbl = $('ws-label');
    dot.className = 'ws-dot ws-' + state.wsStatus;
    if (state.wsStatus === 'open') lbl.textContent = 'na żywo';
    else if (state.wsStatus === 'mock') lbl.textContent = 'MOCK';
    else if (state.wsStatus === 'connecting') lbl.textContent = 'łączenie…';
    else lbl.textContent = `rozłączono · ponowna próba za ${Math.max(0, Math.ceil((state.wsRetryAt - Date.now()) / 1000))}s`;
  }

  function sentTrades() {
    const out = [];
    for (const [acc, list] of Object.entries(state.trades || {})) {
      if (Array.isArray(list)) for (const t of list) if (t.status === 5) out.push({ acc, t });
    }
    return out.sort((a, b) => tradeDeadline(a.t) - tradeDeadline(b.t));
  }
  function tradeDeadline(t) { return t.dispute_window_at ?? t.expires_at ?? Infinity; }

  function fleetStale() {
    const f = state.fleet;
    const upd = f ? toEpoch(f.updated) : 0;
    return !!f && (!upd || nowS() - upd > FLEET_STALE_S);
  }

  /** Bot phase pill; also called every tick so a stale fleet shows up without new messages. */
  function renderPhase() {
    const el = $('tb-phase');
    const f = state.fleet;
    if (!f) { el.classList.add('hidden'); return; }
    let text, kind, title;
    if (fleetStale()) {
      const upd = toEpoch(f.updated);
      text = 'bot nie odpowiada'; kind = 'danger';
      title = upd ? `ostatni stan floty: ${fmtDateTime(upd)} (${fmtRel(nowS() - upd)})` : 'brak znacznika czasu stanu floty';
    } else if (f.phase && PHASES[f.phase]) {
      [text, kind] = PHASES[f.phase];
      title = 'faza: ' + f.phase;
    } else if (f.phase) {
      text = String(f.phase); kind = 'muted'; title = 'faza: ' + f.phase;
    } else if (f.stopping) {
      text = ''; kind = 'warn';
    } else { el.classList.add('hidden'); return; }
    if (f.stopping && !fleetStale()) {
      text = (text ? text + ' · ' : '') + 'zatrzymywanie';
      title = (title ? title + '\n' : '') + 'bot zatrzymuje się (stop) – po rozliczeniu transakcji zakończy działanie';
    }
    el.className = 'pill pill-' + kind;
    el.textContent = text;
    el.title = title || '';
  }

  function renderTopbar() {
    renderPhase();
    const f = state.fleet;
    $('tb-active').textContent = (f && f.active_account) || '—';
    const cd = $('tb-cooldown');
    const cool = f && isNum(f.steam_inventory_cooldown_s) ? f.steam_inventory_cooldown_s : 0;
    if (cool > 0) {
      const until = state.fleetReceivedAt + cool;
      cd.replaceChildren('Steam cooldown ', countdown(until));
      cd.dataset.until = String(until);
      cd.classList.remove('hidden');
    } else { cd.classList.add('hidden'); delete cd.dataset.until; }

    const btn = $('tb-pause');
    const s = state.settings;
    if (!s || !('bidding_paused' in s)) { btn.classList.add('hidden'); }
    else {
      btn.classList.remove('hidden');
      btn.textContent = s.bidding_paused ? '▶ WZNÓW' : '⏸ PAUZA';
      btn.classList.toggle('is-paused', !!s.bidding_paused);
      btn.title = s.bidding_paused ? 'Licytowanie WSTRZYMANE – kliknij, aby wznowić' : 'Licytowanie aktywne – kliknij, aby wstrzymać';
    }

    const n = sentTrades().length;
    const tb = $('tab-trades-badge');
    tb.textContent = String(n);
    tb.classList.toggle('hidden', n === 0);
  }

  async function quickPause() {
    const cur = state.settings;
    if (!cur) return;
    const next = !cur.bidding_paused;
    if (!next && !window.confirm('Wznowić licytowanie?')) return;
    const btn = $('tb-pause');
    btn.disabled = true;
    try {
      const res = await api.post('/api/settings', { bidding_paused: next });
      if (state.draft) state.draft.bidding_paused = next;
      applySavedSettings(res || { ...cur, bidding_paused: next });
    } catch (e) {
      window.alert('Nie udało się zmienić pauzy:\n' + e.message);
    } finally { btn.disabled = false; }
  }

  // ===========================================================================
  // Overview
  // ===========================================================================
  function tile(label, value, sub, cls, extra) {
    return h('div', { class: 'tile ' + (cls || '') },
      h('div', { class: 't-label', text: label }),
      value != null ? h('div', { class: 't-value', text: value }) : null,
      sub ? h('div', { class: 't-sub', text: sub }) : null,
      extra || null);
  }

  function purchasesToday() {
    let n = 0, sum = 0;
    for (const p of state.purchases || []) if (isToday(toEpoch(p.ts))) { n++; if (isNum(p.price)) sum += p.price; }
    return { n, sum };
  }

  function renderTiles() {
    const accs = (state.fleet && state.fleet.accounts) || [];
    const known = accs.filter((a) => isNum(a.balance));
    const pool = known.reduce((s, a) => s + a.balance, 0);
    const active = accs.find((a) => a.active);
    const d = dayStats();
    const pt = purchasesToday();
    const topSkips = [...d.skips.entries()].sort((a, b) => b[1] - a[1]).slice(0, 3);
    $('ov-tiles').replaceChildren(
      tile('Pula salda', known.length ? fmtC(pool) : '—',
        `${known.length}/${accs.length} kont` + (active && isNum(active.balance) ? ` · aktywne ${fmtC(active.balance)}` : ''), 't-blue'),
      tile('Bidy na aukcjach dziś', fmtPl(d.bids + d.outbids, 0), `w tym przebicia: ${d.outbids} · błędy: ${d.fails}`, 't-green'),
      tile('Wygrane aukcje dziś', fmtPl(d.won, 0), 'aukcje zakończone na nas', 't-purple'),
      tile('Zakupy buy-now dziś', fmtPl(d.buys, 0), `suma ${fmtC(d.buysSum)}`, 't-blue'),
      tile('Odebrane dziś', fmtPl(pt.n, 0), `w bazie · suma ${fmtC(pt.sum)}`),
      tile('Najczęstsze powody pominięcia', null, topSkips.length ? null : 'brak pominięć dziś', '',
        topSkips.length ? h('ul', { class: 't-list' }, topSkips.map(([r, n]) =>
          h('li', { title: r }, h('span', { text: reasonLabel(r) }), h('b', { text: String(n) })))) : null),
    );
  }

  function renderFleet() {
    const box = $('fleet-cards');
    const f = state.fleet;
    const accs = (f && Array.isArray(f.accounts)) ? f.accounts : [];
    $('fleet-updated').replaceChildren(f && f.updated ? h('span', null, 'aktualizacja ', relSpan(toEpoch(f.updated))) : '');
    if (!accs.length) { box.replaceChildren(emptyState('Brak danych o kontach – czekamy na backend.', '○')); return; }
    box.replaceChildren(...accs.map((a) => accountCard(a, f)));
  }

  function statusPill(v, onText, offText, unkText) {
    return h('span', { class: 'pill ' + (v === true ? 'pill-ok' : v === false ? 'pill-danger' : 'pill-muted') },
      h('span', { class: 'dot ' + (v === true ? 'on' : v === false ? 'off' : 'unk') }),
      v === true ? onText : v === false ? offText : unkText);
  }

  function accountCard(a, f) {
    const isActive = a.active || (f.active_account && f.active_account === a.id);
    const used = isNum(a.inventory_used) ? a.inventory_used : null;
    const cap = isNum(a.cap_stop) && a.cap_stop > 0 ? a.cap_stop : null;
    const pct = used != null && cap ? Math.min(100, (used / cap) * 100) : 0;
    const fill = h('div');
    fill.style.width = pct.toFixed(1) + '%';
    const w = a.watch;
    let watch;
    if (!w) watch = h('span', { class: 'faint', text: 'brak' });
    else {
      watch = h('span', null,
        pill(w.active ? '● gorący' : '❄ zimny', w.active ? 'warn' : 'muted'),
        ' ', w.outstanding != null ? `${w.outstanding} oczek.` : '',
        w.done ? ' · zakończony' : '',
        isNum(w.next_tick_in) ? h('span', null, ' · tick za ', countdown(state.fleetReceivedAt + w.next_tick_in)) : '');
    }
    return h('div', { class: 'acc-card' + (isActive ? ' active' : '') },
      h('div', { class: 'acc-head' },
        h('span', { class: 'acc-id', text: a.id, title: a.id }),
        isActive ? pill('AKTYWNE', 'info') : null),
      h('div', { class: 'acc-balance', text: fmtC(a.balance) }),
      h('div', { class: 'acc-row' }, h('span', { text: 'Ekwipunek' }), h('b', { text: `${used != null ? fmtPl(used, 0) : '—'} / ${cap != null ? fmtPl(cap, 0) : '—'}` })),
      h('div', { class: 'bar' + (a.cap_stopped || pct >= 100 ? ' full' : pct >= 85 ? ' mid' : ''), title: `${pct.toFixed(0)}% limitu` }, fill),
      h('div', { class: 'acc-row' }, h('span', { text: 'Watcher' }), watch),
      h('div', { class: 'acc-status' },
        statusPill(a.bidder_alive, 'bidder działa', 'bidder nie działa', 'bidder ?'),
        statusPill(a.snapshot_fresh, 'snapshot świeży', 'snapshot nieaktualny', 'snapshot ?'),
        a.cap_stopped === true ? pill('STOP: limit ekwipunku', 'danger') : a.cap_stopped === false ? null : pill('limit ekw. ?', 'muted')),
    );
  }

  function miniItem(rec, sub, right, cls) {
    return accent(h('div', { class: 'mini ' + (cls || '') },
      thumb(rec, 'sm'),
      h('div', { class: 'm-main' },
        h('div', { class: 'm-name', text: itemName(rec) || '(brak nazwy)', title: itemName(rec) }),
        h('div', { class: 'm-sub' }, sub)),
      h('div', { class: 'm-right' }, right)), rec);
  }

  // Bought, but the seller hasn't sent the Steam offer yet (INIT/PROCESSING/
  // CONFIRMING/SENDING) — buy-now gives the seller up to 12h, auctions ~30 min.
  const PRESEND_STATUSES = new Set([0, 2, 3, 4]);
  function pendingTrades() {
    const out = [];
    for (const [acc, list] of Object.entries(state.trades || {})) {
      if (Array.isArray(list)) for (const t of list) if (PRESEND_STATUSES.has(t.status)) out.push({ acc, t });
    }
    return out.sort((a, b) => (a.t.expires_at ?? Infinity) - (b.t.expires_at ?? Infinity));
  }

  function renderOvSent() {
    const sent = sentTrades();
    const pending = pendingTrades();
    const box = $('ov-sent');
    const count = $('ov-sent-count');
    if (count) count.textContent = (sent.length || pending.length)
      ? `${sent.length} do akceptacji · ${pending.length} w drodze` : '';
    if (!sent.length && !pending.length) {
      box.replaceChildren(emptyState('Nic w toku – brak ofert do akceptacji i zakupów w drodze.', '✓'));
      return;
    }
    const items = [];
    if (sent.length) {
      items.push(h('div', { class: 'mini-sep', text: 'Do akceptacji (oferta Steam czeka na nas)' }));
      items.push(...sent.slice(0, 8).map(({ acc, t }) => miniItem(t,
        [h('span', { text: acc }), h('span', { text: fmtC(t.value) }), t.partner_name ? h('span', { text: '→ ' + t.partner_name }) : null],
        [h('div', { class: 'small muted', text: 'okno sporu za' }),
          countdown(t.dispute_window_at, { warn: DISPUTE_WARN_S, warnRow: '.mini' }),
          h('div', { class: 'small muted' }, 'wygasa ', countdown(t.expires_at))],
        'sent')));
    }
    if (pending.length) {
      items.push(h('div', { class: 'mini-sep', text: 'W drodze (czeka na wysłanie przez sprzedawcę)' }));
      items.push(...pending.slice(0, 8).map(({ acc, t }) => miniItem(t,
        [h('span', { text: acc }), h('span', { text: fmtC(t.value) }), pill(t.status_name || String(t.status), 'muted')],
        [h('div', { class: 'small muted', text: 'wygasa za' }), countdown(t.expires_at)])));
      if (pending.length > 8) items.push(h('a', { class: 'link small', href: '#trades', dataset: { goto: 'trades' }, text: `+ ${pending.length - 8} więcej →` }));
    }
    box.replaceChildren(...items);
  }

  function auctionRows() {
    const rows = [];
    for (const [acc, list] of Object.entries(state.my_auctions || {})) {
      if (Array.isArray(list)) for (const a of list) rows.push({ acc, a });
    }
    return rows.sort((x, y) => (x.a.ends_at ?? Infinity) - (y.a.ends_at ?? Infinity));
  }
  function leadPill(v) { return v === true ? pill('PROWADZIMY', 'ok') : v === false ? pill('PRZEBICI', 'danger') : pill('?', 'muted'); }

  function renderOvAuctions() {
    const rows = auctionRows();
    $('ov-auctions-count').textContent = rows.length ? `${rows.length} aktywnych` : '';
    const box = $('ov-auctions');
    if (!rows.length) { box.replaceChildren(emptyState('Nie licytujemy teraz żadnej aukcji.', '⚖')); return; }
    box.replaceChildren(...rows.slice(0, 8).map(({ acc, a }) => miniItem(a,
      [h('span', { text: acc }), h('span', { text: `mój ${fmtPl(a.my_bid)} · max ${fmtPl(a.max)}` })],
      [leadPill(a.leading), h('div', null, countdown(a.ends_at, { warn: 30 }))])));
    if (rows.length > 8) box.append(h('a', { class: 'link small', href: '#trades', dataset: { goto: 'trades' }, text: `+ ${rows.length - 8} więcej →` }));
  }

  function renderOvRecent() {
    const box = $('ov-recent');
    const rows = [];
    for (const k of state.feedOrder) {
      const r = state.feedRows.get(k);
      if (r) rows.push(r);
      if (rows.length >= 8) break;
    }
    if (!rows.length) { box.replaceChildren(emptyState('Czekamy na pierwsze aukcje…', '⌛')); return; }
    box.replaceChildren(...rows.map((r) => miniItem(r,
      [relSpan(r.ts), h('span', { text: reasonLabel(r.reason) })],
      [decPill(r.decision || 'info'), h('div', { class: 'small muted', text: isNum(r.market_value) ? fmtC(r.market_value) : '' })])));
  }

  // ===========================================================================
  // Trades tab
  // ===========================================================================
  const TRADE_STATUS = {
    5: ['WYSŁANA – AKCEPTUJ', 'warn'],
    11: ['SPÓR', 'muted'],
    13: ['ODEBRANA', 'ok'],
    '-1': ['BŁĄD', 'danger'],
    0: ['przed wysłaniem', 'info'], 2: ['przed wysłaniem', 'info'], 3: ['przed wysłaniem', 'info'], 4: ['przed wysłaniem', 'info'],
  };
  function tradeGroup(s) { return s === 5 ? 0 : s === -1 ? 1 : s === 13 ? 4 : s === 11 ? 3 : 2; }

  function renderTrades() {
    const rows = [];
    for (const [acc, list] of Object.entries(state.trades || {})) {
      if (Array.isArray(list)) for (const t of list) rows.push({ acc, t });
    }
    rows.sort((a, b) => {
      const ga = tradeGroup(a.t.status), gb = tradeGroup(b.t.status);
      if (ga !== gb) return ga - gb;
      if (ga === 0) return tradeDeadline(a.t) - tradeDeadline(b.t);
      return toEpoch(b.t.created_at) - toEpoch(a.t.created_at);
    });
    const sent = rows.filter((r) => r.t.status === 5).length;
    $('trades-count').textContent = `${rows.length} transakcji${sent ? ` · ${sent} do akceptacji` : ''}`;
    const body = $('trades-body');
    if (!rows.length) { body.replaceChildren(emptyRow(9, 'Brak transakcji.')); return; }
    body.replaceChildren(...rows.map(({ acc, t }) => {
      const [label, kind] = TRADE_STATUS[t.status] || [t.status_name || String(t.status), 'muted'];
      const cls = t.status === 5 ? 't-sent' : t.status === 11 ? 't-disputed' : t.status === -1 ? 't-error' : '';
      return h('tr', { class: cls, title: `id ${t.id}` },
        h('td', null, thumb(t, 'sm')),
        h('td', { class: 'name' }, h('div', { class: 'n-line', text: t.market_name || '', title: t.market_name || '' }), h('div', null, itemTags(t))),
        h('td', null, pill(label, kind, `${t.status_name || ''} (${t.status})`)),
        h('td', { text: acc }),
        h('td', { class: 'num', text: fmtC(t.value) }),
        h('td', { text: t.partner_name || '—' }),
        h('td', null, countdown(t.dispute_window_at, t.status === 5 ? { warn: DISPUTE_WARN_S, warnRow: 'tr' } : null)),
        h('td', null, countdown(t.expires_at)),
        h('td', null, relSpan(toEpoch(t.created_at))));
    }));
  }

  function renderAuctions() {
    const rows = auctionRows();
    $('auctions-count').textContent = `${rows.length} aktywnych`;
    const body = $('auctions-body');
    if (!rows.length) { body.replaceChildren(emptyRow(8, 'Nie licytujemy teraz żadnej aukcji.')); return; }
    body.replaceChildren(...rows.map(({ acc, a }) => h('tr', { title: `item ${a.item_id}` },
      h('td', null, thumb(a, 'sm')),
      h('td', { class: 'name' }, h('div', { class: 'n-line', text: a.market_name || '', title: a.market_name || '' }), h('div', null, itemTags(a))),
      h('td', { text: acc }),
      h('td', { class: 'num', text: fmtC(a.my_bid) }),
      h('td', { class: 'num', text: fmtC(a.max) }),
      h('td', { class: 'num', text: fmtC(a.highest) }),
      h('td', null, leadPill(a.leading)),
      h('td', null, countdown(a.ends_at, { warn: 30 })))));
  }

  // ===========================================================================
  // Purchases tab
  // ===========================================================================
  function renderPurchases() {
    const list = [...(state.purchases || [])].sort((a, b) => toEpoch(b.ts) - toEpoch(a.ts));
    const now = nowS();
    const pt = purchasesToday();
    let n7 = 0, s7 = 0, sAll = 0;
    for (const p of list) {
      const t = toEpoch(p.ts);
      if (isNum(p.price)) sAll += p.price;
      if (now - t < 7 * 86400) { n7++; if (isNum(p.price)) s7 += p.price; }
    }
    $('purchases-summary').replaceChildren(
      tile('Dziś', fmtPl(pt.n, 0), `suma ${fmtC(pt.sum)}`, 't-green'),
      tile('Ostatnie 7 dni', fmtPl(n7, 0), `suma ${fmtC(s7)}`),
      tile('Na liście', fmtPl(list.length, 0), `suma ${fmtC(sAll)}`));
    const box = $('purchases-list');
    if (!list.length) { box.replaceChildren(emptyState('Jeszcze nic nie kupiliśmy.', '○')); return; }
    const out = [];
    let lastDay = null;
    const today = dayKey(now), yesterday = dayKey(now - 86400);
    for (const p of list.slice(0, PURCHASES_DOM_CAP)) {
      const t = toEpoch(p.ts);
      const dk = t ? dayKey(t) : 'unknown';
      if (dk !== lastDay) {
        lastDay = dk;
        const label = !t ? 'Nieznana data' : dk === today ? 'Dziś' : dk === yesterday ? 'Wczoraj' : new Date(t * 1000).toLocaleDateString('pl-PL', { weekday: 'long', day: 'numeric', month: 'long' });
        out.push(h('div', { class: 'day-sep', text: label }));
      }
      out.push(accent(h('div', { class: 'prow' },
        thumb(p),
        h('div', null,
          h('div', { class: 'f-name', text: p.market_name || '', title: p.market_name || '' }),
          h('div', { class: 'f-tags' }, itemTags(p))),
        h('div', { class: 'small muted' }, h('div', { text: p.account || '—' }), relSpan(t)),
        h('div', { class: 'p-price', text: fmtC(p.price) })), p));
    }
    box.replaceChildren(...out);
  }

  // ===========================================================================
  // Items tab
  // ===========================================================================
  function itemAgeBase(it) {
    if (isNum(it.age_s)) return state.itemsReceivedAt - it.age_s;
    const t = toEpoch(it.updated_at);
    return t || null;
  }

  function renderItems() {
    const data = state.items;
    const list = data ? data.items : [];
    const now = nowS();
    const q = state.itemsSearch, flt = state.itemsFilter;
    const rows = list.filter((it) => {
      if (q && !(it.market_hash_name || '').toLowerCase().includes(q)) return false;
      if (flt === 'enabled' && !it.enabled) return false;
      if (flt === 'disabled' && it.enabled) return false;
      if (flt === 'auto' && !it.auto) return false;
      if (flt === 'stale') { const b = itemAgeBase(it); if (b != null && now - b <= PRICE_STALE_S) return false; }
      return true;
    });
    const { key, dir } = state.itemsSort;
    const val = (it) => {
      if (key === 'age') { const b = itemAgeBase(it); return b == null ? Infinity : now - b; }
      return it[key];
    };
    rows.sort((a, b) => {
      const va = val(a), vb = val(b);
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === 'string') return va.localeCompare(vb) * dir;
      return (va - vb) * dir;
    });

    const enabledCount = list.filter((i) => i.enabled).length;
    const maxT = data && isNum(data.max_tracked) ? data.max_tracked : null;
    $('items-count').textContent = `włączone ${fmtPl(enabledCount, 0)}${maxT != null ? ' / limit ' + fmtPl(maxT, 0) : ''} · wszystkie ${fmtPl(list.length, 0)} · pasuje ${fmtPl(rows.length, 0)}`;

    const cyc = $('items-cycle');
    if (!state.itemsFromApi) {
      cyc.className = 'cycle-banner warn';
      cyc.textContent = 'Backend nie udostępnia /api/items – pokazuję tylko listę cen (bez włączania/wyłączania).';
    } else if (data && isNum(data.est_cycle_min)) {
      const bad = data.est_cycle_min > CYCLE_WARN_MIN;
      cyc.className = 'cycle-banner' + (bad ? ' bad' : '');
      cyc.textContent = `⟳ Pełny cykl odświeżania cen: ok. ${fmtPl(data.est_cycle_min, 1)} min` +
        (bad ? ' – ZA DŁUGO! Ceny starsze niż 60 min blokują licytowanie. Wyłącz część przedmiotów.' : ' – w normie.');
    } else { cyc.className = 'cycle-banner'; cyc.textContent = '⟳ Szacowany cykl odświeżania cen: —'; }

    const grid = $('items-grid');
    if (!rows.length) {
      grid.replaceChildren(emptyState(list.length ? 'Nic nie pasuje do wyszukiwania.' : 'Nie śledzimy jeszcze żadnych przedmiotów – dodaj pierwszy powyżej.', '⌕'));
      return;
    }
    const shown = rows.slice(0, ITEMS_DOM_CAP);
    const cards = shown.map((it) => {
      const sw = h('input', {
        type: 'checkbox', checked: !!it.enabled, disabled: !state.itemsFromApi,
        onchange: (e) => toggleItem(it.market_hash_name, e.target.checked, e.target),
      });
      return accent(h('div', { class: 'icard' + (it.enabled ? '' : ' off') },
        h('div', { class: 'i-img' }, thumb(it, 'lg')),
        h('div', { class: 'i-name', text: it.market_hash_name, title: it.market_hash_name }),
        h('div', { class: 'f-tags' }, itemTags(it), it.auto ? h('span', { class: 'tag', text: 'auto', title: 'dodany automatycznie (include_patterns)' }) : null),
        h('div', { class: 'i-prices' },
          h('div', null, h('div', { class: 'small muted', text: 'nasz max' }), h('div', { class: 'i-max', text: fmtC(it.price_empire) })),
          h('div', { class: 'num' }, h('div', { class: 'small muted', text: 'CSFloat' }), h('div', { text: fmtUsd(it.price_float_usd) }))),
        h('div', { class: 'i-foot' },
          h('span', { title: it.updated_at ? 'cena z ' + it.updated_at : 'brak ceny' }, ageSpan(itemAgeBase(it), PRICE_STALE_S, 'pill pill-muted')),
          h('label', { class: 'switch-label', title: it.enabled ? 'Wyłącz' : 'Włącz' },
            h('span', { class: 'switch' }, sw, h('span', { class: 'slider' })), it.enabled ? 'wł.' : 'wył.'))), it, 'top');
    });
    if (rows.length > shown.length) cards.push(emptyState(`… i ${fmtPl(rows.length - shown.length, 0)} więcej – zawęź wyszukiwanie.`, '⋯'));
    grid.replaceChildren(...cards);
  }

  function itemsMsg(text, ok) {
    const m = $('items-msg');
    m.className = 'small ' + (ok ? 'ok' : 'err');
    m.textContent = text;
    if (ok) setTimeout(() => { if (m.textContent === text) m.textContent = ''; }, 4000);
  }
  async function itemsPost(body) {
    const res = await api.post('/api/items', body);
    if (res && Array.isArray(res.items)) setSection('items', res);
    return res;
  }
  async function trackNames(names, btn) {
    names = names.map((n) => String(n).trim()).filter(Boolean);
    if (!names.length) return false;
    if (btn) btn.disabled = true;
    try {
      await itemsPost({ add: names });
      itemsMsg(`Dodano: ${names.join(', ')}`, true);
      return true;
    } catch (e) {
      itemsMsg('Błąd dodawania: ' + e.message, false);
      if (state.tab !== 'items') window.alert('Błąd dodawania:\n' + e.message);
      return false;
    } finally { if (btn) btn.disabled = false; }
  }
  async function toggleItem(name, enable, input) {
    input.disabled = true;
    try {
      await itemsPost(enable ? { enable: [name] } : { disable: [name] });
      itemsMsg(`${enable ? 'Włączono' : 'Wyłączono'}: ${name}`, true);
    } catch (e) {
      itemsMsg('Błąd: ' + e.message, false);
      input.checked = !enable;
      input.disabled = false;
    }
  }
  function setupItems() {
    let t = null;
    $('items-search').addEventListener('input', (e) => {
      clearTimeout(t);
      t = setTimeout(() => { state.itemsSearch = e.target.value.trim().toLowerCase(); mark('items'); }, 150);
    });
    $('items-filter').addEventListener('change', (e) => { state.itemsFilter = e.target.value; mark('items'); });
    $('items-sort').addEventListener('change', (e) => {
      const [k, d] = e.target.value.split(':');
      state.itemsSort = { key: k, dir: +d };
      mark('items');
    });
    const add = async () => {
      const v = $('items-add').value.trim();
      if (!v) return;
      if (trackedNames().has(v)) { itemsMsg('Już śledzony: ' + v, false); return; }
      if (await trackNames([v], $('items-add-btn'))) $('items-add').value = '';
    };
    $('items-add-btn').addEventListener('click', add);
    $('items-add').addEventListener('keydown', (e) => { if (e.key === 'Enter') add(); });
  }

  let _dlSig = '';
  function refreshDatalists() {
    const tracked = trackedNames();
    const names = feedNames();
    const untracked = names.filter((n) => !tracked.has(n)).slice(0, 500);
    const all = [...new Set([...tracked, ...names])];
    const sig = untracked.length + ':' + all.length + ':' + state.itemsVersion + ':' + (names[0] || '');
    if (sig === _dlSig) return;
    _dlSig = sig;
    $('dl-untracked').replaceChildren(...untracked.map((n) => h('option', { value: n })));
    $('dl-names').replaceChildren(...all.slice(0, 3000).map((n) => h('option', { value: n })));
  }

  // ===========================================================================
  // Settings drawer
  // ===========================================================================
  const SETTING_FIELDS = {
    bidding_paused: { type: 'pause', group: 'bid' },
    max_bid: { type: 'num', group: 'bid', label: 'Maksymalny bid', help: 'Górny limit pojedynczego bidu (monety C). Puste = bez limitu.', nullable: true, min: 0, step: '0.01' },
    bo_cap_factor: { type: 'num', group: 'price', label: 'Mnożnik limitu buy order', help: 'Dla przedmiotów od $1 wycena = średnia (najtańszy listing + buy order), ale nie więcej niż buy order × ten mnożnik (1,10 = +10%). Chroni przed rzadkim/pompowanym rynkiem. Zakres 1,00–2,00.', min: 1.0, max: 2.0, step: '0.01' },
    max_price_jump: { type: 'num', group: 'price', label: 'Maks. skok ceny', help: 'Ochrona przed pompowaniem: jeśli nowa wycena jest o więcej niż tyle wyższa od poprzedniej (0,25 = +25%), to odświeżenie bierze sam buy order. Spadki przechodzą od razu. Zakres 0,05–2,00.', min: 0.05, max: 2.0, step: '0.01' },
    auto_track: { type: 'bool', group: 'track', label: 'Auto-śledzenie', help: 'Nowe przedmioty pasujące do wzorców „śledź” są dodawane automatycznie.' },
    max_tracked: { type: 'num', group: 'track', label: 'Limit śledzonych', help: 'Maks. liczba śledzonych przedmiotów (przepustowość wyceny).', min: 1, step: '1', int: true },
    include_patterns: { type: 'list', group: 'track', label: 'Śledź automatycznie (include)', patterns: true },
    exclude_patterns: { type: 'list', group: 'track', label: 'Nigdy nie licytuj (exclude)', patterns: true },
    blacklist: { type: 'list', group: 'track', label: 'Czarna lista (dokładne nazwy)', patterns: false },
    buynow_enabled: { type: 'bool', group: 'buynow', label: 'Zakupy kup-teraz', help: 'Zezwól botowi na zakupy ofert buy-now.' },
  };
  const SETTING_GROUPS = [['bid', 'Licytowanie'], ['price', 'Wycena'], ['track', 'Co śledzimy'], ['buynow', 'Buy-now']];

  const settingsEls = {};

  function onSettings(data) {
    const prev = state.settings;
    state.settings = data || {};
    mark('topbar');
    if (!state.settingsDirty || !state.draft) {
      state.draft = clone(state.settings);
      buildSettingsForm();
    } else {
      if (JSON.stringify(prev) !== JSON.stringify(data)) setSettingsMsg('Ustawienia zmieniono na serwerze – Twoje niezapisane zmiany są zachowane.', 'warn');
      updateSettingsDirty();
    }
  }
  function applySavedSettings(res) {
    state.settings = res;
    if (!state.settingsDirty) state.draft = clone(res);
    buildSettingsForm();
    mark('topbar');
  }

  function valuesEqual(a, b) {
    if (isNum(a) && isNum(b)) return Math.abs(a - b) < 1e-9;
    return JSON.stringify(a) === JSON.stringify(b);
  }
  function changedFields() {
    const out = {};
    if (!state.draft || !state.settings) return out;
    for (const k of Object.keys(SETTING_FIELDS)) {
      if (!(k in state.settings)) continue;
      if (!valuesEqual(state.draft[k], state.settings[k])) out[k] = state.draft[k];
    }
    return out;
  }
  function setSettingsMsg(text, kind) {
    const el = $('settings-msg');
    el.className = 'small ' + (kind || '');
    el.textContent = text || '';
  }
  function validationError() {
    const d = state.draft;
    if (!d || !state.settings) return null;
    for (const [k, f] of Object.entries(SETTING_FIELDS)) {
      if (f.type !== 'num' || !(k in state.settings)) continue;
      const v = d[k];
      if (v == null) { if (f.nullable) continue; return `${f.label}: wymagana wartość`; }
      if (!isNum(v)) return `${f.label}: niepoprawna liczba`;
      if (f.min != null && v < f.min) return `${f.label}: minimum ${fmtPl(f.min, f.int ? 0 : 2)}`;
      if (f.max != null && v > f.max) return `${f.label}: maksimum ${fmtPl(f.max, 2)}`;
      if (f.int && !Number.isInteger(v)) return `${f.label}: liczba całkowita`;
    }
    return null;
  }
  let validationShown = false;
  function updateSettingsDirty() {
    const ch = changedFields();
    state.settingsDirty = Object.keys(ch).length > 0;
    for (const [k, el] of Object.entries(settingsEls)) el.classList.toggle('changed', k in ch);
    const err = validationError();
    $('settings-save').disabled = !state.settingsDirty || !!err;
    $('settings-reset').disabled = !state.settingsDirty;
    $('tb-gear').classList.toggle('has-changes', state.settingsDirty);
    if (err) { setSettingsMsg(err, 'err'); validationShown = true; }
    else if (validationShown) { setSettingsMsg(state.settingsDirty ? 'Niezapisane zmiany' : '', 'warn'); validationShown = false; }
    else if (state.settingsDirty && !$('settings-msg').textContent) setSettingsMsg('Niezapisane zmiany', 'warn');
    else if (!state.settingsDirty && $('settings-msg').textContent === 'Niezapisane zmiany') setSettingsMsg('');
  }

  function settingRow(k, f, control) {
    const row = h('div', { class: 's-row' },
      h('div', null, h('div', { class: 's-label', text: f.label }), f.help ? h('div', { class: 's-help', text: f.help }) : null),
      control);
    settingsEls[k] = row;
    return row;
  }

  function buildSettingsForm() {
    const root = $('settings-form');
    for (const k of Object.keys(settingsEls)) delete settingsEls[k];
    const s = state.settings || {};
    const d = state.draft || {};
    const groups = [];
    for (const [gid, gTitle] of SETTING_GROUPS) {
      const kids = [];
      for (const [k, f] of Object.entries(SETTING_FIELDS)) {
        if (f.group !== gid || !(k in s)) continue;
        if (f.type === 'pause') {
          const stateTxt = h('div', { class: 's-state' });
          const sub = h('div', { class: 's-help' });
          const paint = () => {
            stateTxt.textContent = d.bidding_paused ? 'Licytowanie WSTRZYMANE' : 'Licytowanie AKTYWNE';
            stateTxt.className = 's-state ' + (d.bidding_paused ? 'err' : 'ok');
            sub.textContent = d.bidding_paused ? 'Bot nie składa nowych bidów.' : 'Bot licytuje aukcje zgodnie z wyceną.';
          };
          const inp = h('input', {
            type: 'checkbox', checked: !d.bidding_paused,
            onchange: (e) => { d.bidding_paused = !e.target.checked; paint(); updateSettingsDirty(); },
          });
          paint();
          const row = h('div', { class: 's-pause s-row' }, h('span', { class: 'switch big' }, inp, h('span', { class: 'slider' })), h('div', null, stateTxt, sub));
          settingsEls[k] = row;
          kids.push(row);
        } else if (f.type === 'bool') {
          const inp = h('input', { type: 'checkbox', checked: !!d[k], onchange: (e) => { d[k] = e.target.checked; updateSettingsDirty(); } });
          kids.push(settingRow(k, f, h('span', { class: 'switch' }, inp, h('span', { class: 'slider' }))));
        } else if (f.type === 'num') {
          const inp = h('input', {
            type: 'number', step: f.step, min: f.min, max: f.max,
            value: d[k] == null ? '' : String(d[k]),
            placeholder: f.nullable ? 'bez limitu' : '',
            oninput: (e) => {
              const raw = e.target.value.trim().replace(',', '.');
              d[k] = raw === '' ? (f.nullable ? null : NaN) : Number(raw);
              updateSettingsDirty();
            },
          });
          kids.push(settingRow(k, f, inp));
        } else if (f.type === 'list') {
          const box = h('div', { class: 's-list' }, h('div', { class: 's-label', text: f.label }), chipEditor(k, f));
          settingsEls[k] = box;
          kids.push(box);
        }
      }
      if (kids.length) groups.push(h('section', { class: 's-group' }, h('h3', { text: gTitle }), kids));
    }
    if (!groups.length) groups.push(emptyState('Ustawienia jeszcze się nie wczytały.', '⚙'));
    const cfg = h('details', { class: 's-group' }, h('summary', { text: 'Konfiguracja (tylko odczyt)' }), h('div', { id: 'config-tree', class: 'tree' }));
    root.replaceChildren(...groups, cfg);
    renderConfig();
    updateSettingsDirty();
    refreshPatternCounts();
  }

  /** Chip editor for list fields (patterns / blacklist). Mutates state.draft[key]. */
  function chipEditor(key, f) {
    const d = state.draft;
    if (!Array.isArray(d[key])) d[key] = [];
    const chipsBox = h('div', { class: 'chips' });
    const input = h('input', {
      type: 'text', list: 'dl-names',
      placeholder: f.patterns ? 'np. "* Case" albo "type:Knife"' : 'dokładna nazwa przedmiotu',
    });
    const addVal = (v) => {
      v = String(v || '').trim();
      if (!v) return;
      if (!d[key].includes(v)) d[key] = [...d[key], v];
      renderChips(); updateSettingsDirty();
    };
    function renderChips() {
      const list = d[key];
      if (!list.length) { chipsBox.replaceChildren(h('span', { class: 'faint small', text: '(pusta lista)' })); return; }
      chipsBox.replaceChildren(...list.map((v) => h('span', { class: 'chip', title: v },
        h('span', { class: 'mono', text: v }),
        f.patterns ? h('span', { class: 'cnt', dataset: { pattern: v } }) : null,
        h('span', {
          class: 'x', text: '×', title: 'Usuń',
          onclick: () => { d[key] = d[key].filter((x) => x !== v); renderChips(); updateSettingsDirty(); },
        }))));
      refreshPatternCounts();
    }
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); addVal(input.value); input.value = ''; } });
    renderChips();
    return h('div', { class: 'chip-editor' },
      chipsBox,
      h('div', { class: 'add-row' }, input, h('button', { type: 'button', text: 'Dodaj', onclick: () => { addVal(input.value); input.value = ''; } })),
      f.patterns ? h('div', { class: 'presets' },
        h('span', { class: 'hint', text: 'Szybko:' }),
        PATTERN_PRESETS.map(([label, pat]) => h('button', { type: 'button', class: 'small', text: label, title: pat, onclick: () => addVal(pat) }))) : null,
      f.patterns ? h('div', { class: 'hint', text: 'Glob po nazwie lub category:/type:/sub_type:/rarity: + glob (wielkość liter bez znaczenia). (N) = ile przedmiotów z ostatniego feedu i listy śledzonych pasuje.' }) : null);
  }

  function previewRecords() {
    const byName = new Map();
    for (const k of state.feedOrder) {
      const r = state.feedRows.get(k);
      if (r && r.market_name && !byName.has(r.market_name)) {
        byName.set(r.market_name, { market_name: r.market_name, category: r.category, type: r.type, sub_type: r.sub_type, rarity: r.rarity });
      }
    }
    for (const n of trackedNames()) if (!byName.has(n)) byName.set(n, { market_name: n });
    return [...byName.values()];
  }
  function refreshPatternCounts() {
    if (!state.drawerOpen) return;
    const spans = document.querySelectorAll('.cnt[data-pattern]');
    if (!spans.length) return;
    const recs = previewRecords();
    for (const sp of spans) {
      const rule = sp.dataset.pattern;
      const matches = recs.filter((r) => ruleMatches(rule, r)).map((r) => r.market_name);
      sp.textContent = `(${matches.length})`;
      sp.parentElement.classList.toggle('zero', matches.length === 0);
      sp.parentElement.title = matches.length
        ? `${rule}\nPasuje m.in.:\n` + matches.slice(0, 12).join('\n') + (matches.length > 12 ? `\n… +${matches.length - 12}` : '')
        : `${rule}\nBrak dopasowań w ostatnim feedzie / śledzonych`;
    }
  }

  async function saveSettings() {
    const ch = changedFields();
    if (!Object.keys(ch).length) return;
    const err = validationError();
    if (err) { setSettingsMsg(err, 'err'); return; }
    const cur = state.settings;
    const warnings = [];
    if ('bidding_paused' in ch && cur.bidding_paused === true && ch.bidding_paused === false) warnings.push('• WZNOWIENIE licytowania (zdjęcie pauzy).');
    if ('max_bid' in ch) {
      const o = cur.max_bid, n = ch.max_bid;
      if ((o != null && n == null) || (o != null && n != null && n > o)) {
        warnings.push(`• PODNIESIENIE max bid: ${o == null ? 'brak' : fmtC(o)} → ${n == null ? 'BEZ LIMITU' : fmtC(n)}.`);
      }
    }
    if (warnings.length && !window.confirm('Potwierdź zmiany:\n\n' + warnings.join('\n') + '\n\nKontynuować?')) return;
    $('settings-save').disabled = true;
    setSettingsMsg('Zapisywanie…', 'muted');
    try {
      const res = await api.post('/api/settings', ch);
      state.settingsDirty = false;
      applySavedSettings(res || { ...cur, ...ch });
      setSettingsMsg('✓ Zapisano: ' + Object.keys(ch).join(', '), 'ok');
    } catch (e) {
      setSettingsMsg('Błąd zapisu: ' + e.message, 'err');
      updateSettingsDirty();
    }
  }

  function openDrawer(open) {
    state.drawerOpen = open;
    $('drawer').classList.toggle('hidden', !open);
    $('drawer-backdrop').classList.toggle('hidden', !open);
    if (open) refreshPatternCounts();
  }
  function setupDrawer() {
    $('tb-gear').addEventListener('click', () => openDrawer(!state.drawerOpen));
    $('drawer-close').addEventListener('click', () => openDrawer(false));
    $('drawer-backdrop').addEventListener('click', () => openDrawer(false));
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && state.drawerOpen) openDrawer(false); });
    $('settings-save').addEventListener('click', saveSettings);
    $('settings-reset').addEventListener('click', () => {
      state.draft = clone(state.settings); state.settingsDirty = false; buildSettingsForm(); setSettingsMsg('');
    });
    $('tb-pause').addEventListener('click', quickPause);
  }

  // ---- config tree ----
  function renderConfig() {
    const root = $('config-tree');
    if (!root) return;
    if (state.config == null) { root.replaceChildren(h('span', { class: 'faint', text: 'brak' })); return; }
    root.replaceChildren(treeNode('config', state.config, true));
  }
  function leafValue(v) {
    if (v === null) return h('span', { class: 'v-null', text: 'null' });
    if (typeof v === 'number') return h('span', { class: 'v-num', text: String(v) });
    if (typeof v === 'boolean') return h('span', { class: 'v-bool', text: String(v) });
    return h('span', { class: 'v-str', text: JSON.stringify(String(v)) });
  }
  function treeNode(key, v, open) {
    if (v !== null && typeof v === 'object') {
      const entries = Array.isArray(v) ? v.map((x, i) => [String(i), x]) : Object.entries(v);
      return h('details', { open: open || false }, h('summary', { text: `${key} ${Array.isArray(v) ? `[${entries.length}]` : `{${entries.length}}`}` }),
        entries.map(([k, x]) => treeNode(k, x, false)));
    }
    return h('div', { class: 'leaf' }, h('span', { class: 'k', text: key + ': ' }), leafValue(v));
  }

  // ===========================================================================
  // Market statistics tab (GET /api/stats?hours=N)
  // ===========================================================================
  const STATS_PRESETS = [[1, '1 h'], [6, '6 h'], [24, '24 h'], [168, '7 dni'], [720, '30 dni']];
  const STATS_MIN_INTERVAL_S = 60;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const stats = { data: null, hours: 24, loadedAt: 0, loadedHours: null, loading: false, error: null };

  /** SVG element helper (attributes only; text via textContent). */
  function sv(tag, attrs, ...kids) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, String(v));
    for (const c of kids.flat(Infinity)) {
      if (c == null || c === false) continue;
      el.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  function svTitle(text) { const t = sv('title'); t.textContent = text; return t; }
  function svText(attrs, text) { const t = sv('text', attrs); t.textContent = text; return t; }
  function truncate(s, n) { s = String(s == null ? '' : s); return s.length > n ? s.slice(0, n - 1) + '…' : s; }

  async function loadStats(force) {
    if (stats.loading) return;
    const fresh = stats.loadedHours === stats.hours && nowS() - stats.loadedAt < STATS_MIN_INTERVAL_S;
    if (!force && fresh) return;
    stats.loading = true;
    stats.error = null;
    renderStatsStatus();
    try {
      stats.data = await api.get('/api/stats?hours=' + encodeURIComponent(stats.hours));
      stats.loadedHours = stats.hours;
      stats.loadedAt = nowS();
      if (stats.data && Array.isArray(stats.data.top_names)) stats.data.top_names.forEach(rememberMeta);
    } catch (e) {
      stats.error = e.message;
    } finally {
      stats.loading = false;
      mark('mstats');
    }
  }

  function renderStatsStatus() {
    const el = $('st-status');
    if (!el) return;
    if (stats.loading) { el.className = 'small muted'; el.textContent = 'Wczytywanie…'; return; }
    if (stats.error) { el.className = 'small err'; el.textContent = 'Błąd: ' + stats.error; return; }
    const d = stats.data;
    el.className = 'small muted';
    el.replaceChildren(d && d.generated_at ? h('span', null, 'dane z ', relSpan(toEpoch(d.generated_at))) : '');
  }

  function setupStats() {
    const seg = $('st-presets');
    for (const [hrs, label] of STATS_PRESETS) {
      seg.append(h('button', {
        type: 'button', text: label, dataset: { hours: String(hrs) },
        onclick: () => { stats.hours = hrs; store('dash.statsHours', String(hrs)); paintPresets(); loadStats(true); },
      }));
    }
    const saved = +store('dash.statsHours');
    if (STATS_PRESETS.some(([x]) => x === saved)) stats.hours = saved;
    paintPresets();
    $('st-refresh').addEventListener('click', () => loadStats(true));
    let t = null;
    window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(() => { if (state.tab === 'stats') mark('mstats'); }, 200); });
  }
  function paintPresets() {
    for (const b of $('st-presets').children) b.classList.toggle('active', +b.dataset.hours === stats.hours);
  }

  function pctText(v) { return isNum(v) ? fmtPct(v * 100, 1) : '—'; }

  function renderStats() {
    renderStatsStatus();
    const d = stats.data;
    const boxes = ['st-tiles', 'st-timeline', 'st-cat', 'st-rarity', 'st-reasons', 'st-prices', 'st-top', 'st-opps'];
    if (!d) {
      const msg = stats.error
        ? (/HTTP 404/.test(stats.error) ? 'Backend nie udostępnia jeszcze /api/stats.' : 'Nie udało się wczytać statystyk: ' + stats.error)
        : 'Wczytywanie statystyk…';
      $('st-tiles').replaceChildren(emptyState(msg, stats.error ? '!' : '⌛'));
      for (const id of boxes.slice(1)) $(id).replaceChildren();
      return;
    }
    const t = d.totals || {};
    const ff = (v, dec) => (isNum(v) ? fmtPl(v, dec == null ? 0 : dec) : '—');
    $('st-tiles').replaceChildren(
      tile('Wystawienia', ff(t.listings), `aukcje ${ff(t.auctions)} · kup-teraz ${ff(t.buynow)}`, 't-blue'),
      tile('Unikalne przedmioty', ff(t.unique_names), `śledzimy ${pctText(t.tracked_share)} wystawień`),
      tile('Nasze bidy', ff(t.our_bids), 'w wybranym okresie', 't-green'),
      tile('Aukcje z bidami', pctText(t.auctions_with_bids_share), `śr. ${ff(t.avg_bids_per_auction, 1)} bidów / aukcję`),
      tile('Finał vs start', isNum(t.avg_final_over_start) ? '×' + fmtPl(t.avg_final_over_start, 2) : '—',
        isNum(t.avg_final_over_start) ? `aukcje kończą się śr. ${t.avg_final_over_start >= 1 ? '+' : ''}${fmtPl((t.avg_final_over_start - 1) * 100, 1)}% nad wartością` : 'brak zakończonych aukcji z bidami', 't-purple'),
      tile('Śr. skuteczność dostaw', pctText(t.avg_seller_delivery), 'sprzedawców w okresie'),
    );
    const sparse = !t.listings;

    renderTimeline($('st-timeline'), d.by_hour || [], sparse, d.bucket);
    hbarChart($('st-cat'), (d.by_category || []).map((r) => ({ label: r.category || '(brak)', value: r.count, extra: isNum(r.avg_value) ? 'śr. ' + fmtC(r.avg_value) : '' })), 'Brak danych o kategoriach.');
    hbarChart($('st-rarity'), (d.by_rarity || []).map((r) => ({ label: r.rarity || '(brak)', value: r.count, extra: isNum(r.avg_value) ? 'śr. ' + fmtC(r.avg_value) : '' })), 'Brak danych o rzadkości.');
    hbarChart($('st-reasons'), (d.reasons || []).map((r) => ({ label: reasonLabel(r.reason), value: r.count, title: r.reason })), 'Bot nie podjął jeszcze decyzji w tym okresie.');
    hbarChart($('st-prices'), (d.price_buckets || []).map((r) => ({ label: r.label, value: r.count })), 'Brak danych o cenach.', { keepOrder: true });
    renderTopNames(d.top_names || []);
    renderOpportunities(d.opportunities || []);
  }

  function renderTimeline(box, rows, sparse, bucket) {
    if (!rows.length || rows.every((r) => !r.count && !r.auctions)) {
      box.replaceChildren(emptyState(sparse ? 'Jeszcze nie zebraliśmy danych – wykres pojawi się po pierwszych wystawieniach.' : 'Brak danych w tym okresie.', '▁▃▅'));
      return;
    }
    const W = Math.max(400, box.clientWidth || 900), H = 230;
    const padL = 44, padR = 10, padT = 12, padB = 30;
    const iw = W - padL - padR, ih = H - padT - padB;
    const maxV = Math.max(1, ...rows.map((r) => Math.max(r.count || 0, r.auctions || 0)));
    const step = niceStep(maxV / 4);
    const top = Math.ceil(maxV / step) * step;
    const y = (v) => padT + ih - (v / top) * ih;
    const bw = iw / rows.length;
    const svg = sv('svg', { class: 'chart', width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img' });
    for (let v = 0; v <= top + 1e-9; v += step) {
      svg.append(sv('line', { class: 'ch-grid', x1: padL, x2: W - padR, y1: y(v), y2: y(v) }));
      svg.append(svText({ class: 'ch-axis', x: padL - 6, y: y(v) + 4, 'text-anchor': 'end' }, fmtPl(v, 0)));
    }
    const daily = bucket === 'day';
    const span = rows.length > 1 ? (rows[rows.length - 1].hour - rows[0].hour) : 3600;
    const multiDay = daily || span > 36 * 3600;
    const labelEvery = Math.max(1, Math.ceil(rows.length / 12));
    rows.forEach((r, i) => {
      const x0 = padL + i * bw;
      const gap = bw > 6 ? Math.min(4, bw * 0.15) : 0;
      const inner = bw - gap;
      const half = inner / 2;
      const c = r.count || 0, a = r.auctions || 0;
      const d = new Date(r.hour * 1000);
      const when = daily ? `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}` : multiDay ? `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)} ${pad2(d.getHours())}:00` : `${pad2(d.getHours())}:00`;
      const g = sv('g', null, svTitle(`${daily ? d.toLocaleDateString('pl-PL') + ' (cały dzień)' : fmtDateTime(r.hour) + ' (godzina)'}\nwszystkie wystawienia: ${fmtPl(c, 0)}\naukcje: ${fmtPl(a, 0)}`));
      g.append(sv('rect', { class: 'ch-hit', x: x0, y: padT, width: bw, height: ih }));
      g.append(sv('rect', { class: 'ch-a', x: x0 + gap / 2, y: y(c), width: Math.max(1, half), height: Math.max(0, padT + ih - y(c)), rx: half > 4 ? 2 : 0 }));
      g.append(sv('rect', { class: 'ch-b', x: x0 + gap / 2 + half, y: y(a), width: Math.max(1, half), height: Math.max(0, padT + ih - y(a)), rx: half > 4 ? 2 : 0 }));
      svg.append(g);
      if (i % labelEvery === 0) {
        svg.append(svText({ class: 'ch-axis', x: x0 + bw / 2, y: H - 10, 'text-anchor': 'middle' }, !daily && multiDay && d.getHours() === 0 ? `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}` : when));
      }
    });
    svg.append(sv('line', { class: 'ch-base', x1: padL, x2: W - padR, y1: padT + ih, y2: padT + ih }));
    const legend = h('div', { class: 'ch-legend' },
      h('span', { class: 'faint', text: daily ? 'słupek = 1 dzień' : 'słupek = 1 godzina' }),
      h('span', null, h('i', { class: 'lg lg-a' }), 'wszystkie wystawienia'),
      h('span', null, h('i', { class: 'lg lg-b' }), 'aukcje'));
    box.replaceChildren(legend, svg);
  }

  function niceStep(raw) {
    if (raw <= 1) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    const n = raw / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
  }

  /** Horizontal bar chart: rows [{label, value, extra?, title?}] */
  function hbarChart(box, rows, emptyText, opts) {
    rows = rows.filter((r) => isNum(r.value));
    if (!(opts && opts.keepOrder)) rows.sort((a, b) => b.value - a.value);
    rows = rows.slice(0, 15);
    if (!rows.length || rows.every((r) => !r.value)) { box.replaceChildren(emptyState(emptyText, '▭')); return; }
    const W = Math.max(320, box.clientWidth || 500);
    const rowH = 26, labelW = Math.min(190, W * 0.38), valW = 150;
    const H = rows.length * rowH + 4;
    const bw = Math.max(40, W - labelW - valW - 12);
    const maxV = Math.max(1, ...rows.map((r) => r.value));
    const total = rows.reduce((s, r) => s + r.value, 0);
    const svg = sv('svg', { class: 'chart', width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img' });
    rows.forEach((r, i) => {
      const yy = i * rowH + 2;
      const w = Math.max(r.value > 0 ? 2 : 0, (r.value / maxV) * bw);
      const share = total ? ` (${fmtPl((r.value / total) * 100, 1)}%)` : '';
      const g = sv('g', null, svTitle(`${r.label}${r.title && r.title !== r.label ? ' [' + r.title + ']' : ''}\n${fmtPl(r.value, 0)}${share}${r.extra ? '\n' + r.extra : ''}`));
      g.append(sv('rect', { class: 'ch-hit', x: 0, y: yy, width: W, height: rowH - 2 }));
      g.append(svText({ class: 'ch-label', x: labelW - 8, y: yy + rowH / 2 + 3, 'text-anchor': 'end' }, truncate(r.label, Math.floor(labelW / 7))));
      g.append(sv('rect', { class: 'ch-track', x: labelW, y: yy + 5, width: bw, height: rowH - 12, rx: 3 }));
      g.append(sv('rect', { class: 'ch-a', x: labelW, y: yy + 5, width: w, height: rowH - 12, rx: 3 }));
      g.append(svText({ class: 'ch-val', x: labelW + bw + 8, y: yy + rowH / 2 + 3 }, fmtPl(r.value, 0) + (r.extra ? '  · ' + r.extra : share)));
      svg.append(g);
    });
    box.replaceChildren(svg);
  }

  function renderTopNames(rows) {
    const body = $('st-top');
    if (!rows.length) { body.replaceChildren(emptyRow(9, 'Jeszcze nic nie zebraliśmy – lista pojawi się wraz z pierwszymi wystawieniami.')); return; }
    const tracked = trackedNames();
    body.replaceChildren(...rows.map((r, i) => {
      const isTracked = r.tracked || tracked.has(r.market_name);
      return h('tr', null,
        h('td', { class: 'num faint', text: String(i + 1) }),
        h('td', null, thumb(r, 'sm')),
        h('td', { class: 'name' },
          h('div', { class: 'n-line', text: r.market_name || '', title: r.market_name || '' }),
          h('div', null, isTracked ? h('span', { class: 'tag ok', text: '● śledzone' }) : h('span', { class: 'tag faint', text: '○ nieśledzone' }), ' ', itemTags(r))),
        h('td', { class: 'num', text: fmtPl(r.count, 0) }),
        h('td', { class: 'num', text: fmtPl(r.auctions, 0) }),
        h('td', { class: 'num', text: fmtC(r.avg_value) }),
        h('td', { class: 'num muted', text: `${fmtPl(r.min_value)} – ${fmtPl(r.max_value)}` }),
        h('td', { class: 'num', text: fmtC(r.avg_final_bid) }),
        h('td', null, isTracked ? null : trackButton(r.market_name)));
    }));
  }

  function trackButton(name) {
    if (!name) return null;
    return h('button', {
      class: 'small', type: 'button', text: '+ Śledź', title: 'Dodaj do śledzonych (wycena)',
      onclick: async (e) => {
        const btn = e.currentTarget;
        if (await trackNames([name], btn)) { btn.replaceWith(h('span', { class: 'small ok', text: '✓ dodano' })); }
      },
    });
  }

  function renderOpportunities(rows) {
    const box = $('st-opps');
    const tracked = trackedNames();
    if (!rows.length) { box.replaceChildren(emptyState('Brak kandydatów – albo śledzimy już wszystko popularne, albo danych jest jeszcze za mało.', '✓')); return; }
    box.replaceChildren(...rows.map((r) => miniItem(r,
      [h('span', { text: `${fmtPl(r.auctions, 0)} aukcji` }), h('span', { text: 'śr. ' + fmtC(r.avg_value) }),
        isNum(r.avg_final_bid) ? h('span', { text: 'finał ' + fmtC(r.avg_final_bid) }) : null],
      tracked.has(r.market_name) ? h('span', { class: 'small ok', text: '✓ śledzone' }) : trackButton(r.market_name))));
  }

  // ===========================================================================
  // Bot control (POST /api/control)
  // ===========================================================================
  const CONTROL_ACTIONS = {
    stop: {
      label: 'Zatrzymaj (bezpiecznie)',
      confirm: 'ZATRZYMAĆ BOTA (bezpiecznie)?\n\n' +
        '• Bot przestaje kupować (bidy i kup-teraz).\n' +
        '• Nadal akceptuje / zgłasza spory otwartych transakcji, aż wszystkie zostaną rozliczone – potem kończy działanie.\n\n' +
        'Uwaga: stare transakcje w sporze mogą trzymać bota w tym stanie długo. Aby wyjść od razu, użyj „Zakończ teraz”.',
    },
    restart: {
      label: 'Restart',
      confirm: 'ZRESTARTOWAĆ BOTA?\n\n' +
        '• Bidder zostaje zatrzymany, a proces bota uruchomiony ponownie.\n' +
        '• Przerwa ok. 30–60 s – w tym czasie panel pokaże „bot nie odpowiada”.\n' +
        '• Otwarte transakcje zostaną ponownie podjęte po restarcie.',
    },
    quit: {
      label: 'Zakończ teraz',
      confirm: '⚠ ZAKOŃCZYĆ BOTA NATYCHMIAST?\n\n' +
        '• Proces kończy się od razu, BEZ rozliczania otwartych transakcji.\n' +
        '• Otwarte transakcje (wysłane oferty, okna sporu) NIE są pilnowane, dopóki bot nie zostanie ponownie uruchomiony – możesz stracić przedmioty lub monety.\n\n' +
        'Na pewno zakończyć teraz?',
    },
  };

  let toastTimer = null;
  function toast(text, kind) {
    const el = $('toast');
    el.className = 'toast ' + (kind || '');
    el.textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), kind === 'err' ? 10000 : 5000);
  }

  function openBotMenu(open) {
    $('bot-dd').classList.toggle('hidden', !open);
    $('bot-btn').setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  async function botControl(action, btn) {
    const a = CONTROL_ACTIONS[action];
    if (!a) return;
    openBotMenu(false);
    if (!window.confirm(a.confirm)) return;
    const buttons = $('bot-dd').querySelectorAll('button');
    buttons.forEach((b) => { b.disabled = true; });
    try {
      const res = await api.post('/api/control', { action });
      if (res && res.ok === false) throw new Error(res.error || JSON.stringify(res));
      toast(`✓ Wysłano polecenie: ${a.label}`, 'ok');
    } catch (e) {
      toast(`Błąd polecenia „${a.label}”: ${e.message}`, 'err');
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
    }
  }

  function setupBotMenu() {
    $('bot-btn').addEventListener('click', (e) => { e.stopPropagation(); openBotMenu($('bot-dd').classList.contains('hidden')); });
    for (const b of $('bot-dd').querySelectorAll('button[data-action]')) {
      b.addEventListener('click', (e) => { e.stopPropagation(); botControl(b.dataset.action, b); });
    }
    document.addEventListener('click', (e) => { if (!e.target.closest('#bot-menu')) openBotMenu(false); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') openBotMenu(false); });
  }

  // ===========================================================================
  // Tabs & render loop
  // ===========================================================================
  function switchTab(tab) {
    if (!TABS.includes(tab)) tab = 'overview';
    state.tab = tab;
    store('dash.tab', tab);
    for (const b of $('tabs').children) b.classList.toggle('active', b.dataset.tab === tab);
    for (const sec of document.querySelectorAll('section.tab')) sec.classList.toggle('active', sec.dataset.tab === tab);
    renderTab(tab, true);
    if (tab === 'stats') loadStats(false);
  }

  /** Render the visible tab. force=true renders everything (used on tab switch). */
  function renderTab(tab, force) {
    const need = (n) => force || dirty.has(n);
    if (tab === 'overview') {
      if (need('fleet')) renderFleet();
      if (need('trades')) renderOvSent();
      if (need('auctions')) renderOvAuctions();
      if (need('feed')) renderOvRecent();
      if (need('stats') || need('purchases') || need('fleet')) renderTiles();
    } else if (tab === 'feed') {
      if (need('feed') && !(state.filters.pause && !force)) { renderFeed(); dirty.delete('feed'); }
      else if (dirty.has('feed')) renderFeedPending();
    } else if (tab === 'trades') {
      if (need('trades')) renderTrades();
      if (need('auctions')) renderAuctions();
    } else if (tab === 'items') {
      if (need('items')) renderItems();
    } else if (tab === 'purchases') {
      if (need('purchases')) renderPurchases();
    } else if (tab === 'stats') {
      if (need('mstats') || need('items')) renderStats();
    }
    // Everything else becomes stale for hidden tabs; they force-render on switch.
    const keepFeed = tab === 'feed' && state.filters.pause && dirty.has('feed');
    for (const n of [...dirty]) if (n !== 'topbar') dirty.delete(n);
    if (keepFeed) dirty.add('feed');
  }

  function frame() {
    if (dirty.has('topbar')) { renderTopbar(); dirty.delete('topbar'); }
    if (dirty.size) renderTab(state.tab, false);
    requestAnimationFrame(frame);
  }

  let tickN = 0;
  function tick() {
    const now = nowS();
    const scopes = [$('topbar'), $('tab-' + state.tab)];
    if (state.drawerOpen) scopes.push($('drawer'));
    for (const scope of scopes) {
      for (const el of scope.querySelectorAll('[data-until].cd')) updateCountdown(el, now);
      for (const el of scope.querySelectorAll('[data-since]')) updateAge(el, now);
      for (const el of scope.querySelectorAll('[data-rel]')) el.textContent = fmtRel(now - +el.dataset.rel);
    }
    const cd = $('tb-cooldown');
    if (cd.dataset.until && +cd.dataset.until < now) cd.classList.add('hidden');
    renderPhase();
    if (state.tab === 'feed') renderReasonCounters();
    if (state.wsStatus === 'closed') renderWsStatus();
    if (++tickN % 3 === 0) { refreshDatalists(); refreshPatternCounts(); }
    if (tickN % 60 === 0) mark('stats'); // day rollover
    if (state.tab === 'stats' && tickN % STATS_MIN_INTERVAL_S === 0) loadStats(false);
  }

  // ===========================================================================
  // Networking
  // ===========================================================================
  async function loadState() {
    const s = await api.get('/api/state');
    applySnapshot(s);
    try { setSection('items', await api.get('/api/items')); } catch (e) { console.warn('GET /api/items failed, falling back to prices', e); }
    showBanner('');
  }
  async function loadStateWithRetry() {
    let delay = 1000;
    for (;;) {
      try { await loadState(); return; } catch (e) {
        showBanner(`Nie można pobrać /api/state: ${e.message} – ponowna próba za ${Math.round(delay / 1000)} s`);
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 2, 30000);
      }
    }
  }
  function connectWs() {
    state.wsStatus = 'connecting'; renderWsStatus();
    const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws';
    let ws;
    try { ws = new WebSocket(url); } catch (e) { scheduleReconnect(); return; }
    state.ws = ws;
    ws.onopen = () => {
      state.wsStatus = 'open'; state.wsBackoff = 1000; renderWsStatus();
      if (state.wsEverOpened) loadState().catch((e) => showBanner('Ponowna synchronizacja nieudana: ' + e.message));
      state.wsEverOpened = true;
    };
    ws.onmessage = (e) => {
      try { handleMessage(JSON.parse(e.data)); } catch (err) { console.warn('bad ws message', err); }
    };
    ws.onclose = () => { if (state.ws === ws) scheduleReconnect(); };
    ws.onerror = () => { try { ws.close(); } catch (_) { /* ignore */ } };
  }
  function scheduleReconnect() {
    state.ws = null;
    state.wsStatus = 'closed';
    const delay = state.wsBackoff;
    state.wsRetryAt = Date.now() + delay;
    state.wsBackoff = Math.min(state.wsBackoff * 2, 30000);
    renderWsStatus();
    setTimeout(connectWs, delay);
  }

  // ===========================================================================
  // Mock mode
  // ===========================================================================
  const mock = (() => {
    // No icon hash is bundled; pass &icon=<steam economy icon hash> to test real images.
    const MOCK_ICON = PARAMS.get('icon') || null;
    const NAMES = [
      'Revolution Case', 'Dreams & Nightmares Case', 'Kilowatt Case', 'Recoil Case', 'Fracture Case',
      'Paris 2023 Legends Sticker Capsule', 'Copenhagen 2024 Challengers Capsule',
      'Sticker | Natus Vincere | Paris 2023', 'Sticker | Vitality (Holo) | Copenhagen 2024',
      'AK-47 | Redline (Field-Tested)', 'AWP | Asiimov (Battle-Scarred)', 'M4A1-S | Printstream (Minimal Wear)',
      'StatTrak™ AK-47 | Slate (Factory New)', 'StatTrak™ USP-S | Cortex (Field-Tested)',
      '★ Karambit | Doppler (Factory New)', '★ Sport Gloves | Vice (Field-Tested)', '★ Butterfly Knife | Fade (Factory New)',
      'Souvenir MP9 | Hot Rod (Factory New)', 'Glock-18 | Water Elemental (Minimal Wear)',
      'Desert Eagle | Printstream (Field-Tested)', 'P250 | Asiimov (Field-Tested)', 'Operation Breakout Weapon Case',
      'Snakebite Case', 'Gallery Case', 'Sticker | <script>alert(1)</script>',
    ];
    const RARITY_COLORS = {
      'Base Grade': 'b0c3d9', 'Mil-Spec Grade': '4b69ff', Restricted: '8847ff', Classified: 'd32ce6', Covert: 'eb4b4b',
      'High Grade': '4b69ff', Remarkable: '8847ff', Exotic: 'd32ce6', Extraordinary: 'eb4b4b',
    };
    const ACCS = ['main', 'alt_1', 'alt_2'];
    const rnd = (a, b) => a + Math.random() * (b - a);
    const pick = (arr) => arr[Math.floor(Math.random() * arr.length)];
    const t0 = nowS();
    let itemSeq = 1000;
    const metaCache = new Map();

    function meta(n) {
      if (metaCache.has(n)) return metaCache.get(n);
      let m;
      if (/Case$/.test(n)) m = { category: 'Container', type: 'Case', sub_type: null, rarity: 'Base Grade' };
      else if (/Capsule$/.test(n)) m = { category: 'Container', type: 'Capsule', sub_type: null, rarity: 'Base Grade' };
      else if (/^Sticker \|/.test(n)) m = { category: 'Sticker', type: 'Sticker', sub_type: null, rarity: pick(['High Grade', 'Remarkable', 'Exotic']) };
      else if (/Gloves/.test(n)) m = { category: 'Gloves', type: 'Gloves', sub_type: 'Sport Gloves', rarity: 'Extraordinary' };
      else if (/^★/.test(n)) m = { category: 'Knife', type: 'Knife', sub_type: n.replace(/^★ /, '').split(' |')[0], rarity: 'Covert' };
      else {
        const w = n.replace(/^(StatTrak™|Souvenir) /, '').split(' |')[0];
        m = {
          category: 'Weapon', type: /AWP/.test(w) ? 'Sniper Rifle' : /Glock|USP|P250|Desert/.test(w) ? 'Pistol' : 'Rifle',
          sub_type: w, rarity: pick(['Mil-Spec Grade', 'Restricted', 'Classified', 'Covert']),
        };
      }
      const wear = WEAR_RX.exec(n);
      m.name_color = RARITY_COLORS[m.rarity] || null;
      m.wear_name = wear ? wear[1] : null;
      m.icon_url = MOCK_ICON;
      metaCache.set(n, m);
      return m;
    }
    const img = (n) => { const m = meta(n); return { icon_url: m.icon_url, name_color: m.name_color, wear_name: m.wear_name }; };

    const settings = {
      bidding_paused: false, buynow_enabled: true, blacklist: ['AWP | Asiimov (Battle-Scarred)'],
      max_bid: 250, bo_cap_factor: 1.10, max_price_jump: 0.25,
      include_patterns: ['category:Container', 'Sticker | *', 'type:Knife'], exclude_patterns: ['Souvenir *'],
      auto_track: true, max_tracked: 400,
    };
    const items = NAMES.slice(0, 14).map((n, i) => ({
      id: i + 1, market_hash_name: n, enabled: i !== 3,
      price_empire: +rnd(2, 1400).toFixed(2), price_float_usd: Math.random() < 0.9 ? +rnd(1, 900).toFixed(2) : null,
      updated_at: new Date((t0 - rnd(30, 5000)) * 1000).toISOString(), age_s: 0, auto: i % 3 === 0, ...img(n),
    }));
    function itemsPayload() {
      const now = nowS();
      for (const it of items) it.age_s = it.updated_at ? now - toEpoch(it.updated_at) : null;
      const enabled = items.filter((i) => i.enabled).length;
      return { items: clone(items), est_cycle_min: enabled * 3.9, max_tracked: settings.max_tracked };
    }
    const priceOf = (n) => { const it = items.find((i) => i.market_hash_name === n); return it ? it.price_empire : null; };

    let phase = 'filling', stopping = false, halted = false;
    function fleet() {
      return {
        updated: nowS(), phase, stopping, active_account: 'main', steam_inventory_cooldown_s: Math.max(0, 95 - (nowS() - t0)),
        accounts: ACCS.map((id, i) => ({
          id, active: i === 0, bidder_alive: i === 0 ? true : i === 1 ? false : null,
          balance: i === 2 ? null : +rnd(100, 12500).toFixed(2),
          inventory_used: [412, 840, 1000][i], cap_stop: 950, cap_stopped: i === 2,
          snapshot_fresh: i !== 1,
          watch: i === 1 ? null : { active: i === 0, outstanding: i === 0 ? 3 : 0, done: i === 2, next_tick_in: rnd(5, 60) },
        })),
      };
    }
    const trade = (o) => ({ ...img(o.market_name), ...o });
    const trades = {
      main: [
        trade({ id: 1, status: 5, status_name: 'Sent', market_name: NAMES[9], value: 41.2, created_at: new Date().toISOString(), expires_at: t0 + 3 * 3600, dispute_window_at: t0 + 240, partner_name: 'buyer<b>x</b>' }),
        trade({ id: 2, status: 5, status_name: 'Sent', market_name: NAMES[14], value: 1980.5, created_at: new Date().toISOString(), expires_at: t0 + 6 * 3600, dispute_window_at: t0 + 1900, partner_name: 'kolekcjoner' }),
        trade({ id: 3, status: 11, status_name: 'Disputed', market_name: NAMES[2], value: 1.1, created_at: new Date(Date.now() - 864e5).toISOString(), expires_at: null, dispute_window_at: null, partner_name: null }),
        trade({ id: 4, status: 2, status_name: 'Processing', market_name: NAMES[0], value: 0.9, created_at: new Date().toISOString(), expires_at: null, dispute_window_at: null, partner_name: null }),
      ],
      alt_1: [
        trade({ id: 5, status: -1, status_name: 'Error', market_name: NAMES[11], value: 120, created_at: new Date().toISOString(), expires_at: null, dispute_window_at: null, partner_name: null }),
        trade({ id: 6, status: 13, status_name: 'Received', market_name: NAMES[12], value: 33, created_at: new Date(Date.now() - 3600e3).toISOString(), expires_at: null, dispute_window_at: null, partner_name: 'x' }),
      ],
    };
    function myAuctions() {
      return {
        main: [0, 1, 2].map((i) => ({
          item_id: 500 + i, market_name: NAMES[i * 4], my_bid: +rnd(5, 50).toFixed(2), max: +rnd(50, 60).toFixed(2),
          leading: i !== 1, highest: +rnd(5, 55).toFixed(2), ends_at: nowS() + rnd(10, 180), ...img(NAMES[i * 4]),
        })),
      };
    }
    const purchases = [0, 1, 2, 3, 4, 5].map((i) => ({
      ts: new Date(Date.now() - i * 5 * 3600e3).toISOString(), market_name: NAMES[i * 3], price: +rnd(1, 2000).toFixed(2), account: pick(ACCS), ...img(NAMES[i * 3]),
    }));
    const config = { divider: 0.625, inventory_cap: { stop: 950, resume: 900 }, accounts: ACCS, observer_account: null, pricing: { stale_after_s: 3600, sources: ['csfloat'] } };

    const recent = [];
    function makeEvent() {
      const now = nowS();
      const base = recent.length && Math.random() < 0.2 ? pick(recent) : null;
      const name = base ? base.market_name : pick(NAMES);
      const known = items.some((i) => i.market_hash_name === name);
      const tracked = items.some((i) => i.market_hash_name === name && i.enabled);
      const max = priceOf(name);
      const mv = +rnd(1, max ? max * 1.4 : 900).toFixed(2);
      const auction = base ? base.auction : Math.random() > 0.12;
      let decision = 'skip', reason;
      if (base && base.decision === 'bid') { decision = Math.random() < 0.5 ? 'outbid' : 'won'; reason = decision === 'outbid' ? 'outbid_placed' : 'other'; }
      else if (!auction) reason = 'not_auction';
      else if (!known) {
        if (/Case$/.test(name) && settings.auto_track && Math.random() < 0.3) {
          items.push({ id: items.length + 1, market_hash_name: name, enabled: true, price_empire: null, price_float_usd: null, updated_at: null, age_s: null, auto: true, ...img(name) });
          decision = 'info'; reason = 'auto_tracked';
          setTimeout(() => handleMessage({ type: 'items', data: itemsPayload() }), 10);
        } else reason = 'not_tracked';
      } else if (/^Souvenir /.test(name)) reason = 'excluded';
      else if (!tracked) reason = 'disabled';
      else if (max != null && mv > max) reason = 'over_max';
      else {
        const r = Math.random();
        if (r < 0.45) { decision = 'bid'; reason = 'bid_placed'; }
        else if (r < 0.6) { decision = 'fail'; reason = pick(['rate_limited', 'seller_cap', 'max_offer_cap']); }
        else reason = pick(['over_balance', 'stale_price', 'over_max_bid', 'inv_capped', 'in_flight']);
      }
      const ev = {
        ...meta(name), auction, seller_delivery_rate: Math.random() < 0.1 ? null : +rnd(0.4, 1).toFixed(2),
        above_recommended: Math.random() < 0.2 ? null : +rnd(-15, 25).toFixed(1),
        ts: now, source: 'bidder', account: 'main', item_id: base ? base.item_id : ++itemSeq, market_name: name,
        market_value: mv, max, tracked, decision, reason,
        detail: decision === 'fail' ? 'HTTP 429 <i>Too Many Requests</i>' : reason === 'over_max' ? `${mv} > ${max}` : null,
        auction_ends_at: base ? base.auction_ends_at : now + rnd(20, 180),
      };
      recent.push(ev); if (recent.length > 40) recent.shift();
      return ev;
    }

    function mockStats(hours) {
      hours = Math.max(1, Math.min(720, hours || 24));
      const bucket = hours <= 72 ? 'hour' : 'day';
      const by_hour = [];
      if (bucket === 'hour') {
        const now = Math.floor(nowS() / 3600) * 3600;
        for (let i = hours - 1; i >= 0; i--) {
          const hr = new Date((now - i * 3600) * 1000).getHours();
          const count = Math.max(0, Math.round(110 + 60 * Math.sin(((hr - 6) / 24) * Math.PI * 2) + rnd(-20, 20)));
          by_hour.push({ hour: now - i * 3600, count, auctions: Math.round(count * rnd(0.6, 0.85)) });
        }
      } else {
        const d0 = new Date(); d0.setHours(0, 0, 0, 0);
        for (let i = Math.ceil(hours / 24) - 1; i >= 0; i--) {
          const count = Math.round(rnd(1800, 3200));
          by_hour.push({ hour: d0.getTime() / 1000 - i * 86400, count, auctions: Math.round(count * rnd(0.6, 0.85)) });
        }
      }
      const listings = by_hour.reduce((s, r) => s + r.count, 0);
      const auctions = by_hour.reduce((s, r) => s + r.auctions, 0);
      const tracked = trackedNames();
      const top_names = NAMES.slice(0, 22).map((n) => {
        const count = Math.round(rnd(5, 120) * Math.min(hours, 48) / 24) + 1;
        const avg = rnd(2, 900);
        return {
          market_name: n, count, auctions: Math.round(count * 0.7), avg_value: +avg.toFixed(2), min_value: +(avg * 0.7).toFixed(2),
          max_value: +(avg * 1.4).toFixed(2), avg_final_bid: Math.random() < 0.8 ? +(avg * rnd(0.95, 1.2)).toFixed(2) : null,
          tracked: tracked.has(n), icon_url: meta(n).icon_url, name_color: meta(n).name_color,
        };
      }).sort((a, b) => b.count - a.count);
      const cats = new Map(), rars = new Map();
      for (const r of top_names) {
        const m = meta(r.market_name);
        const c = cats.get(m.category) || { category: m.category, count: 0, sum: 0 };
        c.count += r.count; c.sum += r.avg_value * r.count; cats.set(m.category, c);
        const q = rars.get(m.rarity) || { rarity: m.rarity, count: 0, sum: 0 };
        q.count += r.count; q.sum += r.avg_value * r.count; rars.set(m.rarity, q);
      }
      const reasons = ['not_tracked', 'over_max', 'not_auction', 'bid_placed', 'stale_price', 'over_balance', 'excluded', 'rate_limited']
        .map((reason) => ({ reason, count: Math.round(rnd(3, 400) * Math.min(hours, 48) / 24) }));
      return {
        hours, bucket, since: new Date((nowS() - hours * 3600) * 1000).toISOString(), generated_at: new Date().toISOString(),
        totals: {
          listings, auctions, buynow: listings - auctions, unique_names: Math.round(listings / 6),
          tracked_share: 0.31, our_bids: Math.round(auctions * 0.08), avg_seller_delivery: 0.87,
          auctions_with_bids_share: 0.42, avg_bids_per_auction: 2.6, avg_final_over_start: 1.07,
        },
        top_names: top_names.slice(0, 30),
        opportunities: top_names.filter((r) => !r.tracked).slice(0, 8).map((r) => ({
          market_name: r.market_name, auctions: r.auctions, avg_value: r.avg_value, avg_final_bid: r.avg_final_bid, icon_url: r.icon_url, name_color: r.name_color,
        })),
        by_category: [...cats.values()].map((c) => ({ category: c.category, count: c.count, avg_value: +(c.sum / c.count).toFixed(2) })),
        by_rarity: [...rars.values()].map((c) => ({ rarity: c.rarity, count: c.count, avg_value: +(c.sum / c.count).toFixed(2) })),
        by_hour, reasons,
        price_buckets: ['<1 C', '1–5 C', '5–20 C', '20–100 C', '100–500 C', '>500 C'].map((label, i) => ({ label, count: Math.round(listings * [0.3, 0.25, 0.2, 0.15, 0.07, 0.03][i]) })),
      };
    }

    function start() {
      state.wsStatus = 'mock'; renderWsStatus();
      const backlog = [];
      for (let i = 0; i < 60; i++) { const e = makeEvent(); e.ts -= (60 - i) * 8; backlog.push(e); }
      handleMessage({ type: 'feed', data: backlog });
      setInterval(() => handleMessage({ type: 'feed', data: makeEvent() }), 900);
      setInterval(() => { if (!halted) handleMessage({ type: 'fleet', data: fleet() }); }, 5000);
      setInterval(() => handleMessage({ type: 'my_auctions', data: myAuctions() }), 15000);
      setInterval(() => handleMessage({ type: 'items', data: itemsPayload() }), 30000);
    }

    const delay = (v, ms) => new Promise((r) => setTimeout(() => r(clone(v)), ms || 150));
    const fail = (msg) => new Promise((_, rej) => setTimeout(() => rej(new Error(msg)), 200));
    return {
      start,
      get(path) {
        if (path === '/api/state') return delay({ fleet: fleet(), trades, my_auctions: myAuctions(), prices: [], purchases, settings, config, feed: [] });
        if (path === '/api/settings') return delay(settings);
        if (path === '/api/items') return delay(itemsPayload());
        if (path.startsWith('/api/stats')) return delay(mockStats(+new URLSearchParams(path.split('?')[1]).get('hours')), 400);
        return fail('HTTP 404: mock: unknown ' + path);
      },
      post(path, body) {
        if (path === '/api/settings') {
          if (isNum(body.max_bid) && body.max_bid > 5000) return fail('HTTP 400: max_bid too high (mock)');
          Object.assign(settings, body);
          setTimeout(() => handleMessage({ type: 'settings', data: clone(settings) }), 50);
          return delay(settings);
        }
        if (path === '/api/control') {
          const act = body && body.action;
          if (!['stop', 'restart', 'quit'].includes(act)) return fail('HTTP 400: bad action (mock)');
          if (act === 'stop') { stopping = true; phase = 'draining'; handleMessage({ type: 'fleet', data: fleet() }); }
          if (act === 'quit') halted = true;
          if (act === 'restart') {
            phase = 'restarting'; handleMessage({ type: 'fleet', data: fleet() });
            halted = true;
            setTimeout(() => { halted = false; phase = 'filling'; stopping = false; handleMessage({ type: 'fleet', data: fleet() }); }, 45000);
          }
          return delay({ ok: true, action: act });
        }
        if (path === '/api/items') {
          for (const n of body.add || []) {
            if (!items.some((i) => i.market_hash_name === n)) items.push({ id: items.length + 1, market_hash_name: n, enabled: true, price_empire: null, price_float_usd: null, updated_at: null, age_s: null, auto: false, ...img(n) });
          }
          for (const n of body.enable || []) { const it = items.find((i) => i.market_hash_name === n); if (it) it.enabled = true; }
          for (const n of body.disable || []) { const it = items.find((i) => i.market_hash_name === n); if (it) it.enabled = false; }
          return delay(itemsPayload());
        }
        return fail('HTTP 404: mock: unknown ' + path);
      },
    };
  })();

  // ===========================================================================
  // Boot
  // ===========================================================================
  async function boot() {
    for (const b of $('tabs').children) b.addEventListener('click', () => switchTab(b.dataset.tab));
    document.addEventListener('click', (e) => {
      const a = e.target.closest('[data-goto]');
      if (a) { e.preventDefault(); switchTab(a.dataset.goto); }
    });
    setupFeedControls();
    setupItems();
    setupDrawer();
    setupStats();
    setupBotMenu();
    buildSettingsForm();
    setFeedView(store('dash.feedView') || 'cards');
    const hashTab = location.hash.replace('#', '');
    switchTab(TABS.includes(hashTab) ? hashTab : (store('dash.tab') || 'overview'));
    setInterval(tick, 1000);
    requestAnimationFrame(frame);
    if (MOCK) {
      await loadState();
      mock.start();
      return;
    }
    await loadStateWithRetry();
    connectWs();
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
