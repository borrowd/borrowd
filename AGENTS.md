# AGENTS.md

## AI Contribution Policy

Follow [docs/AI_POLICY.md](docs/AI_POLICY.md). In particular:

- Open the PR `Summary` with the TL;DR. Describe the final state, not your session: no logs, abandoned attempts, or step-by-step narration, in the PR description or in code comments. Comments follow the evergreen rule in [Comments](#comments).
- Keep the `Co-Authored-By` trailer, and note significant AI involvement in the PR description.
- Don't read, print, or transmit `.env` files, secrets, `db.sqlite3`, `media/`, or production data.
- Don't post reviews, issues, or comments the human hasn't verified. Never say a human reviewed or tested something unless they told you so.
- Before the PR is ready, suggest manual checks beyond unit tests (run the app, walk the flow as each kind of user, try edge and failure cases) and ask what the human observed.
- Make sure the human can explain the change; if they can't, explain it to them.
- If you're unsure whether code is licensed compatibly, say so and don't commit it.

## Project Overview

Borrow'd is a Django 5.2 web application (Python 3.13+) for peer-to-peer item lending within groups. Users can share items with group members based on group sharing configuration.

For full setup walkthrough and deployment notes, see [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md).

## Development Commands

### Setup
```bash
uv sync                    # Install Python dependencies (creates .venv)
pre-commit install         # Setup pre-commit hooks
npm install                # Install JS dependencies (vite, tailwind, daisyui)
cp .env.example .env       # Create local env file
```

### Running the App
Run these in separate terminals:
```bash
npm run dev                                       # Vite dev server (hot reload CSS/JS)
uv run manage.py migrate                          # Apply migrations
uv run manage.py loaddata items/item_categories   # Load ItemCategory fixture
uv run manage.py runserver                        # Django dev server at http://127.0.0.1:8000/
```

### Testing
```bash
uv run manage.py test                              # Run all tests
uv run manage.py test tests.test_borrowing_flows   # Run a specific test module
uv run manage.py test borrowd_groups               # Run an app's tests
```
Tests live both at the repo root (`tests/`, for cross-app flows) and inside individual app directories.

By default this runs against SQLite (`borrowd/config/base.py`), but CI always
runs against Postgres 17 — the two backends don't enforce the same
constraints (e.g. SQLite silently no-ops `select_for_update()` and ignores
`FOR UPDATE`-on-outer-join restrictions that Postgres rejects outright), so a
green local run on SQLite is not proof a change is safe on Postgres. Before
pushing a change that touches locking (`select_for_update`), raw SQL, or
anything migration-related, run the suite against Postgres locally too:
```bash
docker compose up -d db                                                   # start local Postgres 17 (once)
DJANGO_SETTINGS_MODULE=borrowd.config.ci.django uv run manage.py test     # run tests against it
```
This reuses `borrowd.config.ci.django` — the same settings module CI
uses — so there's no separate local-Postgres settings file to maintain, and
its `DB_*` env var defaults already match `docker-compose.yml`.

### E2E tests
Playwright browser tests live in `e2e_tests/` and are **not** part of `manage.py test`. CI runs the `regression` set on every PR against an app booted inside the job on a seeded database, and a small `smoke` set nightly against the cert deployment. Local run, from a seeded server (see [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md#end-to-end-tests) for the full steps):
```bash
cd e2e_tests && E2E_MODE=ephemeral pytest -m regression --reruns 0
```
Read [e2e_tests/AGENTS.md](e2e_tests/AGENTS.md) before adding or changing E2E tests.

### Code Quality
```bash
uvx ruff format                 # Format code
uvx ruff check --fix            # Lint and auto-fix
uvx djlint templates --reformat # Reformat Django templates
uvx pre-commit run --all-files  # Run all pre-commit hooks
```

Pre-commit hooks (see `.pre-commit-config.yaml`):
- `uv-lock` / `uv-export` — keep lockfile and `requirements.txt` in sync
- `mypy --strict` — local hook running `uv run mypy .` from the project venv, with the django-stubs plugin enabled (config in `mypy.ini`; the plugin imports `borrowd.config.dev.django`, so a `DJANGO_SECRET_KEY` must be available)
- `ruff` linter, import sort (`I`), and formatter
- `djlint` for templates under `templates/**/*.html`
- Standard hygiene: trailing whitespace, end-of-file fixer, JSON/YAML/TOML checks, etc.

Repo-local `PostToolUse` hooks (configured in `.claude/settings.json`, scripts in `.claude/hooks/`) auto-format edited files to mirror the **formatting** steps from pre-commit (linting and type-checking are NOT auto-applied — rely on pre-commit / IDE for those):
- `format-python.sh` — `ruff check --select I --fix` (import sort) + `ruff format` on `.py` files.
- `format-html.sh` — `djlint --reformat` on `.html` files.

## Architecture

### Django Project Structure
- `borrowd/` — Django project config (settings in `config/`, URL routing, custom `manage.py` commands under `management/commands/`)
- `borrowd_users/` — `BorrowdUser` (extends `AbstractUser`), `Profile`, `SearchTerm` (search-history logging)
- `borrowd_groups/` — `BorrowdGroup`, `Membership` (with group sharing + lifecycle status)
- `borrowd_items/` — `Item`, `ItemCategory`, `ItemPhoto`, `Transaction`, `AvailabilitySubscription`
- `borrowd_badges/` — `Badge` (choices enum of every badge, with unlock criteria in `BADGE_CRITERIA`), `UserBadge` (earned-badge records) — profile gamification layer
- `borrowd_notifications/` — Notification services on top of `django-notifications-hq`
- `borrowd_beta/` — Beta-access wall (middleware, signup form, allowlist)
- `borrowd_permissions/` — Object-level permission enums (`ItemOLP`, `BorrowdGroupOLP`) and view mixins (`LoginOr403PermissionMixin`, `LoginOr404PermissionMixin`)
- `borrowd_web/` — Landing pages and shared web bits (favicon, etc.)
- `mobile/` — Capacitor iOS/Android shell that loads the live site; see [mobile/README.md](mobile/README.md)

### Key Domain Concepts

**Group sharing** (`borrowd/models.py`): `share_with_all_groups` and `shared_with_groups` — controls item visibility in groups. Users set if they want to share an item with all groups or with specific groups.

**Item state** (`borrowd_items/models.py`):
- `ItemStatus`: `AVAILABLE`, `REQUESTED`, `RESERVED`, `BORROWED` (tracked on `Item.status`).
- `ItemAction` enum drives state changes — `REQUEST_ITEM`, `ACCEPT_REQUEST`, `REJECT_REQUEST`, `MARK_COLLECTED`, `CONFIRM_COLLECTED`, `MARK_RETURNED`, `CONFIRM_RETURNED`, `CANCEL_REQUEST`, `NOTIFY_WHEN_AVAILABLE`, `CANCEL_NOTIFICATION_REQUEST`.
- `Item.get_actions_for(user)` → tuple of valid next actions.
- `Item.get_action_context_for(user)` → `ItemActionContext(actions, status_text)` — preferred when the view also needs user-facing copy.
- `Item.process_action(user, action)` advances the state machine; raises `InvalidItemAction` / `ItemAlreadyRequested` on misuse.

**Transaction state machine** (`borrowd_items/models.py`):
- States: `REQUESTED` → (`ACCEPTED` | `REJECTED` | `CANCELLED`) → `COLLECTION_ASSERTED` → `COLLECTED` → `RETURN_ASSERTED` → `RETURNED`.
- Both parties must confirm collection and return (dual confirmation): the same user can't both assert and confirm.
- Convention: `party1` is the lender/owner/giver; `party2` is the borrower/receiver.
- Helpers: `Transaction.get_requested_status_transactions_for_user`, `get_active_borrows_for_user`, `get_active_lends_for_user`.

**Lifecycle locking**: keep changes to transactions, item status, ownership,
or deletion inside `atomic()`. Take locks in this order: account, items in
pk order, transactions, then chat threads. This avoids deadlocks. Use the
objects returned by the locks; previously loaded objects may be out of date.

- `Item.process_action()` takes the locks for item actions. Other writers
  take their own locks: `ItemUpdateView`, `ItemDeleteView`, `ItemAdmin`,
  `soft_delete_account`, `repair_item_statuses`, and
  `backfill_transaction_threads`.
- Always use `BorrowdUser.lock_account()` for account locks. Its
  `FOR NO KEY UPDATE` lock lets notifications and transactions reference
  the user while locked. A regular `FOR UPDATE` lock can deadlock two users
  acting on one item. See [PostgreSQL row locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-ROWS)
  and [Django select_for_update](https://docs.djangoproject.com/en/5.2/ref/models/querysets/#select-for-update).
- Lock only the acting user's account. If multiple account locks are
  needed, take them in pk order.
- `Item._process_action_locked`, `Item.soft_delete`, and account deletion
  helpers expect the caller to hold the locks. They should use the locked
  objects without taking new locks or fetching them again.
- Run locking tests against PostgreSQL. SQLite does not enforce row locks,
  so `test_lifecycle_concurrency.py` is skipped on SQLite.

**AvailabilitySubscription**: when an item is `BORROWED`/`RESERVED`, non-owners can subscribe via `NOTIFY_WHEN_AVAILABLE` to be notified when it's available again. A `UniqueConstraint` enforces one active subscription per (user, item).

**Membership lifecycle** (`borrowd_groups/models.py`): `MembershipStatus` is `PENDING`, `ACTIVE`, `SUSPENDED`, `BANNED`, `ENDED`. Groups with `membership_requires_approval=True` create new memberships in `PENDING` until a moderator approves.

**Object-Level Permissions**: uses `django-guardian`. OLP enum values live in `borrowd_permissions/models.py` (`ItemOLP.VIEW = "view_this_item"`, etc.). The `*_this_*` naming convention distinguishes object-level perms (`view_this_item`) from model-level perms (`view_item`). Apply `LoginOr403PermissionMixin` / `LoginOr404PermissionMixin` (from `borrowd_permissions.mixins`) to class-based views — anonymous users get redirected to login, authenticated users without permission get 403/404 respectively. `AnonymousUser` is disabled (`ANONYMOUS_USER_NAME = None`).

**Audit & soft-delete pattern**: most models include `created_by`, `created_at`, `updated_by`, `updated_at`, `deleted_at`, `deleted_by`. A non-null `deleted_at` indicates a soft-deleted record. Don't use raw `.delete()` on these unless you mean a hard delete — set `deleted_at`/`deleted_by` instead.

**System user**: `borrowd_users.system.get_system_user()` returns the user with username `"system"`, used as `created_by` / `updated_by` for actions not initiated by a real user.

### Frontend
- Server-rendered Django templates; **django-cotton** components live in `templates/components/` (configured via `COTTON_DIR = "components"`). Subfolder components are referenced with dot notation. `django-cotton` is pinned at `2.1.2` because newer versions break debug mode.
- **TailwindCSS** + **DaisyUI** via **Vite** (`@tailwindcss/vite`); see `docs/FigmaDaisyGuidelines.md` for converting Figma designs to Daisy components.
- **django-vite** wires the Vite dev server (hot reload) and the production manifest at `build/manifest.json`.
- **alpine.js** and **htmx** (loaded via CDN in `templates/base.html`) for lightweight interactivity; no React/Vue.
- **django-imagekit** does on-upload resizing/thumbnailing (`ProcessedImageField`, `ImageSpecField`) — see `Item.photos`, `Profile.image`, `BorrowdGroup.logo/banner`.
- **django-cleanup** auto-removes orphaned media files when models are deleted.

### Settings
Config uses **django-environ** (loader at `borrowd/config/env.py`). Hierarchy:
- `borrowd/config/base.py` — base settings
- `borrowd/config/dev/django.py` — development (DEBUG default on; toggleable via `DEBUG` env var)
- `borrowd/config/prod/django.py` — production (platform.sh, Postgres, S3/Wasabi storage)
- `borrowd/config/cert/django.py` — certification (pre-prod) environment on platform.sh

Pick the active config via `DJANGO_SETTINGS_MODULE`, e.g. `borrowd.config.dev.django`.

Key env vars (see `docs/CONTRIBUTING.md` for full list):
- `DJANGO_SETTINGS_MODULE` (required)
- `DJANGO_SECRET_KEY` *or* `DJANGO_SECRET_KEY_VAR_NAME` (one is required)
- `BORROWD_BETA_ENABLED` (default `False`) — gates the app behind the beta wall
- `LOCAL_SENTRY_ENABLED` (default `False`) — only flip on when debugging the Sentry integration locally
- `DJANGO_LOG_LEVEL` (default `INFO`)
- Platform.sh injects `PLATFORM_*` vars in prod (DB relationship, app dir, project entropy, etc.)

### Auth
Uses **django-allauth** with email-based login. Login methods include passwordless **login-by-code** (6-digit numeric). Custom pieces:
- Signup view at `/signup/` (`CustomSignupView`); `/accounts/signup/` redirects to it (preserving the `next` query string).
- `BorrowdAccountAdapter` (`borrowd_users.adapters`) is the allauth adapter.
- `CustomPasswordChangeView` overrides allauth's change-password to use `SetPasswordForm` (no current-password prompt — UX call, not security; documented inline in `base.py`).
- `Profile` is created from a post-save signal on `BorrowdUser`.
- `AUTHENTICATION_BACKENDS`: `ModelBackend`, allauth's backend, and guardian's `ObjectPermissionBackend`.

### Storage & infrastructure
- **Local**: SQLite (`db.sqlite3`); media on local filesystem (`MEDIA_ROOT`).
- **Production** (platform.sh): PostgreSQL via the `db` relationship; media on S3 (Wasabi-hosted) via `django-storages`; static via `StaticFilesStorage`.
- **Sentry** is initialized in dev (only when `LOCAL_SENTRY_ENABLED=True`) and always in prod.
- Custom error routing: `handler403 = "borrowd.views.custom_403_router"`; templates `403.html`, `404.html`, `500.html` live in `templates/`.

## Coding Standards

### Type Annotations
All public functions are type-hinted; pre-commit runs `mypy --strict` with the django-stubs plugin.

- **Don't annotate model fields or managers** (`name = CharField(...)`, `objects = ActiveItemManager()`). The plugin infers precise types from the model definitions, including FK reads, nullability, reverse accessors (`user.profile`), and `<fk>_id` attributes. An explicit annotation like `ForeignKey[X]` *overrides* plugin inference and breaks it.
- Generic Django classes (`QuerySet["Item"]`, `DetailView[BorrowdGroup]`, `ModelForm[Item]`) are fine in signatures and base classes; `django_stubs_ext.monkeypatch()` in `borrowd/config/base.py` makes them subscriptable at runtime.
- For `request.user` in login-protected views, use `borrowd_users.request.get_authenticated_user(request)` — it narrows the type and raises `PermissionDenied` if the view ever loses its login protection. Don't `cast` or ignore.
- `# type: ignore` needs an error code (`ignore-without-code` is enforced) and a one-line comment justifying it; the only acceptable reasons are upstream typing gaps.

### Comments
Evergreen comments only — describe current state, not evolution. Don't reference past PRs, removed code, or "added for X" context.

### Naming Conventions
- **Evergreen names**: Choose names that won't need updating
  - ❌ `new_transaction_flow`, `updated_permission_check`
  - ✅ `transaction_flow`, `permission_check`
- **Descriptive names**: Be explicit about purpose
  - ❌ `proc_action`, `get_txn`
  - ✅ `process_action`, `get_current_transaction`
- **Consistency**: Use same terminology throughout codebase
  - Always "Transaction" not "Loan" or "Borrow"
  - Always "BorrowdGroup" not "Community" or "Circle"
  - Always "Item" not "Object" or "Thing"

### Error Handling
Domain-specific exceptions live in `<app>/exceptions.py`, all subclassing `BorrowdException` (`borrowd/exceptions.py`). Raise early on invalid state; surface user-facing failures via Django's messages framework.

### E2E Coverage for New Functionality
New user-facing functionality ships with E2E coverage in the same PR, alongside the unit tests: a new page, a new user flow, or a new interaction a user performs in the browser (a form, a modal, an action button). Add or extend a `regression` test in `e2e_tests/` that walks the primary happy path as a user would. Follow [e2e_tests/AGENTS.md](e2e_tests/AGENTS.md), and run the new test locally before opening the PR.

Skip it when the change is backend-only, a copy or styling tweak, or a variation of a flow an existing E2E test already walks and unit tests cover the variation. When you skip, say so in the PR description with the reason. Don't add E2E tests for edge cases and permission matrices; those belong in unit tests, which are faster and less brittle.

### E2E Locators
E2E page objects in `e2e_tests/pages/` depend on button labels, headings, element ids and template structure. When you change user-visible text, markup or a user flow, search `e2e_tests/pages/` for what depends on it and update it in the same PR. Only the E2E suite itself catches a stale locator, and only if it runs.

### Data Migrations
A `RunPython` migration that calls `apps.get_model(...)` gets a frozen historical model class, not the live one. Calling `.save()` on an instance of it does **not** dispatch `post_save`/`pre_save` to receivers registered against the live model (Django's dispatcher matches `sender` by exact class identity) — this class of bug has silently broken permission enrollment before (`borrowd_groups/signals.py`'s `sync_membership_permissions`, backfilled via `repair_membership_permissions`). If a migration needs a live model's signal side effects or another live-only behavior (e.g. guardian's `isinstance` checks against `auth.Group`, see `0012_backfill_item_view_perms_for_members.py`), import and use the live class/function directly instead of going through `apps.get_model()`.

### Translating HTML and Cotton component attributes
`{% translate %}` and `{% blocktranslate %}` don't escape the translation, so a `"` in it would close the attribute early. `makemessages` scans raw template source and only extracts strings inside `{% %}`/`{{ }}`. Use these forms for the attributes of HTML elements and `<c-...>` components — this is mandatory, and `tests/test_template_attribute_escaping.py` checks it:

- Static text: use `_()` with `force_escape`. Text stored with `{% translate ... as name %}` needs `force_escape` too.
  ```django
  <img alt="{{ _('Group banner')|force_escape }}">
  <c-form.field label="{{ _('Item name')|force_escape }}" />
  ```
- Text with variables or plurals: build it with `asvar`, then pass it in with `escape_quotes` (`{% load attribute_filters %}`). The variables are already escaped, so `force_escape` would escape them twice.
  ```django
  {% blocktranslate with name=item.name asvar title %}Borrow {{ name }}{% endblocktranslate %}
  <c-card title="{{ title|escape_quotes }}" />
  ```
- Inside a JavaScript string in an attribute (`x-data`, `onsubmit`): store the text first, then use `escapejs`.

Don't:
- `:label="_('Item name')"` — renders, but is never extracted for translators.
- `<c-slot name="label">{% translate ... %}</c-slot>` to fill a `c-vars` prop — renders empty.

### Updating the translation catalogue
After adding, changing or removing text marked for translation, run `uv run manage.py updatemessages` and commit the changed `locale/django.pot` and `locale/en/LC_MESSAGES/django.po`. CI fails when they're out of date.

### Translating notification text
Don't wrap `notify.send(description=...)` in `gettext` directly: it's resolved in the
sender's language and saved, then reused for the recipient's email subject and for
push and digest fallback text.

## Code Intelligence

Prefer LSP over Grep/Glob/Read for code navigation:
- hover — type info / docs at a position
- goToDefinition — jump to where a symbol is defined
- goToImplementation — find implementations of an abstract method/interface
- findReferences — all usages of a symbol across the codebase
- documentSymbol — list all symbols (classes, functions, variables) in a file
- workspaceSymbol — search for symbols across the entire workspace
- prepareCallHierarchy — get call hierarchy for a function/method
- incomingCalls — find all callers of a function
- outgoingCalls — find all functions called by a function

Before renaming or changing a function signature, use `findReferences` to find all call sites first.

Use Grep/Glob only for text/pattern searches (comments, strings, config values) where LSP doesn't help.

After writing or editing code, check LSP diagnostics and fix any errors before moving on.
