data "aws_partition" "current" {}

data "aws_region" "current" {}

data "aws_caller_identity" "current" {}

locals {
  partition = data.aws_partition.current.partition
  region    = data.aws_region.current.region
  account   = data.aws_caller_identity.current.account_id

  glue_arn_prefix  = "arn:${local.partition}:glue:${local.region}:${local.account}"
  glue_database    = var.settings.glue_database
  dynamodb_service = "dynamodb.${local.region}.${data.aws_partition.current.dns_suffix}"
  s3_service       = "s3.${local.region}.${data.aws_partition.current.dns_suffix}"

  read_locations = [
    var.settings.history,
    var.settings.contract,
    var.settings.published_documents,
  ]

  s3_key_arns = setunion(
    var.settings.history.kms_key_arns,
    var.settings.contract.kms_key_arns,
    var.settings.published_documents.kms_key_arns,
  )

  receiver_settings = merge(var.settings, {
    registry_table_name   = var.registry.table_name
    operations_table_name = aws_dynamodb_table.operations.name
  })
}

resource "aws_dynamodb_table" "operations" {
  name                        = "${var.function_name}-operations"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "operation_id"
  deletion_protection_enabled = var.deletion_protection_enabled

  attribute {
    name = "operation_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = var.operations_kms_key_arn
  }

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "runtime" {
  name              = "/aws/lambda/${var.function_name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

data "aws_iam_policy_document" "assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "runtime" {
  name_prefix        = "${substr(var.function_name, 0, 29)}-pub-"
  assume_role_policy = data.aws_iam_policy_document.assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "runtime" {
  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.runtime.arn}:*"]
  }

  statement {
    sid       = "ReadIngestionRecords"
    actions   = ["dynamodb:GetItem"]
    resources = [var.registry.table_arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["INGESTION#*"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "ManagePublicationOperations"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.operations.arn]
  }

  statement {
    sid     = "ReadPinnedPublicationInputs"
    actions = ["s3:GetObjectVersion"]
    resources = [
      for location in local.read_locations :
      "arn:${local.partition}:s3:::${location.bucket_name}/${location.prefix}*"
    ]
  }

  statement {
    sid     = "CreateAndVerifyPublicationTables"
    actions = ["glue:CreateTable", "glue:GetTable"]
    resources = [
      "${local.glue_arn_prefix}:catalog",
      "${local.glue_arn_prefix}:database/${local.glue_database}",
      "${local.glue_arn_prefix}:table/${local.glue_database}/history_*",
    ]
  }

  statement {
    sid       = "UseOperationsTableKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [var.operations_kms_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = [local.dynamodb_service]
    }
  }

  dynamic "statement" {
    for_each = var.registry.kms_key_arn == null ? [] : [var.registry.kms_key_arn]

    content {
      sid       = "DecryptRegistry"
      actions   = ["kms:Decrypt"]
      resources = [statement.value]

      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = [local.dynamodb_service]
      }
    }
  }

  dynamic "statement" {
    for_each = length(local.s3_key_arns) == 0 ? [] : [local.s3_key_arns]

    content {
      sid       = "DecryptPinnedPublicationInputs"
      actions   = ["kms:Decrypt"]
      resources = sort(tolist(statement.value))

      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = [local.s3_service]
      }
    }
  }
}

resource "aws_iam_role_policy" "runtime" {
  name   = "publication-runtime"
  role   = aws_iam_role.runtime.id
  policy = data.aws_iam_policy_document.runtime.json
}

resource "aws_lambda_function" "runtime" {
  function_name = var.function_name
  role          = aws_iam_role.runtime.arn

  package_type  = "Zip"
  runtime       = "python3.12"
  handler       = "dms_runtime.publication_bootstrap.lambda_handler"
  architectures = ["x86_64"]

  s3_bucket         = var.artifact.bucket_name
  s3_key            = var.artifact.object_key
  s3_object_version = var.artifact.version_id
  source_code_hash  = var.artifact.source_code_hash

  publish     = true
  timeout     = 40
  memory_size = 1024

  environment {
    variables = {
      PUBLICATION_SETTINGS = jsonencode(local.receiver_settings)
    }
  }

  lifecycle {
    precondition {
      condition = (
        var.settings.account_id == local.account &&
        var.registry.table_arn == "arn:${local.partition}:dynamodb:${local.region}:${local.account}:table/${var.registry.table_name}"
      )
      error_message = "Publication and its Ingestion Registry must use the deployment account and region."
    }
  }

  depends_on = [aws_iam_role_policy.runtime]
  tags       = var.tags
}

output "qualified_function_arn" {
  description = "Numbered Publication receiver Lambda ARN for the batch allowlist and component catalogue."
  value       = aws_lambda_function.runtime.qualified_arn
}
