variable "function_name" {
  description = "Name of the Publication receiver Lambda."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,64}$", var.function_name))
    error_message = "Use a Lambda function name containing 1 to 64 letters, digits, hyphens or underscores."
  }
}

variable "artifact" {
  description = "Versioned S3 object containing the tested runtime Lambda ZIP."
  type = object({
    bucket_name      = string
    object_key       = string
    version_id       = string
    source_code_hash = string
  })
  nullable = false
}

variable "settings" {
  description = "Trusted deployment scope for a single canonical source table."
  type = object({
    account_id = string
    table_identity = object({
      environment   = string
      source        = string
      database_name = string
      schema_name   = string
      table_name    = string
    })
    profile       = string
    glue_database = string
    history = object({
      bucket_name  = string
      bucket_owner = string
      prefix       = string
      kms_key_arns = optional(set(string), [])
    })
    contract = object({
      bucket_name  = string
      bucket_owner = string
      prefix       = string
      kms_key_arns = optional(set(string), [])
    })
    published_documents = object({
      bucket_name  = string
      bucket_owner = string
      prefix       = string
      kms_key_arns = optional(set(string), [])
    })
    max_archive_bytes       = number
    reconciliation_required = bool
  })
  nullable = false

  validation {
    condition = (
      can(regex("^[0-9]{12}$", var.settings.account_id)) &&
      can(regex("^[a-z0-9_]{1,255}$", var.settings.glue_database)) &&
      trimspace(var.settings.profile) != "" &&
      alltrue([
        for value in values(var.settings.table_identity) :
        trimspace(value) != "" && trimspace(value) == value
      ]) &&
      var.settings.max_archive_bytes > 0 &&
      floor(var.settings.max_archive_bytes) == var.settings.max_archive_bytes
    )
    error_message = "Provide a valid AWS account, Glue database, table identity, profile and positive integer archive byte limit."
  }

  validation {
    condition = alltrue([
      for location in [
        var.settings.history,
        var.settings.contract,
        var.settings.published_documents,
        ] : (
        can(regex("^[0-9]{12}$", location.bucket_owner)) &&
        can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", location.bucket_name)) &&
        endswith(location.prefix, "/") &&
        alltrue([
          for part in split("/", trimsuffix(location.prefix, "/")) :
          !contains(["", ".", ".."], part)
        ]) &&
        !strcontains(location.prefix, "*") &&
        !strcontains(location.prefix, "?")
      )
    ])
    error_message = "Each S3 input requires a bucket, an account owner and a non-empty relative prefix ending in a slash without wildcards."
  }
}

variable "registry" {
  description = "Existing Ingestion Registry table and its optional customer-managed key."
  type = object({
    table_name  = string
    table_arn   = string
    kms_key_arn = optional(string)
  })
  nullable = false
}

variable "operations_kms_key_arn" {
  description = "Customer-managed KMS key for the Publication operations table."
  type        = string
  nullable    = false
}

variable "deletion_protection_enabled" {
  description = "Whether to protect the Publication operations table from deletion."
  type        = bool
  default     = true
  nullable    = false
}

variable "log_retention_days" {
  description = "Retention period for Publication Lambda logs."
  type        = number
  default     = 30
  nullable    = false
}

variable "tags" {
  description = "Tags for Publication resources."
  type        = map(string)
  default     = {}
  nullable    = false
}
