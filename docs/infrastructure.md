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

## Usage (implemented: `infra/`)

On the control host (OpenTofu in `~/bin/tofu`; token in `~/.config/network-sims/do_token`, mode 600, or `$DIGITALOCEAN_TOKEN`; dedicated key `~/.ssh/network_sims_worker`):

```
infra/scripts/worker.sh up [size] [image]   # default s-1vcpu-1gb / ubuntu-24-04-x64; waits for cloud-init
infra/scripts/worker.sh ssh [cmd...]
infra/scripts/worker.sh status
infra/scripts/worker.sh down
infra/scripts/worker.sh watchdog            # cron every 15 min on the control host: deletes network-sims droplets older than their TTL tag
```

Test 2026-12-24 (s-1vcpu-1gb, ams3): created in ~35 s, cloud-init + Docker ready, `hello-world` ran, SSH closed from outside the control host, destroyed with nothing left behind.

CPU first (decision 2026-12-24): default worker sizes `s-8vcpu-16gb` ($0.143/h) or `s-8vcpu-32gb-amd` ($0.25/h) in ams3. All shortlisted simulators run on CPU; GPU only if Sionna RT on CPU proves too slow.

GPU: the account's size list showed only `gpu-4000adax1-20gb` (RTX 4000 Ada, $0.76/h) and no regions with capacity. GPU access may have to be requested from DigitalOcean before GPU workers can be created.
