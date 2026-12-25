// In-page probe for "every control answers". A classic script with no imports:
// the Node harness (plan-journey.js) and the Python Factory validation inject
// this same file, so the rule for what counts as an answer is written once.
//
// A control answers a click when, within the time limit, one of these holds:
//   - the page navigates (detected by the driver, not here);
//   - focus moved off the control into an on-screen dialog (a dialog holding an
//     aria-busy element is pending, like a busy status);
//   - focus moved off the control into an on-screen result panel (a labelled
//     region that does not contain the control);
//   - focus moved off the control onto an on-screen role=status or role=alert
//     (aria-busy="true" marks it pending: the driver keeps waiting for a final answer);
//   - a role=tab became selected and its tab panel is visible;
//   - a disclosure opened or closed (<summary> or aria-expanded) and its region is visible.
// "On screen" means inside the viewport and not covered by a fixed or sticky
// element: elementFromPoint at the element's first line must hit the element.
// A disabled control must name its reason with aria-describedby pointing at
// visible text. Controls are identified by position (data-mozaiks-control), never
// by label, so two buttons with the same text are checked separately.
(() => {
  if (globalThis.__mozaiksControlProbe) return;

  const CONTROLS = [
    'button', 'a[href]', '[role="button"]', '[role="link"]', '[role="tab"]',
    'input[type="button"]', 'input[type="submit"]', 'summary',
  ].join(',');
  const DIALOGS = '[role="dialog"],[role="alertdialog"],dialog[open]';
  const PANELS = '[role="region"],section[aria-label],section[aria-labelledby]';
  const ATTR = 'data-mozaiks-control';
  let before = null;

  function visible(el) {
    if (!el || !el.isConnected) return false;
    if (el.closest('[inert],[aria-hidden="true"]')) return false;
    if (typeof el.checkVisibility === 'function' && !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
      return false;
    }
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  }

  // Inside the viewport and the top-most element at its first line.
  function onScreen(el) {
    if (!visible(el)) return false;
    const box = el.getBoundingClientRect();
    if (box.bottom <= 0 || box.right <= 0 || box.top >= innerHeight || box.left >= innerWidth) return false;
    const x = Math.min(Math.max(box.left + Math.min(box.width / 2, 24), 0), innerWidth - 1);
    const y = Math.min(Math.max(box.top + Math.min(box.height / 2, 10), 0), innerHeight - 1);
    const hit = document.elementFromPoint(x, y);
    return !!hit && (hit === el || el.contains(hit));
  }

  function controlName(el) {
    const label = el.getAttribute('aria-label') || el.textContent || el.getAttribute('value') || '';
    return label.replace(/\s+/g, ' ').trim().slice(0, 120);
  }

  function disabled(el) {
    return el.disabled === true || el.getAttribute('aria-disabled') === 'true';
  }

  function describedReason(el) {
    const ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
    return ids
      .map((id) => document.getElementById(id))
      .filter((node) => node && visible(node))
      .map((node) => node.textContent.replace(/\s+/g, ' ').trim())
      .filter(Boolean)
      .join(' ');
  }

  function controlled(el) {
    const id = el.getAttribute('aria-controls');
    return id ? document.getElementById(id) : null;
  }

  function state(el) {
    return {
      selected: el.getAttribute('aria-selected'),
      expanded: el.getAttribute('aria-expanded'),
      open: el.tagName === 'SUMMARY' ? !!el.parentElement?.open : null,
    };
  }

  // No selector means the whole page; a selector that matches nothing holds no control, so a
  // root that failed to mount is never checked through the header or footer instead.
  function rootOf(selector) {
    return selector ? document.querySelector(selector) : document.body;
  }

  // The visible controls under the root, in order, as list() reports them; reads only.
  function shown(root) {
    const found = [];
    if (!root) return found;
    for (const el of root.querySelectorAll(CONTROLS)) {
      if (!visible(el)) continue;
      const isTab = el.getAttribute('role') === 'tab';
      found.push({
        el,
        entry: {
          index: found.length,
          name: controlName(el),
          kind: isTab ? 'tab' : el.tagName === 'SUMMARY' || el.hasAttribute('aria-expanded') ? 'disclosure' : 'control',
          selected: isTab && el.getAttribute('aria-selected') === 'true',
          inTabpanel: !!el.closest('[role="tabpanel"]'),
          disabled: disabled(el),
          reason: disabled(el) ? describedReason(el) : '',
        },
      });
    }
    return found;
  }

  function list(selector) {
    document.querySelectorAll(`[${ATTR}]`).forEach((el) => el.removeAttribute(ATTR));
    return shown(rootOf(selector)).map(({ el, entry }) => {
      el.setAttribute(ATTR, String(entry.index));
      return entry;
    });
  }

  function control(index) {
    return document.querySelector(`[${ATTR}="${index}"]`);
  }

  function arm(index) {
    const el = control(index);
    before = el ? { index, state: state(el) } : null;
    return !!el;
  }

  function classify(index) {
    const el = control(index);
    // A disclosure or tab answers in place: its own state changed visibly.
    if (el && before && before.index === index) {
      const now = state(el);
      if (el.getAttribute('role') === 'tab' && now.selected === 'true' && before.state.selected !== 'true') {
        const panel = controlled(el);
        if (panel && visible(panel)) return { answer: 'tab' };
      }
      if (now.open !== null && now.open !== before.state.open && visible(el)) {
        return { answer: 'disclosure' };
      }
      if (now.expanded !== null && now.expanded !== before.state.expanded) {
        const region = controlled(el);
        if (now.expanded === 'false' || (region && visible(region))) return { answer: 'disclosure' };
      }
    }
    const focused = document.activeElement;
    if (!focused || focused === document.body || focused === el) {
      return { answer: null, reason: 'focus stayed on the control' };
    }
    const dialog = focused.closest(DIALOGS);
    if (dialog) {
      if (!onScreen(focused)) return { answer: null, reason: 'the focused dialog content is off screen or covered' };
      // A dialog still loading (any aria-busy element inside) is not an answer yet.
      const busy = dialog.getAttribute('aria-busy') === 'true' ? dialog : dialog.querySelector('[aria-busy="true"]');
      if (busy) {
        return { answer: 'dialog', pending: true, text: busy.textContent.replace(/\s+/g, ' ').trim().slice(0, 200) };
      }
      return { answer: 'dialog' };
    }
    const message = focused.closest('[role="status"],[role="alert"]');
    if (message) {
      if (!onScreen(focused)) return { answer: null, reason: 'the focused message is off screen or covered' };
      return {
        answer: message.getAttribute('role'),
        pending: message.getAttribute('aria-busy') === 'true',
        text: message.textContent.replace(/\s+/g, ' ').trim().slice(0, 200),
      };
    }
    const panel = focused.closest(PANELS);
    if (panel && el && panel.contains(el)) {
      return { answer: null, reason: 'focus moved inside the control’s own section, not to a result' };
    }
    if (panel) {
      return onScreen(focused)
        ? { answer: 'panel' }
        : { answer: null, reason: 'the focused result is off screen or covered' };
    }
    return { answer: null, reason: 'focus moved, but not into a dialog, result panel or message' };
  }

  // Every change to the controls under the watched root since watching began, counted the moment it
  // happens, so a change that is undone before the next read is still seen. Two kinds count:
  //   - what list() would report changed (a control shown or hidden by any means, including CSS,
  //     re-labelled, its state or described reason changed), or the root itself was replaced,
  //     removed or put back: judged after every batch of DOM changes and, while a driver reads,
  //     every animation frame (CSS can show or hide a control without a DOM change);
  //   - a change that touches a control directly, even when it is undone within the same task (a
  //     control added and removed, its value set and restored, a wrapper hidden and shown).
  // Anything else (a clock beside a link, an animated wrapper, content outside the root) does not
  // count, and neither does list() marking the controls it finds.
  let controlChanges = 0;
  let watched = null; // { selector, root, print }
  let lastAsked = 0; // when a driver last asked for the count
  const STATE_ATTRS = new Set(['disabled', 'hidden', 'inert', 'open', 'value', 'role', 'href', 'type', 'tabindex',
    'aria-disabled', 'aria-hidden', 'aria-expanded', 'aria-selected', 'aria-busy', 'aria-describedby',
    'aria-label', 'aria-labelledby']);
  const HIDING = new Set(['hidden', 'inert', 'open', 'aria-hidden']);
  const elementOf = (node) => (node && node.nodeType === 1 ? node : node?.parentElement || null);
  const isOrHasControl = (node) => node?.nodeType === 1
    && (node.matches(CONTROLS) || Boolean(node.querySelector(CONTROLS)));
  const holdsRoot = (node) => node?.nodeType === 1 && Boolean(watched?.root) && node.contains(watched.root);
  const inRoot = (node) => Boolean(watched?.root && node && watched.root.contains(node));
  const printOf = (root) => JSON.stringify(shown(root).map(({ entry }) => entry));
  function touchesControl(record) {
    const moved = [...record.addedNodes, ...record.removedNodes];
    if (moved.some(holdsRoot)) return true; // the root itself went or came back
    if (!inRoot(record.target)) return false;
    if (record.type === 'childList') {
      return moved.some(isOrHasControl) || Boolean(elementOf(record.target)?.closest(CONTROLS));
    }
    if (record.type === 'characterData') return Boolean(elementOf(record.target)?.closest(CONTROLS));
    if (!STATE_ATTRS.has(record.attributeName)) return false;
    return Boolean(record.target.matches?.(CONTROLS))
      || (HIDING.has(record.attributeName) && isOrHasControl(record.target));
  }
  // Count when what list() would report, or the root element, differs from the last look.
  function recheck() {
    if (!watched) return;
    const root = rootOf(watched.selector);
    const print = printOf(root);
    if (root !== watched.root || print !== watched.print) controlChanges += 1;
    watched = { selector: watched.selector, root, print };
  }
  new MutationObserver((records) => {
    // Nothing to keep once no driver has asked for 5 s (a reset that does not navigate leaves the
    // probe on the page); the next changes() call starts a fresh look.
    if (!watched || performance.now() - lastAsked > 5000) return;
    const real = records.filter((record) => record.attributeName !== ATTR);
    if (!real.length) return;
    if (real.some(touchesControl)) controlChanges += 1;
    recheck();
  }).observe(document.documentElement, {
    subtree: true, childList: true, characterData: true, attributes: true,
  });
  // CSS animations and transitions can show or hide a control without any DOM change, so while a
  // driver is reading (asked within the last 5 s) the report is also looked at every frame: what a
  // person could see change, the count sees.
  let ticking = false;
  function tick() {
    if (performance.now() - lastAsked > 5000) {
      ticking = false;
      return;
    }
    recheck();
    requestAnimationFrame(tick);
  }
  // The count for the root `selector` names (the root list() reads); a new root starts a new watch.
  function changes(selector) {
    const idle = performance.now() - lastAsked > 5000;
    lastAsked = performance.now();
    const root = rootOf(selector);
    if (!watched || idle || watched.selector !== selector || watched.root !== root) {
      watched = { selector, root, print: printOf(root) };
      controlChanges += 1;
    } else {
      recheck();
    }
    if (!ticking) {
      ticking = true;
      requestAnimationFrame(tick);
    }
    return controlChanges;
  }

  // One read: the change count and the list at the same instant.
  function sample(selector) {
    return { changes: changes(selector), controls: list(selector) };
  }

  globalThis.__mozaiksControlProbe = { list, arm, classify, onScreen, changes, sample };
})();
