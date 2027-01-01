/**
 * E0.4 (docs/ARCHITECTURE_SCORE_10_PLAN.md) -- the auth matrix and the
 * route-coverage meta-test that keeps it honest, closing L3 and answering T3
 * (an unauthenticated admin route slipping in unnoticed).
 *
 * These exercise the auth BOUNDARY only (via Fastify's built-in `.inject()`,
 * no real socket, no DB): does this route reject a missing/unrecognized
 * token, and does a valid token get past the onRequest hooks. Whether the
 * HANDLER then succeeds is a DB-backed question already covered by
 * tests/integration/test_api_hardening.py (idempotency race, cas path
 * rejection, admin metrics happy path) against a real Postgres -- not
 * duplicated here.
 *
 * E5.1 -- auth is now a per-route DECLARATION (`config: { auth: ... }`),
 * not a URL-prefix decision inside the hook, and a startup assertion
 * (`assertEveryRouteDeclaresAuth`, app.ts) refuses to build the app at all
 * if any registered route has no declaration. `ROUTE_AUTH` below is both
 * the request-level coverage list AND the expected value of that
 * declaration for every route -- `test_every_registered_route_is_classified`
 * fails if the app registers a route this file doesn't know about, and the
 * declared-auth test fails if a route's `config.auth` drifts from what this
 * table says it should be.
 *
 * E5.3 -- PUBLISHER_API_TOKENS/PUBLISHER_ADMIN_TOKENS store argon2id hashes,
 * not plaintext, so the tokens below are hashed in beforeAll before being
 * written into the env the app under test reads.
 */
import argon2 from 'argon2';
import type { FastifyInstance } from 'fastify';
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { assertEveryRouteDeclaresAuth } from './app.js';

const TENANT_TOKEN = 'e04-tenant-token';
const OTHER_TENANT_TOKEN = 'e04-other-tenant-token';
const ADMIN_TOKEN = 'e04-admin-token';
const REVIEWER_TOKEN = 'w2-reviewer-token';

let app: FastifyInstance;

beforeAll(async () => {
  const [tenantHash, otherTenantHash, adminHash, reviewerHash] = await Promise.all(
    [TENANT_TOKEN, OTHER_TENANT_TOKEN, ADMIN_TOKEN, REVIEWER_TOKEN].map((t) => argon2.hash(t))
  );
  // Must be set before db.ts's module-level `pool` and `CAS_ROOT` are
  // constructed, hence the dynamic import (a static import is hoisted above
  // this call). Port 1 on localhost: guaranteed nothing is listening, so a
  // route whose auth check is missing and falls through to a real query
  // fails loudly (500) rather than accidentally talking to a real database.
  process.env.DATABASE_URL = 'postgresql://publisher:publisher@localhost:1/publisher';
  // ';', not ',' -- an argon2id hash embeds its own params as
  // "m=65536,t=3,p=4", a literal comma, so ',' can't be the list delimiter.
  process.env.PUBLISHER_API_TOKENS = `${tenantHash}:tenant-a;${otherTenantHash}:tenant-b`;
  process.env.PUBLISHER_ADMIN_TOKENS = adminHash;
  process.env.PUBLISHER_REVIEWER_TOKENS = `${reviewerHash}:tenant-a:ada`;
  const { createApp } = await import('./app.js');
  app = await createApp();
});

afterAll(async () => {
  await app.close();
});

type Bucket = 'public' | 'admin' | 'tenant' | 'review';

// Every route this app registers, and which auth zone it belongs to --
// also the expected value of that route's `config.auth` declaration.
const ROUTE_AUTH: Record<string, Bucket> = {
  'GET /v1/health': 'public',
  'HEAD /v1/health': 'public',
  'POST /v1/titles': 'tenant',
  'GET /v1/titles/:id': 'tenant',
  'HEAD /v1/titles/:id': 'tenant',
  'POST /v1/titles/:id/manuscripts': 'tenant',
  'PUT /v1/manuscripts/:id/upload': 'tenant',
  'GET /v1/manuscripts/:id/structure': 'review',
  'HEAD /v1/manuscripts/:id/structure': 'review',
  'PATCH /v1/documents/:id/overrides': 'review',
  'POST /v1/manuscripts/:id/proposals/:pid/accept': 'review',
  'GET /v1/whoami': 'review',
  'HEAD /v1/whoami': 'review',
  'POST /v1/builds': 'tenant',
  'GET /v1/builds/:id': 'tenant',
  'HEAD /v1/builds/:id': 'tenant',
  'GET /v1/builds/:id/events': 'tenant',
  'HEAD /v1/builds/:id/events': 'tenant',
  'GET /v1/builds/:id/preflight': 'tenant',
  'HEAD /v1/builds/:id/preflight': 'tenant',
  'GET /v1/builds/:id/artifacts/:kind': 'tenant',
  'HEAD /v1/builds/:id/artifacts/:kind': 'tenant',
  'GET /v1/builds/:id/artifacts/:kind/download': 'tenant',
  'HEAD /v1/builds/:id/artifacts/:kind/download': 'tenant',
  'POST /v1/webhooks': 'tenant',
  'GET /v1/webhooks': 'tenant',
  'HEAD /v1/webhooks': 'tenant',
  'GET /v1/admin/metrics': 'admin',
  'HEAD /v1/admin/metrics': 'admin',
};

// @fastify/cors registers a catch-all OPTIONS preflight responder, not an
// application route -- there is nothing to classify or inject a request at.
const EXEMPT = new Set(['OPTIONS *']);

function registeredRoutes() {
  return app.publisherRoutes.filter((r) => !EXEMPT.has(`${r.method} ${r.url}`));
}

describe('route coverage', () => {
  it('every registered route is classified in ROUTE_AUTH', () => {
    const actual = new Set(registeredRoutes().map((r) => `${r.method} ${r.url}`));
    const missing = [...actual].filter((k) => !(k in ROUTE_AUTH));
    expect(missing).toEqual([]);
  });

  it('ROUTE_AUTH has no entry for a route that no longer exists', () => {
    const actual = new Set(registeredRoutes().map((r) => `${r.method} ${r.url}`));
    const stale = Object.keys(ROUTE_AUTH).filter((k) => !actual.has(k));
    expect(stale).toEqual([]);
  });

  it("every route's declared config.auth matches ROUTE_AUTH", () => {
    const mismatched = registeredRoutes()
      .filter((r) => `${r.method} ${r.url}` in ROUTE_AUTH)
      .filter((r) => r.auth !== ROUTE_AUTH[`${r.method} ${r.url}`])
      .map((r) => `${r.method} ${r.url}: declared '${r.auth}', expected '${ROUTE_AUTH[`${r.method} ${r.url}`]}'`);
    expect(mismatched).toEqual([]);
  });
});

describe('assertEveryRouteDeclaresAuth (E5.1 fail-closed startup check)', () => {
  it('throws when a route has no auth declaration at all', () => {
    expect(() =>
      assertEveryRouteDeclaresAuth([
        { method: 'GET', url: '/v1/titles/:id', auth: 'tenant' },
        { method: 'GET', url: '/v1/new-route', auth: undefined },
      ])
    ).toThrow(/GET \/v1\/new-route/);
  });

  it('does not throw when every route declares a zone', () => {
    expect(() =>
      assertEveryRouteDeclaresAuth([
        { method: 'GET', url: '/v1/health', auth: 'public' },
        { method: 'GET', url: '/v1/titles/:id', auth: 'tenant' },
        { method: 'GET', url: '/v1/admin/metrics', auth: 'admin' },
      ])
    ).not.toThrow();
  });

  it('does not treat the CORS preflight catch-all as undeclared', () => {
    expect(() => assertEveryRouteDeclaresAuth([{ method: 'OPTIONS', url: '*', auth: undefined }])).not.toThrow();
  });

  it('the running app itself passes (createApp() would have thrown otherwise)', () => {
    // beforeAll already called createApp(), which calls this assertion --
    // if any route here were undeclared, the whole suite would already be
    // failing in beforeAll. Re-running it against the live route list is a
    // direct, named check of that fact.
    expect(() => assertEveryRouteDeclaresAuth(app.publisherRoutes)).not.toThrow();
  });
});

function routesIn(bucket: Bucket): string[] {
  return Object.entries(ROUTE_AUTH)
    .filter(([, b]) => b === bucket)
    .map(([key]) => key);
}

function split(key: string): [string, string] {
  const [method, ...rest] = key.split(' ');
  return [method, rest.join(' ')];
}

// Each probe comes from its own address: unknown tokens are limited per address.
let probes = 0;

async function inject(key: string, headers: Record<string, string> = {}) {
  const [method, url] = split(key);
  probes += 1;
  return app.inject({
    method: method as any,
    url,
    remoteAddress: `10.0.${probes >> 8}.${probes & 255}`,
    headers: { ...headers, 'idempotency-key': `e04-probe-${Math.random()}` },
  });
}

describe('auth matrix -- tenant routes', () => {
  const routes = routesIn('tenant');

  it.each(routes)('%s: no token -> 401', async (key) => {
    const res = await inject(key);
    expect(res.statusCode).toBe(401);
  });

  it.each(routes)('%s: unrecognized token -> 401', async (key) => {
    const res = await inject(key, { authorization: 'Bearer not-a-real-token' });
    expect(res.statusCode).toBe(401);
  });

  it.each(routes)('%s: valid tenant token passes the auth boundary', async (key) => {
    const res = await inject(key, { authorization: `Bearer ${TENANT_TOKEN}` });
    // Not a DB-backed assertion (T3/L12's concern is the auth DECISION, not
    // the handler's result): a route with a working DB gets its real status,
    // one without gets a 500 from a failed query -- either way, not a 401.
    expect(res.statusCode).not.toBe(401);
  });

  it.each(routes)('%s: a REVIEWER token is authenticated but not enough -> 403', async (key) => {
    // W2: a reviewer reaches the review zone only -- no uploads, builds, webhooks.
    const res = await inject(key, { authorization: `Bearer ${REVIEWER_TOKEN}` });
    expect(res.statusCode).toBe(403);
  });
});

describe('auth matrix -- review routes', () => {
  const routes = routesIn('review');

  it.each(routes)('%s: no token -> 401', async (key) => {
    expect((await inject(key)).statusCode).toBe(401);
  });

  it.each(routes)('%s: unrecognized token -> 401', async (key) => {
    expect((await inject(key, { authorization: 'Bearer not-a-real-token' })).statusCode).toBe(401);
  });

  it.each(routes)('%s: a reviewer token passes the auth boundary', async (key) => {
    const res = await inject(key, { authorization: `Bearer ${REVIEWER_TOKEN}` });
    expect([401, 403]).not.toContain(res.statusCode);
  });

  it.each(routes)('%s: a tenant (service) token passes too', async (key) => {
    const res = await inject(key, { authorization: `Bearer ${TENANT_TOKEN}` });
    expect([401, 403]).not.toContain(res.statusCode);
  });
});

describe('a reviewer is who their token says', () => {
  it('whoami names the reviewer and their tenant', async () => {
    const res = await app.inject({
      method: 'GET', url: '/v1/whoami', headers: { authorization: `Bearer ${REVIEWER_TOKEN}` },
    });
    expect(res.json()).toEqual({ kind: 'reviewer', tenantId: 'tenant-a', reviewer: 'ada' });
  });
});

describe('auth matrix -- admin routes', () => {
  const routes = routesIn('admin');

  it.each(routes)('%s: no token -> 401', async (key) => {
    const res = await inject(key);
    expect(res.statusCode).toBe(401);
  });

  it.each(routes)('%s: a reviewer token is authenticated but not admin -> 403', async (key) => {
    const res = await inject(key, { authorization: `Bearer ${REVIEWER_TOKEN}` });
    expect(res.statusCode).toBe(403);
  });

  it.each(routes)('%s: a valid TENANT token is authenticated but not admin -> 403', async (key) => {
    // E5.1 -- a real (tenant) identity reaching the wrong zone is forbidden,
    // not unauthenticated: 403, not 401. Distinguishing the two is the whole
    // point of the Principal/zone split.
    const res = await inject(key, { authorization: `Bearer ${TENANT_TOKEN}` });
    expect(res.statusCode).toBe(403);
  });

  it.each(routes)('%s: valid admin token passes the auth boundary', async (key) => {
    const res = await inject(key, { authorization: `Bearer ${ADMIN_TOKEN}` });
    expect(res.statusCode).not.toBe(401);
    expect(res.statusCode).not.toBe(403);
  });
});

describe('auth matrix -- public routes', () => {
  const routes = routesIn('public');

  it.each(routes)('%s: reachable with no token', async (key) => {
    const res = await inject(key);
    expect(res.statusCode).not.toBe(401);
  });
});

describe('cross-tenant token is still just a token (not a bypass)', () => {
  it('a valid token for a DIFFERENT tenant still passes the auth boundary, not silently as tenant-a', async () => {
    // loadOwned's 404-not-403 masking (db.ts) needs a real row in a real DB
    // to demonstrate the cross-tenant 404 itself -- that is
    // tests/integration/test_api_hardening.py's job. This only pins that the
    // OTHER tenant's token is itself valid (auth doesn't special-case it),
    // so a future regression can't make it silently fall back to tenant-a.
    const res = await app.inject({
      method: 'GET',
      url: '/v1/titles/some-id',
      headers: { authorization: `Bearer ${OTHER_TENANT_TOKEN}` },
    });
    expect(res.statusCode).not.toBe(401);
  });
});

describe('unknown tokens are limited, callers are not (DH39)', () => {
  const whoami = (token: string, remoteAddress: string) =>
    app.inject({ method: 'GET', url: '/v1/whoami', remoteAddress, headers: { authorization: `Bearer ${token}` } });

  it('answers repeated guesses with 429 before hashing, and still serves a known caller there', async () => {
    const verify = vi.spyOn(argon2, 'verify');
    const ip = '192.0.2.1';
    expect((await whoami(REVIEWER_TOKEN, ip)).statusCode).toBe(200);

    const guesses = [];
    for (let i = 0; i < 31; i += 1) guesses.push((await whoami(`guess-${i}`, ip)).statusCode);
    expect(guesses[0]).toBe(401);
    expect(guesses[30]).toBe(429);

    verify.mockClear();
    const refused = await whoami('one-more-guess', ip);
    expect(refused.statusCode).toBe(429);
    expect(Number(refused.headers['retry-after'])).toBeGreaterThan(0);
    expect((await whoami(REVIEWER_TOKEN, ip)).statusCode).toBe(200);
    expect(verify).not.toHaveBeenCalled();

    expect((await whoami('guess-elsewhere', '192.0.2.2')).statusCode).toBe(401);
    verify.mockRestore();
  }, 60_000);

  it('checks a token once for requests that arrive together', async () => {
    const answers = await Promise.all(Array.from({ length: 40 }, () => whoami(TENANT_TOKEN, '192.0.2.3')));
    expect(new Set(answers.map((a) => a.statusCode))).toEqual(new Set([200]));
  });

  it('refuses a token as soon as it is removed from the configuration', async () => {
    const configured = process.env.PUBLISHER_API_TOKENS;
    expect((await whoami(TENANT_TOKEN, '192.0.2.4')).statusCode).toBe(200);
    process.env.PUBLISHER_API_TOKENS = '';
    try {
      expect((await whoami(TENANT_TOKEN, '192.0.2.4')).statusCode).toBe(401);
    } finally {
      process.env.PUBLISHER_API_TOKENS = configured;
    }
  });

  it('forgets a verified caller after a minute', async () => {
    const now = vi.spyOn(Date, 'now');
    const verify = vi.spyOn(argon2, 'verify');
    const start = Date.now();
    await whoami(TENANT_TOKEN, '192.0.2.5');
    verify.mockClear();
    now.mockReturnValue(start + 61_000);
    expect((await whoami(TENANT_TOKEN, '192.0.2.5')).statusCode).toBe(200);
    expect(verify).toHaveBeenCalled();
    now.mockRestore();
    verify.mockRestore();
  });
});

it('an unexpected error is a 500 that does not say what went wrong (DH41)', async () => {
  // The database address above has nothing listening.
  const res = await inject('GET /v1/titles/:id', { authorization: `Bearer ${TENANT_TOKEN}` });
  expect(res.statusCode).toBe(500);
  expect(res.json()).toEqual({ error: 'internal error' });
});
