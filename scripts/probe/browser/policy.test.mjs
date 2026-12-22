// Run: node --test scripts/probe/browser/policy.test.mjs   (FRE-1919)
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { buildPolicy, buildRedactor, leaksAccessHeaders, normaliseOrigin, stripAccessHeaders, urlForLog } from './policy.mjs';

const HEADERS = { 'CF-Access-Client-Id': 'id-1', 'CF-Access-Client-Secret': 'secret-1' };
const policy = buildPolicy({ allowedOrigins: ['https://seshat.example.invalid'], headers: HEADERS });

test('the allowed origin gets both headers, on any path and with a query', () => {
  for (const url of [
    'https://seshat.example.invalid/',
    'https://seshat.example.invalid/ws/x?ticket=t',
    'https://SESHAT.example.invalid/api',
    'https://seshat.example.invalid:443/api',
  ]) {
    assert.deepEqual(policy.headersFor(url), HEADERS, url);
  }
});

test('a seeded other host gets no header', () => {
  for (const url of [
    'https://other.example.invalid/',
    'https://seshat.example.invalid.evil.invalid/',
    'https://evilseshat.example.invalid/',
    'https://example.invalid/',
    'https://sub.seshat.example.invalid/',
    'https://seshat.example.invalid./',
    'https://seshat.example.invalid@evil.invalid/',
    'https://evil.invalid/?u=https://seshat.example.invalid/',
    'https://evil.invalid/#@seshat.example.invalid',
  ]) {
    assert.equal(policy.headersFor(url), null, url);
  }
});

test('another scheme or port gets no header', () => {
  for (const url of [
    'http://seshat.example.invalid/',
    'ws://seshat.example.invalid/ws/x',
    'wss://seshat.example.invalid/ws/x',
    'https://seshat.example.invalid:8443/',
    'data:text/html,hi',
    'not a url',
  ]) {
    assert.equal(policy.headersFor(url), null, url);
  }
});

test('the headers returned are a copy', () => {
  const first = policy.headersFor('https://seshat.example.invalid/');
  first['CF-Access-Client-Id'] = 'changed';
  assert.equal(policy.headersFor('https://seshat.example.invalid/')['CF-Access-Client-Id'], 'id-1');
});

test('an allowed origin must be https, or http on loopback', () => {
  assert.throws(() => normaliseOrigin('http://seshat.example.invalid'));
  assert.throws(() => normaliseOrigin('https://u:p@seshat.example.invalid'));
  assert.throws(() => normaliseOrigin('https://seshat.example.invalid/path'));
  assert.equal(normaliseOrigin('http://127.0.0.1:8080'), 'http://127.0.0.1:8080');
  assert.throws(() => buildPolicy({ allowedOrigins: [], headers: HEADERS }));
});

test('the redactor hides a secret in plain, URL-encoded and base64 form, and a ticket', () => {
  const redact = buildRedactor(['a b/c+secret', '']);
  const text = [
    'plain a b/c+secret',
    `encoded ${encodeURIComponent('a b/c+secret')}`,
    `b64 ${Buffer.from('a b/c+secret').toString('base64')}`,
    'ws wss://h/ws/x?ticket=abc123&x=1',
  ].join(' | ');
  const out = redact(text);
  assert.ok(!out.includes('secret'), out);
  assert.ok(!out.includes('abc123'), out);
  assert.ok(out.includes('ticket=***&x=1'), out);
});

test('urlForLog drops the query and the fragment', () => {
  assert.equal(urlForLog('https://h.example.invalid/ws/x?ticket=abc#f'), 'https://h.example.invalid/ws/x');
  assert.equal(urlForLog('nonsense'), '<unparsable url>');
});

test('the wire check flags an Access header on a request to another origin (seeded negative)', () => {
  assert.equal(leaksAccessHeaders('https://evil.invalid/', { 'CF-Access-Client-Id': 'x' }, policy), true);
  assert.equal(leaksAccessHeaders('https://evil.invalid/', { 'cf-access-client-secret': 'x' }, policy), true);
  assert.equal(leaksAccessHeaders('https://evil.invalid/', { accept: '*/*' }, policy), false);
  assert.equal(leaksAccessHeaders('https://seshat.example.invalid/', { 'CF-Access-Client-Id': 'x' }, policy), false);
});

test('stripAccessHeaders removes both headers, in any case, and keeps the rest', () => {
  const out = stripAccessHeaders({ accept: '*/*', 'CF-Access-Client-Id': 'x', 'cf-access-client-secret': 'y' });
  assert.deepEqual(out, { accept: '*/*' });
});
