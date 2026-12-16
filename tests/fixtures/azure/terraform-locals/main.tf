locals {
  shared = { modelName = "gpt-4o-mini", deploymentVersion = "2024-07-18" }
  unused = { modelName = "gpt-4o", deploymentVersion = "2024-05-13" }
  models = [
    { name = local.shared.modelName, model_name = local.shared.modelName, model_version = local.shared.deploymentVersion },
  ]
}
