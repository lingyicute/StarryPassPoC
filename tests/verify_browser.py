#!/usr/bin/env python3
"""真实 Chromium + 可控 Worker/时钟回归；只操作临时站点，不修改源码。
运行依赖：pip install playwright==1.64.1 && python -m playwright install --with-deps chromium
"""
import asyncio
import functools
import http.server
import json
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import time

from playwright.async_api import async_playwright

from verify_network_timeout import run_network_timeout_checks

ROOT = Path(__file__).resolve().parents[1]
BASE_PASSWORD = 'WueNKY^SRHRh4!DL'
FAKE_PASSWORD = 'LatestResult1!Ab'
CHECKS = 0
MOCK_WORKER = """(() => {
    window.__workers = [];
    window.Worker = class {
        constructor() { this.messages = []; this.terminated = false; __workers.push(this); }
        postMessage(payload) { this.messages.push(payload); }
        terminate() { this.terminated = true; }
        reply(data) { if (this.onmessage) this.onmessage({data}); }
    };
})();"""
WASM_PROBE = """(() => {
    globalThis.__wasmCompiled = 0;
    if (typeof WebAssembly === 'object') WebAssembly.Module = new Proxy(WebAssembly.Module, {
        construct(target, args) {
            const module = Reflect.construct(target, args);
            globalThis.__wasmCompiled++;
            return module;
        }
    });
})();"""


def check(condition, name):
    global CHECKS
    assert condition, name
    CHECKS += 1


async def poll(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError('timed out waiting for browser state')


async def ready(page):
    await poll(lambda: page.evaluate("!document.getElementById('copy-btn').disabled && document.getElementById('derive-bar').hidden"))


async def fill(page, master='correct horse battery staple', code='github'):
    await page.fill('#master-input', master)
    await page.fill('#code-input', code)


async def requests(page, index=-1):
    return await page.evaluate("index => __workers.at(index).messages.filter(m => m.type === 'derive')", index)


async def reply(page, payload, password=FAKE_PASSWORD, index=-1):
    await page.evaluate("args => __workers.at(args.index).reply({id: args.id, ok: true, password: args.password})",
                        {'index': index, 'id': payload['id'], 'password': password})


async def mock_page(browser, url):
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    await page.clock.install()
    await page.add_init_script(MOCK_WORKER)
    await page.goto(url)
    await page.evaluate("document.getElementById('policy').open = true")
    return context, page


async def test_change_only(browser, url):
    context, page = await mock_page(browser, url)
    try:
        change = "(el, value) => { el.value = value; el.dispatchEvent(new Event('change')); }"
        await page.eval_on_selector('#code-input', change, 'github')
        check(await page.is_enabled('#reset-btn') and await page.is_visible('#clear-code-btn'),
              'change-only site entry enables clearing an incomplete form')
        await page.eval_on_selector('#master-input', change, 'correct horse battery staple')
        await page.clock.run_for(300)
        check(len(await requests(page)) == 1, 'change-only initial fill starts one derivation')
        await reply(page, (await requests(page))[0])
        for field in ('master', 'code'):
            selector = f'#{field}-input'
            await page.eval_on_selector(selector, "el => { el.value += 'X'; el.dispatchEvent(new Event('change')); }")
            check(not await page.is_enabled('#copy-btn') and await page.inner_text('#password-output') != FAKE_PASSWORD,
                  f'change-only {field} edit removes the stale result immediately')
            await page.clock.run_for(300)
            task = (await requests(page))[-1]
            check(task[field] == await page.input_value(selector), f'change-only {field} edit reaches the worker')
            await page.dispatch_event(selector, 'change')
            await reply(page, task)
            await page.dispatch_event(selector, 'change')
            check(await page.is_enabled('#copy-btn'), 'unchanged commits preserve pending and rendered results')
        await page.clock.run_for(300)
        check(len(await requests(page)) == 3, 'unchanged commits do not restart derivation')
        await page.fill('#code-input', 'failed-task')
        await page.clock.run_for(300)
        failed = (await requests(page))[-1]
        await page.evaluate('id => __workers.at(-1).reply({id, ok: false})', failed['id'])
        await page.dispatch_event('#code-input', 'change')
        await page.clock.run_for(300)
        check(len(await requests(page)) == 4, 'commit after a failed task does not trigger a retry')
        await page.eval_on_selector('#code-input', change, '   ')
        check('请填写完整' in await page.inner_text('#password-output') and await page.is_enabled('#clear-code-btn'),
              'change-only whitespace leaves the form incomplete but clearable')
        await page.eval_on_selector('#code-input', change, 'restored')
        await page.clock.run_for(300)
        check(len(await requests(page)) == 5, 'change-only refill after clearing starts a new task')
    finally:
        await context.close()


async def test_queue(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await page.fill('#master-input', 'a')
        check(await page.evaluate("""() => {
            const observer = new MutationObserver(() => {});
            for (const btn of document.querySelectorAll('#clear-code-btn, #reset-btn')) {
                observer.observe(btn, {attributes: true});
            }
            const master = document.getElementById('master-input');
            master.value += 'b';
            master.dispatchEvent(new Event('input'));
            const count = observer.takeRecords().length;
            observer.disconnect();
            return count;
        }""") == 0, 'typing with an empty site does not rewrite unchanged button attributes')
        await fill(page)
        await page.evaluate("""() => {
            window.__resultChanges = new MutationObserver(records => { __mutations += records.length; });
            for (const id of ['password-output', 'copy-btn', 'strength', 'derive-bar', 'pwd-length']) {
                __resultChanges.observe(document.getElementById(id), {attributes:true, childList:true, subtree:true});
            }
            window.__mutations = 0;
        }""")
        await page.clock.run_for(300)
        check(await page.evaluate('() => { __resultChanges.disconnect(); return __mutations; }') == 0,
              'debounce dispatch does not redraw the unchanged generating state')
        first = (await requests(page))[0]
        await reply(page, first)
        check(await page.is_enabled('#copy-btn'), 'mock baseline available')
        await page.fill('#code-input', 'changed')
        check(not await page.is_enabled('#copy-btn'), 'edit invalidates copy before debounce')
        check(await page.inner_text('#strength-label') == '—', 'edit also invalidates strength')
        await page.clock.run_for(300)
        second = (await requests(page))[-1]
        await page.fill('#code-input', 'latest')
        await page.clock.run_for(300)
        check(len(await requests(page)) == 2, 'only one derive may be in the Worker')
        await page.evaluate('__workers.at(-1).reply({id: -1, ok: true, password: "bad"})')
        check(len(await requests(page)) == 2, 'unknown reply does not release the current task')
        await reply(page, second)
        third = (await requests(page))[-1]
        check(third['code'] == 'latest', 'pending request coalesces to latest input')
        await reply(page, second)
        await reply(page, third)
        check(await page.inner_text('#password-output') == FAKE_PASSWORD, 'duplicate old reply cannot discard current result')
        await page.fill('#code-input', 'malformed-result'); await page.clock.run_for(300)
        malformed = (await requests(page))[-1]
        await page.evaluate('id => __workers[0].reply({id, ok: true, password: null})', malformed['id'])
        check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar'), 'malformed success is fail-closed without stuck spinner')
        await page.click('#mode-chips [data-mode=pin]')
        check(not await page.is_enabled('#copy-btn'), 'strategy change immediately invalidates output')
        await page.clock.run_for(300)
        pin = (await requests(page))[-1]
        check(pin['length'] == 6, 'PIN retains original six-digit default')
        await reply(page, pin, '845961')
        check('PIN' in await page.inner_text('#strength-label'), 'PIN never rated extreme')
        check(await page.eval_on_selector_all('#len-chips .chip', "els => els.every(e => e.disabled && e.getAttribute('aria-pressed') === 'false')"), 'PIN length chips disabled without false highlight')
        await page.click('#mode-chips [data-mode=full]')
        await page.clock.run_for(300)
        full = (await requests(page))[-1]
        check(full['length'] == 16, 'return from PIN restores full length')
        await reply(page, full)
        await page.fill('#counter-input', '2')
        check(not await page.is_enabled('#copy-btn'), 'counter input invalidates result before blur')
        await page.clock.run_for(300)
        counter = (await requests(page))[-1]
        check(counter['counter'] == 2, 'counter input is used without requiring change/blur')
        await reply(page, counter)
        await page.dispatch_event('#counter-input', 'change')
        check(await page.is_enabled('#copy-btn') and await page.inner_text('#password-output') == FAKE_PASSWORD,
              'counter blur/change without value change preserves derived password')
        await page.fill('#counter-input', '02')
        check(await page.is_enabled('#copy-btn') and await page.inner_text('#password-output') == FAKE_PASSWORD,
              'counter input without clamped value change preserves derived password')
        await page.fill('#counter-input', '3')
        await page.clock.run_for(300)
        stale = (await requests(page))[-1]
        await page.eval_on_selector('#counter-input', "el => { el.value = '07'; }")
        await reply(page, stale)
        check(not await page.is_enabled('#copy-btn'), 'a silent focused counter edit rejects an in-flight stale result')
        await page.clock.run_for(300)
        fresh = (await requests(page))[-1]
        check(fresh['id'] != stale['id'] and fresh['counter'] == 7 and await page.input_value('#counter-input') == '07',
              'silent counter recovery uses the live number without rewriting focused text')
        await reply(page, fresh)
        await page.fill('#code-input', 'active-before-silent')
        await page.clock.run_for(300)
        active = (await requests(page))[-1]
        await page.fill('#code-input', 'queued-before-silent')
        await page.clock.run_for(300)
        await page.eval_on_selector('#code-input', "el => { el.value = 'live-after-queue'; }")
        await reply(page, active)
        check(not await page.is_enabled('#copy-btn'), 'a silently invalidated queued request does not render the active result')
        await page.clock.run_for(300)
        fresh = (await requests(page))[-1]
        check(fresh['code'] == 'live-after-queue', 'after the queue drains, refresh picks up the silent site-code edit')
        await reply(page, fresh)
        await page.fill('#counter-input', '100000')
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        await page.click('#ctr-dec')
        await page.clock.run_for(300)
        check((await requests(page))[-1]['counter'] == 9998, 'decrement steps from clamped counter value')
        await reply(page, (await requests(page))[-1])
        before_req_count = len(await requests(page))
        await page.fill('#code-input', 'pre-ime-debounce')
        await page.evaluate("""() => {
            const input = document.getElementById('code-input');
            input.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
            input.value = 'ime-raw';
            input.dispatchEvent(new InputEvent('input', {bubbles: true, isComposing: true}));
        }""")
        # 真实点击会让代号框失焦并结束组合态；这里用合成点击保持焦点，模拟组合期间的策略变更。
        await page.dispatch_event('#ctr-inc', 'click')
        check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar'),
              'IME composition immediately invalidates previous output without stuck busy bar')
        await page.clock.run_for(300)
        check(len(await requests(page)) == before_req_count, 'IME composition does not trigger KDF before compositionend')
        await page.evaluate("""() => {
            const input = document.getElementById('code-input');
            input.value = 'ime-done';
            input.dispatchEvent(new CompositionEvent('compositionend', {bubbles: true}));
        }""")
        await page.clock.run_for(300)
        check(len(await requests(page)) == before_req_count + 1 and (await requests(page))[-1]['code'] == 'ime-done'
              and (await requests(page))[-1]['counter'] == 9999,
              'compositionend dispatches derivation for committed text after mid-IME policy change')
        await page.evaluate("""() => {
            const ctr = document.getElementById('counter-input');
            ctr.value = '09999';
            ctr.dispatchEvent(new FocusEvent('blur'));
        }""")
        check(await page.input_value('#counter-input') == '9999', 'counter blur normalizes raw text even without change event')
        await reply(page, (await requests(page))[-1])
        before_blur_count = len(await requests(page))
        await page.focus('#code-input')
        await page.evaluate("""() => {
            const input = document.getElementById('code-input');
            input.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
            input.value = 'ime-blur';
            input.dispatchEvent(new InputEvent('input', {bubbles: true, isComposing: true}));
        }""")
        await page.clock.run_for(300)
        check(len(await requests(page)) == before_blur_count, 'IME composition holds KDF while the field keeps focus')
        await page.click('#ctr-dec')
        await page.clock.run_for(300)
        check(len(await requests(page)) == before_blur_count + 1 and (await requests(page))[-1]['code'] == 'ime-blur'
              and (await requests(page))[-1]['counter'] == 9998,
              'blur without compositionend ends composition and resumes derivation')
        await reply(page, (await requests(page))[-1])
        await page.fill('#counter-input', '1e2'); await page.clock.run_for(300)
        check((await requests(page))[-1]['counter'] == 100,
              'number input exponent notation uses its numeric value, not a parseInt prefix')
        await reply(page, (await requests(page))[-1])
        await page.click('#visibility-btn')
        check(await page.get_attribute('#master-input', 'type') == 'text', 'visibility toggle reveals master input')
        await page.evaluate("""() => {
            const wave = document.createElement('span');
            wave.className = 'ripple-wave';
            document.getElementById('visibility-btn').appendChild(wave);
            document.getElementById('snackbar').classList.add('is-visible');
        }""")
        await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
        check(await page.get_attribute('#master-input', 'type') == 'password' and not await page.is_enabled('#copy-btn')
              and await page.input_value('#master-input') == ''
              and await page.inner_text('#password-output') == '请输入主密码和代号'
              and await page.locator('.ripple-wave').count() == 0
              and not await page.evaluate("document.getElementById('snackbar').classList.contains('is-visible')"),
              'pagehide clears the master, displayed password, snackbar and ripples from DOM')
        await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        await page.clock.run_for(300)
        check(await page.input_value('#master-input') == '' and not await page.is_enabled('#copy-btn'),
              'BFCache restore never silently derives with the old master')
        await page.fill('#master-input', 'correct horse battery staple')
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        await page.fill('#master-input', '')
        check(not await page.is_enabled('#copy-btn'), 'manual clear invalidates immediately')
        check(await page.evaluate("__workers.at(-1).messages.some(m => m.type === 'wipe')"),
              'manual clear wipes cached Worker session key')
        await page.clock.run_for(300)
        check(await page.inner_text('#password-output') == '请填写完整的主密码和代号', 'manual clear stays empty')
    finally:
        await context.close()
    print('PASS browser: queue, stale replies, PIN and input invalidation')


async def test_history_wipes_master(playwright, url, state):
    # Playwright normally disables BFCache. Exercise an actual history restore
    # with BFCache enabled, rather than only dispatching synthetic events.
    state['allow_bfcache'] = True  # no-store responses deliberately disable BFCache
    browser = await playwright.chromium.launch(
        channel='chromium', args=['--ignore-certificate-errors'], ignore_default_args=['--disable-back-forward-cache'])
    context = await browser.new_context(ignore_https_errors=True, service_workers='block')
    page = await context.new_page()
    await page.add_init_script(MOCK_WORKER)
    try:
        await page.goto(url)
        await fill(page)
        await poll(lambda: page.evaluate("__workers[0].messages.some(m => m.type === 'derive')"))
        await reply(page, (await requests(page))[-1])
        check(await page.is_enabled('#copy-btn'), 'history test starts with a derived password')
        await page.evaluate("""() => {
            window.__historyRestored = false;
            window.addEventListener('pageshow', e => { if (e.persisted) window.__historyRestored = true; });
        }""")
        await page.goto(url + '?away=1')
        await page.go_back(wait_until='commit')
        await poll(lambda: page.evaluate('window.__historyRestored === true'))
        check(await page.evaluate('window.__historyRestored === true'), 'browser actually restored from BFCache')
        check(await page.input_value('#master-input') == '' and await page.input_value('#code-input') == 'github',
              'history restore retains the site code but not the master password')
        check(not await page.is_enabled('#copy-btn') and '请填写完整' in await page.inner_text('#password-output'),
              'history restore neither displays nor re-derives the old password')
        check(await page.evaluate('__workers.length') == 1, 'history restore does not start another Worker')
    finally:
        await context.close()
        await browser.close()
        state['allow_bfcache'] = False
    print('PASS browser: actual BFCache history restore clears master')


async def test_clear_inflight(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await fill(page); await page.clock.run_for(300)
        first = (await requests(page))[-1]
        await page.evaluate('() => { window.__lateClearReply = __workers[0].onmessage; }')
        await page.fill('#master-input', '')
        check(await page.evaluate('__workers[0].terminated'), 'clearing a busy master terminates the old Worker')
        check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar'),
              'clearing a busy master removes output and busy state immediately')
        await page.fill('#master-input', 'new master'); await page.clock.run_for(300)
        check(await page.evaluate('__workers.length') == 2, 're-entry starts a fresh Worker without waiting for the old KDF')
        latest = (await requests(page))[-1]
        await page.evaluate("id => __lateClearReply({data: {id, ok:true, password:'LatestResult1!Ab'}})", first['id'])
        check(not await page.is_enabled('#copy-btn') and not await page.is_hidden('#derive-bar'),
              'late completion from the terminated Worker cannot finish its replacement')
        await reply(page, latest)
        check(await page.is_enabled('#copy-btn'), 'fresh Worker result is usable')
        await page.fill('#code-input', 'busy-code'); await page.clock.run_for(300)
        await page.fill('#code-input', '')
        check(await page.evaluate('__workers[1].terminated'), 'clearing a busy site code also terminates the Worker')
        await page.fill('#code-input', 'github'); await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        check(await page.is_enabled('#copy-btn'), 'derivation recovers after clearing the code')
    finally:
        await context.close()
    print('PASS browser: clear cancels in-flight work and stale replies')


async def test_timeout_and_reset(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await fill(page); await page.clock.run_for(300)
        first = (await requests(page))[0]
        await page.evaluate('() => { window.__lateHandler = __workers[0].onmessage; }')
        await page.fill('#code-input', 'newest'); await page.clock.run_for(300)
        await page.clock.run_for(60001)
        check(await page.evaluate('__workers[0].terminated'), 'watchdog terminates hung Worker')
        check(await page.evaluate('__workers.length') == 2, 'pending task gets a fresh Worker')
        latest = (await requests(page))[-1]
        check(latest['code'] == 'newest', 'watchdog retries only the latest pending task')
        await page.evaluate("id => __lateHandler({data: {id, ok:true, password:'OLD'}})", first['id'])
        await reply(page, latest)
        check(await page.inner_text('#password-output') == FAKE_PASSWORD, 'late old Worker cannot destroy new task')
        await page.fill('#code-input', 'slow-but-alive'); await page.clock.run_for(300)
        slow = (await requests(page))[-1]
        check(slow.get('heartbeat') is True, 'derive requests opt in to progress heartbeats')
        for _ in range(3):
            await page.clock.run_for(50000)
            await page.evaluate("id => __workers.at(-1).reply({id, type: 'progress'})", slow['id'])
        check(not await page.evaluate('__workers.at(-1).terminated') and await page.is_visible('#derive-bar')
              and await page.evaluate('__workers.length') == 2, 'progress heartbeats keep a slow Worker alive past 60 s')
        await reply(page, slow)
        check(await page.inner_text('#password-output') == FAKE_PASSWORD and await page.is_hidden('#derive-bar'),
              'slow Worker result is accepted after heartbeats')
        await page.fill('#code-input', 'will-timeout'); await page.clock.run_for(300)
        await page.clock.run_for(60001)
        check(await page.evaluate('__workers.at(-1).terminated'), 'latest timed-out Worker also terminates')
        check('超时' in await page.inner_text('#password-output'), 'timeout shown only for current task')
        check(await page.is_hidden('#derive-bar') and not await page.is_enabled('#copy-btn'), 'timeout cannot leave spinner or stale copy')
        await page.fill('#code-input', 'after-timeout'); await page.clock.run_for(300)
        check(await page.evaluate('__workers.length') == 3, 'next input recovers after timeout')
        await page.click('#reset-btn')
        check(await page.evaluate('__workers.at(-1).terminated'), 'reset cancels in-flight computation')
        await page.clock.run_for(60001)
        check(await page.inner_text('#password-output') == '请输入主密码和代号', 'reset cannot be overwritten by timeout')
        check(not await page.is_enabled('#copy-btn'), 'reset cannot re-enable copy')
        await fill(page); await page.click('#reset-btn'); await page.clock.run_for(300)
        check(await page.evaluate('__workers.length') == 3, 'reset also cancels debounce before dispatch')
    finally:
        await context.close()
    print('PASS browser: watchdog, replacement Worker and reset races')


async def test_local_fallback(browser, url):
    for failure in ['constructor', 'post', 'error', 'messageerror']:
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()
        await page.clock.install()
        await page.add_init_script(WASM_PROBE)
        script = MOCK_WORKER
        if failure == 'constructor':
            script = "window.Worker = class { constructor() { throw new Error('blocked'); } };"
        elif failure == 'post':
            script += "Worker.prototype.postMessage = function () { throw new Error('post failed'); };"
        await page.add_init_script(script)
        try:
            await page.goto(url); await fill(page); await page.clock.run_for(300)
            if failure in ['error', 'messageerror']:
                await page.evaluate("type => __workers[0]['on' + type]({preventDefault() {}})", failure)
                check(await page.evaluate('__workers[0].terminated'), failure + ' terminates failed Worker')
            await ready(page)
            check(await page.inner_text('#password-output') == BASE_PASSWORD, failure + ' fallback is bit-identical')
            check(await page.evaluate('__wasmCompiled') > 0, failure + ' fallback compiles WASM under CSP')
        finally:
            await context.close()
    # 实际拦截 Worker 脚本，验证浏览器的异步加载失败路径，而不只用模拟事件。
    context = await browser.new_context(ignore_https_errors=True, service_workers='block')
    page = await context.new_page()
    await page.add_init_script(WASM_PROBE)
    await context.route('**/assets/js/spv2-worker.js', lambda route: route.abort())
    try:
        await page.goto(url); await fill(page); await ready(page)
        check(await page.inner_text('#password-output') == BASE_PASSWORD, 'real blocked Worker recovers')
        check(await page.evaluate('__wasmCompiled') > 0, 'real blocked Worker uses local WASM')
    finally:
        await context.close()
    print('PASS browser: Worker constructor/post/load/message failures and CSP fallback')


async def test_copy_and_theme(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await fill(page); await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        check(await page.get_attribute('#password-output', 'translate') == 'no',
              'generated password is excluded from page translation')
        await page.evaluate("""() => {
            window.__copied = []; window.__reads = 0; window.__execCopies = 0;
            document.execCommand = () => { __execCopies++; return true; };
            Object.defineProperty(navigator, 'clipboard', {configurable:true, value: {
                writeText(text) { __copied.push(text); return new Promise((resolve, reject) => { window.__resolveCopy = resolve; window.__rejectCopy = reject; }); },
                readText() { __reads++; return Promise.resolve('other private text'); }
            }});
        }""")
        await page.click('#copy-btn')
        await page.fill('#code-input', 'changed-while-copying')
        await page.evaluate('__resolveCopy()')
        check(await page.inner_text('#copy-label') == '复制密码'
              and not await page.evaluate("document.getElementById('snackbar').classList.contains('is-visible')"),
              'old async copy cannot mark a newer result copied or pop a stale snackbar')
        check(await page.get_attribute('#password-output', 'translate') is None,
              'placeholder text stays translatable')
        check(await page.evaluate('__copied[0]') == FAKE_PASSWORD, 'copy captures the clicked result')
        await page.clock.run_for(45001)
        check(await page.evaluate('__reads') == 0, 'no unsolicited clipboard read or unreliable auto-wipe')
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        await page.click('#copy-btn')
        await page.fill('#code-input', 'changed-before-copy-reject')
        await page.evaluate("__rejectCopy(new Error('denied after input change'))")
        check(await page.evaluate('__execCopies') == 0, 'stale async clipboard rejection never falls back to execCommand copy')
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        for field, value, expected in [('master', 'silent replacement master', 'silent replacement master'),
                                       ('code', 'silent-site', 'silent-site'), ('counter', '7', 7)]:
            writes = await page.evaluate('__copied.length')
            await page.evaluate("([field, value]) => { document.getElementById(field + '-input').value = value; }", [field, value])
            await page.click('#copy-btn')
            check(await page.evaluate('__copied.length') == writes and await page.locator('#copy-btn').is_disabled(),
                  f'silent {field} change prevents copying the previous result')
            await page.clock.run_for(300)
            latest = (await requests(page))[-1]
            check(latest[field] == expected, f'silent {field} change is picked up by a new derivation')
            await reply(page, latest)
        await page.click('#copy-btn')
        await page.evaluate("""() => {
            document.getElementById('code-input').value = 'silent-before-copy-reject';
            __rejectCopy(new Error('denied after silent change'));
        }""")
        check(await page.evaluate('__execCopies') == 0 and await page.locator('#copy-btn').is_disabled(),
              'silent change while waiting also blocks fallback copy and invalidates the output')
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        await page.click('#copy-btn')
        await page.evaluate('() => { window.__rejectFirst = __rejectCopy; }')
        await page.click('#copy-btn')
        await page.evaluate('__resolveCopy()')
        await page.evaluate("__rejectFirst(new Error('late rejection'))")
        check(await page.evaluate('__execCopies') == 0 and await page.inner_text('#copy-label') == '已复制',
              'older rejection cannot trigger fallback after a newer copy succeeds')
        await page.click('#copy-btn')
        await page.evaluate('() => { window.__resolveFirst = __resolveCopy; }')
        await page.click('#copy-btn')
        await page.evaluate('__resolveFirst()')
        check(not await page.locator('#snackbar.is-visible').count(),
              'older success cannot confirm a pending retry')
        await page.evaluate('__resolveCopy()')
        await page.evaluate("""() => {
            navigator.clipboard.writeText = () => Promise.reject(new Error('denied'));
            document.execCommand = () => true;
        }""")
        await page.focus('#code-input'); await page.press('#code-input', 'Enter')
        await poll(lambda: page.evaluate("document.getElementById('copy-label').textContent === '已复制'"))
        check(await page.evaluate('document.activeElement.id') == 'code-input', 'fallback copy restores keyboard focus')
        check(await page.locator('textarea').count() == 0, 'fallback copy removes temporary plaintext textarea')
        snackbar_icon = "document.querySelector('#snackbar path').getAttribute('d')"
        check((await page.evaluate(snackbar_icon)).startswith('M382-240'), 'successful copy shows the check mark')
        await page.evaluate('document.execCommand = () => false')
        await page.click('#copy-btn')
        await poll(lambda: page.evaluate("document.getElementById('snackbar-text').textContent.startsWith('复制失败')"))
        check(not (await page.evaluate(snackbar_icon)).startswith('M382-240'),
              'failed copy does not show the success check mark')
        check(await page.inner_text('#copy-label') == '复制密码'
              and not await page.locator('#copy-btn.is-copied').count(),
              'failed retry clears the previous success state immediately')
        await page.fill('#code-input', 'next-result')
        check(not await page.locator('#snackbar.is-visible').count(),
              'editing dismisses feedback for the previous result')
        await page.emulate_media(color_scheme='dark')
        await page.evaluate("localStorage.setItem('sp-theme', 'light')")
        await page.reload()
        check(await page.get_attribute('html', 'data-theme') == 'light', 'stored light theme survives reload under dark OS')
    finally:
        await context.close()
    print('PASS browser: async clipboard feedback, focus and theme restore')


async def test_counter_accessible_name(browser, url):
    context, page = await mock_page(browser, url)
    try:
        check(await page.get_by_role('spinbutton', name='轮换序号').count() == 1,
              'counter number input exposes an accessible name')
        policy = await page.locator('#policy').aria_snapshot()
        arrow = await page.evaluate("getComputedStyle(document.querySelector('#policy > summary'), '::after').content")
        check('站点策略' in policy and '▴' not in policy and arrow.startswith('"▴"'),
              'policy disclosure arrow is rendered but kept out of the accessible name')
    finally:
        await context.close()
    print('PASS browser: counter input accessible name')


async def test_forced_colors(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await page.emulate_media(forced_colors='active')
        await page.evaluate("document.getElementById('strength').setAttribute('data-level', '2')")
        background = 's => getComputedStyle(document.querySelector(s)).backgroundColor'
        check(await page.evaluate(background, '.chip[aria-pressed="true"]')
              != await page.evaluate(background, '.chip[aria-pressed="false"]'),
              'forced colors keep the selected chips distinguishable')
        check(await page.evaluate(background, '.strength__bar:nth-child(2)')
              != await page.evaluate(background, '.strength__bar:nth-child(3)'),
              'forced colors keep lit strength bars distinguishable')
    finally:
        await context.close()
    print('PASS browser: forced-colors selection and strength states')


async def test_narrow_field_labels(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await page.set_viewport_size({'width': 280, 'height': 650})
        check(await page.evaluate("""() => [...document.querySelectorAll('.field')].every((field) =>
            field.querySelector('.field__label').getBoundingClientRect().bottom
                <= field.querySelector('.field__input').getBoundingClientRect().bottom)"""),
              'placeholder labels stay inside their fields on a 280px viewport')
    finally:
        await context.close()
    print('PASS browser: narrow-viewport field labels')


async def test_landscape_safe_area(browser, url):
    context, page = await mock_page(browser, url)
    try:
        cdp = await context.new_cdp_session(page)
        await cdp.send('Emulation.setSafeAreaInsetsOverride', {'insets': {'left': 47, 'right': 47}})
        padding = await page.evaluate("""() => { const style = getComputedStyle(document.querySelector('.app-bar'));
            return [parseFloat(style.paddingLeft), parseFloat(style.paddingRight)]; }""")
        check(min(padding) >= 47, 'app bar clears landscape display cutouts')
    finally:
        await context.close()
    print('PASS browser: landscape safe-area insets')


async def test_malformed_results(browser, url):
    # Worker 回包的 ok 必须严格为 true，输出须符合所请求的字符集与长度。
    # 这是故障注入，并不表示真实引擎通常会产生畸形结果。
    context, page = await mock_page(browser, url)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    invalid = [
        {'ok': 'true', 'password': FAKE_PASSWORD}, {'ok': True},
        {'ok': True, 'password': None}, {'ok': True, 'password': 32},
        {'ok': True, 'password': ''}, {'ok': True, 'password': 'SHORT'},
        {'ok': True, 'password': '星' * 16}, {'ok': True, 'password': '|' * 16},
        {'ok': True, 'password': '0' * 17},
    ]
    try:
        for index, data in enumerate(invalid):
            await fill(page, code=f'bad-worker-result-{index}'); await page.clock.run_for(300)
            sent = await requests(page)
            check(len(sent) == index + 1, 'malformed Worker response never blocks the next request')
            await page.evaluate('data => __workers.at(-1).reply(data)', {'id': sent[-1]['id'], **data})
            check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar')
                  and '派生失败' in await page.inner_text('#password-output'), 'malformed Worker result fails closed')
        await fill(page, code='self-test-failure'); await page.clock.run_for(300)
        await page.evaluate('data => __workers.at(-1).reply(data)',
                            {'id': (await requests(page))[-1]['id'], 'ok': False, 'error': 'KAT_ARGON2ID_FAILED'})
        check('自检未通过' in await page.inner_text('#password-output') and not await page.is_enabled('#copy-btn'),
              'a failed self-test is reported as such instead of asking for a retry')
        for mode, bad in [('alnum', '!' * 16), ('pin', 'ABCDEF')]:
            await page.click(f'#mode-chips [data-mode={mode}]'); await page.clock.run_for(300)
            await reply(page, (await requests(page))[-1], bad)
            check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar'), mode + ' rejects a wrong character pool')
        await fill(page, code='valid-after-malformed'); await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1], '845961')
        check(await page.is_enabled('#copy-btn'), 'valid PIN recovers after malformed Worker replies')
        check(errors == [], 'malformed Worker results cause no uncaught page exception')
    finally:
        await context.close()

    # 本地回退路径是同步 API；畸形返回值与抛错的 getter 都必须失败关闭并收尾。
    context = await browser.new_context(ignore_https_errors=True, service_workers='block')
    await context.route('**/assets/js/spv2-core.js', lambda route: route.fulfill(
        content_type='text/javascript', body="""
        window.__localResult=null;window.__localWipes=0;
        window.spv2CoreFactory=()=>({
            deriveSync(){return typeof __localResult==='function'?__localResult():__localResult;},
            wipeSession(){__localWipes++;}
        });"""))
    page = await context.new_page(); await page.clock.install()
    await page.add_init_script("window.Worker=class{constructor(){throw new Error('blocked')}}")
    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
    local_invalid = ['null', 'false', '32', '({})', "({password:false})", "({password:''})",
                     "({password:'SHORT'})", "({password:'\u661f'.repeat(16)})", "({password:'|'.repeat(16)})",
                     "(()=>{throw new Error('INJECTED_sync_derive')})",
                     "({get password(){throw new Error('INJECTED_result_getter')}})"]
    try:
        await page.goto(url)
        for index, expression in enumerate(local_invalid):
            await page.evaluate(f'() => {{ window.__localResult = {expression}; }}')
            await fill(page, code=f'bad-local-result-{index}'); await page.clock.run_for(300)
            check(not await page.is_enabled('#copy-btn') and await page.is_hidden('#derive-bar')
                  and '派生失败' in await page.inner_text('#password-output'), 'malformed local result fails closed and finishes')
        await page.evaluate('password => { window.__localResult = {password}; }', FAKE_PASSWORD)
        await fill(page, code='valid-after-local-error'); await page.clock.run_for(300)
        check(await page.is_enabled('#copy-btn') and await page.inner_text('#password-output') == FAKE_PASSWORD,
              'valid local result recovers after malformed completions')
        await page.fill('#master-input', '')
        check(await page.evaluate('__localWipes') > 0, 'manual clear wipes local engine session key')
        check(errors == [], 'malformed local results cause no unhandled page exception')
    finally:
        await context.close()
    print('PASS browser: malformed Worker/local responses, strict success flag, output bounds and recovery')


THEME_PROBE = """(() => {
    // 记录 data-theme 的赋值时机：首帧前（<body> 尚未解析）就必须已写入主题。
    window.__themeWrites = [];
    const original = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function (name, value) {
        if (this === document.documentElement && name === 'data-theme') {
            __themeWrites.push({ value, bodyReady: !!document.body });
        }
        return original.call(this, name, value);
    };
})();"""


async def test_counter_not_restored(browser, url, state):
    # no-store 会让 Chromium 整体跳过表单恢复；换成 no-cache 才能复现“只恢复序号”的回归。
    previous = state.get('allow_bfcache')
    state['allow_bfcache'] = True
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    try:
        await page.goto(url)
        await page.evaluate("document.getElementById('policy').open = true")
        await page.click('#mode-chips [data-mode="alnum"]')
        await page.fill('#counter-input', '3')
        await page.goto(url.replace('index.html', 'assets/img/icons/192.png'))
        await page.go_back()
        await page.wait_for_selector('#counter-input', state='attached')
        await page.wait_for_timeout(300)
        check(await page.get_attribute('#mode-chips [data-mode="full"]', 'aria-pressed') == 'true',
              'history navigation reloaded the page with the default policy')
        check(await page.input_value('#counter-input') == '1',
              'form restoration cannot bring back the rotation counter alone')
    finally:
        state['allow_bfcache'] = previous
        await context.close()
    print('PASS browser: rotation counter is not restored without the rest of the policy')


async def test_theme_first_paint_and_system_follow(browser, url):
    context = await browser.new_context(ignore_https_errors=True, color_scheme='dark')
    page = await context.new_page()
    try:
        await page.add_init_script(THEME_PROBE)
        await page.goto(url)
        first = await page.evaluate('__themeWrites[0]')
        check(first == {'value': 'dark', 'bodyReady': False}, 'dark OS theme is applied before the body is parsed')
        check(await page.evaluate("document.getElementById('theme-color-meta').content") == '#111318', 'dark theme-color meta synced before first paint')
        check(await page.get_attribute('html', 'data-theme') == 'dark', 'dark OS theme stays after init')
        await page.emulate_media(color_scheme='light')
        await poll(lambda: page.evaluate("document.documentElement.dataset.theme === 'light'"))
        check(await page.evaluate("document.getElementById('theme-color-meta').content") == '#f9f9ff',
              'unsaved theme follows the OS and updates theme-color')
        await page.emulate_media(color_scheme='dark')
        await poll(lambda: page.evaluate("document.documentElement.dataset.theme === 'dark'"))
        await page.click('#theme-toggle')
        check(await page.get_attribute('html', 'data-theme') == 'light', 'manual toggle switches theme')
        await page.emulate_media(color_scheme='light')
        await page.emulate_media(color_scheme='dark')
        await asyncio.sleep(0.2)
        check(await page.get_attribute('html', 'data-theme') == 'light', 'saved manual theme ignores OS changes')
        await page.reload()
        check((await page.evaluate('__themeWrites[0]')) == {'value': 'light', 'bodyReady': False},
              'saved theme beats the OS before first paint')
    finally:
        await context.close()
    print('PASS browser: theme applied before first paint and OS changes followed until a manual choice')


async def test_theme_without_storage(browser, url):
    context = await browser.new_context(ignore_https_errors=True, color_scheme='dark')
    page = await context.new_page()
    try:
        await page.add_init_script("""(() => {
            Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('Denied', 'SecurityError'); } });
            matchMedia('(prefers-color-scheme: dark)').addEventListener('change', event => {
                window.__lastSystemTheme = event.matches ? 'dark' : 'light';
            });
        })()""")
        await page.goto(url)
        check(await page.get_attribute('html', 'data-theme') == 'dark', 'blocked storage still allows system theme')
        await page.click('#theme-toggle')
        await page.emulate_media(color_scheme='light')
        await poll(lambda: page.evaluate("window.__lastSystemTheme === 'light'"))
        await page.emulate_media(color_scheme='dark')
        await poll(lambda: page.evaluate("window.__lastSystemTheme === 'dark'"))
        check(await page.get_attribute('html', 'data-theme') == 'light', 'manual theme survives OS changes without storage')
    finally:
        await context.close()
    print('PASS browser: unavailable storage does not override the current manual theme')


async def test_required_character_classes(browser, url):
    cases = [
        ('full', ['A1!' * 5 + 'A', 'a1!' * 5 + 'a', 'aA!' * 5 + 'a', 'aA1' * 5 + 'a'], FAKE_PASSWORD),
        ('alnum', ['aA' * 8, 'a1' * 8, 'A1' * 8, '!' * 16], 'aA1' * 5 + 'a'),
        ('pin', ['abc123', '12345', '1234567'], '845961'),
    ]
    for transport in ('worker', 'local'):
        if transport == 'worker':
            context, page = await mock_page(browser, url)
        else:
            context = await browser.new_context(ignore_https_errors=True, service_workers='block')
            await context.route('**/assets/js/spv2-core.js', lambda route: route.fulfill(
                content_type='text/javascript', body="""
                window.spv2CoreFactory=()=>({
                    derive(){return Promise.resolve({password:window.__candidate});},
                    deriveSync(){return {password:window.__candidate};},
                    wipeSession(){return Promise.resolve();}
                });"""))
            page = await context.new_page(); await page.clock.install()
            await page.add_init_script("window.Worker=class{constructor(){throw new Error('blocked')}}")
            await page.goto(url)
            await page.evaluate("document.getElementById('policy').open = true")
        try:
            for mode, invalid, valid in cases:
                # A shown result would make the mode click dispatch at once.
                await page.fill('#code-input', '')
                await page.click(f'#mode-chips [data-mode={mode}]')
                for index, candidate in enumerate([*invalid, valid]):
                    await page.evaluate('value => window.__candidate = value', candidate)
                    await fill(page, code=f'policy-{transport}-{mode}-{index}')
                    await page.clock.run_for(300)
                    if transport == 'worker':
                        await reply(page, (await requests(page))[-1], candidate)
                    expected = index == len(invalid)
                    check(await page.is_enabled('#copy-btn') == expected,
                          f'{transport}/{mode}: enforces length, pool and required classes ({index})')
                    check(await page.is_hidden('#derive-bar'), 'policy validation always releases the busy slot')
                    if expected:
                        check(await page.inner_text('#password-output') == valid, 'valid policy result recovers after faults')
                    else:
                        check(await page.inner_text('#strength-label') == '—', 'rejected policy result is never rated')
        finally:
            await context.close()
    print('PASS browser: required character classes on Worker and local transports')


async def test_real_crypto(browser, url):
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type in ('error', 'warning') else None)
    try:
        await page.goto(url)
        await poll(lambda: asyncio.sleep(0, result=bool(page.workers)))
        worker = page.workers[0]
        await worker.evaluate(WASM_PROBE)
        await fill(page); await ready(page)
        check(await page.inner_text('#password-output') == BASE_PASSWORD, 'real Worker baseline vector')
        check(await worker.evaluate('__wasmCompiled') > 0, 'real Worker actually compiles WASM')
        check(await page.get_attribute('#master-input', 'autocomplete') == 'off', 'production autocomplete policy unchanged')
        # 修改输入本身不应发起网络请求；初次加载/安装 PWA 的静态请求不算派生请求。
        await poll(lambda: page.evaluate('!!navigator.serviceWorker.controller'))
        network = []
        page.on('request', lambda request: network.append(request.url))
        await page.evaluate("document.getElementById('policy').open = true")
        await page.click('#mode-chips [data-mode=pin]'); await ready(page)
        check(await page.inner_text('#password-output') == '845961', 'real PIN remains original six digits')
        await page.click('#mode-chips [data-mode=full]'); await ready(page)
        await page.click('#len-chips [data-len="20"]'); await ready(page)
        check(await page.inner_text('#password-output') == 'vT_Hx%h9j@SwbpMQj&1D', 'full 20 baseline unchanged')
        await page.click('#mode-chips [data-mode=pin]'); await ready(page)
        await page.click('#mode-chips [data-mode=full]'); await ready(page)
        check(await page.inner_text('#password-output') == 'vT_Hx%h9j@SwbpMQj&1D', 'PIN switch retains selected full length')
        await page.click('#len-chips [data-len="16"]'); await ready(page)
        vector = next(v for v in json.loads((ROOT / 'tests/compat-vectors.json').read_text(encoding='utf-8'))['vectors'] if v['args'][1] == 'long-master-site')
        await fill(page, vector['args'][0], vector['args'][1]); await ready(page)
        check(await page.input_value('#master-input') == vector['args'][0], 'master longer than 512 UTF-16 units is not truncated')
        check(await page.inner_text('#password-output') == vector['pwd'], 'long master reproduces baseline output')
        check(network == [], 'typing and policy changes send no network requests')
        check(errors == [], 'real baseline has no console errors or warnings: ' + repr(errors))
    finally:
        await context.close()
    print('PASS browser: real WASM, baseline compatibility, long master and network privacy')


async def test_service_worker(browser, url, site, state):
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    state['cacheable_assets'] = True
    try:
        await page.goto(url)
        await poll(lambda: page.evaluate('!!navigator.serviceWorker.controller'))
        # 只改 HTML/core，故意不改 service-worker.js 与版本号。
        html_path = site / 'app/index.html'
        html_path.write_text(html_path.read_text(encoding='utf-8').replace('<html ', '<html data-review="new" ', 1), encoding='utf-8')
        core_path = site / 'app/assets/js/spv2-core.js'
        core_path.write_text(core_path.read_text(encoding='utf-8') + '\nglobalThis.__coreReviewMarker = "new";\n', encoding='utf-8')
        await page.reload()
        check(await page.get_attribute('html', 'data-review') == 'new', 'online shell updates without SW version bump')
        check(await page.evaluate('globalThis.__coreReviewMarker') == 'new', 'online core also updates without version bump')
        # A no-store shell is usable online but must not replace the last offline copy.
        updated_html = html_path.read_text(encoding='utf-8')
        state['cacheable_assets'] = False
        html_path.write_text(updated_html.replace('data-review="new"', 'data-review="transient"'), encoding='utf-8')
        await page.reload()
        check(await page.get_attribute('html', 'data-review') == 'transient', 'no-store shell is still served online')
        html_path.write_text(updated_html, encoding='utf-8')
        await context.set_offline(True)
        for suffix in ['?offline=1', 'index.html?offline=2']:
            await page.goto(url.rsplit('/', 1)[0] + '/' + suffix)
            check(await page.get_attribute('html', 'data-review') == 'new', 'offline alias uses newest runtime shell: ' + suffix)
            check(await page.evaluate('globalThis.__coreReviewMarker') == 'new', 'offline core uses newest runtime cache')
        await fill(page); await ready(page)
        check(await page.inner_text('#password-output') == BASE_PASSWORD, 'offline Worker derivation remains correct')
        await context.set_offline(False)
        state['server_error'] = True
        await page.reload()
        check(await page.get_attribute('html', 'data-review') == 'new', 'HTTP 503 falls back to usable offline shell')
        check(await page.evaluate('typeof spv2CoreFactory') == 'function', 'HTTP 503 still loads cached core')
    finally:
        state['server_error'] = state['cacheable_assets'] = False
        await context.close()
    print('PASS browser: HTTPS service-worker update, query aliases, offline derivation and HTTP 503')


async def test_service_worker_vary(browser, url, state):
    state['vary_accept'] = state['cacheable_assets'] = True
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    try:
        await page.goto(url); await poll(lambda: page.evaluate('!!navigator.serviceWorker.controller'))
        await page.reload(); await page.wait_for_load_state('networkidle')
        worker = context.service_workers[-1]
        async def runtime_ready():
            return await worker.evaluate("""async () => {
                const cache=await caches.open(RUNTIME), keys=await cache.keys();
                return keys.some(key=>key.url.endsWith('/assets/js/spv2-core.js'));
            }""")
        await poll(runtime_ready)
        check(await worker.evaluate("""async () => {
            const cache=await caches.open(RUNTIME), keys=await cache.keys();
            const core=keys.find(key=>key.url.endsWith('/assets/js/spv2-core.js'));
            const shell=keys.find(key=>key.url===SHELL_URL);
            return !!core.headers.get('Accept') && !!shell.headers.get('Accept');
        }"""), 'runtime cache preserves Vary request headers for both core and canonical shell')
        check(await worker.evaluate("""async () => {
            const cache=await caches.open(RUNTIME);
            return !(await cache.match(new Request(new URL('./assets/js/spv2-core.js', APP_ROOT),
                {headers:{Accept:'application/x-unmatched'}})));
        }"""), 'Vary matching is preserved, not bypassed with ignoreVary')
        await context.set_offline(True)
        for suffix in ['?vary=1', 'index.html?vary=2']:
            await page.goto(url.rsplit('/', 1)[0] + '/' + suffix)
            check(await page.evaluate('typeof spv2CoreFactory') == 'function', 'Vary assets survive offline shell aliases')
        await fill(page); await ready(page)
        check(await page.inner_text('#password-output') == BASE_PASSWORD, 'Vary deployment retains offline Worker derivation')
    finally:
        state['vary_accept'] = state['cacheable_assets'] = False
        await context.close()
    print('PASS browser: real Vary cache keys, offline aliases and Worker derivation')


async def test_service_worker_no_store_install(browser, url, state):
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    state['cacheable_assets'] = True
    state['no_store_asset'] = '/app/assets/img/icons/512.png'
    try:
        await page.goto(url)
        await poll(lambda: page.evaluate('!!navigator.serviceWorker.controller'))
        worker = context.service_workers[-1]
        cached_paths = await worker.evaluate("""async () => {
            const cache = await caches.open(VERSION);
            return (await cache.keys()).map(request => new URL(request.url).pathname);
        }""")
        check(state['no_store_asset'] not in cached_paths, 'precache must not persist a no-store response')
        check('/app/index.html' in cached_paths, 'an uncached icon does not block the rest of the install')
        await context.set_offline(True)
        await page.goto(url + '?partial-precache=1')
        check(await page.evaluate('typeof spv2CoreFactory') == 'function', 'cacheable assets still work offline')
    finally:
        state.pop('no_store_asset')
        state['cacheable_assets'] = False
        await context.close()
    print('PASS browser: no-store is honored during real CacheStorage installation')


async def test_service_worker_read_failure(browser, url, state):
    # 只替换真实 SW 的运行时缓存操作；已安装的预缓存与网络保持原样，
    # 浏览器自身的 CacheStorage 仍提供预缓存。
    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    state['cacheable_assets'] = True
    try:
        await page.goto(url); await poll(lambda: page.evaluate('!!navigator.serviceWorker.controller'))
        await page.wait_for_load_state('networkidle')
        service_worker = context.service_workers[-1]
        await service_worker.evaluate("""() => {
            const nativeMatch=caches.match.bind(caches), nativeOpen=caches.open.bind(caches);
            self.__runtimeReadFaults=0;self.__runtimeOpenFaults=0;
            caches.match=(request,options)=>{
                if(options && options.cacheName===RUNTIME){self.__runtimeReadFaults++;throw new Error('INJECTED_runtime_read');}
                return nativeMatch(request,options);
            };
            caches.open=name=>{
                if(name===RUNTIME){self.__runtimeOpenFaults++;throw new Error('INJECTED_runtime_open');}
                return nativeOpen(name);
            };
        }""")
        await context.set_offline(True)
        await page.goto(url + '?runtime-fault=1')
        check(await page.evaluate('typeof spv2CoreFactory') == 'function', 'real precache loads core when runtime storage fails')
        await fill(page); await ready(page)
        check(await page.inner_text('#password-output') == BASE_PASSWORD, 'runtime read failure preserves real offline derivation')
        check(await service_worker.evaluate('__runtimeReadFaults') > 0, 'browser fault injection actually exercised runtime reads')
        check(await service_worker.evaluate('__runtimeOpenFaults') == 0, 'browser fallback never needs to create/open runtime cache')
    finally:
        state['cacheable_assets'] = False
        await context.close()
    print('PASS browser: real CacheStorage precache fallback during runtime read failure')


async def test_tap_feedback_and_keyboard_focus(browser, url):
    # Chromium touch emulation checks inherited style and real touch events;
    # it is not a claim of Safari/iPhone hardware coverage.
    context = await browser.new_context(ignore_https_errors=True,
                                        viewport={'width': 390, 'height': 844},
                                        is_mobile=True, has_touch=True)
    page = await context.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        await page.goto(url)
        check(await page.evaluate("navigator.maxTouchPoints > 0 && matchMedia('(pointer: coarse)').matches"),
              'mobile feedback test uses a touch-capable coarse-pointer context')
        colors = await page.evaluate("""['html', 'body', '#theme-toggle', '#master-input',
            '#code-input', '#policy summary'].map(selector => ({selector,
                color:getComputedStyle(document.querySelector(selector)).webkitTapHighlightColor}))""")
        check(all(row['color'] == 'rgba(0, 0, 0, 0)' for row in colors),
              'transparent native tap highlight inherits to root, inputs and summary, not just buttons')
        await page.evaluate("""() => {
            const button=document.getElementById('theme-toggle');
            button.addEventListener('pointerdown', event => {
                const wave=button.querySelector('.ripple-wave');
                self.__touchFeedback={pointer:event.pointerType, wave:!!wave,
                    animation:wave ? getComputedStyle(wave).animationName : null};
            });
        }""")
        theme = await page.get_attribute('html', 'data-theme')
        await page.locator('#theme-toggle').tap()
        check(await page.get_attribute('html', 'data-theme') != theme,
              'real touch still activates the theme button')
        feedback = await page.evaluate('__touchFeedback')
        check(feedback == {'pointer': 'touch', 'wave': True, 'animation': 'ripple'},
              'real touch keeps the custom animated ripple')
        await page.emulate_media(reduced_motion='reduce')
        await page.locator('#theme-toggle .ripple-wave').wait_for(state='detached')
        await page.locator('#theme-toggle').tap()
        check(await page.evaluate('__touchFeedback.wave === false'), 'reduced motion skips ripple creation')
        check(await page.get_attribute('html', 'data-theme') == theme, 'reduced motion keeps touch activation')
        await page.locator('#policy summary').tap()
        check(await page.evaluate("document.getElementById('policy').open"),
              'native highlight suppression does not disable summary touch activation')
        await page.locator('#master-input').tap()
        check(await page.evaluate("document.activeElement.id === 'master-input'"),
              'native highlight suppression does not block input touch focus')
        check(errors == [], 'touch feedback causes no unhandled page exception')
    finally:
        await context.close()

    context = await browser.new_context(ignore_https_errors=True)
    page = await context.new_page()
    try:
        await page.goto(url)
        await page.keyboard.press('Tab')
        focus = await page.evaluate("""() => {
            const element=document.activeElement, style=getComputedStyle(element);
            return {id:element.id, visible:element.matches(':focus-visible'),
                outline:style.outlineStyle, width:parseFloat(style.outlineWidth),
                offset:parseFloat(style.outlineOffset), color:style.outlineColor};
        }""")
        check(focus['id'] == 'theme-toggle' and focus['visible'],
              'real keyboard Tab retains a focus-visible control')
        check(focus['outline'] == 'solid' and focus['width'] >= 3 and focus['offset'] >= 2
              and focus['color'] != 'rgba(0, 0, 0, 0)',
              'keyboard focus retains its visible three-pixel outline')
        # The background transitions for .2s: sample only settled colors.
        settled = """async element => {
            await Promise.all(element.getAnimations().map(animation => animation.finished));
            return {active:element.matches(':active'), background:getComputedStyle(element).backgroundColor};
        }"""
        await page.locator('#theme-toggle').hover()
        before = (await page.locator('#theme-toggle').evaluate(settled))['background']
        await page.mouse.down()
        active = await page.locator('#theme-toggle').evaluate(settled)
        check(active['active'] and active['background'] != before,
              'custom pressed-state background is not suppressed')
        await page.mouse.up()
    finally:
        await context.close()
    print('PASS browser: inherited native tap suppression, real touch ripple and visible keyboard focus')


async def test_policy_click_latency(browser, url):
    context, page = await mock_page(browser, url)
    try:
        await fill(page)
        await page.clock.run_for(300)
        await reply(page, (await requests(page))[-1])
        for index, selector in enumerate(('#len-chips [data-len="20"]', '#mode-chips [data-mode=alnum]', '#ctr-inc')):
            sent = len(await requests(page))
            await page.click(selector)
            posted = await requests(page)
            check(len(posted) == sent + 1, f'a shown result rederives without the debounce ({index})')
            length = posted[-1]['length']
            await reply(page, posted[-1], ('aA1!' if posted[-1]['mode'] == 'full' else 'aA1b') * (length // 4))
        sent = len(await requests(page))
        await page.click('#tier-chips [data-tier=paranoid]')
        await page.click('#len-chips [data-len="24"]')
        check(len(await requests(page)) == sent, 'a tier change stays debounced, including later clicks')
        await page.clock.run_for(300)
        posted = await requests(page)
        check(len(posted) == sent + 1 and posted[-1]['tier'] == 'paranoid' and posted[-1]['length'] == 24,
              'debounced policy changes coalesce into one derivation')
    finally:
        await context.close()
    print('PASS browser: policy buttons rederive a shown result immediately')


async def main():
    with tempfile.TemporaryDirectory(prefix='starrypass-browser-') as temporary:
        site = Path(temporary)
        app = site / 'app'; app.mkdir()
        for filename in ['index.html', 'service-worker.js', 'manifest.webmanifest', 'favicon.ico']:
            shutil.copy2(ROOT / filename, app / filename)
        shutil.copytree(ROOT / 'assets', app / 'assets')
        cert, key = site / 'cert.pem', site / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-keyout', str(key), '-out', str(cert), '-subj', '/CN=localhost'],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        state = {'server_error': False}

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def end_headers(self):
                cacheable = state.get('allow_bfcache') or state.get('cacheable_assets')
                if self.path.split('?', 1)[0] == state.get('no_store_asset'):
                    cacheable = False
                self.send_header('Cache-Control', 'no-cache' if cacheable else 'no-store')
                if state.get('vary_accept'):
                    self.send_header('Vary', 'Accept')
                super().end_headers()

            def do_GET(self):
                try:
                    if state['server_error']:
                        self.send_error(503)
                    else:
                        super().do_GET()
                except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                    pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Handler, directory=site))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        url = f'https://127.0.0.1:{server.server_port}/app/index.html'
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(args=['--ignore-certificate-errors'])
                try:
                    await test_history_wipes_master(playwright, url, state)
                    await test_change_only(browser, url)
                    await test_queue(browser, url)
                    await test_clear_inflight(browser, url)
                    await test_timeout_and_reset(browser, url)
                    await test_local_fallback(browser, url)
                    await test_copy_and_theme(browser, url)
                    await test_counter_accessible_name(browser, url)
                    await test_forced_colors(browser, url)
                    await test_narrow_field_labels(browser, url)
                    await test_landscape_safe_area(browser, url)
                    await test_counter_not_restored(browser, url, state)
                    await test_theme_first_paint_and_system_follow(browser, url)
                    await test_theme_without_storage(browser, url)
                    await test_malformed_results(browser, url)
                    await test_required_character_classes(browser, url)
                    await test_policy_click_latency(browser, url)
                    await test_real_crypto(browser, url)
                    await test_service_worker(browser, url, site, state)
                    await test_service_worker_no_store_install(browser, url, state)
                    await test_service_worker_read_failure(browser, url, state)
                    await test_service_worker_vary(browser, url, state)
                    await test_tap_feedback_and_keyboard_focus(browser, url)
                    await run_network_timeout_checks(browser, check)
                finally:
                    await browser.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()
    print(f'PASS browser: {CHECKS} assertions')


if __name__ == '__main__':
    asyncio.run(main())
