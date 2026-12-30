import assert from 'node:assert/strict'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { chromium, expect } from '@playwright/test'
import { build } from 'esbuild'

const shell = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const component = path.join(shell, '../chat-ui/src/ui/components/CustomerPlansEditor.jsx')
const feature = 'feature.module.reports.export_report'

test('owner edits and subscription chat share the draft, preview and explicit publish', async t => {
  const bundle = await build({
    stdin: { contents: `
      import React from 'react'
      import {createRoot} from 'react-dom/client'
      import {CustomerPlansEditor} from ${JSON.stringify(component)}
      createRoot(document.getElementById('root')).render(<CustomerPlansEditor
        request={window.request} onChat={window.openChat}
      />)`, resolveDir: shell, loader: 'jsx' },
    bundle: true, write: false, jsx: 'automatic', loader: { '.js': 'jsx' },
    // CI installs ChatUI separately. Hooks and the renderer must share React.
    alias: { react: path.join(shell, 'node_modules/react'), 'react-dom': path.join(shell, 'node_modules/react-dom') },
    nodePaths: [path.join(shell, 'node_modules')], define: { 'process.env.NODE_ENV': '"test"' },
  })
  const browser = await chromium.launch()
  t.after(() => browser.close())
  for (const width of [390, 1280]) await t.test(width + 'px', async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } })
    try {
      page.setDefaultTimeout(4500)
      await page.setContent('<main id="root"></main>')
      await page.evaluate(feature => {
        const state = {
          version: 0, revision: 0, features: [feature], default_plan_id: 'free', history: [], chat_id: 'ended',
          replacements: {}, sync: { status: 'ready' }, can_transition: true,
          live: [{ plan_id: 'free', label: 'Free', capabilities: [feature] },
            { plan_id: 'team', label: 'Team', description: 'Shared reports for a small team.',
              price: { amount_cents: 500, currency: 'usd', interval: 'month' }, capabilities: [feature] }],
        }
        window.posts = []
        window.chatAttempts = []
        window.openChat = async (state, prompt) => {
          window.chatAttempts.push([state.version, prompt])
          if (state.chat_id === 'ended' && !prompt) throw new Error('Describe your changes in 1 to 3000 characters.')
          window.chat = { state, prompt }
        }
        window.request = async (method, data) => {
          if (method === 'POST') {
            if (data.version !== state.version) throw new Error('Stale catalog')
            window.posts.push(data)
            state.version++
            if (data.action === 'save') Object.assign(state, { draft: data.plans, preview: null, chat_id: null })
            if (data.action === 'preview') state.preview = {
              transition: data.transition, affected: 1, preview_id: 'approved',
              recipients: [{ label: 'Pat', renewal_at: 'Feb 1 UTC', deadline: 'Jan 31 UTC', first_charge_at: 'Feb 1 UTC' }],
              changes: state.live.map((before, i) => ({ plan_id: before.plan_id, before, after: state.draft[i] })),
            }
            if (data.action === 'preview') state.sync = { status: 'ready' }
            if (data.action === 'discard') Object.assign(state, { draft: null, preview: null, sync: { status: 'ready' } })
            if (data.action === 'publish') {
              if (window.syncFails) state.sync = { status: 'failed' }
              else Object.assign(state, { live: state.draft, draft: null, preview: null, revision: 1 })
            }
          }
          return structuredClone(state)
        }
      }, feature)
      await page.addScriptTag({ content: bundle.outputFiles[0].text })
      const action = name => page.getByRole('button', { name, exact: true })
      const prompt = page.getByLabel('What would you like to change?')
      // Each plan says what it is for, not only what it costs.
      await expect(page.getByText('Shared reports for a small team.')).toBeVisible()
      await expect(prompt).toHaveCount(0)
      await action('Resume subscription chat').click()
      await expect(page.getByRole('alert')).toContainText('Describe your changes')
      await prompt.fill('Compare the current plans')
      assert.deepEqual(await page.evaluate(() => window.chatAttempts), [[0, '']])
      await action('Open subscription chat').click()
      await expect(page.getByRole('alert')).toHaveCount(0)
      assert.deepEqual(await page.evaluate(() => window.chatAttempts), [[0, ''], [0, 'Compare the current plans']])
      assert.deepEqual(await page.evaluate(() => window.posts), [])
      const price = page.getByLabel('Price for Team')
      for (const edit of ['12.50', '']) {
        await price.fill(edit)
        await action('Discard changes').click()
        await expect(page.getByRole('status')).toContainText('Up to date')
        await expect(price).toHaveValue('5.00')
        assert.equal(await price.evaluate(input => input.validity.valid), true)
      }
      assert.deepEqual(await page.evaluate(() => window.posts), [])
      const access = page.getByRole('checkbox', { name: 'Reports · Export report on Free' })
      await access.focus()
      await page.keyboard.press('Space')
      await expect(access).not.toBeChecked()
      await page.getByLabel('Price for Team').fill('12.50')
      await prompt.fill('Review Team benefits')
      await action('Save draft and open subscription chat').click()
      const chat = await page.evaluate(() => window.chat)
      assert.equal(chat.state.draft[1].price.amount_cents, 1250)
      assert.deepEqual(chat.state.draft[0].capabilities, [])
      assert.equal(chat.state.live[1].price.amount_cents, 500)
      await page.getByRole('checkbox', { name: /Move existing subscribers/ }).check()
      await action('Preview changes').click()
      await page.getByText('Review recipients and renewal dates').click()
      await expect(page.getByText(/Decision by Jan 31 UTC/)).toBeVisible()
      await expect(action('Publish customer plans')).toBeDisabled()
      await page.getByRole('checkbox', { name: /I reviewed affected subscribers/ }).check()
      await action('Publish customer plans').click()
      await expect(page.getByRole('status')).toContainText('Live revision 1')
      const posts = await page.evaluate(() => window.posts)
      assert.deepEqual(posts.map(item => item.action), ['save', 'preview', 'publish'])
      assert.equal(posts[2].confirm_transition, true)
      await page.evaluate(() => { window.syncFails = true })
      await page.getByLabel('Price for Team').fill('18.00')
      await page.getByRole('checkbox', { name: /Move existing subscribers/ }).check()
      await action('Preview changes').click()
      const confirm = page.getByRole('checkbox', { name: /I reviewed affected subscribers/ })
      await confirm.check()
      await action('Publish customer plans').click()
      await expect(page.getByRole('status')).toContainText('Sync failed')
      await action('Refresh change preview').focus()
      await page.keyboard.press('Enter')
      await expect(action('Publish customer plans')).toBeDisabled()
      await expect(confirm).not.toBeChecked()
      await confirm.check()
      await action('Publish customer plans').click()
      await action('Discard unpublished draft').click()
      await expect(page.getByLabel('Price for Team')).toHaveValue('12.50')
      await expect(page.getByRole('status')).toContainText('Live revision 1')
      assert.deepEqual(await page.evaluate(() => window.posts.slice(3).map(item => item.action)),
        ['save', 'preview', 'publish', 'preview', 'publish', 'discard'])
    } finally { await page.close() }
  })
})
