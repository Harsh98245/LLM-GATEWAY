variable "name" {
  description = "Name prefix, e.g. llm-gateway."
  type        = string
}

variable "environment" {
  description = "Environment name: lean or standard."
  type        = string
}

variable "image_repository" {
  description = "ECR repository URL (bootstrap output ecr_repository_url)."
  type        = string
}

variable "image_tag" {
  description = "Image tag for the first deploy. Later deploys come from deploy.yml."
  type        = string
  default     = "latest"
}

variable "vpc_cidr" {
  description = "VPC CIDR block."
  type        = string
  default     = "10.40.0.0/16"
}

variable "private_tasks" {
  description = "Run tasks in private subnets behind a NAT gateway (true) or in public subnets with a public IP and no inbound rule except from the ALB (false, cheaper)."
  type        = bool
}

variable "desired_count" {
  description = "Number of gateway tasks."
  type        = number
}

variable "max_count" {
  description = "Autoscaling ceiling. Equal to desired_count disables autoscaling."
  type        = number
}

variable "task_cpu" {
  description = "Fargate CPU units per task."
  type        = number
}

variable "task_memory" {
  description = "Fargate memory (MiB) per task."
  type        = number
}

variable "db_instance_class" {
  description = "RDS instance class."
  type        = string
}

variable "db_multi_az" {
  description = "Run RDS in Multi-AZ mode."
  type        = bool
}

variable "db_allocated_storage" {
  description = "RDS storage in GiB."
  type        = number
  default     = 20
}

variable "db_backup_retention_days" {
  description = "Automated backup retention."
  type        = number
}

variable "redis_node_type" {
  description = "ElastiCache node type."
  type        = string
}

variable "redis_nodes" {
  description = "Number of Redis nodes; above 1 enables automatic failover."
  type        = number
}

variable "deletion_protection" {
  description = "Protect RDS and the ALB from deletion. make destroy needs this false."
  type        = bool
}

variable "enable_waf" {
  description = "Attach AWS WAF with managed rule groups and a per-IP rate limit."
  type        = bool
}

variable "waf_rate_limit_per_5min" {
  description = "Requests allowed per client IP per 5 minutes before WAF blocks it."
  type        = number
  default     = 2000
}

variable "container_insights" {
  description = "Enable ECS Container Insights (extra CloudWatch cost)."
  type        = bool
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS. Empty means HTTP only (not for real traffic)."
  type        = string
  default     = ""
}

variable "allowed_ingress_cidrs" {
  description = "CIDRs allowed to reach the load balancer."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "enable_live_providers" {
  description = "Let the gateway call real model providers. Costs money; the per-team spend caps still apply."
  type        = bool
  default     = false
}

variable "alarm_email" {
  description = "E-mail for CloudWatch alarms. Empty creates alarms without notifications."
  type        = string
  default     = ""
}

variable "trace_sample_rate" {
  description = "Share of requests whose redacted payload is kept for the feedback loop."
  type        = number
  default     = 0.05
}

variable "bootstrap_teams" {
  description = "Teams that get a generated API key on first start (stored in Secrets Manager)."
  type        = list(string)
  default     = ["platform-admin", "support-app", "public-demo"]
}
