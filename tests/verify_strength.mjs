/* Exercise the actual inline UI estimator, without a second implementation.
 * Weak-root fixture: StarryPassPoC commit ab373e8fb57d0f24f2bad48253ef8ea3e20430e4.
 * No DOM/crypto is needed: evaluate only the declarations preceding UI setup.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const inlineScripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)]
    .map((match) => match[1]).filter((script) => script.trim());
for (const script of inlineScripts) new vm.Script(script);
const script = inlineScripts.find((source) => source.includes('var WEAK_ROOTS ='));
assert.ok(script, 'inline strength estimator exists');
const start = script.indexOf('var WEAK_ROOTS =');
const end = script.indexOf("var masterInput = document.getElementById('master-input');");
assert.ok(end > start, 'estimator extraction boundary exists');
const context = vm.createContext({});
vm.runInContext(script.slice(start, end), context);
const estimate = (master, code = 'unique-site-code', tier = 'standard', mode = 'full', length = 16) =>
    JSON.parse(JSON.stringify(context.estimateCrackResistance(master, code, tier, mode, length)));
const weak = { level: 1, label: '弱 · 含常见弱口令', bits: 18 };
const { roots } = JSON.parse(fs.readFileSync(new URL('./weak-roots.json', import.meta.url), 'utf8'));
const entries = [...script.slice(start, script.indexOf('var KB_ROWS')).matchAll(/'([^']+)':1/g)]
    .map((match) => match[1]);
assert.equal(new Set(entries).size, entries.length, 'no duplicate roots');
assert.deepEqual(entries.slice().sort(), roots.slice().sort(), 'exactly matches all reference roots');

let checks = 0;
function expectWeak(value) {
    assert.deepEqual(estimate(value), weak, `expected common-password warning: ${JSON.stringify(value)}`);
    checks++;
}
// Every reference entry, case folding, and suffix boundaries, including numeric roots.
for (const root of roots) {
    for (const variant of [root, root.toUpperCase(), root + '!', root + '2026!', root + '!@#$%^&*']) {
        expectWeak(variant);
    }
}
for (const value of [
    'P@ssw0rd', 'p4ssword', 'pa$$word', 'pa55word', 'p@55w0rd',
    'adm1n', 'adm!n', 'adm|n', 'l3tm31n', 's3cr3t', 'r00t', '7es7',
    'Password123!', 'P@ssw0rd2026!', 'admin12345678', 'abc123!',
    '1q2w3e4r5t2026!', '12345678910!', 'trustno1!', '1234562026!'
]) expectWeak(value);
// The same decoration characters may also precede a root, within the same 8-character bound.
for (const root of roots) {
    for (const variant of ['2026!' + root, '!@#$%^&*' + root, '1' + root.toUpperCase() + '!']) expectWeak(variant);
}
for (const value of ['2024Password!', '#iloveyou#', '!Password', '2024@admin', '2024password', '123!P@ssw0rd2026!']) {
    expectWeak(value);
}
// Every supported suffix character; never broaden to letters, spaces, or Unicode.
for (const ch of '0123456789!@#$%^&*()_+-=[]{};:"\\|,.<>/?~`') expectWeak('flowerpassword' + ch);
for (const value of [
    '', '__proto__', 'constructor', 'tostring', 'hasownproperty',
    '__definegetter__', '__lookupgetter__', 'valueof', 'isprototypeof',
    'propertyisenumerable', 'prototype', 'constructor!', '__proto__123!',
    'flowerpassword!!!!!!!!!', 'flowerpassword123456789',
    'flowerpasswordX', 'flowerpassword ', 'flowerpassword。',
    'prefixpassword', 'password-long-unrelated-phrase',
    '!!!!!!!!!password', '123456789password', ' password', 'x2026!password', '2026 password',
    'Cobalt lanterns drift beyond the violet horizon 82!',
    '星河轻拂远山，今夜仍有微光。', 'Étoiles brillantes au-dessus du jardin 🌠'
]) {
    assert.equal(context.hasWeakRoot(value.toLowerCase()), false, `false positive: ${JSON.stringify(value)}`);
    assert.notEqual(estimate(value).label, weak.label, `false warning: ${JSON.stringify(value)}`);
    checks++;
}
// No inherited properties, even if a name happens to become a valid candidate.
vm.runInContext('Object.prototype.unlistedweakroot = 1', context);
assert.equal(context.hasWeakRoot('unlistedweakroot'), false);
vm.runInContext('delete Object.prototype.unlistedweakroot', context);

// Earlier guards and existing strength/PIN branches retain their priority.
assert.deepEqual(estimate('', 'site'), { level: 0, label: '—', bits: 0 });
assert.equal(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'full', Infinity).bits, 0);
assert.deepEqual(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'pin', Infinity),
    { level: 1, label: '弱 · 主密码过短', bits: 0 });
assert.deepEqual(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'pin', 0),
    { level: 1, label: '弱 · 主密码过短', bits: 0 });
assert.deepEqual(estimate('password', '   '), { level: 0, label: '—', bits: 0 });
assert.deepEqual(estimate('password', 'password'), { level: 1, label: '弱 · 主密码勿含代号', bits: 16 });
assert.deepEqual(estimate('20000101'), { level: 1, label: '弱 · 勿用纯日期', bits: 15 });
const long = 'Cobalt lanterns drift beyond the violet horizon 82!';
const standard = estimate(long);
assert.equal(standard.level, 4);
// 输出空间上界封顶（并非精确熵）：16 × log2(77) ≈ 100.27 → 100
assert.equal(standard.bits, Math.round(16 * Math.log2(77)), 'output entropy caps the master estimate');
// 输出空间必须约束评级（回归：PIN/短输出曾被标成"极强"）
assert.equal(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'full', 6).label,
    '弱 · 建议加长主密码', '6-char full output must not be rated strong');
assert.equal(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'pin', 8).level, 2);
assert.equal(estimate('correct horse battery staple', 'unique-site-code', 'standard', 'pin', 8).bits, Math.round(8 * Math.log2(10)));
// 弱主密码分支也不能报告高于短 PIN 输出空间的比特数。
for (const master of ['X9!', 'password', '20000101']) {
    assert.ok(estimate(master, 'unique-site-code', 'standard', 'pin', 4).bits <= Math.round(4 * Math.log2(10)));
}
assert.equal(estimate(long, 'unique-site-code', 'standard', 'pin', 6).bits, Math.round(6 * Math.log2(10)));
// 强度档加成只在"主密码是瓶颈"时体现；被封顶时不再额外加分
const binding = 'tidal basin at dawn';
assert.equal(estimate(binding, 'unique-site-code', 'paranoid').bits,
    estimate(binding, 'unique-site-code', 'standard').bits + 3, 'tier bonus applies below the output cap');
assert.equal(estimate(long, 'unique-site-code', 'paranoid').bits, standard.bits, 'tier bonus must not exceed the output cap');
assert.equal(estimate(long, 'unique-site-code', 'standard', 'pin', 8).label, 'PIN · 依赖终端限次');
assert.equal(estimate('X9!', 'unique-site-code', 'standard', 'pin', 8).label, '弱 · 主密码过短');
for (const badLen of [0, -4, NaN, Infinity]) {
    assert.deepEqual(estimate(long, 'unique-site-code', 'standard', 'pin', badLen),
        { level: 1, label: '弱 · 主密码过短', bits: 0 });
}
assert.deepEqual(estimate('Cafe\u0301 long random phrase 82!'), estimate('Café long random phrase 82!'));
// Weak roots must not be promoted by tier, output mode, or output length.
for (const tier of ['standard', 'paranoid']) {
    for (const mode of ['full', 'pin']) {
        for (const length of [6, 8, 16, 32]) {
            assert.deepEqual(estimate('P@ssw0rd2026!', 'unique-site-code', tier, mode, length), weak);
            checks++;
        }
    }
}
// 由短单元循环而成的超长串按“循环节 + 循环次数”计，不得逐字符累加成中/强。
for (const cyclic of ['a'.repeat(130), 'ac'.repeat(60), 'abc'.repeat(40), '1234567890'.repeat(6), '星愿'.repeat(20)]) {
    assert.equal(estimate(cyclic).level, 1, `cyclic master overrated: ${cyclic.slice(0, 12)}…`);
}
assert.equal(context.shortestPeriod(Array.from('abcabcab')), 3);
assert.equal(context.shortestPeriod(Array.from('abcabd')), 6);
assert.equal(context.shortestPeriod([]), 0);
assert.equal(estimate('tidal basin'.repeat(4)).bits, estimate('tidal basin').bits + 2, 'four cycles add log2(4) bits');
assert.ok(estimate('tidal basin at dawn tidal').bits > estimate('tidal basin at dawn').bits,
    'a partial repeat is still scored per character');
// A one-character code never triggers the contains-code warning, even when that
// character is astral (UTF-16 length 2); a two-character code still does.
const codeWarning = '弱 · 主密码勿含代号';
assert.notEqual(estimate(long + '猫', '猫').label, codeWarning);
assert.notEqual(estimate(long + '😀', '😀').label, codeWarning);
assert.equal(estimate(long + '😀😀', '😀😀').label, codeWarning);
for (const code of ['😀a', 'a😀', 'ab', '\ud800x', '\udc00x']) {
    assert.equal(estimate(long + code, code).label, codeWarning);
}
assert.notEqual(estimate(long + '\ud800', '\ud800').label, codeWarning);
assert.notEqual(estimate(long + 'i\u0307', '\u0130').label, codeWarning);
// A repeat inside a longer string is collapsed like a fully periodic one: one extra
// character must not turn a weak periodic master into the top rating.
for (const value of ['ab'.repeat(40) + 'c', 'x' + 'ab'.repeat(40), 'a'.repeat(200) + 'b',
    'ab'.repeat(200) + 'cd'.repeat(200), '星河'.repeat(30) + '。']) {
    assert.equal(estimate(value).level, 1, `repeated run scored per character: ${value.slice(0, 8)}`);
}
assert.equal(estimate('xhello world hello world y').bits, estimate('xhello world y').bits + 1,
    'two cycles inside a longer string add log2(2) bits');
assert.equal(estimate('q'.repeat(6) + 'W8#k mountain').bits, estimate('q'.repeat(5) + 'W8#k mountain').bits + 1,
    'short repeats keep the per-character scoring');
// Repeating a weak string that already contains repeats must still collapse the inner repeat.
for (const nested of [('ab'.repeat(40) + 'c').repeat(2), ('ab'.repeat(40) + 'c').repeat(2) + 'd',
    'x' + ('ab'.repeat(40) + 'c').repeat(2) + 'y', ('abc' + 'a'.repeat(100)).repeat(2) + 'Z',
    'a'.repeat(180) + 'X' + 'a'.repeat(180) + 'X']) {
    assert.equal(estimate(nested).level, 1, `nested repeat overrated: ${nested.slice(0, 12)}`);
}
assert.equal(estimate(('ab'.repeat(40) + 'c').repeat(2)).bits, estimate('ab'.repeat(40) + 'c').bits + 1,
    'doubling a string with an internal repeat adds only one bit');
// Repeating a weak root or date must not bypass the weak-root / date checks,
// including roots that are themselves periodic (zaq1zaq1, 000000, 121212, ...).
for (const value of ['P@ssw0rd2026!'.repeat(2), 'Administrator2026!'.repeat(2),
    'Passwordpassword', 'passwordpassword2026!',
    '2026!Password'.repeat(2), '2026!P@ssw0rd2026!'.repeat(2) + '!',
    '!@#$%^&*flowerpassword12345678'.repeat(2),
    'zaq1zaq1'.repeat(2), 'zaq1zaq1'.repeat(2) + '2026!',
    '000000'.repeat(3), '000000'.repeat(3) + '!',
    '121212'.repeat(3), '111111'.repeat(3), '666666'.repeat(3), '7777777'.repeat(3)]) {
    expectWeak(value);
}
{
    const t0 = performance.now();
    assert.equal(context.hasWeakRoot('a'.repeat(20000)), false);
    assert.ok(performance.now() - t0 < 500, 'periodic multiple check stays linear on long runs');
}
const dateWarning = { level: 1, label: '弱 · 勿用纯日期', bits: 15 };
for (const dateVal of ['20000101'.repeat(2), '20120120', '20220220', '20120120'.repeat(2), '20260228'.repeat(2) + '202']) {
    assert.deepEqual(estimate(dateVal), dateWarning);
}
for (const value of ['202602282', '20260228'.repeat(2) + '9', '20260228 dawn']) {
    assert.notEqual(estimate(value).label, dateWarning.label, 'not a complete date or repeated date');
}
{
    const shortestPeriod = context.shortestPeriod;
    const scans = [];
    context.shortestPeriod = value => { scans.push(typeof value); return shortestPeriod(value); };
    try {
        estimate('ordinary mixed passphrase!'.repeat(50));
        assert.ok(!scans.includes('string'), 'non-date master does not allocate a date-period table');
    } finally {
        context.shortestPeriod = shortestPeriod;
    }
}
// Once the result is capped, the remaining text cannot affect the score.
{
    const original = context.repeatedRun;
    let probes = 0;
    context.repeatedRun = (...args) => { probes++; return original(...args); };
    try {
        const mixed = Array.from({ length: 4096 }, (_, i) => String.fromCodePoint(0x4e00 + 2 * i)).join('');
        assert.deepEqual(estimate(mixed), estimate(mixed.slice(0, 32)));
        assert.equal(estimate(mixed, 'site', 'standard', 'pin', 6).level, 2);
        assert.equal(estimate(mixed.slice(0, 5), 'site', 'standard', 'pin', 6).level, 1);
        assert.ok(probes < 100, 'capped scores skip repeat searches in the long tail');
    } finally {
        context.repeatedRun = original;
    }
}
// Nested periodic suffix-strippable inputs must stay linear rather than exploding exponentially.
{
    let nested = '12!34@56#78$';
    for (const sep of '%^&*()-_') {
        const u = nested + sep;
        nested = u + u + u.slice(0, 8);
    }
    const t0 = performance.now();
    assert.equal(context.hasWeakRoot(nested), false);
    assert.ok(performance.now() - t0 < 500, 'nested periodic hasWeakRoot stays fast');
    let weakNested = 'p@ssw0rd!';
    for (const sep of '1234') {
        const u = weakNested + sep;
        weakNested = u + u + u.slice(0, 4);
    }
    expectWeak(weakNested);
}
console.log(`PASS inline script syntax, ${roots.length} reference roots, ${checks} weak-root cases, guard/PIN/NFC regressions`);
