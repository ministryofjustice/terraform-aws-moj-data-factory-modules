variable "function_name" {
  description = "Name of the batch controller Lambda."
  type        = string
  nullable    = false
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

variable "service_context" {
  description = "Scope used to resolve and validate pinned ingestions."
  type = object({
    environment   = string
    account_id    = string
    region        = string
    source        = string
    database_name = string
  })
  nullable = false
}

variable "registry" {
  description = "Ingestion Registry table and its encryption key."
  type = object({
    table_name  = string
    kms_key_arn = string
  })
  nullable = false
}

variable "published_documents" {
  description = "Versioned deployment documents and component catalogs the controller can read."
  type = object({
    bucket_name  = string
    bucket_owner = string
    prefix       = string
    kms_key_arns = optional(set(string), [])
  })
  nullable = false
}

variable "component_targets" {
  description = "Published Lambda version ARNs the controller may invoke, keyed by component."
  type        = map(list(string))
  nullable    = false

  validation {
    condition = (
      length(var.component_targets) > 0 &&
      alltrue([
        for arns in values(var.component_targets) :
        length(arns) > 0 && length(distinct(arns)) == length(arns)
      ])
    )
    error_message = "Configure at least one component with a non-empty list of unique target ARNs."
  }
}

variable "reconciliation_required" {
  description = "Whether publication requires a successful reconciliation stage."
  type        = bool
  default     = false
  nullable    = false
}

variable "log_retention_days" {
  description = "Retention in days for batch controller logs."
  type        = number
  default     = 30
  nullable    = false
}

variable "tags" {
  description = "Tags applied to the batch controller resources."
  type        = map(string)
  default     = {}
  nullable    = false
}
