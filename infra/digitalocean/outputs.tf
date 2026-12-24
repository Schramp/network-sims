output "ipv4" {
  value = digitalocean_droplet.worker.ipv4_address
}

output "created_at" {
  value = digitalocean_droplet.worker.created_at
}
