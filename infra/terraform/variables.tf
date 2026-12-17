variable "project" {
  description = "Name prefix for every resource"
  type        = string
  default     = "velocast"
}

variable "region" {
  description = "AWS region (ca-central-1 is Montréal)"
  type        = string
  default     = "ca-central-1"
}

variable "availability_zones" {
  description = "Zones for the subnets (ca-central-1 has 1a, 1b and 1d)"
  type        = list(string)
  default     = ["ca-central-1a", "ca-central-1b"]
}

variable "github_repo" {
  description = "owner/name of the GitHub repository, used for OIDC trust and ArgoCD"
  type        = string
  default     = "yosr-takouti/velocast"
}

variable "git_revision" {
  description = "Branch ArgoCD follows"
  type        = string
  default     = "main"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes version"
  type        = string
  default     = "1.34"
}

variable "node_instance_types" {
  description = "Instance types for the managed node group"
  type        = list(string)
  default     = ["t3.medium"]
}

variable "node_capacity_type" {
  description = "ON_DEMAND or SPOT"
  type        = string
  default     = "ON_DEMAND"
}

variable "node_min_size" {
  type    = number
  default = 2
}

variable "node_max_size" {
  type    = number
  default = 4
}

variable "node_desired_size" {
  type    = number
  default = 2
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "db_instance_class" {
  description = "RDS class for the MLflow backend store"
  type        = string
  default     = "db.t4g.micro"
}

variable "argocd_chart_version" {
  description = "argo-cd Helm chart version. Pin it once you have tested one."
  type        = string
  default     = null
}

variable "argocd_apps_chart_version" {
  description = "argocd-apps Helm chart version"
  type        = string
  default     = null
}
