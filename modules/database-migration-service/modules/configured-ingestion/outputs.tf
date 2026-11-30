output "deployments" {
  description = "Compiled artifacts, deployed bindings and runtime references indexed by source/extraction-generation."
  sensitive   = true

  value = {
    for key, artifact in var.compiled_artifacts : key => {
      compiled_artifact   = artifact
      deployment_bindings = module.service[key].deployment_bindings
      contract_catalog    = lookup(var.contract_catalogs, key, null)

      runtime = {
        function_name = module.runtime[
          artifact.runtime_configuration.source
        ].function_name

        function_arn = module.runtime[
          artifact.runtime_configuration.source
        ].function_arn

        execution_role_arn = module.runtime[
          artifact.runtime_configuration.source
        ].execution_role_arn

        log_group_name = module.runtime[
          artifact.runtime_configuration.source
        ].log_group_name
      }
    }
  }
}

output "retained_inventory" {
  description = "Reviewed compiler artifacts to retain unchanged when preparing another generation."
  sensitive   = true

  value = {
    compiled_artifacts = var.compiled_artifacts
  }
}

output "raw_history_runtimes" {
  description = "Raw History receivers, immutable configuration references and published component targets keyed by service."

  value = local.raw_history_runtime_outputs
}

output "processing_runtimes" {
  description = "Published Processing receiver targets keyed by configured service."

  value = {
    for service, runtime in module.processing :
    service => {
      qualified_function_arn = runtime.qualified_function_arn

      component_targets = {
        standard = {
          kind = "lambda"
          arn  = runtime.qualified_function_arn
        }
      }
    }
  }
}

output "batch_controllers" {
  description = "Published batch controller ARNs keyed by configured service."

  value = {
    for service, controller in module.batch_controller :
    service => {
      qualified_function_arn = controller.qualified_function_arn
    }
  }
}
