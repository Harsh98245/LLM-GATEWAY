output "url" {
  description = "Gateway base URL."
  value       = module.gateway.url
}

output "ecs_cluster" {
  description = "GitHub variable ECS_CLUSTER."
  value       = module.gateway.ecs_cluster
}

output "ecs_service" {
  description = "GitHub variable ECS_SERVICE."
  value       = module.gateway.ecs_service
}

output "task_family" {
  description = "GitHub variable ECS_TASK_FAMILY."
  value       = module.gateway.task_family
}

output "app_secret_name" {
  description = "Secret with generated bootstrap API keys."
  value       = module.gateway.app_secret_name
}

output "providers_secret_name" {
  description = "Secret to fill with provider API keys (only if you enable live providers)."
  value       = module.gateway.providers_secret_name
}

output "log_group" {
  description = "CloudWatch log group."
  value       = module.gateway.log_group
}
