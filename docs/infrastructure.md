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
