// The frame around every page after the sign-in. In this order it
//   1. asks the API who is signed in; nobody: off to the sign-in page,
//   2. draws the menu and the heading in the words of the signed-in role,
//   3. fetches the page's data and puts the view (public/views/) into a frame of its own.
// The views are the ones of the Streamlit app and find their data in this page
// (window.offpeakData). Nothing is worked out here: all numbers come from the API.
'use strict';

const STREAMLIT = 'https://offpeak.streamlit.app';  // pages that have not moved yet open there
const TZ = 'Europe/Berlin';
const $ = id => document.getElementById(id);

// ── What differs between the pages ─────────────────────────────────────────
const PAGES = {
  dashboard: {
    view: 'dashboard', data: '/api/dashboard', wait: 'Looking at the coming hours…',
    eyebrow: me => `${me.site.name} · ${me.site.city} · ${me.site.zone}`,
    title: me => `${greeting()}, ${me.name.split(' ')[0]}`,
    prepare: (d, me) => {
      d.saved_follows = true;
      d.saved_example = me.role === 'home' && !d.saved_measured;  // simulated: the card says so
    },
    after: fillSavings,
  },
  power: {
    // Everybody gets the same prices, kept close to the visitor by Vercel. With the day in the
    // address, yesterday's answer can never be handed out as today's.
    view: 'prices', data: () => `/api/prices?day=${germanDay()}`, wait: 'Loading two years of prices…',
    eyebrow: me => `Day-ahead market · ${me.site.zone}`, title: () => 'Power',
    // still another day, for example because this device's clock is wrong: say which one
    warn: d => d.today === germanDay() ? ''
      : `These are the prices of ${longDay(d.today)}. Where it says "Today", that day is meant.`,
  },
  weather: {
    view: 'weather', data: '/api/weather', wait: 'Loading the forecast…',
    eyebrow: me => `${me.site.city} · DWD ICON via Open-Meteo`, title: () => 'Weather & solar',
    prepare: d => {
      d.meta.now = Math.floor(Date.now() / 1000);
      d.meta.fetched = `${localTime(d.meta.fetched_t)} German time`;
    },
  },
  outlook: {
    view: 'outlook', data: '/api/outlook', wait: 'Offpeak Intelligence is looking at the coming days…',
    eyebrow: me => `Offpeak Intelligence · Day-ahead market · ${me.site.zone}`, title: () => 'Price outlook',
  },
};
const PAGE = PAGES[document.body.dataset.page];

function localTime(seconds) {
  return new Intl.DateTimeFormat('en-GB', {
    timeZone: TZ, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
  }).format(seconds * 1000);
}

// Today in Germany as 2026-12-23, by the clock of this device.
function germanDay() {
  const part = Object.fromEntries(new Intl.DateTimeFormat('en-GB', {
    timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(Date.now()).map(p => [p.type, p.value]));
  return `${part.year}-${part.month}-${part.day}`;
}

// 2026-12-23 as "Wednesday 23 December"; noon, so that no time zone makes it another day
function longDay(day) {
  return new Intl.DateTimeFormat('en-GB', {
    timeZone: TZ, weekday: 'long', day: 'numeric', month: 'long',
  }).format(new Date(`${day}T12:00:00Z`));
}

function greeting() {
  const hour = +new Intl.DateTimeFormat('en-GB', { timeZone: TZ, hour: '2-digit', hourCycle: 'h23' }).format(Date.now());
  return hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
}

// ── Asking the API ─────────────────────────────────────────────────────────
const TROUBLE = 'We could not reach offpeak. Please check your connection and try again.';

// The answer's JSON. Not signed in (any more): goes to the sign-in and never returns.
// Everything else that goes wrong becomes an Error with a sentence for the visitor.
async function ask(path, seconds = 60) {
  let response, body;
  try {
    response = await fetch(path, { signal: AbortSignal.timeout(seconds * 1000) });
    body = await response.json();
  } catch (err) {
    // no network, no answer in time, or an answer that is not ours (an error page of the host)
    throw new Error(response && !response.ok ? 'Something went wrong on our side. Please try again in a few minutes.' : TROUBLE);
  }
  if (response.status === 401) {
    location.replace(`/login/?next=${encodeURIComponent(location.pathname)}`);
    return new Promise(() => {});  // the browser is leaving; nothing after this should run
  }
  if (!response.ok) throw new Error(body.error || TROUBLE);
  return body;
}

// ── Menu ───────────────────────────────────────────────────────────────────
const ICONS = {
  dashboard: '<rect x="3.5" y="3.5" width="7" height="9" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="5" rx="1.5"/><rect x="3.5" y="15.5" width="7" height="5" rx="1.5"/><rect x="13.5" y="11.5" width="7" height="9" rx="1.5"/>',
  site: '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9"/>',
  savings: '<circle cx="12" cy="12" r="8.5"/><path d="M15 8.5a4 4 0 1 0 0 7M7.5 11h5M7.5 13.5h5"/>',
  power: '<path d="M4 20V4M4 20h16"/><path d="M7.5 15.5l3.5-5 3 3 5-7"/>',
  weather: '<circle cx="9" cy="9" r="3.2"/><path d="M9 2.8v1.4M2.8 9h1.4M4.6 4.6l1 1M13.4 4.6l-1 1"/><path d="M9 19.5h8a3.3 3.3 0 0 0 .3-6.6 4.6 4.6 0 0 0-8.8 1.1A2.8 2.8 0 0 0 9 19.5z"/>',
  outlook: '<path d="M4 17c3 0 4-9 8-9"/><path d="M12 8c3 0 4 3 8 3M12 8c3 0 4-3 8-3" stroke-dasharray="2.5 2.5"/><circle cx="12" cy="8" r="1.6"/>',
  planner: '<path d="M5 4v6M5 14v6M12 4v3M12 11v9M19 4v9M19 17v3"/><circle cx="5" cy="12" r="2"/><circle cx="12" cy="9" r="2"/><circle cx="19" cy="15" r="2"/>',
  setup: '<path d="M4 20V10l5 3v-3l5 3V6h6v14z"/>',
  data: '<path d="M5 20v-7M10 20V9M15 20v-5M20 20V5"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.2 2.2M16.2 16.2l2.2 2.2M5.6 18.4l2.2-2.2M16.2 7.8l2.2-2.2"/>',
};

// The same menu as today's app. [icon, title, address]; an address of the Streamlit app opens
// in a new tab and says so. When such a page has moved (phase 3), only its address changes.
const menu = words => [
  ['Overview', [
    ['dashboard', 'Dashboard', '/dashboard/'],
    ['site', words.view, `${STREAMLIT}/site`],
    ['savings', 'Savings', `${STREAMLIT}/savings`],
  ]],
  ['Analytics', [
    ['power', 'Power', '/power/'],
    ['weather', 'Weather & solar', '/weather/'],
    ['outlook', 'Price outlook', '/outlook/'],
    ['planner', words.planner, `${STREAMLIT}/cockpit`],
  ]],
  ['Setup', [
    ['setup', words.setup, `${STREAMLIT}/components`],
    ['data', 'My data', `${STREAMLIT}/my_data`],
    ['settings', 'Settings', `${STREAMLIT}/settings`],
  ]],
];

// An element with text. Text from the API only ever goes in this way, never as HTML.
function make(tag, text, cls) {
  const el = document.createElement(tag);
  if (text) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function drawMenu(me) {
  const nav = $('menu');
  nav.replaceChildren();
  for (const [group, links] of menu(me.words)) {
    nav.append(make('h2', group));
    for (const [icon, title, href] of links) {
      const a = make('a');
      a.href = href;
      a.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[icon]}</svg>`;
      a.append(make('span', title));
      if (href.startsWith('https:')) {
        a.target = '_blank'; a.rel = 'noopener';
        a.title = 'Opens in the current app (its own sign-in)';
        const away = make('span', '↗', 'away');
        away.setAttribute('aria-label', 'opens in the current app');
        a.append(away);
      } else if (icon === document.body.dataset.page) {
        a.setAttribute('aria-current', 'page');
      }
      nav.append(a);
    }
  }
  const who = make('div', '', 'who');
  who.append(make('b', me.name), make('small', `Signed in until ${localTime(me.until_t)}`));
  who.title = me.email;
  const out = make('button', 'Sign out');
  out.type = 'button';
  out.addEventListener('click', () => signOut(out));
  $('account').replaceChildren(who, out);
}

async function signOut(button) {
  button.disabled = true;
  try {
    const response = await fetch('/api/sign-out', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      signal: AbortSignal.timeout(20000),
    });
    if (!response.ok) throw new Error();
    location.replace('/');
  } catch (err) {  // say so: the person may be about to leave a shared computer
    button.disabled = false;
    button.textContent = 'Not signed out. Try again';
  }
}

function openMenu(open) {
  document.body.classList.toggle('menu-open', open);
  $('burger').setAttribute('aria-expanded', String(open));
}
$('burger').addEventListener('click', () => openMenu(!document.body.classList.contains('menu-open')));
document.addEventListener('keydown', e => { if (e.key === 'Escape') openMenu(false); });
document.querySelector('main').addEventListener('click', () => openMenu(false));

// ── Heading, messages and the view ─────────────────────────────────────────
function live(ok) {
  $('badge').textContent = ok ? 'Live data' : 'Data unavailable';
  $('badge').classList.toggle('off', !ok);
  $('badge').hidden = false;
}

function wait(sentence) {
  const p = make('p', sentence, 'wait');
  p.setAttribute('role', 'status');
  $('view').replaceChildren(p);
}

function showProblem(sentence) {
  if (PAGE.eyebrow && !$('heading').hidden) live(false);
  notice('');
  const box = make('div', '', 'message');
  box.setAttribute('role', 'alert');
  const again = make('button', 'Try again', 'button');
  again.type = 'button';
  again.addEventListener('click', start);
  box.append(make('h2', 'Not available right now'), make('p', sentence), again);
  $('view').replaceChildren(box);
}

// Called by the view itself if its script fails (scripts/build_pages.py: DATA).
window.viewFailed = () => showProblem('This page could not be drawn. Please try again.');

// While the database is down the site's own components cannot be read; the API then answers for
// the demo site and says so, and so must we. The measurements can also be missing alone; only
// the dashboard uses them.
function whoseNumbers(data, me) {
  const site = data.site || {};
  if (site.components_from === 'unavailable' || site.machines_from === 'unavailable') {
    return `Your saved ${me.words.site} and ${me.words.machines} cannot be loaded right now. What you see is calculated with example values, not with your own.`;
  }
  if (site.measurements_from === 'unavailable' && 'saved_measured' in data) {
    return 'Your measurements cannot be loaded right now. Consumption and savings are simulated, not measured.';
  }
  return '';
}

function notice(sentence) {
  $('notice').textContent = sentence;
  $('notice').hidden = !sentence;
}

function showView(data) {
  window.offpeakData = data;
  const frame = make('iframe');
  frame.title = document.title;
  frame.src = `/views/${PAGE.view}.html`;
  $('view').replaceChildren(frame);
  return frame;
}

// The dashboard's "Saved in the last 30 days" takes seconds, so it comes after the page.
async function fillSavings(frame, data) {
  let saved = null, state = 'failed';
  try {
    const answer = await ask('/api/savings?days=30');
    // If the database went away since the page was loaded, this saving is the demo site's and
    // must not stand next to the visitor's own plan. (Was it away before, the notice says so.)
    const same = ['components_from', 'measurements_from'].every(k => answer.site[k] === data.site[k])
      && answer.measured === data.saved_measured;
    if (same) { saved = answer.summary; state = 'ready'; }
  } catch (err) { /* the tile then says that it is not available */ }
  data.saved = saved; data.saved_state = state;  // in case the view has not started yet
  const show = frame.contentWindow && frame.contentWindow.showSaved;
  if (show) show(saved, state);
}

async function start() {
  wait(PAGE.wait);
  try {
    // both at once; whoever is not signed in is sent away by the first answer
    const answers = [ask('/api/me', 30), ask(typeof PAGE.data === 'function' ? PAGE.data() : PAGE.data)];
    answers[1].catch(() => {});  // looked at below, after the menu is there
    const me = await answers[0];
    drawMenu(me);
    $('eyebrow').textContent = PAGE.eyebrow(me);
    $('title').textContent = PAGE.title(me);
    $('badge').hidden = true;
    $('heading').hidden = false;
    const data = await answers[1];
    if (PAGE.prepare) PAGE.prepare(data, me);
    live(true);
    notice((PAGE.warn && PAGE.warn(data)) || whoseNumbers(data, me));
    const frame = showView(data);
    if (PAGE.after) PAGE.after(frame, data);
  } catch (err) {
    showProblem(err.message);
  }
}

// "Back" after signing out: browsers show a page again as it was left. Load it anew, so it
// asks again who is signed in.
addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
start();
