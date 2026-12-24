terraform {
  required_version = ">= 1.6"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "~> 2.0"
    }
  }
}

# Token comes from the DIGITALOCEAN_TOKEN environment variable, never from a file in git.
provider "digitalocean" {}
