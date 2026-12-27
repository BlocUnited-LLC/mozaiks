import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from '@playwright/test';

import {
  assertEveryControlAnswers,
  planStateFixtures,
  PLAN_JOURNEY_RECEIPT_SCHEMA,
  runPlanJourney,
} from '../live-traversal/plan-journey.js';

const origin = 'https://plans.example.test';

// Each fixture page is plain HTML served from a fake origin, so the harness's
// reset (page.goto) reloads it between clicks.
const PAGES = {
  good: `
    <header style="position:fixed;top:0;left:0;right:0;height:60px;background:#fff;z-index:5">Shop</header>
    <main style="padding-top:80px">
      <div role="tablist">
        <button role="tab" id="t1" aria-selected="true" aria-controls="p1">Apps</button>
        <button role="tab" id="t2" aria-selected="false" aria-controls="p2">AI</button>
      </div>
      <div id="p1" role="tabpanel"><a href="/signup">Start free</a>
        <button id="open-dialog">Choose Pro</button>
        <button id="notice">Ask about Team</button>
        <button disabled aria-describedby="why">Current plan</button><p id="why">This is your current plan.</p>
        <details><summary>What is included?</summary><p>Hosting.</p></details>
      </div>
      <div id="p2" role="tabpanel" hidden><button id="ai-notice">Extra AI usage</button></div>
    </main>
    <script>
      const t1 = document.getElementById('t1'), t2 = document.getElementById('t2');
      const p1 = document.getElementById('p1'), p2 = document.getElementById('p2');
      function select(tab) {
        const first = tab === t1;
        t1.setAttribute('aria-selected', String(first)); t2.setAttribute('aria-selected', String(!first));
        p1.hidden = !first; p2.hidden = first;
      }
      t1.onclick = () => select(t1); t2.onclick = () => select(t2);
      document.getElementById('open-dialog').onclick = () => {
        const d = document.createElement('div');
        d.setAttribute('role', 'dialog'); d.setAttribute('aria-labelledby', 'dh');
        d.style.cssText = 'position:fixed;top:100px;left:20px;right:20px;background:#fff;z-index:10;padding:16px';
        d.innerHTML = '<h2 id="dh" tabindex="-1">Checkout: Pro</h2>';
        document.body.appendChild(d); d.querySelector('h2').focus();
      };
      function status(button, text) {
        button.onclick = () => {
          const s = document.createElement('p'); s.setAttribute('role', 'status'); s.tabIndex = -1;
          s.textContent = 'Working…'; s.setAttribute('aria-busy', 'true');
          button.after(s); s.focus();
          setTimeout(() => { s.removeAttribute('aria-busy'); s.textContent = text; }, 300);
        };
      }
      status(document.getElementById('notice'), 'Team is not on sale yet. Nothing has been charged.');
      status(document.getElementById('ai-notice'), 'Extra AI usage is bought from your billing page.');
    </script>`,
  dead: `<main><h1>Plans</h1><button id="dead">Choose Launch</button><a href="/signup">Start free</a></main>`,
  // The staging bug: the request form opens above the cards, off screen, and never takes focus.
  offscreen: `
    <main>
      <section id="form" aria-label="Contact sales" hidden><textarea aria-label="Message"></textarea></section>
      <div style="height:2400px"></div>
      <button id="contact">Contact sales</button>
    </main>
    <script>
      window.scrollTo(0, document.body.scrollHeight);
      document.getElementById('contact').onclick = () => { document.getElementById('form').hidden = false; };
    </script>`,
  // Focus moves, but the result sits under a fixed header.
  covered: `
    <header style="position:fixed;top:0;left:0;right:0;height:80px;background:#fff;z-index:5">Shop</header>
    <main style="padding-top:20px">
      <section id="result" aria-labelledby="rh" hidden><h2 id="rh" tabindex="-1">Launch is not on sale yet</h2></section>
      <div style="height:2400px"></div>
      <button id="choose">Choose Launch</button>
    </main>
    <script>
      window.scrollTo(0, document.body.scrollHeight);
      document.getElementById('choose').onclick = () => {
        document.getElementById('result').hidden = false;
        const heading = document.getElementById('rh');
        heading.focus({ preventScroll: true });
        heading.scrollIntoView({ block: 'start' });
      };
    </script>`,
  unexplained: `<main><button disabled>Choose Business</button></main>`,
  // Two buttons with the same label: the first answers, the second is dead.
  duplicates: `
    <main><button id="one">Choose plan</button><button id="two">Choose plan</button></main>
    <script>
      document.getElementById('one').onclick = () => {
        const s = document.createElement('p'); s.setAttribute('role', 'status'); s.tabIndex = -1;
        s.textContent = 'Starter is not on sale yet.'; document.querySelector('main').append(s); s.focus();
      };
    </script>`,
  // Checkout dialogs: one finishes loading, one stays busy forever.
  busydialog: `
    <main><button id="settles">Choose Pro</button><button id="stuck">Choose Max</button></main>
    <script>
      function open(settle) {
        const d = document.createElement('div');
        d.setAttribute('role', 'dialog'); d.setAttribute('aria-label', 'Checkout');
        d.style.cssText = 'position:fixed;top:40px;left:20px;right:20px;background:#fff;z-index:10;padding:16px';
        d.innerHTML = '<p role="status" aria-busy="true" tabindex="-1">Loading checkout…</p>';
        document.body.appendChild(d); d.querySelector('p').focus();
        if (settle) setTimeout(() => { const p = d.querySelector('p'); p.removeAttribute('aria-busy'); p.textContent = 'Card form'; }, 300);
      }
      document.getElementById('settles').onclick = () => open(true);
      document.getElementById('stuck').onclick = () => open(false);
    </script>`,
  stuck: `
    <main><button id="b">Choose Pro</button></main>
    <script>
      document.getElementById('b').onclick = () => {
        const s = document.createElement('p'); s.setAttribute('role', 'status'); s.setAttribute('aria-busy', 'true');
        s.tabIndex = -1; s.textContent = 'Opening checkout…'; document.querySelector('main').append(s); s.focus();
      };
    </script>`,
};

// Controls rendered 400 ms after load, as a page that mounts and then loads its plans: a reset
// must wait for them rather than report them as changed.
PAGES.late = `
    <main id="late"></main>
    <script>
      setTimeout(() => {
        const main = document.getElementById('late');
        main.innerHTML = '<a href="/signup">Start free</a> <button id="late-notice">Ask about Team</button>';
        document.getElementById('late-notice').onclick = () => {
          const s = document.createElement('p');
          s.setAttribute('role', 'status'); s.tabIndex = -1; s.textContent = 'We will be in touch.';
          main.appendChild(s); s.focus();
        };
      }, 400);
    </script>`;

PAGES.empty = '<main><p>Plans are loading.</p></main>';

// The page's main never mounts; only the header link works. It must not pass through the header.
PAGES.noMain = '<header><a href="/signup">Sign up</a></header><div id="app"></div>';

// A tab whose panel loads its data with a request: the dead button appears only once the request
// answers (1.5 s), longer than the document stays quiet. It must still be found.
PAGES.tabFetch = `
    <main>
      <div role="tablist">
        <button role="tab" id="a" aria-selected="true" aria-controls="pa">Apps</button>
        <button role="tab" id="b" aria-selected="false" aria-controls="pb">AI</button>
      </div>
      <div id="pa" role="tabpanel"><a href="/signup">Start free</a></div>
      <div id="pb" role="tabpanel" hidden></div>
    </main>
    <script>
      const a = document.getElementById('a'), b = document.getElementById('b');
      const pa = document.getElementById('pa'), pb = document.getElementById('pb');
      a.onclick = () => { a.setAttribute('aria-selected', 'true'); b.setAttribute('aria-selected', 'false'); pa.hidden = false; pb.hidden = true; };
      b.onclick = () => {
        b.setAttribute('aria-selected', 'true'); a.setAttribute('aria-selected', 'false'); pb.hidden = false; pa.hidden = true;
        fetch('/slow').then(() => { pb.innerHTML = '<button>Extra AI usage</button>'; });
      };
    </script>`;

// A tab that starts its panel's request 700 ms after selection, once the network has looked quiet;
// the dead button arrives with the answer. Both must be quiet when the panel is read.
PAGES.tabLateFetch = `
    <main>
      <div role="tablist">
        <button role="tab" id="a" aria-selected="true" aria-controls="pa">Apps</button>
        <button role="tab" id="b" aria-selected="false" aria-controls="pb">AI</button>
      </div>
      <div id="pa" role="tabpanel"><a href="/signup">Start free</a></div>
      <div id="pb" role="tabpanel" hidden></div>
    </main>
    <script>
      const a = document.getElementById('a'), b = document.getElementById('b');
      const pa = document.getElementById('pa'), pb = document.getElementById('pb');
      a.onclick = () => { a.setAttribute('aria-selected', 'true'); b.setAttribute('aria-selected', 'false'); pa.hidden = false; pb.hidden = true; };
      b.onclick = () => {
        b.setAttribute('aria-selected', 'true'); a.setAttribute('aria-selected', 'false'); pb.hidden = false; pa.hidden = true;
        setTimeout(() => {
          fetch('/slow').then(() => { pb.innerHTML = '<button>Extra AI usage</button>'; });
        }, 700);
      };
    </script>`;

// A control whose label never stops changing: the page never settles.
PAGES.restless = `
    <main><button id="r">Choose plan 0</button></main>
    <script>
      let n = 0;
      setInterval(() => { n += 1; document.getElementById('r').textContent = 'Choose plan ' + n; }, 200);
    </script>`;

// A request that never answers: the page never settles.
PAGES.hanging = `
    <main><button>Choose plan</button></main>
    <script>fetch('/hang');</script>`;

// Work that never decides what the controls show: a clock, an animation, a short status poll and
// an open event stream. The page is ready and its controls are checked.
PAGES.busyButReady = `
    <main id="busy">
      <p id="clock">0</p><div id="spinner"></div>
      <a href="/signup">Start free</a> <button id="notice">Ask about Team</button>
    </main>
    <script>
      let t = 0;
      setInterval(() => { t += 1; document.getElementById('clock').textContent = String(t); }, 100);
      setInterval(() => { document.getElementById('spinner').classList.toggle('on'); }, 100);
      setInterval(() => { fetch('/status'); }, 300);
      new EventSource('/events');
      document.getElementById('notice').onclick = () => {
        const s = document.createElement('p');
        s.setAttribute('role', 'status'); s.tabIndex = -1; s.textContent = 'We will be in touch.';
        document.getElementById('busy').appendChild(s); s.focus();
      };
    </script>`;

// A control added and removed again between any two reads: the list always looks the same, but
// the controls never stop changing.
PAGES.flicker = `
    <main id="f"><button id="keep">Choose plan</button></main>
    <script>
      setInterval(() => {
        const ghost = document.createElement('button');
        ghost.textContent = 'Ghost';
        document.getElementById('f').appendChild(ghost);
        ghost.remove();
      }, 50);
    </script>`;

// "Ask" starts a request that, 1.5 s later, adds a dead button. The caller's reset does not
// navigate, so the request is still running after it and the next state must wait for it.
PAGES.resetKeepsWork = `
    <main id="k">
      <button id="ask">Ask about Team</button> <button id="other">Choose Pro</button>
    </main>
    <script>
      const k = document.getElementById('k');
      const say = (button, text) => {
        button.onclick = () => {
          const s = document.createElement('p');
          s.setAttribute('role', 'status'); s.tabIndex = -1; s.textContent = text;
          k.appendChild(s); s.focus();
        };
      };
      say(document.getElementById('other'), 'Pro chosen.');
      document.getElementById('ask').addEventListener('click', () => {
        fetch('/slow').then(() => { const d = document.createElement('button'); d.textContent = 'Late'; k.appendChild(d); });
      });
      say(document.getElementById('ask'), 'We will be in touch.');
      window.resetStatus = () => k.querySelectorAll('[role="status"]').forEach((s) => s.remove());
    </script>`;

// Two working "Choose plan" placeholders render at once; 800 ms later the first is replaced by a
// dead one with the same label. The placeholder must never be clicked for it.
PAGES.placeholder = `
    <main id="ph"><button class="ok">Choose plan</button><button class="ok">Choose plan</button></main>
    <script>
      const answer = (event) => {
        const p = document.createElement('p');
        p.setAttribute('role', 'status'); p.tabIndex = -1; p.textContent = 'Plan chosen.';
        document.getElementById('ph').appendChild(p); p.focus();
      };
      document.querySelectorAll('.ok').forEach((button) => { button.onclick = answer; });
      setTimeout(() => {
        const dead = document.createElement('button');
        dead.textContent = 'Choose plan';
        document.querySelector('.ok').replaceWith(dead);
      }, 800);
    </script>`;

// A tab whose panel fills in 600 ms after it is selected, with a dead button: it must be found.
PAGES.lateTab = `
    <main>
      <div role="tablist">
        <button role="tab" id="a" aria-selected="true" aria-controls="pa">Apps</button>
        <button role="tab" id="b" aria-selected="false" aria-controls="pb">AI</button>
      </div>
      <div id="pa" role="tabpanel"><a href="/signup">Start free</a></div>
      <div id="pb" role="tabpanel" hidden></div>
    </main>
    <script>
      const a = document.getElementById('a'), b = document.getElementById('b');
      const pa = document.getElementById('pa'), pb = document.getElementById('pb');
      a.onclick = () => { a.setAttribute('aria-selected', 'true'); b.setAttribute('aria-selected', 'false'); pa.hidden = false; pb.hidden = true; };
      b.onclick = () => {
        b.setAttribute('aria-selected', 'true'); a.setAttribute('aria-selected', 'false'); pb.hidden = false; pa.hidden = true;
        setTimeout(() => { pb.innerHTML = '<button>Extra AI usage</button>'; }, 600);
      };
    </script>`;

// A working "Choose plan" renders first; a dead one is inserted before it 300 ms later. The working
// button must never stand in for the dead one at its position.
PAGES.stagger = `
    <main id="s"><button id="ok">Choose plan</button></main>
    <script>
      document.getElementById('ok').onclick = () => {
        const p = document.createElement('p');
        p.setAttribute('role', 'status'); p.tabIndex = -1; p.textContent = 'Plan chosen.';
        document.getElementById('s').appendChild(p); p.focus();
      };
      setTimeout(() => {
        const dead = document.createElement('button');
        dead.textContent = 'Choose plan';
        document.getElementById('s').insertBefore(dead, document.getElementById('ok'));
      }, 300);
    </script>`;

// A ticking clock in the same paragraph as a link, and a poll sent every 450 ms and answered after
// 250 ms, so a request is in flight most of the time. Neither decides what the controls show: the
// page is ready and its controls are checked. The test also records the pauses the driver saw: they
// must outlast the 50 ms quiet time, or the fixture would be asking for the documented limit.
PAGES.clockByLink = `
    <main id="c">
      <p>Prices updated <span id="t">0</span> s ago. <a href="/signup">Start free</a></p>
      <button id="ask">Ask about Team</button>
    </main>
    <script>
      let t = 0;
      setInterval(() => { t += 1; document.getElementById('t').textContent = String(t); }, 100);
      setInterval(() => { fetch('/poll'); }, 450);
      document.getElementById('ask').onclick = () => {
        const s = document.createElement('p');
        s.setAttribute('role', 'status'); s.tabIndex = -1; s.textContent = 'We will be in touch.';
        document.getElementById('c').appendChild(s); s.focus();
      };
    </script>`;

// A page loading in steps: the first answer arrives after 1.5 s, by which time the controls have
// been still for over a second; the page sends the second request 20 ms later, and a dead "Manage
// plan" button arrives with its answer. Read at the first answer, the page would pass without it;
// the 50 ms the page gets to react keeps the driver waiting, so it must be found.
PAGES.steps = `
    <main id="st"><button id="pro">Choose Pro</button></main>
    <script>
      document.getElementById('pro').onclick = () => {
        const s = document.createElement('p');
        s.setAttribute('role', 'status'); s.tabIndex = -1; s.textContent = 'Pro chosen.';
        document.getElementById('st').appendChild(s); s.focus();
      };
      fetch('/slow')
        .then((answer) => answer.json())
        .then(() => new Promise((resolve) => { setTimeout(resolve, 20); }))
        .then(() => fetch('/slow'))
        .then(() => {
          const manage = document.createElement('button');
          manage.textContent = 'Manage plan';
          document.getElementById('st').appendChild(manage);
        });
    </script>`;

// A control whose value changes and changes back between any two reads.
PAGES.valueFlicker = `
    <main><input type="submit" id="go" value="Choose plan"></main>
    <script>
      setInterval(() => {
        const go = document.getElementById('go');
        go.setAttribute('value', 'Choose plan (updating)');
        go.setAttribute('value', 'Choose plan');
      }, 50);
    </script>`;

// A wrapper holding a control, hidden and shown again between any two reads.
PAGES.wrapperFlicker = `
    <main><div id="w"><button>Choose plan</button></div></main>
    <script>
      setInterval(() => { const w = document.getElementById('w'); w.hidden = true; w.hidden = false; }, 50);
    </script>`;

// Changes that are undone 10 ms later, every 60 ms, so most reads see the page as it was. Each
// changes what the control list reports while it lasts, so the state never settles.
// A wrapper hidden by a CSS class.
PAGES.cssFlicker = `
    <style>.gone { display: none; }</style>
    <main><div id="w"><button>Choose plan</button></div></main>
    <script>
      const w = document.getElementById('w');
      setInterval(() => { w.classList.add('gone'); setTimeout(() => w.classList.remove('gone'), 10); }, 60);
    </script>`;

// A disabled control's described reason emptied.
PAGES.reasonFlicker = `
    <main>
      <button disabled aria-describedby="why">Current plan</button><p id="why">This is your current plan.</p>
    </main>
    <script>
      const why = document.getElementById('why');
      setInterval(() => { why.textContent = ''; setTimeout(() => { why.textContent = 'This is your current plan.'; }, 10); }, 60);
    </script>`;

// A CSS animation hides the control for about a fifth of every 120 ms, with no DOM change at all.
PAGES.keyframeFlicker = `
    <style>
      @keyframes blink { 0%, 79% { visibility: visible; } 80%, 100% { visibility: hidden; } }
      #w { animation: blink 120ms steps(1, end) infinite; }
    </style>
    <main><div id="w"><button>Choose plan</button></div></main>`;

// A tab that a fixed banner covers, so it cannot be clicked.
PAGES.coveredTab = `
    <div style="position:fixed;top:0;left:0;right:0;height:200px;background:#fff;z-index:9">Notice</div>
    <main style="padding-top:20px">
      <div role="tablist">
        <button role="tab" id="a" aria-selected="true" aria-controls="pa">Apps</button>
        <button role="tab" id="b" aria-selected="false" aria-controls="pb">AI</button>
      </div>
      <div id="pa" role="tabpanel" style="margin-top:220px"><a href="/signup">Start free</a></div>
      <div id="pb" role="tabpanel" hidden></div>
    </main>`;

// The root itself taken out of the page and put back.
PAGES.rootFlicker = `
    <main id="m"><button>Choose plan</button></main>
    <script>
      const m = document.getElementById('m');
      setInterval(() => { m.remove(); setTimeout(() => document.body.prepend(m), 10); }, 60);
    </script>`;

async function withPage(t, name) {
  const browser = await chromium.launch({ headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
  await page.route(`${origin}/**`, async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/hang' || url.pathname === '/events') {
      return; // never answered: a request still in flight, or an open stream
    }
    if (url.pathname === '/poll') {
      await new Promise((resolve) => { setTimeout(resolve, 250); });
      await route.fulfill({ json: { ok: true } });
      return;
    }
    if (url.pathname === '/status') {
      await route.fulfill({ json: { ok: true } });
      return;
    }
    if (url.pathname === '/slow') {
      // A panel's data, answered after 1.5 s with no change to the page meanwhile.
      await new Promise((resolve) => { setTimeout(resolve, 1500); });
      await route.fulfill({ json: { ok: true } });
      return;
    }
    if (url.pathname === '/signup') {
      await route.fulfill({ contentType: 'text/html', body: '<main><h1>Sign up</h1></main>' });
      return;
    }
    await route.fulfill({ contentType: 'text/html; charset=utf-8', body: `<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0">${PAGES[url.pathname.slice(1)]}</body></html>` });
  });
  await page.goto(`${origin}/${name}`);
  return page;
}

test('every control on a well-built plan page answers: link, dialog, status, disclosure, tabs', async (t) => {
  const page = await withPage(t, 'good');
  const report = await assertEveryControlAnswers(page, { root: 'main' });
  const answers = Object.fromEntries(report.answered.map((item) => [item.name, item.answer]));
  assert.deepEqual(answers, {
    'Start free': 'navigation',
    'Choose Pro': 'dialog',
    'Ask about Team': 'status',
    'What is included?': 'disclosure',
    'Extra AI usage': 'status',
    AI: 'tab',
  });
  assert.deepEqual(report.skipped, [{ name: 'Current plan', index: 5, why: 'disabled: This is your current plan.' }]);
  assert.equal(page.url(), `${origin}/good`);
});

test('controls that render after a reset are waited for, not reported as changed', async (t) => {
  const page = await withPage(t, 'late');
  const report = await assertEveryControlAnswers(page, { root: 'main' });
  assert.deepEqual(Object.fromEntries(report.answered.map((item) => [item.name, item.answer])), {
    'Start free': 'navigation',
    'Ask about Team': 'status',
  });
});

test('a page with no control fails rather than passing with nothing checked', async (t) => {
  const page = await withPage(t, 'empty');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 1500 }), /no control found under main/);
});

test('a tab panel that fills in after its tab is selected is checked once it has', async (t) => {
  const page = await withPage(t, 'lateTab');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }),
    /"Extra AI usage" \(control \d+, tab "AI"\) did not answer/);
});

test('a control still rendering never lends its position to another with the same label', async (t) => {
  const page = await withPage(t, 'stagger');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }),
    (error) => {
      assert.match(error.message, /"Choose plan" \(control 0\) did not answer/);
      assert.doesNotMatch(error.message, /control 1\) did not answer/);
      return true;
    });
});

test('a root that never mounted fails instead of checking the rest of the page', async (t) => {
  const page = await withPage(t, 'noMain');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 1500 }), /no control found under main/);
});

test('a tab panel that loads its data with a request is read once the request has answered', async (t) => {
  const page = await withPage(t, 'tabFetch');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }),
    /"Extra AI usage" \(control \d+, tab "AI"\) did not answer/);
});

test('a request a tab starts while its panel settles is waited for', async (t) => {
  const page = await withPage(t, 'tabLateFetch');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }),
    /"Extra AI usage" \(control \d+, tab "AI"\) did not answer/);
});

test('a placeholder replaced later by a dead control with the same label is not clicked for it', async (t) => {
  const page = await withPage(t, 'placeholder');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }), /"Choose plan" \(control 0\) did not answer/);
});

test('a page whose controls never stop changing fails instead of being read part-way', async (t) => {
  const page = await withPage(t, 'restless');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
    /the page did not settle within 2000 ms \(still changing\)/);
});

test('a page with a request that never answers fails instead of being read part-way', async (t) => {
  const page = await withPage(t, 'hanging');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
    /the page did not settle within 2000 ms \(requests still in flight\)/);
});

test('a quiet sample arriving at the deadline exhausts the readiness budget', async (t) => {
  const page = await withPage(t, 'dead');
  // Keep the loaded page idle. The two identical samples finish at 1 s and 2 s.
  let samples = 0;
  t.mock.method(performance, 'now', () => samples * 1000);
  const evaluate = page.evaluate.bind(page);
  page.evaluate = async (fn, arg) => {
    const result = await evaluate(fn, arg);
    if (arg?.[0] === 'sample') samples += 1;
    return result;
  };
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', reset: async () => {}, ready: 2000 }),
    /the page did not settle within 2000 ms \(its budget ran out\)/);
  assert.equal(samples, 2);
});

test('a clock, an animation, a short poll and an open stream do not hold a page back', async (t) => {
  const page = await withPage(t, 'busyButReady');
  const report = await assertEveryControlAnswers(page, { root: 'main' });
  assert.deepEqual(Object.fromEntries(report.answered.map((item) => [item.name, item.answer])), {
    'Start free': 'navigation',
    'Ask about Team': 'status',
  });
});

test('a control added and removed between reads keeps a state unsettled', async (t) => {
  const page = await withPage(t, 'flicker');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
    /the page did not settle within 2000 ms \(still changing\)/);
});

test('a reset that does not navigate keeps waiting for a request still running', async (t) => {
  const page = await withPage(t, 'resetKeepsWork');
  const reset = (p) => p.evaluate(() => window.resetStatus());
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', reset }),
    /"Choose Pro" \(control 1\) changed between resets/);
});

test('a page loading in steps is read only once its last step has answered', async (t) => {
  const page = await withPage(t, 'steps');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }), (error) => {
    assert.deepEqual(error.failures, ['"Manage plan" (control 1) did not answer: focus stayed on the control']);
    return true;
  });
});

test('a clock beside a link and a poll in flight most of the time do not hold a page back', async (t) => {
  const page = await withPage(t, 'clockByLink');
  // The pauses between polls as a driver sees them (from the end of one to the start of the next).
  const pauses = [];
  let busy = 0;
  let idleSince = null;
  const isPoll = (request) => request.url().endsWith('/poll');
  page.on('request', (request) => {
    if (!isPoll(request)) return;
    if (!busy && idleSince !== null) pauses.push(Math.round(performance.now() - idleSince));
    busy += 1;
  });
  const ended = (request) => {
    if (!isPoll(request) || !busy) return;
    busy -= 1;
    if (!busy) idleSince = performance.now();
  };
  page.on('requestfinished', ended);
  page.on('requestfailed', ended);
  const report = await assertEveryControlAnswers(page, { root: 'main', ready: 5000 }).catch((error) => {
    error.message += `\npauses the driver saw between polls: ${pauses.join(', ')} ms`;
    throw error;
  });
  assert.ok(pauses.length >= 3 && pauses.filter((pause) => pause > 60).length >= pauses.length / 2,
    `the fixture's premise: most pauses outlast the 50 ms quiet time (saw ${pauses.join(', ')} ms)`);
  assert.deepEqual(Object.fromEntries(report.answered.map((item) => [item.name, item.answer])), {
    'Start free': 'navigation',
    'Ask about Team': 'status',
  });
});

test('a control whose value flickers between reads keeps a state unsettled', async (t) => {
  const page = await withPage(t, 'valueFlicker');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
    /the page did not settle within 2000 ms \(still changing\)/);
});

test('a wrapper hiding its control between reads keeps a state unsettled', async (t) => {
  const page = await withPage(t, 'wrapperFlicker');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
    /the page did not settle within 2000 ms \(still changing\)/);
});

for (const [name, what] of [
  ['keyframeFlicker', 'a control hidden by a CSS animation'],
  ['cssFlicker', 'a wrapper hidden by a CSS class'],
  ['reasonFlicker', 'a disabled control losing its reason'],
  ['rootFlicker', 'the root taken out and put back'],
]) {
  test(`${what} between reads keeps a state unsettled`, async (t) => {
    const page = await withPage(t, name);
    await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 2000 }),
      /the page did not settle within 2000 ms \(still changing\)/);
  });
}

test('a tab that cannot be clicked fails its state instead of the whole check', async (t) => {
  const page = await withPage(t, 'coveredTab');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 3000 }), (error) => {
    assert.ok(error.failures.includes('tab "AI" (control 1) could not be clicked'), error.message);
    assert.ok(!error.failures.some((line) => line.includes('Start free')), error.message);
    return true;
  });
});

for (const step of ['arm', 'classify']) {
  test(`a page that stops answering the ${step} check fails that control instead of hanging`, async (t) => {
    const page = await withPage(t, 'dead');
    const evaluate = page.evaluate.bind(page);
    page.evaluate = (fn, arg) => (Array.isArray(arg) && arg[0] === step ? new Promise(() => {}) : evaluate(fn, arg));
    await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }), /did not answer: the page did not answer/);
  });
}

test('a tab state has its own budget, which starts when its tab is clicked', async (t) => {
  // Reaching the AI tab again after a reset takes over a second; its panel then needs about 2.6 s
  // (the request, then a quiet second). Each fits a 3.5 s budget; both together would not.
  const page = await withPage(t, 'tabFetch');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 3500 }),
    /"Extra AI usage" \(control \d+, tab "AI"\) did not answer/);
});

test('a reset or preparation that never finishes fails within the budget instead of hanging', async (t) => {
  const page = await withPage(t, 'good');
  const never = () => new Promise(() => {});
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 1500, reset: never }),
    /the page did not settle within 1500 ms \(did not load\)/);
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main', ready: 1500, prepare: never }),
    /the page did not settle within 1500 ms \(did not load\)/);
});

test('a dead plan button fails the harness', async (t) => {
  const page = await withPage(t, 'dead');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main' }),
    (error) => {
      assert.match(error.message, /"Choose Launch" \(control 0\) did not answer: focus stayed on the control/);
      assert.doesNotMatch(error.message, /Start free/);
      return true;
    },
  );
});

test('the staging regression fails: a request form opened off screen without focus', async (t) => {
  const page = await withPage(t, 'offscreen');
  await assert.rejects(assertEveryControlAnswers(page, { root: 'main' }), /"Contact sales" \(control 0\) did not answer/);
});

test('a focused result covered by a fixed header does not count as on screen', async (t) => {
  const page = await withPage(t, 'covered');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main' }),
    /"Choose Launch" \(control 0\) did not answer: the focused result is off screen or covered/,
  );
});

test('a disabled control must show its reason', async (t) => {
  const page = await withPage(t, 'unexplained');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main' }),
    /"Choose Business" \(control 0\) is disabled without a visible reason/,
  );
});

test('a pending status that never settles fails after the settle limit', async (t) => {
  const page = await withPage(t, 'stuck');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main', settle: 600 }),
    /still pending after 600 ms \("Opening checkout…"\)/,
  );
});

test('two controls with the same label are checked one by one', async (t) => {
  const page = await withPage(t, 'duplicates');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main' }),
    (error) => {
      assert.deepEqual(error.failures, ['"Choose plan" (control 1) did not answer: focus stayed on the control']);
      return true;
    },
  );
});

test('a dialog still busy loading is pending until it settles', async (t) => {
  const page = await withPage(t, 'busydialog');
  await assert.rejects(
    assertEveryControlAnswers(page, { root: 'main', settle: 1500 }),
    (error) => {
      // The dialog that finished loading answered; only the stuck one fails.
      assert.deepEqual(error.failures, ['"Choose Max" (control 1) did not answer: still pending after 1500 ms ("Loading checkout…")']);
      return true;
    },
  );
});

test('runPlanJourney records pay, access, cancel and period end in a receipt', async () => {
  const clock = { now: 0, periodEnd: 30 };
  const account = { plan: null, cancelAtPeriodEnd: false };
  const steps = {
    async pay({ plan }) { account.plan = plan.plan_id; return { paid: true }; },
    async cancel() { account.cancelAtPeriodEnd = true; },
    async advancePastPeriodEnd() {
      clock.now = clock.periodEnd + 1;
      if (account.cancelAtPeriodEnd) account.plan = null;
    },
    async readAccess({ plan }) { return { granted: account.plan === plan.plan_id, at: clock.now }; },
  };
  const receipt = await runPlanJourney({ page: null, plan: { plan_id: 'pro' }, actor: 'payer-a', steps });
  assert.equal(receipt.schema, PLAN_JOURNEY_RECEIPT_SCHEMA);
  assert.equal(receipt.verdict, 'passed');
  assert.equal(receipt.actor, 'payer-a');
  assert.deepEqual(receipt.steps.map((step) => [step.name, step.phase ?? null, step.ok]), [
    ['readAccess', 'before_pay', true],
    ['pay', null, true],
    ['readAccess', 'after_pay', true],
    ['cancel', null, true],
    ['readAccess', 'after_cancel', true],
    ['advancePastPeriodEnd', null, true],
    ['readAccess', 'after_period_end', true],
  ]);
  assert.deepEqual(receipt.steps[1].detail, { paid: true });
  assert.equal(receipt.steps[6].granted, false);
});

test('runPlanJourney fails at the first wrong access and marks skipped steps incomplete', async () => {
  let paid = false;
  const failing = await runPlanJourney({
    plan: { plan_id: 'pro' }, actor: { id: 'payer-b' },
    steps: {
      pay: async () => { paid = true; },
      cancel: async () => { paid = false; }, // Cancelling ends access at once: wrong.
      advancePastPeriodEnd: async () => {},
      readAccess: async () => paid,
    },
  });
  assert.equal(failing.verdict, 'failed');
  assert.deepEqual(failing.failure, { step: 'readAccess:after_cancel', message: 'access was denied, expected granted' });
  assert.equal(failing.steps.at(-1).phase, 'after_cancel');

  let owned = false;
  const partial = await runPlanJourney({
    plan: { plan_id: 'pro' },
    steps: { pay: async () => { owned = true; }, cancel: async () => {}, advancePastPeriodEnd: null, readAccess: async () => owned },
  });
  assert.equal(partial.verdict, 'incomplete');
  assert.equal(partial.steps.at(-1).skipped, true);

  await assert.rejects(runPlanJourney({ plan: {}, steps: {} }), /plan.plan_id is required/);
  await assert.rejects(
    runPlanJourney({ plan: { plan_id: 'pro' }, steps: { readAccess: async () => true } }),
    /steps.pay must be a function or null/,
  );
});

test('planStateFixtures builds the five pricing states from a catalog', () => {
  const catalog = {
    default_plan_id: 'free',
    plans: [
      { plan_id: 'free', label: 'Free' },
      { plan_id: 'pro', label: 'Pro', price: { amount_cents: 7900, currency: 'usd', interval: 'month' } },
    ],
  };
  const fixtures = planStateFixtures(catalog);
  assert.deepEqual(fixtures.map((item) => item.id), ['signed_out', 'sales_closed', 'sales_open', 'dry_run', 'error']);
  assert.deepEqual(fixtures.map((item) => item.expect.role), ['region', 'region', 'dialog', 'dialog', 'alert']);
  assert.equal(fixtures[1].catalog.plans[1].sale, 'closed');
  assert.equal(fixtures[1].catalog.plans[0].sale, undefined);
  assert.equal(fixtures[0].signed_in, false);
  assert.equal(catalog.plans[1].sale, undefined, 'the input catalog is not changed');
  assert.throws(() => planStateFixtures({ plans: [{ plan_id: 'free' }] }), /paid plan/);
});
