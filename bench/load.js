// Load Bear load test (k6).
//
// Every virtual user (VU) is one person browsing the event calendar with
// think-time between actions, roughly 0.1-0.2 requests/second each.
// A submission's score is the highest VU count that passes a 5-minute hold.
//
//   k6 run -e BASE_URL=http://10.0.0.5 -e VUS=2000 bench/load.js
//
// A run is ramp-up, hold, ramp-down. Only requests sent during the hold count
// towards the thresholds and the numbers printed at the end, so a server isn't
// judged on its first seconds after a cold start, and a short probe measures
// the same thing as a long one.
//
// Env: BASE_URL (http://127.0.0.1:3000), VUS (100), RAMP_UP (60s),
//      DURATION (5m, the hold), RAMP_DOWN (30s),
//      TOKENS (../seed/tokens.json, relative to this file),
//      VU_OFFSET (0; with several load generators, each starts at a different token)
import http from 'k6/http';
import { check, sleep } from 'k6';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';

const BASE = (__ENV.BASE_URL || 'http://127.0.0.1:3000').replace(/\/$/, '');
const VUS = parseInt(__ENV.VUS || '100', 10);
const RAMP_UP = __ENV.RAMP_UP || '60s';
const DURATION = __ENV.DURATION || '5m';
const RAMP_DOWN = __ENV.RAMP_DOWN || '30s';
const VU_OFFSET = parseInt(__ENV.VU_OFFSET || '0', 10);

// "90s", "5m", "1m30s" -> milliseconds
function ms(spec) {
  let total = 0;
  const re = /([0-9.]+)(ms|s|m|h)/g;
  let m;
  while ((m = re.exec(spec)) !== null) {
    total += parseFloat(m[1]) * { ms: 1, s: 1000, m: 60000, h: 3600000 }[m[2]];
  }
  if (!total) throw new Error(`bad duration: ${spec}`);
  return total;
}
const HOLD_FROM = ms(RAMP_UP);
const HOLD_MS = ms(DURATION);
const HOLD_TO = HOLD_FROM + HOLD_MS;

const tokens = new SharedArray('tokens', () => JSON.parse(open(__ENV.TOKENS || '../seed/tokens.json')));

const CITIES = ['newark', 'new-york', 'jersey-city', 'philadelphia', 'boston', 'chicago', 'austin',
  'seattle', 'denver', 'atlanta', 'toronto', 'london', 'berlin', 'tokyo', 'sao-paulo', 'lagos'];

// NOTE: 409 "event is full" is a normal answer, not a failure
http.setResponseCallback(http.expectedStatuses(200, 201, 409));

export const options = {
  scenarios: {
    users: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: RAMP_UP, target: VUS },
        { duration: DURATION, target: VUS },
        { duration: RAMP_DOWN, target: 0 },
      ],
      gracefulRampDown: '5s',
      gracefulStop: '5s',
    },
  },
  thresholds: {
    'http_req_duration{phase:hold}': ['p(95)<500', 'p(99)<1000'],
    'http_req_failed{phase:hold}': ['rate<0.01'],
    'http_reqs{phase:hold}': ['count>0'],
  },
  summaryTrendStats: ['avg', 'med', 'p(95)', 'p(99)', 'max'],
  discardResponseBodies: false,
};

function phase() {
  const t = exec.instance.currentTestRunDuration;
  return t < HOLD_FROM ? 'ramp' : t < HOLD_TO ? 'hold' : 'down';
}
const tag = (name) => ({ name, phase: phase() });

const rand = (lo, hi) => lo + Math.random() * (hi - lo);
const pick = (xs) => xs[Math.floor(Math.random() * xs.length)];

const mine = [];

function json(res) {
  try { return res.json(); } catch (_) { return null; }
}

export default function () {
  const me = tokens[(exec.vu.idInTest - 1 + VU_OFFSET) % tokens.length];
  const auth = { Authorization: `Bearer ${me.token}` };

  if (exec.vu.iterationInScenario === 0) sleep(rand(0, 5));

  // 1. Browse the calendar: 70% everything, 30% one city
  const listUrl = Math.random() < 0.3 ? `${BASE}/events?city=${pick(CITIES)}` : `${BASE}/events`;
  let res = http.get(listUrl, { tags: tag('GET /events') });
  let page = res.status === 200 ? json(res) : null;
  if (!check(res, { 'list 200': () => page !== null && Array.isArray(page.events) })) {
    sleep(rand(3, 7));
    return;
  }
  sleep(rand(2, 6));

  // 2. 35%: scroll to the next page
  if (page.next_after && Math.random() < 0.35) {
    const sep = listUrl.includes('?') ? '&' : '?';
    res = http.get(`${listUrl}${sep}after=${page.next_after}`, { tags: tag('GET /events?after') });
    const next = res.status === 200 ? json(res) : null;
    check(res, { 'next page 200': () => next !== null });
    if (next && next.events.length) page = next;
    sleep(rand(2, 6));
  }
  if (!page.events.length) {
    sleep(rand(5, 15));
    return;
  }

  // 3. Open one event
  const ev = pick(page.events);
  res = http.get(`${BASE}/events/${ev.id}`, { tags: tag('GET /events/:id') });
  check(res, { 'detail 200': (r) => r.status === 200 });
  sleep(rand(3, 8));

  // 4. 15%: RSVP. 4%: cancel one of my tickets
  const roll = Math.random();
  if (roll < 0.15) {
    res = http.put(`${BASE}/events/${ev.id}/rsvp`, null, { headers: auth, tags: tag('PUT /events/:id/rsvp') });
    check(res, { 'rsvp 200/201/409': (r) => r.status === 200 || r.status === 201 || r.status === 409 });
    if (res.status === 201) mine.push(ev.id);
    sleep(rand(1, 3));
  } else if (roll < 0.19 && mine.length) {
    const id = mine.splice(Math.floor(Math.random() * mine.length), 1)[0];
    res = http.del(`${BASE}/events/${id}/rsvp`, null, { headers: auth, tags: tag('DELETE /events/:id/rsvp') });
    check(res, { 'cancel 200': (r) => r.status === 200 });
    sleep(rand(1, 3));
  }

  // 5. 10%: look at my tickets
  if (Math.random() < 0.10) {
    res = http.get(`${BASE}/me/tickets`, { headers: auth, tags: tag('GET /me/tickets') });
    check(res, { 'tickets 200': (r) => r.status === 200 });
    sleep(rand(2, 5));
  }

  // 6. 1%: host an event
  if (Math.random() < 0.01) {
    const day = String(1 + Math.floor(Math.random() * 28)).padStart(2, '0');
    const month = String(1 + Math.floor(Math.random() * 12)).padStart(2, '0');
    const body = JSON.stringify({
      title: `${me.handle} hosts vu${exec.vu.idInTest + VU_OFFSET} it${exec.vu.iterationInScenario}`,
      city: pick(CITIES),
      starts_at: `2027-${month}-${day}T18:00:00.000Z`,
      capacity: pick([20, 50, 100, 250]),
    });
    res = http.post(`${BASE}/events`, body, {
      headers: { ...auth, 'Content-Type': 'application/json' },
      tags: tag('POST /events'),
    });
    check(res, { 'create 201': (r) => r.status === 201 });
  }

  sleep(rand(5, 15));
}

export function handleSummary(data) {
  const m = data.metrics;
  const dur = (m['http_req_duration{phase:hold}'] || {}).values || {};
  const failed = (m['http_req_failed{phase:hold}'] || {}).values || {};
  const reqs = (m['http_reqs{phase:hold}'] || {}).values || {};
  const all = (m.http_req_duration || {}).values || {};
  const f = (v) => `${(v || 0).toFixed(2)}ms`;
  const count = reqs.count || 0;
  const lines = [
    '',
    `  hold: ${VUS} users for ${DURATION} (after ${RAMP_UP} ramp-up)`,
    `     http_req_duration..............: avg=${f(dur.avg)} med=${f(dur.med)} p(95)=${f(dur['p(95)'])} p(99)=${f(dur['p(99)'])} max=${f(dur.max)}`,
    `     http_req_failed................: ${((failed.rate || 0) * 100).toFixed(2)}% ${failed.passes || 0} out of ${count}`,
    `     http_reqs......................: ${count} ${(count / (HOLD_MS / 1000)).toFixed(1)}/s`,
    '',
    `  whole run, ramps included: p95=${f(all['p(95)'])} p99=${f(all['p(99)'])} max=${f(all.max)}`,
    '',
  ];
  for (const name of Object.keys(m)) {
    for (const [expr, t] of Object.entries(m[name].thresholds || {})) {
      if (name.startsWith('http_reqs')) continue;
      lines.push(`  ${t.ok ? 'ok  ' : 'FAIL'} ${name} ${expr}`);
    }
  }
  lines.push('');
  return { stdout: lines.join('\n') };
}
