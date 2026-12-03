resource "aws_cloudwatch_log_group" "batch" {
  name              = "/aws/lambda/${var.function_name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_lambda_function" "batch" {
  function_name = var.function_name
  role          = aws_iam_role.batch.arn

  package_type  = "Zip"
  runtime       = "python3.12"
  handler       = "dms_runtime.batch_bootstrap.lambda_handler"
  architectures = ["x86_64"]

  s3_bucket         = var.artifact.bucket_name
  s3_key            = var.artifact.object_key
  s3_object_version = var.artifact.version_id
  source_code_hash  = var.artifact.source_code_hash

  publish     = true
  timeout     = 60
  memory_size = 256

  environment {
    variables = {
      RUNTIME_ENVIRONMENT             = var.service_context.environment
      RUNTIME_ACCOUNT_ID              = var.service_context.account_id
      RUNTIME_SOURCE                  = var.service_context.source
      RUNTIME_DATABASE_NAME           = var.service_context.database_name
      INGESTION_REGISTRY_TABLE_NAME   = var.registry.table_name
      PUBLISHED_DOCUMENT_BUCKET       = var.published_documents.bucket_name
      PUBLISHED_DOCUMENT_BUCKET_OWNER = var.published_documents.bucket_owner
      PUBLISHED_DOCUMENT_PREFIX       = var.published_documents.prefix
      BATCH_CONTEXT_VERSION           = "1"
      BATCH_COMPONENT_TARGETS         = jsonencode(var.component_targets)
      BATCH_RECONCILIATION_REQUIRED   = tostring(var.reconciliation_required)
    }
  }

  lifecycle {
    precondition {
      condition = (
        length(setsubtract(toset(keys(var.component_targets)), toset(["processing", "raw_history", "publication"]))) == 0 &&
        length(jsonencode(var.component_targets)) <= 2048 &&
        alltrue([
          for arn in local.component_target_arns :
          can(regex(
            "^arn:${local.partition}:lambda:${var.service_context.region}:${var.service_context.account_id}:function:[A-Za-z0-9_-]{1,64}:[1-9][0-9]*$",
            arn,
          ))
        ])
      )
      error_message = "Use processing, raw_history or publication targets with numbered Lambda versions in the service account and region. The target map must fit within 2048 bytes."
    }

    precondition {
      condition = (
        endswith(var.published_documents.prefix, "/") &&
        alltrue([
          for part in split("/", trimsuffix(var.published_documents.prefix, "/")) :
          !contains(["", ".", ".."], part)
        ]) &&
        !strcontains(var.published_documents.prefix, "*") &&
        !strcontains(var.published_documents.prefix, "?")
      )
      error_message = "The published document prefix must be a relative directory ending in '/' without wildcards."
    }
  }

  depends_on = [aws_iam_role_policy.batch]

  tags = var.tags
}
