# Feed consumer: S3 notifies the landing queue of each file under raw/ (s3.tf),
# and this Lambda writes the file's interlock sensor row to the control table.
# A file that fails goes back in batchItemFailures and SQS delivers it again,
# then moves it to the DLQ.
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
    }
  }
}

resource "aws_cloudwatch_log_group" "bronze_consumer" {
  name              = "/aws/lambda/${var.environment}-bronze-consumer"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
}

# A failed file is received again once its visibility timeout ends: 6 times
# the function's timeout, as AWS advises for a Lambda consumer, so 180 s with
# the 30 s default. The retry budget is sized for a daily straggler that lands
# before its daily-status row passes (NotPassingYet). It is planned 3h25m after
# hour 23's file (D+1 03:30 against 00:05, timing.py), so it waits only when
# the daily sensor is slow to write the day after hour 23 lands; an hour covers
# that with room to spare. ceil(3600 / 180) = 20 receives, about 60 minutes,
# before a file moves to the DLQ.
locals {
  landing_visibility_s      = 6 * var.bronze_timeout_s
  landing_retry_budget_s    = 3600
  landing_max_receive_count = ceil(local.landing_retry_budget_s / local.landing_visibility_s)
}

resource "aws_sqs_queue" "landing_dlq" {
  name                              = "${var.environment}-landing-dlq"
  message_retention_seconds         = 1209600 # 14 days, longer than the source queue's: a move to the DLQ keeps the original enqueue time
  kms_master_key_id                 = local.kms_key_arn
  kms_data_key_reuse_period_seconds = var.enable_cmk_encryption ? 300 : null
  sqs_managed_sse_enabled           = var.enable_cmk_encryption ? null : true
}

resource "aws_sqs_queue" "landing" {
  name                              = "${var.environment}-landing"
  visibility_timeout_seconds        = local.landing_visibility_s
  message_retention_seconds         = 86400 # 1 day, far past the retry budget
  kms_master_key_id                 = local.kms_key_arn
  kms_data_key_reuse_period_seconds = var.enable_cmk_encryption ? 300 : null
  sqs_managed_sse_enabled           = var.enable_cmk_encryption ? null : true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.landing_dlq.arn
    maxReceiveCount     = local.landing_max_receive_count
  })
}

# Only S3 notifications from the data bucket, in this account, may send.
resource "aws_sqs_queue_policy" "landing" {
  queue_url = aws_sqs_queue.landing.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DataBucketNotifications"
      Effect    = "Allow"
      Principal = { Service = "s3.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.landing.arn
      Condition = {
        ArnEquals    = { "aws:SourceArn" = aws_s3_bucket.telecom_data.arn }
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
      }
    }]
  })
}

# Batches of up to 10 with no batching window: a generator slot lands about a
# dozen small files at once and one invocation writes them in a few seconds,
# so a window would only delay the sensor writes (and would have to be added
# to the visibility timeout). batchItemFailures retries only the failed files.
resource "aws_lambda_event_source_mapping" "bronze_consumer" {
  event_source_arn        = aws_sqs_queue.landing.arn
  function_name           = aws_lambda_function.bronze_consumer.arn
  batch_size              = 10
  function_response_types = ["ReportBatchItemFailures"]

  # Creating the mapping checks that the role can read the queue.
  depends_on = [aws_iam_role_policy.bronze_consumer_sqs, aws_iam_role_policy.bronze_consumer_kms]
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

# Terraform creates the log group, so the role only writes to it.
resource "aws_iam_role_policy" "bronze_consumer_logs" {
  name = "cloudwatch-logs"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.bronze_consumer.arn}:*"
      }
    ]
  })
}

# What the event source mapping needs to poll the queue and delete what succeeded.
resource "aws_iam_role_policy" "bronze_consumer_sqs" {
  name = "sqs-landing"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
      Effect   = "Allow"
      Resource = aws_sqs_queue.landing.arn
    }]
  })
}

resource "aws_iam_role_policy" "bronze_consumer_s3" {
  name = "s3-read-landing"
  role = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "s3:GetObject"
        Effect   = "Allow"
        Resource = "${aws_s3_bucket.telecom_data.arn}/raw/*"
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

# With the customer key, S3 (GetObject), SQS (ReceiveMessage) and DynamoDB
# (the table key) each call kms:Decrypt as the consumer; none of them asks it
# for a new data key. The key is usable only through those three services.
resource "aws_iam_role_policy" "bronze_consumer_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-decrypt"
  role  = aws_iam_role.bronze_consumer.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = "kms:Decrypt"
        Effect   = "Allow"
        Resource = [local.kms_key_arn]
        Condition = {
          StringEquals = {
            "kms:ViaService" = [for service in ["s3", "sqs", "dynamodb"] : "${service}.${var.aws_region}.amazonaws.com"]
          }
        }
      }
    ]
  })
}
