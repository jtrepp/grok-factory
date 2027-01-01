You are working in the public repo jtrepp/rf-calculators (static site, no build step). Current branch: cos/rf-cleanup-slice (based on main ab758ea). Tests: run `node tests/run-tests.mjs` (300 pass today).

PRIVACY AND SCOPE RULES (mandatory):
- Public content only. Do NOT open, read, or list any family, health, finance, or memory files, skills, or folders (including anything under ~/.grok memory, family memory, health logs, or finance data). Stay inside this repository.
- Do not add any behavior beyond the five fixes listed below. Do not rename labels, add URL parameters, add features, or refactor unrelated code.
- Do not commit, push, open PRs, or change git branches. Leave the changes in the working tree.
- Do not edit vendor/.

Fixes:

a. Remove the unrequested `?takeaways=1` URL parameter that PR #7 added (js/site.js: TAKEAWAYS_PARAM, takeawaysFromUrl, syncTakeawaysUrl and their call sites, including on "Copy link"). The Key takeaways toggle must keep working and keep persisting through localStorage (rf-takeaways-mode). The visible "Key takeaways" label stays. If an old URL arrives with ?takeaways=... or the legacy ?pm=..., it must not break anything and the parameter should be dropped from the address bar without changing other query parameters or the hash (calculator state lives in the hash). Update the tests that assert the takeaways share URL parameter exists, and add tests that the parameter is no longer written.

b. Make the toggle's aria-label match its visible text. When the control shows "Engineering view", its aria-label currently says "Show engineering detail". The accessible name must contain the visible label in each state ("Engineering view" when on, "Key takeaways" when off). Simplest correct fix: remove the aria-label override so the accessible name is the visible text (aria-pressed already conveys state). Add a test.

c. Globe drag is too sensitive and spins easily to the night side. In the interactive Earth views (js/earth-view.js and any other globe with the same drag code, e.g. hero globe), lower the drag sensitivity (currently 0.008 rad per pixel) to roughly half or less, and after a drag ends, ease the view back toward the default orientation centered on the satellite/scene (smoothly, respecting prefers-reduced-motion by returning without animation or not auto-returning if reduced motion makes easing inappropriate; choose the simpler accessible behavior and explain it). Keep drag, wheel zoom, and keyboard behavior working. Add tests.

d. The LEO geometry globe renders tiny when it starts offscreen. Find why a globe that is initialized while offscreen or hidden (zero or tiny clientWidth/clientHeight) keeps a tiny size when it later scrolls into view, and make it size correctly when it becomes visible (for example re-measure and resize on the IntersectionObserver callback when it intersects, and guard against zero sizes). Add a test that simulates starting offscreen and then becoming visible.

e. Chart axes use fixed units even though PR #3 added unit selectors (js/rf-units.js). Make chart axis labels and tick values follow the selected display units on every calculator chart whose plotted quantity has a unit selector (for example frequency, distance/altitude, power, angle if selectable). Internal math stays in canonical units; only displayed axis labels, ticks, and chart readouts/tooltips convert. When the unit selector changes, the chart must redraw. Add tests.

General:
- Keep all existing tests passing; update an existing test only where it asserts the removed takeaways URL parameter.
- Run the full suite at the end and report the pass/fail counts.
- At the end, print a short summary: for each of a-e, what you changed and which files, plus any item you could not do and why.
