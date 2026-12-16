variable "environment" {
  description = "Deployment environment name"
  type        = string
  default     = "dev"
}

variable "aws_region" {
  description = "AWS region for all resources"
  type        = string

  validation {
    condition     = can(regex("^[a-z]+(-[a-z]+)+-[0-9]+$", var.aws_region))
    error_message = "aws_region must be an AWS region name, the one the stack runs in, not the <region> placeholder."
  }
}

variable "tags" {
  description = "Default tags applied to all resources"
  type        = map(string)
  default = {
    Project   = "interlock-aws-example"
    ManagedBy = "terraform"
  }
}

variable "generator_memory_mb" {
  description = "Memory allocation for the generator Lambda in MB"
  type        = number
  default     = 256
}

# Well under the five-minute slot, so a slow run ends before the next starts.
variable "generator_timeout_s" {
  description = "Timeout for the generator Lambda in seconds"
  type        = number
  default     = 60
}

variable "data_retention_days" {
  description = "Number of days to retain generated data in S3"
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "Number of days to retain CloudWatch logs"
  type        = number
  default     = 7
}

# Bronze consumer: a batch of up to 10 small JSON files, one S3 read and one
# or two DynamoDB writes each.
variable "bronze_memory_mb" {
  description = "Memory allocation for the bronze consumer Lambda in MB"
  type        = number
  default     = 256
}

# The landing queue's visibility timeout is 6 times this (bronze.tf).
variable "bronze_timeout_s" {
  description = "Timeout for the bronze consumer Lambda in seconds"
  type        = number
  default     = 30

  validation {
    condition     = var.bronze_timeout_s <= 60
    error_message = "bronze_timeout_s must be at most 60. The landing queue's visibility timeout is 6 times it and a failed file is retried for about an hour (bronze.tf), so a longer timeout leaves an early daily straggler too few retries before the DLQ."
  }
}

# Alerting
variable "slack_secret_arn" {
  description = "ARN of a Secrets Manager secret in the deploy region holding the Slack bot token as plain text, encrypted with the default key (empty = no Slack, alerts are only logged)"
  type        = string
  default     = ""
}

variable "slack_channel_id" {
  description = "Slack channel ID for pipeline alerts (required when slack_secret_arn is set)"
  type        = string
  default     = ""
}

variable "alert_email" {
  description = "Email address subscribed to the critical and high alert topics (empty = no subscription)"
  type        = string
  default     = ""

  validation {
    condition     = var.alert_email == "" || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address or empty."
  }
}

variable "enable_cmk_encryption" {
  description = "Enable customer-managed KMS encryption for all resources (S3, DynamoDB, CloudWatch Logs). Default: false (uses AWS-managed encryption)."
  type        = bool
  default     = false
}
