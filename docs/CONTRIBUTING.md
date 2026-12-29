# Contributing

AI helps us move faster, and it carries real environmental and social costs.
If you use AI tools, please read our [AI policy](AI_POLICY.md) before opening a
pull request. It explains how we balance the two.

## Dev env setup

This project uses:

* [`uv`](https://docs.astral.sh/uv/)
* [`pre-commit`](https://pre-commit.com/)
* [`vite`](https://vite.dev/)

**Windows users:**
This project assumes a Unix-like environment. On Windows, use [WSL2 (Ubuntu)](https://learn.microsoft.com/windows/wsl/).

```
# Install WSL (PowerShell as Administrator)
wsl --install

# Launch Ubuntu:
wsl -d Ubuntu # On first launch, create your Unix username and password

cd ~ # Move to your Linux home directory
pwd # ensure you are working inside `/home/<user>` (not `/mnt/c/...`)
```

On a clean Ubuntu install, install required system tools:

```
sudo apt update
sudo apt install -y curl git build-essential
```

### 1. Install `uv`, `npm` and other tools

Recommended: install `npm` via
[`nvm`, Node Version Manager](https://github.com/nvm-sh/nvm?tab=readme-ov-file#installing-and-updating):

```
# Python stuff
curl -LsSf https://astral.sh/uv/install.sh | sh

# Make `uv` available in the current terminal session
source ~/.bashrc

uv tool install ruff
uv tool install pre-commit

# Javascript stuff
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
# Activate nvm by opening a new terminal or sourcing ~/.nvm/nvm.sh; then:
nvm install stable
nvm use stable  # after this, `which npm` should find a working npm version
```

### 2. Clone repo

Assumes you've got
[`ssh` setup with GitHub](https://docs.github.com/en/authentication/connecting-to-github-with-ssh),
which is advisable. Otherwise, use the http link from the repo
instead.

```
git clone git@github.com:borrowd/borrowd.git && cd borrowd/
```

### 3. Install all dependencies

```
# This will automatically create a local Python virtual environment
# at .venv and setup the git pre-commit hook
uv sync

# If `uv sync` fails with an error like: `You're using CPython 3.14 (cp314),
# but psycopg-binary only has wheels for cp313`, pin a supported Python version and retry:
uv python install 3.13
uv python pin 3.13

# This makes it so that the rules defined in .pre-commit-config.yaml
# are automatically executed before a commit can be made. NB you can
# also run them as a standalone command with `uvx pre-commit`.
# Django template formatting is enforced here too; `pre-commit` will
# run `djlint` automatically for `templates/**/*.html`.
pre-commit install

# This installs our frontend ecosystem dependencies: vite, its
# tailwind plugin, etc.
npm install
```

### 4. Create local `.env` file

This project uses [`django-environ`](https://pypi.org/project/django-environ/)
to manage env-var based configurability for the app. It expects the
`.env` file to sit in the root of the repository, above the `borrowd/`
Django project directory and the various sibling Django app dirs
(`borrowd_items/`, etc.)

An example `.env` file is included in the repo at `.env.example`.
As part of your setup, copy this to a file named simply`.env`.

```bash
cp .env.example .env
```

The example file contains default values which are appropriate for
local development, but you can tweak the values in your own `.env`
to your liking.

#### Env vars

* `BORROWD_BETA_ENABLED`

_Required: No_
_Default: False_

Specifies whether or not to enable the "Beta Wall". This is functionality
that requires users to have an enter a code before accessing the application,
above and beyond the normal auth process.

* `DJANGO_SECRET_KEY`

_Required: either this OR the subsequent var_

Long, high-entropy, secret string for Django to use for cryptography
operations.

```
# Generate a Django secret key
uv run python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"

# Copy the printed value and add it to .env
DJANGO_SECRET_KEY=<generated-value-goes-here>
```

* `DJANGO_SECRET_KEY_VAR_NAME`

_Required: either this OR the previous var_

An alternative to `DJANGO_SECRET_KEY`. The _name_ of _another_ env
var in which is specified a long, high-entropy, secret string for
Django to use for cryptography operations.

Either this var _or_ `DJANGO_SECRET_KEY` must be set. If this var is
set, then the value of `DJANGO_SECRET_KEY` will be ignored.

* `DJANGO_SETTINGS_MODULE`

_Required: Yes_
_Default: None_

Module path to the desired django config file to load.

* `LOCAL_SENTRY_ENABLED`

_Required: No_
_Default: False_

Specifies whether or not to enable the sentry integration when running locally.
Must be paired with `DJANGO_SETTINGS_MODULE=borrowd.config.dev.django`. This
should only be turned on when debugging the sentry integration itself.

* `VAPID_PRIVATE_KEY` / `VAPID_PUBLIC_KEY` / `VAPID_ADMIN_EMAIL`

_Required: No_
_Default: "" (push notifications are silently skipped)_

VAPID keypair and contact email used to sign Web Push messages for the
`PUSH` notification channel. Generate a keypair once with:

```
uv run python -c "from py_vapid import Vapid; v=Vapid(); v.generate_keys(); print(v.private_key.decode()); print(v.public_key.decode())"
```

`VAPID_ADMIN_EMAIL` is sent to push vendors as a contact address (via the
`mailto:` VAPID claim) and isn't otherwise validated.

* `FIREBASE_CREDENTIALS_JSON`

_Required: No_
_Default: "" (native app push notifications are skipped)_

Firebase service-account key used to send push notifications to the iOS and
Android apps through Firebase Cloud Messaging, alongside Web Push on the same
`PUSH` channel. Download it from the Firebase console (Project settings >
Service accounts > Generate new private key) and set the whole JSON file as a
single-line string. It's a secret: keep it out of git.

### 5. Running the app

Now all your tooling is installed, you're ready to fire up the
Borrow'd app locally.

There are two parts to this:
1. Run the `vite` dev server, for hot reloading local CSS / JS when
   updated, and
2. Run the Django dev server, for serving the app

You may find it most convenient to run these in two separate shell
sessions.

First, the `vite` part. This command, defined in `package.json`,
simply runs the `vite` server, which you installed as a dependency
with `npm install` back in step 3 above.

```
npm run dev
```

Then, the Python part (in a separate shell).

Note that you don't _need_ to `activate` your Python `venv` to do
this; `uv` provides a useful shorthand to automatically make use
of the local `venv`, using its `run` subcommand:

```
uv run manage.py migrate
uv run manage.py loaddata items/item_categories
uv run manage.py runserver
```

At this point, your local Borrow'd checkout should be running at
http://127.0.0.1:8000/.

We are using [`django-vite`](https://pypi.org/project/django-vite/).
This provides a template tag which, in dev mode, injects the
necessary Javascript to connect to the `vite` server we started with
`npm run dev`; that server is what watches our filesystem for changes
requiring updates to JS or CSS (i.e. Tailwind) files. In prod, JS+CSS
dependencies will have been bundled, so that template tag becomes a
no-op.

#### Optional: Authenticating a new user

You need to sign up as a new user with your email address. You can use the + method to subdivide for more than one user (e.g. `test@example.com` and `test+1@example.com` will be two different users).

Emails which would normally be sent to your email in prod will show up in the console, **including login codes**.

#### Optional: load demo data

Demo data is kept outside the repo. We have a custom management
command, `loadborrowddata`, which ensures that signals are disabled
for the loading process.

Example demo data load command:

```
uv run manage.py loadborrowddata fixtures/demo_data.yaml
```

## End-to-end tests

Playwright browser tests live in `e2e_tests/` and run separately from
`manage.py test`. They have two modes, selected by `E2E_MODE`:

* `ephemeral` (what CI runs on every pull request, `pytest -m regression`):
  the app runs against a freshly migrated, seeded database, so runs don't
  share state.
* `cert` (the default, `pytest -m smoke`): a small set of critical journeys
  against the shared cert deployment, run nightly by the `E2E smoke (cert)`
  workflow and available to trigger manually from the Actions tab. It needs
  the `E2E_*` repository secrets, so it doesn't run for forks.

To run the regression suite locally, start Postgres and a seeded server, then
run the tests from `e2e_tests/`:

```
docker compose up -d db
export DJANGO_SETTINGS_MODULE=borrowd.config.ci.django DJANGO_SECRET_KEY=local DEBUG=True MESSAGING_ENABLED=True
npm run build
uv run manage.py collectstatic --noinput
uv run manage.py migrate
uv run manage.py loaddata items/item_categories
uv run manage.py seed_e2e_data
uv run manage.py runserver 127.0.0.1:8000        # leave running

# in another terminal
cd e2e_tests
pip install -r requirements.txt && playwright install chromium
E2E_MODE=ephemeral pytest -m regression --reruns 0
```

The server needs `MESSAGING_ENABLED=True`: messaging is off by default, and the
messaging and borrowing tests open conversations.

New user-facing functionality should come with an end-to-end test of its main
path in the same pull request; edge cases belong in unit tests. If you change
user-visible text, markup or a flow that a test covers, update the matching
page object in `e2e_tests/pages/` in the same pull request.
`e2e_tests/AGENTS.md` describes the suite's conventions.

## Working with tools via `uv`

Use the `uvx` command to invoke tools installed via `uv`:

```
uvx ruff format
uvx pre-commit
uvx djlint templates --check
uvx djlint templates --reformat
uvx pre-commit run djlint-reformat-django --all-files
```

## Repo layout

The Django
[Project](https://docs.djangoproject.com/en/5.2/intro/tutorial01/#creating-a-project)
is in the `borrowd/` directory. Django
[apps](https://docs.djangoproject.com/en/5.2/ref/django-admin/#startapp)
are created to namespace code and assets for different aspects of the
project: users, groups, etc. Note that while the top-level app dirs
are prefixed with `borrowd_`, the model class names therein are not
(e.g. `borrowd_items.models.`**`Item`**, not `BorrowdItem`).

The `templates/` and `static/` dirs are kept at the top level of the
repo.
* The `templates/[components|includes|layouts]/` subdirs contain
  resources used broadly across the project.
* Resources for specific areas are kept in other, namespaced subdirs,
  e.g. `templates/[users|web|etc...]/`.

The iOS and Android apps are in `mobile/`: a native shell that loads the
site. See [mobile/README.md](../mobile/README.md) to run them.

## Front-end

We do not (currently) use a full frontend framework like React or Vue.

All markup is generated by the backend, mostly using Django's standard
templating system (similar to [Jinja2](https://jinja.palletsprojects.com/en/stable/templates/#synopsis)).

We use [django-cotton](https://django-cotton.com/) to enable creating
reusable UI components.
* Note that instead of the default `templates/cotton/` directory, we
  use the [`COTTON_DIR` config](https://django-cotton.com/docs/configuration)
  to store components in the more sensible `templates/components/` dir.
* Remember that components _can_ live in additional subdirs of
  `templates/components/`: components in subfolders can be referenced
   using dot notation to represent folder levels. See the docs section
   "Subfolders" [on this page](https://django-cotton.com/docs/usage-patterns).
[django-template-partials](https://pypi.org/project/django-template-partials/)
can also help with reuse.

The intention is to use a lightweight Javascript microframework for
declarative interactivity where needed, e.g. [alpine.js](https://alpinejs.dev/)
or [htmx](https://htmx.org/).

We use [TailwindCSS](https://tailwindcss.com/) for styling, rolled-up
and minified by [vite.js](https://vite.dev/).

We also use [DaisyUI](https://daisyui.com/)
for pre-built component styles. See [FigmaDaisyGuidelines.md](docs/FigmaDaisyGuidelines.md) for a walkthrough on how to apply or convert Figma designs to Daisy components in the app.

### Translations

Translators work in [Hosted Weblate](https://hosted.weblate.org/), which
reads the gettext catalogues under `locale/`:

* `locale/en/LC_MESSAGES/django.po` holds the English source strings.
* `locale/django.pot` is the template Weblate starts new languages from.
* `locale/<lang>/LC_MESSAGES/django.po` holds each language's translations,
  committed back to the repo by Weblate.

When you add or change text marked for translation, regenerate the
English catalogue and template and commit them with your change:

```bash
uv run manage.py updatemessages
```

It runs `makemessages` for English with the project's ignore list and
`--add-location=file`, which leaves out line numbers so unrelated edits
don't churn the catalogue. A run that would only change the
`POT-Creation-Date` header leaves the files alone. CI runs
`uv run manage.py updatemessages --check` and fails if the committed
catalogue is out of date. Compiled `.mo` files are built at deploy time
and are never committed.

## Users and Authentication

We use [django-allauth](https://allauth.org/) for authentication. The
few, specific templates we have needed to override are under the
top-level templates folder, at `templates/account/` and `templates/allauth/`.

We have not used a
[custom user model](https://docs.djangoproject.com/en/5.2/topics/auth/customizing/#substituting-a-custom-user-model),
just a related Profile model with a
[one-to-one relationship](https://docs.djangoproject.com/en/5.2/topics/auth/customizing/#extending-the-existing-user-model)
with the standard User model. This is defined in the `borrowd_users/` app.


## Deployment
Configuration files are present to deploy the app on platform.sh.

`.platform.app.yaml` holds app and services configurations as well as deployment hooks
`.env.platform` contains public env vars that will be pushed with the app

Prod media and file storages are configured to use AWS S3 buckets (via wasabi).

Platform.sh maintains a git repository whose branches are each deployed as separate environments with their own services. Environment variables can be configured to be shared across environments. `main` is considered the CI/CD build and tagged git branches will be merged to an official public `release` branch.

### Automatic staging deploys

Every push to GitHub `main` deploys to the Upsun `staging` environment. The
`deploy-staging` job in `.github/workflows/ci.yml` runs only after the lint and
Postgres test jobs pass, then force-pushes the commit to Upsun's `staging`
branch and waits for the build and deploy (including migrations) to finish.
Re-run the job from the Actions tab to redeploy.

The job reads these from the GitHub `staging` environment:
- secret `UPSUN_CLI_TOKEN` — an Upsun API token with access to the project
- variable `UPSUN_PROJECT_ID` — the Upsun project ID

The Upsun CLI is pinned to a specific release and verified against a SHA-256
in the workflow; bump the version and hash together to upgrade.

### Manual deploys

To manually push and deploy the app (assuming platform.sh access):
```
platform project:set-remote <project-id>
git push -u platform <main|release|feature-branch>
```

DB CLI
```
platform sql -e main
```

View container logs
```
platform log -p <project-id> -e main
```
