# PostgreSQL backend store for MLflow (runs, metrics, registry, aliases).
# Model files themselves live in S3.

resource "random_password" "mlflow_db" {
  length  = 32
  special = false
}

resource "aws_security_group" "mlflow_db" {
  name        = "${var.project}-mlflow-db"
  description = "PostgreSQL for MLflow, reachable from the EKS nodes only"
  vpc_id      = module.vpc.vpc_id

  ingress {
    description     = "PostgreSQL from EKS nodes"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [module.eks.node_security_group_id]
  }
}

resource "aws_db_instance" "mlflow" {
  identifier     = "${var.project}-mlflow"
  engine         = "postgres"
  engine_version = "17"
  instance_class = var.db_instance_class

  allocated_storage     = 20
  max_allocated_storage = 50
  storage_type          = "gp3"
  storage_encrypted     = true

  db_name  = "mlflow"
  username = "mlflow"
  password = random_password.mlflow_db.result

  db_subnet_group_name   = module.vpc.database_subnet_group_name
  vpc_security_group_ids = [aws_security_group.mlflow_db.id]
  publicly_accessible    = false
  multi_az               = false

  backup_retention_period             = 3
  skip_final_snapshot                 = true
  deletion_protection                 = false
  apply_immediately                   = true
  auto_minor_version_upgrade          = true
  copy_tags_to_snapshot               = true
  iam_database_authentication_enabled = true
}
