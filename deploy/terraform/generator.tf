# Feed generator: every five minutes, writes the telecom and banking files the
# scenario plan has due to the landing prefix, each once (conditional puts).
resource "aws_lambda_function" "feed_generator" {
  function_name    = "${var.environment}-feed-generator"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "generator.handler.lambda_handler"
  memory_size      = var.generator_memory_mb
  timeout          = var.generator_timeout_s
  filename         = "${path.module}/../../build/feed-generator.zip"
  source_code_hash = filebase64sha256("${path.module}/../../build/feed-generator.zip")
  role             = aws_iam_role.feed_generator.arn

  environment {
    variables = {
      S3_BUCKET = aws_s3_bucket.telecom_data.id
    }
  }
}

resource "aws_iam_role" "feed_generator" {
  name = "${var.environment}-feed-generator-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
}

# A conditional put (IfNoneMatch) needs nothing beyond s3:PutObject.
resource "aws_iam_role_policy" "feed_generator_s3" {
  name = "s3-put-landing"
  role = aws_iam_role.feed_generator.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "s3:PutObject"
        Effect   = "Allow"
        Resource = "${aws_s3_bucket.telecom_data.arn}/raw/*"
      }
    ]
  })
}

resource "aws_iam_role_policy" "feed_generator_logs" {
  name = "cloudwatch-logs"
  role = aws_iam_role.feed_generator.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.feed_generator.arn}:*"
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "feed_generator" {
  name              = "/aws/lambda/${var.environment}-feed-generator"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
}

resource "aws_cloudwatch_event_rule" "feed_generator" {
  name                = "${var.environment}-feed-generator-schedule"
  schedule_expression = "cron(0/5 * * * ? *)"
}

# No input: the handler reads the slot from the scheduled event's time, which
# a retry keeps. With these limits a slot's run starts at most about 1 minute
# after its scheduled time (Lambda drops a queued event older than 60 s; a
# slow EventBridge delivery, capped at 60 s, can add up to a minute more) and
# ends within the 60 s timeout. A lost slot is made up by the next slot's
# catch-up, so a delivery lands at most 7 to 8 minutes late, inside the 10
# minute margin of the scenario timings.
resource "aws_cloudwatch_event_target" "feed_generator" {
  rule = aws_cloudwatch_event_rule.feed_generator.name
  arn  = aws_lambda_function.feed_generator.arn

  retry_policy {
    maximum_event_age_in_seconds = 60
    maximum_retry_attempts       = 2
  }
}

resource "aws_lambda_function_event_invoke_config" "feed_generator" {
  function_name                = aws_lambda_function.feed_generator.function_name
  maximum_event_age_in_seconds = 60
  maximum_retry_attempts       = 1
}

resource "aws_lambda_permission" "feed_generator" {
  statement_id  = "AllowEventBridgeSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.feed_generator.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.feed_generator.arn
}

# With the customer key on the bucket, S3 asks KMS for a data key per put.
resource "aws_iam_role_policy" "feed_generator_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-put"
  role  = aws_iam_role.feed_generator.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "kms:GenerateDataKey"
        Effect   = "Allow"
        Resource = [local.kms_key_arn]
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.${var.aws_region}.amazonaws.com" }
        }
      }
    ]
  })
}
