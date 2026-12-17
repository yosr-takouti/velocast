locals {
  # Two fixed zones instead of "the first two the API returns": the subnets
  # can never move to another zone when AWS adds or reorders zones.
  azs = var.availability_zones
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.0"

  name = var.project
  cidr = var.vpc_cidr
  azs  = local.azs

  private_subnets  = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 4, i)]
  public_subnets   = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 48 + i)]
  database_subnets = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 64 + i)]

  # nat_mode "gateway": one managed NAT gateway (not one per AZ).
  # nat_mode "instance": no gateway here, fck-nat below takes the routes.
  enable_nat_gateway           = var.nat_mode == "gateway"
  single_nat_gateway           = true
  enable_dns_hostnames         = true
  create_database_subnet_group = true

  public_subnet_tags = {
    "kubernetes.io/role/elb" = 1
  }
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = 1
    "karpenter.sh/discovery"          = var.project
  }
}

# S3 traffic from the nodes goes through a free gateway endpoint instead of
# the NAT gateway, which bills per GB.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids
}

# NAT instance: fck-nat on a t4g.nano in an auto scaling group of one, so it
# replaces itself if it fails. About 0.006 USD an hour instead of 0.05 for
# the managed gateway, for a few minutes of egress loss during a
# replacement. Only egress uses it: S3 goes through the gateway endpoint.
module "fck_nat" {
  count   = var.nat_mode == "instance" ? 1 : 0
  source  = "RaJiska/fck-nat/aws"
  version = "~> 1.3"

  name          = "${var.project}-nat"
  vpc_id        = module.vpc.vpc_id
  subnet_id     = module.vpc.public_subnets[0]
  instance_type = "t4g.nano"
  ha_mode       = true

  update_route_tables = true
  route_tables_ids    = { for i, id in module.vpc.private_route_table_ids : "private-${i}" => id }
}
