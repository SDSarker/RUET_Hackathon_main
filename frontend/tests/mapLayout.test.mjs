// Run with `pnpm test`. Every account of a trail must get a place of its own on the money map.
import assert from "node:assert/strict";
import { test } from "node:test";
import { placeAccounts } from "../src/parts/mapLayout.ts";

const legs = (text) => text.split(" ").map((leg) => ({ from: leg[0], to: leg[1] }));
const columns = (text, victims = "A") =>
  Object.fromEntries([...placeAccounts(legs(text), new Set(victims))].map(([id, place]) => [id, place.column]));

test("money that comes back to the victim is drawn", () => {
  assert.deepEqual(columns("AB BA"), { A: 0, B: 1 });
  assert.deepEqual(columns("AB BC CB"), { A: 0, B: 1, C: 2 });
  assert.deepEqual(columns("AB BA", ""), { A: 0, B: 1 });
});

test("a long trail is drawn to its end", () => {
  assert.equal(columns("AB BC CD DE EF FG GH HI IJ JK").K, 10);
});

test("an account stands after everybody who sent it money", () => {
  assert.deepEqual(columns("AC AB BC"), { A: 0, B: 1, C: 2 });
});

test("no two accounts share a place", () => {
  const places = [...placeAccounts(legs("AB AC AD BE CE DE EA XB"), new Set("A")).values()].map((p) => `${p.column},${p.row}`);
  assert.equal(new Set(places).size, 6);
});
