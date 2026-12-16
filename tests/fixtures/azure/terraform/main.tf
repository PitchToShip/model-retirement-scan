# model { name = "gpt-4o" } in a comment must not count
locals {
  account_name = "acct-tf"
  ds_model     = "gpt-4.1"
  note         = <<-EOT
    heredoc with ${local.account_name} and { braces
  EOT
}

resource "azurerm_cognitive_deployment" "chat" {
  name                 = "chat"
  cognitive_account_id = "/subscriptions/x"
  model {
    format  = "OpenAI"
    name    = "gpt-4o"
    version = var.model_version
  }
  sku {
    name     = "ProvisionedManaged"
    capacity = 50
  }
}

resource "azurerm_cognitive_deployment" "old_scale" {
  name = "old"
  model {
    format  = "OpenAI"
    name    = local.ds_model
    version = "2025-04-14"
  }
  scale {
    type     = "Standard"
    capacity = 1
  }
  version_upgrade_option = "NoAutoUpgrade"
}

resource "azurerm_cognitive_deployment" "each" {
  for_each = var.deployments
  name     = each.key
  model {
    format  = "OpenAI"
    name    = each.value.model_name
    version = each.value.model_version
  }
}

resource "azapi_resource" "azapi_dep" {
  type      = "Microsoft.CognitiveServices/accounts/deployments@2024-10-01"
  name      = "azapi-dep"
  parent_id = "/subscriptions/x"
  body = {
    sku = { name = "GlobalBatch", capacity = 2 }
    properties = {
      model = { format = "OpenAI", name = "gpt-5", version = "2025-08-07" }
    }
  }
}

resource "azapi_resource" "azapi_json" {
  type      = "Microsoft.CognitiveServices/accounts/deployments@2024-10-01"
  name      = "azapi-json"
  parent_id = "/subscriptions/x"
  body = jsonencode({
    sku = { name = "Standard", capacity = 5 }
    properties = {
      model = { format = "OpenAI", name = "gpt-4.1", version = "2025-04-14" }
    }
  })
}
