# Roles and guard rails for the automation workflows.
#
#   github-ops   scheduled sleep/wake and the weekly price refresh (main only)
#   github-plan  read-only, for `terraform plan` on pull requests
#   budget       email alerts before the bill gets out of hand

# ---------------------------------------------------------------- github-ops

resource "aws_iam_role" "github_ops" {
  name               = "${var.project}-github-ops"
  assume_role_policy = data.aws_iam_policy_document.github_trust.json # main branch only
}

resource "aws_iam_role_policy" "github_ops" {
  name = "ops"
  role = aws_iam_role.github_ops.id

  policy = jsonencode({
    Version = "2012-10-17"

    Statement = [
      {
        Sid      = "PowerNodeGroup"
        Effect   = "Allow"
        Action   = ["eks:DescribeCluster", "eks:DescribeNodegroup", "eks:UpdateNodegroupConfig"]
        Resource = ["*"]

        Condition = {
          StringEquals = { "aws:ResourceTag/Project" = var.project }
        }
      },
      {
        Sid      = "PowerDatabase"
        Effect   = "Allow"
        Action   = ["rds:StopDBInstance", "rds:StartDBInstance", "rds:DescribeDBInstances"]
        Resource = [aws_db_instance.mlflow.arn]
      },
      {
        Sid      = "ReadPrices"
        Effect   = "Allow"
        Action   = ["pricing:GetProducts", "ec2:DescribeSpotPriceHistory"]
        Resource = ["*"]
      },
    ]
  })
}

# Kubernetes access for the ops role: only what `scripts/env.sh` needs
# (remove Karpenter nodes, wait for nodes, restart MLflow), through a
# dedicated group bound to the ClusterRole below.
resource "aws_eks_access_entry" "github_ops" {
  cluster_name      = module.eks.cluster_name
  principal_arn     = aws_iam_role.github_ops.arn
  kubernetes_groups = ["velocast-ops"]
}

resource "kubernetes_cluster_role_v1" "ops" {
  metadata {
    name = "velocast-ops"
  }
  rule {
    api_groups = ["karpenter.sh"]
    resources  = ["nodeclaims"]
    verbs      = ["get", "list", "watch", "delete"]
  }
  rule {
    api_groups = [""]
    resources  = ["nodes"]
    verbs      = ["get", "list", "watch"]
  }
  rule {
    api_groups = ["apps"]
    resources  = ["deployments"]
    verbs      = ["get", "patch"]
  }
  depends_on = [module.eks]
}

resource "kubernetes_cluster_role_binding_v1" "ops" {
  metadata {
    name = "velocast-ops"
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role_v1.ops.metadata[0].name
  }
  subject {
    kind      = "Group"
    name      = "velocast-ops"
    api_group = "rbac.authorization.k8s.io"
  }
}

# ---------------------------------------------------------------- github-plan

data "aws_iam_policy_document" "github_plan_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repo}:pull_request"]
    }
  }
}

resource "aws_iam_role" "github_plan" {
  name               = "${var.project}-github-plan"
  assume_role_policy = data.aws_iam_policy_document.github_plan_trust.json
}

resource "aws_iam_role_policy_attachment" "github_plan_readonly" {
  role       = aws_iam_role.github_plan.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

# Plans need the state and its lock file; nothing else is writable.
resource "aws_iam_role_policy" "github_plan_state" {
  count = var.tf_state_bucket == null ? 0 : 1
  name  = "terraform-state"
  role  = aws_iam_role.github_plan.id

  policy = jsonencode({
    Version = "2012-10-17"

    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = ["arn:aws:s3:::${var.tf_state_bucket}/velocast/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = ["arn:aws:s3:::${var.tf_state_bucket}"]
      },
    ]
  })
}

# ---------------------------------------------------------------- budget

resource "aws_budgets_budget" "monthly" {
  count        = var.budget_email == null ? 0 : 1
  name         = "${var.project}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_monthly_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = ["user:Project$${var.project}"]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}
