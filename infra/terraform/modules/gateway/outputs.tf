output "url" {
  description = "Gateway base URL."
  value       = "${var.certificate_arn == "" ? "http" : "https"}://${aws_lb.main.dns_name}"
}

output "ecs_cluster" {
  description = "ECS cluster name (GitHub variable ECS_CLUSTER)."
  value       = aws_ecs_cluster.main.name
}

output "ecs_service" {
  description = "ECS service name (GitHub variable ECS_SERVICE)."
  value       = aws_ecs_service.app.name
}

output "task_family" {
  description = "Task definition family (GitHub variable ECS_TASK_FAMILY)."
  value       = aws_ecs_task_definition.app.family
}

output "app_secret_name" {
  description = "Secrets Manager secret holding the generated keys; read bootstrap keys from here."
  value       = aws_secretsmanager_secret.app.name
}

output "providers_secret_name" {
  description = "Secrets Manager secret the owner fills with provider API keys."
  value       = aws_secretsmanager_secret.providers.name
}

output "log_group" {
  description = "CloudWatch log group."
  value       = aws_cloudwatch_log_group.app.name
}
