data "aws_caller_identity" "current" {}

locals {
  bucket_name = "${var.project}-${data.aws_caller_identity.current.account_id}-${var.region}"
}

# ---------------------------------------------------------------- S3
# One bucket with prefixes:
#   raw/                 BIXI trip files and weather
#   processed/           validated hourly table (actuals for monitoring)
#   mlflow/              MLflow artifacts (model files)
#   batch/inputs|results|errors/   batch prediction jobs
#   predictions/dt=/hour=/         prediction logs (Parquet)
#   monitoring/          daily drift reports

resource "aws_s3_bucket" "data" {
  bucket        = local.bucket_name
  force_destroy = true # project bucket: `terraform destroy` should not get stuck
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id

  rule {
    id     = "expire-batch-jobs"
    status = "Enabled"
    filter {
      prefix = "batch/"
    }
    expiration {
      days = 30
    }
  }

  rule {
    id     = "expire-prediction-logs"
    status = "Enabled"
    filter {
      prefix = "predictions/"
    }
    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }
    expiration {
      days = 180
    }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 3
    }
  }
}

# ---------------------------------------------------------------- SQS

resource "aws_sqs_queue" "batch_dlq" {
  name                      = "${var.project}-batch-dlq"
  message_retention_seconds = 1209600 # 14 days to inspect failures
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "batch" {
  name                       = "${var.project}-batch"
  visibility_timeout_seconds = 360 # longer than the worker's 300 s per job
  receive_wait_time_seconds  = 20
  message_retention_seconds  = 345600
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.batch_dlq.arn
    maxReceiveCount     = 3
  })
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${var.project}-batch-dlq-not-empty"
  alarm_description   = "Batch jobs failed three times and landed in the dead-letter queue"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.batch_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

# ---------------------------------------------------------------- ECR

resource "aws_ecr_repository" "images" {
  for_each             = toset(["api", "trainer", "mlflow"])
  name                 = "${var.project}/${each.key}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "images" {
  for_each   = aws_ecr_repository.images
  repository = each.value.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 20 most recent images"

      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 20
      }
      action = { type = "expire" }
    }]
  })
}
