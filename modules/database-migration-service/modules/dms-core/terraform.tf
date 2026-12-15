terraform {
  required_version = ">= 1.3.0, <= 1.17.3"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.42, <= 6.75.0"
    }
  }
}
