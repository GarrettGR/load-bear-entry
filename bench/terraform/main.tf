terraform {
  required_version = ">= 1.5"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "~> 2.0"
    }
  }
}

provider "digitalocean" {}

variable "run_id" {
  type = string
  validation {
    condition     = can(regex("^load-bear-[0-9]{8}-[0-9]{6}-[0-9]+$", var.run_id))
    error_message = "run_id must look like load-bear-YYYYmmdd-HHMMSS-N."
  }
}
variable "region" {
  type    = string
  default = "nyc1"
}
variable "bench_size" {
  type = string
}
variable "image" {
  type    = string
  default = "ubuntu-24-04-x64"
}
variable "ssh_public_key" {
  type        = string
  description = "Per-run key. The controller uses it, and load generator 0 uses it to reset the database."
}
variable "admin_ssh_key_fingerprints" {
  type        = list(string)
  default     = []
  description = "Organizer keys saved in DigitalOcean, for debugging (the droplet runs untrusted code; a public key there is harmless)."
}
variable "pr" {
  type    = string
  default = ""
}
variable "lockdown" {
  type    = bool
  default = false
}
variable "project_name" {
  type    = string
  default = "Load Bear"
}

data "digitalocean_vpc" "shared" {
  name = "load-bear-${var.region}"
}

data "digitalocean_project" "load_bear" {
  name = var.project_name
}

locals {
  tags = compact(["load-bear", "load-bear-bench", var.run_id, var.pr == "" ? "" : "load-bear-pr-${var.pr}"])
  peers = ["load-bear-loadgen", "load-bear-controller"]
}

resource "digitalocean_ssh_key" "run" {
  name       = var.run_id
  public_key = var.ssh_public_key
}

resource "digitalocean_droplet" "bench" {
  name       = "${var.run_id}-bench"
  image      = var.image
  size       = var.bench_size
  region     = var.region
  vpc_uuid   = data.digitalocean_vpc.shared.id
  ssh_keys   = concat([digitalocean_ssh_key.run.fingerprint], var.admin_ssh_key_fingerprints)
  tags       = local.tags
  monitoring = false
}

resource "digitalocean_project_resources" "bench" {
  project   = data.digitalocean_project.load_bear.id
  resources = [digitalocean_droplet.bench.urn]
}

resource "digitalocean_firewall" "bench" {
  name        = var.run_id
  droplet_ids = [digitalocean_droplet.bench.id]

  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = local.peers
  }
  inbound_rule {
    protocol    = "tcp"
    port_range  = "80"
    source_tags = ["load-bear-loadgen"]
  }
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.peers
  }

  # before lockdown: anywhere (install.sh needs package mirrors etc.)
  # after lockdown: only the load generators and controller
  dynamic "outbound_rule" {
    for_each = ["tcp", "udp"]
    content {
      protocol              = outbound_rule.value
      port_range            = "1-65535"
      destination_addresses = var.lockdown ? [] : ["0.0.0.0/0", "::/0"]
      destination_tags      = var.lockdown ? local.peers : []
    }
  }
  outbound_rule {
    protocol              = "icmp"
    destination_addresses = var.lockdown ? [] : ["0.0.0.0/0", "::/0"]
    destination_tags      = var.lockdown ? local.peers : []
  }
}

output "bench_private_ip" { value = digitalocean_droplet.bench.ipv4_address_private }
