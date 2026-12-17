output "cluster_name" {
  value = module.eks.cluster_name
}

output "configure_kubectl" {
  value = "aws eks update-kubeconfig --region ${var.region} --name ${module.eks.cluster_name}"
}

output "ecr_repositories" {
  value = { for k, r in aws_ecr_repository.images : k => r.repository_url }
}

output "ecr_registry" {
  value = split("/", aws_ecr_repository.images["api"].repository_url)[0]
}

output "batch_queue_url" {
  value = aws_sqs_queue.batch.url
}

output "batch_dlq_url" {
  value = aws_sqs_queue.batch_dlq.url
}

output "data_bucket" {
  value = aws_s3_bucket.data.bucket
}

output "github_deploy_role_arn" {
  description = "Set as the AWS_DEPLOY_ROLE_ARN repository variable in GitHub"
  value       = aws_iam_role.github_deploy.arn
}

output "mlflow_db_endpoint" {
  value = aws_db_instance.mlflow.endpoint
}

output "grafana_admin_password" {
  value     = random_password.grafana_admin.result
  sensitive = true
}

output "region" {
  value = var.region
}

output "system_node_group_name" {
  value = split(":", module.eks.eks_managed_node_groups["system"].node_group_id)[1]
}

output "mlflow_db_identifier" {
  value = aws_db_instance.mlflow.identifier
}

output "karpenter_node_role" {
  value = module.karpenter.node_iam_role_name
}

output "github_ops_role_arn" {
  description = "AWS_OPS_ROLE_ARN repository variable (sleep/wake, price refresh)"
  value       = aws_iam_role.github_ops.arn
}

output "github_plan_role_arn" {
  description = "AWS_PLAN_ROLE_ARN repository variable (terraform plan on PRs)"
  value       = aws_iam_role.github_plan.arn
}
