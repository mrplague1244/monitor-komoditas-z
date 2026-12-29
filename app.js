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
  32: 'cabai-merah-keriting',
  126: 'cabai-merah-besar',
  30: 'bawang-merah',
  31: 'bawang-putih-bonggol',
  36: 'telur-ayam-ras',
  35: 'daging-ayam-ras',
  34: 'daging-sapi-murni',
  101: 'minyak-goreng',         // Minyak Goreng Curah
  38: 'minyak-goreng-kemasan',  // Minyak Goreng Kemasan
  127: 'minyakita',
  37: 'gula-pasir',             // Gula Konsumsi
  40: 'tepung-terigu-curah',
  104: 'ikan-kembung'
};
const COLORS = { naik: '#c62828', turun: '#157a3d', stabil: '#5f6b76' };

const state = { data: null, region: 'nasional', commodity: null, chart: null, isLive: false };
const $ = (id) => document.getElementById(id);

const rupiah = (n) => 'Rp' + Math.round(n).toLocaleString('id-ID');
// Normalisasi nilai sangat kecil agar tidak muncul "-0,0%" di UI
const normalizePct = (n) => {
  const num = Number(n);
  if (!Number.isFinite(num)) return 0;
  const rounded = Math.round(num * 10) / 10;
  return Math.abs(rounded) < 0.05 ? 0 : rounded;
};
const persen = (n) => normalizePct(n).toLocaleString('id-ID', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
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
  const national = Array.isArray(state.data?.national_summary) ? state.data.national_summary : [];
  if (state.region === 'nasional') return national;
  const region = state.data?.regions?.[state.region];
  const local = Array.isArray(region?.commodities) ? region.commodities : [];
  return national.flatMap((n) => {
    const r = local.find((c) => c.id === n.id);
    return r ? [{ ...n, ...r, national: n }] : [];
  });
}

const regionName = () =>
  state.region === 'nasional'
    ? 'Nasional'
    : (state.data?.regions?.[state.region]?.name || state.region);

/* ---------- RENDER ---------- */
function renderHeader() {
  const { last_updated, ai_daily_insight } = state.data;
  const time = $('last-updated');
  const parsed = new Date(last_updated);
  if (!Number.isNaN(parsed.getTime())) {
    time.dateTime = last_updated;
    const formatted = parsed.toLocaleString('id-ID', {
      dateStyle: 'long', timeStyle: 'short', timeZone: 'Asia/Jakarta'
    }) + ' WIB';
    time.textContent = state.isLive ? `${formatted} · Live Bapanas` : formatted;
  } else {
    time.textContent = 'tidak tersedia';
  }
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
  const pct = normalizePct(change_pct);
  const s = statusOf(status);
  const icon = { naik: '▲', turun: '▼', stabil: '●' }[s];
  const sign = pct > 0 ? '+' : '';
  return `<span class="change ${s}">${icon} ${sign}${persen(pct)}%</span>`;
}

// Grafik mini di dalam kartu
function sparkline(values, status) {
  const clean = Array.isArray(values) ? values.filter((v) => Number.isFinite(Number(v)) && Number(v) > 0).map(Number) : [];
  if (!clean.length) return '';
  let points;
  if (clean.length === 1) {
    points = '0,15 100,15';
  } else {
    const min = Math.min(...clean), range = Math.max(...clean) - min;
    points = clean.map((v, i) =>
      `${(i / (clean.length - 1)) * 100},${range ? 27 - ((v - min) / range) * 24 : 15}`
    ).join(' ');
  }
  return `<svg class="spark ${statusOf(status)}" viewBox="0 0 100 30" preserveAspectRatio="none" aria-hidden="true"><polyline points="${points}" vector-effect="non-scaling-stroke"/></svg>`;
}

function comparison(item) {
  if (!item.national) {
    const low = item.lowest_region ? `Termurah di ${esc(item.lowest_region)}` : 'Termurah belum tersedia';
    const high = item.highest_region ? `Termahal di ${esc(item.highest_region)}` : 'Termahal belum tersedia';
    return `<span>${low}</span><span>${high}</span>`;
  }
  if (!item.national.price) return 'Data pembanding nasional belum tersedia';
  const diff = item.price - item.national.price;
  if (!diff) return 'Sama dengan rata-rata nasional';
  const pct = persen(Math.abs(diff / item.national.price) * 100);
  return `${rupiah(Math.abs(diff))} (${pct}%) lebih ${diff > 0 ? 'mahal' : 'murah'} dari nasional`;
}

function updateActiveCard() {
  document.querySelectorAll('#cards [data-id]').forEach((btn) => {
    const active = btn.dataset.id === state.commodity;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  });
}

function renderCards() {
  const focusedId = document.activeElement?.dataset?.id || null;
  $('list-title').textContent = state.region === 'nasional'
    ? 'Harga rata-rata nasional' : `Harga di ${regionName()}`;
  $('cards').innerHTML = getItems().map((item) => {
    const active = item.id === state.commodity;
    return `
    <button class="card ${active ? 'active' : ''}" data-id="${esc(item.id)}" aria-pressed="${active}">
      <span class="card-name">${esc(item.name)}</span>
      <span class="card-unit">Rp/${esc(item.unit)}</span>
      <span class="price">${rupiah(item.price)}</span>
      ${changeBadge(item)}
      ${sparkline(item.history, item.status)}
      <span class="card-info">${comparison(item)}</span>
    </button>`;
  }).join('');
  if (focusedId) {
    const target = Array.from($('cards').querySelectorAll?.('[data-id]') || [])
      .find((el) => el.dataset?.id === focusedId);
    target?.focus?.();
  }
}

function renderSelect() {
  $('commodity-select').innerHTML = state.data.national_summary.map((c) =>
    `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  $('commodity-select').value = state.commodity;
}

// Ratakan deret dari kanan agar perbandingan wilayah vs nasional selalu sejajar per tanggal
function alignRight(series, length) {
  const clean = Array.isArray(series) ? series : [];
  if (clean.length >= length) return clean.slice(-length);
  return [...Array(length - clean.length).fill(null), ...clean];
}

// Grafik tren: panjang label mengikuti deret terpanjang (maks. 30 hari)
function renderChart() {
  const item = getItems().find((c) => c.id === state.commodity);
  if (!item) return;

  const localHist = Array.isArray(item.history) ? item.history : [];
  const natHist = Array.isArray(item.national?.history) ? item.national.history : [];
  const totalDays = Math.max(localHist.length, natHist.length);

  $('trend-title').textContent = `Tren ${totalDays} hari: ${item.name}, ${regionName()}`;
  const canvas = $('trend-chart');
  const errEl = $('chart-error');
  if (!window.Chart) {
    canvas.hidden = true;
    if (errEl) errEl.hidden = false;
    return;
  }
  canvas.hidden = false;
  if (errEl) errEl.hidden = true;

  const end = new Date(state.data.last_updated).getTime();
  const baseMs = Number.isNaN(end) ? Date.now() : end;
  const labels = Array.from({ length: totalDays }, (_, i) =>
    new Date(baseMs - (totalDays - 1 - i) * 864e5).toLocaleDateString('id-ID', {
      day: 'numeric', month: 'short', timeZone: 'Asia/Jakarta'
    }));
  const color = COLORS[statusOf(item.status)];
  const datasets = [{
    label: regionName(),
    data: alignRight(localHist, totalDays),
    borderColor: color,
    backgroundColor: color,
    tension: .25
  }];
  if (item.national && natHist.length) {
    datasets.push({
      label: 'Nasional',
      data: alignRight(natHist, totalDays),
      borderColor: '#9aa8b0',
      backgroundColor: '#9aa8b0',
      borderDash: [6, 4],
      tension: .25
    });
  }
  state.chart?.destroy();
  state.chart = new Chart(canvas, {
    type: 'line',
    data: { labels, datasets },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        tooltip: {
          callbacks: {
            label: (c) => c.parsed.y == null ? '' : `${c.dataset.label}: ${rupiah(c.parsed.y)}`
          }
        }
      },
      scales: {
        x: { ticks: { maxTicksLimit: 6, maxRotation: 0 } },
        y: { grace: '10%', ticks: { maxTicksLimit: 6, callback: (v) => rupiah(v) } }
      }
    }
  });
}

/* ---------- INTERAKSI ---------- */
function selectCommodity(id) {
  state.commodity = id;
  $('commodity-select').value = id;
  updateActiveCard();
  renderChart();
}

function bindEvents() {
  $('region-tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('[data-region]');
    if (!tab) return;
    state.region = tab.dataset.region;
    document.querySelectorAll('.tab').forEach((t) => t.setAttribute('aria-pressed', t === tab));
    tab.scrollIntoView?.({ behavior: 'smooth', inline: 'center', block: 'nearest' });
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
