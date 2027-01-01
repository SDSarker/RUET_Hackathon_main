// Draws the progress of a case, and reads it as a browser and a screen reader would get it.
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const vite = await createServer({ server: { middlewareMode: true, ws: false }, appType: "custom", logLevel: "error" });
after(() => vite.close());
const { Track } = await vite.ssrLoadModule("/src/parts/Live.tsx");
const draw = (stage, stopped = false) =>
  renderToStaticMarkup(createElement(Track, { kind: "THEFT", stopped, activity: { stage, waiting: [], thinking: null } }));

test("an unfinished case is stopped, whether its freeze still holds or has ended", () => {
  for (const [stage, label] of [["FROZEN", "Money frozen"], ["JUDGED", "Accounts judged"]]) {
    const shown = draw(stage, true);
    assert.match(shown, new RegExp(`aria-label="Stopped when the run ended, not closed. Last step reached: ${label}"`));
    assert.match(shown, /Stopped, not closed<\/li>/);
    assert.doesNotMatch(shown, /Now at|aria-current|class="now"/);
  }
});

test("an active case shows where it is now", () => {
  assert.match(draw("FROZEN"), /aria-label="Now at: Money frozen".*class="now" aria-current="step">Money frozen/);
});

test("a closed case is closed", () => {
  const shown = draw("CLOSED");
  assert.match(shown, /aria-label="Now at: Closed"/);
  assert.doesNotMatch(shown, /Stopped|class="now"/);
});
