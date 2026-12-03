variable "publication_runtimes" {
  description = "Optional Publication receiver settings for one canonical table per source service."
  type = map(object({
    schema_name            = string
    table_name             = string
    profile                = string
    glue_database          = string
    max_archive_bytes      = number
    operations_kms_key_arn = string
  }))
  default  = {}
  nullable = false

  validation {
    condition = alltrue([
      for service, settings in var.publication_runtimes : try(
        contains(var.batch_controller_services, service) &&
        contains(keys(var.processing_runtimes), service) &&
        length([
          for table in var.raw_history_runtimes[service].tables : table
          if table.schema_name == settings.schema_name &&
          table.table_name == settings.table_name
        ]) == 1 &&
        anytrue(flatten([
          for artifact in values(var.compiled_artifacts) : [
            for group in values(artifact.runtime_configuration.task_groups) : [
              for table in group.tables :
              table.schema_name == settings.schema_name &&
              table.table_name == settings.table_name &&
              try(table.publication_profile, null) == settings.profile
            ]
          ]
          if artifact.runtime_configuration.source == service
        ])),
        false
      )
    ])
    error_message = "Each Publication receiver requires batch control, Processing, exactly one matching Raw History table and a matching table and Publication profile in compiled configuration."
  }
}

variable "retained_publication_receiver_versions" {
  description = "Additional numbered Publication Lambda versions that the batch controller may invoke, keyed by source service."
  type        = map(set(string))
  default     = {}
  nullable    = false

  validation {
    condition = alltrue(flatten([
      for service, versions in var.retained_publication_receiver_versions : [
        contains(keys(var.publication_runtimes), service),
        alltrue([
          for version in versions : can(regex("^[1-9][0-9]*$", version))
        ]),
      ]
    ]))
    error_message = "Retained Publication receivers must belong to a configured Publication service and use positive numeric Lambda versions."
  }
}

locals {
  publication_history_tables = {
    for service, settings in var.publication_runtimes :
    service => one([
      for table in try(var.raw_history_runtimes[service].tables, []) : table
      if table.schema_name == settings.schema_name &&
      table.table_name == settings.table_name
    ])
    if contains(keys(local.service_artifacts), service)
  }
}

module "publication" {
  for_each = local.publication_history_tables

  source = "../publication-runtime"

  function_name = "${substr(var.name_prefix, 0, 17)}-${substr(each.key, 0, 16)}-pub-${substr(sha256(each.key), 0, 12)}"
  artifact      = var.artifact

  registry = merge(var.registry, {
    kms_key_arn = var.registry_kms_key_arn
  })

  settings = {
    account_id = data.aws_caller_identity.current.account_id

    table_identity = {
      environment   = local.service_artifacts[each.key].runtime_configuration.environment
      source        = each.key
      database_name = local.service_artifacts[each.key].runtime_configuration.source_endpoint.database_name
      schema_name   = var.publication_runtimes[each.key].schema_name
      table_name    = var.publication_runtimes[each.key].table_name
    }

    profile       = var.publication_runtimes[each.key].profile
    glue_database = var.publication_runtimes[each.key].glue_database

    history = {
      bucket_name  = var.raw_history_runtimes[each.key].history_bucket.bucket_name
      bucket_owner = var.raw_history_runtimes[each.key].history_bucket.bucket_owner
      prefix       = each.value.history_prefix
      kms_key_arns = [var.raw_history_runtimes[each.key].history_bucket.kms_key_arn]
    }

    contract            = each.value.contract_location
    published_documents = var.runtime_settings[each.key].published_documents

    max_archive_bytes       = var.publication_runtimes[each.key].max_archive_bytes
    reconciliation_required = false
  }

  operations_kms_key_arn = var.publication_runtimes[each.key].operations_kms_key_arn
  log_retention_days     = var.log_retention_days
  tags                   = var.tags
}

output "publication_runtimes" {
  description = "Publication receiver targets by source service and compiled Publication profile."

  value = {
    for service, runtime in module.publication :
    service => {
      qualified_function_arn = runtime.qualified_function_arn
      component_targets = {
        (var.publication_runtimes[service].profile) = {
          kind = "lambda"
          arn  = runtime.qualified_function_arn
        }
      }
    }
  }
}
