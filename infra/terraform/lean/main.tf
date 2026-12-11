# Lean tier: the cheapest setup that still runs the real architecture.
# One small task in a public subnet (no NAT gateway), single-AZ Postgres, one Redis node,
# no WAF, no Container Insights. Deletion protection is off so `make destroy` works.
# Not highly available: fine for a demo, not for production traffic.

module "gateway" {
  source = "../modules/gateway"

  name                  = "llm-gateway"
  environment           = var.environment
  image_repository      = var.image_repository
  image_tag             = var.image_tag
  certificate_arn       = var.certificate_arn
  allowed_ingress_cidrs = var.allowed_ingress_cidrs
  alarm_email           = var.alarm_email

  private_tasks            = false
  desired_count            = 1
  max_count                = 1
  task_cpu                 = 512
  task_memory              = 1024
  db_instance_class        = "db.t4g.micro"
  db_multi_az              = false
  db_backup_retention_days = 1
  redis_node_type          = "cache.t4g.micro"
  redis_nodes              = 1
  deletion_protection      = false
  enable_waf               = false
  container_insights       = false
  log_retention_days       = 7
  enable_live_providers    = false
}
