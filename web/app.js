'use strict';

/* ---------------------------------------------------------------- утилиты */
const $ = (sel, root = document) => root.querySelector(sel);

// Безопасный конструктор DOM: весь текст вставляется как text node (никакого innerHTML).
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') el.style.cssText = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'value') el.value = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const TABS = [
  { id: 'home', label: 'Главная' },
  { id: 'order', label: 'Заказ' },
  { id: 'stock', label: 'Склад' },
  { id: 'supply', label: 'Поставки' },
  { id: 'log', label: 'Журнал' },
];

const state = {
  data: null,
  fetchedAt: 0,
  serverNowMs: 0,
  speed: 1,
  offset: 0,
  products: [],
  tab: 'home',
  stockFilter: 'all',
  cart: {},
  orderError: null,
  expanded: new Set(),   // раскрытые продукты на складе
  open: new Set(),       // раскрытые «Подробнее»
  showAll: {},           // развёрнутые длинные списки
  delivery: { number: '', rows: [] },
  gen: { running: false, time_scale: 0 },
  token: localStorage.getItem('apiToken') || '',
};

const HOUR = 3600;

function fmtQty(q) {
  const r = Math.round(q * 100) / 100;
  return r.toLocaleString('ru-RU', { maximumFractionDigits: 2 });
}

function fmtDur(sec, withSeconds = false) {
  sec = Math.max(0, Math.floor(sec));
  const s = sec % 60;
  let m = Math.floor(sec / 60);
  const hh = Math.floor(m / 60); m %= 60;
  const d = Math.floor(hh / 24), hr = hh % 24;
  if (d) return hr ? `${d} д ${hr} ч` : `${d} д`;
  if (hh) return m ? `${hh} ч ${m} мин` : `${hh} ч`;
  return withSeconds ? `${m} мин ${String(s).padStart(2, '0')} с` : `${m} мин`;
}

function statusFor(sec) {
  if (sec <= 0) return 'expired';
  if (sec <= 12 * HOUR) return 'critical';
  if (sec <= 48 * HOUR) return 'warning';
  return 'ok';
}
const STATUS_LABEL = { ok: 'в норме', warning: 'скоро', critical: 'срочно', expired: 'просрочено', empty: 'нет в наличии' };

function simNowMs() {
  return state.serverNowMs + (Date.now() - state.fetchedAt) * state.speed;
}
function fmtDateTime(ms) {
  return new Date(ms).toLocaleString('ru-RU', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' });
}
function fmtTime(ms) {
  return new Date(ms).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
}

// Обратный отсчёт, который тикает на клиенте каждую секунду.
function countdown(expSeconds, opts = {}) {
  const el = h('span', { class: 'cd', 'data-exp': expSeconds, 'data-sec': opts.seconds ? '1' : null });
  paintCountdown(el);
  return el;
}
function paintCountdown(el) {
  const left = Number(el.dataset.exp) - simNowMs() / 1000;
  el.textContent = left <= 0 ? 'истёк' : fmtDur(left, !!el.dataset.sec);
  el.className = 'cd ' + statusFor(left);
}

function toast(message, kind = '') {
  const el = h('div', { class: 'toast ' + kind }, message);
  $('#toasts').append(el);
  setTimeout(() => el.remove(), kind === 'bad' ? 8000 : 4500);
}

async function api(path, { method = 'GET', body, retried = false } = {}) {
  const headers = { 'Content-Type': 'application/json' };
  if (method !== 'GET' && state.token) headers['X-API-Key'] = state.token;
  const res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  let data = null;
  try { data = await res.json(); } catch { /* пустой ответ */ }
  if (res.status === 401 && !retried) {
    const t = prompt('Для изменения данных нужен API-ключ:');
    if (t) {
      state.token = t.trim();
      localStorage.setItem('apiToken', state.token);
      return api(path, { method, body, retried: true });
    }
  }
  if (!res.ok) {
    const err = new Error(data?.error?.message || res.statusText);
    err.info = data?.error;
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------------------------------------------------------------- общие блоки интерфейса */
function empty(text, good = false) {
  return h('div', { class: 'empty' + (good ? ' good' : '') }, text);
}

// Показывает первые n элементов, остальные — по кнопке «Показать все».
function limited(key, items, n, renderItem) {
  const all = !!state.showAll[key];
  const shown = all ? items : items.slice(0, n);
  return [
    h('div', { class: 'rows' }, shown.map(renderItem)),
    items.length > n
      ? h('button', { class: 'link more', onclick: () => { state.showAll[key] = !all; render(); } },
        all ? 'Свернуть' : `Показать все (${items.length})`)
      : null,
  ].filter(Boolean);
}

// Подробности под кнопкой «Почему?» — скрыты, пока их не попросят.
function details(id, label, content) {
  const open = state.open.has(id);
  return [
    h('button', {
      class: 'link', 'aria-expanded': String(open),
      onclick: () => { if (open) state.open.delete(id); else state.open.add(id); render(); },
    }, open ? 'Скрыть' : label),
    open ? content : null,
  ];
}

/* ---------------------------------------------------------------- вкладки */
function go(tab, { scroll = true } = {}) {
  if (!TABS.some(t => t.id === tab)) tab = 'home';
  state.tab = tab;
  if (location.hash !== '#' + tab) history.replaceState(null, '', '#' + tab);
  render();
  if (scroll) window.scrollTo({ top: 0 });
}

// Сколько продуктов имеют партии с приближающимся сроком (и сколько из них — срочно).
function riskCounts(d) {
  const risky = d.stock.filter(p => p.batches.some(b => b.status !== 'ok'));
  return { all: risky.length, critical: risky.filter(p => p.batches.some(b => b.status === 'critical')).length };
}

function renderTabs(d) {
  const crit = d.supply.filter(s => s.priority === 'critical').length;
  const risk = riskCounts(d);
  const badges = {
    home: d.kpi.stoplist ? [d.kpi.stoplist, ''] : null,
    stock: risk.all ? [risk.all, 'warn'] : null,
    supply: crit ? [crit, ''] : null,
  };
  $('#tabs').replaceChildren(...TABS.map(t => {
    const b = badges[t.id];
    return h('button', {
      class: 'tab', role: 'tab', 'aria-selected': String(state.tab === t.id), onclick: () => go(t.id),
    }, t.label, b ? h('span', { class: 'badge ' + b[1], title: 'Требует внимания' }, b[0]) : null);
  }));
}

/* ---------------------------------------------------------------- загрузка данных */
let inflight = false, queued = false, refreshTimer = null;

function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refresh, 120);
}

async function refresh() {
  if (inflight) { queued = true; return; }
  inflight = true;
  try {
    const d = await api('/api/dashboard');
    state.data = d;
    state.fetchedAt = Date.now();
    state.serverNowMs = d.now_ts * 1000;
    state.speed = d.clock_speed || 1;
    state.offset = d.clock_offset_seconds || 0;
    render();
  } catch (e) {
    console.error(e);
  } finally {
    inflight = false;
    if (queued) { queued = false; scheduleRefresh(); }
  }
}

function render() {
  const d = state.data;
  if (!d) return;
  renderTabs(d);
  for (const t of TABS) $('#view-' + t.id).hidden = t.id !== state.tab;
  switch (state.tab) {
    case 'home': renderBanner(d); renderStats(d); renderStoplist(d); renderHot(d); renderExpiring(d); break;
    case 'order': renderOrderForm(d); renderRecentOrders(d); break;
    case 'stock': renderStockFilters(d); renderStock(d); break;
    case 'supply': renderSupply(d); if (!$('#delivery-form').hasChildNodes()) renderDeliveryForm(); break;
    case 'log': renderEvents(d); renderAnalytics(d); break;
  }
  tickClock();
}

/* ---------------------------------------------------------------- главная */
function renderBanner(d) {
  const k = d.kpi;
  const critSupply = d.supply.filter(s => s.priority === 'critical').length;
  let cls, title, text, action;
  if (k.stoplist) {
    cls = 'bad'; title = 'Часть блюд нельзя заказать';
    text = `В стоп-листе ${k.stoplist} из ${k.dishes} блюд — не хватает продуктов.`;
    action = ['Что заказать у поставщика', 'supply'];
  } else if (k.critical_batches || critSupply) {
    cls = 'warn'; title = 'Срочно проверьте сроки годности';
    text = k.critical_batches
      ? 'Часть продуктов испортится в ближайшие 12 часов.'
      : 'Некоторые продукты скоро закончатся.';
    action = k.critical_batches ? ['Открыть склад', 'stock'] : ['Что заказать у поставщика', 'supply'];
  } else if (k.expiring_batches || k.hot_offers) {
    cls = 'warn'; title = 'Есть на что обратить внимание';
    text = k.hot_offers ? 'Часть продуктов скоро испортится — их стоит продать в первую очередь.' : 'Есть партии с приближающимся сроком.';
    action = null;
  } else {
    cls = 'ok'; title = 'Всё в порядке';
    text = 'Все блюда доступны, срочных проблем со сроками годности нет.';
    action = null;
  }
  $('#banner').replaceChildren(h('div', { class: 'banner ' + cls },
    h('div', null, h('b', null, title), h('span', null, text)),
    action ? h('button', { class: 'btn', onclick: () => go(action[1]) }, action[0]) : null));
}

function renderStats(d) {
  const k = d.kpi;
  const risk = riskCounts(d);
  const stat = (cls, v, l, s, onclick) =>
    h('button', { class: 'stat ' + cls, onclick }, h('span', { class: 'v' }, v), h('span', { class: 'l' }, l), h('span', { class: 's' }, s));
  $('#stats').replaceChildren(
    stat(k.stoplist ? 'bad' : 'ok', k.stoplist, 'В стоп-листе', `из ${k.dishes} блюд меню`,
      () => $('#card-stoplist').scrollIntoView({ behavior: 'smooth', block: 'start' })),
    stat(risk.critical ? 'bad' : risk.all ? 'warn' : 'ok', risk.all, 'Продуктов скоро испортятся',
      risk.critical ? `из них срочно: ${risk.critical}` : 'срочных нет', () => { state.stockFilter = 'expiring'; go('stock'); }),
    stat(k.hot_offers ? 'warn' : '', k.hot_offers, 'Блюд стоит продвигать', 'чтобы не пропали продукты',
      () => $('#card-hot').scrollIntoView({ behavior: 'smooth', block: 'start' })));
}

function renderStoplist(d) {
  const box = $('#stoplist');
  if (!d.stoplist.length) {
    box.replaceChildren(empty('Все блюда меню доступны к заказу', true));
  } else {
    box.replaceChildren(...limited('stop', d.stoplist, 4, s =>
      h('div', { class: 'row' },
        h('div', { class: 'row-main' },
          h('div', { class: 'row-title' }, s.name),
          h('div', { class: 'row-sub', title: s.missing.map(m => `${m.name}: нужно ${fmtQty(m.need)} ${m.unit}, есть ${fmtQty(m.have)}`).join('\n') },
            'Не хватает: ', s.missing.map(m => m.name).join(', '))),
        h('button', { class: 'btn small', onclick: () => prefillDelivery(s.missing.map(m => m.product_id)) }, 'Заказать'))));
  }

  const fc = $('#forecast');
  $('#forecast-wrap').hidden = !d.forecast.length;
  fc.replaceChildren(...limited('forecast', d.forecast, 3, f => {
    const eta = Date.parse(f.eta_at) / 1000;
    return h('div', { class: 'row' },
      h('div', { class: 'row-main' },
        h('div', { class: 'row-title' }, f.name),
        h('div', { class: 'row-sub' }, f.cause === 'expiry' ? `${f.product}: испортится` : `${f.product}: закончится`)),
      h('div', { class: 'row-side' }, 'через ', countdown(eta)));
  }));
}

const LEVEL = { urgent: ['Срочно', 'critical'], recommended: ['Рекомендуем', 'warning'], optional: ['Желательно', 'info'] };

function renderHot(d) {
  const box = $('#hot');
  if (!d.hot_offers.length) { box.replaceChildren(empty('Сейчас ничего не портится — продвигать нечего', true)); return; }
  box.replaceChildren(...limited('hot', d.hot_offers, 3, o => {
    const [label, cls] = LEVEL[o.level];
    const top = o.ingredients[0];
    const extra = o.ingredients.length - 1;
    return h('div', { class: 'row' },
      h('div', { class: 'row-main' },
        h('div', { class: 'row-title' }, o.name, ' ', h('span', { class: 'chip ' + cls }, label)),
        h('div', { class: 'row-sub' }, `${top.name} испортится через `, countdown(d.now_ts + top.hours_left * HOUR),
          extra > 0 ? ` и ещё ${extra} продукт${extra === 1 ? '' : extra < 5 ? 'а' : 'ов'}` : ''),
        details(`hot:${o.dish_id}`, 'Почему это блюдо?', h('ul', { class: 'why' },
          h('li', null, `Приоритет ${o.priority} из 100`),
          o.reasons.map(r => h('li', null, r))))),
      h('button', { class: 'btn small ghost', onclick: () => addToCart(o.dish_id) }, 'В заказ'));
  }));
}

function renderExpiring(d) {
  const box = $('#expiring');
  if (!d.expiring.length) { box.replaceChildren(empty('Партий с приближающимся сроком нет', true)); return; }
  box.replaceChildren(...limited('exp', d.expiring, 4, b =>
    h('div', { class: 'row' },
      h('div', { class: 'row-main' },
        h('div', { class: 'row-title' }, b.product, h('span', { class: 'muted' }, ` · партия №${b.id}`)),
        h('div', { class: 'row-sub' }, `${fmtQty(b.quantity)} ${b.unit}`,
          b.dishes.length ? ` · пойдёт в: ${b.dishes.slice(0, 2).join(', ')}${b.dishes.length > 2 ? ' и др.' : ''}` : ' · нет блюд с этим продуктом')),
      h('div', { class: 'row-side' }, countdown(b.expires_ts, { seconds: b.status === 'critical' })))));
}

/* ---------------------------------------------------------------- склад */
function renderStockFilters(d) {
  const all = d.stock.length;
  const expiring = d.stock.filter(p => p.batches.some(b => b.status !== 'ok')).length;
  const low = d.stock.filter(p => p.low).length;
  const opts = [['all', 'Все', all], ['expiring', 'Скоро испортятся', expiring], ['low', 'Мало на складе', low]];
  $('#stock-filters').replaceChildren(...opts.map(([id, label, n]) =>
    h('button', { 'aria-pressed': String(state.stockFilter === id), onclick: () => { state.stockFilter = id; render(); } }, `${label} · ${n}`)));
}

function renderStock(d) {
  const f = state.stockFilter;
  const list = d.stock.filter(p => f === 'all' || (f === 'expiring' ? p.batches.some(b => b.status !== 'ok') : p.low));
  if (!list.length) { $('#stock').replaceChildren(empty('По этому фильтру ничего нет', true)); return; }
  const rows = [];
  for (const p of list) {
    const open = state.expanded.has(p.id);
    const toggle = () => { if (open) state.expanded.delete(p.id); else state.expanded.add(p.id); renderStock(state.data); };
    rows.push(h('tr', {
      class: 'row-toggle' + (open ? ' open' : ''), tabindex: '0', role: 'button', 'aria-expanded': String(open), onclick: toggle,
      onkeydown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } },
    },
      h('td', null, h('span', { class: 'caret' }, '▸'), p.name),
      h('td', { class: 'num' }, `${fmtQty(p.total)} ${p.unit}`, p.low ? [' ', h('span', { class: 'chip warn', title: `Минимум: ${fmtQty(p.min_stock)} ${p.unit}` }, 'мало')] : null),
      h('td', { class: 'num' }, p.nearest_expires_ts ? countdown(p.nearest_expires_ts) : '—'),
      h('td', null, h('span', { class: 'chip ' + p.status }, STATUS_LABEL[p.status] || p.status))));
    if (open) {
      rows.push(h('tr', { class: 'sub-row' }, h('td', { colspan: 4 },
        p.hours_cover != null ? h('div', { class: 'sub-note' }, `При текущем расходе хватит примерно на ${fmtDur(p.hours_cover * HOUR)}`) : null,
        p.batches.length
          ? h('table', { class: 'sub-tbl' }, p.batches.map(b =>
            h('tr', null,
              h('td', null, `Партия №${b.id}`, h('span', { class: 'muted' }, ` · ${b.delivery_number}`)),
              h('td', { class: 'num' }, `${fmtQty(b.quantity)} из ${fmtQty(b.quantity_initial)} ${b.unit}`),
              h('td', { style: 'width:110px' }, h('div', { class: 'bar ' + b.status }, h('i', { style: `width:${Math.round(b.fraction_left * 100)}%` }))),
              h('td', { class: 'num' }, countdown(b.expires_ts)))))
          : h('span', { class: 'sub-note' }, 'Партий нет'))));
    }
  }
  $('#stock').replaceChildren(h('div', { class: 'table-wrap' }, h('table', { class: 'tbl' },
    h('thead', null, h('tr', null, h('th', null, 'Продукт'), h('th', { class: 'num' }, 'Остаток'),
      h('th', { class: 'num' }, 'Ближайший срок'), h('th', null, 'Состояние'))),
    h('tbody', null, rows))));
}

/* ---------------------------------------------------------------- поставки */
const PRIO = { critical: ['Срочно', 'critical'], high: ['Скоро', 'warning'], normal: ['По плану', 'info'] };

function renderSupply(d) {
  const box = $('#supply');
  if (!d.supply.length) { box.replaceChildren(empty('Запасов достаточно — заказывать ничего не нужно', true)); return; }
  box.replaceChildren(...limited('supply', d.supply, 5, s => {
    const [label, cls] = PRIO[s.priority];
    return h('div', { class: 'row' },
      h('div', { class: 'row-main' },
        h('div', { class: 'row-title' }, s.name, ' ', h('span', { class: 'chip ' + cls }, label)),
        h('div', { class: 'row-sub' }, `Заказать ${fmtQty(s.suggested_qty)} ${s.unit} · ${s.reasons[0]}`),
        s.reasons.length > 1 ? details(`sup:${s.product_id}`, 'Почему столько?', h('ul', { class: 'why' }, s.reasons.slice(1).map(r => h('li', null, r)))) : null),
      h('button', { class: 'btn small ghost', onclick: () => prefillDelivery([s.product_id]) }, 'В поставку'));
  }));
}

function productById(id) { return state.products.find(p => p.id === Number(id)); }

function defaultShelf(p) {
  const hrs = p.default_shelf_life_hours;
  return hrs % 24 === 0 ? { shelf: String(hrs / 24), shelfUnit: 'd' } : { shelf: String(hrs), shelfUnit: 'h' };
}

function newRow(pid, qty) {
  const p = productById(pid) || state.products[0];
  return { pid: p.id, qty: qty != null ? String(qty) : '', ...defaultShelf(p) };
}

function prefillDelivery(productIds) {
  const supply = new Map(state.data.supply.map(s => [s.product_id, s]));
  for (const pid of productIds) {
    const p = productById(pid);
    if (!p) continue;
    const qty = supply.get(pid)?.suggested_qty ?? p.pack_size;
    const existing = state.delivery.rows.find(r => r.pid === pid);
    if (existing) existing.qty = String(qty);
    else {
      const blank = state.delivery.rows.find(r => !r.qty);   // пустая строка по умолчанию — заменяем её
      if (blank && state.delivery.rows.length === 1) state.delivery.rows[0] = newRow(pid, qty);
      else state.delivery.rows.push(newRow(pid, qty));
    }
  }
  go('supply', { scroll: false });
  renderDeliveryForm();
  $('#card-delivery').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function renderDeliveryForm() {
  const f = state.delivery;
  if (!state.products.length) { $('#delivery-form').replaceChildren(empty('Справочник продуктов пуст')); return; }
  if (!f.rows.length) f.rows.push(newRow(state.products[0].id));
  const rows = f.rows.map((r, i) => {
    const p = productById(r.pid);
    return h('div', { class: 'drow' },
      h('select', { 'aria-label': 'Продукт', onchange: e => { Object.assign(r, { pid: Number(e.target.value) }, defaultShelf(productById(e.target.value))); renderDeliveryForm(); } },
        state.products.map(x => h('option', { value: x.id, selected: x.id === r.pid }, x.name))),
      h('input', { type: 'number', min: '0', step: 'any', placeholder: `Сколько, ${p.unit}`, 'aria-label': 'Количество', value: r.qty, oninput: e => { r.qty = e.target.value; } }),
      h('div', { class: 'shelf' },
        h('input', { type: 'number', min: '0', step: 'any', placeholder: 'Годен', 'aria-label': 'Срок хранения', value: r.shelf, oninput: e => { r.shelf = e.target.value; } }),
        h('select', { 'aria-label': 'Единица срока', onchange: e => { r.shelfUnit = e.target.value; } },
          h('option', { value: 'd', selected: r.shelfUnit === 'd' }, 'дн'), h('option', { value: 'h', selected: r.shelfUnit === 'h' }, 'ч'))),
      h('button', { type: 'button', class: 'x', 'aria-label': 'Убрать позицию', title: 'Убрать', onclick: () => { f.rows.splice(i, 1); renderDeliveryForm(); } }, '×'));
  });
  $('#delivery-form').replaceChildren(h('div', { class: 'form' },
    h('div', { class: 'drow head' }, h('span', null, 'Продукт'), h('span', null, 'Количество'), h('span', null, 'Срок годности'), h('span')),
    rows,
    h('input', { type: 'text', maxlength: '40', placeholder: 'Номер накладной (необязательно)', 'aria-label': 'Номер поставки', value: f.number, oninput: e => { f.number = e.target.value; } }),
    h('div', { class: 'actions' },
      h('button', { type: 'button', class: 'btn ghost', onclick: () => { f.rows.push(newRow(state.products[0].id)); renderDeliveryForm(); } }, '+ Ещё продукт'),
      h('button', { type: 'button', class: 'btn', onclick: submitDelivery }, 'Принять поставку'))));
}

async function submitDelivery() {
  const f = state.delivery;
  const items = [];
  for (const [i, r] of f.rows.entries()) {
    const qty = Number(r.qty), shelf = Number(r.shelf);
    if (!(qty > 0)) { toast(`Строка ${i + 1}: укажите количество больше нуля`, 'bad'); return; }
    if (!(shelf > 0)) { toast(`Строка ${i + 1}: укажите срок годности`, 'bad'); return; }
    items.push({ product_id: r.pid, quantity: qty, [r.shelfUnit === 'd' ? 'shelf_life_days' : 'shelf_life_hours']: shelf });
  }
  const body = { items };
  if (f.number.trim()) body.number = f.number.trim();
  try {
    const d = await api('/api/deliveries', { method: 'POST', body });
    toast(`Поставка ${d.number} принята`, 'ok');
    state.delivery = { number: '', rows: [] };
    renderDeliveryForm();
  } catch (e) {
    toast(e.message, 'bad');
  }
  refresh();
}

/* ---------------------------------------------------------------- журнал и итоги */
function renderEvents(d) {
  $('#events').replaceChildren(...(d.events.length
    ? d.events.map(e => h('li', { class: 'k-' + e.kind }, h('time', null, fmtTime(e.ts * 1000)), h('span', null, e.message)))
    : [h('li', null, h('span', { class: 'hint' }, 'Пока ничего не происходило. Оформите заказ или примите поставку — события появятся здесь.'))]));
}

function renderRecentOrders(d) {
  const list = d.events.filter(e => e.kind === 'order' || e.kind === 'rejected').slice(0, 8);
  $('#recent-orders').replaceChildren(...(list.length
    ? list.map(e => h('li', { class: 'k-' + e.kind }, h('time', null, fmtTime(e.ts * 1000)), h('span', null, e.message)))
    : [h('li', null, h('span', { class: 'hint' }, 'Заказов пока не было. Оформите первый слева — он появится здесь.'))]));
}

function renderAnalytics(d) {
  const a = d.analytics;
  const maxShare = Math.max(0.01, ...a.expired.map(x => x.waste_share));
  const maxScore = Math.max(1, ...a.deficits.map(x => x.score));
  $('#analytics').replaceChildren(
    h('div', { class: 'pills' },
      h('div', { class: 'pill' }, h('b', null, a.orders_accepted), 'заказов выполнено'),
      h('div', { class: 'pill' }, h('b', null, a.orders_rejected), 'отказов из-за нехватки'),
      h('div', { class: 'pill' }, h('b', null, a.expired.reduce((n, x) => n + x.batches, 0)), 'партий списано по сроку')),
    h('h3', null, 'Что чаще всего портится'),
    a.expired.length ? a.expired.map(x =>
      h('div', { class: 'an-row' }, h('span', null, x.name),
        h('div', { class: 'bar critical', title: `Списано ${Math.round(x.waste_share * 100)}% от всего использованного` },
          h('i', { style: `width:${Math.round(x.waste_share / maxShare * 100)}%` })),
        h('span', { class: 'hint' }, `${fmtQty(x.quantity)} ${x.unit}`)))
      : empty('Списаний по сроку не было', true),
    h('h3', null, 'Чего чаще всего не хватает'),
    a.deficits.length ? a.deficits.map(x =>
      h('div', { class: 'an-row' }, h('span', null, x.name),
        h('div', { class: 'bar warning' }, h('i', { style: `width:${Math.round(x.score / maxScore * 100)}%` })),
        h('span', { class: 'hint' }, `${x.rejected_orders} отказ. · ${x.blocked_dishes} блюд`)))
      : empty('Нехватки не было', true));
}

/* ---------------------------------------------------------------- заказ */
function addToCart(dishId) {
  const dish = state.data.menu.find(x => x.id === dishId);
  if (!dish || dish.available_portions < 1) return;
  state.cart[dishId] = Math.min((state.cart[dishId] || 0) + 1, dish.available_portions, 99);
  state.orderError = null;
  go('order');
}

function setCart(dishId, qty) {
  if (qty <= 0) delete state.cart[dishId]; else state.cart[dishId] = qty;
  state.orderError = null;
  renderOrderForm(state.data);
}

function renderOrderForm(d) {
  // убираем из корзины то, что стало недоступно
  for (const id of Object.keys(state.cart)) {
    const dish = d.menu.find(x => x.id === Number(id));
    if (!dish || dish.available_portions < 1) delete state.cart[id];
    else if (state.cart[id] > dish.available_portions) state.cart[id] = dish.available_portions;
  }
  const menu = [...d.menu].sort((a, b) => (b.available_portions > 0) - (a.available_portions > 0));
  const total = d.menu.reduce((s, x) => s + (state.cart[x.id] || 0) * x.price, 0);
  const count = Object.values(state.cart).reduce((a, b) => a + b, 0);
  const err = state.orderError;
  $('#order-form').replaceChildren(h('div', { class: 'form' },
    menu.map(x => {
      const q = state.cart[x.id] || 0, off = x.available_portions < 1;
      return h('div', { class: 'dish-row' + (off ? ' off' : '') },
        h('div', null, h('div', { class: 'dish-name' }, x.name),
          h('div', { class: 'dish-meta' }, off ? `Нет в наличии: ${x.limiting || 'ингредиенты'}` : `${fmtQty(x.price)} ₽`)),
        off ? h('span', { class: 'chip bad' }, 'стоп-лист')
          : h('div', { class: 'stepper' },
            h('button', { type: 'button', 'aria-label': 'Меньше', disabled: q < 1, onclick: () => setCart(x.id, q - 1) }, '−'),
            h('output', null, q),
            h('button', { type: 'button', 'aria-label': 'Больше', disabled: q >= x.available_portions, onclick: () => setCart(x.id, q + 1) }, '+')));
    }),
    err ? h('div', { class: 'error-box' }, err.message,
      err.missing ? h('ul', null, err.missing.map(m => h('li', null, `${m.name}: не хватает ${fmtQty(m.missing)} ${m.unit}`))) : null) : null,
    h('div', { class: 'order-total' }, h('span', null, count ? `Итого: ${fmtQty(total)} ₽ · ${count} порц.` : 'Выберите блюда'),
      h('button', { class: 'btn', disabled: !count, onclick: submitOrder }, 'Оформить заказ'))));
}

async function submitOrder() {
  const items = Object.entries(state.cart).map(([dish_id, quantity]) => ({ dish_id: Number(dish_id), quantity }));
  try {
    await api('/api/orders', { method: 'POST', body: { items } });
    state.cart = {};
    state.orderError = null;
    toast('Заказ оформлен, продукты списаны со склада', 'ok');
  } catch (e) {
    if (e.status === 409) state.orderError = { message: 'Не хватает продуктов для этого заказа:', missing: e.info?.missing };
    else toast(e.message, 'bad');
  }
  await refresh();
  if (state.orderError) renderOrderForm(state.data);
}

/* ---------------------------------------------------------------- время и демо */
function tickClock() {
  if (!state.data) return;
  $('#clock').textContent = fmtDateTime(simNowMs());
  $('#shifted').hidden = Math.abs(state.offset) < 60;
  let expired = false;
  document.querySelectorAll('.cd[data-exp]').forEach(el => {
    paintCountdown(el);
    if (Number(el.dataset.exp) - simNowMs() / 1000 <= 0) expired = true;
  });
  if (expired) scheduleRefresh();   // сервер списал просрочку — подтягиваем свежие данные
}

function renderGen() {
  const g = state.gen;
  $('#gen-toggle').textContent = g.running ? '■ Остановить' : '▶ Запустить';
  $('#gen-toggle').className = 'btn small' + (g.running ? ' stop' : '');
  $('#gen-scale').value = String(g.time_scale);
  $('#gen-scale').disabled = g.running;
}

async function loadGen() {
  try { state.gen = await api('/api/generator'); renderGen(); } catch (e) { console.error(e); }
}

function bindControls() {
  document.querySelectorAll('[data-advance]').forEach(b => b.addEventListener('click', async () => {
    try { await api('/api/time/advance', { method: 'POST', body: { hours: Number(b.dataset.advance) } }); toast(`Время перемотано: ${b.textContent}`); }
    catch (e) { toast(e.message, 'bad'); }
    refresh();
  }));
  $('#time-reset').addEventListener('click', async () => {
    try { await api('/api/time/reset', { method: 'POST', body: {} }); toast('Часы вернулись на реальное время. Списанное по сроку не восстанавливается — для этого «Сбросить данные».'); }
    catch (e) { toast(e.message, 'bad'); }
    refresh();
  });
  $('#demo-reset').addEventListener('click', async () => {
    if (!confirm('Очистить склад и загрузить демонстрационные данные заново? Все текущие данные будут удалены.')) return;
    try {
      await api('/api/demo/reset', { method: 'POST', body: {} });
      state.cart = {}; state.orderError = null; state.expanded.clear(); state.open.clear(); state.showAll = {};
      state.products = await api('/api/products');
      state.delivery = { number: '', rows: [] };
      $('#delivery-form').replaceChildren();
      await loadGen();
      toast('Данные сброшены к исходному состоянию', 'ok');
    } catch (e) { toast(e.message, 'bad'); }
    refresh();
  });
  $('#gen-toggle').addEventListener('click', async () => {
    try {
      state.gen = state.gen.running
        ? await api('/api/generator/stop', { method: 'POST', body: {} })
        : await api('/api/generator/start', { method: 'POST', body: { time_scale: Number($('#gen-scale').value) } });
      renderGen();
    } catch (e) { toast(e.message, 'bad'); }
    refresh();
  });
  // меню «Демо» закрывается кликом вне его и по Esc
  document.addEventListener('click', e => { const d = $('#demo'); if (d.open && !d.contains(e.target)) d.open = false; });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') $('#demo').open = false; });
  window.addEventListener('hashchange', () => { const t = location.hash.slice(1); if (t !== state.tab) go(t, { scroll: false }); });
}

/* ---------------------------------------------------------------- тема оформления */
const THEMES = ['light', 'dark', 'green'];

function applyTheme(theme, save) {
  if (!THEMES.includes(theme)) theme = 'light';
  document.documentElement.dataset.theme = theme;
  if (save) { try { localStorage.setItem('theme', theme); } catch { /* хранилище недоступно — не страшно */ } }
  document.querySelectorAll('[data-theme-set]').forEach(b =>
    b.setAttribute('aria-pressed', String(b.dataset.themeSet === theme)));
}

function bindThemes() {
  applyTheme(document.documentElement.dataset.theme, false);
  document.querySelectorAll('[data-theme-set]').forEach(b =>
    b.addEventListener('click', () => applyTheme(b.dataset.themeSet, true)));
}

/* ---------------------------------------------------------------- SSE */
function setLive(on) {
  const el = $('#live');
  el.classList.toggle('on', on);
  $('span', el).textContent = on ? 'онлайн' : 'нет связи';
}

function connect() {
  const es = new EventSource('/api/events');
  es.addEventListener('hello', () => { setLive(true); scheduleRefresh(); loadGen(); });
  es.addEventListener('changed', () => scheduleRefresh());
  es.onerror = () => setLive(false);
}

/* ---------------------------------------------------------------- старт */
(async function init() {
  const t = location.hash.slice(1);
  if (TABS.some(x => x.id === t)) state.tab = t;
  bindThemes();
  bindControls();
  try {
    state.products = await api('/api/products');
    await refresh();
    await loadGen();
  } catch (e) {
    toast('Не удалось загрузить данные: ' + e.message, 'bad');
  }
  if (!location.search.includes('nosse')) connect();   // ?nosse — для автотестов интерфейса
  setInterval(tickClock, 1000);
  setInterval(loadGen, 5000);
})();
