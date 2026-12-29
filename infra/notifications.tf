# Human-in-the-loop notifications (DESIGN.md §6): one SNS topic for the review email now and the
# approval email later, with an email subscription per address in var.notification_emails.
# Each address receives a confirmation email from AWS and gets nothing until it is confirmed.

locals {
  notifications_topic_name = "${var.name_prefix}-review-and-approval"
}

resource "aws_sns_topic" "notifications" {
  name              = local.notifications_topic_name
  display_name      = "A2I engine"
  kms_master_key_id = aws_kms_key.engine.arn # messages describe customer architectures
}

data "aws_iam_policy_document" "notifications_topic" {
  # Account administration of the topic (the same rights the default topic policy gives).
  statement {
    sid = "OwnerManagesTopic"
    actions = [
      "sns:GetTopicAttributes",
      "sns:SetTopicAttributes",
      "sns:AddPermission",
      "sns:RemovePermission",
      "sns:DeleteTopic",
      "sns:Subscribe",
      "sns:ListSubscriptionsByTopic",
    ]
    resources = [aws_sns_topic.notifications.arn]

    principals {
      type        = "AWS"
      identifiers = ["arn:${data.aws_partition.current.partition}:iam::${local.account_id}:root"]
    }
  }

  # Only the engine's notifying Lambdas may publish, so nobody else can send a mail that looks
  # like a genuine review request.
  statement {
    sid       = "OnlyEngineFunctionsPublish"
    effect    = "Deny"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.notifications.arn]

    principals {
      type        = "AWS"
      identifiers = ["*"]
    }

    condition {
      test     = "StringNotEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.review_fn.arn, aws_iam_role.generation_fn.arn]
    }
  }

  statement {
    sid    = "DenyInsecureTransport"
    effect = "Deny"
    # Topic policies reject "sns:*" ("action out of service scope"), so the topic actions are listed.
    actions = [
      "sns:GetTopicAttributes",
      "sns:SetTopicAttributes",
      "sns:AddPermission",
      "sns:RemovePermission",
      "sns:DeleteTopic",
      "sns:Subscribe",
      "sns:ListSubscriptionsByTopic",
      "sns:Publish",
    ]
    resources = [aws_sns_topic.notifications.arn]

    principals {
      type        = "AWS"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_sns_topic_policy" "notifications" {
  arn    = aws_sns_topic.notifications.arn
  policy = data.aws_iam_policy_document.notifications_topic.json
}

resource "aws_sns_topic_subscription" "email" {
  for_each = toset(var.notification_emails)

  topic_arn = aws_sns_topic.notifications.arn
  protocol  = "email"
  endpoint  = each.value
}
