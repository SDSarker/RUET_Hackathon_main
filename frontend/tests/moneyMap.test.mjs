// Draws the real component, and reads the picture as a browser would get it.
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const vite = await createServer({ server: { middlewareMode: true, ws: false }, appType: "custom", logLevel: "error" });
after(() => vite.close());
const { MoneyMap } = await vite.ssrLoadModule("/src/parts/MoneyMap.tsx");

/** `ways` are [from, to, stolen]. The letters are keys; every account is shown as the same masked number. */
const draw = (ways, freezes = []) => renderToStaticMarkup(createElement(MoneyMap, { data: {
  accounts: [{ key: "A", role: "VICTIM" }], freezes,
  flows: ways.map(([from, to, stolen], n) => ({
    ref: `TX-${n + 1}`, from_key: from, to_key: to, stolen, amount: stolen, from_bank: "BCB", to_bank: "NEON",
    from_account: `BC-••${from}`.replace(/[B-Z]$/, "90"), to_account: to === "CASH" ? "CASH" : "NB-••90",
  })),
} }));
const count = (text, part) => text.split(part).length - 1;

test("money that comes back is drawn with every account once", () => {
  const picture = draw([["A", "B", 5000], ["B", "C", 5000], ["C", "A", 2000]]);
  assert.deepEqual([count(picture, "<rect"), count(picture, "<path")], [3, 3]);
});

test("a trail of twelve steps is drawn to its end, and accounts that look the same stay apart", () => {
  const letters = [..."ABCDEFGHIJKLM"];
  const picture = draw(letters.slice(1).map((to, n) => [letters[n], to, 5000]));
  assert.deepEqual([count(picture, "<rect"), count(picture, "<path")], [13, 12]);
});

test("equal ways share a line that shows the sum and each transfer", () => {
  const picture = draw([["A", "B", 60000], ["A", "B", 25000]]);
  assert.equal(count(picture, "<path"), 1);
  assert.match(picture, /85,000 in 2/);
  assert.match(picture, /TX-1: 60,000 Tk\nTX-2: 25,000 Tk/);
});

test("only money that is held now is shown as frozen", () => {
  const freeze = (status, amount) => ({ key: "B", status, amount });
  const picture = draw([["A", "B", 60000]], [freeze("ACTIVE", 20000), freeze("UNDER_REVIEW", 5000), freeze("LAPSED", 9000)]);
  assert.match(picture, /25,000 Tk frozen/);
});
