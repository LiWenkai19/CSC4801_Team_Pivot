import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const React = require('react');
const {renderToStaticMarkup} = require('react-dom/server');
const src = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const sourceModules = new Map();

// Load the actual component and its language provider without rewriting either one.
function loadSource(file) {
    if (sourceModules.has(file)) return sourceModules.get(file).exports;
    const code = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
        compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
        fileName: file,
    }).outputText;
    const sourceModule = {exports: {}};
    sourceModules.set(file, sourceModule);
    const sourceRequire = id => {
        if (id.endsWith('.css')) return {};
        if (!id.startsWith('.')) return require(id);
        const target = path.resolve(path.dirname(file), id);
        const candidate = ['.ts', '.tsx'].map(ext => target + ext).find(fs.existsSync);
        if (!candidate) throw new Error(`Cannot resolve ${id} from ${file}`);
        return loadSource(candidate);
    };
    new Function('require', 'module', 'exports', code)(sourceRequire, sourceModule, sourceModule.exports);
    return sourceModule.exports;
}

const CandidateSkillPicker = loadSource(path.join(src, 'components/skills/CandidateSkillPicker.tsx')).default;
const LanguageProvider = loadSource(path.join(src, 'i18n/LanguageProvider.tsx')).default;
const render = value => renderToStaticMarkup(React.createElement(
    LanguageProvider,
    null,
    React.createElement(CandidateSkillPicker, {value, onChange() {}}),
));

test('FP-SEC-3 actual component renders the required script string as text', () => {
    const html = render(['<script>alert(1)</script>']);
    assert(html.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
    assert(!/<script(?:\s|>)/i.test(html));
    assert(!html.includes('aria-label="Remove <script>'));
});

test('FP-SEC-3 ordinary Unicode and quotes survive text rendering', () => {
    const html = render(['中文 Résumé 🙂', 'C++ & "SQL"']);
    assert(html.includes('中文 résumé 🙂'));
    assert(html.includes('c++ &amp; &quot;sql&quot;'));
    assert(html.includes('aria-label="Remove c++ &amp; &quot;sql&quot;"'));
});

test('skill picker label points to the actual input', () => {
    const html = render(['python']);
    const labelId = html.match(/<label for="([^"]+)"/)[1];
    assert(html.includes(`id="${labelId}"`));
    assert(html.includes('aria-label="Selected Skills"'));
    assert(html.includes('aria-label="Remove Python"'));
});

test('issue 28 registration renders the eight-character policy on both password fields', () => {
    sourceModules.set(path.join(src, 'contexts/AuthContext.tsx'), {
        exports: {useAuth: () => ({register: async () => '/', loading: false})},
    });
    const RegisterPage = loadSource(path.join(src, 'pages/users/RegisterPage.tsx')).default;
    const {MemoryRouter} = require('react-router-dom');
    const html = renderToStaticMarkup(React.createElement(MemoryRouter, null,
        React.createElement(LanguageProvider, null, React.createElement(RegisterPage))));
    assert.equal((html.match(/minLength="8"/gi) || []).length, 2);
    assert(html.includes('aria-describedby="register-password-hint"'));
    assert(html.includes('Use at least 8 characters for your password.'));
});

test('issue 28 rate limit feedback is explicit in both languages', () => {
    const {ApiError} = loadSource(path.join(src, 'api/common_api.ts'));
    const {apiFeedback} = loadSource(path.join(src, 'i18n/apiFeedback.ts'));
    const key = apiFeedback(new ApiError('Too many login attempts. Try again later.', 429), 'auth.loginFailed');
    assert.equal(key, 'auth.tooManyAttempts');
    const en = loadSource(path.join(src, 'i18n/en-US.ts'));
    const zh = loadSource(path.join(src, 'i18n/zh-CN.ts'));
    assert(JSON.stringify(en).includes('Please try again later.'));
    assert(JSON.stringify(zh).includes('登录尝试过于频繁'));
});

for (const locale of ['en-US', 'zh-CN']) {
    const {formatShanghaiTime} = loadSource(path.join(src, 'i18n/dates.ts'));

    test(`issue 36 ${locale}: saved seconds distinguish the reported midnight gap`, () => {
        const firstStart = formatShanghaiTime('2026-12-07T23:45:05+08:00', locale);
        const firstEnd = formatShanghaiTime('2026-12-08T00:15:05+08:00', locale);
        const secondStart = formatShanghaiTime('2026-12-08T00:15:55+08:00', locale);
        assert(firstStart.includes('23:45:05'), firstStart);
        assert(firstEnd.includes('00:15:05'), firstEnd);
        assert(secondStart.includes('00:15:55'), secondStart);
        assert.notEqual(firstEnd, secondStart);
    });

    test(`issue 36 ${locale}: equivalent offsets and Date inputs preserve seconds`, () => {
        const date = new Date('2026-12-08T04:34:56Z');
        const before = date.getTime();
        const actual = formatShanghaiTime(date, locale);
        assert(actual.includes('12:34:56'), actual);
        assert.equal(actual, formatShanghaiTime('2026-12-08T12:34:56+08:00', locale));
        assert.equal(actual, formatShanghaiTime('2026-12-08T04:34:56Z', locale));
        assert.equal(date.getTime(), before);
    });

    test(`issue 36 ${locale}: second and calendar boundaries stay unambiguous`, () => {
        for (const [timestamp, expected] of [
            ['2026-12-08T00:00:00+08:00', '00:00:00'],
            ['2026-12-08T00:00:01+08:00', '00:00:01'],
            ['2026-12-08T23:59:59+08:00', '23:59:59'],
            ['2026-12-31T16:00:01Z', '00:00:01'],
        ]) {
            const actual = formatShanghaiTime(timestamp, locale);
            assert(actual.includes(expected), `${timestamp}: ${actual}`);
        }
        assert(formatShanghaiTime('2026-12-31T16:00:01Z', locale).includes('2027'));
    });

    test(`issue 36 ${locale}: explicit precision options remain supported`, () => {
        const timestamp = '2026-12-08T00:15:55+08:00';
        const precise = formatShanghaiTime(timestamp, locale, true);
        const short = formatShanghaiTime(timestamp, locale, false);
        assert(precise.includes('00:15:55'), precise);
        assert(short.includes('00:15'), short);
        assert(!short.includes('00:15:55'), short);
    });

    test(`issue 36 ${locale}: every second remains distinct outside the reported fixture`, () => {
        const labels = [];
        for (let second = 0; second < 60; second++) {
            const clock = `05:06:${String(second).padStart(2, '0')}`;
            const actual = formatShanghaiTime(`2028-02-29T${clock}+08:00`, locale);
            assert(actual.includes(clock), actual);
            labels.push(actual);
        }
        assert.equal(new Set(labels).size, 60);
    });
}
