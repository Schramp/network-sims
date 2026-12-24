locals {
  tags = ["network-sims", "network-sims-ttl-${var.ttl_hours}h"]
}

resource "digitalocean_ssh_key" "worker" {
  name       = "${var.name}-key"
  public_key = file(pathexpand(var.ssh_public_key_path))
}

resource "digitalocean_droplet" "worker" {
  name      = var.name
  region    = var.region
  size      = var.size
  image     = var.image
  ssh_keys  = [digitalocean_ssh_key.worker.id]
  tags      = local.tags
  user_data = file("${path.module}/cloud-init.yaml")

  lifecycle {
    ignore_changes = [user_data, tags]
  }
}

resource "digitalocean_firewall" "worker" {
  name        = "${var.name}-fw"
  droplet_ids = [digitalocean_droplet.worker.id]

  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = var.control_host_cidrs
  }

  outbound_rule {
    protocol              = "tcp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
  outbound_rule {
    protocol              = "udp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
  outbound_rule {
    protocol              = "icmp"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}
