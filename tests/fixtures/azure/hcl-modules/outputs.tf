output "private_ip_addresses" {
  description = "A map of the private IP addresses."
  value = {
    for key, pe in azurerm_private_endpoint.this : key => pe.private_service_connection[0].private_ip_address
  }
}

output "names" {
  value = [for d in var.deployment : d.name]
}
