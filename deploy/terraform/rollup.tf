# Rollups (lambdas/rollup): one function per function name the rendered jobs
# call, all with the same handler and role, so the module's lambda_trigger_arns
# (interlock.tf) are exactly the functions the configs invoke.

locals {
  rendered_pipelines = "${path.module}/../../build/rendered/pipelines"
  rollup_functions = toset([
    for f in fileset(local.rendered_pipelines, "*.yaml") :
    yamldecode(file("${local.rendered_pipelines}/${f}")).job.config.functionName
  ])
  # The objects the handler writes; the fail-once markers sit under markers/.
  rollup_outputs = ["silver/silver-cdr-hour", "silver/silver-cdr-day", "gold/banking-close", "markers"]
}

resource "aws_lambda_function" "rollup" {
  for_each = local.rollup_functions

  function_name    = each.key
  role             = aws_iam_role.rollup.arn
  handler          = "lambdas.rollup.handler.lambda_handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 30 # Interlock's orchestrator waits up to 105 s for a synchronous job
  filename         = "${path.module}/../../build/rollup.zip"
  source_code_hash = filebase64sha256("${path.module}/../../build/rollup.zip")

  # The group and the policies exist before the first invoke: an AccessDenied
  # on a fail-once key's retry would use up its one retry.
  depends_on = [aws_cloudwatch_log_group.rollup, aws_iam_role_policy.rollup, aws_iam_role_policy.rollup_kms]

  # A rendered job may only call one of the three rollups of this environment.
  lifecycle {
    precondition {
      condition     = can(regex("^${var.environment}-(cdr-rollup-hour|cdr-rollup-day|banking-rollup)$", each.key))
      error_message = "build/rendered names ${each.key}, not a rollup of environment \"${var.environment}\""
    }
  }

  environment {
    variables = {
      INTERLOCK_CONTROL_TABLE = module.interlock.control_table_name
      S3_BUCKET               = aws_s3_bucket.telecom_data.id
    }
  }

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "rollup" {
  for_each = local.rollup_functions

  name              = "/aws/lambda/${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
  tags              = var.tags
}

# ---- IAM role ----

resource "aws_iam_role" "rollup" {
  name = "${var.environment}-interlock-rollup"

  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })

  tags = var.tags
}

# Terraform creates the log groups, so the role only writes to them. The
# rollups list and read the landing files under raw/ and write only under
# local.rollup_outputs; a fail-once marker's IfNoneMatch put is a PutObject
# too. The hourly audit reads its hourly-status row; nothing writes
# to the control table.
resource "aws_iam_role_policy" "rollup" {
  name = "rollup"
  role = aws_iam_role.rollup.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"],
      Resource = [for g in aws_cloudwatch_log_group.rollup : "${g.arn}:*"] },
      { Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.telecom_data.arn,
      Condition = { StringLike = { "s3:prefix" = ["raw/*"] } } },
      { Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.telecom_data.arn}/raw/*" },
      { Effect = "Allow", Action = "s3:PutObject",
      Resource = [for p in local.rollup_outputs : "${aws_s3_bucket.telecom_data.arn}/${p}/*"] },
      { Effect = "Allow", Action = "dynamodb:GetItem", Resource = module.interlock.control_table_arn,
      Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["PIPELINE#silver-cdr-hour-*"] } } },
    ]
  })
}

# With the customer key, S3 decrypts the landing files and asks for a data
# key for each output, and DynamoDB decrypts the table key, as the function.
# The key is usable only through those two services.
resource "aws_iam_role_policy" "rollup_kms" {
  count = var.enable_cmk_encryption ? 1 : 0
  name  = "kms-s3-dynamodb"
  role  = aws_iam_role.rollup.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "kms:Decrypt", Resource = [local.kms_key_arn],
      Condition = { StringEquals = { "kms:ViaService" = [for s in ["s3", "dynamodb"] : "${s}.${var.aws_region}.amazonaws.com"] } } },
      { Effect = "Allow", Action = "kms:GenerateDataKey", Resource = [local.kms_key_arn],
      Condition = { StringEquals = { "kms:ViaService" = "s3.${var.aws_region}.amazonaws.com" } } },
    ]
  })
}
