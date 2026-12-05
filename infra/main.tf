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

variable "region" {
  type    = string
  default = "nyc1"
}
variable "controller_size" {
  type    = string
  default = "s-1vcpu-1gb"
}
variable "admin_ssh_key_fingerprints" {
  type        = list(string)
  default     = []
  description = "SSH keys already saved in DigitalOcean (MD5 fingerprints) that may log into every droplet."
}
variable "admin_ssh_public_key" {
  type        = string
  default     = ""
  description = "Alternatively, a public key to register as load-bear-admin."
}
variable "controller_ssh_public_key" {
  type        = string
  description = "The controller's key; load generators and benchmark droplets accept it."
}
variable "admin_cidrs" {
  type        = list(string)
  description = "Where you SSH into the controller from."
}
variable "project_name" {
  type    = string
  default = "Load Bear"
}
variable "create_project" {
  type        = bool
  default     = true
  description = "false if a project with this name already exists (it's then looked up)."
}

resource "digitalocean_project" "load_bear" {
  count       = var.create_project ? 1 : 0
  name        = var.project_name
  description = "Load Bear hackathon: benchmark controller, load generators and per-run benchmark droplets"
  purpose     = "Service or API"
  environment = "Production"
}

data "digitalocean_project" "existing" {
  count = var.create_project ? 0 : 1
  name  = var.project_name
}

locals {
  project_id = var.create_project ? digitalocean_project.load_bear[0].id : data.digitalocean_project.existing[0].id
}

resource "digitalocean_tag" "all" {
  for_each = toset(["load-bear", "load-bear-controller", "load-bear-loadgen", "load-bear-bench"])
  name     = each.value
}

resource "digitalocean_vpc" "shared" {
  name        = "load-bear-${var.region}"
  region      = var.region
  description = "Load Bear: controller, load generators and benchmark droplets"
}

resource "digitalocean_ssh_key" "admin" {
  count      = var.admin_ssh_public_key == "" ? 0 : 1
  name       = "load-bear-admin"
  public_key = var.admin_ssh_public_key
}

locals {
  admin_keys = concat(var.admin_ssh_key_fingerprints, digitalocean_ssh_key.admin[*].fingerprint)
}

resource "digitalocean_ssh_key" "controller" {
  name       = "load-bear-controller"
  public_key = var.controller_ssh_public_key
}

resource "digitalocean_droplet" "controller" {
  name     = "load-bear-controller"
  image    = "ubuntu-24-04-x64"
  size     = var.controller_size
  region   = var.region
  vpc_uuid = digitalocean_vpc.shared.id
  ssh_keys = local.admin_keys
  tags     = [digitalocean_tag.all["load-bear"].id, digitalocean_tag.all["load-bear-controller"].id]

  lifecycle {
    precondition {
      condition     = length(local.admin_keys) > 0
      error_message = "Set admin_ssh_key_fingerprints or admin_ssh_public_key, or you can't log in."
    }
  }
  monitoring = true
}

resource "digitalocean_project_resources" "controller" {
  project   = local.project_id
  resources = [digitalocean_droplet.controller.urn]
}

resource "digitalocean_firewall" "controller" {
  name = "load-bear-controller"
  tags = [digitalocean_tag.all["load-bear-controller"].id]

  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = var.admin_cidrs
  }
  dynamic "outbound_rule" {
    for_each = ["tcp", "udp"]
    content {
      protocol              = outbound_rule.value
      port_range            = "1-65535"
      destination_addresses = ["0.0.0.0/0", "::/0"]
    }
  }
  outbound_rule {
    protocol              = "icmp"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}

resource "digitalocean_firewall" "loadgen" {
  name = "load-bear-loadgen"
  tags = [digitalocean_tag.all["load-bear-loadgen"].id]

  # The controller drives them; load generator 0 drives the others.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = [digitalocean_tag.all["load-bear-controller"].id, digitalocean_tag.all["load-bear-loadgen"].id]
  }
  inbound_rule {
    protocol    = "icmp"
    source_tags = [digitalocean_tag.all["load-bear-controller"].id, digitalocean_tag.all["load-bear-loadgen"].id]
  }
  dynamic "outbound_rule" {
    for_each = ["tcp", "udp"]
    content {
      protocol              = outbound_rule.value
      port_range            = "1-65535"
      destination_addresses = ["0.0.0.0/0", "::/0"]
    }
  }
  outbound_rule {
    protocol              = "icmp"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}

output "controller_ip" { value = digitalocean_droplet.controller.ipv4_address }
output "controller_private_ip" { value = digitalocean_droplet.controller.ipv4_address_private }
output "vpc" { value = digitalocean_vpc.shared.name }
