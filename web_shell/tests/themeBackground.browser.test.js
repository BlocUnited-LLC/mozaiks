import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';
import { reactAlias } from './artifactPreviewFixture.js';

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const workflowUi = path.resolve(shell, '../factory_app/workflows/ThemeCapture/ui');
const studioBrand = path.resolve(shell, '../factory_app/app/brand');
const chatUi = path.resolve(shell, '../chat-ui/src');
const origin = 'https://theme.test';
const image = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6XxkAAAAASUVORK5CYII=', 'base64');

test('ThemeCapture background choices work at desktop and phone sizes', async t => {
  const bundle = await build({
    stdin: { resolveDir: shell, loader: 'jsx', contents: `
      import {flushSync} from 'react-dom';
      import {createRoot} from 'react-dom/client';
      import {ThemeBackgroundPicker} from ${JSON.stringify(path.join(workflowUi, 'index.js'))};
      import {applyTheme,getTheme} from ${JSON.stringify(path.join(chatUi, 'styles/themeProvider.js'))};
      const root = createRoot(document.querySelector('main'));
      let event = 0;
      window.responses = [];
      window.mount = (payload = {}) => {
        window.responses = [];
        flushSync(() => root.render(<ThemeBackgroundPicker key={++event}
          payload={{app_id:'studio',user_id:'owner',chat_id:'theme-chat',background_color:'#152436',raster_available:true,can_generate:true,...payload}}
          onResponse={async response => {
            if (window.rejectResponse) throw new Error('Temporary failure');
            window.responses.push(response);
          }}/>));
      };
      applyTheme(await getTheme('default'));
      window.mount();
    ` },
    bundle: true, write: false, format: 'esm', jsx: 'automatic',
    loader: { '.js': 'jsx', '.css': 'empty' },
    nodePaths: [path.join(shell, 'node_modules')],
    define: { 'import.meta.env': '{}', 'process.env.NODE_ENV': '"test"', 'process.env': '{}' },
    alias: { ...reactAlias, '@mozaiks/chat-ui': chatUi },
    plugins: [{ name: 'scoped-chat-adapter', setup(builder) {
      builder.onResolve({ filter: /^@mozaiks\/chat-ui$/ }, () => ({ path: 'chat', namespace: 'theme-fixture' }));
      builder.onLoad({ filter: /.*/, namespace: 'theme-fixture' }, () => ({
        resolveDir: shell,
        contents: `
          import {RestApiAdapter} from ${JSON.stringify(path.join(chatUi, 'adapters/api.js'))};
          const chat = {api:new RestApiAdapter({baseUrl:location.origin,getAccessToken:()=> 'fixture-token'})};
          export const useOptionalChatUI = () => chat;
        `,
      }));
    } }],
  });
  const cssPath = path.join(shell, 'styles.css');
  const sources = [workflowUi, path.join(chatUi, 'platform/workflowSurfaceStyles.js')];
  const styles = await postcss([tailwindcss()]).process(
    (await fs.readFile(cssPath, 'utf8')) + sources.map(source => `\n@source "${source.replaceAll('\\', '/')}";`).join(''),
    { from: cssPath },
  );
  const browser = await chromium.launch();
  t.after(() => browser.close());

  for (const viewport of [{width:1440,height:900}, {width:390,height:844}]) {
    await t.test(viewport.width < 768 ? 'mobile' : 'desktop', async t => {
      const mobile = viewport.width < 768;
      const page = await browser.newPage({ viewport, isMobile: mobile, hasTouch: mobile });
      t.after(() => page.close());
      const uploads = [];
      const imageRequests = [];
      const errors = [];
      let rejectUpload = false;
      page.on('pageerror', error => errors.push(error.message));
      await page.route(origin + '/**', async route => {
        const request = route.request();
        const pathname = new URL(request.url()).pathname;
        if (pathname === '/fixture.js') {
          return route.fulfill({ contentType: 'text/javascript', body: bundle.outputFiles[0].text });
        }
        if (pathname === '/fixture.css') {
          return route.fulfill({ contentType: 'text/css', body: styles.css });
        }
        if (pathname === '/api/theme-config') {
          return route.fulfill({ path: path.join(studioBrand, 'theme_config.json'), contentType: 'application/json' });
        }
        if (pathname === '/api/themes/default') return route.fulfill({ status: 404 });
        if (/^\/fonts\/[\w.-]+\.ttf$/.test(pathname)) {
          const font = await fs.readFile(path.join(studioBrand, 'fonts', path.basename(pathname))).catch(() => null);
          return font ? route.fulfill({ body: font, contentType: 'font/ttf' }) : route.fulfill({ status: 404 });
        }
        if (pathname === '/api/chat/upload/studio/owner') {
          assert.equal(request.headers().authorization, 'Bearer fixture-token');
          assert.match(request.headers()['content-type'], /^multipart\/form-data/);
          assert.match(request.postData(), /name="chatId"\r\n\r\ntheme-chat/);
          uploads.push(pathname);
          if (rejectUpload) return route.fulfill({ status: 413 });
          return route.fulfill({ json: { success: true, attachment: { attachment_id: 'att_background' } } });
        }
        if (pathname === '/api/media/assets/studio/generated-art/content') {
          assert.equal(request.headers().authorization, 'Bearer fixture-token');
          imageRequests.push(pathname);
          return route.fulfill({ contentType: 'image/png', body: image });
        }
        assert.equal(pathname, '/');
        return route.fulfill({
          contentType: 'text/html',
          body: '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
            + '<link rel="stylesheet" href="/fixture.css"><main class="mx-auto max-w-xl p-3">'
            + '</main><script type="module" src="/fixture.js"></script>',
        });
      });
      await page.goto(origin);
      assert.deepEqual(errors, []);
      const choice = name => page.getByRole('radio', { name, exact: true });
      const submit = () => page.getByRole('button', { name: 'Continue', exact: true });
      const mount = payload => page.evaluate(value => window.mount(value), payload);
      const expectResponse = response => expect.poll(() => page.evaluate(() => window.responses)).toEqual([response]);
      const testImage = { name: 'night-sky.png', mimeType: 'image/png', buffer: image };
      const expectFits = () => expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(viewport.width);

      await expect(choice('Solid color')).toBeChecked();
      await expect(choice('Keep current')).toHaveCount(0);
      await expectFits();
      await submit().click();
      await expectResponse({ mode: 'solid' });
      assert.equal(uploads.length, 0);

      await mount({raster_available:false,generated_image:{url:'/api/media/assets/studio/generated-art/content'}});
      await expect(choice('Solid color')).toBeChecked();
      await expect(page.getByRole('radio')).toHaveCount(1);
      await expect(page.getByText('Image uploads and artwork generation are unavailable.')).toBeVisible();
      await expectFits();
      await submit().click();
      await expectResponse({ mode: 'solid' });
      assert.equal(imageRequests.length, 0);

      await mount({raster_available:false,can_keep:true,has_logo:true});
      await expect(choice('Keep current')).toBeChecked();
      await choice('Logo watermark').check();
      await expect(page.locator('input[type=file]')).toHaveCount(0);
      await submit().click();
      await expectResponse({ mode: 'logo' });
      assert.equal(uploads.length, 0);

      await mount({can_keep:true,has_logo:true});
      await expect(choice('Keep current')).toBeChecked();
      await submit().click();
      await expectResponse({ mode: 'keep' });
      await mount({has_logo:true});
      await choice('Logo watermark').check();
      await submit().click();
      await expectResponse({ mode: 'logo' });
      assert.equal(uploads.length, 0);

      await mount({});
      await choice('Logo watermark').check();
      await expect(submit()).toBeDisabled();
      await page.getByLabel('Choose a logo').setInputFiles(testImage);
      await submit().click();
      await expectResponse({ mode: 'logo', attachment_id: 'att_background' });
      assert.equal(uploads.length, 1);

      await mount({});
      await choice('Upload image').check();
      const fileInput = page.getByLabel('Choose a background image');
      await fileInput.setInputFiles({name:'document.txt',mimeType:'text/plain',buffer:Buffer.from('text')});
      await expect(page.getByRole('alert')).toHaveText('Choose a PNG, JPEG, or WebP image.');
      await expect(submit()).toBeDisabled();
      await fileInput.setInputFiles(testImage);
      const preview = page.locator('[aria-label="Chat background preview"] img');
      await expect(preview).toHaveAttribute('src', /^blob:/);
      await expect.poll(() => preview.evaluate(img => img.naturalWidth)).toBe(1);
      await expectFits();
      rejectUpload = true;
      await submit().click();
      await expect(page.getByRole('alert')).toHaveText('The image could not be uploaded. Try again.');
      rejectUpload = false;
      await page.evaluate(() => { window.rejectResponse = true; });
      await submit().click();
      await expect(page.getByRole('alert')).toHaveText('The background choice could not be submitted. Try again.');
      await page.evaluate(() => { window.rejectResponse = false; });
      await submit().click();
      await expectResponse({ mode: 'upload', attachment_id: 'att_background' });
      assert.equal(uploads.length, 3, 'A response retry should reuse the successfully uploaded image');

      await mount({can_generate:false});
      await expect(choice('Generate artwork')).toBeDisabled();
      await expect(page.getByText('Artwork generation requires an image-capable model.')).toBeVisible();

      await mount({error:'Artwork could not be generated. Choose another background.'});
      await expect(page.getByRole('alert')).toContainText('Choose another background.');
      await choice('Generate artwork').check();
      await page.getByLabel('Artwork direction (optional)').fill('  Subtle indigo clouds  ');
      await page.getByRole('button', {name:'Generate artwork',exact:true}).click();
      await expectResponse({ mode: 'generate', prompt: 'Subtle indigo clouds' });
      assert.equal(uploads.length, 3);

      await mount({generated_image:{url:'/api/media/assets/studio/generated-art/content'}});
      await expect(preview).toHaveAttribute('src', /^blob:/);
      await expect.poll(() => preview.evaluate(img => img.naturalWidth)).toBe(1);
      await expectFits();
      await page.getByRole('button', {name:'Use image',exact:true}).click();
      await expectResponse({ mode: 'generated' });
      assert.equal(imageRequests.length, 1);
      await mount({generated_image:{url:'https://untrusted.test/artwork'}});
      await expect(page.getByRole('alert')).toHaveText('The image preview could not be loaded.');
      await expect(page.getByRole('button', {name:'Use image',exact:true})).toBeDisabled();
      await page.getByRole('button', {name:'Choose another',exact:true}).click();
      await expectResponse({ mode: 'back' });
      assert.equal(imageRequests.length, 1);
      assert.deepEqual(errors, []);
    });
  }
});
