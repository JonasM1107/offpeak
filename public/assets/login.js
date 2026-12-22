// The sign-in page: choose a role, then email and password. The API checks them and sets the
// cookie (server/signin.py); this script never sees the token.
'use strict';

const $ = id => document.getElementById(id);
const LABELS = Object.fromEntries([...document.querySelectorAll('[data-role]')].map(
  b => [b.dataset.role, b.parentElement.querySelector('h3').textContent]));

// Where to go afterwards. The address may be written by anybody (a link in a mail), so only
// our own pages count; anything else leads to the dashboard, never to another site.
const PAGES = ['/dashboard/', '/power/', '/weather/', '/outlook/'];
// Vercel shows a page with and without the last slash (/power, /power/): both mean the same.
const wanted = (new URLSearchParams(location.search).get('next') || '').replace(/\/?$/, '/');
const next = PAGES.includes(wanted) ? wanted : '/dashboard/';

let role = null;

function show(step) {
  $('wait').hidden = true;
  $('roles').hidden = step !== 'roles';
  $('login').hidden = step !== 'login';
}

function problem(sentence) {
  $('problem').textContent = sentence;
  $('problem').hidden = !sentence;
}

document.querySelectorAll('[data-role]').forEach(b => b.addEventListener('click', () => {
  role = b.dataset.role;
  $('chosen').textContent = LABELS[role];
  problem('');
  show('login');
  $('email').focus();
}));

$('change').addEventListener('click', () => { $('password').value = ''; show('roles'); });

$('form').addEventListener('submit', async e => {
  e.preventDefault();
  problem('');
  $('submit').disabled = true;
  $('submit').textContent = 'Signing in…';
  try {
    const response = await fetch('/api/sign-in', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: $('email').value, password: $('password').value, role }),
      signal: AbortSignal.timeout(30000),
    });
    if (response.ok) { location.replace(next); return; }  // the button stays off until then
    const body = await response.json().catch(() => ({}));
    problem(body.error || 'Something went wrong on our side. Please try again in a few minutes.');
    if (response.status === 401) { $('password').value = ''; $('password').focus(); }
  } catch (err) {
    problem('We could not reach offpeak. Please check your connection and try again.');
  }
  $('submit').disabled = false;
  $('submit').textContent = 'Sign in';
});

// Signed in already: straight on. While that is being asked, the page shows a short wait.
(async () => {
  try {
    const response = await fetch('/api/me', { signal: AbortSignal.timeout(5000) });
    if (response.ok) { location.replace(next); return; }
  } catch (err) { /* then the sign-in is shown, and says what is wrong if it still is */ }
  show('roles');
})();

// Brought back by the browser's "Back": start fresh, so no typed password is left standing.
addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
