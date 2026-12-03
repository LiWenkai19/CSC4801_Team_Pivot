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
function loadSource(file, overrides = new Map(), modules = sourceModules) {
    if (overrides.has(file)) return overrides.get(file);
    if (modules.has(file)) return modules.get(file).exports;
    const code = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
        compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
        fileName: file,
    }).outputText;
    const sourceModule = {exports: {}};
    modules.set(file, sourceModule);
    const sourceRequire = id => {
        if (overrides.has(id)) return overrides.get(id);
        if (id.endsWith('.css')) return {};
        if (!id.startsWith('.')) return require(id);
        const target = path.resolve(path.dirname(file), id);
        const candidate = ['.ts', '.tsx'].map(ext => target + ext).find(fs.existsSync);
        if (!candidate) throw new Error(`Cannot resolve ${id} from ${file}`);
        return loadSource(candidate, overrides, modules);
    };
    new Function('require', 'module', 'exports', code)(sourceRequire, sourceModule, sourceModule.exports);
    return sourceModule.exports;
}

// Exercise the actual booking component's handlers with isolated hook state.
// Real DOM, HTTP and persistence behavior are checked separately in the browser.
async function bookingHarness() {
    let active;
    const hooks = {
        ...React,
        useState(initial) {
            const view = active;
            const index = view.cursor++;
            if (!(index in view.state)) view.state[index] = initial;
            return [view.state[index], value => {
                view.state[index] = typeof value === 'function' ? value(view.state[index]) : value;
            }];
        },
        useRef(initial) {
            const view = active;
            const index = view.cursor++;
            if (!(index in view.state)) view.state[index] = {current: initial};
            return view.state[index];
        },
        useEffect(effect) {
            const index = active.cursor++;
            if (!(index in active.state)) {
                active.state[index] = true;
                active.effects.push(effect);
            }
        },
    };
    const application = {application_id: 'application-a', job_id: 'job-a', job_title: 'Test Job',
        company_name: 'Test Company', status: 'Interviewing', booking: null};
    let response = async () => [];
    const calls = [];
    const overrides = new Map([
        ['react', hooks],
        [path.join(src, 'api/candidate_api.ts'), {
            listApplications: async () => [application],
            listAvailableSlots: id => { calls.push(['load', id]); return response(id); },
            bookSlot: async (...args) => { calls.push(['book', ...args]); return {}; },
        }],
        [path.join(src, 'i18n/LanguageContext.ts'), {
            useLanguage: () => ({locale: 'en-US', t: key => key}),
        }],
    ]);
    function view(component, props) {
        return {state: [], effects: [], cursor: 0, render() {
            active = this;
            this.cursor = 0;
            const tree = component(props);
            for (const effect of this.effects.splice(0)) effect();
            return tree;
        }};
    }
    function find(tree, predicate) {
        if (Array.isArray(tree)) return tree.flatMap(child => find(child, predicate));
        if (!tree || typeof tree !== 'object') return [];
        return [...(predicate(tree) ? [tree] : []), ...find(tree.props?.children, predicate)];
    }
    const Page = loadSource(path.join(src, 'pages/candidate/ApplicationsPage.tsx'), overrides, new Map()).default;
    const page = view(Page, {});
    page.render();
    await new Promise(resolve => setImmediate(resolve));
    const form = find(page.render(), node => node.type?.name === 'BookingForm')[0];
    assert(form, 'eligible application renders its booking form');
    function controls(applicationId) {
        const booking = view(form.type, {...form.props, applicationId});
        const elements = type => find(booking.render(), node => node.type === type);
        return {calls, elements,
            load: () => elements('button')[0].props.onClick(),
            respond: handler => { response = handler; },
            select: value => elements('select')[0].props.onChange({target: {value}}),
            alerts: () => find(booking.render(), node => node.props?.role === 'alert'),
            another: () => controls('application-b'),
        };
    }
    return controls(application.application_id);
}

const bookingSlot = {id: 'slot-a', starts_at: '2026-12-08T02:00:00Z', ends_at: '2026-12-08T02:30:00Z'};

test('issue 38 eligibility refresh failure removes the old options and selected booking', async () => {
    const form = await bookingHarness();
    form.respond(async () => [bookingSlot]);
    await form.load();
    form.select(bookingSlot.id);
    assert.equal(form.elements('select')[0].props.value, bookingSlot.id);
    assert.equal(form.elements('button').find(node => node.props.children === 'booking.confirm').props.disabled, false);
    const {ApiError} = loadSource(path.join(src, 'api/common_api.ts'));
    form.respond(async () => { throw new ApiError('Application is not interviewing', 409); });
    await form.load();
    assert.equal(form.alerts().length, 1);
    assert.equal(form.elements('select').length, 0, 'failed refresh must not retain selectable old slots');
    assert(!form.elements('button').some(node => node.props.children === 'booking.confirm'));
    assert(!form.calls.some(([operation]) => operation === 'book'));
});

for (const failure of ['network', 'forbidden', 'server']) {
    test(`issue 38 ${failure} refresh failure also invalidates cached choices`, async () => {
        const form = await bookingHarness();
        form.respond(async () => [bookingSlot]);
        await form.load();
        form.select(bookingSlot.id);
        const {ApiError} = loadSource(path.join(src, 'api/common_api.ts'));
        form.respond(async () => {
            if (failure === 'network') throw new TypeError('Failed to fetch');
            throw new ApiError('Unavailable', failure === 'forbidden' ? 403 : 500);
        });
        await form.load();
        assert.equal(form.alerts().length, 1);
        assert.equal(form.elements('select').length, 0);
        assert(!form.elements('button').some(node => node.props.children === 'booking.confirm'));
    });
}

test('issue 38 pending reload invalidates old choice, prevents duplicate loads and accepts only new slots', async () => {
    const form = await bookingHarness();
    form.respond(async () => [bookingSlot]);
    await form.load();
    form.select(bookingSlot.id);
    let resolve;
    form.respond(() => new Promise(done => { resolve = done; }));
    const pending = form.load();
    assert.equal(form.elements('select').length, 0);
    assert(form.elements('button').every(button => button.props.disabled));
    await form.load();
    assert.equal(form.calls.length, 2, 'pending guard ignores duplicate invocation');
    resolve([{...bookingSlot, id: 'slot-b'}]);
    await pending;
    assert.equal(form.elements('select')[0].props.value, '');
    assert.deepEqual(form.elements('option').map(option => option.props.value), ['', 'slot-b']);
    assert(form.elements('button').find(button => button.props.children === 'booking.confirm').props.disabled);
});

test('issue 38 successful empty refresh removes the old booking controls', async () => {
    const form = await bookingHarness();
    form.respond(async () => [bookingSlot]);
    await form.load();
    form.select(bookingSlot.id);
    form.respond(async () => []);
    await form.load();
    assert.equal(form.elements('select').length, 0);
    assert.equal(form.alerts().length, 0);
    assert(form.elements('p').some(node => node.props.children === 'booking.noSlots'));
});

test('issue 38 recovery resets selection and still books the newly chosen slot', async () => {
    const form = await bookingHarness();
    form.respond(async () => [bookingSlot]);
    await form.load();
    form.select(bookingSlot.id);
    form.respond(async () => { throw new Error('Temporary failure'); });
    await form.load();
    form.respond(async () => [{...bookingSlot, id: 'slot-b'}]);
    await form.load();
    assert.equal(form.alerts().length, 0);
    assert.equal(form.elements('select')[0].props.value, '');
    form.select('slot-b');
    await form.elements('button').find(button => button.props.children === 'booking.confirm').props.onClick();
    assert.deepEqual(form.calls.filter(([operation]) => operation === 'book'), [['book', 'application-a', 'slot-b']]);
});

test('issue 38 refreshing one application does not clear another application selection', async () => {
    const first = await bookingHarness();
    const second = first.another();
    first.respond(async () => [bookingSlot]);
    await first.load();
    await second.load();
    first.select(bookingSlot.id);
    second.select(bookingSlot.id);
    first.respond(async () => { throw new Error('Temporary failure'); });
    await first.load();
    assert.equal(first.elements('select').length, 0);
    assert.equal(second.elements('select')[0].props.value, bookingSlot.id);
    assert.equal(second.elements('button').find(button => button.props.children === 'booking.confirm').props.disabled, false);
});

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
