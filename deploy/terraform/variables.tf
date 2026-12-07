variable "environment" {
  description = "Deployment environment name"
  type        = string
  default     = "dev"
}

variable "aws_region" {
  description = "AWS region for all resources"
  type        = string
  default     = "us-east-1"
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

variable "cdr_daily_target" {
  description = "Daily target record count for the CDR stream"
  type        = number
  default     = 100000000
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

# Bronze consumer
variable "bronze_memory_mb" {
  description = "Memory allocation for the bronze consumer Lambda in MB"
  type        = number
  default     = 2048
}

variable "bronze_timeout_s" {
  description = "Timeout for the bronze consumer Lambda in seconds"
  type        = number
  default     = 300
}

# Alerting
variable "slack_bot_token" {
  description = "Slack Bot API token for pipeline alerts (empty = logging only)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "slack_channel_id" {
  description = "Slack channel ID for pipeline alerts"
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
