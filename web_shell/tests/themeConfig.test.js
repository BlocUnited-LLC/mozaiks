import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { readFileSync } from 'node:fs';
import { fontImports } from '../../chat-ui/src/ui/theme/fonts.js';
import { generateThemeTokens } from '../../chat-ui/src/ui/theme/tokens.js';
import { buildSync } from 'esbuild';
import validateAllConfigs from '../../chat-ui/src/config/validateConfig.js';
import { applyTheme, clearThemeCache, getCachedTheme, getTheme, getThemeMetadata } from '../../chat-ui/src/styles/themeProvider.js';
import { PAGE_TITLE_DEFAULTS } from '../../chat-ui/src/ui/theme/pageTitle.js';

test('concurrent theme consumers share the pending load and cached result', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  const requests = [];
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  globalThis.fetch = async url => {
    requests.push(url);
    if (url === '/api/theme-config') await pending;
    return { ok: true, json: async () => ({ identity: { name: 'Bakery' } }) };
  };
  const first = getTheme('bakery');
  const second = getTheme('bakery');
  assert.equal(getCachedTheme('bakery'), null);
  assert.deepEqual(requests, ['/api/theme-config']);
  release();
  const [a, b] = await Promise.all([first, second]);
  assert.equal(a, b);
  assert.equal(await getTheme('bakery'), a);
  assert.equal(getCachedTheme('bakery'), a);
  assert.equal(getThemeMetadata('bakery').source, 'config');
  assert.deepEqual(requests, ['/api/theme-config', '/api/themes/bakery']);
});

test('an invalidated pending theme cannot replace a newer cache entry', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  let releaseOld;
  let requests = 0;
  globalThis.fetch = async url => {
    if (url !== '/api/theme-config') return { ok: false };
    if (++requests === 1) {
      await new Promise(resolve => { releaseOld = resolve; });
      return { ok: true, json: async () => ({ identity: { name: 'Old' } }) };
    }
    return { ok: true, json: async () => ({ identity: { name: 'Current' } }) };
  };
  const old = getTheme('bakery');
  clearThemeCache('bakery');
  const current = await getTheme('bakery');
  releaseOld();
  assert.equal((await old).branding.name, 'Old');
  assert.equal(getCachedTheme('bakery'), current);
  assert.equal((await getTheme('bakery')).branding.name, 'Current');
});

test('a stalled base-theme request settles through the existing fallback', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let requestSignal;
  globalThis.fetch = async (url, options) => {
    if (url !== '/api/theme-config') return { ok: false };
    requestSignal = options.signal;
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => {
      reject(new Error('request aborted'));
    }));
  };
  const pending = getTheme('unavailable');
  t.mock.timers.tick(3999);
  assert.equal(requestSignal.aborted, false);
  t.mock.timers.tick(1);
  assert.equal((await pending).branding.name, 'App');
  assert.equal(requestSignal.aborted, true);
  assert.equal(getThemeMetadata('unavailable').source, 'fallback');
});

test('only custom overrides for the active app replace declared brand values', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  const brand = {
    identity: { name: 'Bakery' }, assets: {},
    theme: { font: 'system', primary: 'orange' },
    fonts: { body: { family: 'Bakery Local', localFont: true, src: '/fonts/bakery.ttf' } },
    colors: { primary: { main: '#e85d04' } },
  };
  const overlay = { fonts: { body: { family: 'Owner Custom' } }, colors: { primary: { main: '#047857' } } };
  for (const [response, expectedFont, expectedColor] of [
    [brand, 'Bakery Local', '#e85d04'],
    [{ app_id: 'bakery', source: 'default', theme: overlay }, 'Bakery Local', '#e85d04'],
    [{ app_id: 'another-app', source: 'custom', theme: overlay }, 'Bakery Local', '#e85d04'],
    [{ app_id: 'bakery', source: 'custom', theme: overlay }, 'Owner Custom', '#047857'],
  ]) {
    clearThemeCache();
    globalThis.fetch = async (url) => ({
      ok: true,
      json: async () => String(url).endsWith('/api/theme-config') ? brand : response,
    });
    const resolved = await getTheme('bakery');
    assert.equal(resolved.fonts.body.family, expectedFont);
    assert.equal(resolved.colors.primary.main, expectedColor);
  }
});

test('text-only branding is valid while malformed logo references still fail', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; });
  let logo = null;
  globalThis.fetch = async (url) => ({
    ok: true,
    json: async () => String(url).endsWith('/api/theme-config') ? {
      identity: { name: 'Records' }, assets: { logo },
      colors: { primary: { main: '#047857' }, secondary: { main: '#202124' } },
      fonts: { body: { family: 'system-ui' }, heading: { family: 'system-ui' } },
    } : {},
  });
  assert.deepEqual((await validateAllConfigs()).filter(issue => issue.message.includes('assets.logo')), []);
  logo = 'not-a-file';
  const issues = (await validateAllConfigs()).filter(issue => issue.message.includes('assets.logo'));
  assert.equal(issues.length, 1);
  assert.equal(issues[0].level, 'error');
});

test('partial brand tokens inherit the app appearance and declared font presets', async (t) => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  for (const [appearance, background, foreground] of [
    ['light', '#f4f8fc', '#08111f'], ['dark', '#0b1220', '#e6eef8'],
  ]) {
    clearThemeCache();
    const brand = {
      identity: { name: 'Reports' }, assets: {},
      theme: { appearance, primary: 'teal', font: 'inter', font_heading: 'oxanium' },
      fonts: { body: { family: 'Georgia', fallbacks: 'serif' }, logo: { family: 'Georgia' } },
      colors: { primary: { main: '#0f766e' } },
    };
    globalThis.fetch = async () => ({ ok: true, json: async () => brand });
    const resolved = await getTheme('reports');
    assert.equal(resolved.colors.background.base, background);
    assert.equal(resolved.colors.text.primary, foreground);
    assert.equal(resolved.colors.primary.main, '#0f766e');
    assert.deepEqual(resolved.fonts.body, { family: 'Georgia', fallbacks: 'serif' });
    assert.deepEqual(resolved.fonts.logo, { family: 'Georgia' });
    assert.equal(resolved.fonts.heading.family, 'Oxanium');
  }
});

test('shared brand fallbacks are bundled and missing backgrounds remain optional', () => {
  const bundle = buildSync({
    entryPoints: [fileURLToPath(new URL('../../chat-ui/src/styles/brandAssets.js', import.meta.url))],
    bundle: true, platform: 'node', format: 'cjs', loader: { '.png': 'dataurl' }, write: false,
  });
  const module = { exports: {} };
  new Function('module', 'exports', bundle.outputFiles[0].text)(module, module.exports);
  const { getBrandLogoSrc, getBrandLoadingIconSrc, getChatBackgroundSrc, applyBrandImageFallback } = module.exports;
  assert.match(getBrandLogoSrc({}), /^data:image\/png;base64,/);
  assert.equal(getBrandLoadingIconSrc({}), getBrandLogoSrc({}));
  const initials = decodeURIComponent(getBrandLogoSrc({ branding: { name: '<& Notes' } }));
  assert.ok(initials.includes('&lt;&amp;'));
  assert.ok(!initials.includes('<&'));
  assert.equal(getBrandLogoSrc({ branding: { name: 'App', logo: '/app-logo.png' } }), '/app-logo.png');
  assert.equal(getChatBackgroundSrc({}), null);
  assert.equal(getBrandLogoSrc({ branding: { logo: '/assets/custom.png' } }), '/assets/custom.png');
  assert.equal(getChatBackgroundSrc({ branding: { chatbackgroundImage: '/assets/custom-bg.png' } }), '/assets/custom-bg.png');
  const target = { src: '/assets/missing.png' };
  applyBrandImageFallback({ currentTarget: target });
  assert.equal(target.src, getBrandLogoSrc({}));
});

test('page title roles survive loading and reset when switching to an app without overrides', async t => {
  const previousFetch = globalThis.fetch;
  const previousDocument = globalThis.document;
  t.after(() => { globalThis.fetch = previousFetch; globalThis.document = previousDocument; clearThemeCache(); });
  const variables = new Map();
  globalThis.document = {
    documentElement: { style: { setProperty: (key, value) => variables.set(key, value), removeProperty: key => variables.delete(key) } },
    getElementById: () => ({}),
  };
  let brand = {
    identity: { name: 'Editorial' }, fonts: { body: { family: 'Georgia' }, heading: { family: 'Arial' } },
    ui: { page: { title: { font: 'body', weight: 'regular', size: 'xl', lineHeight: 'relaxed', letterSpacing: 'wide', textTransform: 'uppercase' } } },
  };
  globalThis.fetch = async () => ({ ok: true, json: async () => brand });
  const editorial = await getTheme('editorial');
  assert.deepEqual(editorial.ui.page.title, brand.ui.page.title);
  applyTheme(editorial);
  assert.equal(variables.get('--shell-page-title-font-family'), 'var(--font-body)');
  assert.equal(variables.get('--font-body'), 'Georgia, ui-sans-serif, system-ui, sans-serif');
  assert.equal(variables.get('--shell-page-title-font-weight'), '400');
  assert.equal(variables.get('--shell-page-title-font-size'), '3rem');
  assert.equal(variables.get('--shell-page-title-line-height'), '1.5');
  assert.equal(variables.get('--shell-page-title-letter-spacing'), '0.05em');
  assert.equal(variables.get('--shell-page-title-text-transform'), 'uppercase');
  brand = { identity: { name: 'Operations' } };
  const operations = await getTheme('operations');
  assert.deepEqual(operations.ui.page.title, PAGE_TITLE_DEFAULTS);
  applyTheme(operations);
  assert.equal(variables.get('--shell-page-title-font-family'), 'var(--font-heading)');
  assert.equal(variables.get('--shell-page-title-font-weight'), '600');
  assert.equal(variables.get('--shell-page-title-text-transform'), 'none');
  assert.equal(variables.get('--shell-page-title-letter-spacing'), 'normal');
});

test('invalid explicit title styles are diagnosed and never applied as fallback styles', async t => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  for (const title of [null, 'bold', { font: 'logo' }, { weight: '900' }, { size: '99px' }, { lineHeight: 1 }, { letterSpacing: '2px' }, { textTransform: 'random' }, { css: 'color:red' }]) {
    clearThemeCache();
    const brand = { identity: { name: 'Invalid' }, assets: {}, ui: { page: { title } } };
    globalThis.fetch = async () => ({ ok: true, json: async () => brand });
    const issues = await validateAllConfigs();
    assert.ok(issues.some(issue => issue.level === 'error' && issue.message.includes('ui.page.title')));
    await assert.rejects(getTheme('invalid'), /ui.page.title/);
    assert.equal(getCachedTheme('invalid'), null);
    assert.throws(() => applyTheme(brand), /ui.page.title/);
  }
});

test('a rejected theme response preserves its diagnostic and is never cached as defaults', async t => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    return { ok: false, status: 422, json: async () => ({ detail: 'ui.page.title.size: unsupported token' }) };
  };
  await assert.rejects(getTheme('invalid-api'), /ui.page.title.size: unsupported token/);
  assert.equal(getCachedTheme('invalid-api'), null);
  assert.deepEqual(requests, ['/api/theme-config']);
});

test('compact platform changes preserve captured title choices and explicit title overrides are validated', async t => {
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; clearThemeCache(); });
  const title = { font: 'body', weight: 'regular', size: 'xl', textTransform: 'uppercase' };
  const brand = { identity: { name: 'Editorial' }, ui: { page: { title } } };
  let override = { primary: 'rose' };
  globalThis.fetch = async url => ({ ok: true, json: async () => url === '/api/theme-config'
    ? brand : { app_id: 'editorial', source: 'custom', theme: override } });
  const resolved = await getTheme('editorial');
  assert.deepEqual(resolved.ui.page.title, { ...PAGE_TITLE_DEFAULTS, ...title });
  clearThemeCache();
  override = { ui: { page: { title: { size: 'arbitrary-css' } } } };
  await assert.rejects(getTheme('editorial'), /ui.page.title.size/);
  assert.equal(getCachedTheme('editorial'), null);
});

test('PageHeader refuses the removed titleFont alias instead of silently following the title role', () => {
  const bundle = buildSync({
    entryPoints: [fileURLToPath(new URL('../../chat-ui/src/ui/primitives/PageHeader.jsx', import.meta.url))],
    bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false,
    nodePaths: [fileURLToPath(new URL('../node_modules', import.meta.url))],
  });
  const module = { exports: {} };
  new Function('module', 'exports', 'require', bundle.outputFiles[0].text)(module, module.exports, () => ({}));
  const { PageHeader } = module.exports;
  assert.throws(() => PageHeader({ title: 'Billing', titleFont: 'body' }), /no longer accepts titleFont/);
  assert.ok(PageHeader({ title: 'Billing', title_font: 'body' }));
  assert.ok(PageHeader({ title: 'Billing' }));
});

async function fontApplicationFixture(t, configure = () => {}, missingSources = []) {
  const config = JSON.parse(readFileSync(new URL('../../factory_app/app/brand/theme_config.json', import.meta.url), 'utf8'));
  configure(config);
  const previous = { fetch: globalThis.fetch, document: globalThis.document,
    window: globalThis.window, console: globalThis.console };
  const nodes = [], properties = new Map();
  let errors = 0, warnings = 0, unexpectedReads = 0;
  const root = { style: {
    setProperty: (key, value) => properties.set(key, value),
    removeProperty: key => properties.delete(key),
    getPropertyValue: key => properties.get(key) || '',
  }, classList: { toggle() {} } };
  globalThis.document = {
    documentElement: root, body: { style: root.style }, title: '',
    fonts: { check: () => true, ready: Promise.resolve() },
    createElement: tag => ({ tagName: tag.toUpperCase() }),
    getElementById: id => nodes.find(node => node.id === id) || null,
    querySelector: selector => {
      const match = /^link\[href="(.*)"\]$/.exec(selector);
      if (match) return nodes.find(node => node.tagName === 'LINK' && node.href === match[1]) || null;
      if (selector === "link[rel~='icon']") return nodes.find(node => node.rel === 'icon') || null;
      return null;
    },
    head: { appendChild: node => { nodes.push(node); return node; } },
  };
  globalThis.window = { matchMedia: () => ({ matches: false }),
    getComputedStyle: () => ({ fontFamily: 'system-ui', getPropertyValue: key => properties.get(key) || '' }) };
  globalThis.console = { ...previous.console, warn: () => { warnings++; },
    error: () => { errors++; }, log() {}, info() {}, debug() {} };
  const localSources = new Set(['/fonts/BungeeInline-Regular.ttf', '/fonts/Oxanium-VariableFont_wght.ttf',
    '/fonts/ShareTech-Regular.ttf', ...Object.values(config.fonts).filter(font => font.localFont).map(font => font.src)]);
  globalThis.fetch = async (input, options = {}) => {
    if (input === '/api/theme-config' || input === '/api/themes/font-contract') {
      return { ok: true, status: 200, json: async () => structuredClone(config) };
    }
    if (localSources.has(input) && ['GET', 'HEAD'].includes(options.method || 'GET')) {
      return { ok: !missingSources.includes(input), status: missingSources.includes(input) ? 404 : 200 };
    }
    unexpectedReads++;
    throw Error('unexpected_font_fixture_read');
  };
  clearThemeCache();
  t.after(() => {
    Object.assign(globalThis, previous);
    clearThemeCache();
    assert.equal(errors, 0, 'theme application must not throw');
    assert.equal(warnings, 0, 'theme application must not fall back');
    assert.equal(unexpectedReads, 0, 'no real fetch or unowned fixture read');
  });
  const theme = await getTheme('font-contract');
  assert.deepEqual(theme._appThemeConfig, config.theme);
  return {
    theme, config, properties,
    async apply() {
      applyTheme(theme);
      await new Promise(resolve => setImmediate(resolve));
      const expected = generateThemeTokens(config.theme);
      assert.equal(properties.get('--mz-font-sans'), expected['--mz-font-sans']);
      assert.equal(properties.get('--mz-font-heading'), expected['--mz-font-heading']);
      assert.deepEqual(theme._appThemeConfig, config.theme, 'font import filtering must not mutate tokens');
    },
    hosted: () => nodes.filter(node => node.rel === 'stylesheet' && /^https?:\/\//.test(node.href || '')),
    local: () => nodes.filter(node => node.tagName === 'STYLE' && String(node.textContent).includes('@font-face')),
  };
}

test('app-owned local heading does not insert a hosted stylesheet', async t => {
  const h = await fontApplicationFixture(t);
  assert.equal(h.theme.fonts.heading.localFont, true);
  await h.apply();
  assert.ok(h.local().some(node =>
    node.textContent.includes('font-family: Oxanium;') &&
    node.textContent.includes('url("/fonts/Oxanium-VariableFont_wght.ttf")')
  ), 'the Oxanium heading must use its declared local asset');
  assert.equal(h.hosted().length, 0);
  await h.apply();
  assert.equal(h.hosted().length, 0);
});

test('explicit hosted heading remains enabled and deduplicates reapplication', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font_heading = 'inter';
    config.fonts.heading = { family: 'Inter', googleFont: fontImports.inter, localFont: false };
  });
  await h.apply();
  assert.deepEqual(h.hosted().map(node => node.href), [fontImports.inter]);
  await h.apply();
  assert.equal(h.hosted().length, 1);
});

test('system fonts do not insert a hosted stylesheet', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font = config.theme.font_heading = config.theme.font_logo = 'system';
    config.fonts = Object.fromEntries(['body', 'heading', 'logo'].map(role => [role, { family: 'system-ui' }]));
  });
  await h.apply();
  assert.equal(h.hosted().length, 0);
});

test('a local body selection cannot erase the same font explicitly hosted by the heading', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font = config.theme.font_heading = 'inter';
    config.fonts.body = { family: 'Inter', localFont: true, src: '/fonts/body-inter.ttf' };
    config.fonts.heading = { family: 'Inter', localFont: false, googleFont: fontImports.inter };
  });
  await h.apply();
  assert.ok(h.local().some(node => node.textContent.includes('/fonts/body-inter.ttf')));
  assert.deepEqual(h.hosted().map(node => node.href), [fontImports.inter]);
});

test('matching local body and heading selections both avoid the hosted import', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font = config.theme.font_heading = 'inter';
    config.fonts.body = { family: 'Inter', localFont: true, src: '/fonts/dual-inter.ttf' };
    config.fonts.heading = { ...config.fonts.body };
  });
  await h.apply();
  assert.equal(h.hosted().length, 0);
});

test('local multiword family matching handles paired quotes and case', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font_heading = 'opensans';
    config.fonts.heading = { family: '  "oPeN sAnS"  ', localFont: true, src: '/fonts/owned-open-sans.ttf' };
  });
  await h.apply();
  assert.equal(h.hosted().length, 0);
});

test('a different local family or fallback mention does not suppress a selected hosted preset', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font_heading = 'inter';
    config.fonts.heading = { family: 'Inter Custom', fallbacks: 'Inter, sans-serif',
      localFont: true, src: '/fonts/inter-custom.ttf' };
  });
  await h.apply();
  assert.deepEqual(h.hosted().map(node => node.href), [fontImports.inter]);
});

test('a missing declared local asset does not silently enable a hosted fallback', async t => {
  const source = '/fonts/missing-owned-oxanium.ttf';
  const h = await fontApplicationFixture(t, config => {
    config.fonts.heading = { family: 'Oxanium', localFont: true, src: source };
  }, [source]);
  await h.apply();
  assert.equal(h.local().some(node => node.textContent.includes(source)), false);
  assert.equal(h.hosted().length, 0);
});

test('a local flag without a usable source does not hide an explicit named hosted selection', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font_heading = 'inter';
    config.fonts.heading = { family: 'Inter', localFont: true, src: '  ' };
  });
  await h.apply();
  assert.deepEqual(h.hosted().map(node => node.href), [fontImports.inter]);
});


test('two roles explicitly hosting the same font still share one stylesheet', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font = config.theme.font_heading = 'inter';
    config.fonts.body = { family: 'Inter', localFont: false, googleFont: fontImports.inter };
    config.fonts.heading = { ...config.fonts.body };
  });
  await h.apply();
  assert.deepEqual(h.hosted().map(node => node.href), [fontImports.inter]);
});


test('null resolved fonts retain the existing fallback and named hosted import', async t => {
  const h = await fontApplicationFixture(t, config => {
    config.theme.font_heading = 'inter';
    config.fonts.heading = { family: 'Inter', localFont: false, googleFont: fontImports.inter };
  });
  h.theme.fonts = null;
  await h.apply();
  assert.ok(h.hosted().some(node => node.href === fontImports.inter));
});
