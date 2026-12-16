# GENESIS MED Design System

## 0. Research Log

- Embedded references: IBM, Vercel and Linear shortlisted. Selected operational `taste-skill` with IBM: dense evidence tables, flat tonal surfaces, square controls, blue primary action and an eight-pixel layout rhythm suit research review.
- Lazyweb: attempted anonymous-token recipe; HTTP 400, zero screens viewed. No product-screen findings claimed.
- StyleGallery: read `CATALOG.md` and `patterns/split-sidebar/supporting-pane.md` from changeroa/StyleGallery. Adopt primary task plus supplemental context, intrinsic sizing and document scrolling.
- Imagen drafts: unavailable in this harness; no image-generation tool. No generated visual target.
- Context7: quota exhausted by dispatch; no retry. Chosen libraries will be checked against installed declarations/source.

## 1. Atmosphere & Identity

A quiet research workbench. The question and current scientific conclusion lead; provenance stays close enough to inspect. The signature is a continuous numbered workflow beside a flat, readable evidence document. No decorative statistics, illustrations, gradients or branded third-party assets.

## 2. Color

| Role / CSS token       | Light   | Dark    |
| ---------------------- | ------- | ------- |
| `--cds-background`     | #ffffff | #161616 |
| `--cds-layer`          | #f4f4f4 | #262626 |
| `--cds-hover`          | #e8e8e8 | #393939 |
| `--cds-text-primary`   | #161616 | #f4f4f4 |
| `--cds-text-secondary` | #525252 | #c6c6c6 |
| `--cds-border`         | #8d8d8d | #8d8d8d |
| `--cds-rule`           | #e0e0e0 | #525252 |
| `--cds-link`           | #0043ce | #a6c8ff |
| `--cds-selected`       | #edf5ff | #002d9c |
| `--cds-button-primary` | #0f62fe | #0f62fe |
| `--cds-button-hover`   | #0043ce | #0043ce |
| `--cds-button-active`  | #002d9c | #002d9c |
| `--cds-on-primary`     | #ffffff | #ffffff |
| `--cds-focus`          | #0f62fe | #a6c8ff |
| `--cds-success`        | #0e6027 | #a7f0ba |
| `--cds-error`          | #a2191f | #ffb3b8 |
| `--cds-warning`        | #684e00 | #f1c21b |

Color never carries a status alone. Plots use text labels and selection outlines. Neutral rules separate rows; no colored side stripes. Light/dark follow the system; explicit Light, Dark and System settings are available.

## 3. Typography

Self-hosted IBM Plex Sans, then Arial/sans-serif. Weights 300, 400 and 600. No technical-costume monospace. Tabular numerals for aligned data.

| Role / token                     | Size              | Weight | Line height |
| -------------------------------- | ----------------- | ------ | ----------- |
| Page title / `--type-title`      | 40px (32px phone) | 300    | 1.2         |
| Section / `--type-section`       | 28px              | 400    | 1.3         |
| Subsection / `--type-subsection` | 22px              | 600    | 1.4         |
| Body / `--type-body`             | 16px (17px phone) | 400    | 1.5         |
| Secondary / `--type-small`       | 14px (15px phone) | 400    | 1.5         |

Heading tracking is zero. Long prose maxes at 72ch. Identifiers/hashes wrap anywhere; Korean uses keep-all plus overflow wrapping.

## 4. Spacing & Layout

Tokens: `--space-1:4px`, `--space-2:8px`, `--space-3:12px`, `--space-4:16px`, `--space-6:24px`, `--space-8:32px`, `--space-12:48px`, `--space-16:64px`. Control height `--control:48px`; content width `--content:1584px`; supporting pane `--sidebar:256px`; square radius `--radius:0px`.

Layout: supporting-pane (https://raw.githubusercontent.com/changeroa/StyleGallery/main/patterns/split-sidebar/supporting-pane.md); primary research document plus workflow/context pane; document owns vertical scrolling; data tables alone may scroll horizontally; supporting pane is not an independent scroller; below 1056px context reflows above the primary document; below 672px controls form one column. No fixed-height clipped panels, nested vertical scroll, viewport-height traps or content hidden behind sticky chrome.

The masthead is static. Desktop outer margins 32px, phone 16px. Sections have 48px above and 24px below headings; related controls use 12px and distinct groups at least 24px. Charts use intrinsic viewBox sizing and readable table alternatives.

## 5. Components & Screen Briefs

Reusable anatomy follows native semantic controls and the shadcn/ui Button, Alert, Table, Checkbox, Tabs and Input structures, restyled with IBM tokens. No component-library runtime is necessary for those native structures.

- **Button:** native button/link; primary/secondary/quiet; 48px minimum; fixed min-width through loading/disabled; hover surface, pressed surface, 2px focus-visible outline, legible disabled ink. Loading label stays in the same box. No glyph-only controls.
- **Field:** visible label, input/select/textarea, helper/error; neutral bottom rule; invalid text and `aria-invalid`; caret/focus/selection themed; no placeholder-only labels.
- **Notice:** semantic status or alert with heading, cause and next action; tonal layer; no side stripe; unknown, failure, waiting and scientific outcomes distinct.
- **Workflow:** ordered list of all nine backend phases; durable completed/current/remaining text; status and reason separate from phase. No simulated progress.
- **DataTable:** caption, scoped headers, numeric alignment, max ten candidates; horizontal overflow is labeled/focusable where necessary. No values synthesized for absent fields.
- **EvidenceGraph:** actual tool/evidence/claim nodes, actual produced/grounds edges, native node buttons, selected-node detail; keyboard and single-pointer alternative to every selection. No drag-only interaction.
- **Plot:** accessible SVG of actual output values plus keyboard-selectable gene list; selected gene detail and confidence interval in the table. Missing plot data has a named reason.

| Screen   | Primary action               | Priorities 1, 2, 3                                           | Required content                                                                                                                              |
| -------- | ---------------------------- | ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------- |
| Research | Review frozen plan           | question/cohort; synthetic-only disclaimer; source/provider  | question, approved dev cohort selector, synthetic acknowledgement, LIVE versus REPLAY, actual provider, replay catalogue                      |
| Plan     | Authorize calculation        | frozen plan; constraints and hashes; human acknowledgement   | every returned plan field, contrast, thresholds, candidate rule, gene set, scope/plan hash, single-use allocation and explicit consent        |
| Run      | Reconnect when interrupted   | durable phase/status; halt reason/evidence; provenance       | all nine phases, waiting/rejected/halted/failed/cancelled, NEMESIS and Tag-a-Human evidence, event/polling condition                          |
| Results  | Download reproducibility ZIP | scientific conclusion; candidates/volcano; pathways/evidence | S/E/B/R/P, CI, discovery/replication, adequacy/missing reasons, GSEA, interactive evidence graph, immutable release decision/hash, actual ZIP |
| Replay   | Open selected evidence       | immutable source; scientific result; release                 | clearly REPLAY, no creation/authorization/calculation, source run/provider/release retained                                                   |

Left out on purpose: decorative metrics, dead navigation, fake notifications, patient/file upload, external model selector without configured support, invented cancel/resume controls, simulated results and optimistic success.

### State table

| State / decider                   | User sees                                               | Next action                                           | Requests                                              | Must not show                            |
| --------------------------------- | ------------------------------------------------------- | ----------------------------------------------------- | ----------------------------------------------------- | ---------------------------------------- |
| Initial                           | research form; replay catalogue loading                 | enter question/acknowledge synthetic data             | GET replays                                           | completed work                           |
| Invalid form                      | adjacent cause                                          | correct input                                         | none                                                  | pending/success                          |
| Creating                          | same form disabled, reviewing request                   | wait; deadline gives reconnect guidance               | one POST runs, no retry                               | execution begun                          |
| Waiting authorization             | full immutable plan and current version                 | review and explicitly authorize                       | reads only                                            | completed authorization                  |
| Authorizing                       | calculation request pending, durable phase              | monitor/reconnect                                     | one version-bound POST authorize                      | duplicate POST or invented percentage    |
| Active                            | actual phase and completed phases                       | monitor or leave and reopen persisted URL             | bounded cursor event reads plus state polling         | simulated phase advance                  |
| Interrupted/unknown               | last known state labeled stale, cause                   | reconnect                                             | explicit durable reads; no automatic scientific write | current/success from stale data          |
| Waiting human / halted / rejected | exact reason, CHALLENGE/human evidence                  | inspect evidence; no invented override                | read evidence/state                                   | automatic resume, scientific pass        |
| Failed/cancelled                  | execution outcome and reason                            | inspect durable evidence                              | reads                                                 | replay fallback                          |
| Completed, pending/denied release | execution complete; release separately pending/denied   | refresh/inspect decision                              | results/evidence/release                              | scientific approval from completion      |
| Released result                   | actual outcome or explicitly unavailable classification | inspect candidates/pathways/evidence; download ZIP    | results/evidence/release/bundle                       | imputed missing values                   |
| Null/no candidates                | backend classification and reason                       | inspect adequacy/evidence                             | reads                                                 | execution failure or invented candidates |
| Inconclusive/replication fail     | backend outcome, adequacy and missing reasons           | inspect evidence                                      | reads                                                 | client reclassification                  |
| Replay                            | REPLAY and immutable source identity                    | inspect/download                                      | GET only                                              | LIVE badge/authorize/create              |
| Persisted/deep link               | PERSISTED; fresh durable state or unknown               | refresh; authorize only genuine initial waiting state | GET state then corresponding reads                    | implied new LIVE calculation             |
| Backend unavailable/exhausted     | actual failure code and next action                     | retry read or return to research                      | reads; new creation only explicit                     | empty catalogue or replay success        |
| Switched/re-entered               | only selected run, form draft preserved                 | use selected target                                   | abort obsolete reads; reject late generations         | previous run reply overwriting selection |
| Bundle pending/failure            | downloading or specific failure                         | retry explicit download                               | one GET bundle                                        | approval from ZIP availability           |

## 6. Motion & Interaction

No decorative animation. Press/hover feedback is immediate; optional opacity transition `--motion:120ms ease-out`; reduced motion keeps opacity only. Pending states announce a concrete operation; no fake percentage or phase timing. Every request has a deadline. Creation/authorization never automatically retry. Returning from an interrupted write first reads durable state. Native details elements provide inspectable long provenance without focus traps.

## 7. Depth & Surface

Tonal-shift strategy: background and layer surfaces, neutral 1px table/section rules. No shadows, blur, gradients or accent borders. Square radius throughout. Native checkboxes retain recognizable geometry with a themed accent and 44px label target.

## 8. Accessibility Constraints & Accepted Debt

WCAG 2.2 AA target: 4.5:1 body contrast, 3:1 large text/control edges; visible unobscured keyboard focus; 48px controls; semantic landmarks, names, status messages and tables; 320px reflow with two-dimensional table exception; no drag-only interaction; no auth puzzle or redundant entry. Supported themes: system/light/dark. No accepted debt. Results remain UNVERIFIED until actual browser and independent visual review evidence exists.

## 9. Ideal State & Gap Ledger

Sources: full IBM design reference, taste/layout/state-flow/craft-floor guidance, actual Task 18 appendix/app/routes, StyleGallery supporting-pane source. Persona: researcher inspecting synthetic evidence; reviewer checking authorization, scientific adequacy and provenance. Journey: formulate -> review -> authorize -> monitor -> inspect -> reproduce. Ideal: every transition truthful, readable and recoverable; reads never consume a slot.

| ID  | Screen / state       | Gap                                                           | Fix                                                         | Proof                                      | Status |
| --- | -------------------- | ------------------------------------------------------------- | ----------------------------------------------------------- | ------------------------------------------ | ------ |
| G1  | Research/plan        | no frontend exists                                            | semantic form and immutable review                          | real browser authorization proof           | open   |
| G2  | Monitor              | interruption can obscure durable state                        | bounded polling and cursor recovery                         | held/failed/re-entry/switch/twice receipts | open   |
| G3  | Results              | generic outputs require explicit interpretation               | typed boundary, no invented absent science                  | API/UI/persisted equality and ZIP          | open   |
| G4  | All views            | responsive/accessibility unproved                             | token system and semantic controls                          | viewport/theme/keyboard/WCAG matrix        | open   |
| G5  | Scientific scenarios | component may omit production replication/GSEA/halt artifacts | render absence honestly and report concrete contract limits | inspected APIs and independent review      | open   |
