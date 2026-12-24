module "openai" {
  source = "./modules/openai"
  deployment = merge({
    "a" = {
      name          = "a"
      model_format  = "OpenAI"
      model_name    = "gpt-4o"
      model_version = "2024-05-13"
      scale_type    = "Standard"
    }
  }, {})
}

locals {
  # terraform-azurerm-openai: a for-expression object inside merge(...) must not fail the file
  labels = merge({ for k, v in var.tags : k => v }, { team = "ai" })
  models = tolist(flatten([
    [{ name = "b", model_name = "gpt-4o-mini", model_version = "2024-07-18" }],
  ]))
}
