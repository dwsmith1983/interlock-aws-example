output "aws_region" {
  description = "Region the stack is deployed in, read by the Makefile"
  value       = var.aws_region
}

output "telecom_data_bucket" {
  description = "Name of the S3 bucket for generated telecom data"
  value       = aws_s3_bucket.telecom_data.id
}

output "telecom_data_bucket_arn" {
  description = "ARN of the S3 bucket for generated telecom data"
  value       = aws_s3_bucket.telecom_data.arn
}

output "generator_function_name" {
  description = "Name of the feed generator Lambda function"
  value       = aws_lambda_function.feed_generator.function_name
}

output "generator_function_arn" {
  description = "ARN of the feed generator Lambda function"
  value       = aws_lambda_function.feed_generator.arn
}

output "bronze_function_name" {
  description = "Name of the bronze consumer Lambda function"
  value       = aws_lambda_function.bronze_consumer.function_name
}

output "landing_dlq_url" {
  description = "URL of the DLQ for landing files the bronze consumer could not write"
  value       = aws_sqs_queue.landing_dlq.url
}

output "interlock_control_table" {
  description = "Name of the Interlock control DynamoDB table"
  value       = module.interlock.control_table_name
}

output "interlock_event_bus" {
  description = "Name of the Interlock EventBridge event bus"
  value       = module.interlock.event_bus_name
}

output "interlock_sfn_arn" {
  description = "ARN of the Interlock Step Functions state machine"
  value       = module.interlock.sfn_arn
}
