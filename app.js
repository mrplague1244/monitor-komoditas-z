'use strict';

// Ganti URL ini jika data nanti dilayani API atau database
const DATA_URL = './data/prices.json';
const COLORS = { naik: '#c62828', turun: '#157a3d', stabil: '#5f6b76' };

const state = { data: null, region: 'nasional', commodity: null, chart: null };
const $ = (id) => document.getElementById(id);

const rupiah = (n) => 'Rp' + Math.round(n).toLocaleString('id-ID');
const persen = (n) => n.toLocaleString('id-ID', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
// Data hasil scraping/AI tidak boleh dipercaya mentah saat masuk ke innerHTML
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const statusOf = (s) => (COLORS[s] ? s : 'stabil');

/* ---------- FETCH DATA ----------
   File ini ditimpa pipeline harian (mis. GitHub Actions) lalu di-commit,
   sehingga Vercel otomatis redeploy. 'no-store' mencegah cache browser. */
async function loadData() {
  const res = await fetch(DATA_URL, { cache: 'no-store' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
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
  const { last_updated, ai_daily_insight, is_mock } = state.data;
  const time = $('last-updated');
  time.dateTime = last_updated;
  time.textContent = new Date(last_updated).toLocaleString('id-ID', {
    dateStyle: 'long', timeStyle: 'short', timeZone: 'Asia/Jakarta'
  }) + ' WIB';
  $('ai-insight').textContent = ai_daily_insight || 'Ringkasan hari ini belum tersedia.';
  $('mock-badge').hidden = !is_mock;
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
    state.commodity = state.data.national_summary[0].id;
    renderHeader();
    renderTabs();
    renderSelect();
    renderCards();
    renderChart();
    bindEvents();
  } catch (err) {
    console.error(err);
    $('ai-insight').textContent = 'Data harga gagal dimuat. Jalankan lewat server (bukan file://) lalu muat ulang.';
    $('last-updated').textContent = 'tidak tersedia';
  }
}

init();
