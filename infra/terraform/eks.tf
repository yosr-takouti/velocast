module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 21.0"

  name               = var.project
  kubernetes_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  # Public API endpoint so kubectl works from a laptop; restrict the CIDRs in
  # a real deployment.
  endpoint_public_access                   = true
  enable_cluster_creator_admin_permissions = true

  addons = {
    coredns    = {}
    kube-proxy = {}

    vpc-cni = {
      before_compute = true
      # Turns on enforcement of the NetworkPolicies in deploy/base.
      configuration_values = jsonencode({
        enableNetworkPolicy = "true"
      })
    }
    # Lets pods receive IAM credentials through EKS Pod Identity, without
    # IRSA annotations or long-lived keys.
    eks-pod-identity-agent = {
      before_compute = true
    }
  }

  # Lets Karpenter find the security group for the nodes it launches.
  node_security_group_tags = {
    "karpenter.sh/discovery" = var.project
  }

  eks_managed_node_groups = {
    system = {
      instance_types = var.node_instance_types
      capacity_type  = var.node_capacity_type
      min_size       = var.node_min_size
      max_size       = var.node_max_size
      desired_size   = var.node_desired_size

      labels = {
        workload                  = "system"
        "karpenter.sh/controller" = "true"
      }
    }
  }
}
