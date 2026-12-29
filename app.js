'use strict';

// Ganti URL ini jika data nanti dilayani API atau database
const DATA_URL = './data/prices.json';
// Endpoint publik Panel Harga Bapanas v2 (Access-Control-Allow-Origin: *)
const BAPANAS_API_URL = 'https://api-panelhargav2.badanpangan.go.id/api/front/harga-pangan-informasi';
const LIVE_TIMEOUT_MS = 6000;
const MAX_HISTORY_DAYS = 30;
const BAPANAS_PROVINCES = {
  'dki-jakarta': 11,
  'jawa-barat': 12,
  'jawa-tengah': 13,
  'di-yogyakarta': 14,
  'jawa-timur': 15
};
const BAPANAS_COMMODITIES = {
  28: 'beras-medium',
  27: 'beras-premium',
  33: 'cabai-rawit-merah',
  30: 'bawang-merah',
  36: 'telur-ayam-ras',
  35: 'daging-ayam-ras',
  101: 'minyak-goreng', // Minyak Goreng Curah (38 = Kemasan, 127 = Minyakita)
  37: 'gula-pasir'     // Gula Konsumsi
};
const COLORS = { naik: '#c62828', turun: '#157a3d', stabil: '#5f6b76' };

const state = { data: null, region: 'nasional', commodity: null, chart: null, isLive: false };
const $ = (id) => document.getElementById(id);

const rupiah = (n) => 'Rp' + Math.round(n).toLocaleString('id-ID');
const persen = (n) => n.toLocaleString('id-ID', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
// Data hasil scraping/AI tidak boleh dipercaya mentah saat masuk ke innerHTML
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const statusOf = (s) => (COLORS[s] ? s : 'stabil');
const classifyStatus = (pct) => (pct >= 0.1 ? 'naik' : pct <= -0.1 ? 'turun' : 'stabil');
const parsePositiveInt = (raw) => {
  const n = Math.round(Number(raw));
  return Number.isFinite(n) && n > 0 ? n : null;
};
const wibDateKey = (isoOrDate) => {
  const d = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleDateString('en-CA', { timeZone: 'Asia/Jakarta' });
};

/* ---------- FETCH DATA ----------
   data/prices.json dipakai sebagai cache/fallback instan (termasuk ai_daily_insight
   dan riwayat). Setelah tampil, browser mencoba refresh live dari API resmi Bapanas v2. */
async function loadData() {
  const res = await fetch(DATA_URL, { cache: 'no-store' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function fetchBapanasScope(provinceId) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), LIVE_TIMEOUT_MS);
  try {
    const url = `${BAPANAS_API_URL}?province_id=${encodeURIComponent(provinceId)}&city_id=&level_harga_id=3`;
    const res = await fetch(url, { signal: ctrl.signal, cache: 'no-store' });
    if (!res.ok) throw new Error(`Bapanas HTTP ${res.status}`);
    const json = await res.json();
    const rows = Array.isArray(json?.data) ? json.data : [];
    const map = {};
    for (const row of rows) {
      const cid = BAPANAS_COMMODITIES[row?.id];
      if (!cid || map[cid]) continue;
      const today = parsePositiveInt(row.today);
      if (!today) continue;
      const yesterday = parsePositiveInt(row.yesterday);
      const rawPct = Number(row.gap_percentage);
      map[cid] = {
        today,
        yesterday,
        gapPct: Number.isFinite(rawPct) ? rawPct : null
      };
    }
    return map;
  } finally {
    clearTimeout(timer);
  }
}

function applyLiveItem(item, live, isNewDay) {
  const prevHistory = Array.isArray(item.history) ? item.history.filter((v) => v > 0) : [];
  let history;
  if (!prevHistory.length) {
    history = live.yesterday ? [live.yesterday, live.today] : [live.today];
  } else if (isNewDay) {
    history = [...prevHistory, live.today].slice(-MAX_HISTORY_DAYS);
  } else {
    history = [...prevHistory.slice(0, -1), live.today];
  }

  let pct = 0;
  if (live.gapPct !== null) {
    pct = Math.round(live.gapPct * 10) / 10;
  } else if (live.yesterday) {
    pct = Math.round(((live.today - live.yesterday) / live.yesterday) * 1000) / 10;
  } else if (history.length >= 2 && history[history.length - 2] > 0) {
    const ref = history[history.length - 2];
    pct = Math.round(((live.today - ref) / ref) * 1000) / 10;
  }
  if (pct === 0) pct = 0;

  item.price = live.today;
  item.change_pct = pct;
  item.status = classifyStatus(pct);
  item.history = history;
}

function recomputeRegionExtremes() {
  const regions = Object.values(state.data.regions);
  for (const natItem of state.data.national_summary) {
    let low = null;
    let high = null;
    for (const reg of regions) {
      const local = reg.commodities.find((c) => c.id === natItem.id);
      if (!local || !local.price) continue;
      if (!low || local.price < low.price) low = { name: reg.name, price: local.price };
      if (!high || local.price > high.price) high = { name: reg.name, price: local.price };
    }
    if (low) natItem.lowest_region = low.name;
    if (high) natItem.highest_region = high.name;
  }
}

async function refreshLivePrices() {
  const scopes = [['nasional', ''], ...Object.entries(BAPANAS_PROVINCES)];
  const results = await Promise.allSettled(
    scopes.map(([, pid]) => fetchBapanasScope(pid))
  );

  const now = new Date();
  const isNewDay = wibDateKey(now) !== wibDateKey(state.data.last_updated);
  let updatedCount = 0;

  results.forEach((res, idx) => {
    if (res.status !== 'fulfilled') return;
    const [scope] = scopes[idx];
    const map = res.value;
    const list = scope === 'nasional'
      ? state.data.national_summary
      : state.data.regions[scope]?.commodities;
    if (!list) return;

    for (const item of list) {
      if (!map[item.id]) continue;
      applyLiveItem(item, map[item.id], isNewDay);
      updatedCount += 1;
    }
  });

  if (updatedCount > 0) {
    recomputeRegionExtremes();
    state.data.last_updated = now.toISOString();
    state.isLive = true;
    renderHeader();
    renderCards();
    renderChart();
  }
}

// Gabungkan info nasional (nama, satuan) dengan harga wilayah terpilih
function getItems() {
  const national = state.data.national_summary;
  if (state.region === 'nasional') return national;
  const local = state.data.regions[state.region].commodities;
  return national.flatMap((n) => {
    const r = local.find((c) => c.id === n.id);
    return r ? [{ ...n, ...r, national: n }] : [];
  });
}

const regionName = () =>
  state.region === 'nasional' ? 'Nasional' : state.data.regions[state.region].name;

/* ---------- RENDER ---------- */
function renderHeader() {
  const { last_updated, ai_daily_insight } = state.data;
  const time = $('last-updated');
  time.dateTime = last_updated;
  const formatted = new Date(last_updated).toLocaleString('id-ID', {
    dateStyle: 'long', timeStyle: 'short', timeZone: 'Asia/Jakarta'
  }) + ' WIB';
  time.textContent = state.isLive ? `${formatted} · Live Bapanas` : formatted;
  $('ai-insight').textContent = ai_daily_insight || 'Ringkasan hari ini belum tersedia.';
}

function renderTabs() {
  const tabs = [['nasional', 'Nasional'],
    ...Object.entries(state.data.regions).map(([key, r]) => [key, r.name])];
  $('region-tabs').innerHTML = tabs.map(([key, name]) =>
    `<button class="tab" data-region="${esc(key)}" aria-pressed="${key === state.region}">${esc(name)}</button>`
  ).join('');
}

function changeBadge({ status, change_pct }) {
  const s = statusOf(status);
  const icon = { naik: '▲', turun: '▼', stabil: '●' }[s];
  const sign = change_pct > 0 ? '+' : '';
  return `<span class="change ${s}">${icon} ${sign}${persen(change_pct)}%</span>`;
}

// Grafik mini di dalam kartu
function sparkline(values, status) {
  if (!Array.isArray(values) || !values.length) return '';
  const min = Math.min(...values), range = Math.max(...values) - min;
  const points = values.map((v, i) =>
    `${(i / Math.max(values.length - 1, 1)) * 100},${range ? 27 - ((v - min) / range) * 24 : 15}`
  ).join(' ');
  return `<svg class="spark ${statusOf(status)}" viewBox="0 0 100 30" preserveAspectRatio="none" aria-hidden="true"><polyline points="${points}" vector-effect="non-scaling-stroke"/></svg>`;
}

function comparison(item) {
  if (!item.national) {
    return `<span>Termurah di ${esc(item.lowest_region)}</span><span>Termahal di ${esc(item.highest_region)}</span>`;
  }
  if (!item.national.price) return 'Data pembanding nasional belum tersedia';
  const diff = item.price - item.national.price;
  if (!diff) return 'Sama dengan rata-rata nasional';
  const pct = persen(Math.abs(diff / item.national.price) * 100);
  return `${rupiah(Math.abs(diff))} (${pct}%) lebih ${diff > 0 ? 'mahal' : 'murah'} dari nasional`;
}

function renderCards() {
  $('list-title').textContent = state.region === 'nasional'
    ? 'Harga rata-rata nasional' : `Harga di ${regionName()}`;
  $('cards').innerHTML = getItems().map((item) => `
    <button class="card ${item.id === state.commodity ? 'active' : ''}" data-id="${esc(item.id)}">
      <span class="card-name">${esc(item.name)}</span>
      <span class="card-unit">Rp/${esc(item.unit)}</span>
      <span class="price">${rupiah(item.price)}</span>
      ${changeBadge(item)}
      ${sparkline(item.history, item.status)}
      <span class="card-info">${comparison(item)}</span>
    </button>`).join('');
}

function renderSelect() {
  $('commodity-select').innerHTML = state.data.national_summary.map((c) =>
    `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  $('commodity-select').value = state.commodity;
}

// Grafik tren: panjang label mengikuti history (7 sampai 30 hari)
function renderChart() {
  const item = getItems().find((c) => c.id === state.commodity);
  if (!item) return;
  $('trend-title').textContent = `Tren ${item.history.length} hari: ${item.name}, ${regionName()}`;
  if (!window.Chart) {
    $('trend-chart').parentElement.textContent = 'Grafik gagal dimuat. Periksa koneksi lalu muat ulang.';
    return;
  }
  const end = new Date(state.data.last_updated).getTime();
  const labels = item.history.map((_, i) =>
    new Date(end - (item.history.length - 1 - i) * 864e5).toLocaleDateString('id-ID', {
      day: 'numeric', month: 'short', timeZone: 'Asia/Jakarta'
    }));
  const color = COLORS[statusOf(item.status)];
  const datasets = [{ label: regionName(), data: item.history, borderColor: color, backgroundColor: color, tension: .25 }];
  if (item.national) {
    datasets.push({ label: 'Nasional', data: item.national.history, borderColor: '#9aa8b0', backgroundColor: '#9aa8b0', borderDash: [6, 4], tension: .25 });
  }
  state.chart?.destroy();
  state.chart = new Chart($('trend-chart'), {
    type: 'line',
    data: { labels, datasets },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${rupiah(c.parsed.y)}` } } },
      scales: { y: { grace: '10%', ticks: { callback: (v) => rupiah(v) } } }
    }
  });
}

/* ---------- INTERAKSI ---------- */
function selectCommodity(id) {
  state.commodity = id;
  $('commodity-select').value = id;
  renderCards();
  renderChart();
}

function bindEvents() {
  $('region-tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('[data-region]');
    if (!tab) return;
    state.region = tab.dataset.region;
    document.querySelectorAll('.tab').forEach((t) => t.setAttribute('aria-pressed', t === tab));
    renderCards();
    renderChart();
  });
  $('cards').addEventListener('click', (e) => {
    const card = e.target.closest('[data-id]');
    if (!card) return;
    selectCommodity(card.dataset.id);
    $('trend').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  });
  $('commodity-select').addEventListener('change', (e) => selectCommodity(e.target.value));
}

async function init() {
  try {
    state.data = await loadData();
    if (!state.data.national_summary?.length) throw new Error('Data komoditas kosong');
    state.commodity = state.data.national_summary[0].id;
    renderHeader();
    renderTabs();
    renderSelect();
    renderCards();
    renderChart();
    bindEvents();
    // Refresh harga live langsung dari API resmi Bapanas v2 di background
    refreshLivePrices().catch((err) => console.warn('Live Bapanas dilewati:', err));
  } catch (err) {
    console.error(err);
    $('ai-insight').textContent = 'Data harga gagal dimuat. Jalankan lewat server (bukan file://) lalu muat ulang.';
    $('last-updated').textContent = 'tidak tersedia';
  }
}

init();
