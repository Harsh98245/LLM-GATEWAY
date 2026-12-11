# Standard tier: what a small production deployment would look like.
# Tasks in private subnets behind one NAT gateway, two tasks with CPU autoscaling up to six,
# Multi-AZ Postgres with 7-day backups, two-node Redis with automatic failover, AWS WAF,
# Container Insights and deletion protection. Set a certificate for HTTPS.

module "gateway" {
  source = "../modules/gateway"

  name                  = "llm-gateway"
  environment           = var.environment
  image_repository      = var.image_repository
  image_tag             = var.image_tag
  certificate_arn       = var.certificate_arn
  allowed_ingress_cidrs = var.allowed_ingress_cidrs
  alarm_email           = var.alarm_email

  private_tasks            = true
  desired_count            = 2
  max_count                = 6
  task_cpu                 = 1024
  task_memory              = 2048
  db_instance_class        = "db.t4g.small"
  db_multi_az              = true
  db_backup_retention_days = 7
  redis_node_type          = "cache.t4g.small"
  redis_nodes              = 2
  deletion_protection      = true
  enable_waf               = true
  container_insights       = true
  log_retention_days       = 30
  enable_live_providers    = var.enable_live_providers
}
