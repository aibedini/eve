# Eve - Xui Manager v2.28.0

## [2.28.0] - 2026-12-26

Add Client no longer closes when Create is pressed. The window shows that the request is queued and then being created, opens the new account when it is ready, and shows the error in place with the form kept if it fails. Closing the window is still safe: creation continues in the background and can be followed in Activity.

Resellers now see what other admins did on the reseller's own accounts in Activity and History: renewals, creations and edits, read only and marked "By panel admin". Accounts they do not own, work from before the account was theirs, and work billed to another reseller are not shown.

This release also includes 2.26.1 and 2.27.0:

- On a 3x-ui v3 panel without an API token, the dashboard no longer shows the same client once per inbound until the page is reloaded.
- 3x-ui 3.13 is certified.
- A renewal that is applied but still activating no longer shows the account as Unlimited with zero usage.
- Opening "my services" in the Telegram bot no longer fails.
- Pillow is updated to 13.0.0, Brotli to 1.2.1 and certifi to 2026.11.20. Pillow 13 requires Python 3.11 or newer, so dependencies must be installed when updating.

No schema migration is required. Updating restarts the panel and may briefly interrupt access. Reload any page that was open during the update.

Validation: the affected test modules and a local browser check passed. The browser check used test data, not a live panel.

# Eve - Xui Manager v2.27.0

## [2.27.0] - 2026-12-26

On a 3x-ui v3 panel without an API token, the dashboard could show the same client once per inbound until the page was reloaded. The page asked for the panel generation only once, and the web process often did not know it. The dashboard now follows the generation the background service reports with every refresh, so v3 clients stay in one card.

This release also includes 2.26.1:

- 3x-ui 3.13 is certified.
- A renewal that is applied but still activating no longer shows the account as Unlimited with zero usage.
- Opening "my services" in the Telegram bot no longer fails.
- Pillow is updated to 13.0.0, Brotli to 1.2.1 and certifi to 2026.11.20. Pillow 13 requires Python 3.11 or newer, so dependencies must be installed when updating.

No schema migration is required. Updating restarts the panel and may briefly interrupt access. Reload any page that was open during the update.

Validation: the affected test modules and a local browser check passed. The browser check used test data, not a live panel.

# Eve - Xui Manager v2.26.0

## [2.26.0] - 2026-12-26

The Users page opens without refreshing every X-UI panel or downloading the full client inventory. It now loads only server and inbound names, and Add and Edit open at once.

Saving a user without touching the server selector keeps their stored access exactly. Before this release, saving while the list was still loading, or while a server had no cached inbounds, could change a reseller's access. A server rule with no inbounds is now shown as nothing selected, which is what the server enforces.

The Users page and the announcement form now share one server selector and one endpoint, `GET /api/servers/inbounds`, which replaces `/api/announcements/targets`. Reload any page that was open during the update.

No schema migration or new dependency is required. Updating restarts the panel and may briefly interrupt access.

Validation: the affected test modules, the design audit and a browser check of both pages passed. The full test suite was not run. `test_mfa_auth` and one test in `test_regression_matrix` fail in the same way without this change.

# Eve - Xui Manager v2.25.0

## [2.25.0] - 2026-12-26

Add and Edit Announcement in Subscription Page Manager now open at once. Before this release they waited for the full client inventory, which took 12 to 34 seconds in production and could leave the panel unresponsive. The form now loads only server and inbound names, in the background, with a Retry button if that fails.

Editing an announcement keeps its saved servers and inbounds unless you change them. Deleting a campaign with many recipients is faster, and Save and Delete cannot be sent twice. The list refreshes on its own only while a campaign is queued or sending.

This release also contains the changes committed since 2.24.0:

- Cancellation and reversal of purchases and renewals, also from the renewal dialog
- 3x-ui live telemetry, X-UI recovery history and pilot live sync
- Telegram operations and a follow-up SMS for Royalty renewals
- Expiry SMS stays queued until its configured warning window
- Server details, redesigned Xray traffic views and scheduled daily X-UI restarts
- Live BNQO network monitoring and capacity tests
- Renewal progress is kept when X-UI activation times out
- Faster subscription loading, support chat and inbound ping

The announcement change needs no schema migration or new dependency. Upgrading from 2.24.0 does run the migrations of the changes listed above. Updating restarts the panel and may briefly interrupt access.

Validation: the affected test modules, the design audit and a browser check of add, edit, retry, save and delete passed. The full test suite was not run.

# Eve - Xui Manager v2.24.0

## [2.24.0] - 2026-12-06

GOD AI can now read Eve's renewal packages and central bank cards through two read-only machine API endpoints: `GET /machine/v1/catalog/packages` and `GET /machine/v1/catalog/bank-cards`. The packages list holds enabled, non-trial, renewal-visible global packages and the super admin's personal packages; reseller-assigned packages are excluded. The bank-card list holds active central cards with label, bank and card number, never the IBAN, account number or owner.

Both endpoints need opt-in scopes (`context.catalog.read`, `context.cards.read`). Existing machine keys keep their current access until an admin grants the scopes:

```sql
UPDATE machine_api_keys
SET scopes = (scopes::jsonb
  || CASE WHEN scopes::jsonb ? 'context.catalog.read' THEN '[]'::jsonb ELSE '["context.catalog.read"]'::jsonb END
  || CASE WHEN scopes::jsonb ? 'context.cards.read' THEN '[]'::jsonb ELSE '["context.cards.read"]'::jsonb END)::json
WHERE id = '<machine key id>';
```

No schema migration or new dependency is required. Updating restarts the panel and may briefly interrupt access.

Validation: the machine integration tests for both endpoints passed on 2.23.31 (17 passed). The 2.24.0 package filter change adds a test case for the super admin's personal packages and was checked live against the production catalog after deployment.

# Eve - Xui Manager v2.23.0

## [2.23.0] - 2026-11-11

Subscription pages now show the inbounds assigned to that account as square cards with country flags, a panel-reported status, and the time of the check. If the panel cannot be checked, the state is unknown. An active state means the panel reports the inbound enabled; it does not guarantee connectivity from the subscriber's network.

The panel header now has a search button. Ctrl/Cmd+K opens it from any panel page. Search results include visible navigation pages and SMS sections with short descriptions; selecting a result opens the page or tab.

The status endpoint checks only the subscriber's own server and assigned inbounds. The page uses its initial live read and refreshes after five minutes while it remains visible.

No schema migration or new dependency is required. Updating restarts the panel and may briefly interrupt access.

Validation: network tests, affected checks, design audit, release guard, and browser checks passed. The existing subscription CSS selector-baseline test still fails for the same five selectors on the previous `main`; this release does not change those selectors.

# Eve - Xui Manager v2.21.0

## [2.21.0] - 2026-11-02

The dashboard's **Latest release** option now installs the newest stable version tag. Previously it selected `main`, which could still be on an older version than the published release.

The SMS Center audience preview now reads reminder decisions in batches and limits the SMS history lookup to accounts in the preview. This reduces database work when opening **Who gets a reminder** or changing its filters.

No schema migration or new dependency is required. The panel restarts during an update and may be briefly unavailable. The speed change should be measured again against the production account and message counts after deployment.

# Eve - Xui Manager v2.20.0

## [2.20.0] - 2026-10-31

This release adds a per-card financial breakdown to the monthly Summary.

**Card-by-card income and expense.** Open the Finance Summary for any Jalali month and a new grid appears below the monthly totals, showing each bank card with its total deposits (income) and payments (expense) for that month. Cards without activity are omitted. The breakdown respects the same filters (direction, type, search) as the rest of the Summary.

**Responsive layout.** The card grid uses CSS auto-fill columns on wide screens and collapses to a single column on phones (≤ 640 px). All colours use the design-system tokens — no inline styles.

**Upgrade notes.** No schema migration and no new dependency.

# Eve - Xui Manager v2.19.0

## [2.19.0] - 2026-10-30

This release makes the SMS delivery pipeline tell you where a carrier receipt got lost.

**Stages show their own evidence.** The SMS Center pipeline used to derive its last three stages from one fact, so a missing receipt showed three identical "Waiting" rows. Now "GMweb delivery report received" is confirmed whenever EVE holds a receipt from GMweb, even if GMweb did not send its optional receive time. A receipt for one part of a multi-part message shows GMweb and EVE as confirmed while the carrier stage keeps waiting for the remaining parts (`segments_pending`). When the delivery was learned only from GMweb's status endpoint, the pipeline says so: carrier and GMweb confirmed, EVE ingestion `not_reported` with `resolved_by_status_poll` - the signal that GMweb has the receipt but its signed callback never reached EVE.

**Rejections are diagnosable.** A signed GMweb callback that EVE rejects now gets a `reason` naming the field (for example `invalid_segment_index`) next to `invalid_event`, and the rejection is logged with its event id. GMweb stores that answer as the outbox `last_error`, so a dead-lettered receipt points straight at the cause.

**Retries no longer conflict.** If GMweb replays an event with a refreshed attempt counter or attempt time, EVE treats it as the duplicate it is instead of answering `409 event_id_conflict`.

**Upgrade notes.** No schema migration and no new dependency. If receipts were dead-lettered by an EVE older than 2.10.1, requeue them with GMweb's `POST /admin/eve-callbacks/requeue` after updating (see `docs/SMS_GATEWAY_DELIVERY_SPEC.md` §8.3-8.4).

# Eve - Xui Manager v2.18.0

## [2.18.0] - 2026-10-30

This release lets you design the subscription page your customers see.

**Five page templates.** Sub Manager has a new **Page Template** tab. Pick one of five responsive designs: **Classic** keeps today's dark cards; **Minimal Light** is a light, flat page that is easy to read in daylight; **Dashboard** spreads the page into two columns on tablets and three on wide screens, with the account status as a header bar; **Glass** puts frosted cards on a colourful aurora background; **Compact App** is a dense, black, app-like page with a sticky row of shortcuts to every visible section.

**Drag-and-drop sections.** Arrange the eight page sections - status, renewal packages, backup configs, data usage, link & app guide, usage history, FAQ and manual configuration - by dragging them with a mouse or a finger, or from the keyboard (arrow keys, Home and End on the handle). Optional sections can be switched off; status, usage and the link/guide always stay because the page relies on them. Every template remembers its own order, so you can switch designs without losing your arrangement.

**Live preview.** While you edit, the real subscription page is rendered next to the list with sample account data and your actual apps, FAQs and support links. Switch between mobile, tablet and desktop sizes and between Persian and English; the preview follows every change before you save.

**Also included.** The changes made since 2.16.0 ship with this release: closed security gaps (forgeable 2FA trust cookie, root sudo grants, inline event handlers, session revocation on password change, hashed agent tokens), a mobile and tablet UX pass across the panel, the Eve health and recovery menu, Pulse/Links and BNQO improvements, reliable depletion reminders, and the real expiry and end-of-service time on the subscription page.

**Upgrade notes.** No schema migration and no new dependency. Until a layout is saved, the subscription page looks exactly as before.

# Eve - Xui Manager v2.16.0

## [2.16.0] - 2026-10-19

This release fixes the renewal that charged the customer and left the account inactive.

**The expiry was compared in the wrong representation.** When a renewal starts the account on first use, EVE asks the panel for a negative expiry ("31 days after first use"). A 3x-ui v3 panel answers by converting that into an absolute deadline, anchored on the moment it applied the write. The two numbers can never be equal, so EVE reported `EXPIRY_MISMATCH` with a difference of about 20,807 days for a renewal the panel had accepted perfectly, marked the configuration "not applied" and withheld the customer message. Expiry is now compared representation-aware: two values in the same form must agree within 60 seconds, and a converted deadline is accepted only when it equals the recorded write instant plus the requested duration. Because the write instant is stored with the renewal, a Re-check minutes or hours later still compares against the renewal itself rather than against a "now" that keeps moving. A genuinely wrong deadline is still a mismatch.

**The per-inbound enable was never repaired.** A 3x-ui v3 client has two independent enable flags: the global record and the copy of the client inside every attached inbound. The repair only ever set the first one, which is exactly the reported "Global enable: false / Membership enabled: false, disabled inbound IDs: 5, 10, 11, 12, 13, 14, 15, 17" - the customer stays offline while the panel shows the client enabled. Both layers are repaired now, in the renewal request, in Re-check and in the background reconciler, and only the inbounds whose membership is actually disabled are written, so a retry never restarts a node for nothing.

**The confirmation message no longer depends on the browser.** The SMS used to be sent about a second after the panel write. If activation had not converged by then the send was skipped and never retried, so a customer whose renewal WAS applied never received the message purely because the operator closed the result modal too early. The message now belongs to the renewal operation: the first path that observes real activation sends it - the request, Re-check, Force Enable or the background reconciler - and it is sent at most once, guarded by a durable marker rather than a time window. A node that is merely synchronising is allowed through after two consecutive positive reads, and a refused send stays retryable.

**Clear failures and a Force Enable action.** Instead of the vague "Partial", the renewal result now names the step that did not converge, including the inbound ids, and says whether an enable repair can still fix it. The new Force Enable action re-runs only those enable steps - never days, volume, a gift or a traffic reset, and never for an account that is still depleted - and explains why it refused when a repair cannot help.

**Testing.** Four test harnesses had been silently red since the dashboard JavaScript moved to `static/dashboard.js`: they were still searching `templates/dashboard.html` for code that now lives in the bundle. They are repaired, together with the i18n scan's source list and the design baseline for an already existing flag selector. New suites cover expiry normalisation, per-inbound membership enable, the once-per-operation confirmation, and two end-to-end renewals against a panel that converts the delayed-start expiry.

**Upgrade notes.** No schema migration and no new dependency. Renewals recorded before this release carry no stored write instant; their Re-check falls back to the operation's last update, which can only report a mismatch - never a false match.

# Eve - Xui Manager v2.15.0

## [2.15.0] - 2026-10-16

This release optimizes the Renew Client experience and adds a comprehensive 3x-ui endpoint reference.

**Live renewal progress.** The "Working..." button now shows what's happening: Connecting to panel → Applying renewal → Verifying result. The amber "Renewal is still running" state auto-checks for up to 5 minutes with a visible counter (attempt number and elapsed seconds), so you no longer need to press Re-check manually.

**Smart modal defaults.** The renew modal pre-checks toggles based on client state: "Reset Traffic" for suspended clients, "Start after first use" for expired clients, both for clients that are both.

**Extended auto-reactivation.** Client-side polling runs for 5 minutes (was 60 seconds) with progressive backoff, giving the background worker time to converge when the panel is slow to activate a client.

**3x-ui Endpoint Registry.** A new reference document (`docs/XUI_ENDPOINT_REGISTRY.md`) catalogues every 3x-ui API endpoint across all version families (v2.x through v3.8+), authentication methods, the client record shape, and how EVE's version-aware routing maps each version to a renewal strategy.

**Test fix.** Three test classes (`MutationResponseWiringTests`, `ClientStoreFunnelTests`, `CountryFlagTests`) now correctly search both `dashboard.html` and `dashboard.js` after the v2.14.0 JS extraction.

**Upgrade notes.** No schema migration required. All changes are backward-compatible.

# Eve - Xui Manager v2.14.0

## [2.14.0] - 2026-10-15

This release optimizes dashboard loading performance across four areas.

**WOFF2 fonts.** All 10 font files converted from TTF to WOFF2 format, reducing total font payload from 2,102 KB to 760 KB (64% smaller). TTF files are kept as a fallback in the CSS.

**Inline flag SVGs.** All 271 country flag SVGs are bundled into a single cached JavaScript file (flag-data.js, ~1.9 MB). This eliminates ~50+ individual HTTP requests on each dashboard load. The flag renderer falls back to individual SVG requests if the bundle is unavailable.

**Smaller API responses.** The /api/refresh endpoint no longer includes the raw_client field in the JSON response. This redundant data (duplicated in top-level client fields) was ~1.4 MB at scale (3,800+ clients). The field is still available in memory for server-side operations (Telegram bot, refresh jobs).

**Cacheable dashboard JS.** The 8,673-line inline script block is extracted into a cacheable static/dashboard.js file. The HTML template drops from 10,381 to 1,722 lines. A small inline config block (window.EVE_DASHBOARD) passes the 12 server-rendered values (role, permissions, costs, language, timezone). All i18n strings now use _t() from the existing EVE_I18N catalog. Returning visitors load the JS from browser cache.

**Upgrade notes.** No schema migration required. The flag-data.js file is generated by scripts/build_flag_sprites.py if it needs to be rebuilt. All changes are backward-compatible.

﻿# Eve - Xui Manager v2.13.0

## [2.13.0] - 2026-10-15

This release redesigns the Royalty (Idle Accounts) page from a card grid into a grouped data table.

**Grouped table.** Accounts that share a phone number are grouped into expandable/collapsible rows with an indeterminate checkbox for bulk selection. Ungrouped accounts (no phone detected) appear as individual rows. Stats pills at the top show phone count, shared count and no-phone count.

**All actions preserved.** Search, window/server/reseller filters, Select All, per-row checkboxes, bulk actions (volume policy, volume multiplier, add days, add volume, enable/disable/delete, assign owner) and per-account Send SMS/WhatsApp all work as before.

**Responsive.** The table adapts at three breakpoints: owner column hides at 1100px, send button label hides at 860px, and below 640px the table switches to a CSS grid card layout with 44px touch targets and no horizontal scroll.

**Persian.** 152 new translation entries cover every string on the page. The Royalty page now follows the panel language like the other translated pages.

**Upgrade notes.** No schema migration is required. The page layout changes are CSS and template only.

# Eve - Xui Manager v2.12.0

## [2.12.0] - 2026-10-15

This release adds full Two-Factor Authentication (2FA) lifecycle management: trusted-device session persistence, safe deactivation without losing the secret, per-user admin management and a global enable/disable toggle.

**Trusted device.** After a successful TOTP or WebAuthn login, an HMAC-signed cookie (`eve_mfa_trust`) remembers the device for a configurable duration (default 72 hours, max 720). On the next login from the same browser the MFA challenge is skipped automatically. The duration is set in Settings → Session. Clearing the cookie or logging out from another device removes the trust.

**Safe deactivation.** A user who wants to turn off 2FA must enter a live TOTP code first — this prevents lockout of the account. Disabling sets a flag (`enabled=False`) but keeps the secret and enrollment timestamp intact, so reactivating later is a one-click toggle with no QR re-scan required.

**Admin management.** The user-edit modal in the Admins page shows a 2FA status badge (Active / Inactive / Not configured) for every admin and reseller. A superadmin can force-disable 2FA for any user without knowing their TOTP code, which is useful when a user loses their authenticator app. Step-up authentication is required for this action.

**Global toggle.** A new Settings → Session option lets a superadmin disable the 2FA requirement for all users at once, without touching individual records. Useful for maintenance windows or initial rollout testing.

**Security notes.** Trust tokens are HMAC-SHA256 signed with the deployment's `SECRET_KEY` and bound to a specific admin ID, so a token cannot be replayed for a different account. The deactivation endpoint is rate-limited and all deactivation attempts (successful or not) are written to the audit log.

**Upgrade notes.** No schema migration is required — `AdminMFASetting` and `SystemSetting` already exist. The new cookie is set only after a successful MFA verification; existing sessions are not affected. The `mfa_global_enabled` setting defaults to `True` (requirement on) if the row is absent.

# Eve - Xui Manager v2.11.0

## [2.11.0] - 2026-10-15

This release makes the panel language apply across the main pages and makes two daily screens clearer and faster.

**Language.** With the panel language set to Persian, the sidebar, Monitor, Finance, Servers, Users, Dashboard, Settings, Sub Manager and SMS Center are fully Persian, including toasts, confirmations, modals, empty states and sentences built around values. With English they are fully English; the Settings Telegram bot copy editor, previously Persian-only, is now English too. Pages not yet converted (Royalty, Packages, Merger, Telegram Inbox, Receipts, Bank Cards, Transactions, Traffic, the public subscription page, login/MFA and others) remain English, as do messages produced by the backend. Message templates sent to customers are content and are unchanged.

**SMS Center.** The Overview answers "how many can receive a reminder now and why not the rest": a headline count, a bar and five explained groups, then every reason with its meaning and the action to take, each linking to the matching accounts. The Audience tab has a decision legend and a reason filter, and the funnel numbers add up. Nothing on this page sends anything.

**Dashboard.** The last snapshot is shown immediately from the browser's own storage (never presented as live; it is replaced as soon as the server answers) and then updated from its revision. The compact `wire=2` response sends each account once; a full read of a very large install is roughly 12x cheaper on the server and 8x smaller. No schema migration is required. Resellers always revalidate with a full read because ownership changes do not advance the snapshot revision.

**Upgrade notes.** No configuration change is needed. Sessions that were already open pick up the new scripts on the next page load. Please check the converted pages in both languages on your own deployment: the Persian was written for the existing wording and has been exercised through automated render tests and browser spot checks, not against production data.

## [2.10.1] - 2026-10-12

Includes the automatic Dashboard reconciliation changes below, with full cache recovery completion protected from obsolete request cleanup. Synchronization pause tests distinguish its owned timers from other dashboard features.

## [2.10.0] - 2026-10-12

The Dashboard now follows successful backend snapshot publication automatically. SSE sends revision invalidations when `EVE_SSE_ENABLED=1`; deployments with streaming disabled, interrupted or at capacity use cache-only polling, defaulting to 10 seconds in the foreground and at least 45 seconds in hidden tabs. The interval selector remains configurable. Browser visibility and network recovery trigger immediate reconciliation. Pausing clearly labels the dashboard and retains manual Refresh.

Pending notifications never advance the applied snapshot cursor. Requests are coordinated; cancelled and older responses cannot overwrite newer state. Missing delta history recovers with a full cache snapshot. Redis commits revision history with server blocks so multiple web workers use one publication cursor. Existing per-server mutation fences remain in force.

Changed cards and client rows reconcile in place; unchanged server DOM stays intact. Inbound names, membership, activation, renewal fields and client counters update without a page reload. Expansion, search/filter inputs, valid selection, modal focus and scroll are preserved. Panel freshness keeps aging independently of the browser's synchronization status. **Sync details** and `window.eveDashboardSync()` expose revision, SSE, polling and reconciliation diagnostics without client payloads.

SSE remains opt-in and retains `EVE_SSE_MAX_STREAMS`, `EVE_SSE_MAX_SECONDS`, `EVE_SSE_TICK_SECONDS` and heartbeat limits. Enable it only with a deployment that can support bounded concurrent streams; cache polling works without configuration changes. No production panel request is triggered by an event or routine browser poll. Real deployment latency measurements are not available from this checkout; the default SSE tick is one second and the fallback cadence is ten seconds.

Regression tests were written for CI and were not executed locally, as requested. Static Python/JavaScript syntax, the UI audit, diff checks and release metadata are checked locally. Release publication requires successful GitHub CI.

## [2.9.4] - 2026-10-12

Renewal failures now describe the evidence: expiry or quota mismatch, disabled global/inbound membership, consumed traffic, reset failure, unavailable reads and pending node sync. A matching existing 20 GB cap is not presented as proof that this renewal changed it. Unknown outcomes stay uncertain instead of being called “not applied.”

The result modal shows expected and observed values, exact expiry timestamp differences, activation flags and inbound IDs, with dates formatted using the panel calendar. Partial/uncertain outcomes are amber. Customer copy/send actions require a finalized, active operation and visibly disable otherwise.

Re-check uses the original operation ID and re-reads panel state. It does not add days/volume, reset traffic, charge, create another event or send success SMS. If panel state later matches but financial records are unfinished, the operation still needs reconciliation.

No schema migration is required. urllib3 and Werkzeug are upgraded to their patched versions following the release security scan. Focused tests were added; local suites were not run by request. Publish only after required GitHub CI succeeds. Real-panel verification remains necessary.

For reported trace `e784cb74`, production logs and authoritative snapshots were not available in this checkout. Intended expiry, before-state, mutation acknowledgement, failing activation layer and reset acknowledgement are therefore unconfirmed. The observed 20 GB match and expiry mismatch support a configuration mismatch, not a proven “no changes” conclusion. Do not repeat renewal or send success messages until the original operation is reconciled.

## Previous unreleased notes (2.8.3)

EVE 2.8.3 improves renewal reliability and operator diagnostics. Package choices open
from a scoped browser cache and revalidate in the background. If a renewal response is
lost, the dashboard follows the original operation instead of asking the operator to
renew again. Scheduler capacity pressure is reported as a deferral rather than a fake
successful panel read, and shared diagnostics now retain bounded failure and revision
evidence.

No database migration is required. Real-panel validation is still required for each
deployed 3x-ui capability family before rollout.

## Previous release: v2.8.0

SMS delivery now distinguishes a successful submission from a carrier delivery receipt. The SMS Center uses the same normalized carrier state in cards and detail, and its timeline shows each stage only when supporting evidence exists. The existing signed GMweb callback accepts optional bounded delivery diagnostics; a database migration adds nullable storage for those diagnostics. Existing payloads remain valid. Carrier DLR still requires validation with a real device, SIM, and recipient.

# Eve - Xui Manager v2.7.0

## [2.7.0] - 2026-09-14

**Depletion reminders are now driven by fresh telemetry, not by a timer.** The
periodic SMS scan stops being the detector and becomes a reconciliation safety net;
a durable outbox delivers exactly one reminder per state transition, seconds after
the panel reports it.

Highlights:
- 📡 **Transition detection on the fresh read**: every panel read is recorded against a durable observed-state ledger, so "X-UI says Volume Ended" produces its reminder in seconds instead of waiting up to 30 minutes for a scan - and a transition that happens between two scans can no longer be missed entirely.
- 📨 **Durable notification outbox**: one row per transition, deduplicated by a deterministic event id (a UNIQUE constraint, not a check-then-insert), delivered by a worker that re-reads the lifecycle generation and the live state before it posts. A crashed worker's lease is reclaimed; a broken gateway retries on a bounded ladder.
- ⏱️ **Ordering that survives real life**: each panel read takes a ticket before it starts and is applied only if no newer read already won, so a slow response cannot revert a newer state and produce a second reminder for one depletion.
- 🖥️ **The dashboard actually speeds up the loop**: per-server watch marks now travel through Redis to the fetching process, so "the panel I am looking at" and "the panel being polled every two seconds" are finally the same panel in a split web/background install.
- 🩺 **Doctor visibility**: `/doctor/summary` reports the pipeline mode, outbox backlog and oldest pending age, with counters only - no customer data.

Upgrade notes:
- No configuration is required. `EVE_DEPLETION_EVENT_PIPELINE` defaults to `on` (pipeline detects and sends, scan reconciles); set `shadow` to watch the new detector without changing who sends, or `off` for the previous behaviour.
- The first observation of a service is a silent baseline, so the upgrade does not text already-depleted accounts at once; the reconciliation pass picks up currently-actionable accounts under the existing caps.
- The only schema change is the additive `f1d4a6b8c9e2` migration (two tables), applied automatically on start.

فارسی:
- 📡 **تشخیص گذار بر پایهٔ خواندن تازه**: هر خواندن پنل در یک دفترچهٔ وضعیت پایدار ثبت می‌شود؛ «Volume Ended» در X-UI حالا در چند ثانیه یادآور می‌سازد، نه تا ۳۰ دقیقه بعد - و گذاری که بین دو اسکن رخ دهد دیگر گم نمی‌شود.
- 📨 **outbox پایدار اعلان**: یک ردیف برای هر گذار با شناسهٔ قطعی و قید UNIQUE (نه check-then-insert)، تحویل با workerی که پیش از ارسال، generation چرخهٔ عمر و وضعیت زنده را دوباره می‌خواند.
- ⏱️ **ترتیب‌دهی**: هر خواندن پنل پیش از شروع یک ticket می‌گیرد و فقط اگر خواندن جدیدتری برنده نشده باشد اعمال می‌شود.
- 🖥️ **داشبورد واقعاً حلقه را سریع می‌کند**: علامت‌های watch هر سرور از طریق Redis به پروسهٔ fetcher می‌رسد.
- 🩺 **دید عملیاتی**: `/doctor/summary` حالت pipeline، backlog و قدیمی‌ترین ردیف معلق را نشان می‌دهد؛ فقط شمارنده، بدون دادهٔ مشتری.

## [2.6.0] - 2026-09-12
## [2.6.0] - 2026-09-12

A **production-hardening** release: thirty-two phases of security, correctness and
performance work. Every performance change has a measured before/after artifact
under `docs/performance/`, and every phase shipped with its own tests and
documentation.

Highlights:
- 🛡️ **Security** — PostgreSQL transport policy and health facts, upload validation with sandboxed serving, a tamper-evident hash-chained audit trail with `/api/audit-log`, an enforceable GMweb gateway contract, request correlation (`X-Request-ID`) with in-process HTTP metrics, and a release guard that gates image publishing with signed SBOM and provenance.
- ⚡ **Performance** — subscription response cache (20x on client polls), the finance N+1 removal (65 to 6 statements on the transaction list), the reseller refresh projection (1.76 s to 0.29 s), fingerprinted immutable static assets, and one bounded pagination contract for list endpoints.
- 🩺 **Operations** — a worker inventory in `/api/doctor` with fail-safe singleton claims, bounded and resumable data retention through the durable migration ledger, a repeatable load test, and a documentation index plus operations runbook.

Upgrade notes:
- Data retention is **on by default** for operational logs. Run `python -m panel.services.retention --dry-run` first; set `retention_days_<policy>=0` to keep any table forever.
- The only schema change is the additive audit-chain migration; the panel migrates automatically on start.
- No configuration is required to upgrade. Review `docs/security/` and `docs/performance/` for the new environment knobs and the measured numbers.

فارسی:
- 🛡️ **امنیت** — سیاست انتقال PostgreSQL، اعتبارسنجی محتوای آپلود با سرو سندباکسشده، رد ممیزی زنجیرهٔ هش دستنخورده با `/api/audit-log`، قرارداد اجرایی GMweb، رهگیری درخواست (`X-Request-ID`) با معیارهای HTTP، و گارد انتشار با SBOM و provenance امضاشده.
- ⚡ **کارایی** — کش پاسخ اشتراک (۲۰ برابر)، حذف N+1 در مالی (۶۵ به ۶ کوئری)، projection ریسلر (۱.۷۶s به ۰.۲۹s)، داراییهای استاتیک نسخهدار و immutable، و یک قرارداد صفحهبندی کراندار.
- 🩺 **عملیات** — فهرست workerها در `/api/doctor` با claim سینگلتون fail-safe، نگهداشت دادهٔ کراندار و قابلازسرگیری، لود تست تکرارپذیر، و فهرست مستندات بههمراه رانبوک عملیاتی.
- ⚠️ نگهداشت داده برای لاگهای عملیاتی **بهصورت پیشفرض فعال** است؛ پیش از ارتقا `python -m panel.services.retention --dry-run` را اجرا کن و برای نگهداشتن هر جدول `retention_days_<policy>=0` بگذار.
## [2.5.0] - 2026-07-18

A major **Telegram sales & support** release: reseller-owned bots with full lifecycle, customer notifications, controlled trials, fraud/audit controls, and a rule-based **promo engine**.

English:
- 🤖 **Reseller bots** — one dedicated bot per reseller with self-service settings page, token verification (getMe + duplicate-token rejection), branded messages, per-bot health badges, enable/disable/restart, and safe soft-archive/restore lifecycle
- 🎯 **Reseller scoping** — packages, bank cards (owner + shared lists), servers, and reseller pricing applied throughout the bot purchase/renewal flows; central-bot fallback scopes customers by their service ownership
- 🎁 **Promo engine** — percent/fixed codes and automatic promos with min-amount, first-purchase, 30/90-day purchase counts, referral count, channel-join (once ever), package/bot scope, time windows, usage caps, stacking + priority, and reseller-pricing opt-out; amounts frozen at payment time
- 🔗 **Referrals** — personal invite links (`/start ref_`), qualified on phone verification, feeding promo conditions
- 🆓 **Controlled trial & emergency access** — trial packages (one per phone per bot, durable ledger) and one-shot emergency renewals with cooldown, both policy-driven per bot
- 🔔 **Customer notifications** — near-expiry and low-volume Telegram alerts via the right bot, plus renewal confirmations; shared cross-channel cooldowns
- 🛡️ **Audit, rate-limit & fraud controls** — durable `AuditLog` for settings/lifecycle/review actions, API + in-bot rate limiting, duplicate-receipt fraud flagging, and per-bot operational reporting on the operations page

فارسی:
- 🤖 **بات‌های نماینده** — یک بات اختصاصی per نماینده با صفحه‌ی سلف‌سرویس، تأیید توکن (getMe + جلوگیری از توکن تکراری)، پیام‌های برندشده، بج سلامت per بات، enable/disable/restart و آرشیو/بازیابی امن
- 🎯 **اسکوپ نماینده** — پکیج، کارت بانکی (مالک + لیست اشتراکی)، سرور و قیمت نماینده در کل فلو خرید/تمدید؛ fallback بات مرکزی بر اساس مالکیت سرویس مشتری
- 🎁 **موتور تخفیف** — کد و پروموی خودکار درصدی/مبلغی با حداقل مبلغ، اولین خرید، تعداد خرید ۳۰/۹۰ روزه، رفرال، جوین کانال (فقط یک‌بار)، اسکوپ پکیج/بات، پنجره‌ی زمانی، سقف مصرف، stacking و اولویت؛ فریز مبلغ هنگام پرداخت
- 🔗 **رفرال** — لینک دعوت شخصی (`/start ref_`)، qualify با تأیید شماره، مبنای شرط تخفیف
- 🆓 **تریال کنترل‌شده و دسترسی اضطراری** — پکیج تست (یک‌بار per شماره per بات با لجر دوام‌دار) و تمدید اضطراری یک‌باره با cooldown، هر دو پالیسی‌محور per بات
- 🔔 **اعلان‌های مشتری** — هشدار نزدیک-انقضا و حجم کم در تلگرام با بات درست، به‌علاوه‌ی تأیید تمدید؛ cooldown مشترک بین کانال‌ها
- 🛡️ **Audit و کنترل تقلب** — `AuditLog` دوام‌دار برای اکشن‌ها، rate-limit روی API و داخل بات، تشخیص رسید تکراری، و گزارش عملیاتی per-bot

## [2.4.0] - 2026-06-26

A big release since **2.3.0**: a brand-new **SMS Automation** subsystem, **3x-ui v3.4+** support, reseller **finance statements**, and major dashboard **performance** work.

English:
- 📲 **SMS Automation (GMweb / Google Messages gateway)** — auto-send on **create**, **renew**, and **near-depletion** (low-volume / near-expiry / expired / volume-ended) using your own SMS templates
- 👑 **Royalty SMS** — nudge owner-less *idle* accounts (active, zero traffic in the window). A **cap-fair queue** spreads a huge list (e.g. 1500 users) over several days, **each user once**, fully logged
- 🧾 **Send queue & live log** — paginated, **Jalali + Tehran** times, auto-refresh, always-fresh; **Send Test SMS**, **Start now**, **Stop & disable**, live progress
- 🌙 **Quiet hours**, ⏱️ **cooldowns** (shared with WhatsApp), **429 backoff**, **Idempotency-Key** (no double-send)
- 🔒 **Owner-only**: never texts reseller-owned accounts · 🚫 **`#nosms` / `#nopm`** opt-out tags (auto-managed on disable/enable/renew)
- 🧩 **3x-ui v3.4 / v3.4.1**: account creation fixed for node-hosted panels (default `security=auto`); renew/read/subscription verified
- 💰 **Reseller finance statement** — accounts / cost / packages, per-package drill-down, "should-deposit"
- 🔐 **Reseller permissions** — gate **Free** create/renew/reset and **WhatsApp automation** per reseller
- ⚡ **Performance** — progressive server-by-server dashboard load, no per-request deepcopy, gzip/br compression
- 🛠️ **Fixes** — real panel error on renew 400 (e.g. Duplicate subId), v3 "Assigned inbounds", /admins 500, mobile/desktop responsive settings, setup.sh backup pruning, i18n labels

فارسی:
- 📲 **اتوماسیون SMS (گیت‌وی GMweb / Google Messages)** — ارسال خودکار هنگام **ساخت**، **تمدید** و **نزدیک اتمام** (حجم کم / نزدیک انقضا / منقضی / اتمام حجم) با تمپلیت‌های خودت
- 👑 **SMS رویالتی** — یادآوری به اکانت‌های idle بدون مالک (فعال ولی بدون مصرف در بازه). **صف منصفانه با سقف روزانه** یک لیست بزرگ (مثلاً ۱۵۰۰ نفر) را در چند روز پخش می‌کند، هر کاربر یک‌بار، با لاگ کامل
- 🧾 **صف و لاگ زنده‌ی ارسال** — صفحه‌بندی، زمان **جلالی + تهران**، رفرش خودکار، همیشه تازه؛ **تست SMS**، **شروع فوری**، **توقف و غیرفعال**، پیشرفت زنده
- 🌙 **ساعت سکوت**، ⏱️ **cooldown** (مشترک با واتساپ)، **بک‌آف 429**، **Idempotency-Key** (بدون ارسال دوباره)
- 🔒 **فقط اکانت‌های سیستم**: هرگز به اکانت رسلر پیام نمی‌دهد · 🚫 تگ‌های **`#nosms` / `#nopm`** (خودکار روی disable/enable/تمدید)
- 🧩 **3x-ui v3.4 / v3.4.1**: ساخت اکانت روی پنل‌های node-دار درست شد (پیش‌فرض `security=auto`)؛ تمدید/خواندن/ساب تأیید شد
- 💰 **صورت‌حساب رسلر** — اکانت‌ها / هزینه / پکیج‌ها، جزئیات هر پکیج، «مبلغ واریزی لازم»
- 🔐 **پرمیشن‌های رسلر** — کنترل **Free** و **اتوماسیون واتساپ** به‌ازای هر رسلر
- ⚡ **کارایی** — لود تدریجی سرور‌به‌سرور داشبورد، حذف deepcopy، فشرده‌سازی gzip/br
- 🛠️ **رفع باگ** — خطای واقعی پنل روی تمدید 400 (مثل Duplicate subId)، «Assigned inbounds» در v3، خطای 500 صفحه admins، ریسپانسیو موبایل/دسکتاپ، هرس بکاپ setup.sh، لیبل‌های چندزبانه

## [2.3.2] - 2026-06-20

English:
- Feature: **Per-reseller WhatsApp automation permission** — new "WhatsApp Automation Enabled" switch in each reseller's user settings (default OFF). The system will not message a reseller's clients from the owner's WhatsApp number unless the reseller is explicitly opted in
- Scope: both the background near-depletion scanner and the automatic post-renewal WhatsApp message now skip reseller-owned accounts whose owner hasn't enabled automation
- Owner/admin/superadmin accounts are always eligible (unchanged)

فارسی:
- قابلیت: **پرمیشن اتوماسیون واتساپ به‌ازای هر رسلر** — سوییچ جدید «اتوماسیون واتساپ فعال» در تنظیمات هر رسلر (پیش‌فرض خاموش). تا وقتی این گزینه روشن نشده باشد، سیستم با شماره‌ی owner به کلاینت‌های آن رسلر پیام نمی‌دهد
- دامنه: هم اسکن خودکار near-depletion و هم ارسال خودکار بعد از تمدید، اکانت‌های متعلق به رسلرِ بدون این مجوز را نادیده می‌گیرند
- اکانت‌های owner/ادمین/سوپرادمین همیشه شامل اتوماسیون هستند (بدون تغییر)

## [2.3.1] - 2026-06-20

English:
- Feature: **Reseller "Free" permission** — the Free toggle for new purchases, renewals, and traffic resets is now hidden from resellers unless explicitly granted. Enable the new "Allow Free Creation" switch in the reseller's user settings to show it
- Security: server-side enforcement on all three free-action endpoints — resellers without the permission are rejected with HTTP 403 even if the client is tampered with
- Admins and superadmins are unaffected (they don't consume credit)

فارسی:
- قابلیت: **پرمیشن «رایگان» برای رسلر** — تاگل Free هنگام ساخت، تمدید و ریست ترافیک تا وقتی در تنظیمات یوزر رسلر فعال نشده باشد نمایش داده نمی‌شود. با روشن کردن سوییچ «مجاز به ساخت/تمدید رایگان» در تنظیمات کاربر، این گزینه برایش لود می‌شود
- امنیت: اعمال محدودیت سمت سرور روی هر سه اندپوینت — رسلر بدون این پرمیشن حتی با دستکاری سمت کلاینت با خطای ۴۰۳ رد می‌شود
- ادمین و سوپرادمین تحت تأثیر نیستند (اعتبار خرج نمی‌کنند)

## [2.3.0] - 2026-06-20

English:
- Feature: **WhatsApp Bot (OpenWA)** — integrate Eve with OpenWA self-hosted gateway as an alternative to Baileys; send WhatsApp messages through your own local server
- Feature: **Warm-up mode** — linear ramp-up of the daily WhatsApp send cap over N configurable days to avoid ban risk on new sessions
- Feature: **Near-depletion bot** — background scanner (every 30 min) automatically messages clients whose subscription volume or time is running low; configurable thresholds, cooldown period, and database deduplication
- Feature: **WhatsApp Bot Templates** — dedicated templates for Created, Renew, Ended, and Info events, separate from SMS templates with their own placeholders
- Feature: **Pace gate** — optional minimum gap + random jitter between WhatsApp sends to mimic human behavior (disabled by default)
- Feature: **Ban-risk warning** — prominent warning banner when OpenWA provider is selected with safe-usage recommendations
- Feature: **Monitor zero-usage badge** — idle clients shown with a distinct chip; Royalty Information template sent directly from the monitor table; per-client SMS/WA send counter visible in the row
- Feature: **WhatsApp/SMS template variants** — dedicated Created and Renew message templates for WhatsApp and SMS with test-send buttons
- Feature: **Conditional gift blocks** — `{if_gift}…{/if_gift}` and `{gift_volume}` placeholders available in all template editors
- Feature: **Announcement media upload** — inline image/video upload directly in the announcement message editor; new popup modal announcement type with custom button label
- Feature: **Backup Database button** — added to server management cards on the Servers page
- Feature: **Reseller owner badges** — multi-select owner filter for admin on the Packages page
- Feature: **Subscription history** — compact inline renewal line, paginated table (10/page), renewal days marked
- Feature: **Persian/Arabic digit search** — search box converts Persian/Arabic digits to ASCII automatically
- Feature: **"Why?" error modal** — server cards explain fetch errors in plain language
- Feature: **v3 Last User** — shows recent clients only for checked inbounds, refreshed on toggle, deduplicated
- Feature: **Volume stats button** — added to v3 server cards for quick traffic overview
- Improvement: **Dashboard lazy rows** — incremental render in chunks so the dashboard is interactive before all data arrives
- Improvement: **Write-through cache** — edits and renewals update the in-memory cache instantly across all panel types
- Improvement: **Upload progress UI** — real-time progress bar during backup restore; 512 MB upload limit
- Improvement: **X-Accel streaming** — large backup downloads stream through Nginx to avoid Gunicorn timeout
- Fix: **3x-ui v3.3.1 CSRF** — Eve now fetches `X-CSRF-Token` before login; fully backward compatible with older panels
- Fix: **http→https self-heal** — server saved with `http://` retried over `https://` when the panel is SSL-only
- Fix: **`{dashboard_link}` & `{sub_link}`** — placeholders now correctly populated in monitor alert messages
- Fix: **Spaced email handling** — emails with spaces renamed on panel before any v3 operation; search and dedup handle them correctly
- Fix: **Emoji on iOS** — emoji in messages preserved correctly on iOS devices; SSL auto-applied after cert upload
- Fix: **SSL nginx auto-reload** — renewal reloads Nginx automatically; fixed 500 error on root-owned cert destination
- Fix: **Royalty dedup** — idle list deduped by email-per-server; synchronous scan replaces fragile background job
- Fix: **Shadowsocks** — non-v3 update/delete operations restored; v3 last-user from client list fixed
- Fix: **Pricing** — dynamic tier price no longer overwritten by package loader on re-open
- Fix: **Ownership anchor** — client owner anchored to panel UUID so server/inbound edits don't lose ownership
- Fix: **Server list stale** — server list refreshes correctly after editing a server

Persian (فارسی):
- ویژگی: **واتس‌اپ بات (OpenWA)** — اتصال Eve به گیت‌وی خود-میزبان OpenWA به‌عنوان جایگزین Baileys؛ ارسال پیام واتس‌اپ از طریق سرور لوکال خودتان
- ویژگی: **حالت Warm-up** — افزایش تدریجی سقف ارسال روزانه واتس‌اپ طی N روز قابل تنظیم برای جلوگیری از بن شدن شماره جدید
- ویژگی: **بات اعلان اتمام حجم/زمان** — اسکنر پس‌زمینه (هر ۳۰ دقیقه) که به‌صورت خودکار به کاربرانی که حجم یا زمان اشتراک‌شان رو به اتمام است پیام می‌دهد؛ آستانه، فاصله زمانی، و جلوگیری از ارسال تکراری قابل تنظیم است
- ویژگی: **قالب‌های بات واتس‌اپ** — قالب‌های اختصاصی برای رویدادهای ساخت، تمدید، پایان، و اطلاع‌رسانی جداگانه از قالب‌های SMS
- ویژگی: **Pace Gate** — حداقل فاصله اختیاری + تأخیر تصادفی بین ارسال‌های واتس‌اپ برای شبیه‌سازی رفتار انسانی (پیش‌فرض: غیرفعال)
- ویژگی: **هشدار ریسک بن** — بنر هشدار برجسته هنگام انتخاب OpenWA با توصیه‌های استفاده ایمن
- ویژگی: **نشان بدون مصرف در مانیتور** — کاربران بی‌فعالیت با چیپ مجزا نمایش داده می‌شوند؛ قالب Royalty مستقیم از جدول مانیتور ارسال می‌شود؛ شمارنده ارسال SMS/WA در هر ردیف
- ویژگی: **قالب‌های مجزا واتس‌اپ/SMS** — قالب‌های اختصاصی ساخت و تمدید برای واتس‌اپ و SMS با دکمه تست ارسال
- ویژگی: **بلوک‌های شرطی هدیه** — پلیس‌هولدرهای `{if_gift}…{/if_gift}` و `{gift_volume}` در همه ویرایشگرهای قالب
- ویژگی: **آپلود رسانه در اعلان‌ها** — آپلود تصویر/ویدیو مستقیم در ویرایشگر پیام اعلان؛ نوع اعلان پاپ‌آپ مودال با برچسب دکمه سفارشی
- ویژگی: **دکمه بکاپ دیتابیس** — اضافه شده به کارت‌های مدیریت سرور در صفحه Servers
- ویژگی: **نشان مالک ریسلر** — فیلتر چندانتخابی مالک برای ادمین در صفحه Packages
- ویژگی: **تاریخچه اشتراک** — خط تمدید فشرده، جدول صفحه‌بندی‌شده (۱۰ ردیف)، روزهای تمدید علامت‌گذاری شده
- ویژگی: **جستجوی عدد فارسی/عربی** — باکس جستجو اعداد فارسی/عربی را خودکار به ASCII تبدیل می‌کند
- ویژگی: **مودال "چرا؟"** — کارت سرورها خطاهای fetch را به زبان ساده توضیح می‌دهند
- ویژگی: **آخرین کاربر v3** — فقط برای inbound های انتخاب‌شده نمایش داده می‌شود، با تغییر toggle به‌روزرسانی می‌شود
- ویژگی: **دکمه آمار حجم** — اضافه شده به کارت‌های سرور v3
- بهبود: **رندر تدریجی داشبورد** — ردیف‌ها به‌صورت دسته‌ای mount می‌شوند تا داشبورد قبل از لود کامل داده‌ها قابل استفاده باشد
- بهبود: **کش نوشتاری** — ویرایش‌ها و تمدیدها فوراً کش حافظه را به‌روز می‌کنند برای همه انواع پنل
- بهبود: **نوار پیشرفت آپلود** — پیشرفت واقعی هنگام آپلود بکاپ؛ سقف آپلود ۵۱۲ مگابایت
- بهبود: **Streaming از طریق Nginx** — دانلود بکاپ‌های بزرگ بدون timeout از طریق X-Accel-Redirect
- رفع: **CSRF در v3.3.1** — Eve قبل از لاگین `X-CSRF-Token` می‌گیرد؛ کاملاً backward compatible
- رفع: **خود-درمانی http→https** — سرور ذخیره‌شده با `http://` روی `https://` retry می‌شود
- رفع: **`{dashboard_link}` و `{sub_link}`** — این پلیس‌هولدرها اکنون در پیام‌های اعلان مانیتور درست پر می‌شوند
- رفع: **ایمیل با فاصله** — ایمیل‌های دارای فاصله قبل از عملیات v3 روی پنل rename می‌شوند
- رفع: **ایموجی در iOS** — ایموجی در پیام‌ها روی iOS درست حفظ می‌شود؛ SSL بعد از آپلود خودکار اعمال می‌شود
- رفع: **بارگذاری مجدد Nginx پس از SSL** — تمدید SSL به‌صورت خودکار Nginx را reload می‌کند
- رفع: **Shadowsocks** — عملیات update/delete برای پروتکل Shadowsocks غیر v3 بازیابی شد
- رفع: **مالکیت کاربر** — مالک به UUID پنل وابسته شد تا ویرایش سرور/inbound مالکیت را از دست ندهد

---

# Eve - Xui Manager v1.9.7

## [1.9.7] - 2026-05-19

English:
- Feature: File Manager in Applications section — upload installers (APK, EXE, DMG, DEB, RPM, ZIP) and tutorial videos (MP4, WebM, MKV) directly from the Subscription Page Manager with drag-and-drop support, real-time progress bar, category filter tabs, and secure server-side validation
- Feature: Browse button on Direct Download Link and Video Tutorial Link fields — pick files from the server or upload new ones without leaving the form
- Improvement: QR code modal now opens instantly; all QR codes load in parallel instead of sequentially — eliminates the long wait before the modal appears
- Fix: Mobile client card layout — removed double border line between username and status rows, improved spacing (more breathing room between cards and rows), action buttons are now square (36×36 px)
- Fix: Email, client name, and comment fields now wrap text on mobile instead of truncating — long usernames are always fully visible
- Fix: Last User label in Purchase New Service moved above the field (not shown inline inside the input) so long usernames display fully with word-wrap
- Fix: VPN user-agent detection — corrected `napsternetv` token (was misspelled `napstarnet`), added new app tokens: `karing`, `v2raytun`, `mahsa`, `npv`, `flclash`, `furious`, `clash-verge`, `clashverge`, `v2rayx`, `musedaq`, `v2rayn`, `v2raya`, `nekoray`, `qv2ray`
- Fix: Phone number extraction — spaced numbers like `0912 833 4643` now match correctly; `1097` or similar account names no longer cause false phone matches (bare `98` prefix rejected; only `+98` accepted); comment field now checked as fallback if no number found in email/name

Persian (فارسی):
- ویژگی: مدیر فایل در بخش Applications — آپلود فایل‌های نصبی (APK، EXE، DMG، DEB، RPM، ZIP) و ویدیوهای آموزشی (MP4، WebM، MKV) مستقیم از Subscription Page Manager با پشتیبانی از Drag & Drop، نوار پیشرفت، فیلتر بر اساس دسته‌بندی، و اعتبارسنجی امن سمت سرور
- ویژگی: دکمه Browse روی فیلدهای Direct Download Link و Video Tutorial Link — انتخاب از فایل‌های موجود یا آپلود جدید بدون خروج از فرم
- بهبود: مودال QR Code اکنون فوراً باز می‌شود؛ تمام کدهای QR به‌صورت موازی بارگذاری می‌شوند — انتظار طولانی قبل از نمایش مودال حذف شد
- رفع: لیوات کارت کلاینت در موبایل — خط دوتایی اضافی بین ردیف نام کاربر و وضعیت برطرف شد، فاصله‌گذاری بهبود یافت، دکمه‌های عملیات مربعی (۳۶×۳۶) شدند
- رفع: فیلدهای ایمیل، نام کلاینت، و کامنت در موبایل اکنون wrap می‌شوند به جای truncate — نام‌های کاربری بلند همیشه کامل دیده می‌شوند
- رفع: لیبل Last User در Purchase New Service بالای فیلد نمایش داده می‌شود (نه داخل input) تا نام‌های بلند با word-wrap کامل دیده شوند
- رفع: تشخیص User-Agent برنامه‌های VPN — توکن `napsternetv` اصلاح شد (قبلاً `napstarnet` بود)، توکن‌های جدید اضافه شدند: karing، v2raytun، mahsa، npv، flclash، furious، clash-verge، v2rayx، و سایرین
- رفع: استخراج شماره موبایل — اعداد فاصله‌دار مثل `0912 833 4643` اکنون شناسایی می‌شوند؛ نام‌هایی مثل `1097` دیگر false match نمی‌دهند (پیشوند `98` بدون `+` رد می‌شود)؛ فیلد comment نیز به عنوان fallback بررسی می‌شود

Security notes:
- File uploads validated by extension whitelist + MIME-independent checks
- All uploaded filenames prefixed with UUID to prevent enumeration
- Path traversal prevented via os.path.realpath comparison
- Upload endpoint restricted to superadmin role only

# Eve - Xui Manager v1.9.1

## [1.9.1] - 2026-05-12

English:
- Feature: Enhanced dashboard showing real-time panel info - panel type badges, Xray version, X-UI version, and server state indicators
- Feature: New `/api/servers/{id}/panel-info` endpoint for quick server status verification after addition
- Feature: Settings overview page with system health: uptime, last backups, database type, version info, SSL certificate details
- Improvement: Added Werkzeug ProxyFix middleware for proper Nginx SSL termination support
- Improvement: Better error states for unreachable servers with visual indicators
- Fix: Server list properly refreshes after adding new server
- Tweak: Improved XSS protection with HTML escaping in templates

Notes:
- All new features use existing @login_required authentication
- ProxyFix supports standard Nginx reverse proxy configurations
- Server panel info can be refreshed on-demand from dashboard

# Eve - Xui Manager v1.9.0

## [1.9.0] - 2026-05-12

English:
- Feature: Multi-version X-UI panel compatibility - auto-detect and support both JSON-body (v3.0.0+) and form-encoded login methods for better cross-version compatibility
- Feature: Self-signed SSL certificate support in setup with improved validation
- Improvement: Extended panel connection timeout from 3s to 8s for more reliable authentication across diverse deployments
- Improvement: SSL session verification consistency across all request types and redirects
- Fix: SSL settings validation now checks file existence and read permissions before saving
- Fix: Prevented partial cert/key configuration saves with better error handling
- Tweak: Suppressed urllib3 SSL warnings for cleaner logs

Notes:
- Panel connection logic is more resilient to different deployment scenarios
- SSL configuration validation prevents common setup mistakes upfront
- All changes maintain backward compatibility

# Eve - Xui Manager v1.5.1

## [1.5.1] - 2025-12-18

English:
- Fix: Background refresh jobs run inside Flask `app_context`, fixing cases where background refreshes failed to update cache (renew/reset/actions now reflect in UI without manual refresh).
- Fix: `setup.sh` and migration scripts updated so Postgres configuration persists across updates (no accidental fallback to SQLite). `migrations.py` now skips SQLite-only checks when `DATABASE_URL` points to Postgres.
- Improvement: Refresh system made non-blocking with server-scoped jobs + polling; frontend uses cached-first rendering and performs lightweight server refreshes after client actions for faster UX.
- Fix: Dashboard aggregate counters restored (`unlimited_expiry_clients`, `unlimited_volume_clients`, `not_started_clients`) so summary metrics show correctly.
- Tweak: Reduced panel login timeout during session creation to avoid long blocking refreshes.

Notes:
- These changes improve update reliability (Postgres), background job correctness, and dashboard real-time UX. See commits for details.

# Eve - Xui Manager v1.5.0

## [1.5.0] - 2025-12-16

Persian (فارسی):
- نسخه 1.5.0 شامل بهبودهای ظاهری و تجربه کاربری صفحه "Finance" است:
	- بازطراحی بخش Summary به صورت یک "feed" قابل بازشدن (lazy-load) برای کاهش بار اولیه و بهبود نمایش در موبایل.
	- در نمایش‌های میانی (≤1100px) مقادیر Overview دیگر با نقطهٔ انتهایی (ellipsis) بریده نمی‌شوند؛ اکنون خط‌شکنی فعال و کلمه‌شکنی (`word-break`) انجام می‌شود تا از همپوشانی متن جلوگیری شود.
	- شبکهٔ Overview در تبلت‌ها به دو ستون تبدیل شده (≤900px) تا فضای هر آیتم بیشتر و خواناتر شود.
	- نمای کارت‌گونهٔ جدول تراکنش‌ها اکنون از عرض ≤1024px فعال می‌شود (قبلاً برای موبایل محدود بود) و مقدار `Amount` در این نما هم‌راستا شده تا از افتادن به خط پایین جلوگیری شود.
	- شبکهٔ فیلترها در صفحهٔ پرداخت‌ها در ≤1024px به دو ستون منتقل شده تا فیلدها قابل دسترس و مرتب بمانند.
	- رنگ‌ها و استایلِ badge های نوع تراکنش یکپارچه شدند تا خوانایی بهتر شود.
	- انتخابگر ماه (Jalali) در Summary به‌صورت درون بدنهٔ Summary قرار گرفته و داده‌های ماه‌ها هنگام بازکردن Summary بارگذاری می‌شوند (lazy-load).
	- چند اصلاح JavaScript برای امن‌تر کردن رندر، برطرف‌کردن برش‌های طولانی، و مرتب‌سازی/فیلتر صحیح داده‌ها انجام شد.
	- فایل قدیمی تمپلیت `templates/financeold.html` حذف شد تا از سردرگمی جلوگیری شود.
	- نسخهٔ برنامه به `v1.5.0` ارتقا یافت.

English:
- v1.5.0 focuses on responsive and UX improvements for the Finance area (changes since v1.4.2):
	- Summary redesigned as a collapsible feed and lazy-loaded when opened to reduce initial load and improve mobile UX.
	- Overview numeric values no longer truncate with ellipsis on mid widths (≤1100px); they now wrap and use word-break to prevent text overlap.
	- Overview grid switches to two columns on narrower tablets (≤900px) to give each metric more space and improve readability.
	- Payments table now switches to a card (mobile) view up to 1024px (previously only on small screens); `Amount` is kept aligned to avoid line wrapping.
	- Filters grid is forced into two columns at ≤1024px for a cleaner, more usable filter layout.
	- Transaction type badges got consistent styling and color tokens for clearer visual identification.
	- The Jalali month picker for the summary is loaded inside the Summary body and months/data are lazy-loaded on expand.
	- Several JS improvements: safer rendering of dynamic content, better truncation handling, ordering/limits applied correctly in overview rendering.
	- Removed legacy template `templates/financeold.html` to avoid confusion.
	- Application version bumped to `v1.5.0`.

Notes:
- These changes are primarily client-side (templates, CSS, and frontend JS) and aim to improve usability at tablet and laptop breakpoints (around 900–1100px and 1024px).

## 🐛 Bug Fixes & Improvements (previous)
- **Reseller Visibility**: Fixed issue where clients were hidden from resellers due to missing inbound IDs (implemented loose matching).
- **Traffic Formatting**: Improved traffic display to dynamically show KB/MB/GB/TB units.
- **UI Alignment**: Fixed action button alignment on desktop (right-aligned) and mobile (left-aligned).
- **Server List**: Fixed bug where server list in modals would be empty after status updates.
- **Search Autofill**: Implemented fix to prevent browser autofill on the search input.

# Eve - Xui Manager v1.0.0

## 🎉 First Official Release

### Major Features
- **Multi-Server Management**: Support for unlimited X-UI panels (Sanaei 3X-UI & Alireza X-UI)
- **Enterprise Security**: Rate limiting, secure cookies, password hashing, failed login logging
- **Sub Port Configuration**: Custom subscription port per server to avoid conflicts
- **QR Code Management**: Three QR codes per client (Subscription, JSON, Direct)
- **Global Client Search**: Search clients across all servers in real-time
- **Responsive Dashboard**: Professional UI with mobile support
- **Admin Management**: Superadmin can manage other administrators
- **Traffic Tracking**: Real-time upload/download statistics
- **Client Actions**: Enable/Disable, Reset Traffic, Renew with expiry options

### Security Features
- ✅ Rate limiting (5 login attempts per minute)
- ✅ Secure session management with HTTPONLY & SAMESITE flags
- ✅ PBKDF2 password hashing with salt
- ✅ Failed login attempt logging
- ✅ Environment-based configuration
- ✅ Input validation and sanitization

### Tech Stack
- Backend: Python 3.11 with Flask
- Database: PostgreSQL
- Frontend: HTML5, CSS3, Vanilla JavaScript
- Security: Werkzeug, Flask-Limiter

### Default Credentials
- **Username**: `admin`
- **Password**: From `INITIAL_ADMIN_PASSWORD` env var (default: `admin`)
- ⚠️ Change password after first login!

### Database Schema
- **Admins Table**: User management with secure password storage
- **Servers Table**: X-UI panel configurations with custom paths and ports
- **Sub Port Field**: New optional integer column for custom subscription ports

### Environment Variables Required
```
DATABASE_URL=postgresql://user:password@host/dbname
SESSION_SECRET=your_secret_key_here
INITIAL_ADMIN_PASSWORD=your_initial_password
```

### Known Limitations
- Rate limiting uses in-memory storage (suitable for single-server deployments)
- Session management is non-persistent across server restarts

### Installation & Setup
1. Clone the repository
2. Install dependencies: `pip install -r pyproject.toml`
3. Set environment variables
4. Run: `python app.py`
5. Access at: `http://localhost:5000`

### Support
For issues and feature requests, please open an issue on GitHub.

---
**Release Date**: December 1, 2025
**Status**: Stable
