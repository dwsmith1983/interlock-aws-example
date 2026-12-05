# Bronze consumer Lambda: counts raw CDR files and updates the hourly sensor
resource "aws_lambda_function" "bronze_consumer" {
  function_name    = "${var.environment}-bronze-consumer"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "bronze_consumer.handler.lambda_handler"
  memory_size      = var.bronze_memory_mb
  timeout          = var.bronze_timeout_s
  filename         = "${path.module}/../../build/bronze-consumer.zip"
  source_code_hash = filebase64sha256("${path.module}/../../build/bronze-consumer.zip")
  role             = aws_iam_role.bronze_consumer.arn

  environment {
    variables = {
      INTERLOCK_CONTROL_TABLE = module.interlock.control_table_name
      CDR_DAILY_TARGET        = tostring(var.cdr_daily_target)
    }
  }
}

resource "aws_cloudwatch_log_group" "bronze_consumer" {
  name              = "/aws/lambda/${var.environment}-bronze-consumer"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
}

# IAM role
resource "aws_iam_role" "bronze_consumer" {
  name = "${var.environment}-bronze-consumer-role"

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

resource "aws_iam_role_policy" "bronze_consumer_logs" {
  name = "cloudwatch-logs"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Effect = "Allow"
        Resource = [
          aws_cloudwatch_log_group.bronze_consumer.arn,
          "${aws_cloudwatch_log_group.bronze_consumer.arn}:*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy" "bronze_consumer_s3" {
  name = "s3-read-write"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "s3:GetObject"
        Effect   = "Allow"
        Resource = "${aws_s3_bucket.telecom_data.arn}/cdr/*"
      }
    ]
  })
}

resource "aws_iam_role_policy" "bronze_consumer_interlock" {
  name = "interlock-control-table"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = ["dynamodb:UpdateItem", "dynamodb:PutItem"]
      Effect   = "Allow"
      Resource = module.interlock.control_table_arn
    }]
  })
}

resource "aws_iam_role_policy" "bronze_consumer_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-access"
  role  = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = [
          "kms:Decrypt",
          "kms:GenerateDataKey",
          "kms:DescribeKey"
        ]
        Effect   = "Allow"
        Resource = [local.kms_key_arn]
      }
    ]
  })
}
