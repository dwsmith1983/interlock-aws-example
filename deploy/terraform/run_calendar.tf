# Run calendar (lambdas/run_calendar): the RUN# rows that give each run key
# its SLA alerts and cutoff, written hourly, and a STOP_REMINDERS row for each
# never run key once two reminders have gone out, checked every 5 minutes.
# The schedules pass the job to run as constant input.

resource "aws_lambda_function" "run_calendar" {
  function_name    = "${var.environment}-run-calendar"
  role             = aws_iam_role.run_calendar.arn
  handler          = "lambdas.run_calendar.handler.lambda_handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 128
  timeout          = 60 # a runs job makes a few hundred conditional puts in sequence
  filename         = "${path.module}/../../build/run-calendar.zip"
  source_code_hash = filebase64sha256("${path.module}/../../build/run-calendar.zip")

  # The group exists, with its retention and key, before the first invoke.
  depends_on = [aws_cloudwatch_log_group.run_calendar]

  environment {
    variables = {
      INTERLOCK_CONTROL_TABLE = module.interlock.control_table_name
      STACK_START             = time_static.stack_start.rfc3339
    }
  }

  tags = var.tags
}

# The time of the first apply, kept on later ones. The generator writes
# nothing due more than one slot before it first ran, so the run calendar
# writes no RUN# row for a key whose trigger needed such a delivery. Recorded
# once the generator, the landing path and Interlock exist, so every delivery
# due after it lands and is seen.
#
# Once the generator runs again after a pause,
# `terraform apply -replace=time_static.stack_start` keeps keys due in the
# gap that have no RUN# row yet from being scheduled. Rows already written
# stay, and their reminders need a STOP_REMINDERS row written by hand.
resource "time_static" "stack_start" {
  depends_on = [
    module.interlock,
    aws_cloudwatch_event_target.feed_generator,
    aws_lambda_permission.feed_generator,
    aws_iam_role_policy.feed_generator_s3,
    aws_iam_role_policy.feed_generator_kms,
    aws_s3_bucket_notification.telecom_data,
    aws_lambda_event_source_mapping.bronze_consumer,
    aws_iam_role_policy.bronze_consumer_s3,
    aws_iam_role_policy.bronze_consumer_interlock,
    aws_iam_role_policy.bronze_consumer_logs,
    aws_cloudwatch_event_target.daily_sensor,
    aws_lambda_permission.daily_sensor_eventbridge,
    aws_iam_role_policy.daily_sensor_dynamodb,
    aws_iam_role_policy.daily_sensor_kms,
    aws_iam_role_policy.daily_sensor_logs,
  ]
}

locals {
  # STOP_EVERY in the handler assumes the stops rate.
  run_calendar_jobs = {
    runs  = "rate(1 hour)"
    stops = "rate(5 minutes)"
  }
}

resource "aws_cloudwatch_event_rule" "run_calendar" {
  for_each = local.run_calendar_jobs

  name                = "${var.environment}-run-calendar-${each.key}"
  schedule_expression = each.value

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "run_calendar" {
  for_each = local.run_calendar_jobs

  rule  = aws_cloudwatch_event_rule.run_calendar[each.key].name
  arn   = aws_lambda_function.run_calendar.arn
  input = jsonencode({ write = each.key })
}

resource "aws_lambda_permission" "run_calendar_eventbridge" {
  for_each = local.run_calendar_jobs

  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.run_calendar.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.run_calendar[each.key].arn
}

# ---- IAM role ----

resource "aws_iam_role" "run_calendar" {
  name = "${var.environment}-interlock-run-calendar"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })

  tags = var.tags
}

# Terraform creates the log group, so the role only writes to it.
resource "aws_iam_role_policy" "run_calendar_logs" {
  name = "cloudwatch-logs"
  role = aws_iam_role.run_calendar.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Effect   = "Allow"
      Resource = "${aws_cloudwatch_log_group.run_calendar.arn}:*"
    }]
  })
}

# Every write is a PutItem on the condition that the row is new; the handler
# reads nothing.
resource "aws_iam_role_policy" "run_calendar_dynamodb" {
  name = "control-table-write"
  role = aws_iam_role.run_calendar.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "dynamodb:PutItem"
      Resource = module.interlock.control_table_arn
    }]
  })
}

# ---- CloudWatch log group ----

resource "aws_cloudwatch_log_group" "run_calendar" {
  name              = "/aws/lambda/${var.environment}-run-calendar"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
  tags              = var.tags
}

# With the customer key, DynamoDB calls kms:Decrypt as the function for the
# table key; the key is usable only through DynamoDB.
resource "aws_iam_role_policy" "run_calendar_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-decrypt"
  role  = aws_iam_role.run_calendar.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "kms:Decrypt"
        Effect   = "Allow"
        Resource = [local.kms_key_arn]
        Condition = {
          StringEquals = { "kms:ViaService" = "dynamodb.${var.aws_region}.amazonaws.com" }
        }
      }
    ]
  })
}
