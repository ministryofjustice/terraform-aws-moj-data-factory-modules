data "aws_partition" "current" {}

locals {
  partition     = data.aws_partition.current.partition
  registry_arn  = "arn:${local.partition}:dynamodb:${var.service_context.region}:${var.service_context.account_id}:table/${var.registry.table_name}"
  documents_arn = "arn:${local.partition}:s3:::${var.published_documents.bucket_name}/${var.published_documents.prefix}*"

  component_target_arns = sort(distinct(flatten(values(var.component_targets))))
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

resource "aws_iam_role" "batch" {
  name_prefix        = "ingestion-batch-"
  assume_role_policy = data.aws_iam_policy_document.assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "batch" {
  statement {
    sid = "WriteBatchControllerLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.batch.arn}:log-stream:*"]
  }

  statement {
    sid = "ReadAndUpdateIngestionRegistry"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:ConditionCheckItem",
    ]
    resources = [local.registry_arn]
  }

  statement {
    sid       = "DecryptIngestionRegistry"
    actions   = ["kms:Decrypt"]
    resources = [var.registry.kms_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.service_context.region}.${data.aws_partition.current.dns_suffix}"]
    }
  }

  statement {
    sid       = "ReadPublishedDocumentVersions"
    actions   = ["s3:GetObjectVersion"]
    resources = [local.documents_arn]
  }

  dynamic "statement" {
    for_each = length(var.published_documents.kms_key_arns) > 0 ? [1] : []

    content {
      sid       = "DecryptPublishedDocuments"
      actions   = ["kms:Decrypt"]
      resources = sort(tolist(var.published_documents.kms_key_arns))

      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = ["s3.${var.service_context.region}.${data.aws_partition.current.dns_suffix}"]
      }
    }
  }

  statement {
    sid       = "InvokePublishedComponentVersions"
    actions   = ["lambda:InvokeFunction"]
    resources = local.component_target_arns
  }
}

resource "aws_iam_role_policy" "batch" {
  name   = "ingestion-batch-controller"
  role   = aws_iam_role.batch.name
  policy = data.aws_iam_policy_document.batch.json
}
