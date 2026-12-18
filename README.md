# Scripts

A collection of administration, development, Git, cloud, and platform utility
scripts. Review each script and its dependencies before running it, especially
scripts that delete files or modify system configuration.

## Legend

- `⚠️ Destructive` - Deletes data or makes significant system or remote changes.
- `🚧 WIP` - Incomplete, experimental, or known to contain unfinished behavior.
- `🔐 Elevated` - Requires root, administrator, or other privileged access.
- `🧪 Example` - Demonstration code that needs customization before use.

## Git and GitHub

- `⚠️` [`git-delete-merged-branches.sh`](git-delete-merged-branches.sh) - Opens a list of branches already merged into `main` in Neovim, then deletes the selected branches.
- [`git-pull-recursive.sh`](git-pull-recursive.sh) - Recursively finds Git repositories under a directory and fetches and pulls each one.
- [`git-remotes-recursive.sh`](git-remotes-recursive.sh) - Recursively lists Git repositories and their fetch remotes.
- [`git-status-directories.sh`](git-status-directories.sh) - Recursively reports Git repositories with uncommitted changes.
- [`github-latest-release.sh`](github-latest-release.sh) - Gets the latest GitHub release tag for a repository through the GitHub API.
- [`github-latest-tag.sh`](github-latest-tag.sh) - Finds the highest semantic-version GitHub tag, with optional prefix filtering and token authentication.
- [`hub-sync-recursive.sh`](hub-sync-recursive.sh) - Recursively fetches repositories, creates local tracking branches, and synchronizes them with the `hub` CLI.
- [`recover-git-repo.sh`](recover-git-repo.sh) - Recovers zero-byte loose Git objects from a remote after creating a full backup; preserves working files, the index, and branch references.
- `⚠️` [`tag.sh`](tag.sh) - Bumps a repository's major, minor, or patch version tag and pushes it.
- [`utils.sh`](utils.sh) - Provides the shared `is_git_repository` shell helper used by recursive Git scripts.

## GitLab

- [`gitlab-check-image-publish-time.sh`](gitlab-check-image-publish-time.sh) - Reports how long ago a GitLab container registry image tag was published.
- `🚧` [`gitlab-clone-group.sh`](gitlab-clone-group.sh) - Clones projects from a GitLab group and attempts to process its subgroups; currently a work in progress.
- [`gitlab-clone-projects-recursive.sh`](gitlab-clone-projects-recursive.sh) - Exports or reads GitLab project metadata and clones projects into their namespace directory structure.
- [`gitlab-get-project-id-from-current-repo.sh`](gitlab-get-project-id-from-current-repo.sh) - Resolves the current repository's GitLab project ID by matching its remote URL.
- [`gitlab-list-registry-images.sh`](gitlab-list-registry-images.sh) - Lists container registry tags for the current GitLab repository and reports each tag's age.
- [`python/clone-gitlab-group.py`](python/clone-gitlab-group.py) - Recursively clones a GitLab group's projects, project wikis, and subgroups.
- [`python/list-gitlab-projects.py`](python/list-gitlab-projects.py) - Lists accessible GitLab projects using `python-gitlab` and environment-based credentials.

## Storage and System Administration

- `⚠️` `🔐` [`clean-storage-safe.sh`](clean-storage-safe.sh) - Interactively reviews and cleans package caches, build artifacts, logs, temporary files, user caches, and trash.
- [`diagnose-disk-space-ubuntu.sh`](diagnose-disk-space-ubuntu.sh) - Performs a read-only Ubuntu disk-usage audit and prints possible cleanup commands.
- `⚠️` `🔐` [`expand_root_volume.sh`](expand_root_volume.sh) - Expands partition 2 and its ext4 root filesystem with `growpart` and `resize2fs`.
- [`find-backup-files.sh`](find-backup-files.sh) - Creates a report of recently modified documents, code, configuration, media, database, archive, and large files.
- `⚠️` [`rm-recursive-.gradle.sh`](rm-recursive-.gradle.sh) - Recursively deletes every `.gradle` directory below the current directory.
- `⚠️` [`rm-recursive-build.sh`](rm-recursive-build.sh) - Recursively deletes every `build` directory below the current directory.
- `⚠️` [`rm-recursive-node_modules.sh`](rm-recursive-node_modules.sh) - Recursively deletes every `node_modules` directory below the current directory.
- `⚠️` [`rm-recursive-postgres-data.sh`](rm-recursive-postgres-data.sh) - Recursively deletes every `postgres-data` directory below the current directory.
- `🔐` [`storage_diagnose.sh`](storage_diagnose.sh) - Collects disk, partition, LVM, inode, large-file, ZFS, and snapshot diagnostics into a log in `/tmp`.
- `⚠️` `🔐` [`update-apt.sh`](update-apt.sh) - Updates, upgrades, cleans, and removes unused packages on apt-based systems.
- [`zfsdash.py`](zfsdash.py) - Standalone, read-only TrueNAS SCALE/ZFS storage observability dashboard with live performance, health, snapshots, and historical metrics. See [usage below](#zfsdash).

### ZFSDash

ZFSDash v2 provides a self-contained browser dashboard for Linux-based
TrueNAS SCALE systems without third-party Python packages or external frontend
assets. It does not create or delete snapshots, change pool configuration,
or start scrubs/resilvers.

**Monitoring features**

- Per-pool and vdev read/write throughput, IOPS, and request sizes.
- Dataset/ZVOL I/O and physical-disk throughput, latency, queue depth, and
  approximate utilization (distinct measurement layers).
- Pool health, capacity, fragmentation, per-pool scrub/resilver progress,
  ZFS errors, and SMART/temperature information where available.
- Snapshot inventory, per-dataset space consumption, protection coverage,
  configured periodic tasks, retention, predicted next execution, live
  countdowns, and an upcoming snapshot timeline.
- ARC, CPU, memory, Linux pressure stall information (PSI), and network
  throughput; optional advanced diagnostic reports.
- Independent background sampling, bounded recent-history graphs, collector
  freshness/error indicators, event summaries, light/dark mode, optional
  SQLite history and Prometheus exposition.

**Requirements and startup**

Python 3.10+ and access to the host's existing ZFS and Linux statistics.
Optional TOML configuration requires Python 3.11+. TrueNAS task details
require `midclt`; SMART requires `smartctl` and suitable read permissions.
Unavailable or restricted collectors are reported rather than requiring
additional packages to be installed in the TrueNAS base OS.

Run from a persistent location on the TrueNAS host:

```sh
python3 zfsdash.py --check
python3 zfsdash.py
```

By default, the dashboard serves HTTP on `127.0.0.1:8787`. From a workstation,
forward the port over SSH (replace the example user and host):

```sh
ssh -L 8787:127.0.0.1:8787 user@truenas-host
```

Open [http://localhost:8787](http://localhost:8787). To test alongside an
existing instance, specify another port using `--port 8788` and adjust the
tunnel accordingly. The v2 default is loopback rather than the previous
all-interface bind. Use `--host <management-interface-IP>` only behind
appropriate access controls or an authenticated HTTPS reverse proxy. The
application does not provide built-in authentication or TLS; do not expose
it directly to the internet. Use least-privilege read access, not a publicly
accessible privileged web server.

**Optional configuration**

Create a local `zfsdash.toml` file (example; omitted keys use defaults):

```toml
host = "127.0.0.1"
port = 8787
fast_interval = 1
health_interval = 5
inventory_interval = 60
smart_interval = 180
advanced_interval = 60
history_seconds = 3600
history_max_points = 100000
capacity_warn = 80
capacity_critical = 90
snapshot_grace_minutes = 15
smart = true
advanced = true
prometheus = false
history_db = ""
```

```sh
python3 zfsdash.py --config zfsdash.toml
```

An empty `history_db` keeps history in RAM. To enable persistence, set it to
an SQLite file in an existing persistent, access-controlled dataset directory.
History is bounded by age and row/point counts, so large inventories may
retain less than the configured duration. Enable `prometheus = true` to
expose the read-only `/metrics` endpoint to an authorized scraper.

**Read-only API**

| Endpoint | Purpose |
| --- | --- |
| `/api/status` | Pool status, scans and raw ZFS status |
| `/api/metrics` | Latest collected metrics |
| `/api/health` | Collector health and freshness |
| `/api/inventory` | Pool, dataset and disk inventory |
| `/api/history` | Recent metric samples (e.g. `?group=pool&id=pool_0&seconds=300`) |
| `/api/snapshots` | Searchable, paginated snapshot inventory |
| `/api/snapshot-tasks` | Snapshot schedule and coverage |
| `/api/snapshot-timeline` | Upcoming predicted executions |
| `/api/events` | Recent events and warnings |
| `/metrics` | Optional Prometheus text exposition |

**Limitations:** Snapshot countdowns predict eligible execution using host
timezone and cron/window rules; they are not guarantees of snapshot creation.
Unusual schedules and DST behavior must be checked against the installed
TrueNAS scheduler. Advanced workload attribution, normalized histograms,
alert notifications, capacity forecasting and tiered historical aggregation
are incomplete. Parser, scheduler and HTTP fixture tests passed for the v2
release; live TrueNAS integration, permissions, and collected values still
require verification on the target host.


## Docker, Cloud, and Deployment

- [`docker-debug-container.sh`](docker-debug-container.sh) - Starts a Docker image interactively with `/bin/sh` as its entrypoint and removes the container afterward.
- [`docker-list-tags-remote.sh`](docker-list-tags-remote.sh) - Lists Docker Hub tags for an image, optionally filtering them by text.
- `⚠️` `🔐` `🧪` [`example-deploy.sh`](example-deploy.sh) - Example installer that clones or updates HeavyScript to its latest tag and creates a command wrapper.
- `⚠️` [`gcp-subnets-enable-flow-logs.sh`](gcp-subnets-enable-flow-logs.sh) - Enables VPC Flow Logs on every subnet in the active Google Cloud project.

## Networking

- [`get-ip-from-domain-names.sh`](get-ip-from-domain-names.sh) - Reads domain names from a file and prints the IP addresses returned by `dig`.
- [`http-wait.sh`](http-wait.sh) - Polls an HTTP host until it becomes reachable.
- [`ssh-wait.sh`](ssh-wait.sh) - Retries an SSH connection until the target becomes reachable.

## Development Utilities

- [`combine-md.sh`](combine-md.sh) - Combines Markdown files in the current directory into `combined.md`, adding a heading for each source file.
- `🧪` [`generate-pdf-from-tex.ps1`](generate-pdf-from-tex.ps1) - Runs `pdflatex` in a TeX Live Docker container to generate a PDF from `week_8.tex`.
- `🧪` [`is-command-in-path.sh`](is-command-in-path.sh) - Demonstrates checking whether a configured command, currently `cargo`, exists in `PATH`.
- [`python-run-on-change.sh`](python-run-on-change.sh) - Uses `fswatch` to rerun a Python file whenever it changes.
- [`Watch-Command.ps1`](Watch-Command.ps1) - Defines a PowerShell function that repeatedly runs a command at a configurable interval.

## Platform Setup

- [`bash-3-version-check-mac.sh`](bash-3-version-check-mac.sh) - Prints the version of macOS's system Bash.
- [`bash-5-version-check-mac.sh`](bash-5-version-check-mac.sh) - Prints the version of Bash installed at `/usr/local/bin/bash`.
- [`java_home.sh`](java_home.sh) - Defines macOS shell functions for switching `JAVA_HOME` between common JDK versions.
- [`macos/ruby/chruby_local.sh`](macos/ruby/chruby_local.sh) - Installs `chruby` under the current user's home directory and configures shell startup files.
- [`macos/ruby/ruby-install_local.sh`](macos/ruby/ruby-install_local.sh) - Installs `ruby-install` locally and uses it to install the latest stable Ruby.
- `⚠️` `🔐` [`setup-kali.sh`](setup-kali.sh) - Bootstraps a Kali Linux installation with packages, tools, shell configuration, Ghidra, and security utilities.

## Windows and Active Directory

- `🚧` [`Monitor-ADGroupChanges.ps1`](Monitor-ADGroupChanges.ps1) - Compares current Active Directory group membership with saved CSV state and reports additions and removals; includes work-in-progress code.

## Browser Tools

- [`tampermonkey/edx-download-transcripts.js`](tampermonkey/edx-download-transcripts.js) - Tampermonkey userscript that adds an edX button for downloading a video's transcript as text.
