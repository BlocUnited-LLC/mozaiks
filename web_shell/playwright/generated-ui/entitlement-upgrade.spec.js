import { localDevelopmentAuth } from '../fixtures/localAuth.js';
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test } from '@playwright/test'

// The denial response is NOT hand-written here. It is loaded from the same
// fixture that tests/test_module_error_envelope_contract.py asserts against the
// real router construction, so this mock cannot drift from the backend.
//
// It had drifted: this spec mocked a flat body with status 403, while the
// backend returns {"detail": {...}} with status 402. The spec passed and
// certified a response the backend has never produced — which is why every real
// denial fell through to a raw "Module action failed" message in generated apps.
const ENVELOPE_FIXTURE = JSON.parse(
  readFileSync(
    resolve(
      dirname(fileURLToPath(import.meta.url)),
      '../../../tests/fixtures/module_error_envelope.json'
    ),
    'utf-8'
  )
)
const ENTITLEMENT_DENIAL = ENVELOPE_FIXTURE.entitlement_required

async function mockShellAndTheme(page) {
  await page.route('**/api/shell-config', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        version: '1.0.0',
        appName: 'Test App',
        appId: 'test-app',
        auth: localDevelopmentAuth,
        landing_spot: '/gated-feature',
        pages: [
          { path: '/gated-feature', component: 'GatedFeaturePage', id: 'gated-feature', label: 'Feature', order: 10, meta: { title: 'Gated Feature', requiresAuth: false } },
          { path: '/pricing', component: 'SchemaPage', schema: 'pricing', id: 'pricing', label: 'Pricing', order: 20, meta: { title: 'Pricing', requiresAuth: false } },
          { path: '/billing', component: 'SchemaPage', schema: 'billing', id: 'billing', label: 'Billing', order: 30, meta: { title: 'Billing', requiresAuth: true } },
        ],
        header: { logo: { wordmark: 'Test App', href: '/' }, pages: [], actions: [] },
        notifications: { show: false, path: '/notifications' },
        profile: { show: false },
        footer: { visible: false },
        mobile: { bottomBar: { visible: 'auto', items: [] } },
      }),
    })
  )

  for (const pattern of ['**/api/theme-config', '**/api/themes/**']) {
    await page.route(pattern, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
    )
  }

  for (const pattern of ['**/api/notifications/count', '**/api/workflows', '**/api/pages/**']) {
    await page.route(pattern, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify([]) })
    )
  }
}

const scopeKey = 'a'.repeat(64)
const capability = ENTITLEMENT_DENIAL.body.detail.capability_id
const plan = (plan_id, amount_cents, granted = true) => ({
  plan_id, label: plan_id, price: { amount_cents, currency: 'usd', interval: 'month' },
  capabilities: granted ? [capability] : ['other'],
})

async function fixture(page) {
  await mockShellAndTheme(page)
  const state = {
    grants: false, canManage: true, scope: scopeKey,
    calls: 0, checkouts: [], revision: 1,
    plans: [plan('Free', 0, false), plan('Basic', 500, false), plan('Pro', 1900), plan('Team', 2900)],
    code: 'ENTITLEMENT_REQUIRED', status: 402,
  }
  await page.route('**/api/modules/premium_reports/generate_report', route => {
    state.calls++
    return route.fulfill({ status: state.status, json: { detail: {
      ...ENTITLEMENT_DENIAL.body.detail, scope_key: scopeKey, error_code: state.code, error: 'Report unavailable',
    } } })
  })
  await page.route('**/api/subscriptions/access/**', route => {
    const checkout = route.request().url().includes('billing_portal')
    return route.fulfill({ json: { scope_key: state.scope, capability_id: checkout ? null : capability,
      granted: checkout ? state.canManage : state.grants } })
  })
  await page.route('**/api/modules/billing_portal/list_plans', route =>
    route.fulfill({ json: { success: true, default_plan_id: 'Free', revision: state.revision, plans: state.plans } }))
  await page.route('**/api/modules/billing_portal/get_subscription_status', route =>
    route.fulfill({ json: { success: true, on_free_plan: true } }))
  await page.route('**/api/modules/billing_portal/start_subscription_checkout', route => {
    state.checkouts.push(route.request().postDataJSON())
    return route.fulfill({ json: { success: true, checkout_url: 'https://checkout.example.test/pay' } })
  })
  await page.context().route('https://checkout.example.test/**', route => route.fulfill({ body: 'Checkout fixture' }))
  await page.goto('/gated-feature?stage=edit')
  await expect(page.getByText('Generate report', { exact: true })).toBeVisible()
  return state
}

const generate = page => page.getByRole('button', { name: 'Generate report' })
const dialog = page => page.getByRole('dialog', { name: 'Upgrade to unlock this feature' })

test('only qualifying plans appear on explicit attempts, without replacing the draft', async ({ page }) => {
  const state = await fixture(page)
  expect(state.calls).toBe(0)
  await page.getByLabel('Notes').fill('private report notes')
  await generate(page).focus()
  await generate(page).press('Enter')
  await expect(dialog(page)).toHaveCount(1)
  await expect(dialog(page).getByText('USD 19.00/month')).toBeVisible()
  await expect(dialog(page).getByText('USD 29.00/month')).toBeVisible()
  await expect(dialog(page).getByText('Basic', { exact: true })).toHaveCount(0)
  await expect(dialog(page).getByText('Free', { exact: true })).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(dialog(page)).toHaveCount(0)
  await expect(generate(page)).toBeFocused()
  await expect(page.getByLabel('Notes')).toHaveValue('private report notes')
  await expect(page).toHaveURL(/gated-feature\?stage=edit$/)
  expect(state.checkouts).toHaveLength(0)
})

test('schema form submissions share the dialog without replaying or resetting the form', async ({ page }) => {
  const state = await fixture(page)
  await page.route('**/api/pages/billing', route => route.fulfill({ json: {
    schema_version: 'mozaiks.app_page.v1', name: 'Billing', route: '/billing', title: 'Billing',
    layout: 'full-width', sections: [{ id: 'report', primitive: 'Form', config: {
      fields: [{ name: 'memo', type: 'text', label: 'Memo' }], submit_label: 'Submit report',
      submit_action: { label: 'Submit report', action_type: 'submit', href: '/api/modules/premium_reports/generate_report' },
    } }],
  } }))
  await page.goto('/billing')
  await page.getByLabel('Memo').fill('Draft only')
  await page.getByRole('button', { name: 'Submit report' }).click()
  await expect(dialog(page).getByText('Review Pro')).toBeVisible()
  await dialog(page).getByText('Continue without upgrading').click()
  await expect(page.getByLabel('Memo')).toHaveValue('Draft only')
  expect(state.calls).toBe(1)
  expect(state.checkouts).toHaveLength(0)
})

test('an ungated action makes no access, catalog or checkout calls', async ({ page }) => {
  await mockShellAndTheme(page)
  const billingCalls = []
  await page.route(/\/api\/(subscriptions|modules\/billing_portal)\//, route => {
    billingCalls.push(route.request().url())
    return route.abort()
  })
  await page.route('**/api/modules/premium_reports/generate_report', route => route.fulfill({ json: { success: true } }))
  await page.goto('/gated-feature')
  await generate(page).click()
  await expect(page.getByText('Report generated.')).toBeVisible()
  await expect(dialog(page)).toHaveCount(0)
  expect(billingCalls).toEqual([])
})

test('checkout opens once, carries only a nonce and waits for actual access', async ({ page }) => {
  const state = await fixture(page)
  await page.getByLabel('Notes').fill('private report notes')
  await generate(page).click()
  await dialog(page).getByRole('button', { name: 'Review Pro' }).click()
  const popup = page.waitForEvent('popup')
  await dialog(page).getByText('Continue to checkout').evaluate(button => { button.click(); button.click() })
  const tab = await popup
  await tab.waitForURL('https://checkout.example.test/pay')
  expect(state.checkouts).toHaveLength(1)
  const [checkout] = state.checkouts
  expect(checkout.plan_id).toBe('Pro')
  expect(checkout.revision).toBe(1)
  expect(new URL(checkout.success_url).pathname).toBe('/')
  expect([...new URL(checkout.success_url).searchParams.keys()]).toEqual(['upgrade_return'])
  expect(JSON.stringify(checkout)).not.toContain('private')
  expect(JSON.stringify(checkout)).not.toContain('stage')
  await tab.close()
  await page.bringToFront()
  await dialog(page).getByText('Check access').click()
  await expect(dialog(page).getByRole('status')).toContainText('Waiting')
  await page.reload()
  await expect(dialog(page).getByRole('status')).toContainText('Waiting')
  state.scope = 'b'.repeat(64)
  state.grants = true
  await dialog(page).getByText('Check access').click()
  await expect(dialog(page).getByRole('status')).toContainText('Could not verify')
  state.scope = scopeKey
  await dialog(page).getByText('Check access').click()
  await expect(dialog(page)).toHaveCount(0)
  await page.reload()
  await expect(generate(page)).toBeVisible()
  await expect(dialog(page)).toHaveCount(0)
  expect(state.calls).toBe(1)
  expect(state.checkouts).toHaveLength(1)
})

const bookmark = page => page.evaluate(() => sessionStorage.getItem('mozaiks:subscription-checkout'))

test('returning to the same draft rechecks a pending checkout without replaying the action', async ({ page }) => {
  const state = await fixture(page)
  const original = page.url()
  const resumeKey = '7'.repeat(64)
  await page.route('**/fixture-moduleApi.js', route => route.fulfill({
    path: resolve(dirname(fileURLToPath(import.meta.url)), '../fixtures/generated-app/app/ui/lib/moduleApi.js'),
    contentType: 'text/javascript',
  }))
  await page.evaluate(async key => {
    window.api = await import('/fixture-moduleApi.js')
    window.resumed = []
    await window.api.moduleAction('premium_reports', 'generate_report', { period: 'monthly' }, {},
      { upgradePrompt: { resumeKey: key } }).catch(() => {})
  }, resumeKey)
  await dialog(page).getByText('Review Pro').click()
  const popup = page.waitForEvent('popup')
  await dialog(page).getByText('Continue to checkout').click()
  const tab = await popup
  await tab.waitForURL('https://checkout.example.test/pay')
  await tab.close()
  await page.bringToFront()
  await page.evaluate(() => {
    history.pushState({}, '', '?stage=another')
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(dialog(page)).toHaveCount(0)
  state.grants = true
  state.scope = 'b'.repeat(64)
  await page.evaluate(({ original, resumeKey }) => {
    history.replaceState({}, '', original)
    window.api.registerUpgradeResume('8'.repeat(64), () => window.resumed.push('other draft'))
    window.api.registerUpgradeResume(resumeKey, () => window.resumed.push('original draft'))
  }, { original, resumeKey })
  await expect(dialog(page).getByRole('status')).toContainText('Could not verify')
  expect(await page.evaluate(() => window.resumed)).toEqual([])
  state.scope = scopeKey
  await dialog(page).getByText('Check access').click()
  await expect(dialog(page)).toHaveCount(0)
  expect(await page.evaluate(() => window.resumed)).toEqual(['original draft'])
  expect(await bookmark(page)).toBeNull()
  expect(state.calls).toBe(1)
  expect(state.checkouts).toHaveLength(1)
})

async function cancelCheckout(page, checkout) {
  const id = new URL(checkout.cancel_url).searchParams.get('upgrade_return')
  await page.evaluate(key => {
    const channel = new BroadcastChannel('mozaiks:checkout:' + key)
    channel.postMessage('cancelled')
    channel.close()
  }, id)
}

test('a refused quote permits a fresh review but never starts a replacement checkout automatically', async ({ page }) => {
  const state = await fixture(page)
  await page.route('**/api/modules/billing_portal/start_subscription_checkout', route => {
    state.checkouts.push(route.request().postDataJSON())
    state.revision++
    state.plans = [plan('Plus', 3400)]
    return route.fulfill({ json: { success: false, error_code: 'CATALOG_CHANGED' } })
  }, { times: 1 })
  await page.getByLabel('Notes').fill('private draft')
  await generate(page).click()
  await dialog(page).getByText('Review Pro').click()
  await dialog(page).getByText('Continue to checkout').click()
  await expect(dialog(page).getByText(/Checkout did not start/)).toBeVisible()
  expect(await bookmark(page)).toBeNull()
  await dialog(page).getByRole('button', { name: 'Review current plans' }).click()
  await expect(dialog(page).getByText('USD 34.00/month')).toBeVisible()
  await dialog(page).getByText('Review Plus').click()
  expect(state.checkouts).toHaveLength(1)
  const popup = page.waitForEvent('popup')
  await dialog(page).getByText('Continue to checkout').click()
  const tab = await popup
  await tab.waitForURL('https://checkout.example.test/pay')
  expect(state.checkouts.map(item => [item.plan_id, item.revision])).toEqual([['Pro', 1], ['Plus', 2]])
  expect(state.checkouts[0].success_url).not.toBe(state.checkouts[1].success_url)
  await dialog(page).getByText('Continue without upgrading').click()
  await expect(page.getByLabel('Notes')).toHaveValue('private draft')
  await cancelCheckout(page, state.checkouts[1])
  await expect.poll(() => bookmark(page)).toBeNull()
  await expect(dialog(page)).toHaveCount(0)
  await tab.close()
  expect(state.calls).toBe(1)
})

test('lost checkout response stays pending through reload until the original scope has access', async ({ page }) => {
  const state = await fixture(page)
  await page.route('**/api/modules/billing_portal/start_subscription_checkout', route => {
    state.checkouts.push(route.request().postDataJSON())
    return route.abort('connectionreset')
  })
  await generate(page).click()
  await dialog(page).getByText('Review Pro').click()
  await dialog(page).getByText('Continue to checkout').click()
  await expect(dialog(page).getByText(/could not be verified/)).toBeVisible()
  const saved = await bookmark(page)
  expect(saved).not.toBeNull()
  await page.reload()
  await expect(dialog(page).getByText(/Waiting for subscription/)).toBeVisible()
  await expect(dialog(page).getByText('Review Pro')).toHaveCount(0)
  expect(await bookmark(page)).toBe(saved)
  state.grants = true
  await dialog(page).getByText('Check access').click()
  await expect(dialog(page)).toHaveCount(0)
  expect(await bookmark(page)).toBeNull()
  expect(state.checkouts).toHaveLength(1)
  expect(state.calls).toBe(1)
})

test('another route cannot take a pending checkout and cancellation clears the bookmark', async ({ page }) => {
  const state = await fixture(page)
  const original = page.url()
  await generate(page).click()
  await dialog(page).getByText('Review Pro').click()
  const popup = page.waitForEvent('popup')
  await dialog(page).getByText('Continue to checkout').click()
  const tab = await popup
  await tab.waitForURL('https://checkout.example.test/pay')
  await dialog(page).getByText('Continue without upgrading').click()
  await page.goto('/gated-feature?stage=another')
  await generate(page).click()
  await expect(dialog(page).getByText(/original task/)).toBeVisible()
  await expect(dialog(page).getByText('Review Pro')).toHaveCount(0)
  await page.goto(original)
  await expect(dialog(page).getByText(/Waiting for subscription/)).toBeVisible()
  await cancelCheckout(page, state.checkouts[0])
  await expect(dialog(page)).toHaveCount(0)
  await tab.close()
  expect(state.checkouts).toHaveLength(1)
  expect(state.calls).toBe(2)
  expect(await page.evaluate(() => sessionStorage.getItem('mozaiks:subscription-checkout'))).toBeNull()
})

test('rechecks price changes and billing permissions without starting checkout', async ({ page }) => {
  const state = await fixture(page)
  await generate(page).click()
  await dialog(page).getByText('Review Pro').click()
  state.plans = [plan('Plus', 3400)]
  state.revision++
  await dialog(page).getByText('Continue to checkout').click()
  await expect(dialog(page).getByText('USD 34.00/month')).toBeVisible()
  await expect(dialog(page).getByText('Review Pro')).toHaveCount(0)
  await dialog(page).getByText('Continue without upgrading').click()
  state.canManage = false
  await generate(page).click()
  await expect(dialog(page).getByRole('button', { name: 'Ask your billing administrator' })).toBeDisabled()
  expect(state.checkouts).toHaveLength(0)
})

test('an unrelated 402, low balance, anonymous actor or access denial never opens an offer', async ({ page }) => {
  const state = await fixture(page)
  for (const [status, code] of [[402, 'INVOICE_DUE'], [402, 'INSUFFICIENT_TOKENS'], [401, 'AUTH_REQUIRED'], [403, 'PERMISSION_DENIED']]) {
    state.status = status
    state.code = code
    await generate(page).click()
    await expect(page.getByText('Report unavailable', { exact: true })).toBeVisible()
    await expect(dialog(page)).toHaveCount(0)
  }
  expect(state.checkouts).toHaveLength(0)
})

test('pricing refresh moves a published feature between plans without a reload', async ({ page }) => {
  await mockShellAndTheme(page)
  await page.route('**/api/pages/pricing', route => route.fulfill({ json: {
    schema_version: 'mozaiks.app_page.v1', name: 'Pricing', route: '/pricing', title: 'Pricing',
    layout: 'full-width', sections: [{ id: 'plan-catalog', primitive: 'PricingCatalog', config: {
      api_endpoint: '/api/modules/billing_portal/list_plans', plans_key: 'plans',
    } }],
  } }))
  let revision = 1
  await page.route('**/api/modules/billing_portal/list_plans', route => route.fulfill({ json: {
    success: true, revision, plans: ['Basic', 'Pro'].map((label, index) => ({
      plan_id: label, label, capabilities: index + 1 === revision
        ? ['feature.module.reports.export_report', 'protected.internal'] : [],
    })),
  } }))
  await page.goto('/pricing')
  const feature = label => page.getByRole('article').filter({ has: page.getByRole('heading', { name: label, exact: true }) })
    .getByText('Reports · Export report', { exact: true })
  await expect(feature('Basic')).toBeVisible()
  await expect(feature('Pro')).toHaveCount(0)
  await expect(page.getByText(/protected|internal/i)).toHaveCount(0)
  revision++
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(feature('Pro')).toBeVisible()
  await expect(feature('Basic')).toHaveCount(0)
})

async function renewal(page, linked = true) {
  await mockShellAndTheme(page)
  const review_id = 'c'.repeat(64)
  const date = '2027-02-15T11:00:00+00:00'
  const decisions = []
  const reads = []
  await page.route('**/api/pages/billing', route => route.fulfill({ json: {
    schema_version: 'mozaiks.app_page.v1', name: 'Billing', route: '/billing', title: 'Billing',
    layout: 'full-width', sections: [
      { id: 'billing-catalog', primitive: 'PricingCatalog', config: {
        api_endpoint: '/api/modules/billing_portal/list_plans', subscriber_controls: true, plans_key: 'plans',
      } },
    ],
  } }))
  await page.route('**/api/modules/billing_portal/list_plans', route => route.fulfill({ json: { success: true, plans: [] } }))
  await page.route('**/api/modules/billing_portal/review_subscription_change', route => {
    reads.push(route.request().postDataJSON())
    return route.fulfill({ json: { success: true, reviews: [{
      review_id, version: 3, subject: 'Renewal for Reports', status: 'consent_required',
      body: 'From USD 19.00 to USD 29.00 per month. Without your agreement the current price stays in place.',
      renewal_at: date, first_charge_at: date, deadline: date,
      can_switch: true, can_consent: true, can_cancel: true,
      alternatives: [{ plan_id: 'starter', label: 'Starter', effective_at: date,
        price: { amount_cents: 1000, currency: 'usd', interval: 'month' } }],
    }] } })
  })
  await page.route('**/api/modules/billing_portal/decide_subscription_change', route => {
    decisions.push(route.request().postDataJSON())
    return route.fulfill({ json: { success: true, reviews: [] } })
  })
  await page.goto(linked ? '/billing?review_id=' + review_id + '&action=cancel' : '/billing')
  await expect(page.getByText('Renewal for Reports')).toBeVisible()
  expect(reads.at(-1)).toEqual(linked ? { review_id } : {})
  expect(decisions).toHaveLength(0)
  return { decisions, review_id }
}

test('a notice only opens the review and cancellation needs separate confirmation', async ({ page }) => {
  const { decisions, review_id } = await renewal(page)
  await page.getByRole('button', { name: 'Cancel subscription' }).click()
  await expect(page.getByRole('dialog')).toContainText('15 Feb 2027 11:00:00 GMT')
  await page.getByRole('button', { name: 'Go back' }).click()
  expect(decisions).toHaveLength(0)
  await page.getByRole('button', { name: 'Cancel subscription' }).click()
  await page.getByRole('button', { name: 'Confirm cancellation' }).evaluate(button => { button.click(); button.click() })
  await expect(page.getByText(/Cancellation confirmed/)).toBeVisible()
  expect(decisions).toEqual([{ review_id, action: 'cancel', version: 3 }])
})

test('billing settings show alternatives and require review of the new cost and effective date', async ({ page }) => {
  const { decisions, review_id } = await renewal(page, false)
  await page.getByText('Change plan', { exact: true }).click()
  await page.getByRole('button', { name: /Starter/ }).click()
  const confirmation = page.getByRole('dialog')
  await expect(confirmation).toContainText('USD 10.00/month')
  await expect(confirmation).toContainText('15 Feb 2027 11:00:00 GMT')
  expect(decisions).toHaveLength(0)
  await confirmation.getByText('Confirm switch').click()
  await expect(page.getByText(/Plan change confirmed/)).toBeVisible()
  expect(decisions).toEqual([{ review_id, action: 'switch', version: 3, plan_id: 'starter' }])
})

test('an expired review cannot authorize a change or offer another checkout', async ({ page }) => {
  await renewal(page)
  await page.route('**/api/modules/billing_portal/decide_subscription_change', route =>
    route.fulfill({ status: 403, json: { detail: { error_code: 'PERMISSION_DENIED' } } }))
  await page.getByText('Review new terms').click()
  await page.getByRole('button', { name: 'Confirm new terms' }).click()
  await expect(page.getByText(/decision could not be confirmed/)).toBeVisible()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByText('Reload subscription')).toBeVisible()
})
