# Karpenter: nodes on demand instead of a fixed node group.
#
# The managed node group ("system") keeps two small on-demand nodes for the
# platform (ArgoCD, Karpenter itself, MLflow, Prometheus) and the API.
# Everything that comes and goes (batch workers, retrain and monitor jobs,
# API peaks) gets nodes from Karpenter, Spot first, and they are removed a
# minute after they empty. NodePools and the EC2NodeClass live in
# deploy/platform/karpenter and are applied by ArgoCD.

module "karpenter" {
  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "~> 21.0"

  cluster_name = module.eks.cluster_name

  # Controller credentials through EKS Pod Identity, like every other workload.
  create_pod_identity_association = true

  # Fixed name so the EC2NodeClass in git can reference it.
  node_iam_role_use_name_prefix = false
  node_iam_role_name            = "${var.project}-karpenter-node"

  node_iam_role_additional_policies = {
    AmazonSSMManagedInstanceCore = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  }
}

resource "helm_release" "karpenter" {
  name       = "karpenter"
  namespace  = "kube-system"
  repository = "oci://public.ecr.aws/karpenter"
  chart      = "karpenter"
  version    = var.karpenter_version
  wait       = false

  values = [yamlencode({
    # The controller must not run on nodes it manages.
    nodeSelector = { "karpenter.sh/controller" = "true" }
    dnsPolicy    = "Default"

    settings = {
      clusterName       = module.eks.cluster_name
      clusterEndpoint   = module.eks.cluster_endpoint
      interruptionQueue = module.karpenter.queue_name # Spot interruption notices
    }
    controller = {
      resources = {
        requests = { cpu = "250m", memory = "512Mi" }
        limits   = { memory = "512Mi" }
      }
    }
    webhook = { enabled = false }
  })]

  depends_on = [module.eks]
}
