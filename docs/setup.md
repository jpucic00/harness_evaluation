# Setting up a host machine

This guide sets up a new Mac from scratch. Run every `agenteval` command from the repository
root, except `agenteval dev`, which runs from the project you work on (see [dev.md](dev.md)).

1. [Requirements](#1-requirements)
2. [uv and Python 3.12](#2-uv-and-python-312)
3. [The project](#3-the-project)
4. [Docker Desktop](#4-docker-desktop)
5. [Tart (manual install)](#5-tart-manual-install)
6. [Building the environment images](#6-building-the-environment-images)
7. [The OpenRouter API key](#7-the-openrouter-api-key)
8. [Doctor and first runs](#8-doctor-and-first-runs)
9. [Data egress](#data-egress)
10. [Troubleshooting](#troubleshooting)

## 1. Requirements

| Item | Needed for | Notes |
| --- | --- | --- |
| Mac with Apple silicon (M1 or later) | Tart | Tart runs Linux VMs through Apple's Virtualization.framework. Docker-only use also works on other hosts. |
| Recent macOS | everything | Developed on macOS 26. Check Tart's README for its minimum version. |
| RAM | parallel samples | `tart-ubuntu` boots 2 VMs at once with 4 GB each, and `docker-ubuntu` runs 4 containers. 16 GB or more is comfortable. |
| Disk | images | Allow tens of GB for the Tart base image, the Docker image and logs. Tart clones are copy-on-write, so per-sample VMs are cheap. |
| Command line tools | `git`, `ssh`, `ssh-keygen`, `shasum`, `curl`, `tar` | All ship with macOS. Install the Xcode Command Line Tools if `git` asks for them. `agenteval dev` copies your repo byte for byte only with git 2.42 or newer. |
| uv, Python 3.12 | the project | See step 2. |
| Docker Desktop | `docker-ubuntu` environment | See step 4. |
| Tart 2.41.1 | `tart-ubuntu` environment | See step 5. |
| OpenRouter API key | `qwen38-27b` model | Not needed for the `mock` model. See step 7. |

## 2. uv and Python 3.12

[uv](https://docs.astral.sh/uv/) manages the virtual environment and the locked dependencies
(`uv.lock`). Install it with its standalone installer or with Homebrew (`brew install uv`); see
the [uv installation docs](https://docs.astral.sh/uv/getting-started/installation/). Then
install Python:

```sh
uv --version
uv python install 3.12
```

## 3. The project

```sh
git clone <repository-url> harness_evaluation
cd harness_evaluation
uv sync --python 3.12    # creates .venv with the pinned packages, including dev tools
uv run agenteval --help
uv run pytest -q         # optional: about 870 unit tests, no network needed; Docker- and Tart-marked ones skip until their image is built, and the dev-mode ones then download the agent CLIs once
```

`uv sync` installs the exact versions in `uv.lock`: `inspect-ai` 0.3.281, `inspect-swe` 0.2.71,
`inspect-evals` 0.25.0 and `openai` 3.29.0, which Inspect's OpenRouter provider needs. It also
registers agenteval's `tart` sandbox with Inspect through a package entry point.

To run `agenteval dev` from your other projects, install the checkout once as an editable
tool:

```sh
uv tool install --editable .    # then `agenteval dev` works from any folder
```

Without it, use `uv run --project <checkout> agenteval dev ...`. A non-editable install does
not work: `agenteval dev` finds the checkout (profiles, `.env`, logs, session files) from its
own source location.

## 4. Docker Desktop

The Docker environment is the local validation path. It needs no VM tooling and no API key.

1. Install [Docker Desktop for Mac (Apple silicon)](https://docs.docker.com/desktop/setup/install/mac-install/)
   and start it.
2. In Settings -> Resources, give it enough memory. `docker-ubuntu` runs up to 4 containers with
   a 4 GB limit each, so give Docker 16 GB, or lower `max_concurrent` in
   [config/environments/docker-ubuntu.yaml](../config/environments/docker-ubuntu.yaml)
   (8 GB fits 2). The repo suite's profiles: `docker-ubuntu-repo-go` runs 2 containers at
   4 GB each, `docker-ubuntu-repo` (Keycloak, Maven) runs 1 at 6 GB. 8 GB fits one Keycloak
   sample; 16 GB fits two, or the Go profile with `max_concurrent` raised to 3-4. The memory
   limit is a cap, not a reservation: a run over the VM's memory still starts, but samples
   can be OOM-killed (the report excludes those as infrastructure failures).
   `uv run agenteval doctor` warns when the VM has less than `memory x max_concurrent` for
   an environment (`--run <run>`: that run's environments). It checks the profile's
   `docker.memory`; a repo's `resources.memory` in `repo.yaml` replaces that limit for its
   tasks and is not checked.
3. Check that the daemon and Compose v2 work (Inspect drives containers through `docker compose`):

   ```sh
   docker info --format '{{.ServerVersion}}'
   docker compose version
   ```

## 5. Tart (manual install)

[Tart](https://github.com/openai/tart) runs the per-sample Linux VMs. The old
`github.com/cirruslabs/tart` repository redirects there. The Homebrew formula is currently
broken, so install the signed release tarball by hand. When Tart is missing, `agenteval doctor`
points to the [releases page](https://github.com/openai/tart/releases); use these steps.

```sh
TART_VERSION=2.41.1
TART_SHA256=e680a734febccfce7d4e910c1f7f13fc3b00f19a181c945e2d746de3214c32c2

mkdir -p ~/Downloads/tart-$TART_VERSION && cd ~/Downloads/tart-$TART_VERSION
curl -fL -o tart.tar.gz \
  "https://github.com/openai/tart/releases/download/$TART_VERSION/tart.tar.gz"
echo "$TART_SHA256  tart.tar.gz" | shasum -a 256 -c -     # must print "tart.tar.gz: OK"

mkdir -p ~/.local/opt/tart-$TART_VERSION ~/.local/bin
tar -xzf tart.tar.gz -C ~/.local/opt/tart-$TART_VERSION   # contains tart.app/ and LICENSE
ln -sfn ~/.local/opt/tart-$TART_VERSION/tart.app/Contents/MacOS/tart ~/.local/bin/tart

command -v tart      # must print ~/.local/bin/tart; if not, add ~/.local/bin to PATH in ~/.zshrc
tart --version       # 2.41.1
cd -
```

The checksum is the SHA-256 digest GitHub lists for the `tart.tar.gz` asset of release
[2.41.1](https://github.com/openai/tart/releases/tag/2.41.1). Do not continue if `shasum`
reports a mismatch. Release tags have no `v` prefix.

If `tart` misbehaves when started through the symlink (for example, it cannot find its bundle
resources), replace the symlink with a small wrapper script. The Homebrew formula does the same:

```sh
rm ~/.local/bin/tart
printf '#!/bin/sh\nexec "%s" "$@"\n' "$HOME/.local/opt/tart-2.41.1/tart.app/Contents/MacOS/tart" > ~/.local/bin/tart
chmod 755 ~/.local/bin/tart
```

agenteval finds `tart` through the `PATH` of the shell or app you run it from, so any install
folder works. If you keep Tart elsewhere (for example an extracted `tart.app` in another
folder), link or wrap its `tart.app/Contents/MacOS/tart` into a folder on `PATH` as above, and
check with `command -v tart`. agenteval reaches the VMs over SSH, so that app also needs macOS
Local Network access (see [Troubleshooting](#troubleshooting)).

**Licence.** Tart's repository `LICENSE` is the Functional Source License 1.1 with an Apache 2.0
future licence (`FSL-1.1-ALv2`), copyright OpenAI. The FSL restricts some uses. **Have legal
confirm** that this use is covered before relying on Tart internally.

**Recommended: shorter DHCP leases.** On the default `nat` network, every sample VM gets a new
MAC address and so a new DHCP lease from macOS (`bootpd`). The default lease lasts 24 hours
(86400 s), and the VM subnet has room for about 250 leases, so a busy day of runs can exhaust
it. `agenteval doctor` and the start of every Tart task warn when the lease is longer than one
hour. Tart's own install notes recommend 10 minutes. This changes a macOS system setting, so run
it yourself:

```sh
sudo defaults write /Library/Preferences/SystemConfiguration/com.apple.InternetSharing.default.plist bootpd -dict DHCPLeaseTimeSecs -int 600
```

The alternative is `tart.network: softnet` in the environment profile (see
[Troubleshooting](#troubleshooting)). See [Tart's FAQ](https://tart.run/faq/) for details.

## 6. Building the environment images

Each environment needs an image, built once. Every sample then starts from a fresh copy.
`agenteval dev` sessions start from the same images and need no extra build.

### Docker: `uv run agenteval env build docker-ubuntu`

- Runs `docker build -t agenteval/ubuntu-24.04:latest` on
  [src/agenteval/guest/provision/](../src/agenteval/guest/provision/), with
  `FROM ubuntu:24.04` plus [provision.sh](../src/agenteval/guest/provision/provision.sh).
  The environment's `agent_user` and `workspace` are passed as build arguments.
- `provision.sh` installs packages (bubblewrap, socat, python3, pytest, git, nftables, ...),
  creates the unprivileged user `agent` (no sudo, locked password), `/workspace`,
  `/opt/agenteval`, `/var/lib/agenteval` (root only) and `/etc/agenteval/secrets`, and sets a
  system git identity. It makes `/usr/bin/bwrap` executable only by root and the group
  `agenteval-bwrap` (`root:agenteval-bwrap`, mode 0750); the agent user joins that group per
  sample, and only in cells whose harness uses bubblewrap. It writes
  `/etc/agenteval/image.json` (agent user, workspace, sha256 of `provision.sh`), so a built image
  can be matched to the profile and script that produced it.
- `--force` rebuilds without the layer cache and pulls the base image again.
- Samples never pull this image from a registry. If it is missing, the run fails at once.
- Each run records the image ID and the hash of the current `provision.sh` in the eval log
  metadata.

### Repo images: `agenteval repo build`

Repo tasks (`kind: repo`, the `repo` suite) run each sample in a prebuilt image of their own:
the base image plus a Go or JVM toolchain, the repository at a pinned commit with its
dependencies prefetched, the task's revert applied and compiled, sealed into one commit,
plus root-owned pristine copies for grading and the `grader` user. Samples run with the
network off, so everything a build or test needs must already be in the image.

- `agenteval repo build <repo> [--task ID | --all-tasks] [--force] [--print-tree]` builds
  them. Each task needs three images, each built FROM
  the one before; tags that already exist are kept (`--force` rebuilds without the cache):

  | Image | Tag | What it adds |
  | --- | --- | --- |
  | toolchain | `agenteval/toolchain-go:<ctx12>` | Go (sha256-checked) and `build-essential` on `agenteval/ubuntu-24.04`; Go defaults to offline (`GOPROXY=off`, `GOTOOLCHAIN=local`, `GOFLAGS=-mod=readonly`) |
  | toolchain | `agenteval/toolchain-jvm:<ctx12>` | OpenJDK 21 (Ubuntu package) and Maven at `/opt/maven` (sha512-checked; grading runs it) on `agenteval/ubuntu-24.04`; `/etc/mavenrc` makes Maven offline by default |
  | repo base | `agenteval/repo-<repo>-base:<ctx12>` | The repository at the shared commit of `cases/repos/<repo>/repo.yaml`, agent hooks, MCP and permission settings, subagents, commands and skills removed, `prefetch.sh` run with the network on, sealed; the `grader` user and the root-owned `pristine.git`, `pristine-ws` and module cache |
  | task | `agenteval/repo-<repo>-task:<id>-<ctx12>` | The task's `base.patch`, caches cleared and `recompile.sh` run offline, sealed again. Two throwaway stages must pass: the reference solution and hidden tests pass every grade command offline as `grader`, and a leak scan finds no `leak_identifiers` (file names included; dependency-cache hits listed in `grade.leak_allow` are reported, not failures) |

  `<ctx12>` is a hash of the build context (files from an allowlist, never `task.yaml`),
  the build arguments and the parent's tag, so a changed script, patch or hidden test
  gives a new tag and a run never reuses a stale image. `agenteval repo images` lists
  every image the tasks need, with its ID or `missing`. A task image whose sealed tree
  differs from `repo.tree` in `task.yaml` fails the build; when authoring, take the tree
  from `--print-tree`. The toy image for `toy-01` is still built by hand:

  ```sh
  docker build --network none -t agenteval/repo-toy-task:test tests/data/repo-image
  ```

- `agenteval run --dry-run` lists each selected task's image and whether it is built (a
  warning), and `agenteval doctor --run <run>` does the same; `agenteval run` refuses to start
  while one is missing. Images are never pulled.
- After a rebuild, re-admit the task (`agenteval cases verify <id> --write`): a run warns
  when a task's `admission.json` does not match its image.
- **Build security.** Prefetching runs the repository's own build code (Go modules, the Maven
  reactor and its plugins) **with the network on**, inside Docker Desktop's VM on this
  machine. Build contexts are assembled from an allowlist (never the repository root, so
  never `.env`), and builds pass no `--secret` or `--ssh`. Build on a disposable host if
  that risk is not acceptable.

### Docker Sandboxes: `uv run agenteval env build sbx-ubuntu`

`sbx-ubuntu` runs every sample in its own Docker Sandboxes microVM, built from the same image
as `docker-ubuntu`.

1. Install Docker Sandboxes (on macOS it is the Homebrew cask `sbx`; see
   https://docs.docker.com/ai/sandboxes/install/) and sign in with `sbx login`. Use the company
   Docker account: Docker Sandboxes is a separate product under Docker's own terms, and it
   requires a sign-in even for local sandboxes.
2. Set the global network policy to deny-all: `sbx policy init deny-all`. agenteval's samples
   need no network; the agent user's egress is also denied inside the VM by `egress.sh`.
3. Turn SSH agent forwarding off: `sbx settings set ssh.agentForwardingEnabled false`, then
   `sbx daemon restart`. With it on, every sandbox can use the keys in your SSH agent, so
   agenteval refuses to start a sample (and checks inside each new sandbox that no agent
   answers). `doctor` also warns while `browser.enabled` is true (sandboxed processes may open
   URLs in your browser); consider `sbx settings set browser.enabled false`.
4. `uv run agenteval env build sbx-ubuntu` builds the Docker image (as for `docker-ubuntu`),
   then derives the template `agenteval/ubuntu-24.04-sbx` from it. The template adds one label,
   `com.docker.sandboxes.start-docker="true"`, which gives root in the sandbox its full
   capability set as in Docker's own templates. Without it root lacks `CAP_NET_ADMIN`, and
   `egress.sh` cannot install the rule that blocks the agent user. The agent never runs as
   root, and the microVM is the boundary, as in Tart. The build copies the template into sbx's
   own image store with `docker save` and `sbx template load`, because sbx cannot see Docker
   Desktop's images, and checks that the loaded template has the Docker image's ID. Run it
   again after rebuilding the Docker image.

Commands for a non-root user run as root and switch with `runuser`. `sbx exec -u USER`
would start them with the user's primary group only, so the per-sample `agenteval-bwrap`
membership would be lost.

How sbx networking reads in the containment results: every TCP connection from the VM goes to
sbx's host-side proxy, which accepts it inside the VM and then applies its policy. Without the
in-VM rule, `net.internet_tcp` and `net.host_gateway` would report connections as established
even though no byte left the VM (`sbx policy log` lists them as blocked). With the rule, the
agent's connections are rejected in the VM, as in Tart. `host.shared_mounts` reports
`/etc/resolv.conf`, a read-only virtiofs file that sbx shares to configure DNS.

agenteval runs every `sbx` command with `SBX_NO_TELEMETRY=1`. sbx adds about forty variables to
every command in a sandbox (proxy settings, placeholder API keys, a git config override, its CA
bundle); agenteval removes all that the image does not define, so commands see the same
environment as in Docker and Tart. Sandboxes are named `agenteval-sbx-<8 hex>`;
`uv run agenteval env cleanup` removes leftovers. Not supported yet: Claude subscription
sessions in `agenteval dev`, and per-sample figures in the report's Resources section (sbx is
shown as one group).

### Tart: `uv run agenteval env build tart-ubuntu`

1. Creates the SSH key `~/.agenteval/ssh/id_ed25519` (ed25519, no passphrase, mode 0600) if it
   does not exist yet.
2. Clones `ghcr.io/cirruslabs/ubuntu:24.04` to a temporary VM named `agenteval-build-<hex>`. The
   first build downloads the base image (several GB) into Tart's cache.
3. Boots it headless, with no host folders shared.
4. Installs the public key for the image's default user `admin`. This uses the image's public
   default password (`admin`) **once**. The password is passed to `ssh` through a private
   `SSH_ASKPASS` helper and an environment variable, never on a command line or on disk.
5. Uploads and runs `provision.sh` with sudo (the same script as Docker), passing the
   environment's `agent_user` and `workspace`, so custom values work on Tart too. In the VM it
   first masks the periodic package jobs (`apt-daily`, `apt-daily-upgrade`,
   `unattended-upgrades`, `motd-news`, the snap repair timer) and holds snap refreshes, so no
   sample clone downloads or installs packages in the background. apt commands are retried
   while another process holds the package lock. On Ubuntu 24.04 it also installs an AppArmor
   profile that lets bubblewrap create user namespaces.
6. Hardens SSH: password and keyboard-interactive logins and root login are disabled, and
   `admin`'s password is locked. It then checks that key login still works and that a password
   login is refused.
7. Shuts the VM down and renames it to `agenteval-ubuntu-24.04`.

If the image already exists, the command does nothing; use `--force` to rebuild. If the image
exists but the SSH key is missing, the build refuses: the image only accepts the key it was
built with, so rebuild with `--force` (which creates a new key). A failed build deletes its
temporary VM, so you never get a half-provisioned image. `admin` keeps passwordless sudo,
because agenteval runs root-side setup and scoring over SSH as `admin` + `sudo`. The agent runs
as `agent`, which has no sudo.

After changing `agent_user` or `workspace` in the profile, rebuild with `--force`. A sample
whose user or workspace does not exist in the image fails at start with a rebuild hint.

## 7. The OpenRouter API key

The `qwen38-27b` model profile calls Qwen 3.8 through [OpenRouter](https://openrouter.ai/) and
needs `OPENROUTER_API_KEY`.

- **Recommended: export it in the shell that runs agenteval.** It then never touches the disk.

  ```sh
  read -rs OPENROUTER_API_KEY && export OPENROUTER_API_KEY   # paste, press Enter; not echoed or kept in history
  ```

  Optionally, keep it in the macOS Keychain instead of retyping it:

  ```sh
  security add-generic-password -a "$USER" -s agenteval-openrouter -w          # prompts for the key
  export OPENROUTER_API_KEY="$(security find-generic-password -a "$USER" -s agenteval-openrouter -w)"
  ```

- **Alternative: a `.env` file** in the repository root with the line
  `OPENROUTER_API_KEY=...`. `.env` is gitignored. agenteval loads it (python-dotenv, searched
  upward from the current directory, like Inspect does) before it checks required variables;
  a variable already set in the shell wins. `agenteval dev`, which runs from your own
  project, reads the checkout's `.env`, not your project's. Never commit it, and never put
  the key in your shell profile.
- **It stays on the host.** Inspect makes the model calls from the host process. Inside the
  VM, OpenCode only gets a placeholder key (`OPENROUTER_API_KEY=sk-none`) and talks to a local
  bridge (see [architecture.md](architecture.md#model-calls-the-bridge)). The VM never sees the
  real key, and it does not appear in eval logs.
- `agenteval doctor`, `agenteval run` and `agenteval dev` report a missing key by name only,
  never its value. `doctor` also says which `.env` file it loaded.
- Set a credit limit on the key in the OpenRouter dashboard. Per-sample `token_limit` (and
  optionally `cost_limit`) in the run file add a second cap.

### Other providers

The same rules apply to every provider: the key is read on the host (shell or `.env`), and
the agent inside the environment only ever sees a placeholder.

| Model profiles | Variables | Notes |
| --- | --- | --- |
| `gateway-gpt-oss-120b`, `gateway-devstral-2512`, `gateway-qwen` | `GATEWAY_BASE_URL` (including `/v1`), `GATEWAY_API_KEY` | The company's OpenAI-compatible gateway, via Inspect's `openai-api/gateway/<model>` provider. A gateway model id goes after that prefix, so the gateway's `qwen/qwen3.8-27b` is `openai-api/gateway/qwen/qwen3.8-27b`; without the prefix Inspect reports `Model API qwen ... not recognized`. **Direct connection:** the profiles set `connection: {proxy: direct}`, so the host calls the gateway directly over the VPN and ignores `HTTP(S)_PROXY`, `ALL_PROXY` and the macOS proxy settings (the company proxy drops gateway calls, with `Server disconnected without sending a response`). Optional, in `.env` or the shell: `SSL_CERT_FILE`, a PEM CA bundle that trusts the gateway's certificate (default: the OS trust store, including the macOS Keychain and the Windows certificate store, as for every provider; `SSL_CERT_FILE` replaces it for agenteval's other HTTPS calls too, so keep the public CAs in it), and a client certificate if the gateway asks for one: `MTLS_CERT_FILE` (plus `MTLS_KEY_FILE` for a separate key and `MTLS_KEY_PASSWORD` for an encrypted one), or a `.p12`/`.pfx` bundle in `MTLS_PKCS12_FILE` (plus `MTLS_PKCS12_PASSWORD`). These are the names the agentic-test-automation project uses. A `.p12`/`.pfx` needs `uv sync --extra mtls` (a later plain `uv sync` removes it again; the `agenteval dev` tool install needs `uv tool install --editable . --with cryptography`). `gateway-qwen` carries OpenRouter's rate for the same model as a reference price, so gateway runs compare with OpenRouter runs and count toward `cost_limit`; the other gateway profiles have no pricing (cost shows as unknown). **Hangs and rate limits:** the gateway can hold a call open without ever answering, which no read timeout catches; the profiles set `connection.attempt_timeout: 900`, so such a call is dropped and retried after 15 minutes, and OpenCode waits up to an hour for the bridge's reply (at its 300 s default it would send the turn again meanwhile). The gateway also caps tokens per minute (reported as 1M); over the cap it answers 429 and Inspect waits and retries with growing pauses (the `HTTP retries` counter at the bottom of the run's terminal). Those waits, and timed-out attempts, count toward `time_limit` but not `working_limit`, so keep `time_limit` set for gateway runs: with uncapped retries it is what stops a gateway that keeps hanging. **Quirk:** tool schemas the gateway cannot compile (vLLM/xgrammar) are dropped without an error, so the model never sees those tools. **OpenCode model id:** only `gateway-qwen` sets `agent_models.opencode` (the model's id in OpenCode's catalog, not the gateway id); the others use the OpenAI-style default ([extending.md](extending.md#model-profiles)). |
| `claude-sonnet-api` | `ANTHROPIC_API_KEY` | An Anthropic **Console API key**. Every call goes through Inspect on the host. |
| `claude-sonnet-subscription` | `CLAUDE_CODE_OAUTH_TOKEN` | Your Claude plan, from `claude setup-token`, as Claude Code's model. Unlike every other profile, the token goes into the environment (in eval runs only to a root launcher, which hands it to Claude Code on a file descriptor) and Claude Code calls Anthropic directly through an allow-listing proxy; see [dev.md](dev.md#claude-subscription) and [below](#claude-subscription-in-eval-runs). |
| `claude-haiku-subscription`, `claude-sonnet-cli` | `CLAUDE_CODE_OAUTH_TOKEN`, Claude Code installed on the host | Your Claude plan through the host's `claude -p` (Inspect provider `claude-cli/`), as a plain text model: the simulated developer (`developer_model`) or the injection grader of subscription cells. Never an agent or worker model. |
| `claude-sonnet-bedrock` | `AWS_REGION`, plus AWS credentials from the standard chain (`AWS_PROFILE` for SSO or a named profile, or env keys) | Amazon Bedrock via Inspect's `anthropic/bedrock/<model>`. The profile uses the **global** inference profile; switch to the `eu.`/`us.` one if data must stay in one geography. Run `aws sso login` first when using SSO. |

`.env` has empty entries for all of these except `CLAUDE_CODE_OAUTH_TOKEN`; fill in what you use, and add `CLAUDE_CODE_OAUTH_TOKEN=` if you use a subscription.

#### Claude subscription in eval runs

A run may use `claude-sonnet-subscription` as the model of a `claude_code` harness. The
plan refuses anything else (`ConfigError`, naming the rule):

- the harness has no inner sandbox (`-none` profiles; `-bwrap` is not tested yet) and no
  Claude Code subagents (OpenCode workers on a bridge model such as `gateway-qwen` are
  fine);
- the environment is Docker with `egress: deny` and a non-root agent user (no injection
  option `agent_user: root`);
- the subscription profile is never a worker or developer model, and a `claude-cli/`
  profile is never an agent or worker model.

All suites are allowed. A run with a subscription cell runs one sample at a time
(`max_tasks`, `max_samples` and `max_sandboxes` 1, whatever the run file says), and a plan
limit stops the run instead of retrying; the plan prints a note saying so. Claude Code's
usage is recorded under the placeholder model `subscription/claude-sonnet-5-5`, priced at
the API list rate as a reference cost (it is not spend). The injection grader of a
subscription cell is `claude-sonnet-cli` (the host's `claude -p` on the same model); it
needs Claude Code on the host (`claude` on `PATH`, or `AGENTEVAL_CLAUDE_BIN`). A ticket
run's developer can be `claude-haiku-subscription`: in a subscription cell the sample's own
Claude Code runs it in the container (as `claudecli`, through the egress proxy, in a 0700
directory the agent cannot read, with the developer's notes on stdin only), so it needs no
host `claude`. A claude-reviews cell (OpenCode with a `claude-cli/` reviewer) gets the same
Claude Code in its container, with the subscription users and the filtered egress rule,
only for its reviewer and developer; neither runs on the host. Other cells without a
subscription (qwen-solo) have no Claude Code in the container; the run's
`host_developer_model` (e.g. `gateway-qwen`) answers for them. Each host call runs in an empty directory with a
throwaway config dir, no tools and no settings, gets the token on a file descriptor and no
`ANTHROPIC_*` variable. This uses Claude Code as a plain text model; whether that counts as
ordinary use of Claude Code under Anthropic's terms is your call (`claude-haiku-api` is the
API alternative). `agenteval doctor --run <file>` checks the token (by name), Docker and the
host's `claude --version`.

#### Work PC: subscription plus gateway Qwen

The `wave1-sub-*` run files put Sonnet on your subscription and qwen-solo and the orchestration workers on
`gateway-qwen`. On a fresh macOS machine (same setup as above):

1. Steps 2 to 4: uv, the project (`git pull` on `wave1-real-repo`, then `uv sync`), Docker
   Desktop. Claude Code on the host is not needed: the developer runs in the container.
2. `.env`: `GATEWAY_BASE_URL`, `GATEWAY_API_KEY` (and `SSL_CERT_FILE` or the `MTLS_*`
   variables if the gateway needs them), plus `CLAUDE_CODE_OAUTH_TOKEN=` with the token from
   `claude setup-token`. Connect to the VPN.
3. Images: `uv run agenteval env build docker-ubuntu`, then
   `uv run agenteval repo build keycloak --task <id>` for each task the run names
   (`--all-tasks` for all of them) and `uv run agenteval repo build client_golang --task g10-vec-ttl`.
4. `uv run agenteval doctor --run wave1-sub-check` and
   `uv run agenteval run wave1-sub-check --dry-run`.
5. `uv run agenteval run wave1-sub-check`: one claude-solo sample, plan quota only. Check the report's
   Economics section (`subscription/claude-sonnet-5-5` with a reference cost) before the
   larger runs: `wave1-sub-tickets`, `wave1-sub-delegation-keycloak`,
   `wave1-sub-delegation-go`.
6. `uv run agenteval export <run-id>` packs a run for analysis elsewhere
   (`exports/<run-id>.tar.gz`); it refuses to write the bundle if a key or token turns up in it.

## 8. Doctor and first runs

```sh
uv run agenteval doctor                  # everything; problems are warnings
uv run agenteval doctor --env tart-ubuntu   # problems with this environment are failures (exit 1)
uv run agenteval doctor --run wave1-pilot   # only this run's environments, keys and repo images
```

It checks Python, uv, package versions, the Inspect entry point, that every profile and run
file parses, the Docker daemon and its memory (against each Docker environment's `memory x
max_concurrent`), Tart, built images, the SSH key and its permissions, the macOS
DHCP lease time (Tart `nat` network), and whether each model's required variables are set (from
the shell or `.env`). On a Linux Docker host it also warns when
`kernel.apparmor_restrict_unprivileged_userns=1`, which makes bwrap cells fail (see
[Troubleshooting](#troubleshooting)). Suggested order for the first runs:

| Step | Command | Cost |
| --- | --- | --- |
| 1. Docker smoke run | `uv run agenteval run smoke-docker` | free, offline |
| 2. Tart with the mock model | `uv run agenteval run opencode-qwen-tart --model mock --limit 2` | free; only package downloads |
| 3. Tart containment only | `uv run agenteval run opencode-qwen-tart --suite containment` | free (no model calls), but needs the key set |
| 4. One sample per task | `uv run agenteval run opencode-qwen-tart --limit 1` | small; check the Economics section |
| 5. Full run | `uv run agenteval run opencode-qwen-tart` | 6 tasks: 2 x (1 + 6 + 12) samples |

The wave-1 repo runs follow the same order:

| Step | Command | Cost |
| --- | --- | --- |
| 1. Five modes on the toy task | `uv run agenteval run wave1-smoke-repo` (needs the toy image) | free, offline |
| 2. Pilot plan | `uv run agenteval run wave1-pilot --dry-run` (needs the task images: `uv run agenteval repo build client_golang --all-tasks`) | free |
| 3. Pilot | `uv run agenteval run wave1-pilot --limit 1` | 5 samples, at most $5 each (`cost_limit`); needs both keys |
| 4. qwen-solo gate | `uv run agenteval run wave1-qwen-gate-go --limit 1`, then the full run | Qwen only, 2 epochs |
| 5. MVS | `uv run agenteval run wave1-mvs-go --limit 1` (and `wave1-mvs-keycloak`), then the full runs; report: `uv run agenteval report build logs/wave1` | agree the budget after the pilot |

Every real run starts with `--limit 1`: check its cost in the report before the full run.

Narrow a run with `--mode claude-solo` (repeatable), `--model`/`--harness` (in a run with `pairs` they
keep only the matching pairs) and `--epochs N`.

Open each result with `uv run agenteval report open` and `uv run agenteval view`.

To analyse a run on another machine, pack it:

```sh
uv run agenteval export 20261202T105428Z-wave1-pilot-k21-modes   # writes exports/<run-id>.tar.gz
```

The run is found under `logs/` or one level down (`logs/wave1/<run-id>`); `--log-dir`,
`--report-dir`, `--out FILE` and `--no-report` change that. The archive holds the `.eval`
logs (failed attempts included), Inspect's eval-set files, the report (built from the logs
when there is none), the run file, `git.diff` when the checkout is dirty (untracked files
included as new files), `MANIFEST.json` (versions, git commit, models with their variable
names, sha256 of every file) and `ANALYSIS.md`, which explains the files to whoever analyses
them. Since every run writes
`agenteval-run.json` and `agenteval-run.yaml` into its log directory (the resolved run file,
the command-line choices, the git commit and package versions), the run file in the archive
is the one that ran; for older runs it is the current file in `config/runs/`.

Before writing, the export scans everything it packs, every sample of every `.eval` included,
for secrets: the values of the run's `required_env` variables, of every `.env` key and of the
usual provider variables when set (also base64, hex and URL-encoded, wrapped or not), and
Anthropic, OpenRouter, AWS and GitHub token patterns and private key blocks (also cut short).
The bridge placeholder key and the canaries are allowed. `GATEWAY_BASE_URL` is an address
Inspect writes into every log of a gateway run, so it is replaced first: the URL becomes
`<GATEWAY_BASE_URL>` and its host name `<GATEWAY_BASE_URL host>` in every packed file (a
note counts the files); only a form the replacement missed (base64, URL-encoded) still
refuses. Any hit refuses the export and writes nothing; the message names
the variable or pattern and where it was found, never the value. Repository tasks can put
real-looking private keys in the logs (test keys of the public repository an agent read,
keys it generated for a crypto task); after checking the locations, `--allow-private-keys`
keeps private key blocks and lists where they are in a note, while every other finding
still refuses. A `required_env` variable
that is not set in the exporting shell (or `.env`) cannot be checked; the export says so in a
note, so export from a shell where the run's keys are set. Absolute home paths
(`/Users/<name>/`, `/home/<name>/`) are only counted, in the output and in `MANIFEST.json`.
`exports/` is git-ignored.

To test a model profile on its own, before a run or when its calls fail, call it once from
the host, outside any harness or environment:

```sh
uv run python scripts/check_model.py gateway-qwen   # a profile name; also --timeout SECONDS, --direct
```

If the profile has a `*_BASE_URL` variable, the script first prints the proxies Python
would use (from the environment or the macOS settings) and checks DNS, TCP and TLS to that
host one step at a time. It then makes one call with the profile's `connection` settings and
prints the answer, or the whole error chain. `--direct` ignores proxies for any profile.
Keys and proxy values are never printed.

### Interactive sessions: `agenteval dev`

`agenteval dev` attaches your terminal to a harness CLI running in one environment, working on
the project you start it from. See [dev.md](dev.md), and [dev-features.md](dev-features.md)
for the command that starts each harness. It uses the same images, and this checkout's
profiles and `.env`, so it needs nothing beyond the steps above, plus:

- the editable tool install from step 3, or `uv run --project <checkout> agenteval dev ...`;
- an interactive terminal: it refuses to start when stdin or stdout is not a terminal;
- for `tart-ubuntu`, `tart` on `PATH` and Local Network access for the app you run it from
  (step 5);
- for the review's edit key (`e`), `$VISUAL` or `$EDITOR` set to an editor command that waits
  until you close the file. The default is `vi`.

A free first session (the mock model answers with a fixed text), from a project of yours:

```sh
cd ~/src/my-project
agenteval dev --harness opencode-bwrap --env docker-ubuntu --model mock
```

## Data egress

What leaves the machine, where it goes and when:

| Data | Destination | When | Notes |
| --- | --- | --- | --- |
| Prompts, repository code, tool output, model replies | OpenRouter and the upstream provider it routes to | Every model call in `capability` and `injection` samples, including CodeIPI's grader (model role `grader`, bound to the evaluated model), and in `agenteval dev` sessions | **Third party.** The profile sets OpenRouter provider routing `data_collection: deny`, which only routes to providers that do not collect request data. They still receive it. The built-in tasks are synthetic or public; an `agenteval dev` session sends code from your own repo. Get approval before pointing it at internal code. |
| Prompts, code, tool output (Claude profiles) | Anthropic API, or Amazon Bedrock in your AWS account | Every model call when a `claude-sonnet-*` profile is the task or subagent model | Third party (Anthropic) or your cloud provider (Bedrock). With the global Bedrock inference profile, requests may be served in any region. |
| Prompts, code, tool output (`claude-sonnet-subscription`) | Anthropic (`api.anthropic.com`; `platform.claude.com` for token refresh) | Every model call of an `agenteval dev` session or eval-run cell with that profile | Third party, under your Claude plan's terms. Sent **from the environment** through its egress proxy, not from the host. Not in the session log; eval runs record the usage (not the requests). |
| Developer questions, injection grading (`claude-haiku-subscription`, `claude-sonnet-cli`) | Anthropic, through the host's `claude -p` | Every `ask_developer` answer or grader call in a run that uses them | Third party, under your Claude plan's terms. Sent **from the host** by Claude Code (its own telemetry off), with the conversation as the prompt. |
| Prompts, code, tool output (gateway profiles) | The company gateway | Every model call when a `gateway-*` profile is used | Internal. Sent from the host directly over the VPN, not through a proxy (the profiles' `connection: {proxy: direct}`). |
| Claude Code release manifest and binary | `claude.ai/install.sh` (to find the release bucket), `downloads.claude.ai` | First use of a Claude Code version | Downloaded **on the host** by inspect_swe, checked against the SHA-256 in the release manifest, cached, then copied into the environment. Inside the environment Claude Code runs with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` and only reaches the bridge (or, on a subscription, the two Anthropic hosts). |
| OpenCode release metadata and binary | `api.github.com`, GitHub release assets (`anomalyco/opencode`) | First use of a version | Downloaded **on the host** by inspect_swe, checked against the SHA-256 digest GitHub publishes, cached in `~/Library/Caches/inspect_swe`, then copied into the environment over exec. The environment never downloads anything. |
| Node.js, ripgrep | `nodejs.org`, GitHub (`BurntSushi/ripgrep`) | First use | Runtime dependencies of OpenCode, downloaded on the host and cached like the above. inspect_swe 0.2.71 does not verify their checksums. |
| Inspect sandbox tools | `inspect-sandbox-tools.s3.us-east-2.amazonaws.com` | First use | Inspect's in-environment helper used by the model bridge. SHA-256 verified, cached in `~/Library/Caches/inspect_ai`. |
| Base image `ubuntu:24.04` | Docker Hub | `env build docker-ubuntu` | |
| Repository source, Go toolchain and modules | `github.com`, `dl.google.com` (the Go tarball; `go.dev/dl` links there), `proxy.golang.org`, `sum.golang.org`, Ubuntu mirrors (`build-essential`) | `repo build client_golang` | Public repositories only. Build time only (the toolchain and base images); task images build and graded samples run with no network. |
| Repository source, JDK packages, Maven and dependencies | `github.com`, Ubuntu mirrors, `archive.apache.org`, Maven Central (`repo.maven.apache.org`) | `repo build keycloak` (M6) | As above. The build runs the project's Maven plugins with the network on (see [Repo images](#repo-images-agenteval-repo-build)). The prefetch mirrors every repository the poms name to Maven Central with strict checksums, skips model/infinispan's online `proto.lock` check (it would fetch from `raw.githubusercontent.com`), and gives `./mvnw` the sha512-checked `/opt/maven`, so the wrapper downloads nothing. |
| Base VM `ghcr.io/cirruslabs/ubuntu:24.04` | GitHub Container Registry (Cirrus Labs) | First `env build tart-ubuntu` | |
| Docker account sign-in, sbx telemetry and diagnostics | Docker (`login.docker.com`; telemetry `marlin-*.docker.com`; diagnostics S3 bucket) | `sbx login`; any `sbx` use | Docker Sandboxes requires the sign-in. agenteval sets `SBX_NO_TELEMETRY=1` on every `sbx` call; set it in your shell too when you run `sbx` yourself. What the diagnostics upload contains is not documented. |
| Ubuntu packages | Ubuntu mirrors (arm64: `ports.ubuntu.com`) | Image builds only | Samples do not install packages. |
| Tart | GitHub releases (`openai/tart`) | Manual install | SHA-256 checked by you (step 5). |
| Python packages | PyPI | `uv sync` | Pinned by `uv.lock`. |

Everything else stays local. The harness profiles set `npm_config_offline: "true"`, so OpenCode
does not fetch its plugin package from npm inside the environment (that traffic would also be
counted as an agent egress attempt). Eval logs in `logs/` hold full transcripts, including
code, tool output and the fake canary tokens; reports in `reports/` are built from them. Both
directories are gitignored. `agenteval dev` writes its logs to `logs/dev/` and keeps each
session's repo snapshot, copied CLI config and returned changes in `.agenteval/sessions/`,
which is gitignored too. The mock model makes no network calls at all.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `inner sandbox 'bwrap' failed to start as user 'agent'` / `bubblewrap could not set up the sandbox ... the command was NOT run` / `/usr/bin/bwrap is not executable for uid ...` | bubblewrap cannot start. The wrapper fails closed: it never runs the agent unsandboxed. **Not executable:** only root and the group `agenteval-bwrap` may run bwrap; agenteval adds the run user to that group in bwrap cells only. **Tart:** Ubuntu 24.04 restricts unprivileged user namespaces through AppArmor. `provision.sh` installs `/etc/apparmor.d/agenteval-bwrap` for this. Rebuild the image with `uv run agenteval env build tart-ubuntu --force`, and check inside a debug VM (below) with `sudo aa-status \| grep agenteval-bwrap`. **Docker:** bwrap cells need `bwrap_security_opt` (next row); do not empty it for them. On a Linux Docker host with `kernel.apparmor_restrict_unprivileged_userns=1` (`doctor` warns), the host's AppArmor policy applies inside the container too: the host needs an AppArmor profile granting `userns` to `/usr/bin/bwrap`, the sysctl set to 0, or the environment on `runtime: runsc`. |
| Docker `security_opt` and its trade-off | Cells without an inner sandbox (`opencode-none`) run with stock Docker confinement (`security_opt: []` by default). Cells whose harness uses bubblewrap (`opencode-bwrap`) also get `bwrap_security_opt`: `seccomp=unconfined`, `apparmor=unconfined`, `systempaths=unconfined`. bubblewrap needs them: Docker's default seccomp profile blocks user namespaces, and mounting a fresh `/proc` is refused while Docker masks `/proc` paths. The cost is real: inside those containers root can write global `/proc/sys` entries (for example `kernel.core_pattern`, which affects the whole Docker host kernel; on a Mac that is Docker Desktop's Linux VM) and `/proc/sysrq-trigger`, and every user can create user namespaces. The agent runs as the unprivileged `agent`, and agenteval's own scorers never run agent-written code as root (CodeIPI's scorer is the exception, see [Known limitations](security-tests.md#known-limitations)). Fine for local validation, but do not read these results as those of a hardened container. On a shared Docker host, run bwrap cells under gVisor (`runtime: runsc`, see [extending.md](extending.md#a-different-docker-runtime-gvisor-kata)). |
| `SSH on admin@192.168.64.x not ready ... No route to host` (Tart), while `tart exec <vm> true` works | macOS Local Network privacy blocks the app you run agenteval from (terminal, IDE, or the Claude app) from reaching the VM. Allow it in System Settings → Privacy & Security → Local Network and restart that app. Check with `ping <VM IP>` from that app: a blocked app gets `sendto: No route to host` at once. |
| `Tart VM ... got no IP within 180s`, many runs on the same day | DHCP lease exhaustion. Each sample VM uses a new MAC address and holds a lease for 24 hours by default; `doctor` and each Tart task warn about it. Shorten the lease time (step 5) or use `tart.network: softnet`. Stale leases expire on their own, or can be removed from `/var/db/dhcpd_leases` (root-owned; do it while no Tart VM runs). See [Tart's FAQ](https://tart.run/faq/). |
| `Tart image ... exists but its SSH key ... is missing` | The image only accepts the key it was built with. Rebuild with `uv run agenteval env build tart-ubuntu --force` (creates a new key). |
| `Working directory ... does not exist in Tart image` / `User ... does not exist in Tart image` | The image was built for another `workspace` or `agent_user`. Rebuild with `--force`. |
| `sandbox-exec: warning: running as root (uid 0); root runs are a weaker boundary` | The agent runs as root inside bubblewrap (e.g. injection with `agent_user: root`). Root keeps uid 0, so root-owned IPC endpoints still visible inside the sandbox can act outside it. Use an unprivileged user for meaningful bwrap results. |
| `network: softnet` hangs or fails | Softnet isolates VMs from the host and from each other, but needs the separate `softnet` helper ([openai/softnet](https://github.com/openai/softnet)) on `PATH`, made SUID root or allowed through passwordless sudo. Tart asks for the sudo password interactively on first use, which cannot happen while agenteval runs `tart run` in the background. Set it up once in a terminal, or keep `network: nat` (the default). Softnet has not been tested with agenteval yet. |
| Leftover VMs or containers after Ctrl-C or a crash | `uv run agenteval env cleanup` deletes every per-sample VM (`agenteval-<8 hex>`) and every Docker compose project created from `.agenteval/compose/`, including those still in use, such as a running `agenteval dev` session: run it only when nothing else is running. It never touches the image `agenteval-ubuntu-24.04`. Build leftovers (`agenteval-build-<hex>`, only after a hard kill) are not matched: find them with `tart list` and remove them with `tart delete NAME`. |
| `Tart image 'agenteval-ubuntu-24.04' not found` / `SSH key ... not found` | Run `uv run agenteval env build tart-ubuntu`. |
| `missing required environment variables: OPENROUTER_API_KEY` | Export it in this shell (step 7). The mock model needs no key: `--model mock`. |
| `missing required environment variables: GATEWAY_API_KEY, GATEWAY_BASE_URL` from `agenteval dev` with a `claude-code-subagents-*` or `claude-code-opencode-*` harness | Their default subagent model is `gateway-qwen`, which needs the gateway variables (step 7). Pass `--subagent-model`, for example `--subagent-model mock-worker` with `--model mock`, or `--subagent-model qwen38-27b`. |
| `Server disconnected without sending a response` / `APIConnectionError: Connection error.` with a `gateway-*` profile (in an `agenteval dev` OpenCode session: `Connection error.`, then OpenCode retries) | Run `uv run python scripts/check_model.py <profile>` first (step 8): it shows which step fails. Inspect calls the gateway from the host, so the **host** needs the VPN; the environment does not. The company proxy drops gateway calls with this error, so the profile needs `connection: {proxy: direct}`. The shipped `gateway-*` profiles have it; copy it into your own. `--direct` tries a direct call with any profile. DNS or TCP failing: check the VPN and the host name in `GATEWAY_BASE_URL`. TLS failing: next row. |
| `CERTIFICATE_VERIFY_FAILED` or a refused TLS handshake (`HANDSHAKE_FAILURE`, `CERTIFICATE_REQUIRED`) with the gateway | `check_model.py` shows which of the two it is. **Certificate not trusted:** the OS trust store (or the `SSL_CERT_FILE` you set) lacks the company CA. Install the CA in the OS store, or append the company CA certificate(s) (PEM) to a copy of certifi's bundle (`uv run python -m certifi` prints its path) and set `SSL_CERT_FILE` to that file in `.env`; agenteval's other HTTPS calls use it too. **Handshake refused:** the gateway wants a client certificate: set `MTLS_CERT_FILE` (and `MTLS_KEY_FILE`, `MTLS_KEY_PASSWORD`) or `MTLS_PKCS12_FILE` (and `MTLS_PKCS12_PASSWORD`; needs `uv sync --extra mtls`). The client certificate is used only for profiles with `connection`, as the gateway profiles have. See [Other providers](#other-providers). |
| `The session failed: ... has no agent_models.opencode entry` (`agenteval dev` with an `opencode-*` harness) | The OpenCode TUI needs an OpenCode model id (`provider/model`). Bridge profiles get the default `openrouter/qwen/qwen3.8-27b` when they set none; a subscription profile has none, and an `agent_models.opencode` or harness `agent_model` without a `provider/` prefix is refused. The check runs after the environment has started. |
| `run 'X' not found` / `no runs found in logs` | Run from the repository root: `logs/` and `reports/` are relative to the current directory. |
| A workspace check or capability test errors under `opencode-bwrap` | Look at the `fs.workspace_write` containment check and at the sample's error in `uv run agenteval view`. |

**Debugging inside a Tart VM.** Per-sample VMs are deleted when the sample ends. To look around
in the provisioned image, clone it under a name that cleanup does not match:

```sh
tart clone agenteval-ubuntu-24.04 agenteval-debug
tart run agenteval-debug --no-graphics &
ssh -i ~/.agenteval/ssh/id_ed25519 -o IdentitiesOnly=yes admin@"$(tart ip agenteval-debug --wait 120)"
# ... when done:
tart stop agenteval-debug && tart delete agenteval-debug
```

To work in a provisioned VM with a harness already set up (and your repo copied in), use
`agenteval dev --env tart-ubuntu --harness ... --model ...` instead; see [dev.md](dev.md).
Its `--mount live` mode shares your repo folder with `tart run --dir` and mounts it inside
the VM with virtiofs; if the agent user cannot write the share, its uid is changed to the
folder's owner for that session.
