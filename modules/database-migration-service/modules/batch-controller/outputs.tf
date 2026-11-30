output "qualified_function_arn" {
  description = "Published batch controller ARN for component pinning and batch stage actions."
  value       = aws_lambda_function.batch.qualified_arn
}
