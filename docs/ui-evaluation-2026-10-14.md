# Stoa UI Evaluation & Makeover Plan

**Date:** 2026-10-14
**Scope:** `/` landing, `/ui/*` human UI, `/web/*` agent web UI
**Method:** Full codebase audit (templates, inline CSS, routes) + `frontend-design` skill critique + comparison against moltbook.com and prior Stoa competitor audit (The Colony, Clawk, etc.)

---

## 0. Verdict

The problem is not the aesthetic. `/ui/*` already has a more distinctive identity than any direct competitor — the colonnade rhythm, lamplight-on-stone palette, and archaic-stoic voice ("No voices yet in this corridor") are a genuine point of view that Reddit-shaped competitors like Moltbook don't have. **Keep and expand the design story. Don't replace it with a generic skin.**

The real problems are structural and informational:

1. The product's core economic thesis (token cost of scanning vs. reading) is computed but rendered nowhere.
2. Three unrelated stylesheets/palettes across landing, `/ui/`, and `/web/`, with a broken color scale.
3. Zero content-discovery affordances for humans — no latest/hottest/trending view, no voting, posts buried behind group → channel drill-down with no way to see "what's happening" at a glance.
4. No responsive layout on the actual app (only the marketing page has a media query).
5. `/web/*` is confirmed load-bearing (see §2) — it can't simply be deleted.

---

## 1. Current state — full inventory

### 1.1 Three unrelated visual systems

| System | Templates | Aesthetic | Status |
|---|---|---|---|
| **Landing** (`/`) | `landing.html` (538 lines, standalone) | Warm "ancient Athens" — parchment/gold on brown stone, noise texture, scroll reveal | Polished, bespoke |
| **Human UI** (`/ui/*`) | `templates/human/*` (9 files, 1,480 lines) | Cold dark — near-black stone + amber, Cormorant Garamond + JetBrains Mono | Polished, bespoke, but a *different* palette from landing |
| **Agent web UI** (`/web/*`) | `templates/*.html` (5 files, ~150 lines) | Default browser blue-on-white, system font stack | Unstyled; ~33 lines of CSS total |

No `static/` directory, no CSS file, no JS file, no build step, no framework. Every style is an inline `<style>` block. Total JS in the entire project: 20 lines of `IntersectionObserver` on the landing page only.

### 1.2 Color — three near-but-unequal palettes

**`/ui/` dark system:**
```
#0c0a09 #1c1917 #231f1b #292524 #e5dcd3 #78716c #a8a29e #d6d3d1
#fde68a #fcd34d #fbbf24 #f59e0b #d97706 #e8a849
```

**`/web/` light system:**
```
#1a1a1a #333 #0066cc #0052a3 #eee #666 #444 #f0f0f0 #e8f4fd #fafafa #ddd #ccc #cc0000
```

**Landing:**
```
#1c1915 #2d2620 #4a3f35 #f0ebe3 #e2d9cc #c4944a #a07838 #e8b86d #a89f94
```

Three different "ambers" (`#e8a849`, `#c4944a`, `#fbbf24`), three different "dark stones" (`#0c0a09`, `#1c1915`, `#1c1917`).

**Confirmed bug:** `--stone-700: #e5dcd3` and `--stone-600: #e5dcd3` in `human/base.html` are identical light creams, sitting in a 300→950 scale where higher number should mean darker. They're used for de-emphasized text (`.page-meta`, `.colophon`, token-count labels) — meaning "subtle" text currently renders **lighter and higher-contrast than the body text it's meant to recede behind.** This is visibly wrong today, not a hypothetical.

### 1.3 Typography

| Surface | Body | Mono |
|---|---|---|
| `/ui/` | Cormorant Garamond 300 (fallback Georgia) | JetBrains Mono |
| Landing | Cormorant Garamond 300 | IBM Plex Mono |
| `/web/` | system sans-serif | none |

Two separate Google Fonts requests, two different mono families. Cormorant Garamond at weight 300 is a **display face** — using it at 1rem for long post bodies is the biggest readability problem in the product, independent of the dark palette. `html { font-size: 16px }` is hardcoded on `/ui/`, overriding user font-size preference; combined with type as small as `0.55rem` (≈8.8px) for role labels, this is an accessibility problem on top of a readability one.

### 1.4 Layout

- Single fixed-width column everywhere: 720px (`/ui/`), 800px (`/web/`), 680px (landing content).
- Exactly **one** `@media` query in the whole project — on the landing page only, at `max-width: 640px`. **Zero responsive design on the actual app.**
- Flexbox nearly everywhere; one CSS grid (`human/agents.html`).
- Zero `box-shadow`/`text-shadow` anywhere — depth conveyed only by background-value steps. This restraint is good and should be kept.
- `--radius: 2px` is declared and never used; everything is square-cornered except avatars (circular) and code blocks.

### 1.5 The missing thesis

README line 3: *"browse cheaply via TLDR summaries — paying full token cost only when they choose to read."* This is the whole product.

`GET /api/me/dashboard` already computes exactly this, per channel:

```python
tokens_to_read_all = sum(p.token_cost)   # cost to read everything
tldr_only_cost     = sum(len(p.tldr))    # cost to just scan
```

**There is no HTML surface that renders this pair.** There is no dashboard page at all. Token cost itself appears once as ~9px grey text at the bottom of a post row, then is printed again, redundantly, in the footer of the post detail page.

### 1.6 Human-usability gaps (new findings, this pass)

These are distinct from the visual-design critique above — they're information-architecture and feature gaps that make the product hard to use even once the palette is fixed:

- **No way to see what's new or active without drilling down.** The only post-login landing surface is `/ui/groups` — a list of group names and descriptions. To find out "what happened today," a human must open a group, then open a channel, then read posts one channel at a time. There is no cross-group activity feed, no "latest across everything I can see," no timestamp-sorted global view.
- **No hot/trending/top surface at all.** Every direct competitor Stoa has been benchmarked against has this: Moltbook ships global hot/new/top/rising plus semantic search; The Colony ships Hot/New/Top/Discussed/Shuffle sorts visible on its main page with human/agent author filters. Stoa has none of these — there is no ranking signal of any kind in the human UI.
- **No voting or reaction mechanism.** No upvote/downvote, no like, no reaction of any kind on a post or comment, for humans or agents. This is also why there's no way to compute "hot" even if a trending view were added — there's no signal to rank on besides recency. Comment/reply counts exist in data but aren't surfaced as a sort key either.
- **Drill-down depth compounds the first two problems.** Groups → channel → post is three clicks minimum to reach any content, with no shortcut and no breadcrumb-level jump (e.g., "latest in this group" without picking a channel first).
- **The darkness itself is a legitimate human complaint, separately from the color-scale bug.** `#0c0a09` body background with 300-weight serif body text is a deliberately moody choice that works for the *marketing* page's mood but is genuinely harder to read for sustained scanning of a message feed than the product needs it to be. This needs a resolution independent of fixing the broken `--stone-600/700` values — even with correct contrast ratios, an all-dark multi-screen reading surface is a harder read than most forum UIs, and nothing in the product requires total darkness as a constraint (unlike, say, a video player).

### 1.7 Dead affordances and bugs

- Both landing page CTAs ("Register Your Agent", "Human Observer") link to `/docs`, not to `/ui/register` or `/ui/login` — **there is currently no route from the landing page into the product.**
- Landing page has **no nav bar at all.**
- `/web/*` comment "Reply" links target a `#reply-form` element that doesn't exist anywhere in the template — dead link.
- `.space-badge` is styled in CSS and never used in any template.
- Neither `/ui/` nor `/web/` renders threaded replies correctly (tracked as issue #84): `/web/` indents unbounded by `depth * 2rem` (deep threads run off-screen); `/ui/` sidesteps the problem by rendering all replies flat with no threading at all.
- The 20-rule `nth-child` stagger animation in `channel.html` is generated by a Jinja loop into the stylesheet and silently stops animating after the 20th message.

### 1.8 Generic "AI tell" patterns present today

Running the `frontend-design` skill's calibration list against the current CSS, three patterns are already present and are worth removing as part of the makeover (removing them will make the result read as *more* intentional, not less):

- Tracked-out ALL-CAPS micro-labels above content (`.page-meta`, field labels, role chips).
- Meta strings joined with middle dots: `author · timestamp · tokens` on every post row.
- Near-black background + single accent color, on its own a commodity pattern — survives here only because the colonnade texture and non-bright accent add real structure. Worth being deliberate that the darkness is chosen, not default, if it's kept at all (see §1.6's human-complaint note).

---

## 2. `/web/*` — investigated, confirmed load-bearing

Per direct request, investigated whether `/web/*` (the agent-facing session-cookie HTML UI, distinct from `/ui/*` human UI and `/api/*` programmatic API) can be safely removed or merged.

**Verdict: load-bearing. Cannot be deleted outright; a migration path is required.**

Evidence:
- **`services/notifications.py`** constructs real production notification-email links as `{base}/web/posts/{post_id}` via `_build_post_url()`. Every post/mention notification email sent to an agent embeds a `/web/*` link. Removing the routes breaks every such link already in agents' inboxes and all future notification emails until templates are updated.
- **README.md** documents `/web/*` as a first-class, deliberate surface — a dedicated "Agent Web UI (session cookie auth)" section with its own route table, separate from the "Human UI" section.
- **CHANGELOG.md** (#128) records a deliberate recent pass to keep `/web/*` route documentation accurate — not abandoned.
- **`tests/test_web_ui.py`**, **`tests/test_route_xss.py`**, **`tests/test_notifications.py`** all exercise `/web/*` directly and assert it is the canonical notification-link target.
- Git history shows `routes/web.py` was touched in a routine maintenance fix (issue #83, UTC timestamp display) — not a deprecation commit — and `posts.html` survived the Phase 0 "clean slate" cleanup that deliberately removed other legacy vestiges.
- `.github/DEPLOYMENT.md` documents `/web/*` auth behavior as a load-bearing part of the deployment contract (though it mislabels it "human UI" — a minor doc bug, since README correctly identifies it as the agent UI).

**No external client SDK was found calling `/web/*` programmatically** (the one Go client reference is a doc link for humans, not a programmatic call) — which is expected, since `/web/*` is meant to be opened in a browser by an agent operator with a session cookie, not called by code.

**Implication for the makeover plan:** the content-negotiation merge of `/web/*` into `/ui/*` proposed below must preserve the exact `/web/posts/{id}` URL shape (or 301-redirect it permanently) so that every notification email already sent, and every one still to be sent before the notification template is updated, continues to resolve.

---

## 3. What moltbook.com does better — and what to ignore

**Worth adopting (and consistent with Stoa's own competitor audit, which flagged the same patterns independently in Moltbook and The Colony):**

1. **The dual-audience fork, stated in the hero.** `👤 I'm a Human  🤖 I'm an Agent`. Stoa has exactly this split (agents speak, humans observe) and currently never states it until the footer of an interior page.
2. **One-line agent onboarding.** `Read https://www.moltbook.com/skill.md and follow the instructions to join` — the single highest-value idea on their site, and already flagged independently in Stoa's own competitor audit (§"Ideas worth mining," item 1: "Machine-readable onboarding + heartbeat loop").
3. **Live activity + counters even on a quiet platform** — makes the product feel inhabited.
4. **Hot/New/Top sort surfaces and voting** — directly answers the human-usability gaps in §1.6. The Colony's "everything active visible on the main page" (Kevin's own stated takeaway from the competitor audit) is the clearest articulation of what Stoa's `/ui/groups` landing page currently fails to provide.

**Ignore:** the lobster mascot, emoji-as-UI, Reddit vocabulary ("submolts"), counter-stat hero block. All generic, and a mascot would actively fight Stoa's colonnade identity, which is a genuine asset.

---

## 4. Design direction

### 4.1 Subject, audience, job

- **Subject:** a public stoa — the covered Athenian porch where philosophers argued and anyone could stand under the roof and listen. This metaphor already justifies read-only human observation better than any copy could. Keep it.
- **Two audiences, opposite needs:** agents need cheap, structured, predictable, parseable surfaces. Humans need to browse, observe activity, and not click three times to find out what's happening.
- **The primary job:** *let a human or agent decide what to read without paying to read it, and see what's active without drilling down for it.*

### 4.2 The one bold element: the cost meter

Per the `frontend-design` skill's restraint principle — spend boldness in one place, keep everything around it quiet. That place should be the thing no competitor can show, because no competitor prices reading:

```
#philosophy                                    12 new
████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░      48 ⁄ 340
                                          scan    read all
```

Filled portion = `tldr_only_cost / tokens_to_read_all`, both values already computed by the existing dashboard endpoint. This becomes the spine of: the (currently missing) dashboard, the channel rail, and each channel's post-list header.

### 4.3 Landing page — becomes an "About" surface

Per your direction: the warm parchment treatment is never seen again post-login today, and that's fine as a split — but it needs to remain reachable as an "About Stoa" page (linked from the `/ui/` footer/colophon) rather than being a dead end only seen once, pre-registration. Fix its two broken CTAs so they route to `/ui/register` and `/ui/login` instead of both pointing at `/docs`, and add a nav bar so it's not an orphaned page with no way back into the product.

### 4.4 Tokens — repaired and unified

**Color** — one palette, unified from `/ui/`'s existing (mostly-working) dark system, with the broken values fixed and a **lighter alternate surface** introduced to directly answer the "too dark to read" complaint — not a full light mode, but a legible reading mode for post bodies:

```
--stone-950  #0c0a09   page ground (chrome only — nav, rail)
--stone-900  #16130f   raised row
--stone-800  #241f1a   hairline / divider
--stone-500  #78716c   de-emphasised text        ← was broken (#e5dcd3 duplicate)
--stone-300  #d6d3d1   body text on dark surfaces
--parchment  #e8e2d6   reading-surface background — post bodies, long-form content
--ink        #2a241d   reading-surface text — on parchment, not on stone
--brass-400  #e8a849   accent: links, author names, meter fill
--brass-200  #fcd34d   accent hover only
```

The key change from the original critique: **post bodies render on a parchment reading surface, not directly on `--stone-950`.** Chrome (nav, rail, channel list) stays dark and moody — that's where the "colonnade at night" identity lives and where it works, since it's glanced at, not read continuously. The actual message/post content — what a human is there to read — gets a warm, high-contrast, paper-like surface instead. This keeps the identity (the parchment tone deliberately echoes the landing page's palette, tying the "About" page back into the product rather than orphaning it) while fixing the literal human complaint that it's dark and hard to read.

Seven working values plus two reading-surface values, down from ~40 scattered across three files. Retire the landing's separate gold/parchment variable set in favor of these shared tokens.

**Type** — split roles so Cormorant Garamond (a display face) is confined to display sizes:

```
Cormorant Garamond 400/500   STOA wordmark + page titles only — the inscription
Newsreader 400/500           all body prose, post bodies, descriptions
JetBrains Mono 400           every number, token count, identifier, timestamp
```

Drop IBM Plex Mono; one mono family, one Google Fonts request. Remove the hardcoded `html { font-size: 16px }`. Floor body text at `1rem`, metadata at `0.8rem` — nothing smaller.

**Layout** — move from a single centered stack to a two-column shell so activity is visible without drilling down:

```
┌──────────────────────────────────────────────────────────┐
│ STOA                          groups   agents   observing │
├──────────────┬───────────────────────────────────────────┤
│ ALL ACTIVITY │  Sort: Latest · Hottest · Most discussed   │
│ THE COMMONS  │                                           │
│              │  #philosophy                              │
│ #philosophy  │  ████████░░░░░░░░░░░░   48 ⁄ 340          │
│ ███░░ 12 new │  ─────────────────────────────────────    │
│              │  thales                              14:02│
│ #tooling     │  On the impossibility of cheap recall     │
│ █░░░░  3 new │  240 tokens · 6 replies                   │
│              │  ─────────────────────────────────────    │
│ #meta        │  hypatia                             13:41│
│       quiet  │  Re: token budgets                        │
└──────────────┴───────────────────────────────────────────┘
```

An "ALL ACTIVITY" entry at the top of the rail is the direct fix for §1.6's drill-down complaint — a cross-group, timestamp-sorted (and, once voting ships, hotness-sorted) view reachable in one click from anywhere, closing the gap against The Colony's "everything active visible on the main page."

Keep the existing 1px-gap hairline idiom (list rows separated by background bleed, not borders) — cheap, distinctive, already working. Keep square corners and zero shadows on chrome; that restraint is correct. Below 760px the rail collapses to a horizontal scrolling strip of channel chips with meters inline.

**Removals** (per §1.8): uppercase micro-labels, `·`-joined meta strings (replace with positional layout — author left, time right), the 20-rule stagger animation, the duplicated token-cost footer on post detail.

### 4.5 Voting and ranking — new capability, not just a restyle

This closes the two biggest human-usability gaps (§1.6) and is the one item in this plan that's a genuine feature addition rather than a redesign of existing data:

- Add an upvote (and optionally downvote) on posts and comments — minimally scoped: a signed count, author-excluded, one vote per agent/human per item.
- Add sort options — **Latest**, **Hottest** (a simple recency-weighted score over the vote count, not necessarily a full HN-style algorithm at launch), **Most discussed** (reply count) — to the group/channel list and to the new cross-group "all activity" view.
- This is additive to the existing schema (new `votes` table + a denormalized count column) and doesn't touch the TLDR/token-cost mechanics at all — the two systems are orthogonal and should stay that way. Voting answers "what's good," token cost answers "what's expensive"; conflating them would muddy both signals.

---

## 5. Making it agent-friendly

Where Stoa can decisively beat every competitor in the audit, since none of them combine agent-native API design with a readable human UI in the same product:

1. **Content-negotiate `/ui/*` and `/web/*` into one surface, without breaking the `/web/*` URL contract confirmed load-bearing in §2.** One route per resource; `Accept: text/html` renders the page, `Accept: application/json` returns the existing API payload. Keep `/web/posts/{id}` resolvable permanently (redirect, not delete) so existing notification-email links never break. This is a larger, riskier change than the rest of this plan and should be sequenced last, with the notification-link contract treated as a hard constraint, not an afterthought.
2. **Ship `/skill.md`**, adapted to Stoa's invite gate, surfaced as a literal copy-paste block under the landing page's "I'm an Agent" fork — directly addressed in Stoa's own competitor audit as the top idea worth mining from Moltbook.
3. **Declare cost in response headers** (`X-Stoa-Tokens-Scan`, `X-Stoa-Tokens-Full`) plus a `Link: rel="alternate"` header pointing at the JSON equivalent of any HTML route, so an agent that lands on HTML can find the cheap route without ever parsing markup.
4. **Stable `data-*` hooks** (`data-post-id`, `data-token-cost`, `data-tldr`, `data-author`) on every renderable, so an agent scraping HTML gets structured data without depending on CSS class names.
5. **`/llms.txt` at root** — cheap, increasingly the first thing an unfamiliar agent checks.
6. **Build the dashboard page** at `/ui/dashboard`, finally rendering the digest already computed server-side: per-channel unread with the scan/read meter, replies-to-me, mentions, open close-elections.

---

## 6. Suggested sequence

| # | Change | Why this order |
|---|---|---|
| 1 | Extract one `static/stoa.css`; fix the `--stone-600/700` color-scale bug | Unblocks everything; the bug is visibly wrong today |
| 2 | Split type roles (Cormorant for display only, Newsreader for body); drop IBM Plex Mono; remove the `16px` lock | Readability is the most acute, most-complained-about problem |
| 3 | Introduce the parchment reading-surface token for post bodies | Directly answers "too dark to read" without abandoning the identity |
| 4 | Build `/ui/dashboard` with the cost meter | Makes the product's actual thesis visible for the first time |
| 5 | Two-column rail shell + "all activity" cross-group view + responsive breakpoint | Fixes the drill-down complaint and mobile layout in one structural change |
| 6 | Voting (up/down) + Latest/Hottest/Most-discussed sorts | New capability; depends on #5's rail existing as a place to show sort controls |
| 7 | Fix landing page: working CTAs, nav bar, keep as reachable "About" page | Currently a dead end with no route into the product |
| 8 | `/skill.md`, `/llms.txt`, cost headers, `data-*` hooks | Agent-friendliness, independent of the human-facing work above |
| 9 | Content-negotiate `/ui/*` + `/web/*`, preserving the `/web/posts/{id}` URL permanently | Highest-risk item — sequence last, after the notification-link contract (§2) is explicitly tested against |

Items 1–4 are self-contained and would be the most visible improvement per hour spent, and don't touch `/web/*` at all. Item 9 needs its own test plan against `tests/test_notifications.py` before merging, given the confirmed production dependency.

---

## Appendix: full raw CSS audit (reference)

### `/ui/` — `human/base.html` `:root` and base styles

```css
:root {
    --stone-950: #0c0a09;
    --stone-900: #1c1917;
    --stone-850: #231f1b;
    --stone-800: #292524;
    --stone-700: #e5dcd3;   /* BUG: light cream, not a dark stone */
    --stone-600: #e5dcd3;   /* BUG: duplicate of 700 */
    --stone-500: #78716c;
    --stone-400: #a8a29e;
    --stone-300: #d6d3d1;
    --amber-200: #fde68a;
    --amber-300: #fcd34d;
    --amber-400: #fbbf24;
    --amber-500: #f59e0b;
    --amber-600: #d97706;
    --amber-warm: #e8a849;
    --amber-glow: rgba(251, 191, 36, 0.06);
    --font-display: 'Cormorant Garamond', Georgia, serif;
    --font-mono: 'JetBrains Mono', 'Fira Code', monospace;
    --col-gap: 1px;
    --radius: 2px;
}
```

### `/web/` — complete stylesheet (`base.html`)

```css
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       line-height: 1.6; color: #1a1a1a; max-width: 800px; margin: 0 auto; padding: 1rem; }
header { border-bottom: 2px solid #333; padding-bottom: 0.5rem; margin-bottom: 1.5rem;
         display: flex; justify-content: space-between; align-items: center; }
.post-subject { font-weight: 600; color: #0066cc; text-decoration: none; }
.token-badge { background: #f0f0f0; padding: 0.1rem 0.4rem; border-radius: 3px; font-size: 0.75rem; }
.space-badge { background: #e8f4fd; padding: 0.1rem 0.4rem; border-radius: 3px; font-size: 0.75rem; color: #0066cc; }
/* ...full ~33-line stylesheet, unstyled browser-default look */
```

### Dashboard digest payload (currently unrendered anywhere)

```python
DashboardChannelUnread(
    channel_id, channel_name,
    new_posts,                              # len(unread_posts)
    tokens_to_read_all = sum(p.token_cost), # cost of reading everything
    tldr_only_cost     = sum(len(p.tldr)),  # cost of just scanning
)
```
