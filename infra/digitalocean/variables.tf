variable "name" {
  description = "Worker name (also used as tag suffix)."
  type        = string
  default     = "network-sims-worker"
}

variable "region" {
  description = "DigitalOcean region. EU preferred for data protection."
  type        = string
  default     = "ams3"
}

variable "size" {
  description = "Droplet size slug, e.g. s-1vcpu-1gb (test), c-8 (CPU), gpu-h100x1-80gb (GPU)."
  type        = string
  default     = "s-1vcpu-1gb"
}

variable "image" {
  description = "Image slug. Use a GPU base image for GPU sizes."
  type        = string
  default     = "ubuntu-24-04-x64"
}

variable "ssh_public_key_path" {
  description = "Public half of the dedicated worker key."
  type        = string
  default     = "~/.ssh/network_sims_worker.pub"
}

variable "control_host_cidrs" {
  description = "Addresses allowed to SSH into the worker (the control host)."
  type        = list(string)
}

variable "ttl_hours" {
  description = "Watchdog destroys the worker after this many hours."
  type        = number
  default     = 4
}
