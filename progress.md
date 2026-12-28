# Progress

Updated: 2026-12-28

## Objective

Turn the prototype into TakrarSetu for Nanded district and close the gaps against the brief.

## Done

- Renamed to TakrarSetu.
- Official files load into the database: 20 departments, 30 categories, 800 past cases with vectors.
- Hindi and Marathi names for all 30 categories.
- Citizen form uses the live categories. Chat messages, AI questions and the mock AI use district wording, places and talukas.
- Demo accounts for the water department.
- Landing page rewritten for the district, with a new opening film and 13 new photos.
- All other pages redesigned to match it, on phone and desktop.
- Developer sign-in without a password, for development only.
- Specifications written and guides updated.

Faults found and fixed on the way:

- Web complaints and AI drafts were refused because the JSON header was missing.
- The AI step records were never saved on PostgreSQL because of an invalid status value.
- Live updates in the browser used a wrong address and event format.
- The Admin page crashed on real data.
- "Too many requests" replies looked like a connection fault in the browser.
- After a citizen confirmed a protected case, the pages did not show that a supervisor must close it.
- The real AI provider was never told the required fields, so it would always fall back to manual.
- Every case needed a supervisor, because the AI confidence was dropped at submission.
- Old cases left a department queue after 500 newer ones, and the queue was slow.
- A supervisor could add a policy decision to another department's case.
- A retried web form filed the complaint twice. The Docker worker healthcheck never passed.

## Verified on 2026-12-28

- Backend: 267 tests pass (unit and PostgreSQL integration), `ruff` and `mypy` clean.
- Frontend: lint, types, 12 tests and the production build pass.
- In the browser: a lost reply and a retry store one complaint, and a routine case resolves when the citizen confirms.
- On 2026-12-24, in the browser, one full case: report, question, answer, fix, rejection, second fix, confirmation, supervisor closure.
- On 2026-12-24, all pages opened at 1440 and 390 pixels wide without errors or sideways scrolling.

## Not verified

- Real AI and embedding models. Everything above uses the mock providers.
- Telegram, WhatsApp and Langfuse with live accounts. Docker images.
- Hindi and Marathi wording by a fluent speaker.

## Blocked on a decision or key

1. AI provider key.
2. Langfuse keys and a public project.
3. WhatsApp number and Meta credentials.
4. How first-time citizens sign in on the web.

## Next

1. AI-proposed resolution for routine cases, confirmed by the citizen.
2. Web chat and voice intake.
3. Mock webhook and work-order sender; sentiment, severity and affected population.
4. Train the SLA model on the official history.
5. Public trace link. Department and time limit on the citizen pages (the citizen API does not return them).
