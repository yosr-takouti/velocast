# EKS Pod Identity: one IAM role per workload, bound to a Kubernetes service
# account. Each role gets only what that workload needs.
#
#   velocast/velocast-api      write batch inputs, read results, send to SQS, log predictions
#   velocast/velocast-worker   read/write batch files, consume SQS, log predictions
#   velocast/velocast-mlflow   read/write the mlflow/ prefix
#   velocast/velocast-retrain  read raw data, publish the processed hourly table
#   velocast/velocast-monitor  read prediction logs and actuals, write reports
#   velocast/velocast-fetch    read and write raw/ (new BIXI files and the manifest)
#
# Models are uploaded and downloaded through the MLflow server
# (--serve-artifacts), so only MLflow itself touches the mlflow/ prefix.
#   keda/keda-operator         read the queue depth, nothing else

locals {
  bucket_arn = aws_s3_bucket.data.arn

  s3_write_predictions = {
    Effect   = "Allow"
    Action   = ["s3:PutObject"]
    Resource = ["${local.bucket_arn}/predictions/*"]
  }
  s3_list = {
    Effect   = "Allow"
    Action   = ["s3:ListBucket"]
    Resource = [local.bucket_arn]
  }

  workloads = {
    api = {
      namespace       = "velocast"
      service_account = "velocast-api"

      statements = [
        local.s3_list,
        local.s3_write_predictions,
        {
          Effect   = "Allow"
          Action   = ["s3:PutObject", "s3:GetObject"]
          Resource = ["${local.bucket_arn}/batch/*"]
        },
        {
          Effect   = "Allow"
          Action   = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
          Resource = [aws_sqs_queue.batch.arn]
        },
      ]
    }
    worker = {
      namespace       = "velocast"
      service_account = "velocast-worker"

      statements = [
        local.s3_list,
        local.s3_write_predictions,
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject"]
          Resource = ["${local.bucket_arn}/batch/*"]
        },
        {
          Effect = "Allow"
          Action = [
            "sqs:ReceiveMessage", "sqs:DeleteMessage",
            "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes",
          ]
          Resource = [aws_sqs_queue.batch.arn]
        },
      ]
    }
    mlflow = {
      namespace       = "velocast"
      service_account = "velocast-mlflow"

      statements = [
        local.s3_list,
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
          Resource = ["${local.bucket_arn}/mlflow/*"]
        },
      ]
    }
    retrain = {
      namespace       = "velocast"
      service_account = "velocast-retrain"

      statements = [
        local.s3_list,
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject"]
          Resource = ["${local.bucket_arn}/raw/*"]
        },
        {
          Effect   = "Allow"
          Action   = ["s3:PutObject"]
          Resource = ["${local.bucket_arn}/processed/*"]
        },
      ]
    }
    monitor = {
      namespace       = "velocast"
      service_account = "velocast-monitor"

      statements = [
        local.s3_list,
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject"]
          Resource = ["${local.bucket_arn}/predictions/*", "${local.bucket_arn}/processed/*"]
        },
        {
          Effect   = "Allow"
          Action   = ["s3:PutObject"]
          Resource = ["${local.bucket_arn}/monitoring/*"]
        },
      ]
    }
    fetch = {
      namespace       = "velocast"
      service_account = "velocast-fetch"

      statements = [
        local.s3_list,
        {
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject"]
          Resource = ["${local.bucket_arn}/raw/*"]
        },
      ]
    }
    keda = {
      namespace       = "keda"
      service_account = "keda-operator"

      statements = [
        {
          Effect   = "Allow"
          Action   = ["sqs:GetQueueAttributes"]
          Resource = [aws_sqs_queue.batch.arn]
        },
      ]
    }
  }
}

data "aws_iam_policy_document" "pod_identity_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "workload" {
  for_each           = local.workloads
  name               = "${var.project}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

resource "aws_iam_role_policy" "workload" {
  for_each = local.workloads
  name     = "${var.project}-${each.key}"
  role     = aws_iam_role.workload[each.key].id

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = each.value.statements
  })
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each        = local.workloads
  cluster_name    = module.eks.cluster_name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.workload[each.key].arn
}
