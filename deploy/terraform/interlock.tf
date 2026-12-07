module "interlock" {
  # Must match INTERLOCK_REF in the Makefile, which builds the Lambda zips
  # from the same commit (make check-interlock-ref).
  source = "git::https://github.com/dwsmith1983/interlock.git//deploy/terraform?ref=2d87b9e39e40962db8f6e847579220081ff203fc"

  environment    = var.environment
  dist_path      = "${path.module}/../../build/interlock"
  pipelines_path = ""
  tags           = var.tags

  lambda_memory_size  = 256
  log_retention_days  = var.log_retention_days
  sfn_timeout_seconds = 18000
  slack_bot_token     = var.slack_bot_token
  slack_channel_id    = var.slack_channel_id

  # The demo must tear down with terraform destroy.
  deletion_protection = false

  # The module takes "" for AWS managed keys; it does not accept null.
  kms_key_arn = var.enable_cmk_encryption ? local.kms_key_arn : ""

  alert_sns_topic_arns = { for level, topic in aws_sns_topic.alerts : level => [topic.arn] }

  lambda_concurrency = {
    stream_router    = -1
    orchestrator     = -1
    sla_monitor      = -1
    watchdog         = -1
    event_sink       = -1
    alert_dispatcher = -1
  }
}
