/**
 * The event stream's two edges no ordinary request reaches: a caller who leaves
 * while the server waits for a LISTEN connection, and a cross-origin reader.
 */
import { once } from 'node:events';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import cors from '@fastify/cors';
import Fastify from 'fastify';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('../db.js', () => ({
  loadOwned: vi.fn(async () => ({ id: 'build-1', status: 'running' })),
  openListenConnection: vi.fn(),
  readCasFile: vi.fn(),
  withTenant: vi.fn(async () => ({ rows: [] })),
}));

import { openListenConnection } from '../db.js';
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
