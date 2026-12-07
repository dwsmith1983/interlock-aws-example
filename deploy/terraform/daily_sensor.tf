# Daily sensor (lambdas/daily_sensor): Interlock's JOB_COMPLETED for an hourly
# CDR rollup adds the hour to the feed's daily-status row, the daily CDR's
# trigger, which passes once all hours of the day have completed.

resource "aws_lambda_function" "daily_sensor" {
  function_name    = "${var.environment}-daily-sensor"
  role             = aws_iam_role.daily_sensor.arn
  handler          = "lambdas.daily_sensor.handler.lambda_handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 128
  timeout          = 30
  filename         = "${path.module}/../../build/daily-sensor.zip"
  source_code_hash = filebase64sha256("${path.module}/../../build/daily-sensor.zip")

  environment {
    variables = {
      INTERLOCK_CONTROL_TABLE = module.interlock.control_table_name
    }
  }

  tags = var.tags
}

# JOB_COMPLETED of every feed's hourly rollup (silver-cdr-hour-<feed>,
# pipelines/render.py), reruns included; the handler counts each hour once.
resource "aws_cloudwatch_event_rule" "daily_sensor" {
  name           = "${var.environment}-daily-sensor-trigger"
  event_bus_name = module.interlock.event_bus_name

  event_pattern = jsonencode({
    source      = ["interlock"]
    detail-type = ["JOB_COMPLETED"]
    detail = {
      pipelineId = [{ prefix = "silver-cdr-hour-" }]
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "daily_sensor" {
  rule           = aws_cloudwatch_event_rule.daily_sensor.name
  event_bus_name = module.interlock.event_bus_name
  arn            = aws_lambda_function.daily_sensor.arn
}

resource "aws_lambda_permission" "daily_sensor_eventbridge" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.daily_sensor.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.daily_sensor.arn
}

# ---- IAM role ----

resource "aws_iam_role" "daily_sensor" {
  name = "${var.environment}-interlock-daily-sensor"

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
resource "aws_iam_role_policy" "daily_sensor_logs" {
  name = "cloudwatch-logs"
  role = aws_iam_role.daily_sensor.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Effect   = "Allow"
      Resource = "${aws_cloudwatch_log_group.daily_sensor.arn}:*"
    }]
  })
}

# Every write is an UpdateItem; the handler reads nothing.
resource "aws_iam_role_policy" "daily_sensor_dynamodb" {
  name = "control-table-write"
  role = aws_iam_role.daily_sensor.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "dynamodb:UpdateItem"
      Resource = module.interlock.control_table_arn
    }]
  })
}

# ---- CloudWatch log group ----

resource "aws_cloudwatch_log_group" "daily_sensor" {
  name              = "/aws/lambda/${var.environment}-daily-sensor"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
  tags              = var.tags
}

# With the customer key, DynamoDB calls kms:Decrypt as the function for the
# table key; the key is usable only through DynamoDB.
resource "aws_iam_role_policy" "daily_sensor_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-decrypt"
  role  = aws_iam_role.daily_sensor.id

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
