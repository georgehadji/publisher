import { expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("next/headers", () => ({ cookies: vi.fn() }));

import { safeNext } from "./session";

it("keeps a path on this site", () => {
  expect(safeNext("/manuscripts/ms-1/review?tab=ops")).toBe("/manuscripts/ms-1/review?tab=ops");
});

// Browsers drop tabs and line breaks from a URL, so "/\t/evil.example" is "//evil.example".
it.each(["/\t/evil.example", "/\n/evil.example", "/\r/evil.example", "//evil.example",
  "/\\evil.example", "https://evil.example", undefined])("refuses %j", (next) => {
  expect(safeNext(next)).toBe("/");
});
