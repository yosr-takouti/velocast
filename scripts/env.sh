#!/usr/bin/env bash
# Pause and resume the AWS environment without destroying it.
#
#   scripts/env.sh sleep   # remove Karpenter nodes, system nodes to 0, stop RDS
#   scripts/env.sh wake    # start RDS, system nodes back to 2
#   scripts/env.sh status
#
# Asleep, only the EKS control plane, the NAT instance and RDS storage are
# billed (see ci/cost_report.md). Waking up takes about 5 to 10 minutes,
# against about 20 for a full `terraform apply`. RDS restarts on its own
# after 7 days stopped: for longer breaks, use `make tf-destroy`.
set -euo pipefail

# Values come from the environment when set (GitHub Actions), otherwise from
# the local Terraform outputs.
TF="terraform -chdir=$(dirname "$0")/../infra/terraform"
REGION=${VELOCAST_REGION:-$($TF output -raw region)}
CLUSTER=${VELOCAST_CLUSTER:-$($TF output -raw cluster_name)}
NODEGROUP=${VELOCAST_NODEGROUP:-$($TF output -raw system_node_group_name)}
DB=${VELOCAST_DB_ID:-$($TF output -raw mlflow_db_identifier)}

case "${1:-status}" in
  sleep)
    echo "Removing Karpenter nodes (running jobs go back to the queue)..."
    kubectl delete nodeclaims --all --wait=true --timeout=5m || true
    echo "Scaling node group $NODEGROUP to 0..."
    aws eks update-nodegroup-config --region "$REGION" --cluster-name "$CLUSTER" \
      --nodegroup-name "$NODEGROUP" --scaling-config minSize=0,maxSize=3,desiredSize=0 >/dev/null
    echo "Stopping RDS $DB..."
    aws rds stop-db-instance --region "$REGION" --db-instance-identifier "$DB" >/dev/null || true
    echo "Asleep."
    ;;
  wake)
    echo "Starting RDS $DB..."
    aws rds start-db-instance --region "$REGION" --db-instance-identifier "$DB" >/dev/null || true
    echo "Scaling node group $NODEGROUP to 2..."
    aws eks update-nodegroup-config --region "$REGION" --cluster-name "$CLUSTER" \
      --nodegroup-name "$NODEGROUP" --scaling-config minSize=0,maxSize=3,desiredSize=2 >/dev/null
    aws rds wait db-instance-available --region "$REGION" --db-instance-identifier "$DB"
    kubectl wait --for=condition=Ready nodes --all --timeout=10m
    kubectl -n velocast rollout restart deploy/velocast-mlflow
    echo "Awake. ArgoCD resyncs everything else on its own."
    ;;
  status)
    aws eks describe-nodegroup --region "$REGION" --cluster-name "$CLUSTER" \
      --nodegroup-name "$NODEGROUP" --query 'nodegroup.scalingConfig' --output table
    aws rds describe-db-instances --region "$REGION" --db-instance-identifier "$DB" \
      --query 'DBInstances[0].DBInstanceStatus' --output text
    kubectl get nodes -L karpenter.sh/capacity-type,karpenter.sh/nodepool 2>/dev/null || true
    ;;
  *)
    echo "usage: $0 sleep|wake|status" >&2
    exit 1
    ;;
esac
