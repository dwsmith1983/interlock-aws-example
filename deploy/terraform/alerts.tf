# SNS topics for interlock problem events, one per criticality level the demo
# uses. The module routes each level's problem events to its topic, and every
# CloudWatch alarm to the critical one.

locals {
  alert_levels = toset(["critical", "high"])
}

resource "aws_sns_topic" "alerts" {
  for_each = local.alert_levels

  name              = "${var.environment}-interlock-alerts-${each.key}"
  kms_master_key_id = local.kms_key_arn
  tags              = var.tags
}

# Only the module's rule for the level may publish, plus the module's alarms
# on the critical topic.
resource "aws_sns_topic_policy" "alerts" {
  for_each = aws_sns_topic.alerts

  arn = each.value.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Sid       = "InterlockLevelRule"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = each.value.arn
        Condition = {
          ArnEquals = {
            "aws:SourceArn" = "arn:aws:events:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:rule/${module.interlock.event_bus_name}/${var.environment}-interlock-sns-${each.key}"
          }
        }
      }],
      each.key != "critical" ? [] : [{
        Sid       = "InterlockAlarms"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = each.value.arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
          ArnLike = {
            "aws:SourceArn" = "arn:aws:cloudwatch:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:alarm:${var.environment}-interlock-*"
          }
        }
      }]
    )
  })
}

resource "aws_sns_topic_subscription" "alert_email" {
  for_each = var.alert_email == "" ? toset([]) : local.alert_levels

  topic_arn = aws_sns_topic.alerts[each.key].arn
  protocol  = "email"
  endpoint  = var.alert_email
}
