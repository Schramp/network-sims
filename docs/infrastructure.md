# Infrastructure: short-lived compute

Status: draft.

## Need

The control host (small, always on) holds the data and runs ingest. Fitting, simulation over large areas and ray tracing (Sionna RT) need far more CPU, RAM and a GPU, but only for hours at a time. So: **spin up a worker, run the batch, collect results, destroy the worker.**

## Approach

- **Infrastructure as code** with Terraform (or OpenTofu, its open-source fork with the same syntax) in `infra/digitalocean/`.
- **Provider**: DigitalOcean, current `digitalocean/digitalocean` provider version, pinned.
- **Worker**: one GPU droplet (size and region as variables; EU region preferred for data protection, subject to GPU availability), or a CPU-optimised droplet when no GPU is needed.
- **Bootstrap**: cloud-init installs Docker + NVIDIA container toolkit (or uses DigitalOcean's GPU base image with drivers), pulls the component images, starts the compose profile for the job.
- **Data in / out**: over SSH (rsync) from / to the control host, or via a private, encrypted object-storage bucket (S3 API). Only the inputs a job needs go to the worker.
- **Teardown**: `terraform destroy` at job end. A watchdog on the control host destroys any worker older than its TTL (cost and data-exposure safety net). No API token is placed on the worker.

```
control host                                   cloud (short-lived)
────────────                                   ───────────────────
make job JOB=calibrate PROFILE=…
  terraform apply ───────────────────────────► GPU droplet + firewall (SSH from control host only)
  rsync inputs ──────────────────────────────► /work
  ssh: docker compose run job ───────────────► simulators, fits
  rsync results ◄──────────────────────────── /work/out
  terraform destroy ─────────────────────────► (gone, disks deleted)
watchdog (cron): destroy workers past TTL
```

## Secrets

- API token only from the environment (`DIGITALOCEAN_TOKEN`), never in `.tf` files, tfvars in git, or on the worker.
- SSH: a dedicated key pair for workers; the private key stays on the control host (agent or file with 0600), referenced by path, never inlined in `.tf`.
- Terraform state (contains IPs and resource IDs) stays on the control host; `*.tfstate*`, `.terraform/`, `*.tfvars` are gitignored.

## Data protection

- Measurement data shows where survey devices travelled; treat as sensitive. Encrypted transport, firewall restricted to the control host, no snapshots or backups of workers, volumes deleted on destroy.
- **Case data** (CDRs, operator cell lists) is a separate question: the architecture principle says case data stays in the deployment. Running case simulations on cloud workers needs an explicit decision (and probably the case owner's approval). Until then the cloud is used for the calibration and validation lane only.

## Open points

- GPU droplet sizes and regions available at run time (check before first use; EU availability may be limited).
- Whether the control host itself stays the always-on part of the platform (orchestrator, case store, UI) or only a data and job host.

## Code deployment

- This repository holds all code: infrastructure (OpenTofu, scripts), component sources, compose files.
- **Control host** receives the infra part (`infra/`) and runs OpenTofu, `worker.sh` and the watchdog.
- **Workers** receive the runtime part (compose files, job scripts) and pull component images.
- **Docker images** are built by GitHub Actions on push and published to a container registry (GitHub Container Registry); workers only pull. Images contain code only, never data.
- Requires pushing the repo to GitHub (currently held back by decision).

## Name for the GUI (planned)

When a worker runs the GUI, point `networkgui.schramp.com` at it via the DNS provider's API (name.com, as in the existing control-host scripts), and remove or park the record on `down`. Before exposing the GUI under a public name: TLS, authentication, and preferably an IP allowlist, because case data passes through it.

## GUI access (planned)

```
browser ──https──► Caddy (TLS, Let's Encrypt) ──► oauth2-proxy (Google login + email allowlist) ──► GUI + API
```

- oauth2-proxy (MIT, upstream image) guards GUI and API alike; nothing reaches the app without a Google login from an allowlisted address.
- Google OAuth client (web application) with redirect URI `https://<gui-host>/oauth2/callback`, scopes `openid email`, consent screen in testing mode with test users.
- Client ID / secret and the allowlist live on the control host (mode 600) and reach the worker as environment variables; never in git.

## Usage (implemented: `infra/`)

On the control host (OpenTofu in `~/bin/tofu`; token in `~/.config/network-sims/do_token`, mode 600, or `$DIGITALOCEAN_TOKEN`; dedicated key `~/.ssh/network_sims_worker`):

```
infra/scripts/worker.sh up [size] [image] [ttl] # default s-1vcpu-1gb / ubuntu-24-04-x64 / 4 h; waits for cloud-init
infra/scripts/worker.sh extend [hours]       # rolling: keep alive until [hours] (default 4) from now; run while developing
infra/scripts/worker.sh ssh [cmd...]
infra/scripts/worker.sh status
infra/scripts/worker.sh down
infra/scripts/worker.sh watchdog            # cron every 15 min on the control host: deletes network-sims droplets older than their TTL tag
```

Test 2026-12-24 (s-1vcpu-1gb, ams3): created in ~35 s, cloud-init + Docker ready, `hello-world` ran, SSH closed from outside the control host, destroyed with nothing left behind.

CPU first (decision 2026-12-24): default worker sizes `s-8vcpu-16gb` ($0.143/h) or `s-8vcpu-32gb-amd` ($0.25/h) in ams3. All shortlisted simulators run on CPU; GPU only if Sionna RT on CPU proves too slow.

GPU: the account's size list showed only `gpu-4000adax1-20gb` (RTX 4000 Ada, $0.76/h) and no regions with capacity. GPU access may have to be requested from DigitalOcean before GPU workers can be created.

## Network exposure (rule: everything internal)

No component API is reachable from the internet. Layers:

1. **Cloud firewall** (DigitalOcean, outside the droplet, set by OpenTofu): inbound only TCP 22 from the control host's IP. Everything else is dropped before it reaches the droplet. Docker's habit of opening published ports in the host's iptables cannot bypass it. Checked from outside on 2026-12-24: ports 22, 5432, 8000–8002 all filtered.
2. **Docker**: services talk over the compose network; published ports bind to `127.0.0.1` only (`deploy/compose.yaml`). Postgres publishes no port at all.
3. **Access for us**: SSH via the control host (`worker.sh ssh`), port forwards over that SSH session for debugging.
4. **Auth inside**: worker endpoints of the orchestrator (`/queue/claim`, heartbeat, complete) require a bearer token (`ORCH_WORKER_TOKEN`); secrets live in `deploy/.env` (gitignored), generated per deployment.
5. **Later, the GUI**: the only public entry will be Caddy (TLS) → oauth2-proxy (Google SSO, allowlist) → web UI / API. Opening 443 in the cloud firewall happens only together with that, never for a bare component.
6. **Later, remote workers**: workers on other droplets reach the orchestrator and store over the DigitalOcean private VPC network (or an SSH/WireGuard tunnel), never over public ports.
