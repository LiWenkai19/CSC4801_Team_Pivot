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
