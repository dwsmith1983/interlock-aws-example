module "interlock" {
  # Must match INTERLOCK_REF in the Makefile, which builds the Lambda zips
  # from the same commit (make check-interlock-ref).
  source = "git::https://github.com/dwsmith1983/interlock.git//deploy/terraform?ref=738e462d0c3a311cdbb403ef6d340433b204db05"

  # pipelines_path and mapping_file are written by make render, the only
  # source of pipeline IDs.
  environment    = var.environment
  dist_path      = "${path.module}/../../build/interlock"
  pipelines_path = "${path.module}/../../build/rendered/pipelines"
  mapping_file   = "${path.module}/../../build/rendered/mapping.yaml"
  tags           = var.tags

  lambda_memory_size  = 256
  log_retention_days  = var.log_retention_days
  sfn_timeout_seconds = 18000
  slack_secret_arn    = var.slack_secret_arn
  slack_channel_id    = var.slack_channel_id

  # The demo must tear down with terraform destroy.
  deletion_protection = false

  # Null for AWS managed keys. An object, so the key created in this apply plans.
  kms_key = var.enable_cmk_encryption ? { arn = local.kms_key_arn } : null

  alert_sns_topic_arns = { for level, topic in aws_sns_topic.alerts : level => [topic.arn] }

  # The orchestrator may invoke the rollups the rendered jobs name, and nothing else (rollup.tf).
  enable_lambda_trigger = true
  lambda_trigger_arns   = [for f in aws_lambda_function.rollup : f.arn]

  lambda_concurrency = {
    stream_router    = -1
    orchestrator     = -1
    sla_monitor      = -1
    watchdog         = -1
    event_sink       = -1
    alert_dispatcher = -1
  }
}

# The rendered jobs name the rollup functions of the environment make render
# was given, recorded in build/rendered/environment. A missing file fails too.
resource "terraform_data" "rendered_environment" {
  lifecycle {
    precondition {
      condition     = try(trimspace(file("${path.module}/../../build/rendered/environment")), "") == var.environment
      error_message = "build/rendered was not rendered for environment \"${var.environment}\": run make render ENVIRONMENT=${var.environment}"
    }
  }
}
