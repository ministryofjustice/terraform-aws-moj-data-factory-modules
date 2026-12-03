module "batch_controller" {
  for_each = {
    for service, artifact in local.service_artifacts :
    service => artifact
    if contains(var.batch_controller_services, service) && contains(keys(var.processing_runtimes), service)
  }

  source = "../batch-controller"

  function_name = "${var.name_prefix}-${each.key}-batch"

  service_context = {
    environment   = each.value.runtime_configuration.environment
    account_id    = data.aws_caller_identity.current.account_id
    region        = each.value.runtime_configuration.region
    source        = each.key
    database_name = each.value.runtime_configuration.source_endpoint.database_name
  }

  artifact = var.artifact

  registry = {
    table_name  = var.registry.table_name
    kms_key_arn = var.registry_kms_key_arn
  }

  published_documents = var.runtime_settings[each.key].published_documents

  component_targets = merge(
    {
      processing = distinct(concat(
        [module.processing[each.key].qualified_function_arn],
        [
          for version in sort(tolist(lookup(var.retained_processing_receiver_versions, each.key, toset([])))) :
          replace(module.processing[each.key].qualified_function_arn, "/:[0-9]+$/", ":${version}")
        ]
      ))
    },
    {
      for service, runtime in module.raw_history :
      "raw_history" => [runtime.qualified_function_arn]
      if service == each.key
    },
    {
      for service, runtime in module.publication :
      "publication" => distinct(concat(
        [runtime.qualified_function_arn],
        [
          for version in sort(tolist(lookup(var.retained_publication_receiver_versions, service, toset([])))) :
          replace(runtime.qualified_function_arn, "/:[0-9]+$/", ":${version}")
        ]
      ))
      if service == each.key
    },
  )

  log_retention_days = var.log_retention_days
  tags               = var.tags
}
