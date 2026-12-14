terraform {
  required_version = ">= 1.6.0, <= 1.17.3"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0, <= 6.75.0"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0, <= 4.4.2"
    }
  }
}
