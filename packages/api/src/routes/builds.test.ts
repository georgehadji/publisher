/**
 * The build request's body, and the event stream's two edges no ordinary
 * request reaches: a caller who leaves
 * while the server waits for a LISTEN connection, and a cross-origin reader.
 */
import { once } from 'node:events';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import cors from '@fastify/cors';
import Fastify from 'fastify';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../db.js', () => ({
  loadOwned: vi.fn(async () => ({ id: 'build-1', status: 'running' })),
  openListenConnection: vi.fn(),
  readCasFile: vi.fn(),
  withTenant: vi.fn(async () => ({ rows: [] })),
}));

import { AJV_OPTIONS } from '../app.js';
import { loadOwned, openListenConnection } from '../db.js';
import { registerBuilds } from './builds.js';

const ORIGIN = 'http://review.test';
const connection = () => ({ on: vi.fn(), query: vi.fn(async () => ({ rows: [] })), release: vi.fn() });
let server: ReturnType<typeof Fastify>;
let url: string;

beforeEach(async () => {
  server = Fastify();
  await server.register(cors, { origin: [ORIGIN] });
  await registerBuilds(server);
  await server.listen({ port: 0, host: '127.0.0.1' });
  url = `http://127.0.0.1:${(server.server.address() as AddressInfo).port}/v1/builds/build-1/events`;
});
afterEach(async () => {
  server.server.closeAllConnections();
  await server.close();
});

it('returns the connection of a caller who left while it was being opened', async () => {
  const held = connection();
  let open!: (c: unknown) => void;
  vi.mocked(openListenConnection).mockReturnValueOnce(new Promise((r) => { open = r as typeof open; }));
  const left = new Promise((resolve) => server.server.once('request', (req: http.IncomingMessage) => req.once('close', resolve)));

  const request = http.get(url);
  request.on('error', () => {});
  await vi.waitFor(() => expect(openListenConnection).toHaveBeenCalled());
  request.destroy();
  await left;
  open(held);

  await vi.waitFor(() => expect(held.release).toHaveBeenCalledTimes(1));
});

it('sends CORS headers with the stream', async () => {
  vi.mocked(openListenConnection).mockResolvedValueOnce(connection() as never);
  const request = http.get(url, { headers: { Origin: ORIGIN } });
  request.on('error', () => {});
  const [response] = (await once(request, 'response')) as [http.IncomingMessage];
  expect(response.headers['access-control-allow-origin']).toBe(ORIGIN);
  expect(response.headers['content-type']).toBe('text/event-stream');
  request.destroy();
});

describe('POST /v1/builds refuses a malformed body (DH41)', () => {
  const good = { documentId: 'm1', designId: 'd1', profileIds: ['Generic 6x9'], mode: 'final' };
  let strict: ReturnType<typeof Fastify>;
  beforeEach(async () => {
    strict = Fastify({ ajv: AJV_OPTIONS });
    await registerBuilds(strict);
  });
  afterEach(() => strict.close());

  it.each([
    ['no body', undefined],
    ['no document', { ...good, documentId: undefined }],
    ['a number as document', { ...good, documentId: 7 }],
    ['no profiles', { ...good, profileIds: undefined }],
    ['an empty profile list', { ...good, profileIds: [] }],
    ['a profile that is not a list', { ...good, profileIds: 'Generic 6x9' }],
    ['a profile that is not text', { ...good, profileIds: [null] }],
    ['an unknown mode', { ...good, mode: 'draft' }],
  ])('%s -> 400', async (_name, payload) => {
    vi.mocked(loadOwned).mockClear();
    expect((await strict.inject({ method: 'POST', url: '/v1/builds', payload })).statusCode).toBe(400);
    expect(loadOwned).not.toHaveBeenCalled();
  });

  it.each([good, { documentId: 'm1', profileIds: ['Generic 6x9'] }])('a well-formed body reaches the handler', async (payload) => {
    vi.mocked(loadOwned).mockResolvedValueOnce(null as never);
    expect((await strict.inject({ method: 'POST', url: '/v1/builds', payload })).statusCode).toBe(404);
  });
});
