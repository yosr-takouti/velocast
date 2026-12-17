# What Terraform puts inside the cluster is kept to the minimum: the
# namespace, the values that come from AWS (queue URL, bucket, database
# credentials) and ArgoCD. Everything else, KEDA included, is deployed by
# ArgoCD from the deploy/ folder of the repository.

resource "kubernetes_namespace_v1" "velocast" {
  metadata {
    name = "velocast"
  }
  depends_on = [module.eks]
}

# Non-secret settings produced by Terraform, read by the pods with envFrom.
# Keeping them here means no account ID or queue URL is committed to git.
resource "kubernetes_config_map_v1" "aws" {
  metadata {
    name      = "velocast-aws"
    namespace = kubernetes_namespace_v1.velocast.metadata[0].name
  }
  data = {
    AWS_REGION            = var.region
    VELOCAST_QUEUE_URL    = aws_sqs_queue.batch.url
    VELOCAST_BATCH_BUCKET = aws_s3_bucket.data.bucket
    VELOCAST_DATA_BUCKET  = aws_s3_bucket.data.bucket
    MLFLOW_ARTIFACTS_URI  = "s3://${aws_s3_bucket.data.bucket}/mlflow"
  }
}

resource "kubernetes_secret_v1" "mlflow_db" {
  metadata {
    name      = "mlflow-db"
    namespace = kubernetes_namespace_v1.velocast.metadata[0].name
  }
  data = {
    MLFLOW_BACKEND_STORE_URI = format(
      "postgresql://%s:%s@%s/%s",
      aws_db_instance.mlflow.username,
      random_password.mlflow_db.result,
      aws_db_instance.mlflow.endpoint,
      aws_db_instance.mlflow.db_name,
    )
  }
}

resource "helm_release" "argocd" {
  name             = "argocd"
  namespace        = "argocd"
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.argocd_chart_version

  values = [yamlencode({
    configs = {
      params = { "server.insecure" = true } # reached through kubectl port-forward
    }
    dex           = { enabled = false }
    notifications = { enabled = false }
  })]

  depends_on = [module.eks]
}

# The root "app of apps": ArgoCD watches deploy/argocd/apps in the repo and
# creates every Application it finds there (KEDA, VeloCast).
resource "helm_release" "argocd_root" {
  name       = "argocd-root"
  namespace  = "argocd"
  repository = "https://argoproj.github.io/argo-helm"
  chart      = "argocd-apps"
  version    = var.argocd_apps_chart_version

  values = [yamlencode({
    applications = {
      root = {
        namespace = "argocd"
        project   = "default"

        source = {
          repoURL        = "https://github.com/${var.github_repo}.git"
          targetRevision = var.git_revision
          path           = "deploy/argocd/apps"
        }
        destination = {
          server    = "https://kubernetes.default.svc"
          namespace = "argocd"
        }
        syncPolicy = {
          automated = { prune = true, selfHeal = true }
        }
      }
    }
  })]

  depends_on = [helm_release.argocd]
}

# ---------------------------------------------------------------- monitoring
# kube-prometheus-stack itself is deployed by ArgoCD; Terraform only creates
# the namespace and a random Grafana admin password instead of the chart's
# well-known default.

resource "kubernetes_namespace_v1" "monitoring" {
  metadata {
    name = "monitoring"
  }
  depends_on = [module.eks]
}

resource "random_password" "grafana_admin" {
  length  = 24
  special = false
}

resource "kubernetes_secret_v1" "grafana_admin" {
  metadata {
    name      = "grafana-admin"
    namespace = kubernetes_namespace_v1.monitoring.metadata[0].name
  }
  data = {
    admin-user     = "admin"
    admin-password = random_password.grafana_admin.result
  }
}
