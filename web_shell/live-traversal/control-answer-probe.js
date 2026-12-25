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

  function list(selector) {
    const root = rootOf(selector);
    document.querySelectorAll(`[${ATTR}]`).forEach((el) => el.removeAttribute(ATTR));
    const found = [];
    if (!root) return found;
    for (const el of root.querySelectorAll(CONTROLS)) {
      if (!visible(el)) continue;
      const index = found.length;
      el.setAttribute(ATTR, String(index));
      const isTab = el.getAttribute('role') === 'tab';
      found.push({
        index,
        name: controlName(el),
        kind: isTab ? 'tab' : el.tagName === 'SUMMARY' || el.hasAttribute('aria-expanded') ? 'disclosure' : 'control',
        selected: isTab && el.getAttribute('aria-selected') === 'true',
        inTabpanel: !!el.closest('[role="tabpanel"]'),
        disabled: disabled(el),
        reason: disabled(el) ? describedReason(el) : '',
      });
    }
    return found;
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

  // Every change to a control under the watched root since the probe was injected: a control
  // added or removed, its state or value changed, or its own text changed. Sampling the list alone
  // can miss a control that flickers between two reads; this count cannot. Changes outside the
  // root, on neighbours of a control (a clock beside a link), styling or classes on a wrapper (an
  // animated container), and list() marking the controls it finds do not count; a wrapper shown or
  // hidden by attribute does.
  let controlChanges = 0;
  let watchedRoot = null;
  const elementOf = (node) => (node && node.nodeType === 1 ? node : node?.parentElement || null);
  const isOrHasControl = (node) => node?.nodeType === 1
    && (node.matches(CONTROLS) || Boolean(node.querySelector(CONTROLS)));
  const HIDING = new Set(['hidden', 'inert', 'open', 'aria-hidden']);
  const inRoot = (node) => Boolean(watchedRoot && node && (node === watchedRoot || watchedRoot.contains(node)));
  new MutationObserver((records) => {
    for (const record of records) {
      if (!inRoot(record.target)) continue;
      let touched = false;
      if (record.type === 'childList') {
        // An element that is, or holds, a control came or went; or a control's own text changed.
        touched = [...record.addedNodes, ...record.removedNodes].some(isOrHasControl)
          || Boolean(elementOf(record.target)?.closest(CONTROLS));
      } else if (record.type === 'characterData') {
        touched = Boolean(elementOf(record.target)?.closest(CONTROLS));
      } else {
        // A control's own state, or a wrapper holding controls shown or hidden by attribute.
        touched = Boolean(record.target.matches?.(CONTROLS))
          || (HIDING.has(record.attributeName) && isOrHasControl(record.target));
      }
      if (touched) {
        controlChanges += 1;
        return;
      }
    }
  }).observe(document.documentElement, {
    subtree: true, childList: true, characterData: true, attributes: true,
    attributeFilter: ['disabled', 'hidden', 'inert', 'open', 'value', 'role', 'href', 'type', 'tabindex',
      'aria-disabled', 'aria-hidden', 'aria-expanded', 'aria-selected', 'aria-busy', 'aria-describedby',
      'aria-label', 'aria-labelledby'],
  });
  // The count for the root `selector` names (the root list() reads); watching starts on the first call.
  const changes = (selector) => {
    const root = rootOf(selector);
    if (root !== watchedRoot) {
      watchedRoot = root;
      controlChanges += 1; // a new root is a change of its own
    }
    return controlChanges;
  };

  globalThis.__mozaiksControlProbe = { list, arm, classify, onScreen, changes };
})();
