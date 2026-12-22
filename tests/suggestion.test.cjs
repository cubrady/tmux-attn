const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');

function helpers() {
  // Run the production helpers without duplicating the dashboard's DOM harness.
  const functions = ['agentKey', 'escapeHtml', 'suggestionText', 'cardSuggestionHtml',
    'isUntouchedSuggestion', 'suggestionSendFields'].map(name => {
    const match = html.match(new RegExp(`^    function ${name}\\([\\s\\S]*?^    \\}`, 'm'));
    assert.ok(match, `Missing production function: ${name}`);
    return match[0];
  });
  const context = vm.createContext({});
  vm.runInContext(`const suggestionFills = new Map();\n${functions.join('\n')}`, context);
  return vm.runInContext(
    '({ agentKey, suggestionText, cardSuggestionHtml, isUntouchedSuggestion, suggestionSendFields, suggestionFills })',
    context);
}

const agent = { host: 'work', pane: '%1', pid: '123', tracked: true, suggestion: 'run the tests' };
const plain = value => JSON.parse(JSON.stringify(value));

test('the card offers the suggestion as a fill button and escapes it', () => {
  const ui = helpers();
  const markup = ui.cardSuggestionHtml({ ...agent, suggestion: '<img src=x onerror="1">' });
  assert.match(markup, /data-suggestion/);
  assert.doesNotMatch(markup, /<img/);
  assert.equal(ui.cardSuggestionHtml({ ...agent, suggestion: undefined }), '');
  assert.equal(ui.cardSuggestionHtml({ ...agent, tracked: false }), '');
  assert.equal(ui.suggestionText({ ...agent, suggestion: 5 }), '');
});

test('only a fill the user has not changed is kept out of the saved draft', () => {
  const ui = helpers();
  const key = ui.agentKey(agent);
  const draft = { text: 'run the tests', attachments: [] };
  assert.equal(ui.isUntouchedSuggestion(key, draft), false, 'typed by hand');
  ui.suggestionFills.set(key, 'run the tests');
  assert.equal(ui.isUntouchedSuggestion(key, draft), true);
  assert.equal(ui.isUntouchedSuggestion(key, { ...draft, text: 'run the tests now' }), false);
  assert.equal(ui.isUntouchedSuggestion(key, { ...draft, attachments: [{ id: 'a' }] }), false);
});

test('a send reports what was on offer and whether it was filled in', () => {
  const ui = helpers();
  assert.deepEqual(plain(ui.suggestionSendFields(agent)), { suggestion: 'run the tests', suggestion_used: false });
  assert.deepEqual(plain(ui.suggestionSendFields({ ...agent, suggestion: '' })), {});
  ui.suggestionFills.set(ui.agentKey(agent), 'run the tests');
  assert.deepEqual(plain(ui.suggestionSendFields({ ...agent, suggestion: '' })),
    { suggestion: 'run the tests', suggestion_used: true });
});
